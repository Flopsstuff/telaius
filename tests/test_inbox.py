import tests.hermetic  # noqa: F401
import datetime as dt
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from telaius import inbox as inbox_module
from telaius.inbox import Archiver, Inbox, archive_once, import_journal, list_messages, settings
from telaius.lock import BACKGROUND, ModemLock
from telaius.modem import AtChannel
from tests.fakes import FakeAtPort, FakeModem, patch_modem
from tests.test_sms import deliver_pdu

NOW = dt.datetime(2026, 11, 15, 13, tzinfo=dt.timezone.utc)
SENDER = "+48000000000"


def part(text, ref, total, seq, stamp="62115121000000"):
    return deliver_pdu(SENDER, text, 0, (ref, total, seq), stamp=stamp)


class ArchiverTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.messages = self.root / "messages"
        runtime = mock.patch.dict(os.environ, {"TELAIUS_RUNTIME_DIR": str(self.root / "run")})
        runtime.start()
        self.addCleanup(runtime.stop)
        self.port = FakeAtPort()

    def run_pass(self, delete=True, orphan_hours=24, now=NOW):
        archiver = Archiver(Inbox(self.messages), AtChannel(self.port, echo=False), ("SM", "ME"),
                            delete, orphan_hours, now)
        return archiver.run()

    def records(self):
        return [record for _, record in Inbox(self.messages).records()]

    def files(self):
        return sorted(path.name for path in (self.messages / "inbox").glob("*.json"))


class ArchiveAndDeleteTests(ArchiverTestCase):
    def test_archives_then_deletes_and_a_second_pass_adds_nothing(self):
        self.port.inbox = [(0, deliver_pdu(SENDER, "one")), (1, deliver_pdu("INFO", "two", alphanumeric=True), 1)]

        first = self.run_pass()
        files = self.files()
        second = self.run_pass()

        self.assertEqual((first["archived"], first["deleted"], first["errors"]), (2, 2, []))
        self.assertEqual(self.port.inbox, [])
        self.assertEqual((second["archived"], second["deleted"]), (0, 0))
        self.assertEqual(self.files(), files)
        self.assertEqual(sorted(r["text"] for r in self.records()), ["one", "two"])
        self.assertTrue(all(r["deleted_at"] for r in self.records()))

    def test_dry_run_archives_without_deleting_and_repeats_add_nothing(self):
        self.port.inbox = [(0, deliver_pdu(SENDER, "one"))]

        self.run_pass(delete=False); self.run_pass(delete=False)

        self.assertEqual(len(self.files()), 1)
        self.assertEqual(len(self.port.inbox), 1)
        self.assertFalse(any(c.startswith("AT+CMGD") for c in self.port.commands))

    def test_a_failed_write_deletes_nothing(self):
        self.port.inbox = [(0, deliver_pdu(SENDER, "one"))]

        with mock.patch.object(inbox_module, "atomic_write", side_effect=OSError("disk full")):
            result = self.run_pass()

        self.assertEqual(len(self.port.inbox), 1)
        self.assertFalse(any(c.startswith("AT+CMGD") for c in self.port.commands))
        self.assertIn("disk full", result["errors"][0])
        self.assertEqual(self.files(), [])

    def test_a_file_that_does_not_read_back_deletes_nothing(self):
        self.port.inbox = [(0, deliver_pdu(SENDER, "one"))]

        with mock.patch.object(inbox_module, "_verified", return_value=False):
            result = self.run_pass()

        self.assertEqual(len(self.port.inbox), 1)
        self.assertIn("nothing deleted", result["errors"][0])

    def test_a_reused_index_is_a_new_message(self):
        self.port.inbox = [(0, deliver_pdu(SENDER, "first"))]
        self.run_pass()
        self.port.inbox = [(0, deliver_pdu(SENDER, "second", stamp="62115121010000"))]
        self.run_pass()

        self.assertEqual(sorted(r["text"] for r in self.records()), ["first", "second"])
        self.assertEqual(self.port.inbox, [])

    def test_a_slot_that_changed_after_the_scan_is_left_alone(self):
        self.port.inbox = [(0, deliver_pdu(SENDER, "archived"))]
        newcomer = deliver_pdu(SENDER, "arrived later", stamp="62115121010000")
        real_write = self.port.write

        def swap_before_read(data, timeout_ms=1000):
            if data.decode().startswith("AT+CMGR="):
                self.port.inbox = [(0, newcomer)]
            return real_write(data, timeout_ms)

        self.port.write = swap_before_read
        result = self.run_pass()

        self.assertEqual(self.port.inbox, [(0, newcomer)])
        self.assertFalse(any(c.startswith("AT+CMGD") for c in self.port.commands))
        self.assertIn("changed", result["errors"][0])

    def test_two_identical_pdus_are_two_copies(self):
        same = deliver_pdu(SENDER, "twice")
        self.port.inbox = [(0, same), (1, same)]

        self.run_pass(); self.run_pass()

        self.assertEqual(sorted(r["copy"] for r in self.records()), [0, 1])
        self.assertEqual(self.port.inbox, [])

    def test_a_copy_left_on_the_sim_is_not_archived_twice(self):
        self.port.inbox = [(0, deliver_pdu(SENDER, "kept"))]
        self.run_pass(delete=False)
        self.run_pass(delete=True)

        self.assertEqual(len(self.files()), 1)
        self.assertEqual(self.port.inbox, [])
        self.assertTrue(self.records()[0]["deleted_at"])

    def test_sent_and_draft_messages_are_never_read_or_deleted(self):
        submit = "0011000B918400000000F00000AA03C8F71D"
        self.port.inbox = [(0, submit, 2), (1, submit, 3), (2, deliver_pdu(SENDER, "in"))]

        self.run_pass()

        self.assertEqual([entry[0] for entry in self.port.inbox], [0, 1])
        self.assertEqual([r["text"] for r in self.records()], ["in"])

    def test_messages_in_the_me_storage_are_archived_too(self):
        self.port.me = [(4, deliver_pdu(SENDER, "in ME"))]

        self.run_pass()

        self.assertEqual(([r["text"] for r in self.records()], self.port.me), (["in ME"], []))
        self.assertEqual(self.records()[0]["parts"][0]["storage"], "ME")


class MultipartAndBrokenTests(ArchiverTestCase):
    def test_an_incomplete_message_stays_on_the_sim(self):
        self.port.inbox = [(0, part("A", 7, 3, 1)), (1, part("C", 7, 3, 3))]

        result = self.run_pass()

        self.assertEqual((result["archived"], result["waiting_parts"]), (0, 2))
        self.assertEqual(len(self.port.inbox), 2)

    def test_a_complete_message_is_one_record_and_all_its_parts_go(self):
        self.port.inbox = [(0, part("A", 7, 3, 1)), (5, part("C", 7, 3, 3))]
        self.run_pass()
        self.port.inbox.append((2, part("B", 7, 3, 2)))

        result = self.run_pass()

        self.assertEqual((result["archived"], result["deleted"]), (1, 1))
        self.assertEqual([r["text"] for r in self.records()], ["ABC"])
        self.assertEqual([p["seq"] for p in self.records()[0]["parts"]], [1, 2, 3])
        self.assertEqual(self.port.inbox, [])

    def test_old_orphan_parts_are_archived_raw_and_freed(self):
        self.port.inbox = [(0, part("A", 7, 3, 1)), (1, part("C", 7, 3, 3))]

        result = self.run_pass(now=NOW + dt.timedelta(days=2))

        record = self.records()[0]
        self.assertEqual((result["archived"], record["kind"]), (1, "orphan_parts"))
        self.assertEqual([p["pdu"] for p in record["parts"]], [part("A", 7, 3, 1), part("C", 7, 3, 3)])
        self.assertEqual(self.port.inbox, [])

    def test_a_broken_pdu_is_archived_raw_and_freed(self):
        broken = bytearray.fromhex(deliver_pdu(SENDER, "x")); broken[1] = 2
        self.port.inbox = [(3, broken.hex().upper())]

        self.run_pass()

        record = self.records()[0]
        self.assertEqual((record["kind"], record["parts"][0]["pdu"], record["parts"][0]["index"]),
                         ("undecodable", broken.hex().upper(), 3))
        self.assertIn("error", record)
        self.assertEqual(self.port.inbox, [])


class PrivacyTests(ArchiverTestCase):
    def test_files_and_directories_are_private_whatever_the_umask(self):
        self.messages.mkdir(mode=0o775)
        (self.messages / "sms.jsonl").write_text("")
        os.chmod(self.messages / "sms.jsonl", 0o664)
        self.port.inbox = [(0, deliver_pdu(SENDER, "secret"))]

        old = os.umask(0o002)
        try:
            self.run_pass()
        finally:
            os.umask(old)

        mode = lambda path: stat.S_IMODE(path.stat().st_mode)
        self.assertEqual(mode(self.messages), 0o700)
        self.assertEqual(mode(self.messages / "inbox"), 0o700)
        self.assertEqual(mode(self.messages / "sms.jsonl"), 0o600)
        self.assertEqual({mode(path) for path in (self.messages / "inbox").iterdir()}, {0o600})


class ArchiveOnceTests(ArchiverTestCase):
    def setUp(self):
        super().setUp()
        self.modem = patch_modem(self, FakeModem(self.port), modules=("telaius.inbox",))
        self.config = {"messages_dir": str(self.messages)}

    def test_status_records_slots_and_success(self):
        self.port.inbox = [(0, deliver_pdu(SENDER, "one"))]

        status = archive_once(self.config, delete=True, now=NOW)

        self.assertEqual((status["result"], status["last_success_at"], status["deleted_total"]), ("ok", NOW.isoformat(), 1))
        self.assertEqual(status["sim"]["SM"], {"used": 0, "total": 30})
        self.assertEqual(status["alarms"], [])
        self.assertEqual(stat.S_IMODE((self.messages / "archiver.json").stat().st_mode), 0o600)

    def test_a_nearly_full_sim_raises_an_alarm(self):
        self.port.total = 25
        self.port.inbox = [(i, deliver_pdu(SENDER, f"m{i}")) for i in range(21)]

        status = archive_once(self.config, delete=False, now=NOW)

        self.assertEqual(status["alarms"], ["SM is 21/25 full"])

    def test_a_running_call_makes_the_pass_skip_without_touching_the_sim(self):
        self.port.inbox = [(0, deliver_pdu(SENDER, "one"))]

        with ModemLock("call to Anna"):
            status = archive_once(self.config, delete=True, now=NOW)

        self.assertEqual(status["result"], "busy")
        self.assertIn("call to Anna", status["detail"])
        self.assertEqual(self.port.commands, [])

    def test_no_success_for_an_hour_raises_an_alarm(self):
        archive_once(self.config, delete=False, now=NOW)
        with ModemLock("call to Anna"):
            status = archive_once(self.config, delete=False, now=NOW + dt.timedelta(minutes=61))

        self.assertTrue(any("no successful pass" in alarm for alarm in status["alarms"]))

    def test_delete_is_off_unless_configured(self):
        self.assertFalse(settings({})["delete"])
        self.assertTrue(settings({"sms_archive": {"delete": True}})["delete"])
        with mock.patch.dict(os.environ, {"TELAIUS_SMS_ARCHIVE_DELETE": "0"}):
            self.assertFalse(settings({"sms_archive": {"delete": True}})["delete"])


class LockTests(ArchiverTestCase):
    def test_a_call_waits_for_the_archiver_but_not_for_another_call(self):
        from telaius.errors import ModemBusy

        with ModemLock(BACKGROUND, background_wait=0):
            with self.assertRaises(ModemBusy):
                ModemLock("call to Anna", background_wait=0.3).acquire()
        with ModemLock("call to Anna"):
            with self.assertRaisesRegex(ModemBusy, "call to Anna"):
                ModemLock("send SMS", background_wait=5).acquire()

    def test_the_wait_ends_when_the_archiver_releases(self):
        import threading

        holder = ModemLock(BACKGROUND, background_wait=0).acquire()
        threading.Timer(0.3, holder.release).start()
        with ModemLock("send SMS", background_wait=5) as lock:
            self.assertIsNotNone(lock.fd)


class ListTests(ArchiverTestCase):
    def list(self, **kwargs):
        return list_messages(self.messages, AtChannel(self.port, echo=False), settings({}), now=NOW, **kwargs)

    def test_list_shows_archived_messages_after_they_left_the_sim(self):
        self.port.inbox = [(0, deliver_pdu(SENDER, "gone"))]
        self.run_pass()
        self.port.inbox = [(0, deliver_pdu(SENDER, "here", stamp="62115121010000"))]

        listed = self.list()

        self.assertEqual([(m["text"], m["on_sim"], m["id"]) for m in listed],
                         [("here", True, "SM:0"), ("gone", False, None)])
        self.assertEqual(len(self.port.inbox), 1)

    def test_unread_only_returns_each_message_once(self):
        self.port.inbox = [(0, deliver_pdu(SENDER, "new"))]

        first = self.list(unread=True)
        second = self.list(unread=True)

        self.assertEqual(([m["text"] for m in first], second), (["new"], []))
        self.assertEqual([m["text"] for m in self.list()], ["new"])

    def test_list_shows_an_incomplete_message_with_its_gaps(self):
        self.port.inbox = [(0, part("A", 7, 3, 1)), (1, part("C", 7, 3, 3))]

        listed = self.list()

        self.assertEqual([(m["text"], m["complete"], m["missing"], m["archive_id"]) for m in listed],
                         [("AC", False, [2], None)])


class BackfillTests(ArchiverTestCase):
    def test_journal_and_legacy_files_import_once(self):
        inbox = self.messages / "inbox"; inbox.mkdir(parents=True)
        journal = [{"direction": "in", "number": SENDER, "text": "old", "received_at": "2026-11-01T10:00:00+01:00"},
                   {"direction": "out", "number": SENDER, "text": "sent", "time": "2026-11-01T10:00:00+00:00"}]
        (self.messages / "sms.jsonl").write_text("".join(json.dumps(row) + "\n" for row in journal))
        (inbox / "2026-11-01-0123456789abcdef.json").write_text(json.dumps(
            {"sender": SENDER, "received_at": "2026-11-01T10:00:00+01:00", "text": "old"}))
        (inbox / "2026-11-02-fedcba9876543210.json").write_text(json.dumps(
            {"sender": "INFO", "received_at": "2026-11-02T10:00:00+01:00", "text": "only exported"}))

        first = import_journal(self.messages, NOW)
        second = import_journal(self.messages, NOW)

        self.assertEqual(first, {"imported": 2, "converted_legacy_files": 2})
        self.assertEqual(second, {"imported": 0, "converted_legacy_files": 0})
        self.assertEqual(sorted(r["text"] for r in self.records()), ["old", "only exported"])

    def test_a_journal_record_is_hidden_once_its_pdu_is_archived(self):
        received = "2026-11-15T12:00:00+00:00"
        (self.messages).mkdir()
        (self.messages / "sms.jsonl").write_text(json.dumps(
            {"direction": "in", "number": SENDER, "text": "both", "received_at": received}) + "\n")
        import_journal(self.messages, NOW)
        self.port.inbox = [(0, deliver_pdu(SENDER, "both", stamp="62115121000000"))]

        listed = list_messages(self.messages, AtChannel(self.port, echo=False), settings({}), now=NOW)

        self.assertEqual([(m["text"], m["kind"]) for m in listed], [("both", "sms")])


if __name__ == "__main__":
    unittest.main()
