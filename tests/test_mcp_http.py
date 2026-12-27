"""`telaius-mcp --http`: the bearer token check, and the server end to end over Streamable HTTP."""
import tests.hermetic  # noqa: F401

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

try:
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client
except ImportError:  # the optional extra telaius[mcp] is not installed
    Client = None

if Client is not None:
    from telaius import mcp_http

REPO = Path(__file__).resolve().parent.parent
NUMBER = "+48000000000"
TOKEN = "t0k3n-" + "x" * 40


async def _asgi(headers):
    sent, reached = [], []

    async def inner(scope, receive, send):
        reached.append(scope)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/mcp", "client": ("10.0.0.1", 1234),
             "headers": [(name.lower().encode(), value.encode()) for name, value in headers]}
    await mcp_http.BearerAuth(inner, TOKEN)(scope, receive, send)
    return sent, reached


@unittest.skipIf(Client is None, "the mcp extra is not installed")
class BearerAuthTests(unittest.TestCase):
    def status(self, *headers):
        sent, reached = asyncio.run(_asgi(headers))
        return sent[0]["status"], bool(reached), sent

    def test_the_right_token_passes(self):
        self.assertEqual(self.status(("Authorization", f"Bearer {TOKEN}"))[:2], (200, True))
        self.assertEqual(self.status(("authorization", f"bearer {TOKEN}"))[:2], (200, True))

    def test_a_missing_wrong_or_doubled_token_is_401_and_never_reaches_the_server(self):
        for headers in ((), (("Authorization", "Bearer wrong"),), (("Authorization", TOKEN),),
                        (("Authorization", f"Basic {TOKEN}"),), (("Authorization", f"Bearer {TOKEN}x"),),
                        (("Authorization", f"Bearer {TOKEN}"), ("Authorization", "Bearer wrong"))):
            with self.assertLogs("telaius.mcp", "WARNING"):
                status, reached, sent = self.status(*headers)
            self.assertEqual((status, reached), (401, False), headers)
            self.assertIn((b"www-authenticate", b'Bearer realm="telaius"'), sent[0]["headers"])
            self.assertEqual(json.loads(sent[1]["body"]), {"error": "unauthorized"})

    def test_lifespan_events_pass_without_a_token(self):
        async def go():
            reached = []

            async def inner(scope, receive, send):
                reached.append(scope["type"])

            await mcp_http.BearerAuth(inner, TOKEN)({"type": "lifespan"}, None, None)
            return reached

        self.assertEqual(asyncio.run(go()), ["lifespan"])

    def test_the_refusal_log_does_not_carry_the_token(self):
        with self.assertLogs("telaius.mcp", "WARNING") as logs:
            self.status(("Authorization", f"Bearer {TOKEN[:-1]}"))
        self.assertNotIn(TOKEN[:-1], "\n".join(logs.output))


@unittest.skipIf(Client is None, "the mcp extra is not installed")
class LoadTokenTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.env_file = Path(tmp.name) / ".env"

    def load(self, environ=None, env_file=""):
        self.env_file.write_text(env_file)
        environ = {"TELAIUS_ENV_FILE": str(self.env_file), **(environ or {})}
        with mock.patch.dict(os.environ, environ):
            if "TELAIUS_MCP_TOKEN" not in environ:
                os.environ.pop("TELAIUS_MCP_TOKEN", None)
            return mcp_http.load_token()

    def test_from_the_environment_or_the_env_file(self):
        self.assertEqual(self.load({"TELAIUS_MCP_TOKEN": TOKEN}), TOKEN)
        self.assertEqual(self.load(env_file=f"XAI_API_KEY=k\nTELAIUS_MCP_TOKEN={TOKEN}\n"), TOKEN)

    def test_no_short_or_spaced_token_is_refused_without_echoing_it(self):
        for env_file in ("", "TELAIUS_MCP_TOKEN=\n", "TELAIUS_MCP_TOKEN=short\n",
                         f"TELAIUS_MCP_TOKEN={TOKEN[:16]} {TOKEN[16:]}\n"):
            with self.assertRaises(mcp_http.TokenError) as caught:
                self.load(env_file=env_file)
            self.assertNotIn("short", str(caught.exception))
            self.assertNotIn(TOKEN[:16], str(caught.exception))


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@unittest.skipIf(Client is None, "the mcp extra is not installed")
class McpHttpTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        (self.tmp / "contacts.toml").write_text(
            f'[[contacts]]\nid = "tester"\nname = "Tester"\nnumber = "{NUMBER}"\n')
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        self.env = {"PATH": os.environ.get("PATH", ""),
                    "TELAIUS_TEST_ROOT": str(self.tmp),
                    "TELAIUS_RUNTIME_DIR": str(self.tmp / "run"),
                    "TELAIUS_CONFIG": str(self.tmp / "telaius.toml"),
                    "TELAIUS_ENV_FILE": str(self.tmp / ".env"),
                    "TELAIUS_CALLS_DIR": str(self.tmp / "calls"),
                    "TELAIUS_MESSAGES_DIR": str(self.tmp / "messages"),
                    "TELAIUS_ALLOW": "contacts",
                    "TELAIUS_POLICY_QUIET_START": "00:00",
                    "TELAIUS_POLICY_QUIET_END": "00:00",
                    "XAI_API_KEY": "",
                    "PYTHONPATH": str(REPO)}

    def start(self, env):
        log = open(self.tmp / "server.log", "w")
        self.addCleanup(log.close)
        process = subprocess.Popen([sys.executable, "-m", "tests.mcp_stdio_server", "--http", "--port", str(self.port)],
                                   env=env, cwd=str(REPO), stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        self.addCleanup(process.wait, 10)
        self.addCleanup(process.terminate)
        return process

    def wait_listening(self, process):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            self.assertIsNone(process.poll(), (self.tmp / "server.log").read_text())
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                return
            except OSError:
                time.sleep(0.1)
        self.fail("the HTTP server did not start listening")

    def value(self, result):
        self.assertFalse(result.is_error, result.content[0].text if result.content else result)
        return json.loads(result.content[0].text)

    def test_without_a_token_the_http_server_does_not_start(self):
        process = self.start(self.env)
        self.assertEqual(process.wait(20), 1)
        self.assertIn("TELAIUS_MCP_TOKEN is not set", (self.tmp / "server.log").read_text())
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", self.port), timeout=0.5).close()

    def test_a_whole_call_and_sms_over_http_with_the_token(self):
        (self.tmp / ".env").write_text(f"TELAIUS_MCP_TOKEN={TOKEN}\n")
        self.wait_listening(self.start(self.env))

        async def go():
            async with httpx2.AsyncClient() as raw:
                body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
                anonymous = await raw.post(self.url, json=body)
                forged = await raw.post(self.url, json=body, headers={"Authorization": "Bearer " + "y" * 46})
            http = create_mcp_http_client(headers={"Authorization": f"Bearer {TOKEN}"})
            async with http, Client(streamable_http_client(self.url, http_client=http)) as client:
                tools = {tool.name for tool in (await client.list_tools()).tools}
                started = self.value(await client.call_tool("make_call", {
                    "phone_number": NUMBER, "task": "Ask when he is free", "language": "en"}))
                status = {}
                for _ in range(20):
                    status = self.value(await client.call_tool("get_call_status", {
                        "call_id": started["call_id"], "wait_seconds": 5}))
                    if status["state"] in ("ended", "failed"):
                        break
                result = self.value(await client.call_tool("get_call_result", {"call_id": started["call_id"]}))
                sent = self.value(await client.call_tool("send_sms", {"phone_number": NUMBER, "text": "Привет"}))
                denied = await client.call_tool("send_sms", {"phone_number": "+48111111111", "text": "x"})
                return anonymous, forged, client.protocol_version, tools, status, result, sent, denied

        anonymous, forged, version, tools, status, result, sent, denied = asyncio.run(go())

        self.assertEqual((anonymous.status_code, forged.status_code), (401, 401))
        self.assertEqual(anonymous.headers["www-authenticate"], 'Bearer realm="telaius"')
        self.assertEqual(version, "2026-07-28")
        self.assertIn("make_call", tools)
        self.assertEqual((status["state"], status["final_status"]), ("ended", "completed"))
        self.assertEqual((result["outcome"], result["data"]), ("done", {"time": "10:00", "topic": None}))
        self.assertEqual(sent, {"ok": True, "parts": 1, "message_refs": [1]})
        self.assertTrue(denied.is_error)
        self.assertTrue(denied.content[0].text.startswith("policy_denied: "), denied.content[0].text)
        log = (self.tmp / "server.log").read_text()
        self.assertIn("refused an unauthorized POST /mcp", log)
        self.assertNotIn(TOKEN, log)


if __name__ == "__main__":
    unittest.main()
