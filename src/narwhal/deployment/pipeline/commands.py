"""Stage time limits, remote command errors and interruption of running commands."""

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
MIN_STAGE_LIMIT_S = 0.001


def stage_limit(env: Mapping[str, str], stage: str) -> float:
    """Time limit of a stage in seconds, from the environment or the default."""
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
    """Failure of a remote operation on a host, with its log."""

    def __init__(self, host: str, stage: str, operation: str, log: Path, cause: str = ""):
        self.stage = stage
        self.context = {"host": host, "operation": operation, "log": str(log)}
        super().__init__(f"{host}: blocked at {operation}{cause}; inspect {log}")


class RemoteTimeout(TimeoutError):
    """Remote operation that exceeded the time limit of its stage."""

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
    """Interruption of a running remote command."""

    pass


class Interruption:
    """Interrupt request for the remote commands of one task."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending = False
        self._running: set[str] = set()
        self._hit: set[str] = set()

    def interrupt(self) -> None:
        """Interrupt the running commands, or the next command to start when none is running."""
        with self._lock:
            if not self._running:
                self._pending = True
            self._hit |= self._running

    def _take(self) -> bool:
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
    """Interruption that covers the current thread, if any."""
    found: Interruption | None = getattr(_THREAD, "interruption", None)
    return found


@contextmanager
def interruptible(interruption: Interruption | None) -> Iterator[None]:
    """Place the commands of the current thread under an interruption."""
    previous = current_interruption()
    _THREAD.interruption = interruption
    try:
        yield
    finally:
        _THREAD.interruption = previous


class Shell(Protocol):
    """Runner of scripts on the hosts of a fleet."""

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
        """Run a script on a host for a stage and return its output."""
        ...
