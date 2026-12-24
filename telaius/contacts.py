"""The contact book: `[[contacts]]` in contacts.toml, so an agent can say "call me" by name.

A contact maps a stable id, a name and aliases to one number, plus a default context for the bot.
Whether it may be called or texted is decided by the policy: `allow` ("contacts", "any" or
"none"), quiet hours and limits.

Ids, names and aliases are one namespace, compared case-insensitively: a key that would point at
two contacts is a config error, so a lookup never has to guess.
"""
import dataclasses
import re

from telaius.config import contacts_path, load_config, read_toml
from telaius.errors import ConfigError, ContactNotFound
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
            raise ContactNotFound(f"no contact {ref!r} in the contact book")
        return contact

    def by_number(self, number):
        """The contact with this number, if exactly one has it."""
        found = [c for c in self.contacts if c.number == number]
        return found[0] if len(found) == 1 else None

    def search(self, query=None):
        """Contacts whose id, name or an alias contains `query` (any case); all without one."""
        if not query or not query.strip():
            return list(self.contacts)
        query = _key(query)
        return [c for c in self.contacts if any(query in key for key in c.keys())]


def from_config(config=None):
    config = load_config() if config is None else config
    if "contacts" in config:
        raise ConfigError("[[contacts]] belongs in contacts.toml, not in telaius.toml")
    entries = read_toml(contacts_path(config)).get("contacts", [])
    if not isinstance(entries, list):
        raise ConfigError("contacts must be an array of tables ([[contacts]])")
    return ContactBook(entries)
