"""The process behind a background call: `python -m telaius.worker CALL_DIR`.

A detached call (`telaius call --detach`, later the MCP `make_call`) runs here: the caller writes
the call directory, starts this worker and returns the call id at once, and the call survives the
caller exiting. SIGTERM/SIGINT cancel the call the polite way, through CallSession.cancel().

The worker is started through a short-lived launcher, so it is nobody's child by the time the
call runs: agent runners end a run by killing its process tree by parent pid, which a new session
alone does not escape. The orphan is reaped by init (or the user's systemd), not by the caller.

The worker takes the modem lock itself — an flock cannot be handed to another process — so a call
that loses the race to a foreground call ends as failed in its own status.json.
"""
import asyncio
import signal
import subprocess
import sys
from pathlib import Path

from telaius.callstore import LOG_FILE, call_dir, read_spec, read_status, write_spec, write_status
from telaius.config import load_config
from telaius.errors import TelaiusError, public_error
from telaius.lock import ModemLock
from telaius.logs import log, setup
from telaius.policy import from_config
from telaius.session import CallSession, stamp

WORKER = [sys.executable, "-m", "telaius.worker"]
# Stdlib only, so the extra process costs little: start the worker, print its pid, exit.
_LAUNCHER = ("import subprocess, sys; print(subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL, "
             "stdout=2, stderr=2, start_new_session=True).pid)")


def start_call(spec, out_root, policy=None):
    """Start a call in its own process; returns its directory (the name is the call id)."""
    spec, clipped = (policy or from_config(load_config(), out_root)).apply_call(spec)
    if clipped:
        log.warning("max_seconds limited to %g by policy", spec.max_seconds)
    ModemLock(f"call to {spec.callee or 'number'}").acquire().release()  # fail fast while the modem is busy
    directory = call_dir(spec.callee, spec.number, out_root)
    directory.mkdir(parents=True, exist_ok=True)
    write_spec(directory, spec)
    write_status(directory, {"call_id": directory.name, "contact": spec.contact, "state": "created", "pid": None, "elapsed": 0,
                             "started_at": stamp(), "answered_at": None, "ended_at": None,
                             "final_status": None, "end_reason": None, "error": None})
    try:
        pid = _spawn(directory)
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        error = TelaiusError(f"the call worker did not start: {e}", "the call worker did not start")
        log.error("call %s: %s", directory.name, error)
        _mark_failed(directory, error)
        raise error from e
    # Without the pid here, a worker that dies before writing its own status looks queued forever.
    status = read_status(directory)
    if status.get("state") == "created" and status.get("pid") is None:
        status["pid"] = pid
        write_status(directory, status)
    log.info("call %s started in the background (pid %d)", directory.name, pid)
    return directory


def _spawn(directory):
    """Start the worker for `directory` detached from the caller's process tree; returns its pid."""
    with open(directory / LOG_FILE, "a") as out:
        launcher = subprocess.run([sys.executable, "-c", _LAUNCHER, *WORKER, str(directory)],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=out,
                                  text=True, timeout=30, check=True)
    return int(launcher.stdout)


async def _run(session):
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, session.cancel, f"cancelled: {signal.Signals(sig).name}")
    return await session.run()


def _mark_failed(directory, error):
    """Record a failure the session could not record itself (e.g. the modem was busy)."""
    status = read_status(directory)
    if status.get("state") in ("ended", "failed"):
        return
    public = public_error(error)
    status.update(state="failed", final_status="failed", end_reason=f"error: {public}", error=public, ended_at=stamp())
    write_status(directory, status)


def run_dir(directory):
    """Run the call described by `directory`; returns a process exit code."""
    directory = Path(directory)
    spec = read_spec(directory)
    session = CallSession(spec, directory)
    try:
        with ModemLock(f"call {directory.name}"):
            asyncio.run(_run(session))
    except TelaiusError as e:
        log.error("call %s failed: %s", directory.name, e)
        _mark_failed(directory, e)
        return 1
    except Exception as e:
        log.exception("call %s failed", directory.name)
        _mark_failed(directory, e)
        return 1
    return 0 if session.final_status in ("completed", "cancelled") else 10


def main(argv=None):
    setup()
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        sys.exit("usage: python -m telaius.worker CALL_DIR")
    sys.exit(run_dir(argv[0]))


if __name__ == "__main__":
    main()
