"""GPU busy time and energy of a benchmark point, from samples of NVIDIA DCGM exporters."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass
from itertools import pairwise
from typing import Any

from narwhal.observability.metrics import families

# dcgm-exporter 4.9.0 renamed its default fields and changed their units. Each reading lists the
# current name first and an earlier name with the factor that converts it.
READINGS = {
    "utilization": (("DCGM_FI_DEV_GPU_UTIL_RATIO", 1.0), ("DCGM_FI_DEV_GPU_UTIL", 0.01)),
    "power_w": (("DCGM_FI_DEV_BOARD_POWER_WATTS", 1.0), ("DCGM_FI_DEV_POWER_USAGE", 1.0)),
    "energy_j": (
        ("DCGM_FI_DEV_GPU_ENERGY_JOULES_TOTAL", 1.0),
        ("DCGM_FI_DEV_TOTAL_ENERGY_CONSUMPTION", 0.001),
    ),
}

Reading = dict[str, float]


@dataclass(frozen=True)
class GpuUsage:
    """Time, busy time and energy of one GPU over a benchmark point."""

    gpu: str
    window_s: float
    busy_s: float
    energy_j: float | None
    energy_source: str | None


def gpu_readings(document: str, gpus: Collection[str] = ()) -> dict[str, Reading]:
    """Utilization, power and energy of each GPU in one exporter scrape, by GPU UUID or index."""
    found: dict[str, Reading] = {}
    for sample in families.samples(document):
        index, uuid = sample.labels.get("gpu"), sample.labels.get("UUID")
        if index is None and uuid is None:
            continue
        if gpus and index not in gpus and uuid not in gpus:
            continue
        for field, names in READINGS.items():
            for rank, (name, factor) in enumerate(names):
                if sample.name != name:
                    continue
                reading = found.setdefault(uuid or str(index), {})
                if rank == 0 or field not in reading:
                    reading[field] = sample.value * factor
    return found


def _combined(sources: set[str | None]) -> str | None:
    """Source of a sum of energies: the one source, `mixed`, or None when a part is unknown."""
    if not sources or None in sources:
        return None
    return sources.pop() if len(sources) == 1 else "mixed"


def _usage(gpu: str, timeline: Sequence[tuple[float, Reading]]) -> GpuUsage:
    utilization = [(at, r["utilization"]) for at, r in timeline if "utilization" in r]
    busy = sum((t1 - t0) * (u0 + u1) / 2 for (t0, u0), (t1, u1) in pairwise(utilization))
    energy = 0.0
    sources: set[str | None] = set()
    for (t0, r0), (t1, r1) in pairwise(timeline):
        if "energy_j" in r0 and r1.get("energy_j", -1.0) >= r0["energy_j"]:
            energy += r1["energy_j"] - r0["energy_j"]
            sources.add("counter")
        elif "power_w" in r0 and "power_w" in r1:
            energy += (t1 - t0) * (r0["power_w"] + r1["power_w"]) / 2
            sources.add("power")
        else:
            sources.add(None)
    source = _combined(sources)
    return GpuUsage(gpu, timeline[-1][0] - timeline[0][0], busy, energy if source else None, source)


def gpu_usage(samples: Sequence[tuple[float, Mapping[str, Reading]]]) -> dict[str, Any] | None:
    """GPU-seconds allocated and busy, and joules used, over timed readings of every GPU."""
    timelines: dict[str, list[tuple[float, Reading]]] = {}
    for at, readings in sorted(samples, key=lambda item: item[0]):
        for gpu, reading in readings.items():
            timelines.setdefault(gpu, []).append((at, reading))
    if not timelines:
        return None
    usages = [_usage(gpu, timeline) for gpu, timeline in sorted(timelines.items())]
    allocated = sum(usage.window_s for usage in usages)
    busy = sum(usage.busy_s for usage in usages)
    energies = [usage.energy_j for usage in usages]
    return {
        "gpus": len(usages),
        "allocated_gpu_s": allocated,
        "busy_gpu_s": busy,
        "busy_share": busy / allocated if allocated else None,
        "energy_j": None if None in energies else sum(e for e in energies if e is not None),
        "energy_source": _combined({usage.energy_source for usage in usages}),
        "per_gpu": [asdict(usage) for usage in usages],
    }
