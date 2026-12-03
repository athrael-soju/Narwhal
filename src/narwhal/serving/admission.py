"""Bounded first-in, first-out admission queue and its refusals."""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Generic, TypeVar, cast

T = TypeVar("T")


class QueueFull(Exception):
    """Refusal of a request that finds the queue at capacity."""

    pass


class PlacementRefused(Exception):
    """Refusal of a request whose cheapest placement fails an admission check."""

    def __init__(self, predicted_s: float, *, cause: str) -> None:
        super().__init__(f"{cause} refusal; cheapest placement prices TTFT at {predicted_s:.2f}s")
        self.predicted_s = predicted_s
        self.cause = cause


class QueueExpired(Exception):
    """Expiry of a request that waited in the queue to its wait limit or deadline."""

    def __init__(self, *, at_deadline: bool = False) -> None:
        super().__init__()
        self.at_deadline = at_deadline


@dataclass(eq=False)
class _Waiter(Generic[T]):
    reserve: Callable[[], T | None]
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    granted: bool = False
    result: T | None = None
    error: Exception | None = None


class AdmissionQueue(Generic[T]):
    """Queue of requests that wait in arrival order for a reservation."""

    def __init__(
        self,
        capacity: int,
        wait_s: float,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.capacity = capacity
        self.wait_s = wait_s
        self._clock = clock
        self._pending: OrderedDict[_Waiter[T], None] = OrderedDict()
        self._passing = False
        self._again = False
        self.high_water = 0

    def __len__(self) -> int:
        return len(self._pending)

    def notify(self) -> None:
        """Grant reservations from the head of the queue until one is unavailable."""
        if self._passing:
            self._again = True
            return
        self._passing = True
        try:
            self._again = True
            while self._again:
                self._again = False
                self._pass()
        finally:
            self._passing = False

    def _pass(self) -> None:
        while self._pending:
            waiter = next(iter(self._pending))
            try:
                result = waiter.reserve()
            except Exception as exc:
                waiter.error = exc
            else:
                if result is None:
                    waiter.wake.set()
                    return
                waiter.granted, waiter.result = True, result
            del self._pending[waiter]
            waiter.wake.set()

    def wake_all(self) -> None:
        """Wake every queued request so that it checks its admission again."""
        for waiter in self._pending:
            waiter.wake.set()

    async def acquire(
        self,
        reserve: Callable[[], T | None],
        *,
        deadline: float,
        wait_s: float | None = None,
        check: Callable[[], float | None] | None = None,
    ) -> T:
        """Reservation for a request, taken at once or after a wait in the queue."""
        now = self._clock()
        if now >= deadline:
            raise QueueExpired(at_deadline=True)
        if self._pending and len(self._pending) >= self.capacity:
            self.notify()
        if not self._pending:
            result = reserve()
            if result is not None:
                return result
        if len(self._pending) >= self.capacity:
            raise QueueFull
        recheck = self._recheck(check)
        limit = self.wait_s if wait_s is None else min(self.wait_s, wait_s)
        if limit <= 0:
            raise QueueExpired
        at_deadline = deadline <= now + limit
        expires = min(deadline, now + limit)
        waiter = _Waiter(reserve)
        self._pending[waiter] = None
        self.high_water = max(self.high_water, len(self._pending))
        try:
            while True:
                if waiter.error is not None:
                    raise waiter.error
                if waiter.granted:
                    return cast(T, waiter.result)
                rechecking = recheck is not None and recheck < expires
                bound = recheck if recheck is not None and rechecking else expires
                remaining = bound - self._clock()
                if remaining <= 0 and not rechecking:
                    raise QueueExpired(at_deadline=at_deadline)
                waiter.wake.clear()
                if remaining > 0:
                    try:
                        async with asyncio.timeout(remaining):
                            await waiter.wake.wait()
                    except TimeoutError as exc:
                        if not (rechecking or waiter.granted or waiter.error is not None):
                            raise QueueExpired(at_deadline=at_deadline) from exc
                if not (waiter.granted or waiter.error is not None):
                    recheck = self._recheck(check)
        finally:
            if waiter in self._pending:
                del self._pending[waiter]
                self.notify()

    def _recheck(self, check: Callable[[], float | None] | None) -> float | None:
        if check is None:
            return None
        recheck = check()
        return recheck if recheck is not None and recheck > self._clock() else None
