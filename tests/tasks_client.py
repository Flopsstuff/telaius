"""A client side of the MCP Tasks extension for the tests: declares it and follows a task to its end."""
import asyncio
import json
from pathlib import Path
from typing import Literal

from jsonschema import Draft202012Validator
from mcp.client.extension import ClientExtension, ResultClaim
from mcp_types import CallToolResult, Result
from pydantic import ConfigDict

from telaius.mcp_tasks import CANCEL, GET, IDENTIFIER, TaskParams

# Copied unchanged from https://github.com/modelcontextprotocol/ext-tasks, schema/2026-07-28/schema.json
# at commit 09781e83a0ff0367b7df591ceb21ad9562d0e229 (released snapshots are immutable there).
SCHEMA_FILE = Path(__file__).parent / "fixtures" / "ext-tasks-2026-07-28.schema.json"
SCHEMA_SHA256 = "bf30afb7ac251e3e22c037b7a685f60ef6603031b5484c0d08b1fa0bbe86d460"
FINAL = ("completed", "failed", "cancelled")


def check(definition, message):
    """Raise unless `message` is a valid `definition` of the ext-tasks 2026-07-28 JSON Schema."""
    schema = json.loads(SCHEMA_FILE.read_text())
    Draft202012Validator({"$schema": schema["$schema"], "$defs": schema["$defs"],
                          "$ref": f"#/$defs/{definition}"}).validate(message)
    return message


class CreateTaskResult(Result):
    model_config = ConfigDict(extra="allow")
    result_type: Literal["task"]


def wire(model):
    return model.model_dump(by_alias=True, mode="json", exclude_none=True)


async def get_task(session, task_id):
    return check("GetTaskResult", wire(await session.request(GET, TaskParams(task_id=task_id))))


async def cancel_task(session, task_id):
    return check("CancelTaskResult", wire(await session.request(CANCEL, TaskParams(task_id=task_id))))


async def follow(session, task_id, timeout=60):
    """Poll tasks/get until the task is over; returns the last GetTaskResult."""
    for _ in range(int(timeout / 0.05)):
        task = await get_task(session, task_id)
        if task["status"] in FINAL:
            return task
        await asyncio.sleep(0.05)
    raise AssertionError(f"task {task_id} did not finish")


class TasksClient(ClientExtension):
    """Declares the extension; a plain `client.call_tool` then follows the task to its CallToolResult."""

    identifier = IDENTIFIER

    def __init__(self):
        self.handles = []

    def claims(self):
        return [ResultClaim(result_type="task", model=CreateTaskResult, resolve=self._resolve)]

    async def _resolve(self, handle, ctx):
        self.handles.append(check("CreateTaskResult", wire(handle)))
        task = await follow(ctx.session, handle.model_extra["taskId"])
        if task["status"] != "completed":
            raise AssertionError(f"task ended {task['status']}: {task}")
        return CallToolResult.model_validate(task["result"])
