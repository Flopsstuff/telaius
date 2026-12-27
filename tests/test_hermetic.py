import tests.hermetic  # noqa: F401

import re
import unittest
from pathlib import Path

from telaius.config import REPO_ROOT, config_file, contacts_path, env_file

TESTS = Path(__file__).resolve().parent


class HermeticTests(unittest.TestCase):
    def test_settings_files_are_not_the_checkouts_own(self):
        for path in (config_file(), env_file(), contacts_path({})):
            with self.subTest(path=path):
                self.assertFalse(path.resolve().is_relative_to(REPO_ROOT), path)
                self.assertFalse(path.exists(), path)

    def test_every_test_module_imports_hermetic_first(self):
        for module in sorted(TESTS.glob("test_*.py")):
            with self.subTest(module=module.name):
                imports = [line for line in module.read_text().splitlines()
                           if re.match(r"(import|from) \S", line)]
                self.assertEqual(imports[:1], ["import tests.hermetic  # noqa: F401"])


if __name__ == "__main__":
    unittest.main()
