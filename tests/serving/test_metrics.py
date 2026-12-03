"""Tests for the series exported by the router /metrics route."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from typing import Any

import pytest

from narwhal.observability import restarts
from narwhal.observability.stack.start.services import PROMETHEUS_IMAGE

pytestmark = pytest.mark.anyio

OPENMETRICS = "application/openmetrics-text;version=1.0.0"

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
    """Copy of a mapping with a second mapping merged over it at every depth."""
    out = dict(base)
    for key, value in extra.items():
        both = isinstance(value, dict) and isinstance(out.get(key), dict)
        out[key] = merged(out[key], value) if both else value
    return out


@pytest.fixture
async def scrape(build, connect, tmp_path, monkeypatch):
    """Scraper of a supervised router that served one request and holds a deployment status."""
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


@pytest.mark.parametrize("accept", ["text/plain", OPENMETRICS], ids=["text", "openmetrics"])
async def test_metrics_export_no_created_series(scrape, accept):
    response = await scrape(accept=accept)

    assert response.headers["content-type"].startswith(accept.partition(";")[0])
    assert "narwhal_ttft_seconds_count" in response.text
    assert "_created" not in response.text


async def test_metrics_answer_head_without_a_length_and_stay_out_of_the_openapi_schema(
    build, connect
):
    app = build()
    client = await connect(app)

    assert (await client.head("/metrics")).status_code == 200
    assert "content-length" not in (await client.get("/metrics")).headers
    assert "/metrics" not in app.openapi()["paths"]


def promtool() -> list[str] | None:
    """Promtool command from the pinned Prometheus image, or from PATH without the image."""
    docker = shutil.which("docker")
    if docker is not None:
        held = subprocess.run(
            [docker, "image", "inspect", PROMETHEUS_IMAGE], capture_output=True, check=False
        )
        if held.returncode == 0:
            run = [docker, "run", "--rm", "--interactive", "--network", "none"]
            return [*run, "--entrypoint", "promtool", PROMETHEUS_IMAGE]
    local = shutil.which("promtool")
    return [local] if local is not None else None


@pytest.mark.slow
async def test_promtool_passes_the_metrics_text(scrape):
    command = promtool()
    if command is None:
        missing = f"neither the {PROMETHEUS_IMAGE} image nor a promtool is present"
        if "promtool" in os.environ.get("NARWHAL_REQUIRE_TOOLS", "").split(","):
            pytest.fail(missing)
        pytest.skip(missing)
    text = (await scrape()).content

    checked = await asyncio.to_thread(
        subprocess.run,
        [*command, "check", "metrics"],
        input=text,
        capture_output=True,
        check=False,
    )

    assert checked.returncode == 0, checked.stderr.decode()
