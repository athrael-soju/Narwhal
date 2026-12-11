"""Prefill and decode seat limits of each engine."""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .router.routing import NarwhalRouter


class InputLengths:
    """Prompt lengths seen in a sliding time window, with their mean."""

    def __init__(self, window_s: float, clock: Callable[[], float]) -> None:
        self.window_s, self._clock = window_s, clock
        self._rows: deque[tuple[float, int]] = deque()
        self._total = 0

    def add(self, input_len: int) -> None:
        """Record one prompt length."""
        self._rows.append((self._clock(), input_len))
        self._total += input_len

    def mean(self) -> float | None:
        """Mean prompt length in the window, or None when the window is empty."""
        cutoff = self._clock() - self.window_s
        while self._rows and self._rows[0][0] < cutoff:
            self._total -= self._rows.popleft()[1]
        return self._total / len(self._rows) if self._rows else None


def decode_seats(router: NarwhalRouter, iid: str) -> int:
    """Decode seat limit of an engine, or 0 when it has none."""
    profile = router.profiles.get(iid)
    limits = [
        limit
        for limit in (
            router.sequence_limits.get(iid),
            profile.decode_max_requests if profile is not None else None,
        )
        if limit is not None and limit > 0
    ]
    return min(limits) if limits else 0


def prefill_seats(router: NarwhalRouter, iid: str) -> int:
    """Mean-length prompts that an engine prefills within the TTFT target, or 0 when unknown."""
    profile = router.profiles.get(iid)
    mean = router.input_lengths.mean()
    if profile is None or mean is None:
        return 0
    seconds = profile.prefill_time(max(1, round(mean)))
    if seconds <= 0:
        return 0
    ttft_s = router.cfg.slo.ttft_s
    if profile.ttft_queue_c is None:
        return max(1, math.floor(ttft_s / seconds))
    # Each prompt after the first adds its time without the curve constant, plus the queue
    # constant, as in the prefill price.
    step = max(0.0, seconds - profile.ttft_c) + profile.ttft_queue_c
    if step <= 0:
        return 0
    return max(1, 1 + math.floor((ttft_s - seconds) / step))


def decode_seat_map(router: NarwhalRouter) -> dict[str, int]:
    """Decode seat limit of every engine."""
    return {iid: decode_seats(router, iid) for iid in router.monitor.instances}


def snapshot(router: NarwhalRouter) -> dict[str, Any]:
    """Mean prompt length and seat limits of each engine."""
    mean = router.input_lengths.mean()
    return {
        "mean_input_len": None if mean is None else round(mean, 1),
        "engines": {
            iid: {
                "prefill": prefill_seats(router, iid),
                "decode": decode_seats(router, iid),
                "sequence_limit": router.sequence_limits.get(iid),
            }
            for iid in sorted(router.monitor.instances)
        },
    }
