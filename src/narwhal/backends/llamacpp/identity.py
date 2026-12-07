"""Identity and properties of a llama.cpp engine."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

from ...engines.attestation import HostStartReader, read_string

PROPS_PATH = "/props"


def context_tokens(props: Any) -> int | None:
    """Context size in the engine properties."""
    settings = props.get("default_generation_settings") if isinstance(props, dict) else None
    limit = settings.get("n_ctx") if isinstance(settings, dict) else None
    return limit if type(limit) is int and limit > 0 else None


def slot_count(props: Any) -> int | None:
    """Number of slots in the engine properties."""
    slots = props.get("total_slots") if isinstance(props, dict) else None
    return slots if type(slots) is int and slots > 0 else None


class LlamacppIdentity(HostStartReader):
    """Identity reader of a llama.cpp engine."""

    engine_name = "llama.cpp"
    contract_fields = frozenset()
    sequence_flag = "--parallel"
    identity_needs_key = True

    async def version(
        self, client: httpx.AsyncClient, base: str, headers: Mapping[str, str] | None = None
    ) -> str:
        """Build reported by the engine."""
        return await read_string(client, base, PROPS_PATH, "build_info", headers)

    def kv_lease(self, attestation: Any) -> int | None:
        """KV lease of the engine, which llama.cpp does not have."""
        return None
