"""Tests for control route authentication, startup, shutdown, membership and lifecycle routes."""

from __future__ import annotations

import dataclasses
import json

import pytest

from narwhal.config import EngineContract
from narwhal.profiling.store import ProfileStore
from narwhal.runtime.standby import open_if_due
from narwhal.serving.app import create_app
from narwhal.serving.startup import check_startup
from narwhal.types import Role

from .conftest import AUTH, TOKEN, FakeLease, profile

pytestmark = pytest.mark.anyio

CONTROL_ROUTES = [
    ("POST", "/narwhal/engines"),
    ("DELETE", "/narwhal/engines/d0"),
    ("PUT", "/narwhal/engine-builds"),
    ("POST", "/narwhal/engine-builds/promote"),
    ("DELETE", "/narwhal/engine-builds"),
    ("POST", "/narwhal/engine-builds/pair"),
    ("POST", "/narwhal/lifecycle/drain"),
    ("POST", "/narwhal/lifecycle/readmit"),
    ("POST", "/narwhal/unknown"),
]
JOIN = {"iid": "d1", "url": "http://d1:8000", "attestation_url": "http://d1:8010/v1/attestation"}


@pytest.mark.parametrize(("method", "path"), CONTROL_ROUTES)
@pytest.mark.parametrize("token", [None, "cd" * 32], ids=["no-token", "wrong-token"])
async def test_a_control_request_without_the_token_answers_401(anonymous, method, path, token):
    headers = {} if token is None else {"Authorization": f"Bearer {token}"}

    response = await anonymous.request(method, path, headers=headers, json={})

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.json()["error"]["code"] == "router_token_required"


async def test_a_control_body_over_64_kib_answers_413(client):
    response = await client.post(
        "/narwhal/lifecycle/drain", headers=AUTH, content=b"x" * (64 * 1024 + 1)
    )

    assert response.status_code == 413


@pytest.mark.parametrize(
    ("token", "match"),
    [("", "NARWHAL_ROUTER_TOKEN"), ("abc", "control_token"), ("short", "control_token")],
    ids=["unset", "too-short", "not-hex"],
)
def test_create_app_refuses_a_missing_or_weak_token(make_config, monkeypatch, token, match):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", token)

    with pytest.raises(ValueError, match=match):
        create_app(make_config(), control_token=token or None)


def test_create_app_refuses_a_token_equal_to_the_engine_key(make_config, monkeypatch):
    monkeypatch.setenv("TEST_ENGINE_KEY", TOKEN)

    with pytest.raises(ValueError, match="TEST_ENGINE_KEY"):
        create_app(make_config(engine_api_key_env="TEST_ENGINE_KEY"), control_token=TOKEN)


def test_create_app_refuses_an_engine_contract_without_an_attestation_key(make_config, tmp_path):
    contract = EngineContract(engine_version="1", connector="nixl")
    weak = tmp_path / "weak.key"
    weak.write_text("ab" * 16)

    with pytest.raises(ValueError, match="attestation_key_path"):
        create_app(make_config(engine_contract=contract), control_token=TOKEN)
    with pytest.raises(ValueError, match=str(weak)):
        create_app(
            make_config(engine_contract=contract, attestation_key_path=weak), control_token=TOKEN
        )


def test_create_app_keeps_standby_peer(make_config, tmp_path):
    app = create_app(
        make_config(),
        standby_of="http://peer:8000",
        lease_path=tmp_path / "router.lease",
        control_token=TOKEN,
    )

    assert app.state.router.standby_peer == "http://peer:8000"


def test_create_app_refuses_more_admissions_than_dispatch_connections(make_config):
    with pytest.raises(ValueError, match="max_concurrent 9"):
        create_app(make_config(max_connections=8), max_concurrent=9, control_token=TOKEN)


async def test_startup_accepts_a_profiled_engine_set(router):
    await check_startup(router, standby=False)

    assert router.checked_engines == ("p0", "d0")
    assert router.first_token_calibration.status == "uncalibrated"


async def test_startup_refuses_an_engine_without_a_profile(build, make_config, tmp_path):
    cfg = dataclasses.replace(make_config(), profiles_path=tmp_path / "other.json")

    with pytest.raises(RuntimeError, match="p0"):
        await check_startup(build(cfg).state.router, standby=False)


async def test_startup_refuses_an_unreadable_first_token_calibration(build, make_config, tmp_path):
    cfg = make_config(first_token_calibration_path=tmp_path / "missing.json")

    with pytest.raises(RuntimeError, match=r"missing\.json"):
        await check_startup(build(cfg).state.router, standby=False)


async def test_a_resumed_router_adopts_the_counters_of_the_saved_handoff(
    app, connect, build, make_config
):
    client = await connect(app)
    async with app.router.lifespan_context(app):
        await client.post("/v1/completions", json={"prompt": "hi", "max_tokens": 4})
    resumed = build(make_config(resume=True))

    await check_startup(resumed.state.router, standby=False)

    state = (await (await connect(resumed)).get("/narwhal/state")).json()
    assert (state["offered"], state["served"]) == (1, 1)


async def test_yielding_control_releases_the_lease_and_saves_the_handoff(build, connect, tmp_path):
    lease = FakeLease(valid=True)
    app = build(lease=lease)
    client = await connect(app)

    await app.state.yield_control()

    assert lease.released
    assert json.loads((tmp_path / "state.json").read_text())["engines"] == ["d0", "p0"]
    assert (await client.get("/ready")).json()["reason"] == "shutting down"


async def test_shutdown_withdraws_readiness_while_the_router_serves(app, client):
    app.state.begin_shutdown()

    assert (await client.get("/ready")).json()["reason"] == "shutting down"
    assert (await client.post("/v1/completions", json={"prompt": "hi"})).status_code == 200


async def test_engines_lists_the_membership_document(client):
    response = await client.get("/narwhal/engines")

    body = response.json()
    assert (body["schema"], body["generation"], body["join"]) == ("narwhal.membership", 0, None)
    assert [engine["iid"] for engine in body["engines"]] == ["p0", "d0"]


@pytest.mark.parametrize(
    ("body", "match"),
    [
        (b"{", "JSON"),
        (b"[]", "object"),
        (json.dumps({**JOIN, "url": "${ENGINE_URL}"}).encode(), "environment"),
        (json.dumps({**JOIN, "mystery": 1}).encode(), "mystery"),
        (json.dumps({**JOIN, "iid": "a b"}).encode(), "iid"),
    ],
    ids=["not-json", "array", "variable", "unknown-key", "bad-iid"],
)
async def test_a_join_with_an_invalid_entry_answers_422(client, body, match):
    response = await client.post("/narwhal/engines", headers=AUTH, content=body)

    assert response.status_code == 422
    assert match in response.json()["error"]
    assert response.json()["join"] is None


async def test_a_join_refused_by_a_precondition_answers_409(client, router):
    response = await client.post("/narwhal/engines", headers=AUTH, json=JOIN)

    assert response.status_code == 409
    body = response.json()
    assert body["join"]["failures"] == []
    assert body["error"]
    assert len(router.membership) == 2


PREFILL = {"iid": "p9", "url": "http://p9:8000", "attestation_url": "http://p9:8010/v1/attestation"}


async def test_pair_join_without_next_build_answers_409(client, router):
    pair = {"prefill": PREFILL, "decode": JOIN}

    response = await client.post("/narwhal/engine-builds/pair", headers=AUTH, json=pair)

    assert response.status_code == 409
    body = response.json()
    assert (body["join"], [row["iid"] for row in body["pair"]]) == (None, ["p9", "d1"])
    assert body["error"] == "a pair join needs an accepted next build"
    assert len(router.membership) == 2


@pytest.mark.parametrize(
    ("prefill", "match"),
    [
        ({**PREFILL, "role": "decode"}, "prefill.role is decode"),
        ({**PREFILL, "url": "${ENGINE_URL}"}, "environment"),
    ],
    ids=["other-role", "variable"],
)
async def test_pair_join_with_invalid_entry_answers_422(client, router, prefill, match):
    pair = {"prefill": prefill, "decode": JOIN}

    response = await client.post("/narwhal/engine-builds/pair", headers=AUTH, json=pair)

    assert response.status_code == 422
    assert match in response.json()["error"]
    assert response.json()["pair"] is None


async def test_join_of_two_entries_answers_422(client):
    response = await client.post("/narwhal/engines", headers=AUTH, json=[PREFILL, JOIN])

    assert response.status_code == 422
    assert response.json()["error"] == "the request body must be one engine entry object"


@pytest.mark.parametrize(
    ("path", "status", "match"),
    [
        ("/narwhal/engines/x9", 404, "x9"),
        ("/narwhal/engines/d0?deadline_s=0", 409, "deadline_s"),
        ("/narwhal/engines/d0?deadline_s=inf", 409, "deadline_s"),
        ("/narwhal/engines/d0", 409, "engine_contract"),
    ],
    ids=["unknown", "zero-deadline", "infinite-deadline", "no-contract"],
)
async def test_a_refused_removal_names_its_cause(client, path, status, match):
    response = await client.delete(path, headers=AUTH)

    assert response.status_code == status
    assert match in response.json()["error"]


async def test_a_removal_deadline_that_is_not_a_number_answers_422(client):
    response = await client.delete("/narwhal/engines/d0?deadline_s=soon", headers=AUTH)

    assert response.status_code == 422
    assert "detail" in response.json()


@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", "/narwhal/engines"), ("DELETE", "/narwhal/engines/d0")],
)
async def test_a_membership_change_on_a_standby_answers_503(client, router, method, path):
    router.standby = True

    response = await client.request(method, path, headers=AUTH, json=JOIN)

    assert response.status_code == 503
    assert response.json()["error"] == "this router does not control the fleet"


async def test_lifecycle_returns_one_record_per_engine(client):
    response = await client.get("/narwhal/lifecycle")

    body = response.json()
    assert body["schema"] == "narwhal.lifecycle"
    assert sorted(body["engines"]) == ["d0", "p0"]
    assert body["router"]["controls_fleet"]


async def test_a_drain_without_a_complete_contract_answers_409(client):
    response = await client.post("/narwhal/lifecycle/drain", headers=AUTH, json={"engines": ["d0"]})

    assert response.status_code == 409
    assert "engine_contract" in response.json()["error"]


async def test_a_readmission_of_an_engine_that_is_not_drained_answers_409(client):
    response = await client.post(
        "/narwhal/lifecycle/readmit", headers=AUTH, json={"engines": ["d0"]}
    )

    assert response.status_code == 409
    assert response.json()["error"]


@pytest.mark.parametrize("action", ["drain", "readmit"])
async def test_a_lifecycle_action_on_a_standby_answers_503(client, router, action):
    router.standby = True

    response = await client.post(f"/narwhal/lifecycle/{action}", headers=AUTH, json={})

    assert response.status_code == 503
    assert response.json()["error"] == "this router does not control the fleet"


FOUR = (("p0", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE), ("d2", Role.DECODE))


def prefill_engines(app):
    """Sorted prefill engines of a router application."""
    return sorted(
        iid for iid, inst in app.state.router.monitor.instances.items() if inst.role is Role.PREFILL
    )


def journal_events(tmp_path, app, event):
    """Journal rows of one event type, once the journal is written."""
    app.state.router.journal.flush()
    rows = [json.loads(line) for line in (tmp_path / "journal.jsonl").read_text().splitlines()]
    return [row for row in rows if row.get("event") == event]


async def test_router_opens_at_configured_split(build, connect, make_config, tmp_path):
    app = build(make_config(FOUR, opening_prefill=3))
    await connect(app)

    async with app.router.lifespan_context(app):
        opened = prefill_engines(app)

    assert len(opened) == 3
    decisions = journal_events(tmp_path, app, "controller_decision")
    assert [row["reason"] for row in decisions if row["applied"]] == ["opening split"] * 2


async def test_router_opens_at_profiled_split(build, connect, make_config, tmp_path):
    cfg = make_config(FOUR)
    # At 1 ms of prefill per prompt token, the router opens two of the four engines at prefill.
    store = ProfileStore(cfg.profiles_path, load=False)
    for iid, _ in FOUR:
        store.put(dataclasses.replace(profile(iid), ttft_b=0.001))
    app = build(cfg)
    await connect(app)

    async with app.router.lifespan_context(app):
        opened = prefill_engines(app)

    assert len(opened) == 2
    decisions = journal_events(tmp_path, app, "controller_decision")
    assert [row["reason"] for row in decisions if row["applied"]] == ["opening split"]


async def test_resumed_router_keeps_handoff_roles(build, connect, make_config):
    first = build(make_config(FOUR, opening_prefill=2))
    await connect(first)
    async with first.router.lifespan_context(first):
        opened = prefill_engines(first)
    resumed = build(make_config(FOUR, opening_prefill=3, resume=True))

    await check_startup(resumed.state.router, standby=False)
    open_if_due(resumed.state.router)

    assert prefill_engines(resumed) == opened


async def test_resumed_router_without_handoff_opens(build, make_config):
    app = build(make_config(FOUR, opening_prefill=3, resume=True))

    await check_startup(app.state.router, standby=False)
    open_if_due(app.state.router)

    assert len(prefill_engines(app)) == 3


async def test_standby_keeps_fleet_file_roles(build, make_config):
    app = build(make_config(FOUR, opening_prefill=3))
    await check_startup(app.state.router, standby=True)
    app.state.router.standby = True

    open_if_due(app.state.router)

    assert prefill_engines(app) == ["p0"]
