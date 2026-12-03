from __future__ import annotations

import secrets
from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Any, ClassVar

from .prefix import non_negative_ints


class EngineDialect(ABC):
    name: ClassVar[str]
    health_path: ClassVar[str] = "/health"
    tokenize_path: ClassVar[str | None] = "/tokenize"
    render_path: ClassVar[str | None] = None
    tokenize_messages: ClassVar[bool] = True
    context_limit_path: ClassVar[str | None] = None
    context_limit_flag: ClassVar[str | None] = None
    cache_reset_path: ClassVar[str | None] = None
    prefill_incompatible: ClassVar[tuple[str, ...]] = (
        "stream_options",
        "min_tokens",
        "n",
        "best_of",
        "max_completion_tokens",
    )
    token_ids: ClassVar[bool] = True
    one_token_chunks: ClassVar[bool] = False
    reports_output_tokens: ClassVar[bool] = False
    usage_frame_counts: ClassVar[bool] = False
    keepalive_expiry_s: ClassVar[float] = 4.0
    engine_output_fields: ClassVar[tuple[str, ...]] = ("token_ids", "prompt_token_ids")
    choice_fields: ClassVar[tuple[str, ...]] = ()
    reserved_fields: ClassVar[tuple[str, ...]] = ()
    tokenize_passthrough: ClassVar[tuple[str, ...]] = ()
    decode_reserved_tokens: ClassVar[int] = 0
    kv_reserved_blocks: ClassVar[int] = 0
    render_passthrough: ClassVar[tuple[str, ...]] = ()
    transfer_report_headers: ClassVar[Mapping[str, str]] = {}

    @abstractmethod
    def request_id(self, rid: str) -> tuple[dict[str, str], dict[str, Any]]: ...

    @abstractmethod
    def token_id_fields(self) -> dict[str, Any]: ...

    def leg_transfer_seconds(self, payloads: list[dict[str, Any]]) -> float | None:
        return None

    def stream_refused_fields(self, endpoint: str) -> tuple[str, ...]:
        return ()

    def streams_token_ids(self, endpoint: str) -> bool:
        return self.token_ids

    def tokenize_request(self, model: str | None, body: dict[str, Any]) -> dict[str, Any]:
        payload: dict[str, Any] = {"model": model}
        if "messages" in body:
            payload["messages"] = body["messages"]
            for field_name in self.tokenize_passthrough:
                if field_name in body:
                    payload[field_name] = body[field_name]
        else:
            payload["prompt"] = body.get("prompt", "")
            if "add_special_tokens" in body:
                payload["add_special_tokens"] = body["add_special_tokens"]
        return payload

    def render_request(self, model: str | None, body: dict[str, Any]) -> dict[str, Any]:
        payload: dict[str, Any] = {"model": model, "messages": body["messages"]}
        for field_name in self.render_passthrough:
            if field_name in body:
                payload[field_name] = body[field_name]
        return payload

    def render_response(self, payload: dict[str, Any]) -> str | None:
        prompt = payload.get("prompt")
        return prompt if isinstance(prompt, str) else None

    def rendered_tokenize_request(
        self, model: str | None, prompt: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        return {"model": model, "prompt": prompt, "add_special_tokens": False}

    def tokenize_response(self, payload: dict[str, Any]) -> int | None:
        try:
            return int(payload["count"])
        except (KeyError, TypeError, ValueError):
            return None

    def context_limit(self, payload: dict[str, Any], model: str) -> int | None:
        limit = payload.get("max_model_len")
        return limit if type(limit) is int and limit > 0 else None

    def tokenize_token_ids(self, payload: dict[str, Any]) -> list[int] | None:
        tokens = payload.get("tokens")
        if (
            not isinstance(tokens, list)
            or not non_negative_ints(tokens)
            or self.tokenize_response(payload) != len(tokens)
        ):
            return None
        return tokens

    def stream_output_tokens(self, payload: dict[str, Any]) -> int | None:
        return None

    def decode_probe_extras(self, tokens: int) -> dict[str, Any]:
        return {"min_tokens": tokens, "ignore_eos": True}

    def peerless_fields(self) -> dict[str, Any] | None:
        return None

    def cache_reset_params(self, wait_s: float) -> dict[str, Any]:
        return {}

    def cold_probe_extras(self) -> dict[str, Any]:
        return {"cache_salt": secrets.token_urlsafe(32)}
