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
    def __init__(
        self,
        cfg: FleetConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        process_start: ProcessRead | None = None,
    ) -> None:
        self.headers = cfg.engine_headers()
        specs = {endpoint(spec.url): spec for spec in cfg.engines}

        async def read(url: str) -> float:
            return await read_process_start_of(
                cfg, specs[endpoint(url)], transport=transport, identify=fetch_spec_identity
            )

        self.trust = FirstStartTrust(specs, process_start or read) if self.headers else None

    def hooks(self) -> Hooks | None:
        return None if self.trust is None else self.trust.hooks()

    def client(self, **options: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(headers=self.headers, event_hooks=self.hooks(), **options)

    def transport(self, inner: httpx.AsyncBaseTransport) -> httpx.AsyncBaseTransport:
        return inner if self.trust is None else self.trust.transport(inner)

    def engine_options(self) -> dict[str, Any]:
        trust = self.trust
        return {"trust": trust, "process_start": None if trust is None else trust.process_start}
