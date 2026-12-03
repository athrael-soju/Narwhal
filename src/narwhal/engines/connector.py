from __future__ import annotations

import json
import math
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal, Protocol


class HandoffExpired(Exception): ...


class HandoffStepError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"handoff step failed ({status}): {detail[:240]}")
        self.status = status
        self.detail = detail


class EngineCalls(Protocol):
    async def get(self, url: str, path: str, *, timeout_s: float) -> dict[str, Any]: ...

    async def post(
        self, url: str, path: str, body: dict[str, Any], *, timeout_s: float
    ) -> dict[str, Any]: ...


HandoffPhase = Literal["prefill", "decode"]


@dataclass(frozen=True)
class PrefillResult:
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
        params = json.loads(self.descriptor_json)
        if not isinstance(params, dict) or not params:
            raise ValueError("handoff parameters must be a nonempty object")
        return params


LegOrder = Literal["sequential", "concurrent"]


class KvHandoff(ABC):
    name: str
    contract_name: str
    leg_order: ClassVar[LegOrder]
    diagnostics_fields: ClassVar[tuple[str, ...]] = ()

    staged: ClassVar[bool] = False
    min_output_tokens: ClassVar[int] = 1

    @property
    def concurrent(self) -> bool:
        return self.leg_order == "concurrent"

    @abstractmethod
    def handoff_bound(self, lease_s: int) -> float: ...

    async def claim(self, calls: EngineCalls, url: str, phase: HandoffPhase) -> dict[str, Any]:
        return {}

    def release(self, url: str, phase: HandoffPhase, seat: Mapping[str, Any]) -> None:
        return None

    def forget(self, url: str) -> None:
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
        return None

    def discard(self, result: PrefillResult) -> None:
        return None

    def first_token_bound(self, limit: float | None) -> float | None:
        return limit

    def rendezvous(self, producer: Mapping[str, Any]) -> dict[str, Any] | None:
        return None

    @abstractmethod
    def prefill_body(
        self, body: dict[str, Any], rendezvous: dict[str, Any] | None
    ) -> dict[str, Any]: ...

    @abstractmethod
    def decode_body(
        self,
        body: dict[str, Any],
        *,
        result: PrefillResult | None,
        rendezvous: dict[str, Any] | None,
        url: str,
        endpoint: str,
    ) -> dict[str, Any]: ...

    def prefill_result(
        self, payload: dict[str, Any], *, url: str, endpoint: str, request_id: str | None
    ) -> PrefillResult | None:
        return None

    def check_handoff(self, result: object, endpoint: str) -> None:
        if not isinstance(result, PrefillResult):
            raise ValueError("decode requires the typed result returned by prefill")
        if result.connector != self.name or result.endpoint != endpoint:
            raise ValueError("handoff connector or endpoint does not match decode")


class KvConnector(KvHandoff):
    leg_order: ClassVar[LegOrder] = "sequential"

    param_key: ClassVar[str]

    @abstractmethod
    def prefill_params(self) -> dict[str, Any]: ...

    def prefill_body(
        self, body: dict[str, Any], rendezvous: dict[str, Any] | None
    ) -> dict[str, Any]:
        return {**body, **self.prefill_params()}

    @abstractmethod
    def extract(self, payload: dict[str, Any]) -> dict[str, Any]: ...

    @abstractmethod
    def attach(self, body: dict[str, Any], params: dict[str, Any]) -> None: ...

    def prefill_result(
        self, payload: dict[str, Any], *, url: str, endpoint: str, request_id: str | None
    ) -> PrefillResult:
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
        leg = {**body, "stream": True}
        leg.pop(self.param_key, None)
        if result is not None:
            self.check_handoff(result, endpoint)
            params = self.extract({self.param_key: result.parameters()})
            if result.producer_url != url:
                self.attach(leg, params)
        return leg


class RendezvousConnector(KvHandoff):
    leg_order: ClassVar[LegOrder] = "concurrent"
    decode_wait_s: ClassVar[float]

    @abstractmethod
    def rendezvous(self, producer: Mapping[str, Any]) -> dict[str, Any]: ...

    def first_token_bound(self, limit: float | None) -> float:
        return min(limit or math.inf, self.decode_wait_s)
