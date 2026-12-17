"""Tests for the model, health, readiness, metrics, targets, state and handoff routes."""

from __future__ import annotations

import pytest

from narwhal.runtime.state import (
    NONCE_HEADER,
    SIGNATURE_HEADER,
    HandoffRefused,
    new_nonce,
    verified,
)

from .conftest import MODEL, TOKEN, FakeLease, hold

pytestmark = pytest.mark.anyio

FLEET_READS = [
    "/narwhal/engines",
    "/narwhal/engine-builds",
    "/narwhal/lifecycle",
    "/narwhal/state",
    "/narwhal/handoff",
    "/narwhal/targets",
]


async def test_models_lists_the_configured_model(client):
    response = await client.get("/v1/models")

    assert response.json() == {
        "object": "list",
        "data": [{"id": MODEL, "object": "model", "owned_by": "narwhal"}],
    }


async def test_an_active_router_with_live_engines_is_healthy_and_ready(client):
    health = await client.get("/health")
    ready = await client.get("/ready")

    assert health.json() == {"status": "ok", "instances": 2, "available_instances": 2}
    assert ready.status_code == 200
    assert ready.json() == {
        "status": "ready",
        "control_ready": True,
        "controls_fleet": True,
        "epoch": 0,
        "holder": "",
        "reason": "",
    }


@pytest.mark.parametrize(
    ("state", "health", "reason", "control_ready", "controls_fleet"),
    [
        ("standby", "standby", "shadowing", False, False),
        ("fenced", "fenced", "lease renewal failed", False, False),
        ("wave", "maintenance", "whole-wave drain w1", True, True),
        ("degraded", "degraded", "monitoring degraded: health RuntimeError", False, True),
        ("no-engines", "degraded", "no available engines", True, True),
        ("stopping", "ok", "shutting down", False, False),
    ],
)
async def test_readiness_names_the_first_cause_that_holds_the_router(
    client, router, state, health, reason, control_ready, controls_fleet
):
    hold(router, state)

    ready = await client.get("/ready")

    assert ready.status_code == 503
    assert ready.headers["retry-after"] == "1"
    assert ready.json()["reason"] == reason
    assert ready.json()["control_ready"] is control_ready
    assert ready.json()["controls_fleet"] is controls_fleet
    assert (await client.get("/health")).json()["status"] == health


async def test_an_expired_lease_fences_the_router(build, connect):
    client = await connect(build(lease=FakeLease(valid=False)))

    assert (await client.get("/ready")).json()["reason"] == "lease expired"
    assert (await client.get("/health")).json()["status"] == "fenced"


async def test_a_router_that_lost_its_lease_answers_health_with_503(client, router):
    router.lease_lost = True

    assert (await client.get("/health")).status_code == 503


async def test_metrics_carry_the_contract_and_the_served_count(client):
    await client.post("/v1/completions", json={"prompt": "hi", "max_tokens": 4})

    response = await client.get("/metrics")

    assert response.headers["content-type"].startswith("text/plain; version=0.0.4")
    assert 'narwhal_contract_info{contract="metrics",version="4"} 1.0' in response.text
    assert "narwhal_served_total 1.0" in response.text


async def test_metrics_include_the_deployment_status_file(build, connect, tmp_path):
    status = tmp_path / "status.json"
    status.write_text("{}")
    client = await connect(build(deployment_status=status))

    assert (await client.get("/metrics")).status_code == 200


async def test_targets_list_one_group_per_member_engine(client):
    response = await client.get("/narwhal/targets")

    assert response.json() == [
        {
            "targets": [f"{iid}:8000"],
            "labels": {
                "iid": iid,
                "backend": "vllm",
                "__scheme__": "http",
                "__metrics_path__": "/metrics",
            },
        }
        for iid in ("p0", "d0")
    ]


async def test_state_reports_the_pools_and_the_request_counters(client):
    await client.post("/v1/completions", json={"prompt": "hi", "max_tokens": 4})

    state = (await client.get("/narwhal/state")).json()

    assert state["pools"] == {"prefill": ["p0"], "decode": ["d0"]}
    assert (state["offered"], state["served"]) == (1, 1)
    assert state["ha"]["role"] == "active"


async def test_the_handoff_is_signed_over_the_nonce_the_standby_sent(client, router):
    nonce = new_nonce()
    response = await client.get("/narwhal/handoff", headers={NONCE_HEADER: nonce})

    signature = response.headers[SIGNATURE_HEADER]
    doc = verified(response.content, signature, TOKEN, nonce)
    assert (doc["schema_version"], doc["nonce"]) == (3, nonce)
    assert doc["engines"] == ["d0", "p0"]
    assert doc["run"] == router.journal.run
    with pytest.raises(HandoffRefused, match="signature"):
        verified(response.content, signature, "cd" * 32, nonce)
    with pytest.raises(HandoffRefused, match="replay"):
        verified(response.content, signature, TOKEN, new_nonce())


async def test_a_request_without_a_nonce_gets_the_version_a_standby_of_the_earlier_release_reads(
    client, earlier_signature
):
    response = await client.get("/narwhal/handoff")

    doc = response.json()
    assert (doc["schema_version"], doc["nonce"]) == (2, None)
    assert response.headers[SIGNATURE_HEADER] == earlier_signature(doc, response.content, TOKEN)


@pytest.mark.parametrize("headers", [{NONCE_HEADER: "0f" * 16}, {}], ids=["nonce", "no-nonce"])
async def test_the_handoff_answer_forbids_a_cache_to_store_it(client, headers):
    response = await client.get("/narwhal/handoff", headers=headers)

    assert response.headers["cache-control"] == "no-store"


async def test_the_handoff_refuses_a_malformed_nonce(client):
    response = await client.get("/narwhal/handoff", headers={NONCE_HEADER: "0F" * 16})

    assert response.status_code == 422


@pytest.mark.parametrize("path", FLEET_READS)
@pytest.mark.parametrize(
    ("state", "reason"),
    [("standby", "shadowing"), ("fenced", "lease renewal failed"), ("stopping", "shutting down")],
)
async def test_a_router_without_control_refuses_fleet_state_reads(
    client, router, path, state, reason
):
    hold(router, state)

    response = await client.get(path)

    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    assert response.json()["error"] == {
        "message": "this router does not control the fleet",
        "type": "standby",
        "code": "standby",
        "reason": reason,
    }


@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("/narwhal/state", 200),
        ("/narwhal/lifecycle", 200),
        ("/narwhal/engines", 503),
        ("/narwhal/engine-builds", 503),
        ("/narwhal/handoff", 503),
        ("/narwhal/targets", 503),
    ],
)
async def test_a_diagnostic_read_returns_the_standby_document_on_two_routes(
    client, router, path, status
):
    hold(router, "standby")

    response = await client.get(path, headers={"X-Narwhal-Diagnostic": "true"})

    assert response.status_code == status


async def test_an_expired_lease_reason_names_it_on_fleet_state_reads(build, connect):
    client = await connect(build(lease=FakeLease(valid=False)))

    response = await client.get("/narwhal/state")

    assert response.json()["error"]["reason"] == "lease expired"
