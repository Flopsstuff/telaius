"""`telaius-mcp` on the fakes, for the stdio and HTTP end-to-end tests: `python -m tests.mcp_stdio_server [--http …]`.

The modem, xAI and the call worker are replaced the same way as in test_mcp.py, so nothing here can
reach real hardware or the network. All TELAIUS_* paths come from the test's environment.
"""
import os
import sys
import threading
from unittest import mock

from tests.fakes import FakeAtPort, FakeModem, FakeXai, patch_modem, patch_xai
from tests.test_sms import deliver_pdu

PATHS = ("TELAIUS_RUNTIME_DIR", "TELAIUS_CONFIG", "TELAIUS_ENV_FILE", "TELAIUS_CALLS_DIR", "TELAIUS_MESSAGES_DIR")
INBOX = [(3, deliver_pdu("+48222222222", "Cześć", dcs=8))]


class _Patches:
    """Stands in for the TestCase that patch_modem and patch_xai expect; the patches last until exit."""

    def addCleanup(self, *args):
        pass


def _no_real_modem():
    raise RuntimeError("the stdio test server must not open the real modem")


def main():
    root = os.environ.get("TELAIUS_TEST_ROOT")
    paths = [os.environ.get(name, "") for name in PATHS]
    if not root or not all(path.startswith(root + os.sep) for path in paths):
        sys.exit(f"TELAIUS_TEST_ROOT must be set and hold {', '.join(PATHS)}")
    keep = _Patches()
    mock.patch("telaius.modem.open_modem", _no_real_modem).start()
    patch_modem(keep, FakeModem())
    patch_modem(keep, FakeModem(FakeAtPort(inbox=INBOX)), modules=("telaius.sms", "telaius.status"))
    patch_xai(keep, FakeXai(data={"time": "10:00", "topic": None}, unresolved=["topic"]))
    for name, value in (("GREETING_WAIT", 0.05), ("RELAY_AUDIO_WAIT", 0.5), ("ANSWER_WAIT", 1.0), ("POLL", 0.05)):
        mock.patch(f"telaius.session.{name}", value).start()

    from telaius import mcp_server, worker

    def spawn(directory):
        threading.Thread(target=worker.run_dir, args=(directory,), daemon=True).start()
        return os.getpid()

    mock.patch("telaius.worker._spawn", spawn).start()
    mock.patch("telaius.worker._run", lambda session: session.run()).start()
    mcp_server.main()


if __name__ == "__main__":
    main()
