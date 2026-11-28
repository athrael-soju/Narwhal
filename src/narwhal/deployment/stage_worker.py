"""Keep one helper tree attached to an isolated Linux subreaper until release."""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path


def _descendants() -> dict[int, int]:
    """This worker's live descendants by start tick; as a subreaper it adopts their orphans."""
    rows = {}
    for path in Path("/proc").iterdir():
        if path.name.isdecimal():
            try:
                fields = (path / "stat").read_text().rsplit(")", 1)[1].split()
            except OSError:
                continue
            rows[int(path.name)] = (fields[0], int(fields[1]), int(fields[19]))
    found: dict[int, int] = {}
    parents = [os.getpid()]
    while parents:
        parent = parents.pop()
        for pid, (state, ppid, ticks) in rows.items():
            if ppid == parent and pid not in found and state not in {"Z", "X"}:
                found[pid] = ticks
                parents.append(pid)
    return found


def _reap() -> None:
    with contextlib.suppress(ChildProcessError):
        while os.waitpid(-1, os.WNOHANG)[0]:
            pass


def _signal(processes: dict[int, int], sig: signal.Signals) -> None:
    for pid, ticks in processes.items():
        try:
            descriptor = os.pidfd_open(pid)
        except OSError:
            continue
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            if int(fields[19]) == ticks:
                signal.pidfd_send_signal(descriptor, sig)
        except OSError:
            pass
        finally:
            os.close(descriptor)


def _stop(grace: float, kill: float) -> None:
    """Send SIGTERM to every descendant, then SIGKILL to those alive after `grace`.

    It returns once none is left, or `kill` seconds after the SIGKILL.
    """
    for sig, budget in ((signal.SIGTERM, grace), (signal.SIGKILL, kill)):
        deadline = time.monotonic() + budget
        signalled: set[int] = set()
        while (live := _descendants()) and time.monotonic() < deadline:
            # A process adopted after the first pass still gets the signal.
            _signal({pid: ticks for pid, ticks in live.items() if pid not in signalled}, sig)
            signalled.update(live)
            _reap()
            time.sleep(0.01)
        _reap()


def main() -> None:
    """Run the helper while keeping forked workers attached after their leader exits.

    The helper starts only once the controller has recorded this worker in the stage's
    evidence and written the start file. A worker whose controller is gone before then exits
    without starting it, so no helper runs that recovery could not find.

    SIGTERM stops the helper and every descendant within the cleanup and kill budgets, and the
    worker then dies by SIGTERM. So does the removal of the stage's directory. A helper whose
    controller dies keeps running, so status, down or the next runner can find and stop it, but
    the worker no longer waits for a release that no controller can write: once the helper has
    exited, it stops what the helper left and exits.
    """
    result = Path(sys.argv[1])
    release = Path(sys.argv[2])
    start = Path(sys.argv[3])
    controller = int(sys.argv[4])
    grace = float(sys.argv[5])
    kill = float(sys.argv[6])
    command = sys.argv[7:]
    while not start.exists():
        if os.getppid() != controller or not result.parent.is_dir():
            sys.exit(1)
        time.sleep(0.005)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0):
        raise OSError(ctypes.get_errno(), "could not enable isolated helper reaping")
    # Caught handlers reset to default in the exec'd helper, where ignored ones would persist.
    terminated: list[int] = []
    signal.signal(signal.SIGTERM, lambda signum, frame: terminated.append(signum))
    signal.signal(signal.SIGINT, lambda signum, frame: None)

    def stopped() -> bool:
        return bool(terminated) or not result.parent.is_dir()

    def finish(code: int) -> None:
        _stop(grace, kill)
        if terminated:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            os.kill(os.getpid(), signal.SIGTERM)
        sys.exit(code)

    child = subprocess.Popen(command)
    while (code := child.poll()) is None:
        if stopped():
            finish(1)
        time.sleep(0.01)
    temporary = result.with_suffix(".pending")
    try:
        with os.fdopen(
            os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
        ) as output:
            json.dump({"returncode": code}, output)
        temporary.replace(result)
    except FileNotFoundError:
        finish(1)
    while not release.exists():
        # Adopted workers are reaped until the controller writes the release file.
        _reap()
        if stopped() or os.getppid() != controller:
            finish(1)
        time.sleep(0.01)


if __name__ == "__main__":
    main()
