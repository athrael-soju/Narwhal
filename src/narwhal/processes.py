"""Process state read from /proc, or from ps and sysctl on macOS."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import NamedTuple

PROC = Path("/proc")
BOOT_ID = PROC / "sys/kernel/random/boot_id"
# In /proc/<pid>/stat, state Z is a zombie and state X is dead.
ENDED = frozenset({"Z", "X"})


class Stat(NamedTuple):
    """State, parent, group, session and start time of a process."""

    state: str
    parent: int
    group: int
    session: int
    start_ticks: int

    @property
    def running(self) -> bool:
        """Whether the process is neither a zombie nor dead."""
        return self.state not in ENDED


DARWIN = sys.platform == "darwin"
# Ticks per second of a start time. Linux counts /proc start times in clock ticks; on macOS
# the same unit is derived from ps's start time so that callers can treat both alike.
CLOCK_TICKS = os.sysconf("SC_CLK_TCK")


def _sysctl(name: str) -> str:
    return subprocess.run(  # noqa: S603
        ["/usr/sbin/sysctl", "-n", name], capture_output=True, text=True, check=True
    ).stdout.strip()


def darwin_boot_seconds(report: str | None = None) -> int:
    """Boot time of a macOS host in epoch seconds, from `sysctl kern.boottime`."""
    text = _sysctl("kern.boottime") if report is None else report
    match = re.search(r"sec = (\d+)", text)
    if match is None:
        raise ValueError(f"kern.boottime reports no boot time: {text!r}")
    return int(match.group(1))


def darwin_stats(report: str, boot_seconds: int, session: dict[int, int]) -> dict[int, Stat]:
    """Stat records parsed from `ps -o pid=,state=,ppid=,pgid=,lstart=` output.

    A start time counts clock ticks since boot, as /proc does. A process whose session
    is unknown is placed in its own process group's session.
    """
    found = {}
    for line in report.splitlines():
        fields = line.split(None, 4)
        if len(fields) != 5 or not fields[0].isdecimal():
            continue
        pid, state, parent, group, started = fields
        try:
            start = time.mktime(time.strptime(started.strip(), "%a %b %d %H:%M:%S %Y"))
        except ValueError:
            continue
        found[int(pid)] = Stat(
            state[0],
            int(parent),
            int(group),
            session.get(int(pid), int(group)),
            round((start - boot_seconds) * CLOCK_TICKS),
        )
    return found


def _darwin_table(pid: int | None = None) -> dict[int, Stat]:
    selection = ["-p", str(pid)] if pid is not None else ["-ax"]
    report = subprocess.run(  # noqa: S603
        ["/bin/ps", *selection, "-o", "pid=,state=,ppid=,pgid=,lstart="],
        capture_output=True,
        text=True,
        env={**os.environ, "LC_ALL": "C"},
        check=False,
    ).stdout
    session = {}
    for line in report.splitlines():
        first = line.split(None, 1)[:1]
        if first and first[0].isdecimal():
            try:
                session[int(first[0])] = os.getsid(int(first[0]))
            except OSError:
                continue
    return darwin_stats(report, darwin_boot_seconds(), session)


def boot_id(path: Path = BOOT_ID) -> str:
    """Boot ID of the running kernel."""
    if DARWIN and path == BOOT_ID:
        return _sysctl("kern.bootsessionuuid")
    return path.read_text().strip()


def stat(pid: int, proc: Path = PROC) -> Stat:
    """Stat record of one process."""
    if DARWIN and proc == PROC:
        found = _darwin_table(pid).get(pid)
        if found is None:
            raise FileNotFoundError(f"no process {pid}")
        return found
    text = (proc / str(pid) / "stat").read_text()
    fields = text.rsplit(")", 1)[-1].split()
    if len(fields) < 20:
        raise ValueError(f"{proc / str(pid) / 'stat'} has {len(fields)} fields after the name")
    return Stat(fields[0], int(fields[1]), int(fields[2]), int(fields[3]), int(fields[19]))


def table(proc: Path = PROC) -> dict[int, Stat]:
    """Stat record of every readable process, keyed by PID."""
    if DARWIN and proc == PROC:
        return _darwin_table()
    found = {}
    for path in proc.iterdir():
        if path.name.isdecimal():
            try:
                found[int(path.name)] = stat(int(path.name), proc)
            except (OSError, ValueError):
                continue
    return found


def signal_started(pid: int, start_ticks: int, sig: signal.Signals) -> None:
    """Send `sig` to `pid` if it is still the process that started at `start_ticks`.

    Linux holds a pidfd across the check so that a reused PID cannot receive the signal.
    macOS has no pidfd: the start time is checked just before `os.kill`, which leaves a
    window as short as the check itself.
    """
    pidfd_open = getattr(os, "pidfd_open", None)
    if pidfd_open is None:
        if stat(pid).start_ticks == start_ticks:
            os.kill(pid, sig)
        return
    descriptor = pidfd_open(pid)
    try:
        if stat(pid).start_ticks == start_ticks:
            signal.pidfd_send_signal(descriptor, sig)
    finally:
        os.close(descriptor)
