"""GPU busy time and energy of a benchmark point, from samples of NVIDIA DCGM exporters."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from itertools import pairwise
from typing import Any

from narwhal.observability.metrics import families

# dcgm-exporter 4.9.0 renamed its default fields and changed their units. For each reading, the
# current name comes first, then the earlier one, each with the factor that converts its value to
# the reading's unit.
READINGS = {
    "utilization": (("DCGM_FI_DEV_GPU_UTIL_RATIO", 1.0), ("DCGM_FI_DEV_GPU_UTIL", 0.01)),
    "power_w": (("DCGM_FI_DEV_BOARD_POWER_WATTS", 1.0), ("DCGM_FI_DEV_POWER_USAGE", 1.0)),
    "energy_j": (
        ("DCGM_FI_DEV_GPU_ENERGY_JOULES_TOTAL", 1.0),
        ("DCGM_FI_DEV_TOTAL_ENERGY_CONSUMPTION", 0.001),
    ),
}

Reading = dict[str, float]
Timeline = Sequence[tuple[float, Reading]]


@dataclass(frozen=True)
class GpuUsage:
    """Time, busy time and energy of one engine GPU within the measured span of a point."""

    engine: str
    gpu: str
    window_s: float
    utilization_s: float
    busy_s: float
    energy_j: float | None
    energy_source: str | None
    readings: int


def gpu_readings(document: str, gpus: Collection[str] = ()) -> dict[str, Reading]:
    """Utilization, power and energy of each GPU in one exporter scrape, by GPU UUID or index."""
    found: dict[str, Reading] = {}
    samples = list(families.samples(document))
    # With Kubernetes virtual GPUs, the exporter adds a series for each pod that shares a GPU,
    # next to the GPU's own series without a pod label.
    devices = {
        (sample.name, sample.labels.get("gpu"), sample.labels.get("UUID"))
        for sample in samples
        if not sample.labels.get("pod")
    }
    for sample in samples:
        index, uuid = sample.labels.get("gpu"), sample.labels.get("UUID")
        if index is None and uuid is None:
            continue
        if gpus and index not in gpus and uuid not in gpus:
            continue
        if sample.labels.get("pod") and (sample.name, index, uuid) in devices:
            continue
        for field, names in READINGS.items():
            for rank, (name, factor) in enumerate(names):
                if sample.name != name:
                    continue
                reading = found.setdefault(uuid or str(index), {})
                if rank == 0 or field not in reading:
                    reading[field] = sample.value * factor
    return found


def _combined(sources: Iterable[str | None]) -> str | None:
    """Source of a sum of energies: the one source, `mixed`, or None when a part is unknown."""
    found = set(sources)
    if not found or None in found:
        return None
    return found.pop() if len(found) == 1 else "mixed"


def _usage(engine: str, gpu: str, timeline: Timeline, start: float, end: float) -> GpuUsage:
    """Usage of one GPU from its readings, with energy only when they cover the whole span."""
    if not timeline:
        return GpuUsage(engine, gpu, 0.0, 0.0, 0.0, None, None, 0)
    measured = busy = energy = 0.0
    sources: list[str | None] = []
    for (t0, r0), (t1, r1) in pairwise(timeline):
        inside = max(0.0, min(t1, end) - max(t0, start))
        if not inside:
            continue
        share = inside / (t1 - t0)
        if "utilization" in r0 and "utilization" in r1:
            measured += inside
            busy += inside * (r0["utilization"] + r1["utilization"]) / 2
        if "energy_j" in r0 and r1.get("energy_j", -1.0) >= r0["energy_j"]:
            energy += share * (r1["energy_j"] - r0["energy_j"])
            sources.append("counter")
        elif "power_w" in r0 and "power_w" in r1:
            energy += inside * (r0["power_w"] + r1["power_w"]) / 2
            sources.append("power")
        else:
            sources.append(None)
    window = max(0.0, min(timeline[-1][0], end) - max(timeline[0][0], start))
    covered = timeline[0][0] <= start and timeline[-1][0] >= end
    source = _combined(sources) if covered else None
    energy_j = energy if source else None
    return GpuUsage(engine, gpu, window, measured, busy, energy_j, source, len(timeline))


def _summary(usages: Sequence[GpuUsage]) -> dict[str, Any]:
    """GPU count, allocated and busy GPU-seconds, and energy of a group of GPUs."""
    allocated = sum(usage.window_s for usage in usages)
    measured = sum(usage.utilization_s for usage in usages)
    busy = sum(usage.busy_s for usage in usages)
    energies = [usage.energy_j for usage in usages]
    return {
        "gpus": len(usages),
        "allocated_gpu_s": allocated,
        "busy_gpu_s": busy,
        "busy_share": busy / measured if measured else None,
        "energy_j": None if None in energies else sum(e for e in energies if e is not None),
        "energy_source": _combined(usage.energy_source for usage in usages),
    }


def gpu_usage(
    timelines: Mapping[tuple[str, str], Timeline], start: float, end: float
) -> dict[str, Any] | None:
    """GPU-seconds allocated and busy, and joules used, by engine and in all, between two times."""
    if not any(timelines.values()):
        return None
    usages = [
        _usage(engine, gpu, sorted(timeline, key=lambda item: item[0]), start, end)
        for (engine, gpu), timeline in sorted(timelines.items())
    ]
    engines = sorted({usage.engine for usage in usages})
    return _summary(usages) | {
        "engines": {
            engine: _summary([usage for usage in usages if usage.engine == engine])
            for engine in engines
        },
        "per_gpu": [asdict(usage) for usage in usages],
    }
