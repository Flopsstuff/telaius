"""The MCP Tasks extension (ext-tasks 2026-07-28) for make_call, on the fake modem and xAI."""
import tests.hermetic  # noqa: F401

import asyncio
import hashlib
import json
import subprocess
import sys
import time
import unittest
from unittest import mock

try:
    from mcp import Client
    from mcp.client.extension import advertise
    from mcp.shared.exceptions import MCPError
except ImportError:  # the optional extra telaius[mcp] is not installed
    Client = None

from telaius.callstore import write_status
from telaius.lock import ModemLock
from tests.fakes import FakeModem, FakeXai, patch_modem, patch_xai
from tests.test_mcp import NUMBER, SCHEMA, McpTestCase

if Client is not None:
    from telaius import mcp_tasks
    from telaius.mcp_tasks import IDENTIFIER, UPDATE, UpdateTaskParams
    from tests.tasks_client import SCHEMA_FILE, SCHEMA_SHA256, TasksClient, cancel_task, check, follow, get_task, wire

CALL = {"phone_number": NUMBER, "task": "Ask when he is free", "language": "en", "result_schema": SCHEMA}


def dead_pid():
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


@unittest.skipIf(Client is None, "the mcp extra is not installed")
class McpTasksTests(McpTestCase):
    def run_client(self, body, extensions=None):
        async def go():
            async with Client(self.server, extensions=[TasksClient()] if extensions is None else extensions) as c:
                return await body(c)
        return asyncio.run(go())

    def start_task(self, args=CALL):
        """make_call as a task through one client, which then disconnects; returns the CreateTaskResult."""
        async def body(client):
            return await client.session.call_tool("make_call", args, allow_claimed=True)
        handle = self.run_client(body)
        if getattr(handle, "is_error", False):
            return handle
        return check("CreateTaskResult", wire(handle))

    def protocol_error(self, body, code, extensions=None):
        """The JSON-RPC error `body` gets from the server, which must have `code` and no path."""
        async def catching(client):
            try:
                await body(client)
            except MCPError as error:
                return error.error
            self.fail("expected a JSON-RPC error")
        error = self.run_client(catching, extensions)
        self.assertEqual(error.code, code, error.message)
        self.assertNotIn(str(self.tmp), error.message)
        return error.message

    def call_dir(self, name, **status):
        """A call directory written by hand, with a task for it; `name` is also the call's state."""
        directory = self.tmp / "calls" / f"2026-01-01_00-00-00_{name}"
        directory.mkdir(parents=True)
        write_status(directory, {"call_id": directory.name, "state": name, "pid": None, **status})
        return directory, mcp_tasks.create_task(directory)

    def test_the_schema_fixture_is_the_released_one(self):
        self.assertEqual(hashlib.sha256(SCHEMA_FILE.read_bytes()).hexdigest(), SCHEMA_SHA256)
        self.assertEqual(json.loads(SCHEMA_FILE.read_text())["$id"],
                         "https://modelcontextprotocol.io/ext-tasks/2026-07-28/schema.json")

    def test_the_server_advertises_the_extension(self):
        async def body(client):
            return client.server_capabilities.extensions
        self.assertEqual(self.run_client(body, extensions=[]), {IDENTIFIER: {}})

    def test_a_client_without_the_extension_gets_no_task(self):
        patch_modem(self, FakeModem())
        patch_xai(self, FakeXai())
        started = self.value(self.call("make_call", CALL))
        self.assertEqual(set(started), {"call_id", "status"})
        self.wait_until_over(started["call_id"])
        self.assertEqual(list((self.tmp / "calls" / started["call_id"]).glob("task.json")), [])

        async def body(client):
            return await get_task(client.session, f"{started['call_id']}.x")
        self.protocol_error(body, -32021, extensions=[])

    def test_a_client_with_another_extension_gets_no_task(self):
        patch_modem(self, FakeModem())
        patch_xai(self, FakeXai())

        async def body(client):
            return await client.call_tool("make_call", CALL)
        started = self.value(self.run_client(body, extensions=[advertise("com.example/other")]))
        self.assertEqual(set(started), {"call_id", "status"})
        self.wait_until_over(started["call_id"])

    def test_a_task_runs_the_call_to_the_same_result_as_get_call_result(self):
        patch_modem(self, FakeModem())
        patch_xai(self, FakeXai(data={"time": "10:00", "topic": None}, unresolved=["topic"]))
        tasks = TasksClient()

        async def body(client):
            return await client.call_tool("make_call", CALL)
        result = self.run_client(body, extensions=[tasks])

        payload = self.value(result)
        self.assertEqual(result.structured_content, payload)
        self.assertEqual((payload["outcome"], payload["data"], payload["unresolved"]),
                         ("done", {"time": "10:00", "topic": None}, ["topic"]))
        self.assertEqual(payload, self.value(self.call("get_call_result", {"call_id": payload["call_id"]})))
        handle = tasks.handles[0]
        self.assertEqual((handle["resultType"], handle["status"]), ("task", "working"))
        self.assertTrue(handle["taskId"].startswith(payload["call_id"] + "."))

    def test_a_task_survives_the_client_that_started_it(self):
        patch_modem(self, FakeModem())
        patch_xai(self, FakeXai(data={"time": "10:00", "topic": None}, unresolved=["topic"]))
        task_id = self.start_task()["taskId"]
        call_id = task_id.rpartition(".")[0]
        self.wait_until_over(call_id)

        async def body(client):
            return await follow(client.session, task_id)
        task = self.run_client(body)

        self.assertEqual(task["status"], "completed")
        self.assertEqual(task["result"]["structuredContent"],
                         self.value(self.call("get_call_result", {"call_id": call_id})))

    def test_cancel_ends_the_call_and_the_task_is_cancelled(self):
        patch_modem(self, FakeModem())
        patch_xai(self, FakeXai(goodbye=False))
        task_id = self.start_task({"phone_number": NUMBER, "task": "Talk", "language": "ru", "max_seconds": 60})["taskId"]
        call_id = task_id.rpartition(".")[0]
        for _ in range(50):
            if self.value(self.call("get_call_status", {"call_id": call_id, "wait_seconds": 1}))["state"] == "in_call":
                break

        async def body(client):
            ack = await cancel_task(client.session, task_id)
            return ack, await follow(client.session, task_id), await cancel_task(client.session, task_id)
        ack, task, again = self.run_client(body)

        self.assertEqual(ack["resultType"], "complete")
        self.assertEqual((task["status"], task["statusMessage"]), ("cancelled", "cancelled: tasks/cancel"))
        self.assertNotIn("result", task)
        status = self.value(self.call("get_call_status", {"call_id": call_id}))
        self.assertEqual((status["state"], status["final_status"]), ("ended", "cancelled"))
        self.assertEqual(again["resultType"], "complete")

    def test_update_is_acknowledged_since_nothing_is_ever_outstanding(self):
        _, task_id = self.call_dir("in_call")

        async def body(client):
            return wire(await client.session.request(UPDATE, UpdateTaskParams(task_id=task_id, input_responses={
                "never": {"action": "accept", "content": {}}})))
        self.assertEqual(check("UpdateTaskResult", self.run_client(body))["resultType"], "complete")

    def test_refused_calls_are_plain_tool_errors_without_a_task(self):
        for name, code, lock in (("policy", "policy_denied", None), ("busy", "modem_busy", "call other")):
            with self.subTest(name):
                args = {**CALL, "phone_number": "+48111111111"} if lock is None else CALL
                if lock:
                    with ModemLock(lock):
                        result = self.start_task(args)
                else:
                    result = self.start_task(args)
                self.error(result, code)
        self.assertEqual(list(self.tmp.glob("calls/*/task.json")), [])

    def test_a_dead_worker_completes_the_task_with_a_tool_error(self):
        _, task_id = self.call_dir("in_call", pid=dead_pid())

        async def body(client):
            return await get_task(client.session, task_id)
        task = self.run_client(body)

        self.assertEqual(task["status"], "completed")
        self.assertTrue(task["result"]["isError"])
        self.assertTrue(task["result"]["content"][0]["text"].startswith("internal_error: "))

    def test_a_failed_call_reports_its_coded_error_but_never_a_path(self):
        for name, error, expected in (("eio", "modem_not_ready: the modem cannot be reached (EIO)", "modem_not_ready: "),
                                      ("raw", "OSError: [Errno 5] /dev/ttyUSB2", "internal_error: ")):
            with self.subTest(name):
                directory, task_id = self.call_dir(name)
                write_status(directory, {"call_id": directory.name, "state": "failed", "final_status": "failed",
                                         "end_reason": f"error: {error}", "error": error})

                async def body(client):
                    return await get_task(client.session, task_id)
                task = self.run_client(body)

                text = task["result"]["content"][0]["text"]
                self.assertEqual(task["status"], "completed")
                self.assertTrue(text.startswith(expected), text)
                self.assertEqual(task["result"]["structuredContent"]["error"], text)
                self.assertNotIn("/dev", json.dumps(task))

    def test_a_call_stuck_past_the_ttl_fails_with_a_json_rpc_error(self):
        _, task_id = self.call_dir("in_call")
        with mock.patch.object(mcp_tasks, "TTL_MS", 0):
            time.sleep(0.01)

            async def body(client):
                return await get_task(client.session, task_id)
            task = self.run_client(body)
        self.assertEqual((task["status"], task["error"]["code"]), ("failed", -32603))

    def test_unknown_expired_and_forged_task_ids_are_invalid_params(self):
        _, task_id = self.call_dir("ended", final_status="completed")
        call_id = task_id.rpartition(".")[0]
        for bad in ("nope", "", f"{call_id}.wrong", call_id, f"../{call_id}.x", "2026-01-01_00-00-00_none.x"):
            for request in (get_task, cancel_task):
                with self.subTest(bad=bad, request=request.__name__):
                    async def body(client):
                        return await request(client.session, bad)
                    self.assertIn("Task not found", self.protocol_error(body, -32602))

        async def body(client):
            return await get_task(client.session, task_id)
        with mock.patch.object(mcp_tasks, "TTL_MS", 0):
            time.sleep(0.01)
            self.assertIn("Task has expired", self.protocol_error(body, -32602))


if __name__ == "__main__":
    unittest.main()
