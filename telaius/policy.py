"""Outbound-call safety policy shared by the CLI and future integrations."""
import datetime as dt
import dataclasses
import json
import os
import re
from pathlib import Path
from zoneinfo import ZoneInfo

from telaius.errors import ConfigError, PolicyDenied

ALLOW = ("contacts", "any", "none")


def normalize_number(number):
    value = re.sub(r"[\s-]", "", number or "")
    if re.fullmatch(r"\d{9}", value):
        value = "+48" + value
    elif value.startswith("00"):
        value = "+" + value[2:]
    if not re.fullmatch(r"\+\d{7,15}", value):
        raise ConfigError("phone number must be E.164, 00-prefixed, or 9 Polish digits")
    return value


def _clock(value):
    try:
        hour, minute = map(int, value.split(":"))
        return dt.time(hour, minute)
    except (AttributeError, TypeError, ValueError) as error:
        raise ConfigError(f"invalid quiet-hours time {value!r}") from error


def in_quiet_hours(now, start="22:00", end="09:00"):
    current, start, end = now.timetz().replace(tzinfo=None), _clock(start), _clock(end)
    if start == end:
        return False
    return start <= current < end if start < end else current >= start or current < end


def from_config(config=None, calls_dir=None, environ=None):
    """Build policy with environment values overriding TOML policy values."""
    cfg = dict((config or {}).get("policy", {}))
    env = os.environ if environ is None else environ
    for old in ("TELAIUS_ALLOWLIST", "TELAIUS_ALLOW_ANY"):
        if env.get(old):
            raise ConfigError(f"{old} is gone; use TELAIUS_ALLOW = {' | '.join(ALLOW)}")
    if env.get("TELAIUS_ALLOW"):
        cfg["allow"] = env["TELAIUS_ALLOW"]
    for key in ("max_seconds", "calls_per_day", "sms_per_day", "timezone"):
        env_name = f"TELAIUS_POLICY_{key.upper()}"
        if env.get(env_name):
            cfg[key] = env[env_name]
    quiet = dict(cfg.get("quiet_hours", {}))
    if env.get("TELAIUS_POLICY_QUIET_START"):
        quiet["start"] = env["TELAIUS_POLICY_QUIET_START"]
    if env.get("TELAIUS_POLICY_QUIET_END"):
        quiet["end"] = env["TELAIUS_POLICY_QUIET_END"]
    cfg["quiet_hours"] = quiet
    policy = Policy(cfg, calls_dir)
    if policy.allow == "contacts":
        from telaius.contacts import from_config as contact_book  # contacts imports normalize_number
        policy.contacts = {c.number for c in contact_book(config).contacts}
    return policy


class Policy:
    def __init__(self, config=None, calls_dir=None, contacts=()):
        cfg = config or {}
        for old in ("allow_any", "allowlist"):
            if old in cfg:
                raise ConfigError(f"policy.{old} is gone; use policy.allow = {' | '.join(ALLOW)}")
        self.allow = cfg.get("allow", "contacts")
        if self.allow not in ALLOW:
            raise ConfigError(f"policy.allow must be one of {', '.join(ALLOW)}")
        self.contacts = set(contacts)  # numbers in the contact book, used by allow = "contacts"
        self.max_seconds = int(cfg.get("max_seconds", 300))
        self.calls_per_day = int(cfg.get("calls_per_day", 20))
        self.sms_per_day = int(cfg.get("sms_per_day", 20))
        self.timezone = cfg.get("timezone", "Europe/Warsaw")
        quiet = cfg.get("quiet_hours", {})
        self.quiet_start = quiet.get("start", "22:00")
        self.quiet_end = quiet.get("end", "09:00")
        self.calls_dir = Path(calls_dir or "calls")

    def allows(self, number):
        return self.allow == "any" or (self.allow == "contacts" and number in self.contacts)

    def _check_destination(self, number):
        if not self.allows(number):
            raise PolicyDenied("calls and SMS are turned off (policy.allow = none)" if self.allow == "none"
                               else "the number is not in the contact book (policy.allow = contacts)")

    def check_call(self, number, max_seconds, now=None):
        number = normalize_number(number)
        self._check_destination(number)
        now = now or dt.datetime.now(ZoneInfo(self.timezone))
        if in_quiet_hours(now, self.quiet_start, self.quiet_end):
            raise PolicyDenied(f"calls are disabled during quiet hours {self.quiet_start}-{self.quiet_end}")
        prefix = now.strftime("%Y-%m-%d_")
        if self.calls_dir.exists() and sum(p.name.startswith(prefix) for p in self.calls_dir.iterdir()) >= self.calls_per_day:
            raise PolicyDenied(f"daily call limit ({self.calls_per_day}) reached")
        return number, min(float(max_seconds), self.max_seconds), float(max_seconds) > self.max_seconds

    def apply_call(self, spec, now=None):
        number, max_seconds, clipped = self.check_call(spec.number, spec.max_seconds, now)
        return dataclasses.replace(spec, number=number, max_seconds=max_seconds), clipped

    def check_sms(self, number, messages_dir, now=None):
        number = normalize_number(number)
        self._check_destination(number)
        now = now or dt.datetime.now(ZoneInfo(self.timezone))
        journal = Path(messages_dir) / "sms.jsonl"
        sent = 0
        if journal.exists():
            for line in journal.read_text().splitlines():
                try:
                    record = json.loads(line)
                    stamp = dt.datetime.fromisoformat(record["time"])
                except (ValueError, KeyError):
                    continue
                if record.get("direction") == "out" and stamp.astimezone(ZoneInfo(self.timezone)).date() == now.date():
                    sent += 1
        if sent >= self.sms_per_day:
            raise PolicyDenied(f"daily SMS limit ({self.sms_per_day}) reached")
        return number
