"""HTTP dialect of the SGLang server."""

from __future__ import annotations

import secrets
from typing import Any

from ...engines.dialect import EngineDialect
from .connector import BOOTSTRAP_FIELDS, FAKE_BOOTSTRAP_HOST
from .identity import SERVER_INFO_PATH


class SglangDialect(EngineDialect):
    """Paths, request fields and response formats of the SGLang server."""

    name = "sglang"
    cache_reset_path = "/flush_cache"
    context_limit_path = SERVER_INFO_PATH
    choice_fields = ("matched_stop",)
    reserved_fields = ("rid", *BOOTSTRAP_FIELDS)
    tokenize_passthrough = (
        "tools",
        "chat_template_kwargs",
        "add_generation_prompt",
        "add_special_tokens",
    )
    decode_reserved_tokens = 512
    reports_output_tokens = True
    role_chunk_with_output = True

    def request_id(self, rid: str) -> tuple[dict[str, str], dict[str, Any]]:
        """Headers and body fields that carry a request ID to the engine."""
        return {}, {"rid": rid}

    def peerless_fields(self) -> dict[str, Any]:
        """Bootstrap fields that let an engine serve a request without a handoff peer."""
        return {"bootstrap_host": FAKE_BOOTSTRAP_HOST, "bootstrap_room": secrets.randbits(63)}

    def cache_reset_params(self, wait_s: float) -> dict[str, Any]:
        """Query parameters of a cache flush request."""
        return {"timeout": wait_s}

    def token_id_fields(self) -> dict[str, Any]:
        """Body fields that make the engine return token IDs."""
        return {"return_token_ids": True}

    def stream_refused_fields(self, endpoint: str) -> tuple[str, ...]:
        """Body fields that the engine refuses on the streaming chat endpoint."""
        if endpoint == "/v1/chat/completions":
            return ("return_token_ids", "return_prompt_token_ids", "return_meta_info")
        return ()

    def streams_token_ids(self, endpoint: str) -> bool:
        """Whether the engine streams token IDs on an endpoint."""
        return endpoint != "/v1/chat/completions"

    def silent_tools(self, endpoint: str, body: dict[str, Any]) -> bool:
        """Whether the engine can send nothing while it generates a tool call for a request."""
        chat = endpoint == "/v1/chat/completions"
        return chat and bool(body.get("tools")) and body.get("tool_choice") != "none"

    def counts_by_usage(self, endpoint: str) -> bool:
        """Whether output tokens can only be counted from the usage frame."""
        return not self.streams_token_ids(endpoint)

    def stream_output_tokens(self, payload: dict[str, Any]) -> int | None:
        """Output token count from a usage frame."""
        return self.usage_output_tokens(payload)

    def context_limit(self, payload: dict[str, Any], model: str) -> int | None:
        """Input limit of a model in the server information."""
        if payload.get("served_model_name") != model:
            return None
        context, inputs = payload.get("context_length"), payload.get("max_req_input_len")
        if type(context) is not int or type(inputs) is not int or min(context, inputs) <= 0:
            return None
        return min(context, inputs)
