"""Retry rules: transient failures, backoff and the shared retry budget."""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction

import httpx

from ..engines.client import EngineError
from ..engines.connector import HandoffExpired
from ..engines.wire import local_resource_failure
from .outcomes import NoBuildDecode


def transient(exc: BaseException) -> bool:
    """Whether a failure may succeed on another attempt."""
    if isinstance(exc, HandoffExpired | NoBuildDecode):
        return True
    if local_resource_failure(exc):
        return False
    if isinstance(exc, EngineError):
        return exc.status in (408, 429, 500, 502, 503, 504)
    if isinstance(exc, httpx.PoolTimeout):
        return False
    return isinstance(exc, httpx.NetworkError | httpx.TimeoutException | httpx.RemoteProtocolError)


@dataclass(frozen=True)
class RetryPolicy:
    """Attempt limit and backoff bounds of request retries."""

    max_attempts: int = 2
    base_delay_s: float = 0.1
    max_delay_s: float = 1.0

    def delay(self, attempts: int, random_value: Callable[[], float] = random.random) -> float:
        """Jittered backoff in seconds before the next attempt."""
        return random_value() * min(self.max_delay_s, self.base_delay_s * 2 ** (attempts - 1))


class RetryBudget:
    """Shared credits that cap the retries of all requests."""

    def __init__(self, capacity: int, replenish: float) -> None:
        self.capacity = capacity
        self.replenish = Fraction(str(replenish))
        self._available = Fraction(capacity)
        self.reserved = 0
        self.spent = 0
        self.denied = 0

    @property
    def available(self) -> float:
        """Credits that are neither spent nor reserved."""
        return float(self._available - self.reserved)

    def reserve(self) -> bool:
        """Reserve one credit for a retry and return whether one was available."""
        if self._available - self.reserved < 1:
            self.denied += 1
            return False
        self.reserved += 1
        return True

    def spend(self) -> None:
        """Spend a reserved credit when its retry is dispatched."""
        self.reserved -= 1
        self._available -= 1
        self.spent += 1

    def release(self) -> None:
        """Return a reserved credit that was not used."""
        self.reserved -= 1

    def succeeded(self) -> None:
        """Replenish the budget for a request whose output started or that completed."""
        self._available = min(Fraction(self.capacity), self._available + self.replenish)


def leg_failure_reason(exc: BaseException) -> str | None:
    """Engine fault class of a failed leg, or None for a client error."""
    if local_resource_failure(exc):
        return "local_resource"
    if isinstance(exc, EngineError):
        status = exc.status
        if 400 <= status < 500 and status not in (408, 429):
            return None
        return "overloaded" if status in (408, 429) else "engine_error"
    if isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout):
        return "engine_dead"
    if isinstance(exc, httpx.PoolTimeout):
        return "local_pool"
    if isinstance(exc, httpx.TimeoutException | TimeoutError):
        return "timeout"
    return "engine_dead"
