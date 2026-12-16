"""Identity of an SGLang engine from its server information."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

from ...config import EngineContract
from ...engines.attestation import HostStartReader, attested_launch, string_field

SERVER_INFO_PATH = "/server_info"
ATTESTED_FIELDS = frozenset(EngineContract().fields()) - {
    "connector_version",
    "cross_layers_blocks",
    "hybrid_kv_cache_manager",
    "kv_role",
    "transfer_mode",
    "enforce_handshake_compat",
}


async def server_info(
    client: httpx.AsyncClient, base: str, headers: Mapping[str, str] | None = None
) -> Any:
    """Server information reported by the engine."""
    info = await client.get(f"{base.rstrip('/')}{SERVER_INFO_PATH}", headers=headers)
    info.raise_for_status()
    return info.json()


def server_version(payload: Any) -> str:
    """Version in the server information."""
    return string_field(payload, "version", SERVER_INFO_PATH)


class SglangIdentity(HostStartReader):
    """Identity reader of an SGLang engine."""

    engine_name = "SGLang"
    contract_fields = ATTESTED_FIELDS
    sequence_flag = "--max-running-requests"
    identity_needs_key = True

    async def version(
        self, client: httpx.AsyncClient, base: str, headers: Mapping[str, str] | None = None
    ) -> str:
        """Version reported by the engine."""
        return server_version(await server_info(client, base, headers))

    def sequence_limit(self, attestation: Any) -> int | None:
        """Running request limit of the engine, the lower of its flag and the limit it serves."""
        flag = super().sequence_limit(attestation)
        served = attested_launch(attestation).get("max_running_requests")
        if type(served) is not int or served < 1:
            return flag
        return served if flag is None else min(flag, served)

    def kv_lease(self, attestation: Any) -> int | None:
        """KV lease of the engine, which SGLang does not have."""
        return None
