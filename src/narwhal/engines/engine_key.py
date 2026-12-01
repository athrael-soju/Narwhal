"""The engine key of one tool run, and the process check a connection passes before it."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import httpx

from .attestation import fetch_spec_identity, read_process_start_of
from .trust import FirstStartTrust, ProcessRead, endpoint

if TYPE_CHECKING:
    from ..config import FleetConfig

Hooks = dict[str, list[Callable[[httpx.Request], Awaitable[None]]]]


class EngineKey:
    """The fleet's engine key, for the connections of one tool run.

    A new connection to an engine of the fleet carries the key only once the engine's process
    start, read with no key, is the start that the run's first check of that engine read. A
    fleet without an engine key sends no key and checks nothing. `process_start` replaces the
    read from the engine or its attestation sidecar.
    """

    def __init__(
        self,
        cfg: FleetConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        process_start: ProcessRead | None = None,
    ) -> None:
        self.cfg = cfg
        self.headers = cfg.engine_headers()
        specs = {endpoint(spec.url): spec for spec in cfg.engines}

        async def read(url: str) -> float:
            return await read_process_start_of(
                cfg, specs[endpoint(url)], transport=transport, identify=fetch_spec_identity
            )

        self.trust = FirstStartTrust(specs, process_start or read) if self.headers else None

    def hooks(self) -> Hooks | None:
        """Return the `httpx` event hooks of a client that sends the key, or None with no key."""
        return None if self.trust is None else self.trust.hooks()

    def client(self, **options: Any) -> httpx.AsyncClient:
        """Return an `httpx` client that sends the key on engine connections that pass the check."""
        return httpx.AsyncClient(headers=self.headers, event_hooks=self.hooks(), **options)

    def transport(self, inner: httpx.AsyncBaseTransport) -> httpx.AsyncBaseTransport:
        """Return a transport that checks each engine connection `inner` opens."""
        return inner if self.trust is None else self.trust.transport(inner)

    def engine_options(self) -> dict[str, Any]:
        """Return the `EngineClient` options under which a connection passes the check."""
        trust = self.trust
        return {"trust": trust, "process_start": None if trust is None else trust.process_start}
