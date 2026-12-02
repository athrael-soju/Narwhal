"""Process identity from /proc: the boot ID, and each process's state, parent, group and start."""

from __future__ import annotations

from pathlib import Path
from typing import NamedTuple

PROC = Path("/proc")
BOOT_ID = PROC / "sys/kernel/random/boot_id"
# A zombie or dead process holds its PID but runs nothing.
ENDED = frozenset({"Z", "X"})


class Stat(NamedTuple):
    """The fields of `/proc/<pid>/stat` that identify a process and its place in a session."""

    state: str
    parent: int
    group: int
    session: int
    start_ticks: int

    @property
    def running(self) -> bool:
        """Return whether the process has not ended."""
        return self.state not in ENDED


def boot_id(path: Path = BOOT_ID) -> str:
    """Return the kernel's boot ID, which changes on every boot."""
    return path.read_text().strip()


def stat(pid: int, proc: Path = PROC) -> Stat:
    """Return a process's stat fields; raise OSError once it is gone and ValueError if malformed."""
    text = (proc / str(pid) / "stat").read_text()
    # The command name in parentheses may itself hold spaces and parentheses.
    fields = text.rsplit(")", 1)[-1].split()
    if len(fields) < 20:
        raise ValueError(f"{proc / str(pid) / 'stat'} has {len(fields)} fields after the name")
    return Stat(fields[0], int(fields[1]), int(fields[2]), int(fields[3]), int(fields[19]))


def table(proc: Path = PROC) -> dict[int, Stat]:
    """Return the stat fields of every process still readable while the table is read."""
    found = {}
    for path in proc.iterdir():
        if path.name.isdecimal():
            try:
                found[int(path.name)] = stat(int(path.name), proc)
            except (OSError, ValueError):
                continue
    return found
