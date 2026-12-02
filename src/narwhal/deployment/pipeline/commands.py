"""Time limits, interruption and failures of the commands a stage runs, on any target."""

from __future__ import annotations

import math
import re
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from ..spec.hosts import Host

# NARWHAL_STAGE_<STAGE>_TIMEOUT_SECONDS and NARWHAL_STAGE_TIMEOUT_SECONDS override these seconds.
STAGE_LIMITS = {
    "access": 60.0,
    "model": 21600.0,
    "discover": 3600.0,
    "images": 1800.0,
    "roles": 600.0,
    "engine-inspect": 300.0,
    "engine-prepare": 300.0,
    "engine-check": 1800.0,
    "engine-start": 1800.0,
    "engine-probe": 300.0,
    "cache-capture": 600.0,
    "transfer-measure": 900.0,
    "fabric-budget": 300.0,
    "fabric-edge": 300.0,
    "fleet-inventory": 60.0,
    "attest-capture": 900.0,
    "sidecar-start": 300.0,
    "sidecar-verify": 300.0,
    "finalize-fleet": 300.0,
    "profile": 7200.0,
    "calibrate": 7200.0,
    "fleet-limits": 300.0,
    "preflight": 3600.0,
    "witness-start": 300.0,
    "router-start": 600.0,
    "load-balancer": 300.0,
    "monitoring": 600.0,
    "trial": 3600.0,
    "down": 300.0,
    "deployment-status": 60.0,
}
# `timeout` reads a zero duration as no limit, and `bounded` passes milliseconds.
MIN_STAGE_LIMIT_S = 0.001


def stage_limit(env: Mapping[str, str], stage: str) -> float:
    """Return the seconds one remote command of `stage` may run."""
    default = STAGE_LIMITS[stage]
    for name in (
        "NARWHAL_STAGE_" + re.sub(r"[^A-Z0-9]", "_", stage.upper()) + "_TIMEOUT_SECONDS",
        "NARWHAL_STAGE_TIMEOUT_SECONDS",
    ):
        if name in env:
            try:
                value = float(env[name])
            except ValueError:
                value = math.nan
            if not math.isfinite(value) or value < MIN_STAGE_LIMIT_S:
                raise ValueError(f"{name} must be finite and at least {MIN_STAGE_LIMIT_S:g}")
            return value
    return default


class RemoteError(RuntimeError):
    """A remote command failed on the named host."""

    def __init__(self, host: str, stage: str, operation: str, log: Path, cause: str = ""):
        self.stage = stage
        self.context = {"host": host, "operation": operation, "log": str(log)}
        super().__init__(f"{host}: blocked at {operation}{cause}; inspect {log}")


class RemoteTimeout(TimeoutError):
    """A remote command exceeded its stage's time limit on the named host."""

    def __init__(self, host: str, stage: str, operation: str, log: Path, limit: float):
        self.stage = stage
        self.context = {
            "host": host,
            "operation": operation,
            "log": str(log),
            "budget_seconds": limit,
        }
        super().__init__(
            f"{host}: {operation} exceeded the {limit:g}s {stage} time limit; inspect {log}"
        )


class CommandCancelled(KeyboardInterrupt):
    """Another thread interrupted this thread's host command through its `Interruption`."""


class Interruption:
    """A handle that lets another thread interrupt the host commands one thread runs.

    A thread runs its commands under `interruptible(interruption)`.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending = False
        self._running: set[str] = set()
        self._hit: set[str] = set()

    def interrupt(self) -> None:
        with self._lock:
            if not self._running:
                self._pending = True
            self._hit |= self._running

    def _take(self) -> bool:
        """Whether an interruption waits for the next command, which takes it."""
        with self._lock:
            pending, self._pending = self._pending, False
            return pending

    def _enter(self, token: str) -> None:
        with self._lock:
            self._running.add(token)
            if self._pending:
                self._pending = False
                self._hit.add(token)

    def _interrupted(self, token: str) -> bool:
        """Return whether an interruption reached the command `token` names."""
        with self._lock:
            if token in self._hit:
                self._hit.discard(token)
                return True
            return False

    def _leave(self, token: str) -> None:
        with self._lock:
            self._running.discard(token)
            if token in self._hit:
                self._hit.discard(token)
                self._pending = True


_THREAD = threading.local()


def current_interruption() -> Interruption | None:
    """Return the `Interruption` this thread's host commands run under, if any."""
    found: Interruption | None = getattr(_THREAD, "interruption", None)
    return found


@contextmanager
def interruptible(interruption: Interruption | None) -> Iterator[None]:
    """Run this thread's host commands under `interruption` until the block ends."""
    previous = current_interruption()
    _THREAD.interruption = interruption
    try:
        yield
    finally:
        _THREAD.interruption = previous


class Shell(Protocol):
    """Runs a stage's script on a host: over SSH, in the host's image or in a Kubernetes Job."""

    def run(
        self,
        host: Host,
        stage: str,
        operation: str,
        script: str,
        *,
        payload: Path | None = None,
        reason: str | None = None,
    ) -> str:
        """Run `script` on `host` within its stage's time limit and return its output."""
        ...
