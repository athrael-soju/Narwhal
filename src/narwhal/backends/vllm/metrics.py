from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

from ...engines.metrics import EngineMetrics, Series
from ...observability.metrics.exposition import parse

TRANSFER_SERIES = "vllm:nixl_xfer_time_seconds"
# vLLM counts prompt tokens served from its prefix cache for new requests only.
_PREFIX_CACHE_HITS = Series("vllm:prefix_cache_hits_total")
_TRANSFERS = {part: Series(f"{TRANSFER_SERIES}_{part}") for part in ("count", "sum")}


class VllmMetrics(EngineMetrics):
    transfer_series: ClassVar[str | None] = TRANSFER_SERIES
    kv_capacity_series = Series(label="kv_cache_size_tokens")
    block_tokens_series = Series("vllm:cache_config_info", "block_size")
    dashboard_series: ClassVar[Mapping[str, str]] = {
        "running": "sum by(iid) (vllm:num_requests_running{@sel})",
        "waiting": "sum by(iid) (vllm:num_requests_waiting{@sel})",
        "kv_usage": "max by(iid) (vllm:kv_cache_usage_perc{@sel})",
        "prefix_hit_ratio": (
            "sum by(iid) (rate(vllm:prefix_cache_hits_total{@sel}[$__rate_interval])) / "
            "sum by(iid) (rate(vllm:prefix_cache_queries_total{@sel}[$__rate_interval]))"
        ),
        # A decode engine counts a prompt it already holds as a cache hit, so the query omits it.
        "prompt_tokens": (
            "((sum by(iid) (rate(vllm:prompt_tokens_by_source_total"
            '{@sel,source=~"local_compute|local_cache_hit"}[$__rate_interval])) or '
            "sum by(iid) (rate(vllm:prompt_tokens_total{@sel}[$__rate_interval]))) unless "
            'on(iid) (max by(iid) (narwhal_instance_role{job="narwhal-router",'
            'instance=~"$router",role="decode"}) == 1))'
        ),
        "output_tokens": "sum by(iid) (rate(vllm:generation_tokens_total{@sel}[$__rate_interval]))",
        "processed_tokens": (
            'sum by(iid) ({__name__=~"vllm:prompt_tokens_total|vllm:prompt_tokens_by_source_total'
            '|vllm:generation_tokens_total",@sel})'
        ),
    }

    def prefix_cache_hits(self, metrics: str) -> int | None:
        values = _PREFIX_CACHE_HITS.values(parse(metrics))
        return round(sum(values)) if values else None

    def transfer_totals(self, metrics: str) -> tuple[float, float] | None:
        samples = parse(metrics)
        found = {part: series.values(samples) for part, series in _TRANSFERS.items()}
        if not found["count"] and not found["sum"]:
            return None
        return sum(found["count"]), sum(found["sum"])
