"""HTTP dialect of the TensorRT-LLM server."""

from __future__ import annotations

import math
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, ClassVar

from ...engines.dialect import EngineDialect
from .connector import PARAMS, PROMPT_IDS


class TrtllmDialect(EngineDialect):
    """Paths, request fields and response formats of the TensorRT-LLM server."""

    name = "trtllm"
    tokenize_path = "/_internal/tokenize"
    tokenize_messages = False
    context_limit_flag = "--max_seq_len"
    token_ids = False
    one_token_chunks = True
    reports_output_tokens = True
    empty_chat_chunks = True
    transfer_report_headers: ClassVar[Mapping[str, str]] = MappingProxyType(
        {"X-TRTLLM-return-metrics": "1"}
    )
    choice_fields = ("avg_decoded_tokens_per_iter",)
    reserved_fields = (PARAMS, PROMPT_IDS)

    def request_id(self, rid: str) -> tuple[dict[str, str], dict[str, Any]]:
        """Headers and body fields that carry a request ID to the engine."""
        return {"x-request-id": rid}, {}

    def token_id_fields(self) -> dict[str, Any]:
        """Body fields for token IDs, which TensorRT-LLM does not stream."""
        return {}

    def tokenize_request(self, model: str | None, body: dict[str, Any]) -> dict[str, Any]:
        """Body of a tokenize request for a completion prompt."""
        return {"model": model, "prompt": body.get("prompt", "")}

    def stream_output_tokens(self, payload: dict[str, Any]) -> int | None:
        """Output token count from a usage frame."""
        return self.usage_output_tokens(payload)

    def counts_by_usage(self, endpoint: str) -> bool:
        """Whether output tokens can only be counted from the usage frame."""
        return True

    def refused_request(self, endpoint: str, body: dict[str, Any]) -> tuple[str, str] | None:
        """Error message and parameter for a named function in `tool_choice`, or None."""
        if endpoint == "/v1/chat/completions" and isinstance(body.get("tool_choice"), dict):
            return (
                "a named function in tool_choice is not supported on TensorRT-LLM",
                "tool_choice",
            )
        return None

    def leg_transfer_seconds(self, payloads: list[dict[str, Any]]) -> float | None:
        """KV transfer time in the Server-Timing header of a leg."""
        for payload in payloads:
            timing = payload.get("Server-Timing")
            if not isinstance(timing, str):
                continue
            for entry in timing.split(","):
                name, *params = (part.strip() for part in entry.split(";"))
                if not name.endswith("kv_transfer"):
                    continue
                for param in params:
                    key, _, value = param.partition("=")
                    if key.strip() != "dur":
                        continue
                    try:
                        seconds = float(value) / 1000
                    except ValueError:
                        continue
                    if seconds > 0 and math.isfinite(seconds):
                        return seconds
        return None

    def decode_probe_extras(self, tokens: int) -> dict[str, Any]:
        """Body fields that keep a probe decoding past the end of sequence."""
        return {"ignore_eos": True}

    def cold_probe_extras(self) -> dict[str, Any]:
        """Body fields for a cold probe, which TensorRT-LLM does not need."""
        return {}
