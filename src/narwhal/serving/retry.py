from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction

import httpx

from ..engines.client import EngineError
from ..engines.connector import HandoffExpired


def transient(exc: BaseException) -> bool:
    if isinstance(exc, HandoffExpired):
        return True
    if isinstance(exc, EngineError):
        return exc.status in (408, 429, 500, 502, 503, 504)
    if isinstance(exc, httpx.PoolTimeout):
        return False
    return isinstance(exc, httpx.NetworkError | httpx.TimeoutException | httpx.RemoteProtocolError)


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 2
    base_delay_s: float = 0.1
    max_delay_s: float = 1.0

    def delay(self, attempts: int, random_value: Callable[[], float] = random.random) -> float:
        return random_value() * min(self.max_delay_s, self.base_delay_s * 2 ** (attempts - 1))


class RetryBudget:
    def __init__(self, capacity: int, replenish: float) -> None:
        self.capacity = capacity
        self.replenish = Fraction(str(replenish))
        self._available = Fraction(capacity)
        self.reserved = 0
        self.spent = 0
        self.denied = 0

    @property
    def available(self) -> float:
        return float(self._available - self.reserved)

    def reserve(self) -> bool:
        if self._available - self.reserved < 1:
            self.denied += 1
            return False
        self.reserved += 1
        return True

    def spend(self) -> None:
        self.reserved -= 1
        self._available -= 1
        self.spent += 1

    def release(self) -> None:
        self.reserved -= 1

    def succeeded(self) -> None:
        self._available = min(Fraction(self.capacity), self._available + self.replenish)


def leg_failure_reason(exc: BaseException) -> str | None:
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
