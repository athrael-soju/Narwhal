"""Bounded history of SLO outcomes."""

from __future__ import annotations

import math
from collections.abc import Callable


class OutcomeWindow:
    """Bucketed counts of the requests that met the TTFT and TPOT targets."""

    def __init__(self, clock: Callable[[], float], bucket_s: float, retained_s: float) -> None:
        self._clock = clock
        if not (math.isfinite(bucket_s) and bucket_s > 0):
            raise ValueError(f"outcome_bucket_s must be positive, got {bucket_s}")
        if not (math.isfinite(retained_s) and retained_s > 0):
            raise ValueError(f"outcome_retained_s must be positive, got {retained_s}")
        self.bucket_s = bucket_s
        self.retained_s = retained_s
        self.buckets: dict[int, list[int]] = {}
        self._head = -1
        self.pruned_buckets = 0
        self.pruned_outcomes = 0

    def note_outcome(self, ttft_ok: bool, tpot_ok: bool, *, at: float | None = None) -> None:
        """Record whether one finished request met its TTFT and TPOT targets."""
        now = self._clock() if at is None else at
        index = math.floor(now / self.bucket_s)
        bucket = self.buckets.get(index)
        if bucket is None:
            bucket = self.buckets[index] = [0, 0, 0]
        if index > self._head:
            self._head = index
            self._prune_outcomes()
        bucket[0] += ttft_ok
        bucket[1] += tpot_ok
        bucket[2] += 1

    def _prune_outcomes(self) -> None:
        cutoff = self._head - int(self.retained_s / self.bucket_s)
        for index in [i for i in self.buckets if i < cutoff]:
            self.pruned_buckets += 1
            self.pruned_outcomes += self.buckets.pop(index)[2]

    def outcome_counts(self, since_s: float) -> tuple[int, int, int]:
        """TTFT passes, TPOT passes and total outcomes since a time."""
        start = math.floor(since_s / self.bucket_s)
        ttft_ok = tpot_ok = total = 0
        for index, bucket in self.buckets.items():
            if index >= start:
                ttft_ok += bucket[0]
                tpot_ok += bucket[1]
                total += bucket[2]
        return ttft_ok, tpot_ok, total

    def outcome_summary(self) -> dict[str, int | float]:
        """Size and coverage of the retained outcome history."""
        outcomes = sum(bucket[2] for bucket in self.buckets.values())
        covered_s = 0.0
        if self.buckets:
            oldest = min(self.buckets) * self.bucket_s
            covered_s = min(self.retained_s, max(0.0, self._clock() - oldest))
        return {
            "bucket_s": self.bucket_s,
            "retained_s": self.retained_s,
            "covered_s": covered_s,
            "buckets": len(self.buckets),
            "outcomes": outcomes,
            "pruned_buckets": self.pruned_buckets,
            "pruned_outcomes": self.pruned_outcomes,
        }
