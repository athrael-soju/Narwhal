"""Readers of the Prometheus metrics exposed by an engine."""

from __future__ import annotations

import math
from abc import ABC
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import ClassVar

from prometheus_client.samples import Sample

from ..observability.metrics.families import samples


@dataclass(frozen=True)
class Series:
    """Metric series with its value in the sample or in a label."""

    name: str | None = None
    label: str | None = None

    def values(self, among: Iterable[Sample]) -> list[float]:
        """Finite values of the series in the samples."""
        found = []
        for sample in among:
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
    """Metric names and readers of an engine backend."""

    path: ClassVar[str] = "/metrics"
    dashboard_series: ClassVar[Mapping[str, str]] = {}
    transfer_series: ClassVar[str | None] = None
    kv_capacity_series: ClassVar[Series | None]
    block_tokens_series: ClassVar[Series | None]
    prefix_hits_series: ClassVar[Series | None]

    def kv_capacity(self, metrics: str) -> int | None:
        """KV cache capacity reported by the engine."""
        values = [int(value) for value in _read(self.kv_capacity_series, metrics)]
        return min(values) if values else None

    def cache_block_tokens(self, metrics: str) -> int | None:
        """Tokens in a cache block, when the engine reports one size."""
        values = {int(value) for value in _read(self.block_tokens_series, metrics)}
        return values.pop() if len(values) == 1 and min(values) > 0 else None

    def prefix_cache_hits(self, metrics: str) -> int | None:
        """Total prefix cache hits reported by the engine."""
        values = _read(self.prefix_hits_series, metrics)
        return round(sum(values)) if values else None

    def transfer_totals(self, metrics: str) -> tuple[float, float] | None:
        """Count and total seconds of the KV transfers reported by the engine."""
        if self.transfer_series is None:
            return None
        found = self.transfer_samples(samples(metrics))
        count = Series(f"{self.transfer_series}_count").values(found)
        seconds = Series(f"{self.transfer_series}_sum").values(found)
        if not count and not seconds:
            return None
        return sum(count), sum(seconds)

    def transfer_samples(self, found: list[Sample]) -> list[Sample]:
        """Samples that count toward the transfer totals."""
        return found


def _read(series: Series | None, metrics: str) -> list[float]:
    return series.values(samples(metrics)) if series is not None else []
