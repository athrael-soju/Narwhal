"""Tests for the routes that accept, promote and withdraw the next engine build."""

from __future__ import annotations

import dataclasses

import pytest

from narwhal.config import EngineContract

pytestmark = pytest.mark.anyio

CONTRACT = EngineContract(
    engine_version="0.1",
    image_digest="sha256:" + "a" * 64,
    transfer_version="1",
    connector_version=1,
    model_architecture="TestForCausalLM",
    model_dtype="bfloat16",
    kv_heads=8,
    head_size=128,
    hidden_layers=32,
    attention_backend="FLASH_ATTN",
    kv_cache_dtype="auto",
    cross_layers_blocks=False,
    hybrid_kv_cache_manager=False,
    connector="NixlConnector",
    kv_role="kv_both",
    transfer_mode="push",
    speculative_config="none",
)
UPGRADE = dataclasses.replace(CONTRACT, engine_version="0.2")


@pytest.fixture
async def upgrading(build, make_config, connect, attestation_key):
    """Router with a complete engine contract, and its HTTP client."""
    app = build(make_config(engine_contract=CONTRACT, attestation_key_path=attestation_key))
    return app.state.router, await connect(app)


async def test_build_routes_accept_and_withdraw(upgrading):
    router, client = upgrading

    accepted = await client.put(
        "/narwhal/engine-builds", json={"contract": UPGRADE.fields(), "engines": ["d9"]}
    )

    assert accepted.status_code == 200
    body = accepted.json()
    assert (body["schema"], body["current"]["fingerprint"]) == (
        "narwhal.engine-builds",
        CONTRACT.fingerprint(),
    )
    assert (body["next"]["engines"], body["engines"]) == (
        ["d9"],
        {"p0": "current", "d0": "current"},
    )
    assert (await client.get("/narwhal/engine-builds")).json() == body
    withdrawn = await client.delete("/narwhal/engine-builds")
    assert (withdrawn.status_code, withdrawn.json()["next"]) == (200, None)
    assert router.scheduler.builds is None


@pytest.mark.parametrize(
    ("contract", "bound", "status", "match"),
    [
        ({**UPGRADE.fields(), "kv_heads": 4}, ["d9"], 409, "contract.kv_heads is 4"),
        ({**UPGRADE.fields(), "mystery": 1}, ["d9"], 422, "mystery"),
        (UPGRADE.fields(), ["d9", "d9"], 422, "twice"),
    ],
    ids=["cache-geometry", "unknown-field", "repeated-engine"],
)
async def test_build_route_names_refusal(upgrading, contract, bound, status, match):
    router, client = upgrading

    response = await client.put(
        "/narwhal/engine-builds", json={"contract": contract, "engines": bound}
    )

    assert response.status_code == status
    assert match in response.json()["error"]
    assert router.builds.next is None


async def test_promote_route_names_engines_on_current_build(upgrading):
    _, client = upgrading
    await client.put(
        "/narwhal/engine-builds", json={"contract": UPGRADE.fields(), "engines": ["d9"]}
    )

    response = await client.post("/narwhal/engine-builds/promote")

    assert response.status_code == 409
    assert "p0, d0 run the current build" in response.json()["error"]


async def test_build_change_on_standby_answers_503(upgrading):
    router, client = upgrading
    router.standby = True

    response = await client.delete("/narwhal/engine-builds")

    assert response.status_code == 503
    assert response.json()["error"] == "this router does not control the fleet"
