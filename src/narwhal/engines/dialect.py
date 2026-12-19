"""Dialect of an engine backend's HTTP API."""

from __future__ import annotations

import secrets
from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Any, ClassVar

from .prefix import non_negative_ints


class EngineDialect(ABC):
    """Paths, request fields and response formats of an engine backend's HTTP API."""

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
    empty_token_chunks: ClassVar[bool] = False
    role_chunk_with_output: ClassVar[bool] = False
    keepalive_expiry_s: ClassVar[float] = 4.0
    engine_output_fields: ClassVar[tuple[str, ...]] = ("token_ids", "prompt_token_ids")
    choice_fields: ClassVar[tuple[str, ...]] = ()
    reserved_fields: ClassVar[tuple[str, ...]] = ()
    tokenize_passthrough: ClassVar[tuple[str, ...]] = ()
    decode_reserved_tokens: ClassVar[int] = 0
    kv_reserved_blocks: ClassVar[int] = 0
    render_passthrough: ClassVar[tuple[str, ...]] = ()
    # Media types in chat messages that Narwhal is tested with on the backend.
    media_types: ClassVar[tuple[str, ...]] = ()
    transfer_report_headers: ClassVar[Mapping[str, str]] = {}

    @abstractmethod
    def request_id(self, rid: str) -> tuple[dict[str, str], dict[str, Any]]:
        """Headers and body fields that carry a request ID to the engine."""
        ...

    @abstractmethod
    def token_id_fields(self) -> dict[str, Any]:
        """Body fields that make the engine return token IDs."""
        ...

    def leg_transfer_seconds(self, payloads: list[dict[str, Any]]) -> float | None:
        """KV transfer time reported in the payloads of a leg."""
        return None

    def stream_refused_fields(self, endpoint: str) -> tuple[str, ...]:
        """Body fields that the engine refuses on a streaming endpoint."""
        return ()

    def refused_request(self, endpoint: str, body: dict[str, Any]) -> tuple[str, str] | None:
        """Return the error message and parameter if the request cannot be split, or None."""
        return None

    def silent_tools(self, endpoint: str, body: dict[str, Any]) -> bool:
        """Return whether the engine may generate a tool call without emitting any output."""
        return False

    def counts_by_usage(self, endpoint: str) -> bool:
        """Whether output tokens can only be counted from the usage frame."""
        return False

    def streams_token_ids(self, endpoint: str) -> bool:
        """Whether the engine streams token IDs on an endpoint."""
        return self.token_ids

    def tokenize_request(self, model: str | None, body: dict[str, Any]) -> dict[str, Any]:
        """Body of a tokenize request for a completion or chat request."""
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
        """Body of a request that renders chat messages into a prompt."""
        payload: dict[str, Any] = {"model": model, "messages": body["messages"]}
        for field_name in self.render_passthrough:
            if field_name in body:
                payload[field_name] = body[field_name]
        return payload

    def render_response(self, payload: dict[str, Any]) -> str | None:
        """Rendered prompt in a render response."""
        prompt = payload.get("prompt")
        return prompt if isinstance(prompt, str) else None

    def rendered_tokenize_request(
        self, model: str | None, prompt: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Body of a tokenize request for a rendered prompt."""
        return {"model": model, "prompt": prompt, "add_special_tokens": False}

    def tokenize_response(self, payload: dict[str, Any]) -> int | None:
        """Token count in a tokenize response."""
        value = payload.get("count")
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            return None
        try:
            count = int(value)
        except ValueError:
            return None
        return count if count >= 0 else None

    def context_limit(self, payload: dict[str, Any], model: str) -> int | None:
        """Context length of a model in the engine's reply."""
        limit = payload.get("max_model_len")
        return limit if type(limit) is int and limit > 0 else None

    def tokenize_token_ids(self, payload: dict[str, Any]) -> list[int] | None:
        """Token IDs in a tokenize response, when they agree with its count."""
        tokens = payload.get("tokens")
        if (
            not isinstance(tokens, list)
            or not non_negative_ints(tokens)
            or self.tokenize_response(payload) != len(tokens)
        ):
            return None
        return tokens

    def stream_output_tokens(self, payload: dict[str, Any]) -> int | None:
        """Output token count reported in a stream frame."""
        return None

    @staticmethod
    def usage_output_tokens(payload: dict[str, Any]) -> int | None:
        """Output token count from a usage frame."""
        usage = payload.get("usage")
        count = usage.get("completion_tokens") if isinstance(usage, dict) else None
        return count if type(count) is int and count >= 0 else None

    def decode_probe_extras(self, tokens: int) -> dict[str, Any]:
        """Body fields that make a probe decode an exact number of tokens."""
        return {"min_tokens": tokens, "ignore_eos": True}

    def peerless_fields(self) -> dict[str, Any] | None:
        """Body fields that let an engine serve a request without a handoff peer."""
        return None

    def cache_reset_params(self, wait_s: float) -> dict[str, Any]:
        """Query parameters of a cache reset request."""
        return {}

    def cold_probe_extras(self) -> dict[str, Any]:
        """Body fields that keep a probe from hitting the prefix cache."""
        return {"cache_salt": secrets.token_urlsafe(32)}
