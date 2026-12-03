from __future__ import annotations

from typing import Any

from ...engines.dialect import EngineDialect


class VllmDialect(EngineDialect):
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

    def request_id(self, rid: str) -> tuple[dict[str, str], dict[str, Any]]:
        return {"x-request-id": rid}, {}

    def token_id_fields(self) -> dict[str, Any]:
        return {"return_token_ids": True, "stream_interval": 1}
