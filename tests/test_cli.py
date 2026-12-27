import tests.hermetic  # noqa: F401

import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from telaius import cli
from telaius.config import REPO_ROOT, calls_path, load_config, setting
from telaius.errors import ConfigError, PolicyDenied
from telaius.policy import Policy, from_config, in_quiet_hours, normalize_number
from telaius.status import _identity


class PolicyTests(unittest.TestCase):
    def test_number_normalization(self):
        self.assertEqual(normalize_number("000 000-000"), "+48000000000")
        self.assertEqual(normalize_number("0048 000-000-000"), "+48000000000")

    def test_default_policy_denies_every_destination(self):
        with self.assertRaises(PolicyDenied):
            Policy().check_call("123456789", 30,
                                dt.datetime(2026, 11, 15, 12, tzinfo=ZoneInfo("Europe/Warsaw")))

    def test_quiet_hours_include_both_sides_of_midnight(self):
        zone = ZoneInfo("Europe/Warsaw")
        self.assertTrue(in_quiet_hours(dt.datetime(2026, 1, 1, 22, 0, tzinfo=zone)))
        self.assertTrue(in_quiet_hours(dt.datetime(2026, 1, 2, 8, 59, tzinfo=zone)))
        self.assertFalse(in_quiet_hours(dt.datetime(2026, 1, 2, 9, 0, tzinfo=zone)))

    def test_equal_quiet_hours_disable_the_window(self):
        now = dt.datetime(2026, 1, 1, 12, tzinfo=ZoneInfo("Europe/Warsaw"))
        self.assertFalse(in_quiet_hours(now, "00:00", "00:00"))

    def test_duration_is_clipped_to_hard_policy_limit(self):
        number, seconds, clipped = Policy({"allow": "any"}).check_call(
            "000000000", 600, dt.datetime(2026, 11, 15, 12, tzinfo=ZoneInfo("Europe/Warsaw")))
        self.assertEqual((number, seconds, clipped), ("+48000000000", 300, True))


class AllowTests(unittest.TestCase):
    NOW = dt.datetime(2026, 11, 15, 12, tzinfo=ZoneInfo("Europe/Warsaw"))

    def allowed(self, **policy):
        try:
            Policy(policy, contacts={"+48000000000"}).check_call("000000000", 60, self.NOW)
            return True
        except PolicyDenied:
            return False

    def test_contacts_is_the_default_and_lets_only_the_book_through(self):
        self.assertTrue(self.allowed())
        self.assertTrue(self.allowed(allow="contacts"))
        with self.assertRaises(PolicyDenied):
            Policy({}, contacts={"+48000000000"}).check_call("111111111", 60, self.NOW)

    def test_any_lets_every_number_through_and_none_not_even_contacts(self):
        Policy({"allow": "any"}).check_call("111111111", 60, self.NOW)
        self.assertFalse(self.allowed(allow="none"))
        with self.assertRaises(PolicyDenied):
            Policy({"allow": "none"}, contacts={"+48000000000"}).check_sms("000000000", "nowhere", self.NOW)

    def test_unknown_values_and_the_old_settings_are_config_errors(self):
        for bad in ({"allow": "all"}, {"allow": True}, {"allow_any": True}, {"allowlist": []}):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                Policy(bad)
        for env in ({"TELAIUS_ALLOW_ANY": "true"}, {"TELAIUS_ALLOWLIST": "+48000000000"}):
            with self.subTest(env=env), self.assertRaises(ConfigError):
                from_config({}, environ=env)


class ConfigTests(unittest.TestCase):
    def test_environment_overrides_toml(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "telaius.toml"
            path.write_text('voice = "rex"\n')
            with mock.patch.dict(os.environ, {"TELAIUS_CONFIG": str(path), "TELAIUS_VOICE": "eve"}, clear=False):
                config = load_config()
                self.assertEqual(setting("voice", config=config), "eve")

    def test_policy_allow_can_come_from_environment(self):
        args = cli.parser().parse_args(["call", "000000000"])
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict(os.environ, {"TELAIUS_ALLOW": "any"}, clear=False):
            spec = cli._config_spec(args, {})
            policy = from_config({}, Path(tmp))
            spec, _ = policy.apply_call(
                spec, dt.datetime(2026, 11, 15, 12, tzinfo=ZoneInfo("Europe/Warsaw")))
        self.assertEqual(spec.number, "+48000000000")

    def test_call_default_and_policy_ceiling_use_different_environment_names(self):
        args = cli.parser().parse_args(["call", "000000000"])
        env = {"TELAIUS_MAX_SECONDS": "900", "TELAIUS_ALLOW": "any",
               "TELAIUS_POLICY_QUIET_START": "00:00", "TELAIUS_POLICY_QUIET_END": "00:00"}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, env, clear=False):
            spec = cli._config_spec(args, {})
            spec, clipped = from_config({}, Path(tmp)).apply_call(spec)
        self.assertEqual((spec.max_seconds, clipped), (300, True))

    def test_relative_calls_directory_is_under_the_repository(self):
        self.assertEqual(calls_path({"calls_dir": "elsewhere"}), REPO_ROOT / "elsewhere")


class StatusTests(unittest.TestCase):
    def test_identity_skips_unsolicited_result_codes(self):
        reply = ('+CMTI: "SM",1\r\nManufacturer: SIMCOM INCORPORATED\r\n+CMTI: "SM",2\r\n'
                 "Model: SIMCOM_SIM7600G-H\r\nRevision: LE20B06\r\nIMEI: 000000000000000\r\n"
                 "+GCAP: +CGSM\r\n\r\nOK\r\n")
        self.assertEqual(_identity(reply), {"manufacturer": "SIMCOM INCORPORATED", "model": "SIMCOM_SIM7600G-H"})

    def test_identity_ignores_the_echoed_command(self):
        reply = ('ATI\r\r\n+CMTI: "SM",3\r\nManufacturer: SIMCOM INCORPORATED\r\n'
                 "Model: SIMCOM_SIM7600G-H\r\nRevision: LE20B06\r\nIMEI: 000000000000000\r\n"
                 "+GCAP: +CGSM\r\n\r\nOK\r\n")
        self.assertEqual(_identity(reply), {"manufacturer": "SIMCOM INCORPORATED", "model": "SIMCOM_SIM7600G-H"})


class CliTests(unittest.TestCase):
    def test_status_json_is_one_document(self):
        expected = {"busy": False, "ims": {"registered": True}}
        with mock.patch("telaius.cli.modem_status", return_value=expected), \
             mock.patch("sys.stdout", new_callable=__import__("io").StringIO) as out:
            self.assertEqual(cli.main(["status", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue()), expected)

    def test_policy_denial_has_documented_exit_code_and_shape(self):
        with mock.patch("telaius.cli.load_config", return_value={}), \
             mock.patch("sys.stdout", new_callable=__import__("io").StringIO) as out:
            self.assertEqual(cli.main(["--json", "call", "000000000"]), 4)
        self.assertEqual(json.loads(out.getvalue())["error"]["code"], "policy_denied")

    def test_failed_call_has_documented_exit_code(self):
        with mock.patch("telaius.cli.run", return_value={"final_status": "failed"}), \
             mock.patch("sys.stdout", new_callable=__import__("io").StringIO):
            self.assertEqual(cli.main(["--json", "call", "000000000"]), 1)


if __name__ == "__main__":
    unittest.main()
