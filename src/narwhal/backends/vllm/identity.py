"""Identity of a vLLM engine from its version and metrics routes."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from typing import Any

import httpx

from ...engines.attestation import (
    EngineIdentity,
    EngineIdentityReader,
    attested_option,
    read_string,
)
from ...observability.metrics.families import samples, values


def parse_process_start(metrics: str) -> float:
    """Process start time in the metrics text of an engine."""
    found = values(samples(metrics), "process_start_time_seconds")
    if not found:
        raise ValueError("/metrics has no process_start_time_seconds")
    value = found[0]
    if not math.isfinite(value) or value <= 0:
        raise ValueError("process_start_time_seconds must be positive and finite")
    return value


class VllmIdentity(EngineIdentityReader):
    """Identity reader of a vLLM engine."""

    sequence_flag = "--max-num-seqs"

    async def version(
        self, client: httpx.AsyncClient, base: str, headers: Mapping[str, str] | None = None
    ) -> str:
        """Version reported by the engine."""
        return await read_string(client, base, "/version", "version", headers)

    async def read(
        self,
        client: httpx.AsyncClient,
        base: str,
        headers: Mapping[str, str] | None = None,
        *,
        process_start: float | None = None,
    ) -> EngineIdentity:
        """Version and process start of the running engine."""
        version = await self.version(client, base, headers)
        return EngineIdentity(version, await self._metrics_start(client, base, headers))

    async def process_start(self, client: httpx.AsyncClient, base: str) -> float:
        """Process start time in the metrics of the engine."""
        return await self._metrics_start(client, base, None)

    async def _metrics_start(
        self, client: httpx.AsyncClient, base: str, headers: Mapping[str, str] | None
    ) -> float:
        response = await client.get(f"{base.rstrip('/')}/metrics", headers=headers)
        response.raise_for_status()
        return parse_process_start(response.text)

    def kv_lease(self, attestation: Any) -> int | None:
        """KV lease in seconds from the attested NIXL connector configuration."""
        value = attested_option(attestation, "--kv-transfer-config")
        if value is None:
            return None
        try:
            config = json.loads(value)
        except ValueError:
            return None
        if not isinstance(config, dict):
            return None
        extra = config.get("kv_connector_extra_config")
        lease = extra.get("kv_lease_duration") if isinstance(extra, dict) else None
        if config.get("kv_connector") != "NixlConnector" or type(lease) is not int or lease < 1:
            return None
        return lease
