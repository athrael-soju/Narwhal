"""Bounded demand history and weighted median."""

from __future__ import annotations

import math
from array import array
from bisect import bisect_left, insort
from collections.abc import Callable, Hashable, Iterator, Sequence
from dataclasses import dataclass
from typing import Generic, TypeVar

T = TypeVar("T", bound=Hashable)


@dataclass
class Cohort(Generic[T]):
    """Group of identical observations in one time bucket."""

    value: T
    first: float
    last: float
    count: int = 1
    overflow: bool = False
    # Observation times in ascending order, kept once the cohort holds a second observation.
    # Each retained observation adds about 8 bytes, so memory grows with the arrival rate.
    times: array[float] | None = None


def _since(row: Cohort[T], cutoff: float) -> Cohort[T]:
    """Copy of a cohort last seen since a time, without its observations before that time."""
    times: Sequence[float] = (row.first,) if row.times is None else row.times
    start = bisect_left(times, cutoff)
    return Cohort(row.value, times[start], row.last, row.count - start, row.overflow)


class DemandWindow(Generic[T]):
    """Bucketed history of observations with a bounded number of distinct values in each bucket."""

    def __init__(
        self,
        clock: Callable[[], float],
        *,
        retained_s: float,
        bucket_s: float,
        merge: Callable[[T, T], T],
        max_shapes: int = 128,
    ) -> None:
        if not (math.isfinite(retained_s) and retained_s > 0):
            raise ValueError("retained_s must be finite and positive")
        if not (math.isfinite(bucket_s) and bucket_s > 0):
            raise ValueError("bucket_s must be finite and positive")
        if max_shapes < 1:
            raise ValueError("max_shapes must be positive")
        self._clock = clock
        self.retained_s = retained_s
        self.bucket_s = bucket_s
        self.max_shapes = max_shapes
        self._merge = merge
        self._buckets: dict[int, dict[T, Cohort[T]]] = {}
        self._overflow: dict[int, Cohort[T]] = {}
        # Total observations per bucket. Every cohort's last timestamp lies in its own bucket,
        # so count() can sum whole buckets strictly after the cutoff bucket.
        self._totals: dict[int, int] = {}
        self._head = math.floor(clock() / bucket_s)

    def prune(self, now: float | None = None) -> None:
        """Remove the buckets older than the retention period."""
        index = math.floor((self._clock() if now is None else now) / self.bucket_s)
        if index <= self._head:
            return
        self._head = index
        cutoff = index - math.ceil(self.retained_s / self.bucket_s)
        for old in [key for key in self._buckets if key < cutoff]:
            del self._buckets[old]
            self._overflow.pop(old, None)
            self._totals.pop(old, None)

    def add(self, value: T, *, at: float | None = None) -> Cohort[T] | None:
        """Record one observation and return its cohort."""
        now = self._clock()
        seen = now if at is None else at
        self.prune(max(now, seen))
        index = math.floor(seen / self.bucket_s)
        if index < self._head - math.ceil(self.retained_s / self.bucket_s):
            return None
        bucket = self._buckets.setdefault(index, {})
        self._totals[index] = self._totals.get(index, 0) + 1
        row = bucket.get(value)
        if row is None:
            if len(bucket) < self.max_shapes:
                row = bucket[value] = Cohort(value, seen, seen)
                return row
            row = self._overflow.get(index)
            if row is None:
                row = self._overflow[index] = Cohort(value, seen, seen, overflow=True)
                return row
            row.value = self._merge(row.value, value)
        row.count += 1
        if row.times is None:
            row.times = array("d", (row.first,))
        if seen >= row.last:
            row.times.append(seen)
        else:
            insort(row.times, seen)
        row.first = min(row.first, seen)
        row.last = max(row.last, seen)
        return row

    def replace(self, row: Cohort[T] | None, value: T, *, at: float) -> Cohort[T] | None:
        """Move one observation from its cohort to the cohort of a new value."""
        self.prune()
        index = math.floor(at / self.bucket_s)
        bucket = self._buckets.get(index)
        if row is None or bucket is None:
            return None
        present = self._overflow.get(index) is row if row.overflow else bucket.get(row.value) is row
        if not present:
            return None
        if not row.overflow and row.value == value:
            return row
        row.count -= 1
        self._totals[index] -= 1
        if not row.count:
            if row.overflow:
                del self._overflow[index]
            else:
                del bucket[row.value]
        elif row.times is not None:
            del row.times[min(bisect_left(row.times, at), row.count)]
            row.first, row.last = row.times[0], row.times[-1]
        return self.add(value, at=at)

    def _cut(self, index: int, cutoff: float) -> Iterator[Cohort[T]]:
        """Cohorts of one bucket without their observations before a time."""
        for row in self._buckets[index].values():
            if row.last >= cutoff:
                yield row if row.first >= cutoff else _since(row, cutoff)
        overflow = self._overflow.get(index)
        if overflow is not None and overflow.last >= cutoff:
            yield overflow if overflow.first >= cutoff else _since(overflow, cutoff)

    def rows(self, since: float | None = None) -> Iterator[Cohort[T]]:
        """Cohorts of the observations since a time."""
        self.prune()
        cutoff = self._clock() - self.retained_s if since is None else since
        position = cutoff / self.bucket_s
        for index, bucket in self._buckets.items():
            if index > position:
                yield from bucket.values()
                if (overflow := self._overflow.get(index)) is not None:
                    yield overflow
            elif index + 1 > position:
                yield from self._cut(index, cutoff)

    def count(self, since: float | None = None) -> int:
        """Number of observations since a time."""
        self.prune()
        cutoff = self._clock() - self.retained_s if since is None else since
        if not math.isfinite(cutoff / self.bucket_s):
            return sum(row.count for row in self.rows(since))
        edge = math.floor(cutoff / self.bucket_s)
        total = sum(count for index, count in self._totals.items() if index > edge)
        if edge in self._buckets:
            total += sum(row.count for row in self._cut(edge, cutoff))
        return total

    def evidence(self, since: float) -> tuple[int, float | None]:
        """Number and earliest time of the observations at or after a time."""
        rows = list(self.rows(since))
        return sum(row.count for row in rows), min((row.first for row in rows), default=None)

    def clear(self) -> None:
        """Remove every observation."""
        self._buckets.clear()
        self._overflow.clear()
        self._totals.clear()

    def summary(self) -> dict[str, int | float]:
        """Size and bounds of the retained history."""
        rows = list(self.rows())
        return {
            "bucket_s": self.bucket_s,
            "retained_s": self.retained_s,
            "cell_limit": (math.ceil(self.retained_s / self.bucket_s) + 1) * (self.max_shapes + 1),
            "cells": sum(len(bucket) for bucket in self._buckets.values()) + len(self._overflow),
            "observations": sum(row.count for row in rows),
            "overflow_observations": sum(row.count for row in rows if row.overflow),
        }


def weighted_median(values: list[tuple[float, int]]) -> float:
    """Median of values weighted by their counts."""
    count = sum(weight for _, weight in values)
    if not count:
        raise ValueError("median requires observations")
    lower, upper = (count - 1) // 2, count // 2
    consumed = 0
    low = 0.0
    for value, weight in sorted(values):
        consumed += weight
        if consumed - weight <= lower < consumed:
            low = value
        if consumed > upper:
            return (low + value) / 2
    raise AssertionError("invalid observation weights")
