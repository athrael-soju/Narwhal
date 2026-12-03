"""Router saturation checks on event loop lag and request sizing delay."""

from __future__ import annotations

import asyncio
from bisect import bisect_left, insort
from collections import deque
from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .router.routing import NarwhalRouter

LAG_PROBE_S = 0.05
SIZING_WINDOW_S = 2.0
SIZING_MIN_SAMPLES = 8
SATURATED_TTFT_SHARE = 0.25


async def measure_loop_lag(router: NarwhalRouter) -> None:
    """Measure the event loop lag of the router every 50 ms."""
    loop = asyncio.get_running_loop()
    while True:
        started = loop.time()
        await asyncio.sleep(LAG_PROBE_S)
        router.loop_lag_s = max(0.0, loop.time() - started - LAG_PROBE_S)


def saturation_threshold(router: NarwhalRouter) -> float:
    """Delay in seconds at which the router counts as saturated."""
    return SATURATED_TTFT_SHARE * router.scheduler.slo.ttft_s


def saturated(router: NarwhalRouter) -> bool:
    """Whether the event loop lag or the median sizing delay reached the threshold."""
    threshold = saturation_threshold(router)
    return router.loop_lag_s >= threshold or router.sizing_delays.median() >= threshold


class RecentDelays:
    """Delays observed in a sliding time window, with their median."""

    def __init__(
        self, window_s: float, clock: Callable[[], float], *, min_samples: int = 1
    ) -> None:
        self.window_s, self._clock, self.min_samples = window_s, clock, min_samples
        self._rows: deque[tuple[float, float]] = deque()
        self._sorted: list[float] = []

    def add(self, delay_s: float) -> None:
        """Record one delay."""
        self._rows.append((self._clock(), delay_s))
        insort(self._sorted, delay_s)

    def __len__(self) -> int:
        self._prune()
        return len(self._rows)

    def median(self) -> float:
        """Median delay in the window, or 0.0 below the minimum sample count."""
        self._prune()
        count = len(self._sorted)
        if count < self.min_samples or count == 0:
            return 0.0
        middle = count // 2
        if count % 2:
            return self._sorted[middle]
        return (self._sorted[middle - 1] + self._sorted[middle]) / 2

    def _prune(self) -> None:
        cutoff = self._clock() - self.window_s
        while self._rows and self._rows[0][0] < cutoff:
            _, delay = self._rows.popleft()
            del self._sorted[bisect_left(self._sorted, delay)]
