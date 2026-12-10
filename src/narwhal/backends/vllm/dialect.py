"""HTTP dialect of the vLLM server."""

from __future__ import annotations

from typing import Any

from ...engines.dialect import EngineDialect


class VllmDialect(EngineDialect):
    """Paths, request fields and response formats of the vLLM server."""

    name = "vllm"
    cache_reset_path = "/reset_prefix_cache"
    reserved_fields = (
        "vllm_xargs.kv_cache_report_mode",
        "vllm_xargs.kv_transfer_params",
        "vllm_xargs.ec_transfer_params",
    )
    tokenize_passthrough = (
        "tools",
        "chat_template",
        "chat_template_kwargs",
        "continue_final_message",
        "add_generation_prompt",
        "add_special_tokens",
    )
    kv_reserved_blocks = 1
    media_types = ("image",)

    def request_id(self, rid: str) -> tuple[dict[str, str], dict[str, Any]]:
        """Headers and body fields that carry a request ID to the engine."""
        return {"x-request-id": rid}, {}

    def refused_request(self, endpoint: str, body: dict[str, Any]) -> tuple[str, str] | None:
        """Error message and parameter for a request that hides token IDs, or None."""
        if endpoint == "/v1/chat/completions" and body.get("include_reasoning", True) is not True:
            return "include_reasoning must be true", "include_reasoning"
        return None

    def token_id_fields(self) -> dict[str, Any]:
        """Body fields that make the engine return token IDs with each token."""
        return {"return_token_ids": True, "stream_interval": 1}
