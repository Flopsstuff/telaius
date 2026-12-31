"""The incoming SMS archive in messages/inbox/, and the archiver that frees the SIM.

A message leaves the SIM only after it is in the archive: written to a temporary file, synced,
renamed into place, the directory synced, and read back. Just before `AT+CMGD` the slot is read
again and must still hold the same PDU, because the modem gives a freed index to the next message.

A message is identified by the SHA-256 of its raw PDUs, never by its SIM index or by
sender/time/text. Two byte-identical PDUs on the SIM at the same time are two copies.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from telaius.config import env_value, load_config, messages_path
from telaius.errors import ModemBusy, TelaiusError
from telaius.lock import BACKGROUND, ModemLock
from telaius.logs import log
from telaius.modem import IF_AT, AtChannel, close_modem, open_modem, open_port
from telaius.sms import decode_deliver, join_messages

VERSION = 1
RECEIVED = (0, 1)  # REC UNREAD, REC READ; stored and draft messages (2, 3) are never touched
STATUS_FILE = "archiver.json"


@dataclass(frozen=True)
class Slot:
    storage: str
    index: int
    stat: int
    pdu: str

    @property
    def digest(self):
        return hashlib.sha256(bytes.fromhex(self.pdu)).hexdigest()


def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def clean_pdu(text):
    return re.sub(r"\s+", "", text).upper()


def private_dirs(messages_dir):
    """messages/ and messages/inbox/ as 0700 and the journal as 0600, whatever umask made them."""
    messages_dir = Path(messages_dir)
    inbox = messages_dir / "inbox"
    for directory in (messages_dir, inbox):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(directory, 0o700)
    for name in ("sms.jsonl", STATUS_FILE):
        if (messages_dir / name).exists():
            os.chmod(messages_dir / name, 0o600)
    return inbox


def atomic_write(path, data):
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as target:
            target.write(data)
            target.flush()
            os.fsync(target.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _usage(response):
    match = re.search(r"\+CPMS:\s*(?:\"[A-Z]+\",)?(\d+),(\d+)", response)
    return {"used": int(match.group(1)), "total": int(match.group(2))} if match else None


def _ok(response):
    return "OK" in response and "ERROR" not in response


def parse_cmgl(storage, response):
    lines = [line.strip() for line in response.splitlines() if line.strip()]
    slots = []
    for position, line in enumerate(lines):
        match = re.match(r"\+CMGL:\s*(\d+),(\d+),", line)
        if match and position + 1 < len(lines) and re.fullmatch(r"[0-9A-Fa-f]+", lines[position + 1]):
            slots.append(Slot(storage, int(match.group(1)), int(match.group(2)), clean_pdu(lines[position + 1])))
    return slots


def parse_cmgr(response):
    lines = [line.strip() for line in response.splitlines() if line.strip()]
    for position, line in enumerate(lines[:-1]):
        if line.startswith("+CMGR:") and re.fullmatch(r"[0-9A-Fa-f]+", lines[position + 1]):
            return clean_pdu(lines[position + 1])
    return None


def scan(at, storages):
    """Every received message in `storages`, and how full each storage is."""
    if not _ok(at.send("AT+CMGF=0")):
        raise RuntimeError("AT+CMGF=0 failed")
    original = re.search(r'\+CPMS:\s*"([A-Z]+)"', at.send("AT+CPMS?"))
    slots, usage = [], {}
    try:
        for storage in storages:
            reply = at.send(f'AT+CPMS="{storage}"')
            if not _ok(reply):
                continue
            usage[storage] = _usage(reply)
            listed = at.send("AT+CMGL=4", wait=20)
            if not _ok(listed):
                raise RuntimeError(f"AT+CMGL=4 failed in {storage}")
            slots += [slot for slot in parse_cmgl(storage, listed) if slot.stat in RECEIVED]
    finally:
        if original:
            at.send(f'AT+CPMS="{original.group(1)}"')
    return slots, usage


def _stamp(text):
    try:
        return dt.datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None


def group(slots, now, orphan_hours):
    """(units to archive, slots of incomplete multipart messages left on the SIM)."""
    units, series = [], {}
    for slot in sorted(slots, key=lambda item: (item.storage, item.index)):
        try:
            message = decode_deliver(slot.pdu)
        except (IndexError, UnicodeError, ValueError) as error:
            units.append({"kind": "undecodable", "slots": [slot], "error": str(error)})
            continue
        concat = message["concat"]
        if not concat or concat["total"] <= 1:
            units.append({"kind": "sms", "slots": [slot], "messages": [message]})
            continue
        key = (message["sender"], concat["ref"], concat["total"])
        series.setdefault(key, {}).setdefault(concat["seq"], []).append((slot, message))
    waiting = []
    for (_, _, total), by_seq in series.items():
        wanted = range(1, total + 1)
        copies = min(len(by_seq.get(seq, [])) for seq in wanted)
        for copy in range(copies):
            parts = [by_seq[seq][copy] for seq in wanted]
            units.append({"kind": "sms", "slots": [slot for slot, _ in parts],
                          "messages": [message for _, message in parts]})
        rest = [part for seq, items in by_seq.items() for part in (items[copies:] if seq in wanted else items)]
        if not rest:
            continue
        stamps = [_stamp(message["timestamp"]) for _, message in rest]
        oldest = min((stamp for stamp in stamps if stamp), default=None)
        if oldest and now - oldest >= dt.timedelta(hours=orphan_hours):
            rest.sort(key=lambda part: part[1]["concat"]["seq"])
            units.append({"kind": "orphan_parts", "slots": [slot for slot, _ in rest],
                          "messages": [message for _, message in rest]})
        else:
            waiting += [slot for slot, _ in rest]
    return units, waiting


def unit_key(unit):
    return hashlib.sha256("\n".join(slot.digest for slot in unit["slots"]).encode()).hexdigest()


def record_for(unit, key, copy, now):
    messages = unit.get("messages") or []
    first = messages[0] if messages else {}
    parts = [{"pdu": slot.pdu, "storage": slot.storage, "index": slot.index,
              "seq": (message.get("concat") or {}).get("seq") if message else None}
             for slot, message in zip(unit["slots"], messages or [None] * len(unit["slots"]))]
    record = {"version": VERSION, "kind": unit["kind"], "key": key, "copy": copy,
              "sender": first.get("sender"), "timestamp": first.get("timestamp"),
              "text": "".join(message["text"] for message in messages) if messages else None,
              "encoding": first.get("encoding"), "parts": parts,
              "unread": any(slot.stat == 0 for slot in unit["slots"]),
              "archived_at": now.isoformat(), "deleted_at": None}
    if unit["kind"] == "undecodable":
        record["error"] = unit["error"]
    return record


class Inbox:
    """The archive directory: one JSON file per message copy, 0600, in a 0700 directory."""

    def __init__(self, messages_dir):
        self.messages_dir = Path(messages_dir)
        self.path = self.messages_dir / "inbox"

    def prepare(self):
        private_dirs(self.messages_dir)
        return self

    def records(self):
        output = []
        if not self.path.exists():
            return output
        for path in sorted(self.path.glob("*.json")):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(record, dict) and record.get("version") == VERSION:
                output.append((path, record))
        return output

    def by_key(self):
        index = {}
        for path, record in self.records():
            index.setdefault(record["key"], []).append((path, record))
        return index

    def name(self, record):
        day = (record.get("timestamp") or record["archived_at"])[:10]
        return f"{day}-{record['key'][:16]}-{record['copy']}.json"

    def write(self, record, path=None):
        path = Path(path) if path else self.path / self.name(record)
        atomic_write(path, json.dumps(record, ensure_ascii=False, indent=2) + "\n")
        return path

    def create(self, record):
        path = self.path / self.name(record)
        if path.exists():
            raise FileExistsError(f"archive file {path.name} already exists")
        return self.write(record, path)


def _verified(path, record):
    try:
        stored = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (stored.get("key") == record["key"]
            and [part["pdu"] for part in stored.get("parts", [])] == [part["pdu"] for part in record["parts"]])


class Archiver:
    """One pass over the SIM: archive what is new, then (if allowed) delete what is archived."""

    def __init__(self, inbox, at, storages=("SM", "ME"), delete=False, orphan_hours=24, now=None):
        self.inbox, self.at = inbox, at
        self.storages, self.delete, self.orphan_hours = tuple(storages), delete, orphan_hours
        self.now = now or now_utc()
        self.current = None
        self.errors = []

    def _select(self, storage):
        if self.current != storage:
            if not _ok(self.at.send(f'AT+CPMS="{storage}"')):
                raise RuntimeError(f'AT+CPMS="{storage}" failed')
            self.current = storage

    def _still_there(self, slot):
        self._select(slot.storage)
        return parse_cmgr(self.at.send(f"AT+CMGR={slot.index}", wait=10)) == slot.pdu

    def _remove(self, slots):
        """Delete `slots` only when each one still holds its archived PDU; all or nothing at the check."""
        if not all(self._still_there(slot) for slot in slots):
            self.errors.append("a slot changed after the scan; left on the SIM")
            return False
        for slot in slots:
            self._select(slot.storage)
            if not _ok(self.at.send(f"AT+CMGD={slot.index}")):
                raise RuntimeError(f"AT+CMGD={slot.index} failed in {slot.storage}")
        return True

    def run(self):
        self.inbox.prepare()
        slots, usage = scan(self.at, self.storages)
        self.current = None
        units, waiting = group(slots, self.now, self.orphan_hours)
        known = self.inbox.by_key()
        claimed = {}
        archived = deleted = 0
        for unit in units:
            key = unit_key(unit)
            copies = known.get(key, [])
            pending = next((item for item in copies if item[1]["deleted_at"] is None and item[0] not in claimed), None)
            try:
                if pending:
                    path, record = pending
                else:
                    record = record_for(unit, key, len(copies), self.now)
                    path = self.inbox.create(record)
                    known.setdefault(key, []).append((path, record))
                    archived += 1
                claimed[path] = unit["slots"]
                if not _verified(path, record_for(unit, key, record["copy"], self.now)):
                    self.errors.append(f"{path.name} does not match the SIM; nothing deleted")
                    continue
                if self.delete and self._remove(unit["slots"]):
                    for slot in unit["slots"]:
                        if usage.get(slot.storage):
                            usage[slot.storage]["used"] -= 1
                    record = {**record, "deleted_at": now_utc().isoformat()}
                    self.inbox.write(record, path)
                    claimed[path] = []
                    deleted += 1
            except (OSError, RuntimeError) as error:
                self.errors.append(f"{type(error).__name__}: {error}")
        return {"archived": archived, "deleted": deleted, "units": len(units),
                "waiting_parts": len(waiting), "sim": usage, "errors": list(self.errors),
                "resident": claimed, "waiting": waiting}


def import_journal(messages_dir, now=None):
    """Bring received messages from sms.jsonl and the first one-off export into the archive, once.

    Each becomes a `journal` record keyed by sender/time/text; a message already archived from
    its PDU, or imported before, is skipped, so a second run adds nothing.
    """
    now = now or now_utc()
    inbox = Inbox(messages_dir).prepare()
    seen = {(record.get("sender"), record.get("timestamp"), record.get("text"))
            for _, record in inbox.records()}
    sources = []
    journal = Path(messages_dir) / "sms.jsonl"
    if journal.exists():
        for line in journal.read_text(encoding="utf-8").splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if item.get("direction") == "in":
                sources.append(((item.get("number"), item.get("received_at"), item.get("text")), None))
    legacy = []
    for path in sorted(inbox.path.glob("*.json")):
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(item, dict) and "version" not in item and {"sender", "received_at", "text"} <= item.keys():
            sources.append(((item["sender"], item["received_at"], item["text"]), path))
            legacy.append(path)
    imported = 0
    for identity, _ in sources:
        if identity in seen:
            continue
        sender, timestamp, text = identity
        key = hashlib.sha256(json.dumps(list(identity), ensure_ascii=False).encode()).hexdigest()
        record = {"version": VERSION, "kind": "journal", "key": key, "copy": 0, "sender": sender,
                  "timestamp": timestamp, "text": text, "encoding": None, "parts": [], "unread": False,
                  "archived_at": now.isoformat(), "deleted_at": None}
        path = inbox.create(record)
        if not _verified(path, record):
            raise OSError(f"{path.name} did not read back")
        seen.add(identity)
        imported += 1
    for path in legacy:
        path.unlink()
    return {"imported": imported, "converted_legacy_files": len(legacy)}


def settings(config):
    section = config.get("sms_archive", {})
    flag = env_value("TELAIUS_SMS_ARCHIVE_DELETE")
    delete = flag.lower() in ("1", "true", "yes", "on") if flag is not None else bool(section.get("delete", False))
    return {"delete": delete, "storages": tuple(section.get("storages", ("SM", "ME"))),
            "orphan_hours": float(section.get("orphan_hours", 24)),
            "warn_percent": float(section.get("warn_percent", 80)),
            "stale_minutes": float(section.get("stale_minutes", 60))}


def read_status(messages_dir):
    try:
        return json.loads((Path(messages_dir) / STATUS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _alarms(status, options, now):
    alarms = []
    for storage, usage in (status.get("sim") or {}).items():
        if usage and usage["total"] and usage["used"] * 100 >= options["warn_percent"] * usage["total"]:
            alarms.append(f"{storage} is {usage['used']}/{usage['total']} full")
    since = _stamp(status.get("last_success_at") or status.get("first_run_at"))
    if since and now - since > dt.timedelta(minutes=options["stale_minutes"]):
        alarms.append(f"no successful pass since {since.isoformat()}")
    if status.get("consecutive_errors", 0) >= 3:
        alarms.append(f"{status['consecutive_errors']} passes in a row had errors")
    return alarms


def archive_once(config=None, delete=None, now=None):
    """One archiver pass with its status record; the background timer runs this."""
    config = load_config() if config is None else config
    options = settings(config)
    if delete is not None:
        options["delete"] = delete
    messages_dir = messages_path(config)
    inbox = Inbox(messages_dir).prepare()
    now = now or now_utc()
    status = read_status(messages_dir)
    status.setdefault("first_run_at", now.isoformat())
    status.update({"last_run_at": now.isoformat(), "delete_enabled": options["delete"], "last_errors": []})
    try:
        with ModemLock(BACKGROUND, background_wait=0):
            dev = open_modem()
            try:
                at = AtChannel(open_port(dev, IF_AT), echo=False)
                result = Archiver(inbox, at, options["storages"], options["delete"], options["orphan_hours"], now).run()
            finally:
                close_modem(dev, [IF_AT])
    except ModemBusy as error:
        status.update({"result": "busy", "detail": str(error)})
    except (TelaiusError, OSError, RuntimeError) as error:
        status.update({"result": "error", "detail": f"{type(error).__name__}: {error}",
                       "errors_total": status.get("errors_total", 0) + 1,
                       "consecutive_errors": status.get("consecutive_errors", 0) + 1})
    else:
        errors = result["errors"]
        status.update({"result": "partial" if errors else "ok", "detail": None, "last_errors": errors,
                       "sim": result["sim"], "waiting_parts": result["waiting_parts"],
                       "last_success_at": now.isoformat(),
                       "archived_total": status.get("archived_total", 0) + result["archived"],
                       "deleted_total": status.get("deleted_total", 0) + result["deleted"],
                       "last_pass": {"archived": result["archived"], "deleted": result["deleted"]},
                       "errors_total": status.get("errors_total", 0) + len(errors),
                       "consecutive_errors": status.get("consecutive_errors", 0) + 1 if errors else 0})
    status["alarms"] = _alarms(status, options, now)
    atomic_write(Path(messages_dir) / STATUS_FILE, json.dumps(status, ensure_ascii=False, indent=2) + "\n")
    for alarm in status["alarms"]:
        log.warning("sms archive: %s", alarm)
    return status


def archive_status(config=None, now=None):
    config = load_config() if config is None else config
    status = read_status(messages_path(config))
    if status:
        status["alarms"] = _alarms(status, settings(config), now or now_utc())
    return status or {"result": None, "detail": "the archiver has not run yet", "alarms": []}


def _sort_key(item):
    stamp = _stamp(item.get("timestamp"))
    return stamp.timestamp() if stamp else float("-inf")


def list_messages(messages_dir, at, options, unread=False, limit=None, now=None):
    """Received messages, newest first: the archive, plus multipart messages still incomplete on the SIM."""
    inbox = Inbox(messages_dir)
    result = Archiver(inbox, at, options["storages"], False, options["orphan_hours"], now).run()
    resident = result["resident"]
    records = inbox.records()
    from_pdu = {(r.get("sender"), r.get("timestamp"), r.get("text")) for _, r in records if r["kind"] != "journal"}
    output = []
    for path, record in records:
        if record["kind"] == "journal" and (record["sender"], record["timestamp"], record["text"]) in from_pdu:
            continue
        ids = [f"{slot.storage}:{slot.index}" for slot in resident.get(path, [])]
        item = {"id": ids[0] if ids else None, "ids": ids, "archive_id": path.stem, "kind": record["kind"],
                "sender": record["sender"], "timestamp": record["timestamp"], "text": record["text"],
                "encoding": record["encoding"], "unread": record["unread"], "on_sim": bool(ids),
                "complete": record["kind"] in ("sms", "journal"), "_path": path}
        if record["kind"] == "undecodable":
            item["error"] = record.get("error")
        output.append(item)
    waiting = []
    for slot in result["waiting"]:
        waiting.append({**decode_deliver(slot.pdu), "id": f"{slot.storage}:{slot.index}",
                        "storage": slot.storage, "index": slot.index, "unread": slot.stat == 0})
    for message in join_messages(waiting):
        output.append({"id": message["ids"][0], "ids": message["ids"], "archive_id": None, "kind": "sms",
                       "sender": message["sender"], "timestamp": message["timestamp"], "text": message["text"],
                       "encoding": message["encoding"], "unread": message["unread"], "on_sim": True,
                       "complete": False, "missing": message.get("missing", [])})
    output.sort(key=_sort_key, reverse=True)
    if unread:
        output = [item for item in output if item["unread"]]
    if limit is not None:
        output = output[:limit]
    for item in output:
        path = item.pop("_path", None)
        if unread and path:
            record = json.loads(path.read_text(encoding="utf-8"))
            inbox.write({**record, "unread": False}, path)
    return output
