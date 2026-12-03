from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

LEG_CONNECTION = "connection"
LEG_TIMEOUT = "timeout"
LEG_OVERLOAD = "overload"
LEG_INFERENCE_STATUS = "inference_status"
LEG_KV_HANDOFF = "kv_handoff"
LEG_STREAM = "stream"
LIVENESS = "liveness"
LEG_CLASSES = (
    LEG_CONNECTION,
    LEG_TIMEOUT,
    LEG_OVERLOAD,
    LEG_INFERENCE_STATUS,
    LEG_KV_HANDOFF,
    LEG_STREAM,
)
FAILURE_CLASSES = (*LEG_CLASSES, LIVENESS)


class Phase(StrEnum):
    PREFILL = "prefill"
    DECODE = "decode"


class Role(StrEnum):
    PREFILL = "prefill"
    DECODE = "decode"


class RoleModel(StrEnum):
    FIXED = "fixed"
    ROUTER = "router"
    ENGINE = "engine"


@dataclass
class Request:
    rid: str
    input_len: int
    phase: Phase = Phase.PREFILL
    prefill_instance: str | None = None
    output_len: int = 0
    wanted_len: int = 0
    arrived_at: float | None = None
    cached_tokens: dict[str, int] = field(default_factory=dict)
    cache_sequences: dict[str, int] = field(default_factory=dict)
    cache_identities: dict[int, list[bytes]] = field(default_factory=dict)
    cache_checked_at: float | None = None
    cache_placement: dict[str, Any] | None = None
    demand_arrival: Any = None
    borrowed: bool = False

    @property
    def length(self) -> int:
        return self.input_len + self.output_len


@dataclass
class Instance:
    iid: str
    url: str
    role: Role = Role.DECODE
    prefill: dict[str, Request] = field(default_factory=dict)
    decode: dict[str, Request] = field(default_factory=dict)

    def decode_tokens(self) -> int:
        return sum(r.length for r in self.decode.values())

    def prefill_tokens(self) -> int:
        return sum(r.length for r in self.prefill.values())
