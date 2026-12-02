from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

from ...engines.metrics import EngineMetrics, Series
from ...observability.metrics.exposition import parse

TRANSFER_SERIES = "sglang:per_stage_req_latency_seconds"
# The consumer records a completed KV receive under this stage.
TRANSFER_STAGE = "decode_transferred"
_CACHED_TOKENS = Series("sglang:cached_tokens_total")
_RUNNING = Series("sglang:num_running_reqs")


class SglangMetrics(EngineMetrics):
    transfer_series: ClassVar[str | None] = TRANSFER_SERIES
    kv_capacity_series = Series("sglang:max_total_num_tokens")
    block_tokens_series = Series("sglang:page_size")
    dashboard_series: ClassVar[Mapping[str, str]] = {
        "running": "sum by(iid) (sglang:num_running_reqs{@sel})",
        "waiting": "sum by(iid) (sglang:num_queue_reqs{@sel})",
        "kv_usage": "max by(iid) (sglang:token_usage{@sel})",
        "prefix_hit_ratio": (
            "(sum by(iid) (rate(sglang:cached_tokens_total{@sel}[$__rate_interval])) / "
            "sum by(iid) (rate(sglang:prompt_tokens_total{@sel}[$__rate_interval])))"
        ),
        # A decode engine also counts the prompt of each request it decodes.
        "prompt_tokens": (
            "(sum by(iid) (rate(sglang:prompt_tokens_total{@sel}[$__rate_interval])) unless "
            'on(iid) (max by(iid) (narwhal_instance_role{job="narwhal-router",'
            'instance=~"$router",role="decode"}) == 1))'
        ),
        "output_tokens": (
            "sum by(iid) (rate(sglang:generation_tokens_total{@sel}[$__rate_interval]))"
        ),
        # A counter that moves whenever the engine computes prompt tokens or generates output.
        "processed_tokens": (
            'sum by(iid) ({__name__=~"sglang:prompt_tokens_total|sglang:generation_tokens_total",'
            "@sel})"
        ),
    }

    def prefix_cache_hits(self, metrics: str) -> int | None:
        # One series per cache source: device, host and storage hits all skip prefill.
        samples = parse(metrics)
        values = _CACHED_TOKENS.values(samples)
        if values:
            return round(sum(values))
        # SGLang creates the hit series at the engine's first cache hit.
        return 0 if _RUNNING.values(samples) else None

    def transfer_totals(self, metrics: str) -> tuple[float, float] | None:
        totals = {"count": 0.0, "sum": 0.0}
        found = False
        for sample in parse(metrics):
            part = sample.name.removeprefix(f"{TRANSFER_SERIES}_")
            if part in totals and sample.labels.get("stage") == TRANSFER_STAGE:
                totals[part] += sample.value
                found = True
        return (totals["count"], totals["sum"]) if found else None
