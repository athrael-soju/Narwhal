"""Fail a test that leaves a process it started still running, and stop that process.

`install` marks every process the test run starts through an environment variable and wraps
`unittest.TestCase.run`. After each test's own cleanups, the guard looks for processes that started
during the test and still run. These are descendants of the test process, and processes that carry
this run's mark, which finds a helper whose parent died and left it with init. The guard waits
`GRACE_SECONDS` for them to exit, then kills and reaps them and fails the test with their command
lines. It leaves alone processes that a class or module fixture started before the test.
"""

from __future__ import annotations

import contextlib
import os
import signal
import sys
import time
import unittest
import uuid
from pathlib import Path

MARK = "NARWHAL_TEST_RUN"
GRACE_SECONDS = 5.0

_TOKEN = uuid.uuid4().hex
_SELF = os.getpid()
_installed = False


def alive(pid: int) -> bool:
    """Return whether process `pid` exists and is neither a zombie nor dead."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return False
    return state not in {"Z", "X"}


def _rows() -> dict[int, tuple[str, int, int]]:
    """Every process's state, parent and start tick.

    The guard scans every process twice per test, so it reads each stat file with bare system
    calls, about four times faster than through `Path`.
    """
    rows = {}
    for name in os.listdir("/proc"):
        if name.isdecimal():
            try:
                descriptor = os.open(f"/proc/{name}/stat", os.O_RDONLY)
                try:
                    stat = os.read(descriptor, 4096)
                finally:
                    os.close(descriptor)
            except OSError:
                continue
            fields = stat.rsplit(b")", 1)[1].split()
            rows[int(name)] = (fields[0].decode(), int(fields[1]), int(fields[19]))
    return rows


def _marked(pid: int) -> bool:
    try:
        environment = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return False
    return f"{MARK}={_TOKEN}".encode() in environment.split(b"\0")


def processes() -> dict[int, int]:
    """Return the live processes of this test run other than the test process, by start tick."""
    rows = _rows()
    if _SELF not in rows:
        return {}
    started = rows[_SELF][2]
    children: dict[int, list[int]] = {}
    for pid, (_, parent, _) in rows.items():
        children.setdefault(parent, []).append(pid)
    found: set[int] = set()
    pending = list(children.get(_SELF, []))
    while pending:
        pid = pending.pop()
        if pid not in found:
            found.add(pid)
            pending.extend(children.get(pid, []))
    # Only a process started after the test run can carry its mark.
    found.update(
        pid
        for pid, (_, _, ticks) in rows.items()
        if pid != _SELF and pid not in found and ticks >= started and _marked(pid)
    )
    return {pid: rows[pid][2] for pid in found if rows[pid][0] not in {"Z", "X"}}


def _command(pid: int) -> str:
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().rstrip(b"\0").split(b"\0")
    except OSError:
        return "?"
    return " ".join(part.decode(errors="replace") for part in argv)


def _kill(pid: int, ticks: int) -> None:
    try:
        descriptor = os.pidfd_open(pid)
    except OSError:
        return
    try:
        if _rows().get(pid, ("", 0, -1))[2] == ticks:
            signal.pidfd_send_signal(descriptor, signal.SIGKILL)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def _interpreter_helpers() -> set[int]:
    """Return the multiprocessing resource tracker and fork server, which serve the whole run."""
    from multiprocessing import forkserver, resource_tracker

    pids = {
        getattr(resource_tracker._resource_tracker, "_pid", None),
        getattr(forkserver._forkserver, "_forkserver_pid", None),
    }
    return {pid for pid in pids if isinstance(pid, int)}


def leftovers(before: dict[int, int]) -> dict[int, str]:
    """Return the processes started since `before` that outlive the grace period.

    It kills and reaps them.
    """
    grace = GRACE_SECONDS
    deadline = time.monotonic() + grace
    while True:
        helpers = _interpreter_helpers()
        left = {
            pid: ticks
            for pid, ticks in processes().items()
            if before.get(pid) != ticks and pid not in helpers
        }
        if not left or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    commands = {pid: _command(pid) for pid in left}
    for pid, ticks in left.items():
        _kill(pid, ticks)
    deadline = time.monotonic() + grace
    while left and time.monotonic() < deadline:
        for pid in list(left):
            # A killed child of the test process stays a zombie until it is reaped here.
            with contextlib.suppress(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)
        rows = _rows()
        left = {
            pid: ticks
            for pid, ticks in left.items()
            if pid in rows and rows[pid][2] == ticks and rows[pid][0] not in {"Z", "X"}
        }
        time.sleep(0.02)
    return commands


def _check(test: unittest.TestCase, before: dict[int, int]) -> None:
    if left := leftovers(before):
        listed = "; ".join(f"{pid}: {command}" for pid, command in sorted(left.items()))
        test.fail(f"the test left {len(left)} process(es) running, now killed: {listed}")


def install() -> None:
    """Mark the run's processes and check every test that runs after this call."""
    global _installed
    if _installed or not sys.platform.startswith("linux"):
        return
    _installed = True
    os.environ[MARK] = _TOKEN
    run = unittest.TestCase.run

    def guarded(self, result=None):
        # Registered before setUp, so it runs after every cleanup the test adds.
        self.addCleanup(_check, self, processes())
        return run(self, result)

    unittest.TestCase.run = guarded
