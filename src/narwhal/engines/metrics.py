from __future__ import annotations

import math
from abc import ABC
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import ClassVar

from ..observability.metrics.exposition import Sample, parse


@dataclass(frozen=True)
class Series:
    name: str | None = None
    label: str | None = None

    def values(self, samples: Iterable[Sample]) -> list[float]:
        found = []
        for sample in samples:
            if self.name is not None and sample.name != self.name:
                continue
            if self.label is None:
                value = sample.value
            else:
                try:
                    value = float(sample.labels[self.label])
                except (KeyError, ValueError):
                    continue
            if math.isfinite(value):
                found.append(value)
        return found


class EngineMetrics(ABC):
    path: ClassVar[str] = "/metrics"
    dashboard_series: ClassVar[Mapping[str, str]] = {}
    transfer_series: ClassVar[str | None] = None
    kv_capacity_series: ClassVar[Series | None]
    block_tokens_series: ClassVar[Series | None]
    prefix_hits_series: ClassVar[Series | None]

    def kv_capacity(self, metrics: str) -> int | None:
        values = [int(value) for value in _read(self.kv_capacity_series, metrics)]
        return min(values) if values else None

    def cache_block_tokens(self, metrics: str) -> int | None:
        values = {int(value) for value in _read(self.block_tokens_series, metrics)}
        return values.pop() if len(values) == 1 and min(values) > 0 else None

    def prefix_cache_hits(self, metrics: str) -> int | None:
        values = _read(self.prefix_hits_series, metrics)
        return round(sum(values)) if values else None

    def transfer_totals(self, metrics: str) -> tuple[float, float] | None:
        if self.transfer_series is None:
            return None
        samples = self.transfer_samples(parse(metrics))
        count = Series(f"{self.transfer_series}_count").values(samples)
        seconds = Series(f"{self.transfer_series}_sum").values(samples)
        if not count and not seconds:
            return None
        return sum(count), sum(seconds)

    def transfer_samples(self, samples: list[Sample]) -> list[Sample]:
        return samples


def _read(series: Series | None, metrics: str) -> list[float]:
    return series.values(parse(metrics)) if series is not None else []
