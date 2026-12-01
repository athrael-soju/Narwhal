from __future__ import annotations

import re
from collections.abc import Mapping
from typing import ClassVar

from ...engines.metrics import EngineMetrics

TRANSFER_SERIES = "vllm:nixl_xfer_time_seconds"
_KV_CAPACITY = re.compile(r'kv_cache_size_tokens="([0-9]+(?:\.[0-9]+)?)"')
_BLOCK_TOKENS = re.compile(r'^vllm:cache_config_info\{[^}]*\bblock_size="([0-9]+)"', re.MULTILINE)
# vLLM counts prompt tokens served from its prefix cache for new requests only.
_PREFIX_CACHE_HITS = re.compile(
    r"^vllm:prefix_cache_hits_total(?:\{[^}]*\})?\s+([0-9.eE+-]+)", re.MULTILINE
)
_TRANSFER = re.compile(
    rf"^{TRANSFER_SERIES}_(count|sum)(?:\{{[^}}]*\}})?\s+([0-9.eE+-]+)$", re.MULTILINE
)


class VllmMetrics(EngineMetrics):
    transfer_series: ClassVar[str | None] = TRANSFER_SERIES
    kv_capacity_pattern = _KV_CAPACITY
    block_tokens_pattern = _BLOCK_TOKENS
    dashboard_series: ClassVar[Mapping[str, str]] = {
        "running": "sum by(iid) (vllm:num_requests_running{@sel})",
        "waiting": "sum by(iid) (vllm:num_requests_waiting{@sel})",
        "kv_usage": "max by(iid) (vllm:kv_cache_usage_perc{@sel})",
        "prefix_hit_ratio": (
            "sum by(iid) (rate(vllm:prefix_cache_hits_total{@sel}[$__rate_interval])) / "
            "sum by(iid) (rate(vllm:prefix_cache_queries_total{@sel}[$__rate_interval]))"
        ),
        # Prompt tokens computed or read from the local cache, not received from a producer. A
        # decode engine also counts as a cache hit each prompt that it already holds from an
        # earlier transfer, so the query leaves out the decode role.
        "prompt_tokens": (
            "((sum by(iid) (rate(vllm:prompt_tokens_by_source_total"
            '{@sel,source=~"local_compute|local_cache_hit"}[$__rate_interval])) or '
            "sum by(iid) (rate(vllm:prompt_tokens_total{@sel}[$__rate_interval]))) unless "
            'on(iid) (max by(iid) (narwhal_instance_role{job="narwhal-router",'
            'instance=~"$router",role="decode"}) == 1))'
        ),
        "output_tokens": "sum by(iid) (rate(vllm:generation_tokens_total{@sel}[$__rate_interval]))",
        # A counter that moves whenever the engine computes prompt tokens or generates output.
        "processed_tokens": (
            'sum by(iid) ({__name__=~"vllm:prompt_tokens_total|vllm:prompt_tokens_by_source_total'
            '|vllm:generation_tokens_total",@sel})'
        ),
    }

    def prefix_cache_hits(self, metrics: str) -> int | None:
        values = [float(match) for match in _PREFIX_CACHE_HITS.findall(metrics)]
        return round(sum(values)) if values else None

    def transfer_totals(self, metrics: str) -> tuple[float, float] | None:
        totals = {"count": 0.0, "sum": 0.0}
        matches = _TRANSFER.findall(metrics)
        for name, value in matches:
            totals[name] += float(value)
        return (totals["count"], totals["sum"]) if matches else None
