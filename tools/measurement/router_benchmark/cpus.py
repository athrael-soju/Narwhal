"""CPU allocation, process pinning and CPU time accounting for the router benchmark."""

from __future__ import annotations

import ctypes
import os
import signal
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

# Option number of PR_SET_PDEATHSIG in linux/prctl.h.
PR_SET_PDEATHSIG = 1
LIBC = ctypes.CDLL(None, use_errno=True)


@dataclass(frozen=True)
class Allocation:
    """CPUs assigned to the router, the clients, the engines and the driver."""

    router: int
    router_siblings: list[int]
    clients: list[int]
    engines: list[int]
    driver: int


def parse_cpu_list(text: str) -> list[int]:
    """CPUs named by a list such as 0-3,8."""
    cpus: list[int] = []
    for part in text.strip().split(","):
        low, _, high = part.partition("-")
        cpus.extend(range(int(low), int(high or low) + 1))
    if not cpus or len(set(cpus)) != len(cpus):
        raise ValueError(f"CPU list {text.strip()!r} must name each CPU once")
    return cpus


def thread_siblings(cpu: int) -> list[int]:
    """Hardware threads that share a core with a CPU, the CPU included."""
    return parse_cpu_list(
        Path(f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list").read_text()
    )


def allocate(cpus: list[int], siblings: list[int], clients: int, engines: int) -> Allocation:
    """Assign the first CPU to the router, leave its sibling threads idle and share the rest."""
    router = cpus[0]
    router_siblings = [cpu for cpu in siblings if cpu != router]
    idle = set(router_siblings) & set(cpus)
    free = [cpu for cpu in cpus[1:] if cpu not in idle]
    need = 2 + clients + engines + len(idle)
    if len(cpus) < need:
        raise ValueError(
            f"--cpus holds {len(cpus)} CPUs; the run needs {need}: router, "
            f"{len(idle)} idle router siblings, {clients} clients, {engines} engines and the driver"
        )
    return Allocation(
        router=router,
        router_siblings=router_siblings,
        clients=free[:clients],
        engines=free[clients : clients + engines],
        driver=free[-1],
    )


def pinned(cpu: int) -> Callable[[], None]:
    """Child setup hook that pins the process to one CPU and terminates it when the driver dies."""

    def setup() -> None:
        if LIBC.prctl(PR_SET_PDEATHSIG, int(signal.SIGTERM), 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "prctl(PR_SET_PDEATHSIG) failed")
        os.sched_setaffinity(0, {cpu})

    return setup


def proc_cpu_seconds(stat_text: str) -> float:
    """User and system CPU seconds from the text of /proc/<pid>/stat."""
    # utime and stime are fields 14 and 15 of /proc/<pid>/stat, at 11 and 12 after the comm field.
    values = stat_text[stat_text.rindex(")") + 1 :].split()
    return (int(values[11]) + int(values[12])) / os.sysconf("SC_CLK_TCK")


def proc_seconds(pid: int) -> float:
    """User and system CPU seconds used by a process."""
    return proc_cpu_seconds(Path(f"/proc/{pid}/stat").read_text())


def cpu_times(proc_stat_text: str, cpu: int) -> dict[str, int]:
    """Busy, interrupt and total ticks of one CPU from the text of /proc/stat."""
    name = f"cpu{cpu}"
    for line in proc_stat_text.splitlines():
        values = line.split()
        if values and values[0] == name:
            user, nice, system, idle, iowait, irq, softirq, steal = (int(v) for v in values[1:9])
            return {
                "busy": user + nice + system,
                "irq": irq + softirq,
                "total": user + nice + system + idle + iowait + irq + softirq + steal,
            }
    raise ValueError(f"/proc/stat has no {name} line")
