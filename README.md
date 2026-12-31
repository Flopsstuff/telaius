# Telaius

![Telaius](assets/telaius.jpg)

Self-hosted outbound telephone calling for AI agents: a SIMCom SIM7600G-H modem places a real mobile call, and the xAI Realtime voice API holds the conversation. See [docs/TELAIUS_CONCEPT.md](docs/TELAIUS_CONCEPT.md) for the vision, [docs/HARDWARE_NOTES.md](docs/HARDWARE_NOTES.md) for what is proven on real hardware, and [docs/VOLTE_NOTES.md](docs/VOLTE_NOTES.md) for IMS/VoLTE findings.

**Status:** M0 (USB call + two-way audio) and M1 (live AI conversation) work through the `telaius` CLI, with SMS and Russian/Polish/English calls. M2 (agent integration): the `telaius-mcp` MCP server works end to end: an agent on the Pi delegated a live call with `result_schema` and got the filled `data`, and sent an SMS through it.

## Setup

Requires Python 3.11+. Linux uses the kernel's `option` and `qmi_wwan` devices; macOS uses the
raw libusb fallback (`brew install libusb`). `adb` is also needed to install the optional 16 kHz relay.

```bash
python3 -m venv .venv
.venv/bin/pip install -e .        # or -e '.[mcp]' for the MCP server
cp .env.example .env   # gitignored; fill in XAI_API_KEY, optionally TELAIUS_VOICE
```

### Linux device setup

On Linux, Telaius automatically uses the stable SimTech links for USB interfaces 2 and 4:

```text
/dev/serial/by-id/*SimTech*-if02-port0  # AT commands
/dev/serial/by-id/*SimTech*-if04-port0  # call PCM
/dev/cdc-wdm0                          # QMI
```

The user must belong to `dialout`. Install the included udev rule to grant `dialout` access to
`cdc-wdm` and keep ModemManager away from this modem, then unplug/replug it:

```bash
sudo usermod -aG dialout "$USER"
sudo install -m 0644 udev/99-telaius.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules
# log out/in if dialout was just added, then reconnect the modem
```

If ModemManager is already managing the modem, stop it before the first reconnect
(`sudo systemctl disable --now ModemManager`) or rely on the installed ignore rule. Set
`TELAIUS_TRANSPORT=tty` to require kernel devices or `TELAIUS_TRANSPORT=usb` to force the raw
libusb fallback. Automatic mode prefers kernel devices when they are present.

## CLI

The package installs one `telaius` command. Global `--json` may appear before or after the
subcommand; it writes exactly one JSON document to stdout while logs stay on stderr.

```bash
.venv/bin/telaius status --json
.venv/bin/telaius call +48XXXXXXXXX --task "Ask about opening hours" --callee "shop"
.venv/bin/telaius call +48XXXXXXXXX --detach --audio auto
.venv/bin/telaius calls list
.venv/bin/telaius calls show CALL_ID --transcript
.venv/bin/telaius calls wait CALL_ID --timeout 180
.venv/bin/telaius calls end CALL_ID
.venv/bin/telaius probe --lang ru --voice rex
.venv/bin/telaius call +48XXXXXXXXX --lang en --voice eve --max-seconds 120
.venv/bin/telaius at ATI AT+CPIN? AT+CPSI?
.venv/bin/telaius qmi status
.venv/bin/telaius qmi mbn-list
.venv/bin/telaius relay status
.venv/bin/telaius relay install
.venv/bin/telaius sms send +48XXXXXXXXX "Hello from Telaius"
.venv/bin/telaius sms send +48XXXXXXXXX --file message.txt
.venv/bin/telaius sms list --all-storages
.venv/bin/telaius sms read SM:12
.venv/bin/telaius sms delete SM:12
```

`call` accepts `--task`, `--callee`, `--context`, `--constraints`, `--lang`, `--voice`,
`--formal`, `--audio auto|usb|relay`, `--max-seconds`, and `--result-schema FILE.json`.
`auto` tries the 16 kHz relay and switches the live xAI session and modem audio to USB if no
relay frames arrive. When the relay is unavailable, this detection adds up to three seconds of
silence before the USB path starts.

Exit codes are `0` success, `1` operational/configuration error, `2` usage, `3` modem busy, `4`
policy denied, and `5` modem missing or not ready. `call` and `calls wait` return `10` for no
answer or busy.

### Configuration and policy

Copy `telaius.example.toml` to the gitignored `telaius.toml`, or select a path with
`TELAIUS_CONFIG`. Secrets stay in `.env`; `TELAIUS_ENV_FILE` selects that file. Command flags
override `TELAIUS_*` environment values, which override TOML and built-in defaults.

`policy.allow` says who may be called and texted: `"contacts"` (the default) only the numbers in
the contact book, `"any"` every number, `"none"` nobody. Policy also enforces the daily call
limit, timezone-aware quiet hours, and a hard duration ceiling. Numbers may be E.164, start with
`00`, or contain nine Polish digits; spaces and hyphens are ignored.

Environment overrides for policy: `TELAIUS_ALLOW`, `TELAIUS_POLICY_MAX_SECONDS`, `TELAIUS_POLICY_CALLS_PER_DAY`,
`TELAIUS_POLICY_SMS_PER_DAY`, `TELAIUS_POLICY_TIMEZONE`, `TELAIUS_POLICY_QUIET_START` and
`TELAIUS_POLICY_QUIET_END`. `TELAIUS_MAX_SECONDS` only sets the default call length; the policy
ceiling still clips it. A relative `calls_dir` is resolved from the repository root.

### SMS

SMS uses PDU mode and the same modem lock and `policy.allow` as calls. GSM-7 is used
when possible, including the extension characters `{ } [ ] ~ \\ ^ | €`; all other text
uses UCS2. Long messages are split with 160/153 GSM-7 or 70/67 UCS2 limits and reassembled
from concatenation headers when listed.

`sms send` also accepts `--file FILE`; use `--file -` or text `-` for stdin. Sent messages are
journaled in gitignored `messages/sms.jsonl`, which supplies the daily SMS policy counter. The
limit counts submitted messages, not their encoded parts; one concatenated message consumes one
daily allowance.

Incoming SMS are kept in the private, gitignored archive `messages/inbox/` (one 0600 JSON file
per message, raw PDUs included). A systemd timer runs `telaius sms archive` every two minutes; with
`[sms_archive] delete = true` it frees the SIM slots of archived messages, so the SIM does not fill
up. [docs/SMS_ARCHIVE.md](docs/SMS_ARCHIVE.md) has the setup, what it deletes and what it never
deletes, and how to recover.

`sms list` first archives what is new on the SIM (it never deletes) and then lists the archive,
newest first, including messages no longer on the SIM (`on_sim: false`, `id: null`) and long
messages still waiting for parts (`complete: false`, `missing`). `--unread` returns each message
once. IDs of messages still on the SIM include their storage (`SM:12` or `ME:4`); `sms read ID`
marks one modem entry read, and `sms delete ID|--read|--all` deletes explicitly.

```bash
.venv/bin/telaius sms archive --dry-run   # one pass, archive only
.venv/bin/telaius sms archive             # one pass as configured (what the timer runs)
.venv/bin/telaius sms archive --status    # SIM slots, last successful pass, errors, alarms
.venv/bin/telaius sms backfill            # once: import received messages from sms.jsonl
```

Each call writes `calls/<date>_<time>_<callee>/` (gitignored) with `call.mp3` (both sides, via ffmpeg; `call.wav` if ffmpeg is missing), a readable `transcript.txt` and `result.json`: outcome (`done` / `partial` / `failed` / `no_task` / `unknown`), summary for the owner, `data` and `unresolved` (see `result_schema` under MCP), end reason (`bot_goodbye`, `remote_hangup`, `max_duration`, `not_answered: …`, `cancelled`), network and the full transcript. The bot reports through its `end_call` tool. If the callee hangs up first, the bot is asked for the result afterwards (`report_result`).

### Following and ending a call while it runs

The call directory exists from the moment the call starts and holds `spec.json` (what was asked) and `status.json`, rewritten on every state change and every few seconds in between, so `elapsed` tells a running call from a stuck one:

```json
{ "call_id": "2026-11-15_12-30-00_masha", "contact": "masha", "state": "in_call", "final_status": null,
  "end_reason": null, "pid": 31337, "started_at": "…", "answered_at": "…", "elapsed": 42.5 }
```

`state` runs `created → dialing → ringing → in_call → reporting → ended`, or `failed` if the call never happened; `final_status` is `completed`, `no_answer`, `busy`, `cancelled` or `failed`. A detached call also writes `call.log`. If the worker process dies, readers see `failed` with `end_reason: "error: worker died"`. A call that fails on an error has `error: "<code>: <reason>"` (the codes of the [MCP](#mcp) error table below, no file system paths) and `end_reason: "error: <code>: <reason>"`; the full error goes to the log (stderr, and `call.log` for a detached call).

To end a call early, write the `cancel` flag file into its directory (any process can) or send `SIGTERM` to the worker. Either way the modem hangs up, the bot is asked for a result and the record is saved as usual:

```bash
echo "cancelled: owner" > calls/2026-11-15_12-30-00_masha/cancel
```

One modem means one operation at a time: a call, `telaius.at`, `telaius.calltest` and `telaius.qmi` take an exclusive lock (`$XDG_RUNTIME_DIR/telaius/modem.lock`, override with `TELAIUS_RUNTIME_DIR`), so a second one fails with `modem_busy: the modem is held by …` instead of disturbing the live call. The lock disappears with its holder, however it dies.

Logs go to stderr; stdout stays free for machine-readable output. `XAI_API_KEY` is read from the environment or from `.env` in the repository root — `TELAIUS_ENV_FILE` points at another file, which is what a separate worktree needs.

Prompts are config files in `prompts/`: `ru.toml` / `pl.toml` / `en.toml` hold each language's texts (free chat, intros incl. `intro_formal`, the `[task]` template with `constraints`, rules, recording facts, voice tags, gender lines and `[forms]`), `settings.toml` holds the owner's name, the bot name per voice gender (Telaius / Телайя / Telaya), voice genders, transcription hints and tool descriptions. The owner's call summary tool text stays in Russian for every language. Adding `prompts/<lang>.toml` adds a language to `--lang`. `TELAIUS_PROMPTS_DIR` points to another folder; `--prompt-file` replaces the prompt for one call.

Calls go to `calls/`, and test audio (`calltest`, `--no-call`) goes to `recordings/`; both are gitignored. Only call numbers whose owners agreed to be called by an AI assistant.

## MCP

`telaius-mcp` is an MCP server for AI agents, over stdio or [Streamable HTTP](#over-http), built on
the same core, policy and modem lock as the CLI. It needs the `mcp` extra (`pip install -e '.[mcp]'`, official MCP Python SDK
2.4.1 or newer 2.x). Tested with SDK 2.4.1, which negotiates MCP protocol `2026-07-28` with the SDK's
own client.
Add it to Claude Code:

```bash
claude mcp add telaius -- /path/to/telaius/.venv/bin/telaius-mcp
```

Other clients take the usual JSON config; `env` is optional and only needed when the settings
are not in the repository's `.env` / `telaius.toml`:

```json
{
  "mcpServers": {
    "telaius": {
      "command": "/path/to/telaius/.venv/bin/telaius-mcp",
      "env": { "TELAIUS_ENV_FILE": "/path/to/telaius/.env", "TELAIUS_CONFIG": "/path/to/telaius.toml" }
    }
  }
}
```

### Over HTTP

`telaius-mcp --http` serves MCP Streamable HTTP at `http://<host>:<port>/mcp` instead of stdio, so
an agent on another machine or outside a container can use it. It listens on `127.0.0.1:8787` by
default; `--host` / `--port` or `TELAIUS_MCP_HOST` / `TELAIUS_MCP_PORT` change that. Plain stdio
stays the default.

Every request needs `Authorization: Bearer <token>`; without it (or with another token) the answer
is `401` and the request never reaches the tools. The token is `TELAIUS_MCP_TOKEN` from the
environment or the gitignored `.env`, at least 32 printable characters without spaces. Without one
`telaius-mcp --http` exits with code 1 and does not listen. The token is never logged; refused
requests are logged with the client address only.

```bash
echo "TELAIUS_MCP_TOKEN=$(openssl rand -hex 32)" >> .env
.venv/bin/telaius-mcp --http                     # http://127.0.0.1:8787/mcp
claude mcp add --transport http telaius http://127.0.0.1:8787/mcp \
  --header "Authorization: Bearer <token>"
```

Other clients:

```json
{
  "mcpServers": {
    "telaius": {
      "type": "http",
      "url": "http://127.0.0.1:8787/mcp",
      "headers": { "Authorization": "Bearer <token>" }
    }
  }
}
```

The HTTP transport has no TLS. Bound to loopback, the SDK also checks the `Host` and `Origin`
headers against DNS rebinding; bound to any other address (as in Docker) only the token protects
it, so keep the port on a trusted network.

### Docker

The `Dockerfile` runs `telaius-mcp --http` in a container, with the modem passed through from the
host; `docker-compose.example.yml` is a ready configuration. The host still needs the udev rule
from [Linux device setup](#linux-device-setup) (ModemManager off the modem, `dialout` access to
`cdc-wdm`). The container needs:

- the devices: the `ttyUSB` nodes of SimTech USB interfaces 2 (AT, SMS) and 4 (call audio, also
  the 16 kHz relay) and `/dev/cdc-wdm0` (QMI). `ls -l /dev/serial/by-id/` shows which `ttyUSB` is
  which; `/dev/serial/by-id` itself is mounted read-only, because Telaius opens the stable links.
  The container user is in `dialout` (gid 20, as on Debian and Raspberry Pi OS hosts). After the
  modem is replugged, restart the container.
- `/config`, mounted read-only: `telaius.toml` (policy), `contacts.toml` and `.env` (`XAI_API_KEY`,
  `TELAIUS_MCP_TOKEN`). The server cannot change them; nothing secret is in the image
  (`.dockerignore` keeps `.env`, `telaius.toml`, `contacts.toml`, `calls/` and `messages/` out).
- two volumes: `/data/calls` (call records) and `/data/messages` (the SMS archive and the journal behind the daily
  SMS limit).

```bash
mkdir config && cp telaius.example.toml config/telaius.toml   # edit the policy
cp contacts.example.toml config/contacts.toml   # edit the contacts
printf 'XAI_API_KEY=...\nTELAIUS_MCP_TOKEN=%s\n' "$(openssl rand -hex 32)" > config/.env
cp docker-compose.example.yml docker-compose.yml               # check the ttyUSB numbers
docker compose up -d --build
docker compose logs -f
```

The modem lock lives inside the container (`/tmp/telaius`), so the host's `telaius` and
`telaius-mcp` do not see it: while the container runs, use the modem only through it.

The example publishes the port on `127.0.0.1` only. Inside the container the server listens on
`0.0.0.0:8787`; `init: true` reaps the detached call workers. Call records are read from the
volume, for example `docker compose exec telaius telaius calls list`. The relay itself is
installed on the module from the host (`telaius relay install`, which needs `adb`); the image has
no `adb`, so `relay.available` in `get_modem_status` reads `false` even when the relay runs. Calls
still use it: relay audio travels over interface 4, and `audio auto` tries it first.

### Tools

| tool | input | output |
|---|---|---|
| `get_modem_status` | — | the same as `telaius status --json` |
| `list_contacts` | optional `query` (words from the id, name, aliases, else also the context) | `{contacts: [{id, name, aliases, number, context, allowed}]}`; when nothing matches also `note` and `all_contacts`, the whole book in brief (no numbers), so the agent can choose by meaning |
| `add_contact` | `id`, `name`, `number`, optional `aliases`, `context` | `{contact: {…, allowed}}` as saved |
| `update_contact` | `contact` (id, name or alias) and what changes: `name`, `number`, `aliases` (the full new list), `context` (`""` removes it) | `{contact: {…, allowed}}` as saved |
| `remove_contact` | `contact` (id, name or alias) | `{removed: {…}}` |
| `make_call` | `contact` (id, name or alias) or `phone_number`, `task`, `language` (`ru`/`pl`/`en`), optional `callee`, `context`, `constraints`, `formal`, `voice`, `max_seconds`, `result_schema` | `{call_id, status}` at once |
| `get_call_status` | `call_id`, `wait_seconds` 0–60 (waits for the next state change) | `state`, `final_status`, `end_reason`, times, `error` |
| `get_call_result` | `call_id`, `include_transcript` (default false) | `contact`, `ready`, `outcome`, `summary`, `data`, `unresolved`, `end_reason`, `duration_s`, `network`, `recording` and `transcript_file` paths |
| `end_call` | `call_id` | `{ok, state, was_running}`; a finished call is not an error |
| `list_calls` | `limit`, optional `contact` (id, name or alias) | `{calls: [...]}`, newest first, in brief, each with its `contact` |
| `send_sms` | `contact` or `phone_number`, `text` | `{ok, parts, message_refs}` |
| `list_sms` | `unread_only`, `limit` | `{messages: [...]}` from the archive, long messages joined; `on_sim` false once freed from the SIM |

Calls are asynchronous: `make_call` starts the background worker (as `telaius call --detach`
does) and returns; closing the client does not end the call. The worker is started through a
launcher that exits at once, so it belongs to neither the client's process group nor its process
tree: an agent can call `make_call`, end its run (the runner kills what the run started), and
read the result later with `get_call_result` or `telaius calls show` from a new run. It still
runs in the caller's cgroup, so stopping the whole service that hosts the agent (for example
`systemctl --user stop` of its unit) does end the call; the record then reads `cancelled` or,
on SIGKILL, `failed` with `worker died`. A second `make_call` while a call
runs is `modem_busy`. Logs go to stderr; stdout carries only the protocol.

Failures are MCP tool errors (`isError: true`) whose single text item is `<code>: <reason>`, with
the code first (the server drops the SDK's usual `Error executing tool …` prefix), for example
`invalid_input: language: Input should be 'en', 'pl' or 'ru'`. These are all the codes:

| code | when |
|---|---|
| `invalid_input` | arguments that fail the tool's schema (wrong type or value, missing field, unknown tool), both or neither of `contact` and `phone_number`, an invalid `result_schema`, an invalid contact book, a `call_id` that is not the name of one call directory (`..`, `.`, empty, with `/` or `\`), an unreadable config |
| `policy_denied` | `policy.allow` does not let the number through, quiet hours, or another policy limit |
| `modem_busy` | another call, SMS or modem tool holds the modem |
| `modem_not_ready` | no modem, no SIM or network, or an I/O error talking to it (only the errno name, e.g. `EACCES`, is returned) |
| `call_not_found` | no call with this `call_id` |
| `contact_not_found` | no contact with this id, name or alias in the contact book |
| `internal_error` | anything else: the call worker did not start, an xAI failure, a crash |

Reasons never contain file system paths or the text of unexpected exceptions; the full error is in
the server's stderr log. Once a call has started, failures during the call (for example xAI) are
not tool errors: they show up in `get_call_status` / `get_call_result` as `final_status: failed`
with `end_reason: "error: <code>: <reason>"` and `error: "<code>: <reason>"` — the same codes, and
again without paths, for example `modem_not_ready: the modem cannot be reached (EACCES); see the
log` or `invalid_input: XAI_API_KEY is not set (environment or .env file)`. The full error is in the
call's `call.log`.

`result_schema` is a JSON Schema with `"type": "object"` (at most 4 KB and 8 levels deep; anything
else is `invalid_input`). It becomes the `data` parameter of the bot's `end_call` and
`report_result` tools, with every top-level field also allowing `null`; both tools always carry
`unresolved`, a list of what the call did not find out. The bot is told to fill `data` only with
what it heard and to answer `null` plus an `unresolved` item rather than guess. Example:

```json
{ "type": "object",
  "properties": { "time": { "type": "string", "description": "when he can talk tomorrow" },
                  "topic": { "type": "string" } },
  "required": ["time", "topic"] }
```

The same schema works from the CLI: `telaius call NUMBER --task "…" --result-schema schema.json`;
`result.json` then has `data` and `unresolved` as well.

### Contacts

The contact book lets an agent say "call me" instead of a number. It is the `[[contacts]]` array
in `contacts.toml` next to `telaius.toml` (gitignored; see `contacts.example.toml`; `contacts_file`
or `TELAIUS_CONTACTS_FILE` selects another path):

```toml
[[contacts]]
id = "owner"                       # stable: it is what call records and list_calls use
name = "Flop"
aliases = ["me", "я", "владелец"]  # any number of other names for the same person
number = "+48000000000"
context = "The owner of this phone. Speak informally."
```

`make_call` and `send_sms` take `contact` (an id, name or alias, any case) instead of
`phone_number`, and Telaius fills in the number. A call to a contact also gets the contact's name
as `callee` and its `context` as the call's context, unless the caller passes its own (an empty
`context` counts as its own). A call by `phone_number` to a number that is in the book is recorded
as that contact too. The contact id goes into the call's `spec.json`, `status.json` and
`result.json` (`contact`, `null` for a number outside the book), and `list_calls` with `contact`
returns only the calls to that contact; an id that is no longer in the book still finds its old
calls.

With `[policy] allow = "contacts"` the book is also the list of who may be called and texted, so
adding someone to it lets agents call them. Any other number is `policy_denied`; quiet hours and
daily limits apply to contacts as usual. `list_contacts` shows the outcome of `allow` as `allowed`.

Agents can edit the book with `add_contact`, `update_contact` and `remove_contact`; the CLI has no
such commands. Only the entry concerned is rewritten, so comments and other entries stay. The tools
tell agents to do this only at the owner's request, but nothing enforces it: with
`allow = "contacts"` an agent that adds a number can then call it. To rule that out, make the file
read-only for the server, as the Docker setup does by mounting `/config` read-only; the tools then
answer `invalid_input: the contact book cannot be written`.

Ids are 1–64 characters of `a-z`, `0-9`, `_` and `-`. Ids, names and aliases are one namespace,
compared without case and extra spaces: a key that two contacts share is a config error
(`invalid_input` from every tool that reads the book), so a name never resolves to the wrong
person. Keep `context` short; what an agent knows about a person belongs in the agent's own
memory, not in Telaius.

### Tasks (`io.modelcontextprotocol/tasks`)

The server implements the official MCP [Tasks extension](https://github.com/modelcontextprotocol/ext-tasks)
for `make_call`. Verified versions: MCP protocol `2026-07-28`, ext-tasks schema `2026-07-28`
(Stable), MCP Python SDK 2.4.1. The server advertises the extension in `server/discover`
(`capabilities.extensions["io.modelcontextprotocol/tasks"] = {}`).

To use it, the client declares the extension in the capabilities of its `tools/call` request
(`_meta["io.modelcontextprotocol/clientCapabilities"].extensions["io.modelcontextprotocol/tasks"] = {}`;
with the Python SDK, pass a `ClientExtension` with that identifier and a `ResultClaim` for
`resultType: "task"` to `Client(extensions=[...])`). Then:

- `make_call` returns a task handle (`resultType: "task"`, `taskId`, `status: "working"`, `ttlMs`,
  `pollIntervalMs`) instead of `{call_id, status}`. The `taskId` is `<call_id>.<random token>`.
- `tasks/get` returns the task: `working` while the call runs; `completed` with `result`, a
  `CallToolResult` whose `structuredContent` is the `get_call_result` payload (`data`,
  `unresolved`, …); `cancelled` after a cancel took effect. A call that failed (for example the
  worker died) is `completed` with `isError: true` and a `<code>: <reason>` text, as the spec
  requires for tool-level errors.
- `tasks/cancel` ends the call the same way as `end_call`; the task then reads `cancelled`.
- `tasks/update` is acknowledged; a call never asks the client for input.

The task state is the call's own `status.json` and `result.json`, plus `task.json` in the call
directory, so a task survives a restart of `telaius-mcp` and a reconnect of the client. A task
lives 24 hours (`ttlMs`): after that `tasks/get` answers `-32602` `Task has expired`, and a call
still not over by then is reported `failed` with a `-32603` error. An unknown or forged `taskId`
is `-32602` `Task not found`; a client that did not declare the extension gets `-32021` for
`tasks/*`. Without the extension, and for every other tool, nothing changes. Refused calls
(`policy_denied`, `modem_busy`, `invalid_input`) are the usual synchronous tool errors and create
no task.

## Tests

```bash
.venv/bin/python -m unittest discover -s tests
```

No modem and no network needed: whole calls run against a fake modem (AT and PCM ports, so the real
AT parsing and audio threads are exercised) and a fake xAI Realtime server — answered, unanswered,
busy, hung up by the callee, cancelled from outside, and a modem that is already in use.
The MCP server is tested through an in-process MCP client on the same fakes, and end to end over
stdio: the SDK's stdio client starts `python -m tests.mcp_stdio_server` (the real `telaius-mcp`
`main()` with the fake modem, fake xAI and the call worker in a thread, every `TELAIUS_*` path in a
temporary directory) and runs `list_tools`, `make_call` with `result_schema`, `get_call_status`,
`get_call_result`, `end_call`, `send_sms` and `list_sms`; a second stdio test runs `make_call` as a
task in one server process and reads the finished task back from a new one. `tests/test_mcp_http.py`
starts the same server with `--http` and runs a call and SMS through the SDK's Streamable HTTP
client with the token, checks that requests without it or with another one get `401`, that the
server does not start without a token, and that the token never appears in its log. Messages of the Tasks
extension are validated against the official ext-tasks `2026-07-28` JSON Schema, a copy of which
is in `tests/fixtures/` (its source commit and SHA-256 are in `tests/tasks_client.py`). Both need
the `mcp` extra; without it they are skipped. The end-to-end test alone:

```bash
.venv/bin/python -m unittest tests.test_mcp_stdio -v
```

CI (`.github/workflows/ci.yml`) runs the whole suite on Python 3.13 on Linux with the `mcp` extra.
