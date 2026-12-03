"""Lifecycle of a backend's KV fabric."""

from __future__ import annotations

from typing import ClassVar

from ..runtime import listeners


class FabricLifecycle:
    """Peer release schedule and engine bind check of a backend's KV fabric."""

    release_after_s: ClassVar[tuple[float, ...]] = ()
    release_retry_s: ClassVar[float] = 0.0
    fabric_dual_stack: ClassVar[bool] = False

    def check_engine_bind(self, host: str, port: int, *, fabric: bool = False) -> None:
        """Check that an engine address can be bound."""
        listeners.check_engine_bind(host, port, dual_stack=fabric and self.fabric_dual_stack)
