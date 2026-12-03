from __future__ import annotations

from pathlib import Path
from typing import NamedTuple

PROC = Path("/proc")
BOOT_ID = PROC / "sys/kernel/random/boot_id"
ENDED = frozenset({"Z", "X"})


class Stat(NamedTuple):
    state: str
    parent: int
    group: int
    session: int
    start_ticks: int

    @property
    def running(self) -> bool:
        return self.state not in ENDED


def boot_id(path: Path = BOOT_ID) -> str:
    return path.read_text().strip()


def stat(pid: int, proc: Path = PROC) -> Stat:
    text = (proc / str(pid) / "stat").read_text()
    fields = text.rsplit(")", 1)[-1].split()
    if len(fields) < 20:
        raise ValueError(f"{proc / str(pid) / 'stat'} has {len(fields)} fields after the name")
    return Stat(fields[0], int(fields[1]), int(fields[2]), int(fields[3]), int(fields[19]))


def table(proc: Path = PROC) -> dict[int, Stat]:
    found = {}
    for path in proc.iterdir():
        if path.name.isdecimal():
            try:
                found[int(path.name)] = stat(int(path.name), proc)
            except (OSError, ValueError):
                continue
    return found
