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
    """Where a reader finds a number: a sample's value, or the value of one of its labels.

    Without a name, every sample that carries `label` counts. Values that are not finite numbers
    are skipped.
    """

    name: str | None = None
    label: str | None = None

    def values(self, among: Iterable[Sample]) -> list[float]:
        """Return this series' numbers among the samples."""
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
    # The engine route whose text the methods below read.
    path: ClassVar[str] = "/metrics"
    dashboard_series: ClassVar[Mapping[str, str]] = {}
    # The histogram whose `_count` and `_sum` count KV transfers and their seconds.
    transfer_series: ClassVar[str | None] = None
    # The KV cache size in tokens, and the tokens per cache block; None where the engine
    # publishes neither.
    kv_capacity_series: ClassVar[Series | None]
    block_tokens_series: ClassVar[Series | None]
    # The prompt tokens the prefix cache served, summed over the series' samples.
    prefix_hits_series: ClassVar[Series | None]

    def kv_capacity(self, metrics: str) -> int | None:
        values = [int(value) for value in _read(self.kv_capacity_series, metrics)]
        return min(values) if values else None

    def cache_block_tokens(self, metrics: str) -> int | None:
        values = {int(value) for value in _read(self.block_tokens_series, metrics)}
        return values.pop() if len(values) == 1 and min(values) > 0 else None

    def prefix_cache_hits(self, metrics: str) -> int | None:
        """Return the prompt tokens the prefix cache served, or None where none are reported."""
        values = _read(self.prefix_hits_series, metrics)
        return round(sum(values)) if values else None

    def transfer_totals(self, metrics: str) -> tuple[float, float] | None:
        """Return the transfer count and seconds, or None where the engine reports neither."""
        if self.transfer_series is None:
            return None
        found = self.transfer_samples(samples(metrics))
        count = Series(f"{self.transfer_series}_count").values(found)
        seconds = Series(f"{self.transfer_series}_sum").values(found)
        if not count and not seconds:
            return None
        return sum(count), sum(seconds)

    def transfer_samples(self, found: list[Sample]) -> list[Sample]:
        """Return the samples of `transfer_series` that count completed transfers."""
        return found


def _read(series: Series | None, metrics: str) -> list[float]:
    return series.values(samples(metrics)) if series is not None else []
