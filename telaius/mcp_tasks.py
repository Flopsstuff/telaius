"""The MCP Tasks extension (`io.modelcontextprotocol/tasks`, ext-tasks 2026-07-28) for make_call.

A client that declares the extension on its `tools/call` gets a task handle for make_call instead
of {call_id, status}; it then polls `tasks/get` and may `tasks/cancel`. Any other tool, and any
client without the extension, gets the plain result. A refused call (policy, modem_busy, bad input)
is the same synchronous tool error either way: no task is created for it.

The task is the call: its state is read from the call's status.json and result.json, which the
detached worker writes, so a task outlives the server process and the client's connection.
calls/<id>/task.json holds the creation time and the random half of the task id; the id is
`<call_id>.<token>`, so it cannot be guessed from the call id (the spec requires unguessable ids).
"""
import asyncio
import hmac
import json
import logging
import os
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mcp._method import Method
from mcp.server.extension import Extension
from mcp.server.mcpserver import require_client_extension
from mcp.shared.exceptions import MCPError
from mcp_types import INTERNAL_ERROR, INVALID_PARAMS, CallToolResult, RequestParams, Result
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import ConfigDict

from telaius.callstore import STATUS_FILE, find_call, read_status, request_cancel
from telaius.errors import CallNotFound, ConfigError, TelaiusError

IDENTIFIER = "io.modelcontextprotocol/tasks"
EXT_TASKS_VERSION = "2026-07-28"
TASK_FILE = "task.json"
TERMINAL = ("ended", "failed")
TASK_TOOLS = ("make_call",)
TTL_MS = 24 * 3600 * 1000  # a call is minutes long; after a day its task is reported expired
POLL_INTERVAL_MS = 2000

log = logging.getLogger("telaius.mcp")


class TaskParams(RequestParams):
    task_id: str


class UpdateTaskParams(TaskParams):
    input_responses: dict[str, Any]


class TaskResult(Result):
    """Any of the tasks/* results; their fields are checked against the ext-tasks schema in the tests."""

    model_config = ConfigDict(extra="allow")


GET = Method("tasks/get", TaskParams, TaskResult, name_param="taskId")
UPDATE = Method("tasks/update", UpdateTaskParams, TaskResult, name_param="taskId")
CANCEL = Method("tasks/cancel", TaskParams, TaskResult, name_param="taskId")


def _iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _not_found(reason="Task not found"):
    return MCPError(code=INVALID_PARAMS, message=f"Failed to retrieve task: {reason}")


def create_task(directory):
    """Write task.json for the call in `directory`; returns the new task id."""
    token = secrets.token_urlsafe(16)
    record = {"token": token, "created": time.time()}
    tmp = directory / f"{TASK_FILE}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(record))
    os.replace(tmp, directory / TASK_FILE)
    return f"{directory.name}.{token}"


def locate(task_id, root):
    """The call directory and task record for `task_id`, or the spec's -32602 error."""
    call_id, _, token = task_id.rpartition(".")
    try:
        directory = find_call(call_id, root)
        record = json.loads((directory / TASK_FILE).read_text())
    except (CallNotFound, ConfigError, OSError, ValueError):
        raise _not_found() from None
    if not isinstance(record, dict) or not hmac.compare_digest(str(record.get("token", "")), token):
        raise _not_found()
    return Path(directory), record


def _public_error(status):
    """The failure of a call as `<code>: <reason>`, never with the path-bearing text of a raw exception."""
    if status.get("end_reason") == "error: worker died":
        return "internal_error: the call worker stopped unexpectedly; see the call log"
    from telaius.mcp_server import CODES

    error = status.get("error") or ""
    if error.split(":")[0] in CODES and "/" not in error:
        return error
    return "internal_error: the call failed; see the call log"


def tool_result(payload, status):
    """The CallToolResult a finished call's task carries: the get_call_result payload."""
    if status.get("state") == "failed":
        text = _public_error(status)
        payload = {**payload, "error": text, "end_reason": f"error: {text}"}
        return {"content": [{"type": "text", "text": text}], "structuredContent": payload, "isError": True}
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
            "structuredContent": payload, "isError": False}


def detailed_task(task_id, directory, record, call_result):
    """The DetailedTask for a call, as tasks/get returns it (without resultType)."""
    status = read_status(directory)
    files = [directory / STATUS_FILE, directory / "result.json"]
    updated = max([record["created"], *(f.stat().st_mtime for f in files if f.exists())])
    task = {"taskId": task_id, "createdAt": _iso(record["created"]), "lastUpdatedAt": _iso(updated),
            "ttlMs": TTL_MS, "pollIntervalMs": POLL_INTERVAL_MS}
    expired = (time.time() - record["created"]) * 1000 > TTL_MS
    state = status.get("state")
    if state not in TERMINAL:
        if expired:  # the spec lets a task past its TTL be failed; a call this old is stuck
            message = "the call did not finish within the task's time to live"
            return {**task, "status": "failed", "statusMessage": message,
                    "error": {"code": INTERNAL_ERROR, "message": message}}
        return {**task, "status": "working", "statusMessage": f"call {state}"}
    if expired:
        raise _not_found("Task has expired")
    if status.get("final_status") == "cancelled":
        return {**task, "status": "cancelled", "statusMessage": status.get("end_reason") or "cancelled"}
    result = tool_result(call_result(directory.name, False), status)
    return {**task, "status": "completed", "statusMessage": f"call {status.get('final_status')}", "result": result}


class Tasks(Extension):
    """`make_call` as a durable task for clients that declare `io.modelcontextprotocol/tasks`."""

    identifier = IDENTIFIER

    def __init__(self, calls_dir, call_result):
        self._calls_dir = calls_dir
        self._call_result = call_result

    def methods(self):
        return [GET.server_binding(self._get), UPDATE.server_binding(self._update),
                CANCEL.server_binding(self._cancel)]

    async def intercept_tool_call(self, params, ctx, call_next):
        result = await call_next(ctx)
        if (params.name not in TASK_TOOLS or not self._declared(ctx) or not isinstance(result, CallToolResult)
                or result.is_error):
            return result
        call_id = json.loads(result.content[0].text)["call_id"]
        try:
            task = await asyncio.to_thread(self._create, call_id)
        except (TelaiusError, OSError, ValueError):  # the call runs anyway; the client still gets its call_id
            log.exception("could not create a task for call %s", call_id)
            return result
        return {**task, "resultType": "task"}

    @staticmethod
    def _declared(ctx):
        """Only on a 2026-era request that carries the extension; a legacy wire cannot deliver a task."""
        capabilities = ctx.session.client_capabilities
        return (ctx.protocol_version in MODERN_PROTOCOL_VERSIONS and capabilities is not None
                and IDENTIFIER in (capabilities.extensions or {}))

    def _create(self, call_id):
        directory = find_call(call_id, self._calls_dir())
        task_id = create_task(directory)
        return detailed_task(task_id, *locate(task_id, self._calls_dir()), self._call_result)

    def _find(self, ctx, task_id):
        require_client_extension(ctx, IDENTIFIER)
        try:
            root = self._calls_dir()
        except ConfigError:
            raise MCPError(code=INTERNAL_ERROR, message="the server's config cannot be read; see the server log") from None
        return locate(task_id, root)

    async def _get(self, ctx, params):
        directory, record = self._find(ctx, params.task_id)
        try:
            task = await asyncio.to_thread(detailed_task, params.task_id, directory, record, self._call_result)
        except (TelaiusError, OSError, ValueError, KeyError):
            log.exception("task %s cannot be read", params.task_id)
            raise MCPError(code=INTERNAL_ERROR, message="the task cannot be read; see the server log") from None
        return TaskResult(**{**task, "resultType": "complete"})

    async def _update(self, ctx, params):
        # A call never asks the client for input, so no key is outstanding; the spec says to ignore them.
        self._find(ctx, params.task_id)
        return TaskResult(**{"resultType": "complete"})

    async def _cancel(self, ctx, params):
        directory, _ = self._find(ctx, params.task_id)
        await asyncio.to_thread(request_cancel, directory, "cancelled: tasks/cancel")
        return TaskResult(**{"resultType": "complete"})
