"""`telaius-mcp` end to end over stdio: the SDK's stdio client starts tests/mcp_stdio_server.py."""
import tests.hermetic  # noqa: F401

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

try:
    from mcp import Client
    from mcp.client.stdio import StdioServerParameters, stdio_client
except ImportError:  # the optional extra telaius[mcp] is not installed
    Client = None

if Client is not None:
    from tests.tasks_client import TasksClient, cancel_task, get_task

REPO = Path(__file__).resolve().parent.parent
NUMBER = "+48000000000"
SCHEMA = {"type": "object", "properties": {"time": {"type": "string"}, "topic": {"type": "string"}},
          "required": ["time", "topic"]}


@unittest.skipIf(Client is None, "the mcp extra is not installed")
class McpStdioTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.env = {"TELAIUS_TEST_ROOT": str(self.tmp),
                    "TELAIUS_RUNTIME_DIR": str(self.tmp / "run"),
                    "TELAIUS_CONFIG": str(self.tmp / "telaius.toml"),
                    "TELAIUS_ENV_FILE": str(self.tmp / ".env"),
                    "TELAIUS_CALLS_DIR": str(self.tmp / "calls"),
                    "TELAIUS_MESSAGES_DIR": str(self.tmp / "messages"),
                    "TELAIUS_ALLOW": "any",
                    "TELAIUS_POLICY_QUIET_START": "00:00",
                    "TELAIUS_POLICY_QUIET_END": "00:00",
                    "XAI_API_KEY": "",
                    "PYTHONPATH": str(REPO)}

    def value(self, result):
        self.assertFalse(result.is_error, result.content[0].text if result.content else result)
        return json.loads(result.content[0].text)

    def test_a_whole_call_and_sms_through_a_subprocess(self):
        params = StdioServerParameters(command=sys.executable, args=["-m", "tests.mcp_stdio_server"],
                                       env=self.env, cwd=str(REPO))

        async def go():
            with open(self.tmp / "server.log", "w") as errlog:
                async with Client(stdio_client(params, errlog=errlog)) as client:
                    tools = {tool.name for tool in (await client.list_tools()).tools}
                    started = self.value(await client.call_tool("make_call", {
                        "phone_number": NUMBER, "task": "Ask when he is free", "language": "en",
                        "result_schema": SCHEMA}))
                    status = {}
                    for _ in range(20):
                        status = self.value(await client.call_tool("get_call_status", {
                            "call_id": started["call_id"], "wait_seconds": 5}))
                        if status["state"] in ("ended", "failed"):
                            break
                    result = self.value(await client.call_tool("get_call_result", {"call_id": started["call_id"]}))
                    ended = self.value(await client.call_tool("end_call", {"call_id": started["call_id"]}))
                    sent = self.value(await client.call_tool("send_sms", {"phone_number": NUMBER, "text": "Привет"}))
                    inbox = self.value(await client.call_tool("list_sms", {"unread_only": True}))
                    refused = await client.call_tool("make_call", {"phone_number": NUMBER, "task": "x",
                                                                   "language": "de"})
                    return client.protocol_version, tools, started, status, result, ended, sent, inbox, refused

        (version, tools, started, status, result, ended, sent, inbox, refused) = asyncio.run(go())

        self.assertEqual(version, "2026-07-28")
        self.assertEqual(tools, {"get_modem_status", "make_call", "get_call_status", "get_call_result",
                                 "end_call", "list_calls", "send_sms", "list_sms", "list_contacts",
                                 "add_contact", "update_contact", "remove_contact"})
        self.assertEqual(started["status"], "created")
        self.assertEqual((status["state"], status["final_status"]), ("ended", "completed"))
        self.assertEqual((result["outcome"], result["data"], result["unresolved"]),
                         ("done", {"time": "10:00", "topic": None}, ["topic"]))
        self.assertEqual((ended["ok"], ended["was_running"]), (True, False))
        self.assertEqual(sent, {"ok": True, "parts": 1, "message_refs": [1]})
        self.assertEqual([m["text"] for m in inbox["messages"]], ["Cześć"])
        self.assertTrue(refused.is_error)
        self.assertTrue(refused.content[0].text.startswith("invalid_input: language: "), refused.content[0].text)

    def test_a_task_through_one_server_process_is_read_back_from_the_next(self):
        params = StdioServerParameters(command=sys.executable, args=["-m", "tests.mcp_stdio_server"],
                                       env=self.env, cwd=str(REPO))

        async def first():
            tasks = TasksClient()
            with open(self.tmp / "server.log", "w") as errlog:
                async with Client(stdio_client(params, errlog=errlog), extensions=[tasks]) as client:
                    result = await client.call_tool("make_call", {"phone_number": NUMBER, "task": "Ask when he is free",
                                                                  "language": "en", "result_schema": SCHEMA})
                    return client.protocol_version, tasks.handles[0], result

        async def second(task_id):
            with open(self.tmp / "server2.log", "w") as errlog:
                async with Client(stdio_client(params, errlog=errlog), extensions=[TasksClient()]) as client:
                    task = await get_task(client.session, task_id)
                    plain = await client.call_tool("get_call_result", {"call_id": task_id.rpartition(".")[0]})
                    return task, plain, await cancel_task(client.session, task_id)

        version, handle, result = asyncio.run(first())
        task, plain, ack = asyncio.run(second(handle["taskId"]))

        self.assertEqual(version, "2026-07-28")
        self.assertEqual((handle["resultType"], handle["status"]), ("task", "working"))
        self.assertEqual(self.value(result)["data"], {"time": "10:00", "topic": None})
        self.assertEqual((task["status"], task["result"]["isError"]), ("completed", False))
        self.assertEqual(task["result"]["structuredContent"], self.value(plain))
        self.assertEqual(task["result"]["structuredContent"]["unresolved"], ["topic"])
        self.assertEqual(ack["resultType"], "complete")


if __name__ == "__main__":
    unittest.main()
