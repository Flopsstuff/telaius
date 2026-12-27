"""The contact book, and calling and texting by contact through the MCP server, on the fakes."""
import tests.hermetic  # noqa: F401

import json
import unittest
from unittest import mock

from telaius.contacts import ContactBook
from telaius.errors import ConfigError, ContactNotFound
from tests.fakes import FakeAtPort, FakeModem, FakeXai, patch_modem, patch_xai
from tests.test_mcp import NUMBER, Client, McpTestCase

OWNER = {"id": "owner", "name": "Flop", "aliases": ["я", "Владелец", "me"], "number": "+48 000 000 000",
         "context": "The owner. Speak informally."}
ANNA = {"id": "anna", "name": "Anna Nowak", "aliases": ["Ania"], "number": "111111111"}
CONFIG = """
[[contacts]]
id = "owner"
name = "Flop"
aliases = ["я", "владелец", "me"]
number = "+48000000000"
context = "The owner. Speak informally."

[[contacts]]
id = "anna"
name = "Anna Nowak"
aliases = ["Ania"]
number = "+48111111111"
"""


class ContactBookTests(unittest.TestCase):
    def setUp(self):
        self.book = ContactBook([OWNER, ANNA])

    def test_a_contact_is_found_by_id_name_or_alias_in_any_case(self):
        for ref in ("owner", "FLOP", "я", "владелец", " Me ", "anna  nowak", "ania"):
            with self.subTest(ref=ref):
                self.assertIn(self.book.get(ref).id, ("owner", "anna"))
        self.assertEqual(self.book.get("ВЛАДЕЛЕЦ").number, "+48000000000")

    def test_an_unknown_contact_is_contact_not_found(self):
        with self.assertRaises(ContactNotFound):
            self.book.get("Marek")

    def test_search_matches_part_of_any_key(self):
        self.assertEqual([c.id for c in self.book.search("an")], ["anna"])
        self.assertEqual([c.id for c in self.book.search("ЛАД")], ["owner"])
        self.assertEqual([c.id for c in self.book.search()], ["owner", "anna"])

    def test_search_falls_back_to_the_context_and_needs_every_word(self):
        pool = {"id": "orbita", "name": "Orbita", "number": "333333333", "context": "Basen, recepcja. Flop swims there."}
        book = ContactBook([OWNER, ANNA, pool])
        self.assertEqual([c.id for c in book.search("BASEN")], ["orbita"])
        self.assertEqual([c.id for c in book.search("basen orbita")], ["orbita"])
        self.assertEqual([c.id for c in book.search("nowak anna")], ["anna"])
        self.assertEqual([c.id for c in book.search("flop")], ["owner"], "a name wins over a mention in a context")
        self.assertEqual(book.search("basen anna"), [])

    def test_numbers_are_normalized_and_found_back(self):
        self.assertEqual(self.book.get("anna").number, "+48111111111")
        self.assertEqual(self.book.by_number("+48111111111").id, "anna")
        self.assertIsNone(self.book.by_number("+48222222222"))

    def test_a_key_shared_by_two_contacts_is_a_config_error(self):
        for other in ({**ANNA, "aliases": ["Me"]}, {**ANNA, "name": "flop"}, {**ANNA, "id": "owner"},
                      {**ANNA, "aliases": ["OWNER"]}):
            with self.subTest(other=other), self.assertRaises(ConfigError):
                ContactBook([OWNER, other])

    def test_invalid_entries_are_config_errors(self):
        for bad in ({**ANNA, "id": "Anna"}, {**ANNA, "id": ""}, {**ANNA, "name": " "}, {**ANNA, "number": "12"},
                    {**ANNA, "number": None}, {**ANNA, "aliases": "Ania"}, {**ANNA, "aliases": [""]},
                    {**ANNA, "context": 5}, {**ANNA, "allowed": True}, "anna"):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                ContactBook([bad])


@unittest.skipIf(Client is None, "the mcp extra is not installed")
class McpContactTests(McpTestCase):
    def setUp(self):
        super().setUp()
        (self.tmp / "contacts.toml").write_text(CONFIG)

    def spec_of(self, call_id):
        return json.loads((self.tmp / "calls" / call_id / "spec.json").read_text())

    def test_allowed_follows_the_policy(self):
        for allow, expected in (("contacts", True), ("any", True), ("none", False)):
            with self.subTest(allow=allow), mock.patch.dict("os.environ", {"TELAIUS_ALLOW": allow}):
                listed = self.value(self.call("list_contacts"))["contacts"]
                self.assertEqual({c["allowed"] for c in listed}, {expected})

    def test_contacts_left_in_the_main_config_are_a_config_error(self):
        (self.tmp / "telaius.toml").write_text(CONFIG)
        self.assertIn("contacts.toml", self.error(self.call("list_contacts"), "invalid_input"))

    def test_no_contacts_file_is_an_empty_book(self):
        (self.tmp / "contacts.toml").unlink()
        self.assertEqual(self.value(self.call("list_contacts"))["contacts"], [])

    def test_list_contacts_lists_and_searches_the_book(self):
        listed = self.value(self.call("list_contacts"))["contacts"]
        found = self.value(self.call("list_contacts", {"query": "ani"}))["contacts"]

        self.assertEqual([(c["id"], c["allowed"]) for c in listed], [("owner", True), ("anna", True)])
        self.assertEqual(listed[0]["aliases"], ["я", "владелец", "me"])
        self.assertEqual([c["id"] for c in found], ["anna"])

    def test_a_search_without_a_match_returns_the_book_in_brief(self):
        result = self.value(self.call("list_contacts", {"query": "парикмахерская"}))
        self.assertEqual(result["contacts"], [])
        self.assertEqual(result["all_contacts"][1], {"id": "anna", "name": "Anna Nowak", "aliases": ["Ania"],
                                                     "context": None})
        self.assertIn("note", result)
        self.assertEqual(set(self.value(self.call("list_contacts", {"query": "anna"}))), {"contacts"})

    def test_a_call_by_alias_gets_the_number_name_and_default_context(self):
        patch_modem(self, FakeModem())
        patch_xai(self, FakeXai())

        call_id = self.value(self.call("make_call", {"contact": "Я", "task": "Say hi", "language": "ru"}))["call_id"]
        self.wait_until_over(call_id)
        result = self.value(self.call("get_call_result", {"call_id": call_id}))
        spec = self.spec_of(call_id)
        directory = self.tmp / "calls" / call_id

        self.assertEqual((spec["number"], spec["callee"], spec["contact"]), (NUMBER, "Flop", "owner"))
        self.assertEqual(spec["context"], "The owner. Speak informally.")
        self.assertEqual(result["contact"], "owner")
        self.assertEqual(json.loads((directory / "result.json").read_text())["contact"], "owner")
        self.assertEqual(json.loads((directory / "status.json").read_text())["contact"], "owner")

    def test_the_callers_own_callee_and_context_win(self):
        patch_modem(self, FakeModem())
        patch_xai(self, FakeXai())
        call_id = self.value(self.call("make_call", {"contact": "owner", "task": "Ask", "language": "en",
                                                     "callee": "Flop, at work", "context": ""}))["call_id"]
        self.wait_until_over(call_id)

        spec = self.spec_of(call_id)
        self.assertEqual((spec["callee"], spec["context"]), ("Flop, at work", ""))

    def test_a_number_in_the_book_is_recorded_as_that_contact(self):
        patch_modem(self, FakeModem())
        patch_xai(self, FakeXai())
        call_id = self.value(self.call("make_call", {"phone_number": NUMBER, "task": "Ask",
                                                     "language": "en"}))["call_id"]
        self.wait_until_over(call_id)

        self.assertEqual(self.spec_of(call_id)["contact"], "owner")

    def test_allow_none_refuses_contacts_too(self):
        with mock.patch.dict("os.environ", {"TELAIUS_ALLOW": "none"}):
            self.error(self.call("make_call", {"contact": "Ania", "task": "Ask", "language": "pl"}), "policy_denied")
            self.error(self.call("send_sms", {"contact": "anna", "text": "x"}), "policy_denied")
        self.assertFalse((self.tmp / "calls").exists() and any((self.tmp / "calls").iterdir()))

    def test_unknown_contacts_and_both_or_neither_destination_are_refused(self):
        self.assertIn("Marek", self.error(self.call("make_call", {"contact": "Marek", "task": "x", "language": "ru"}),
                                          "contact_not_found"))
        self.error(self.call("make_call", {"contact": "me", "phone_number": NUMBER, "task": "x", "language": "ru"}),
                   "invalid_input")
        self.error(self.call("make_call", {"task": "x", "language": "ru"}), "invalid_input")
        self.error(self.call("send_sms", {"text": "x"}), "invalid_input")

    def test_a_broken_contact_book_is_invalid_input(self):
        (self.tmp / "contacts.toml").write_text(CONFIG.replace('id = "anna"', 'id = "owner"'))
        self.error(self.call("list_contacts"), "invalid_input")

    def test_list_calls_filters_by_contact(self):
        patch_modem(self, FakeModem(FakeAtPort(answer="NO CARRIER")))
        patch_xai(self, FakeXai())
        mine = self.value(self.call("make_call", {"contact": "me", "task": "Ask", "language": "en"}))["call_id"]
        self.wait_until_over(mine)
        (self.tmp / "contacts.toml").write_text(CONFIG.replace('"+48111111111"', '"+48222222222"'))
        other = self.value(self.call("make_call", {"contact": "anna", "task": "Ask", "language": "pl"}))["call_id"]
        self.wait_until_over(other)

        by_alias = self.value(self.call("list_calls", {"contact": "владелец"}))["calls"]
        by_id = self.value(self.call("list_calls", {"contact": "anna"}))["calls"]
        removed = self.value(self.call("list_calls", {"contact": "nobody"}))["calls"]
        everything = self.value(self.call("list_calls"))["calls"]

        self.assertEqual([(c["call_id"], c["contact"]) for c in by_alias], [(mine, "owner")])
        self.assertEqual([c["call_id"] for c in by_id], [other])
        self.assertEqual(removed, [])
        self.assertEqual({c["call_id"] for c in everything}, {other, mine})

    def test_send_sms_to_a_contact(self):
        modem = patch_modem(self, FakeModem(FakeAtPort()), modules=("telaius.sms",))

        sent = self.value(self.call("send_sms", {"contact": "me", "text": "Привет"}))

        self.assertTrue(sent["ok"])
        self.assertTrue(any(c.startswith("AT+CMGS=") for c in modem.at.commands))
        journal = (self.tmp / "messages" / "sms.jsonl").read_text().splitlines()
        self.assertEqual(json.loads(journal[-1])["number"], NUMBER)

    def book(self):
        return (self.tmp / "contacts.toml").read_text()

    def test_an_added_contact_is_saved_and_can_be_called_by_name(self):
        added = self.value(self.call("add_contact", {
            "id": "petya", "name": 'Петя "Кот" \\ Ко', "number": "222 222 222", "aliases": ["Пётр"],
            "context": "Друг.\nГоворит по-русски."}))["contact"]
        found = self.value(self.call("list_contacts", {"query": "пётр"}))["contacts"]

        self.assertEqual((added["number"], added["allowed"]), ("+48222222222", True))
        self.assertEqual(found, [added])
        self.assertEqual(added["context"], "Друг.\nГоворит по-русски.")
        self.assertTrue(self.book().startswith(CONFIG.strip()))

    def test_the_first_contact_creates_the_file(self):
        (self.tmp / "contacts.toml").unlink()
        self.value(self.call("add_contact", {"id": "petya", "name": "Петя", "number": "+48222222222"}))
        self.assertEqual([c["id"] for c in self.value(self.call("list_contacts"))["contacts"]], ["petya"])

    def test_an_update_changes_only_the_given_fields_and_keeps_comments(self):
        path = self.tmp / "contacts.toml"
        path.write_text("# my people\n" + CONFIG.replace("\n[[contacts]]\nid = \"anna\"",
                                                          "\n# from work\n[[contacts]]\nid = \"anna\""))
        changed = self.value(self.call("update_contact", {"contact": "Я", "aliases": ["me", "Босс"]}))["contact"]
        self.assertEqual((changed["id"], changed["name"], changed["number"], changed["aliases"], changed["context"]),
                         ("owner", "Flop", NUMBER, ["me", "Босс"], "The owner. Speak informally."))
        cleared = self.value(self.call("update_contact", {"contact": "me", "context": ""}))["contact"]
        self.assertIsNone(cleared["context"])
        self.assertIn("# my people\n", self.book())
        self.assertIn("# from work\n[[contacts]]\nid = \"anna\"", self.book())

    def test_a_removed_contact_is_gone_and_the_others_stay(self):
        path = self.tmp / "contacts.toml"
        path.write_text(CONFIG.replace("\n[[contacts]]\nid = \"anna\"", "\n# from work\n[[contacts]]\nid = \"anna\""))
        removed = self.value(self.call("remove_contact", {"contact": "me"}))["removed"]
        self.assertEqual(removed["id"], "owner")
        self.assertEqual([c["id"] for c in self.value(self.call("list_contacts"))["contacts"]], ["anna"])
        self.assertIn("# from work\n[[contacts]]", self.book())
        self.value(self.call("remove_contact", {"contact": "anna"}))
        self.assertEqual(self.value(self.call("list_contacts"))["contacts"], [])

    def test_a_refused_edit_leaves_the_file_as_it_was(self):
        new = {"id": "petya", "name": "Петя", "number": "+48222222222"}
        for tool, args, code in (
                ("add_contact", {**new, "id": "anna"}, "invalid_input"),
                ("add_contact", {**new, "aliases": ["ANIA"]}, "invalid_input"),
                ("add_contact", {**new, "number": NUMBER}, "invalid_input"),
                ("add_contact", {**new, "number": "12"}, "invalid_input"),
                ("add_contact", {**new, "id": "Петя"}, "invalid_input"),
                ("update_contact", {"contact": "anna", "name": "flop"}, "invalid_input"),
                ("update_contact", {"contact": "anna", "number": NUMBER}, "invalid_input"),
                ("update_contact", {"contact": "anna"}, "invalid_input"),
                ("update_contact", {"contact": "Marek", "name": "x"}, "contact_not_found"),
                ("remove_contact", {"contact": "Marek"}, "contact_not_found")):
            with self.subTest(tool=tool, args=args):
                self.error(self.call(tool, args), code)
                self.assertEqual(self.book(), CONFIG)

    def test_a_book_in_another_toml_form_is_not_damaged(self):
        text = f'contacts = [{{id = "owner", name = "Flop", number = "{NUMBER}"}}]\n'
        (self.tmp / "contacts.toml").write_text(text)
        self.error(self.call("add_contact", {"id": "petya", "name": "Петя", "number": "+48222222222"}), "invalid_input")
        self.error(self.call("remove_contact", {"contact": "owner"}), "invalid_input")
        self.assertEqual(self.book(), text)

    def test_a_read_only_book_is_invalid_input(self):
        with mock.patch("telaius.contacts.tempfile.mkstemp", side_effect=OSError(30, "Read-only file system")):
            text = self.error(self.call("remove_contact", {"contact": "me"}), "invalid_input")
        self.assertIn("cannot be written", text)
        self.assertEqual(self.book(), CONFIG)


if __name__ == "__main__":
    unittest.main()
