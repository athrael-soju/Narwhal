"""Test the series the router `/metrics` route exports."""

from __future__ import annotations

import json
from typing import Any

import pytest

from narwhal.observability import restarts

pytestmark = pytest.mark.anyio

# State the test fleet does not reach, so that each family exports a series.
DECISION = {
    "by": "reactive",
    "reason": "pressure",
    "result": "applied",
    "prefill": 1,
    "decode": 1,
    "projected_ttft_ratio": 0.5,
    "projected_tpot_ratio": 0.5,
    "prefill_work": 0.4,
    "decode_work": 0.6,
    "objective": 0.2,
    "objective_delta": 0.1,
    "decode_tokens_per_engine": 100.0,
    "decode_slo_capacity_tokens": 400.0,
    "decode_kv_capacity_tokens": 800.0,
    "decode_requests_per_engine": 2.0,
    "decode_correction": 1.1,
    "decode_profile_covered": True,
}
REACHED = {
    "serving": {"attempt_failures": [{"phase": "prefill", "reason": "engine_timeout", "count": 1}]},
    "handoff": {"p0": {"kv_lease_s": 30.0, "bound_s": 5.0}},
    "probation": ["p0"],
    "health": {"p0": {"scored": 1, "undersampled": 1, "prefill_paused": True, "prefill_pauses": 1}},
    "ejected": ["d0"],
    "quarantined": ["d0"],
    "holds": {"timed": [{"iid": "d0"}]},
    "breaker": {
        "hold_starts": [{"iid": "d0", "kind": "timed", "count": 1}],
        "hold_ends": [{"iid": "d0", "kind": "timed", "cause": "expired", "count": 1}],
        "probes": [{"iid": "d0", "kind": "inference", "outcome": "passed", "count": 1}],
        "verifying": [{"iid": "d0", "kind": "inference"}],
    },
    "control": {"decisions": {"reactive:applied": 1}, "last_decision": DECISION},
    "demand_evidence": {"trend_ratio": 1.2, "risk_events": {"first_token_timeout": 1}},
    "attainment": {"pruned_buckets": 1, "pruned_outcomes": 1},
}
STATUS = {
    "schema": "narwhal.deployment-status",
    "schema_version": 1,
    "fleet": "f",
    "target": "ssh",
    "run_id": "run-2",
    "updated_at": 1700000100,
    "last_passed_at": 1700000000,
    "qualified_at": 1700000000,
    "profiled_at": 1700000000,
    "calibrated_at": 1700000000,
    "stages": [{"stage": "profile", "instance": "fleet", "state": "passed", "reused_from": "r1"}],
    "fabric": [{"edge": "h0->h1", "measured_gbps": 90.0, "budget_gbps": 40.0}],
    "engines": [{"iid": "p0", "generation": "sha256:ab", "attested_at": 1700000050}],
    "engine_nodes": [{"iid": "p0", "node": "n0", "ready": True}],
}


def merged(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    """Return `base` with `extra` laid over it, mapping by mapping."""
    out = dict(base)
    for key, value in extra.items():
        both = isinstance(value, dict) and isinstance(out.get(key), dict)
        out[key] = merged(out[key], value) if both else value
    return out


@pytest.fixture
async def scrape(build, connect, tmp_path, monkeypatch):
    """Scrape a supervised router that served one request and holds a deployment status."""
    monkeypatch.setenv(restarts.CONTAINER_ENV, "router-0")
    monkeypatch.setattr(restarts, "docker_restarts", lambda container: 2)
    status = tmp_path / "status.json"
    status.write_text(json.dumps(STATUS))
    app = build(deployment_status=status)
    client = await connect(app)
    await client.post("/v1/completions", json={"prompt": "hi", "max_tokens": 4})
    router = app.state.router
    state = router.state
    monkeypatch.setattr(router, "state", lambda: merged(state(), REACHED))

    async def get(**headers: str):
        return await client.get("/metrics", headers=headers)

    return get


async def test_metrics_export_the_families_of_the_metrics_contract(scrape, metric_series):
    found, expected = metric_series("router", (await scrape()).text)

    assert found == expected
    assert all(family["series"] for family in found.values())
