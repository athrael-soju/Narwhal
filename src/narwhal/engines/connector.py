"""KV handoff contract between a prefill engine and a decode engine."""

from __future__ import annotations

import json
import math
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal, Protocol


class HandoffExpired(Exception):
    """KV handoff that outlived its lease before decode used it."""

    ...


class HandoffStepError(Exception):
    """Failed engine call in a step of a staged handoff. Its message omits the engine's reply."""

    def __init__(self, status: int, detail: str, reply: str = "") -> None:
        super().__init__(f"handoff step failed ({status}): {detail[:240]}")
        self.status = status
        self.detail = detail
        self.reply = reply


class EngineCalls(Protocol):
    """Control calls made by a handoff to an engine."""

    async def get(self, url: str, path: str, *, timeout_s: float) -> dict[str, Any]:
        """JSON object fetched from an engine path."""
        ...

    async def post(
        self, url: str, path: str, body: dict[str, Any], *, timeout_s: float
    ) -> dict[str, Any]:
        """Post a body to an engine path and return the JSON reply."""
        ...


HandoffPhase = Literal["prefill", "decode"]


@dataclass(frozen=True)
class PrefillResult:
    """Handoff descriptor returned by a prefill leg."""

    connector: str
    producer_url: str
    endpoint: str
    producer_request_id: str | None
    descriptor_json: str = field(repr=False)
    exported_state: Literal["backend_owned_descriptor"] = field(
        default="backend_owned_descriptor", init=False
    )
    first_token: Literal["producer_output_discarded"] = field(
        default="producer_output_discarded", init=False
    )
    continuation: Literal["original_prompt"] = field(default="original_prompt", init=False)

    def parameters(self) -> dict[str, Any]:
        """Handoff parameters decoded from the descriptor."""
        params = json.loads(self.descriptor_json)
        if not isinstance(params, dict) or not params:
            raise ValueError("handoff parameters must be a nonempty object")
        return params


LegOrder = Literal["sequential", "concurrent"]


class KvHandoff(ABC):
    """Transfer of the KV cache from a prefill engine to a decode engine."""

    name: str
    contract_name: str
    leg_order: ClassVar[LegOrder]
    diagnostics_fields: ClassVar[tuple[str, ...]] = ()

    staged: ClassVar[bool] = False
    min_output_tokens: ClassVar[int] = 1

    @property
    def concurrent(self) -> bool:
        """Whether the prefill and decode legs run at the same time."""
        return self.leg_order == "concurrent"

    @abstractmethod
    def handoff_bound(self, lease_s: int) -> float:
        """Seconds that a handoff stays usable under a KV lease."""
        ...

    async def claim(self, calls: EngineCalls, url: str, phase: HandoffPhase) -> dict[str, Any]:
        """Claim a seat on an engine for one phase of a staged handoff."""
        return {}

    def release(self, url: str, phase: HandoffPhase, seat: Mapping[str, Any]) -> None:
        """Return a claimed seat to its engine."""
        return None

    def forget(self, url: str) -> None:
        """Drop the handoff state held for an engine."""
        return None

    async def export(
        self,
        calls: EngineCalls,
        url: str,
        seat: Mapping[str, Any],
        result: PrefillResult,
        *,
        timeout_s: float,
    ) -> PrefillResult:
        """Export the prefilled KV state from the producer and return the updated result."""
        return result

    async def restore(
        self,
        calls: EngineCalls,
        url: str,
        seat: Mapping[str, Any],
        result: PrefillResult,
        *,
        timeout_s: float,
    ) -> None:
        """Load the exported KV state into the consumer."""
        return None

    def discard(self, result: PrefillResult) -> None:
        """Free the exported state of a finished handoff."""
        return None

    def first_token_bound(self, limit: float | None) -> float | None:
        """First-token time limit of the decode leg."""
        return limit

    def rendezvous(self, producer: Mapping[str, Any]) -> dict[str, Any] | None:
        """Parameters shared by both legs of a concurrent handoff."""
        return None

    @abstractmethod
    def prefill_body(
        self, body: dict[str, Any], rendezvous: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Request body of the prefill leg."""
        ...

    @abstractmethod
    def decode_body(
        self,
        body: dict[str, Any],
        *,
        result: PrefillResult | None,
        rendezvous: dict[str, Any] | None,
        url: str,
        endpoint: str,
    ) -> dict[str, Any]:
        """Request body of the decode leg."""
        ...

    def prefill_result(
        self, payload: dict[str, Any], *, url: str, endpoint: str, request_id: str | None
    ) -> PrefillResult | None:
        """Handoff descriptor read from a prefill response."""
        return None

    def check_handoff(self, result: object, endpoint: str) -> None:
        """Reject a prefill result from another connector or endpoint."""
        if not isinstance(result, PrefillResult):
            raise ValueError("decode requires the typed result returned by prefill")
        if result.connector != self.name or result.endpoint != endpoint:
            raise ValueError("handoff connector or endpoint does not match decode")


class KvConnector(KvHandoff):
    """Handoff in which prefill finishes before decode starts."""

    leg_order: ClassVar[LegOrder] = "sequential"

    param_key: ClassVar[str]

    @abstractmethod
    def prefill_params(self) -> dict[str, Any]:
        """Body fields that make an engine export its KV cache on prefill."""
        ...

    def prefill_body(
        self, body: dict[str, Any], rendezvous: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Request body of the prefill leg."""
        return {**body, **self.prefill_params()}

    @abstractmethod
    def extract(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Handoff parameters in a prefill response."""
        ...

    @abstractmethod
    def attach(self, body: dict[str, Any], params: dict[str, Any]) -> None:
        """Add the handoff parameters to a decode request."""
        ...

    def prefill_result(
        self, payload: dict[str, Any], *, url: str, endpoint: str, request_id: str | None
    ) -> PrefillResult:
        """Handoff descriptor read from a prefill response."""
        params = self.extract(payload)
        if not params:
            raise ValueError("missing handoff parameters")
        return PrefillResult(
            self.name, url, endpoint, request_id, json.dumps(params, allow_nan=False)
        )

    def decode_body(
        self,
        body: dict[str, Any],
        *,
        result: PrefillResult | None,
        rendezvous: dict[str, Any] | None = None,
        url: str,
        endpoint: str,
    ) -> dict[str, Any]:
        """Request body of the decode leg, with the parameters of a handoff from another engine."""
        leg = {**body, "stream": True}
        leg.pop(self.param_key, None)
        if result is not None:
            self.check_handoff(result, endpoint)
            params = self.extract({self.param_key: result.parameters()})
            if result.producer_url != url:
                self.attach(leg, params)
        return leg


class RendezvousConnector(KvHandoff):
    """Handoff in which prefill and decode run at the same time over shared parameters."""

    leg_order: ClassVar[LegOrder] = "concurrent"
    decode_wait_s: ClassVar[float]

    @abstractmethod
    def rendezvous(self, producer: Mapping[str, Any]) -> dict[str, Any]:
        """Parameters shared by both legs of the handoff."""
        ...

    def first_token_bound(self, limit: float | None) -> float:
        """First-token time limit of the decode leg, capped by the decode wait."""
        return min(limit or math.inf, self.decode_wait_s)
