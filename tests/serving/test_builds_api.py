"""Tests for the routes that accept, promote and withdraw the next build and join an engine pair."""

from __future__ import annotations

import dataclasses

import pytest

from narwhal.runtime import state
from narwhal.runtime.lifecycle.builds import accept_build

from ..conftest import CONTRACT

pytestmark = pytest.mark.anyio

UPGRADE = dataclasses.replace(CONTRACT, engine_version="0.2")


@pytest.fixture
async def upgrading(build, make_config, connect, attestation_key):
    """Router with a complete engine contract, and its HTTP client."""
    app = build(make_config(engine_contract=CONTRACT, attestation_key_path=attestation_key))
    return app.state.router, await connect(app)


@pytest.fixture
async def accepted(upgrading):
    """Router that accepted a next build for d9 over HTTP, its client and the response."""
    router, client = upgrading
    response = await client.put(
        "/narwhal/engine-builds", json={"contract": UPGRADE.fields(), "engines": ["d9"]}
    )
    return router, client, response


async def test_build_route_accepts_next_build(accepted):
    router, client, response = accepted

    assert response.status_code == 200
    body = response.json()
    assert (body["schema"], body["current"]["fingerprint"]) == (
        "narwhal.engine-builds",
        CONTRACT.fingerprint(),
    )
    assert (body["next"]["engines"], body["engines"]) == (
        ["d9"],
        {"p0": "current", "d0": "current"},
    )
    assert (await client.get("/narwhal/engine-builds")).json() == body
    saved = state.load(router.cfg.state_path)["builds"]
    assert (saved["next"], saved["bound"]) == (UPGRADE.fields(), ["d9"])


async def test_build_route_withdraws_next_build(accepted):
    router, client, _ = accepted

    withdrawn = await client.delete("/narwhal/engine-builds")

    assert (withdrawn.status_code, withdrawn.json()["next"]) == (200, None)
    assert state.load(router.cfg.state_path)["builds"]["next"] is None


@pytest.mark.parametrize(
    ("contract", "bound", "status", "match"),
    [
        ({**UPGRADE.fields(), "kv_heads": 4}, ["d9"], 409, "contract.kv_heads is 4"),
        ({**UPGRADE.fields(), "mystery": 1}, ["d9"], 422, "unknown contract field(s): mystery"),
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


async def test_promote_route_makes_next_build_current(upgrading):
    router, client = upgrading
    await client.put(
        "/narwhal/engine-builds", json={"contract": UPGRADE.fields(), "engines": ["p0", "d0"]}
    )
    for iid in ("p0", "d0"):
        router.builds.record(iid, UPGRADE)

    response = await client.post("/narwhal/engine-builds/promote")

    assert response.status_code == 200
    assert (response.json()["current"]["fingerprint"], response.json()["next"]) == (
        UPGRADE.fingerprint(),
        None,
    )
    assert router.cfg.engine_contract == UPGRADE
    saved = state.load(router.cfg.state_path)["builds"]
    assert (saved["current"], saved["next"]) == (UPGRADE.fields(), None)


async def test_refused_pair_join_saves_builds(upgrading):
    router, client = upgrading
    accept_build(router, UPGRADE, ["p9", "d9"])
    entries = {
        iid: {"iid": iid, "url": f"http://{iid}:8000", "attestation_url": f"http://{iid}:8010"}
        for iid in ("p9", "d8")
    }

    response = await client.post(
        "/narwhal/engine-builds/pair", json={"prefill": entries["p9"], "decode": entries["d8"]}
    )

    assert (response.status_code, response.json()["error"]) == (
        409,
        "engine d8 is not bound to the next build",
    )
    saved = state.load(router.cfg.state_path)["builds"]
    assert (saved["next"], saved["bound"]) == (UPGRADE.fields(), ["p9", "d9"])


async def test_build_change_on_standby_answers_503(upgrading):
    router, client = upgrading
    router.standby = True

    response = await client.delete("/narwhal/engine-builds")

    assert response.status_code == 503
    assert response.json()["error"] == "this router does not control the fleet"
