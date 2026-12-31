"""The MCP server: `telaius-mcp`, phone calls and SMS as tools for AI agents, over stdio or HTTP.

A thin layer over the same core as the CLI: calls run in the background worker (make_call returns
at once and the call outlives the client), and the outbound policy and the modem lock are the
ones the CLI uses. Over stdio, stdout carries only the MCP protocol; logs always go to stderr.
`telaius-mcp --http` serves Streamable HTTP behind a bearer token instead; see telaius.mcp_http.

Tool failures are MCP tool errors (isError) whose text is `<code>: <reason>`, with one of CODES:

- invalid_input: an argument fails the tool's schema, a bad result_schema or call_id, a config error
- policy_denied: the policy does not allow the number, quiet hours, or a policy limit
- modem_busy: another call, SMS or modem tool holds the modem
- modem_not_ready: no modem, no SIM or network, or an I/O error talking to it
- call_not_found: no call with this call_id
- contact_not_found: no contact with this id, name or alias in the contact book
- internal_error: anything else (the worker did not start, a crash); details only in the log

Reasons never carry file system paths; the full error goes to the stderr log.

A client that declares the MCP Tasks extension gets make_call as a task; see telaius.mcp_tasks.
"""
import argparse
import asyncio
import contextlib
import json
import logging
import time
from typing import Annotated, Literal

from pydantic import Field, ValidationError

from telaius import contacts
from telaius.callspec import CallSpec
from telaius.callstore import find_call, list_calls as stored_calls, read_spec, read_status, request_cancel
from telaius.config import calls_path, env_value, load_config, setting
from telaius.contacts import from_config as contact_book
from telaius.errors import CODES, CallNotFound, ConfigError, ContactNotFound, ModemBusy, TelaiusError, public_error
from telaius.logs import setup
from telaius.policy import from_config, normalize_number
from telaius.prompts import LANGS
from telaius.sms import list_sms as read_inbox, send_sms as submit_sms
from telaius.status import modem_status
from telaius.worker import start_call

try:
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
    from mcp.types import CallToolResult, TextContent
except ImportError as error:  # the SDK is the optional extra telaius[mcp]
    raise SystemExit(f"telaius-mcp needs the MCP SDK: pip install 'telaius[mcp]' ({error})") from error

from telaius import mcp_http
from telaius.mcp_tasks import Tasks  # imports the SDK, so only after the check above

TERMINAL = ("ended", "failed")
POLL = 0.25  # seconds between status.json reads while get_call_status waits

log = logging.getLogger("telaius.mcp")

INSTRUCTIONS = """\
Telaius places real phone calls and sends real SMS through a mobile modem.

- A call is asynchronous: make_call returns a call_id at once while the call runs in the
  background. Follow it with get_call_status (wait_seconds long-polls for the next change), then
  read the outcome with get_call_result once the state is `ended` or `failed`.
- This server exists to make calling and texting easy. When asked to call or text someone,
  look the contact up with this server's tools first rather than asking the user for a number,
  then use contacts lookup, make_call, send_sms and the status checks as the natural way to
  handle the request.
- Pass result_schema to get the answers as structured `data`; whatever the bot could not find out
  is listed in `unresolved` instead of being guessed.
- If your client supports the MCP Tasks extension, make_call returns a task instead; poll it
  with tasks/get until it is completed, and cancel it with tasks/cancel.
- Name the person with `contact` (an id, name or alias from list_contacts, e.g. "me" for the
  owner when the book has that alias) instead of a phone_number; Telaius fills in the number and
  the contact's default context. Each contact's `allowed` says whether the policy lets you call it.
- list_contacts also finds places by what they are ("barber", "swimming pool"). When no contact has
  the words, it returns the whole book in brief: choose by meaning, and ask when several fit.
- Change the contact book with add_contact, update_contact and remove_contact only when the owner
  asked for that change: the policy may allow calls to every contact. Never add a number just to
  get past policy_denied.
- Destinations are limited by the owner's policy (by default only contacts) and quiet hours; one
  modem serves one call or SMS at a time (modem_busy).
"""


def _failure(text):
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


def _invalid_fields(error):
    return "; ".join(f"{'.'.join(str(part) for part in item['loc']) or 'arguments'}: {item['msg']}"
                     for item in error.errors())


class TelaiusServer(MCPServer):
    """The SDK puts `Error executing tool <name>: ` before every tool error; here the code comes first."""

    async def call_tool(self, name, arguments, context=None):
        try:
            return await super().call_tool(name, arguments, context)
        except UnexpectedToolError:
            log.exception("tool %s crashed", name)
            return _failure("internal_error: the tool failed unexpectedly; see the server log")
        except ToolError as error:
            cause = error.__cause__
            if isinstance(cause, ValidationError):
                text = f"invalid_input: {_invalid_fields(cause)}"
            elif isinstance(cause, ToolError):
                text = str(cause)
            else:  # an unknown tool name
                text = f"invalid_input: {error}"
            log.info("tool %s failed: %s", name, text)
            return _failure(text)


server = TelaiusServer("telaius", instructions=INSTRUCTIONS,
                        extensions=[Tasks(lambda: _calls_dir(), lambda *args: _call_result(*args))])

Language = Literal[tuple(LANGS)]


@contextlib.contextmanager
def _tool_errors():
    try:
        yield
    except ToolError:
        raise
    except TelaiusError as error:
        text = public_error(error, "the server log")
        if not text.endswith(f": {error}"):  # the client does not see all of it
            log.error("%s: %s", error.code, error)
        raise ToolError(text) from error
    except ValueError as error:  # includes json.JSONDecodeError
        raise ToolError(f"invalid_input: {error}") from error
    except OSError as error:
        log.error("modem I/O failed: %s", error)
        raise ToolError(public_error(error, "the server log")) from error

def _calls_dir():
    return calls_path(load_config())


def _destination(cfg, contact, phone_number):
    """(number, Contact or None) for exactly one of `contact` and `phone_number`."""
    if (contact is None) == (phone_number is None):
        raise ConfigError("pass either contact or phone_number, not both or neither")
    book = contact_book(cfg)
    if contact is not None:
        found = book.get(contact)
        return found.number, found
    return phone_number, book.by_number(normalize_number(phone_number))


def _active_call(root):
    return next((c["call_id"] for c in stored_calls(root, limit=5) if c.get("state") not in TERMINAL), None)


def _make_call(contact, phone_number, task, callee, context, constraints, language, formal, voice, max_seconds,
               result_schema):
    cfg = load_config()
    root = calls_path(cfg)
    defaults = cfg.get("call", cfg)
    number, person = _destination(cfg, contact, phone_number)
    if person:
        callee = callee or person.name
        context = person.context if context is None else context
    spec = CallSpec(number=number, task=task, callee=callee, context=context, constraints=constraints,
                    lang=language, formal=formal, contact=person.id if person else None,
                    voice=voice or setting("voice", defaults.get("voice", "rex"), cfg),
                    audio=setting("audio", defaults.get("audio", "auto"), cfg),
                    max_seconds=float(max_seconds if max_seconds is not None
                                      else setting("max_seconds", defaults.get("max_seconds", 120), cfg)),
                    result_schema=result_schema)
    active = _active_call(root)
    if active:
        raise ModemBusy(f"call {active} is still running; wait for it or end it first")
    directory = start_call(spec, root, from_config(cfg, root))
    return {"call_id": directory.name, "status": read_status(directory)["state"]}


@server.tool()
async def get_modem_status() -> dict:
    """Health of the modem: SIM, operator, network (LTE/GSM), signal, IMS (VoLTE), relay, and whether
    it is busy with a call. While a call runs the modem is not queried and `busy` is true."""
    with _tool_errors():
        return await asyncio.to_thread(modem_status)


Contact = Annotated[str | None, Field(description=(
    "Who to reach: an id, name or alias from list_contacts; Telaius fills in the number. "
    "Pass this or phone_number"))]


@server.tool()
async def list_contacts(
    query: Annotated[str | None, Field(description=(
        "A name or what it is, e.g. 'Anna' or 'barber': words from the id, name, aliases or context, any case; "
        "omit for all"))] = None,
) -> dict:
    """The owner's contact book: id, name, aliases, number, default context, and `allowed`, whether
    the owner's policy lets Telaius call or text this contact. When nothing matches the query,
    `contacts` is empty and `all_contacts` is the whole book in brief, to choose from by meaning."""
    with _tool_errors():
        cfg = load_config()
        policy = from_config(cfg, calls_path(cfg))
        book = contact_book(cfg)
        found = book.search(query)
        result = {"contacts": [{**c.to_dict(), "allowed": policy.allows(c.number)} for c in found]}
        if book.contacts and not found:
            result["note"] = ("No contact has these words. all_contacts is the whole book: use the one that is meant "
                              "by it, ask the user when several fit, and say so when none does.")
            result["all_contacts"] = [{"id": c.id, "name": c.name, "aliases": list(c.aliases), "context": c.context}
                                      for c in book.contacts]
        return result


def _edit_contact(edit, *args, **fields):
    cfg = load_config()
    contact = edit(cfg, *args, **fields)
    return {"contact": {**contact.to_dict(), "allowed": from_config(cfg, calls_path(cfg)).allows(contact.number)}}


ContactRef = Annotated[str, Field(description="An id, name or alias from list_contacts")]


@server.tool()
async def add_contact(
    id: Annotated[str, Field(description="Short stable id: a-z, 0-9, _ and -, e.g. 'petya'; it cannot be changed later")],
    name: Annotated[str, Field(description="The person or place, as the owner calls it")],
    number: Annotated[str, Field(description="E.164 number, e.g. +48123456789")],
    aliases: Annotated[list[str] | None, Field(description=(
        "Other names, and for a place the everyday words for what it is, e.g. 'парикмахерская', 'barber'"))] = None,
    context: Annotated[str | None, Field(description="Short default context for calls, e.g. 'Flop's friend'")] = None,
) -> dict:
    """Add someone to the owner's contact book, only at the owner's request: the policy may allow calls
    to every contact. Returns the saved contact. Refused when the number, or a name, is already there."""
    with _tool_errors():
        return await asyncio.to_thread(_edit_contact, contacts.add, id=id, name=name, number=number,
                                       aliases=aliases or [], context=context)


@server.tool()
async def update_contact(
    contact: ContactRef,
    name: Annotated[str | None, Field(description="New name")] = None,
    number: Annotated[str | None, Field(description="New E.164 number")] = None,
    aliases: Annotated[list[str] | None, Field(description=(
        "The full new list of aliases: it replaces the old one, [] removes them all"))] = None,
    context: Annotated[str | None, Field(description="New default context; an empty string removes it")] = None,
) -> dict:
    """Change a contact, only at the owner's request; fields that are not passed stay as they are.
    Returns the saved contact."""
    with _tool_errors():
        changes = {key: value for key, value in (("name", name), ("number", number), ("aliases", aliases),
                                                 ("context", context)) if value is not None}
        if not changes:
            raise ConfigError("nothing to change: pass name, number, aliases or context")
        return await asyncio.to_thread(_edit_contact, contacts.update, contact, **changes)


@server.tool()
async def remove_contact(contact: ContactRef) -> dict:
    """Remove a contact from the book, only at the owner's request, and return what was removed.
    Its past calls stay."""
    with _tool_errors():
        removed = await asyncio.to_thread(contacts.remove, load_config(), contact)
        return {"removed": removed.to_dict()}


@server.tool()
async def make_call(
    task: Annotated[str, Field(description="What the call must achieve, in plain words")],
    language: Annotated[Language, Field(description="Language of the call")],
    contact: Contact = None,
    phone_number: Annotated[str | None, Field(description=(
        "E.164 number, e.g. +48123456789, when the person is not in the contact book; the "
        "owner's policy may allow only contacts. Pass this or contact"))] = None,
    callee: Annotated[str | None, Field(description=(
        "Who is called, e.g. 'Anna, Flop's colleague'; default the contact's name"))] = None,
    context: Annotated[str | None, Field(description=(
        "Facts the bot may use in the call; default the contact's default context"))] = None,
    constraints: Annotated[str | None, Field(description="Hard limits: what the bot must not promise or disclose")] = None,
    formal: Annotated[bool, Field(description="True for companies and institutions: question first, formal address")] = False,
    voice: Annotated[str | None, Field(description="xAI voice (rex, leo, sal, eve, ara); default from config")] = None,
    max_seconds: Annotated[float | None, Field(gt=0, description="Talk time limit; the owner's policy caps it")] = None,
    result_schema: Annotated[dict | None, Field(description=(
        "JSON Schema with type 'object' (up to 4 KB) describing what to find out; the bot fills it in "
        "and get_call_result returns it as `data`, with unknown fields null and listed in `unresolved`"))] = None,
) -> dict:
    """Start a phone call in the background and return {call_id, status} at once.

    The call is asynchronous: follow it with get_call_status and read the outcome with
    get_call_result. Call only people who agreed to it; the bot introduces itself as the owner's AI
    assistant. Closing this client does not end the call; use end_call for that."""
    with _tool_errors():
        return await asyncio.to_thread(_make_call, contact, phone_number, task, callee, context, constraints, language,
                                       formal, voice, max_seconds, result_schema)


@server.tool()
async def get_call_status(
    call_id: str,
    wait_seconds: Annotated[float, Field(ge=0, le=60, description=(
        "Wait up to this long for the state to change (long-poll); 0 returns at once"))] = 0,
) -> dict:
    """Where a call is now: state (created, dialing, ringing, in_call, reporting, ended, failed),
    final_status once it is over (completed, no_answer, busy, cancelled, failed), end_reason,
    times and error."""
    with _tool_errors():
        directory = find_call(call_id, _calls_dir())
        status = read_status(directory)
        seen = (status.get("state"), status.get("final_status"))
        deadline = time.monotonic() + wait_seconds
        while status.get("state") not in TERMINAL and time.monotonic() < deadline:
            await asyncio.sleep(POLL)
            status = read_status(directory)
            if (status.get("state"), status.get("final_status")) != seen:
                break
        status.pop("pid", None)
        return status


def _call_result(call_id, include_transcript):
    directory = find_call(call_id, _calls_dir())
    status = read_status(directory)
    result_file = directory / "result.json"
    if status.get("state") not in TERMINAL or not result_file.exists():
        return {"call_id": call_id, "contact": status.get("contact"), "ready": status.get("state") in TERMINAL, "state": status.get("state"),
                "final_status": status.get("final_status"), "outcome": None, "summary": None, "data": None,
                "unresolved": [], "end_reason": status.get("end_reason"), "error": status.get("error")}
    record = json.loads(result_file.read_text())
    audio, transcript = record.get("audio_file"), directory / "transcript.txt"
    output = {"call_id": call_id, "contact": record.get("contact"), "ready": True, "state": status.get("state"),
              "final_status": record.get("final_status"), "outcome": record.get("outcome"),
              "summary": record.get("summary"), "data": record.get("data"),
              "unresolved": record.get("unresolved", []), "end_reason": record.get("end_reason"),
              "duration_s": record.get("duration_s"), "network": record.get("network"),
              "recording": str(directory / audio) if audio else None,
              "transcript_file": str(transcript) if transcript.exists() else None}
    if include_transcript:
        output["transcript"] = record.get("transcript", [])
    return output


@server.tool()
async def get_call_result(
    call_id: str,
    include_transcript: Annotated[bool, Field(description="Also return the turns of the conversation")] = False,
) -> dict:
    """The outcome of a finished call: outcome (done, partial, failed, no_task), summary for the
    owner, `data` filled by the result_schema, `unresolved`, end_reason, duration, network, and the
    paths of the recording and transcript. While the call still runs, `ready` is false."""
    with _tool_errors():
        return await asyncio.to_thread(_call_result, call_id, include_transcript)


@server.tool()
async def end_call(call_id: str) -> dict:
    """End a running call politely: the bot hangs up and still reports its result. Ending a call that
    is already over is not an error."""
    with _tool_errors():
        directory = find_call(call_id, _calls_dir())
        before = request_cancel(directory, "cancelled: end_call")
        return {"ok": True, "state": read_status(directory).get("state"), "was_running": before.get("state") not in TERMINAL}


def _brief(directory, status):
    try:
        spec = read_spec(directory)
    except (CallNotFound, ConfigError, ValueError):
        spec = None
    return {"call_id": status.get("call_id", directory.name), "contact": status.get("contact"),
            "state": status.get("state"),
            "final_status": status.get("final_status"), "end_reason": status.get("end_reason"),
            "started_at": status.get("started_at"), "ended_at": status.get("ended_at"),
            "callee": spec.callee if spec else None, "task": spec.task if spec else None}


def _contact_id(cfg, contact):
    """The id for a list_calls filter; an id no longer in the book still finds its old calls."""
    try:
        return contact_book(cfg).get(contact).id
    except ContactNotFound:
        return contact


@server.tool()
async def list_calls(
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
    contact: Annotated[str | None, Field(description="Only calls to this contact (id, name or alias)")] = None,
) -> dict:
    """The most recent calls, newest first, in brief; `contact` keeps the calls to one contact."""
    with _tool_errors():
        cfg = load_config()
        root = calls_path(cfg)
        wanted = None if contact is None else _contact_id(cfg, contact)
        return {"calls": [_brief(root / c.get("call_id", ""), c) for c in stored_calls(root, limit, wanted)]}


def _send_sms(contact, phone_number, text):
    cfg = load_config()
    number, _ = _destination(cfg, contact, phone_number)
    return submit_sms(number, text, cfg)


@server.tool()
async def send_sms(
    text: Annotated[str, Field(min_length=1, description="Message text; Cyrillic, Polish and long texts are fine")],
    contact: Contact = None,
    phone_number: Annotated[str | None, Field(description=(
        "E.164 number when the person is not in the contact book; the owner's policy may "
        "allow only contacts. Pass this or contact"))] = None,
) -> dict:
    """Send an SMS and return {ok, parts, message_refs}. Long or non-Latin texts go as several parts."""
    with _tool_errors():
        result = await asyncio.to_thread(_send_sms, contact, phone_number, text)
        return {key: value for key, value in result.items() if value is not None}


@server.tool()
async def list_sms(
    unread_only: Annotated[bool, Field(description="Only messages not read before")] = False,
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
) -> dict:
    """Received SMS, newest first, with long messages joined from their parts.

    Telaius archives incoming SMS and frees the SIM in the background, so a message that is no longer
    on the SIM is still listed (`on_sim` false, `id` null). `unread_only` returns each message once.
    """
    with _tool_errors():
        return {"messages": await asyncio.to_thread(read_inbox, unread_only, False, None, limit)}


def _port(text):
    port = int(text)
    if not 0 < port < 65536:
        raise ValueError(text)
    return port


def _arguments(argv=None):
    parser = argparse.ArgumentParser(prog="telaius-mcp", description="Telaius MCP server (stdio by default)")
    parser.add_argument("--http", action="store_true",
                        help=f"serve Streamable HTTP at {mcp_http.PATH} instead of stdio; needs {mcp_http.TOKEN_ENV}")
    parser.add_argument("--host", default=env_value("TELAIUS_MCP_HOST", mcp_http.DEFAULT_HOST),
                        help="address to listen on with --http (TELAIUS_MCP_HOST, default %(default)s)")
    parser.add_argument("--port", type=_port, default=env_value("TELAIUS_MCP_PORT", str(mcp_http.DEFAULT_PORT)),
                        help="port to listen on with --http (TELAIUS_MCP_PORT, default %(default)s)")
    return parser.parse_args(argv)


def main(argv=None):
    args = _arguments(argv)
    setup()
    if not args.http:
        server.run("stdio")
        return
    try:
        token = mcp_http.load_token()
    except mcp_http.TokenError as error:
        raise SystemExit(f"telaius-mcp: {error}") from None
    asyncio.run(mcp_http.serve(server, token, args.host, args.port))


if __name__ == "__main__":
    main()
