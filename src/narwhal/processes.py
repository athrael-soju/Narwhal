"""Process state read from /proc."""

from __future__ import annotations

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


def boot_id(path: Path = BOOT_ID) -> str:
    """Boot ID of the running kernel."""
    return path.read_text().strip()


def stat(pid: int, proc: Path = PROC) -> Stat:
    """Stat record of one process."""
    text = (proc / str(pid) / "stat").read_text()
    fields = text.rsplit(")", 1)[-1].split()
    if len(fields) < 20:
        raise ValueError(f"{proc / str(pid) / 'stat'} has {len(fields)} fields after the name")
    return Stat(fields[0], int(fields[1]), int(fields[2]), int(fields[3]), int(fields[19]))


def table(proc: Path = PROC) -> dict[int, Stat]:
    """Stat record of every readable process, keyed by PID."""
    found = {}
    for path in proc.iterdir():
        if path.name.isdecimal():
            try:
                found[int(path.name)] = stat(int(path.name), proc)
            except (OSError, ValueError):
                continue
    return found
