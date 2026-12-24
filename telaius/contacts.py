"""The contact book: `[[contacts]]` in contacts.toml, so an agent can say "call me" by name.

A contact maps a stable id, a name and aliases to one number, plus a default context for the bot.
Whether it may be called or texted is decided by the policy: `allow` ("contacts", "any" or
"none"), quiet hours and limits.

Ids, names and aliases are one namespace, compared case-insensitively: a key that would point at
two contacts is a config error, so a lookup never has to guess.

add, update and remove edit contacts.toml itself: only the entry concerned is rewritten, so the
owner's comments and the other entries stay as they are.
"""
import contextlib
import dataclasses
import fcntl
import json
import os
import re
import tempfile
import tomllib

from telaius.config import contacts_path, load_config, read_toml
from telaius.errors import ConfigError, ConfigFileError, ContactNotFound
from telaius.lock import lock_path
from telaius.policy import normalize_number

ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
FIELDS = {"id", "name", "aliases", "number", "context"}


def _key(text):
    return " ".join(text.split()).casefold()


@dataclasses.dataclass(frozen=True)
class Contact:
    id: str
    name: str
    number: str
    aliases: tuple = ()
    context: str = None

    def keys(self):
        return {_key(self.id), _key(self.name), *map(_key, self.aliases)}

    def to_dict(self):
        return {"id": self.id, "name": self.name, "aliases": list(self.aliases), "number": self.number,
                "context": self.context}


def _contact(entry, n):
    where = f"contacts[{n}]"
    if not isinstance(entry, dict):
        raise ConfigError(f"{where} must be a table")
    unknown = sorted(set(entry) - FIELDS)
    if unknown:
        raise ConfigError(f"{where}: unknown fields {', '.join(unknown)}")
    cid, name, aliases, context = entry.get("id"), entry.get("name"), entry.get("aliases", []), entry.get("context")
    if not isinstance(cid, str) or not ID.fullmatch(cid):
        raise ConfigError(f"{where}.id must be 1-64 of a-z, 0-9, _ and -, starting with a letter or digit")
    if not isinstance(name, str) or not name.strip():
        raise ConfigError(f"contact {cid}: name is required")
    if not isinstance(aliases, list) or not all(isinstance(a, str) and a.strip() for a in aliases):
        raise ConfigError(f"contact {cid}: aliases must be a list of non-empty strings")
    if context is not None and not isinstance(context, str):
        raise ConfigError(f"contact {cid}: context must be a string")
    try:
        number = normalize_number(entry.get("number") if isinstance(entry.get("number"), str) else None)
    except ConfigError as error:
        raise ConfigError(f"contact {cid}: {error}") from error
    return Contact(cid, name.strip(), number, tuple(a.strip() for a in aliases), context or None)


class ContactBook:
    def __init__(self, entries=()):
        self.contacts, self._by_key = [], {}
        for n, entry in enumerate(entries):
            contact = _contact(entry, n)
            for key in contact.keys():
                other = self._by_key.get(key)
                if other:
                    raise ConfigError(f"contacts {other.id} and {contact.id} share the name or alias {key!r}")
                self._by_key[key] = contact
            self.contacts.append(contact)

    def get(self, ref):
        """The contact whose id, name or alias is `ref` (any case)."""
        contact = self._by_key.get(_key(ref or ""))
        if not contact:
            raise ContactNotFound(f"no contact {ref!r} in the contact book; find the right one with list_contacts")
        return contact

    def by_number(self, number):
        """The contact with this number, if exactly one has it."""
        found = [c for c in self.contacts if c.number == number]
        return found[0] if len(found) == 1 else None

    def search(self, query=None):
        """Contacts with every word of `query` (any case) in their id, name and aliases, or, when there
        are none, in those and the context; all without a query."""
        if not query or not query.strip():
            return list(self.contacts)
        words = _key(query).split()

        def having(text):
            return [c for c in self.contacts if all(word in text(c) for word in words)]

        return having(lambda c: "\n".join(c.keys())) or having(
            lambda c: "\n".join([*c.keys(), _key(c.context or "")]))


def from_config(config=None):
    config = load_config() if config is None else config
    if "contacts" in config:
        raise ConfigError("[[contacts]] belongs in contacts.toml, not in telaius.toml")
    entries = read_toml(contacts_path(config)).get("contacts", [])
    if not isinstance(entries, list):
        raise ConfigError("contacts must be an array of tables ([[contacts]])")
    return ContactBook(entries)


HEADER = re.compile(r"\s*\[\[\s*contacts\s*\]\]\s*(#.*)?")


def _toml(value):
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(map(_toml, value)) + "]"
    # a JSON string is a TOML basic string, except that TOML also wants DEL escaped
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _render(contact):
    fields = {key: value for key, value in contact.to_dict().items() if value}
    return ["[[contacts]]", *(f"{key} = {_toml(value)}" for key, value in fields.items())]


def _blocks(lines):
    """The (start, end) lines of each entry, without the blank lines and comments after it."""
    starts = [n for n, line in enumerate(lines) if HEADER.fullmatch(line)]
    for start, end in zip(starts, [*starts[1:], len(lines)]):
        while not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#"):
            end -= 1
        yield start, end


@contextlib.contextmanager
def _editing(config):
    """(path, text, book) of the contact book, with other writers kept out until the end."""
    config = load_config() if config is None else config
    lock = lock_path().with_name("contacts.lock")
    try:
        lock.parent.mkdir(parents=True, exist_ok=True)
        with lock.open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            path = contacts_path(config).resolve()
            book = from_config(config)
            yield path, path.read_text(encoding="utf-8") if path.exists() else "", book
    except OSError as error:
        raise ConfigFileError(f"cannot write the contact book: {error}",
                              "the contact book cannot be written") from error


def _save(path, lines, expected):
    """Replace the file at once, and only when it reads back as exactly the `expected` contacts."""
    text = "\n".join(lines).strip("\n") + "\n"
    try:
        same = ContactBook(tomllib.loads(text).get("contacts", [])).contacts == expected
    except (tomllib.TOMLDecodeError, ConfigError):
        same = False
    if not same:
        raise ConfigError("the contact book is written in a way that cannot be edited automatically; edit it by hand")
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
            os.fchmod(out.fileno(), path.stat().st_mode & 0o777 if path.exists() else 0o600)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def _checked(contacts, changed):
    """`contacts` as a valid book in which no other contact has the number of `changed`."""
    book = ContactBook([c.to_dict() for c in contacts])
    other = next((c for c in book.contacts if c.number == changed.number and c.id != changed.id), None)
    if other:
        raise ConfigError(f"this number is already in the contact book as {other.id}")
    return book.contacts


def add(config, **fields):
    with _editing(config) as (path, text, book):
        contact = _contact(fields, len(book.contacts))
        contacts = _checked([*book.contacts, contact], contact)
        _save(path, [*text.rstrip().splitlines(), "", *_render(contact)], contacts)
        return contact


def update(config, ref, **changes):
    """Change the given fields of the contact `ref`; its id stays."""
    with _editing(config) as (path, text, book):
        old = book.get(ref)
        n = book.contacts.index(old)
        contact = _contact({**old.to_dict(), **changes}, n)
        contacts = _checked([*book.contacts[:n], contact, *book.contacts[n + 1:]], contact)
        _replace(path, text, n, _render(contact), contacts)
        return contact


def remove(config, ref):
    with _editing(config) as (path, text, book):
        contact = book.get(ref)
        n = book.contacts.index(contact)
        _replace(path, text, n, [], [c for c in book.contacts if c != contact])
        return contact


def _replace(path, text, n, entry, expected):
    lines = text.splitlines()
    blocks = list(_blocks(lines))
    if len(blocks) <= n:
        raise ConfigError("the contact book is written in a way that cannot be edited automatically; edit it by hand")
    start, end = blocks[n]
    if not entry and end < len(lines) and not lines[end].strip():
        end += 1  # the blank line that separated the removed entry from the next one
    _save(path, [*lines[:start], *entry, *lines[end:]], expected)
