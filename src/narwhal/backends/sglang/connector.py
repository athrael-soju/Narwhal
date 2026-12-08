"""KV handoff between SGLang engines through a bootstrap room."""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from typing import Any, ClassVar

from ...engines.connector import PrefillResult, RendezvousConnector

BOOTSTRAP_FIELDS = ("bootstrap_host", "bootstrap_port", "bootstrap_room")
FAKE_BOOTSTRAP_HOST = "2.2.2.2"


class SglangRendezvous(RendezvousConnector):
    """Handoff in which both legs join the bootstrap room of the prefill engine."""

    diagnostics_fields: ClassVar[tuple[str, ...]] = BOOTSTRAP_FIELDS
    decode_wait_s: ClassVar[float] = 30.0

    def handoff_bound(self, lease_s: int) -> float:
        """Seconds that a handoff stays usable under a KV lease."""
        return float(lease_s)

    def rendezvous(self, producer: Mapping[str, Any]) -> dict[str, Any]:
        """Bootstrap address of the producer with a new room for the request."""
        bootstrap = producer.get("bootstrap")
        fields: dict[str, Any] = dict(bootstrap) if isinstance(bootstrap, Mapping) else {}
        fields["bootstrap_room"] = secrets.randbits(63)
        return fields

    def prefill_body(
        self, body: dict[str, Any], rendezvous: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Request body of the prefill leg, with the bootstrap fields."""
        return {**body, **(rendezvous or {})}

    def decode_body(
        self,
        body: dict[str, Any],
        *,
        result: PrefillResult | None = None,
        rendezvous: dict[str, Any] | None,
        url: str = "",
        endpoint: str = "",
    ) -> dict[str, Any]:
        """Request body of the decode leg, with the bootstrap fields."""
        return {**_lengths(body), **(rendezvous or {}), "stream": True}


def _lengths(body: dict[str, Any]) -> dict[str, Any]:
    if "max_completion_tokens" not in body:
        return dict(body)
    leg = dict(body)
    limit = leg.pop("max_completion_tokens")
    if type(limit) is int and limit > 0:
        leg["max_tokens"] = limit
    return leg


class MooncakeConnector(SglangRendezvous):
    """SGLang handoff over the Mooncake transfer engine."""

    name = "mooncake"
    contract_name = "mooncake"
