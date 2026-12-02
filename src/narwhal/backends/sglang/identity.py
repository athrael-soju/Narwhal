from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

from ...config import EngineContract
from ...engines.attestation import HostStartReader, string_field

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
    info = await client.get(f"{base.rstrip('/')}{SERVER_INFO_PATH}", headers=headers)
    info.raise_for_status()
    return info.json()


def server_version(payload: Any) -> str:
    return string_field(payload, "version", SERVER_INFO_PATH)


class SglangIdentity(HostStartReader):
    engine_name = "SGLang"
    contract_fields = ATTESTED_FIELDS
    sequence_flag = "--max-running-requests"
    # /server_info answers only with the engine credential.
    identity_needs_key = True

    async def version(
        self, client: httpx.AsyncClient, base: str, headers: Mapping[str, str] | None = None
    ) -> str:
        # /server_info also carries the engine's API keys. Only the version leaves this call.
        return server_version(await server_info(client, base, headers))

    def kv_lease(self, attestation: Any) -> int | None:
        # SGLang holds a producer's KV for its rendezvous, not for a lease.
        return None
