"""Metrics of the SGLang server."""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

from prometheus_client.samples import Sample

from ...engines.metrics import EngineMetrics, Series
from ...observability.metrics.families import samples

TRANSFER_SERIES = "sglang:per_stage_req_latency_seconds"
TRANSFER_STAGE = "decode_transferred"
_CACHED_TOKENS = Series("sglang:cached_tokens_total")
_RUNNING = Series("sglang:num_running_reqs")


class SglangMetrics(EngineMetrics):
    """Metric names and dashboard queries of the SGLang server."""

    transfer_series: ClassVar[str | None] = TRANSFER_SERIES
    kv_capacity_series = Series("sglang:max_total_num_tokens")
    block_tokens_series = Series("sglang:page_size")
    prefix_hits_series = _CACHED_TOKENS
    dashboard_series: ClassVar[Mapping[str, str]] = {
        "running": "sum by(iid) (sglang:num_running_reqs{@sel})",
        "waiting": "sum by(iid) (sglang:num_queue_reqs{@sel})",
        "kv_usage": "max by(iid) (sglang:token_usage{@sel})",
        "prefix_hit_ratio": (
            "(sum by(iid) (rate(sglang:cached_tokens_total{@sel}[$__rate_interval])) / "
            "sum by(iid) (rate(sglang:prompt_tokens_total{@sel}[$__rate_interval])))"
        ),
        "prompt_tokens": (
            "(sum by(iid) (rate(sglang:prompt_tokens_total{@sel}[$__rate_interval])) unless "
            'on(iid) (max by(iid) (narwhal_instance_role{job="narwhal-router",'
            'instance=~"$router",role="decode"}) == 1))'
        ),
        "output_tokens": (
            "sum by(iid) (rate(sglang:generation_tokens_total{@sel}[$__rate_interval]))"
        ),
        "processed_tokens": (
            'sum by(iid) ({__name__=~"sglang:prompt_tokens_total|sglang:generation_tokens_total",'
            "@sel})"
        ),
    }

    def prefix_cache_hits(self, metrics: str) -> int | None:
        """Total cached prompt tokens, or zero for a running engine that reports none yet."""
        hits = super().prefix_cache_hits(metrics)
        if hits is not None:
            return hits
        return 0 if _RUNNING.values(samples(metrics)) else None

    def transfer_samples(self, found: list[Sample]) -> list[Sample]:
        """Samples of the stage that transfers KV to the decode engine."""
        return [s for s in found if s.labels.get("stage") == TRANSFER_STAGE]
