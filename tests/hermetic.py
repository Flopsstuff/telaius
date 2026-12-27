"""Point the settings files at an empty directory, so no test reads the checkout's own.

A working checkout keeps a live telaius.toml, contacts.toml and .env in the repository root; a
test that happens not to set TELAIUS_CONFIG or TELAIUS_ENV_FILE would otherwise run against them.
Every test module imports this first. Tests that need a config still patch their own on top.
The subprocess server of the stdio/HTTP tests (TELAIUS_TEST_ROOT set) gets its paths from its parent.
"""
import atexit
import os
import shutil
import tempfile
from pathlib import Path

if not os.environ.get("TELAIUS_TEST_ROOT"):
    _EMPTY = Path(tempfile.mkdtemp(prefix="telaius-tests-"))
    atexit.register(shutil.rmtree, _EMPTY, ignore_errors=True)
    os.environ["TELAIUS_CONFIG"] = str(_EMPTY / "telaius.toml")
    os.environ["TELAIUS_ENV_FILE"] = str(_EMPTY / ".env")
