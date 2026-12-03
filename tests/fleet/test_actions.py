"""These tests check that `drain`, `readmit` and `reset` act at the lease holder."""

from __future__ import annotations

import httpx
import pytest

from narwhal.fleet.actions import drain, perform, readmit, reset, resolve, router_error

from .conftest import HOLDER

DRAIN = "/narwhal/lifecycle/drain"
READMIT = "/narwhal/lifecycle/readmit"
JOIN = "/narwhal/engines"


def outcomes(document):
    """Return each change as (action, engine, outcome)."""
    return [(c["action"], c["engine"], c["outcome"]) for c in document["changes"]]


@pytest.mark.anyio
async def test_drain_sends_one_drain_per_engine_that_keeps_the_process(fleet, client):
    done = await drain(client, ["p0", "d0"], deadline_s=120.0, wait=False, timeout_s=1.0)

    assert (done["outcome"], done["router"], done["error"]) == ("ok", HOLDER, None)
    assert [body for _, body, _ in fleet.sent] == [
        {"engines": ["p0"], "restart": False, "deadline_s": 120.0},
        {"engines": ["d0"], "restart": False, "deadline_s": 120.0},
    ]
    change = done["changes"][1]
    assert (change["before"]["state"], change["after"]["state"]) == ("active", "drained")


@pytest.mark.anyio
async def test_drain_stops_at_the_first_refusal_and_names_the_fleets_engines(fleet, client):
    fleet.answers[DRAIN, "n9"] = (409, {"error": "unknown engine n9"})

    done = await drain(client, ["n9", "d0"], deadline_s=None, wait=False, timeout_s=1.0)

    assert outcomes(done) == [("drain", "n9", "refused"), ("drain", "d0", "not_sent")]
    assert done["outcome"] == "refused"
    assert "unknown engine n9" in done["error"]
    assert "p0, d0" in done["error"]
    assert [body for _, body, _ in fleet.sent] == [{"engines": ["n9"], "restart": False}]


@pytest.mark.parametrize(
    ("answer", "cause"),
    [
        ((503, {"router": {"controls_fleet": False}, "error": "standby"}), "run the command again"),
        ((503, {"router": {"controls_fleet": True}, "error": "capture failed"}), "capture failed"),
    ],
    ids=["lost-the-lease", "capture-failed"],
)
@pytest.mark.anyio
async def test_a_503_names_a_lost_lease_apart_from_the_routers_own_refusal(
    fleet, client, answer, cause
):
    fleet.answers[DRAIN, "d0"] = answer

    done = await drain(client, ["d0"], deadline_s=None, wait=False, timeout_s=1.0)

    assert done["outcome"] == "refused"
    assert cause in done["changes"][0]["error"]


@pytest.mark.parametrize(
    ("urls", "outage", "router"),
    [
        ((), lambda f: setattr(f, "holder", None), None),
        ((HOLDER,), lambda f: f.down.add(HOLDER), HOLDER),
    ],
    ids=["no-holder", "holder-unreachable"],
)
@pytest.mark.anyio
async def test_a_drain_that_reaches_no_holder_fails_and_sends_nothing(fleet, urls, outage, router):
    outage(fleet)

    done = await drain(fleet.client(*urls), ["d0"], deadline_s=None, wait=False, timeout_s=0.02)

    assert (done["outcome"], done["changes"][0]["router"]) == ("failed", router)
    assert fleet.sent == []


@pytest.mark.parametrize(
    ("reached", "outcome", "cause"),
    [
        ("drained", "ok", None),
        ("deadline_exceeded", "degraded", "passed its drain deadline"),
        ("draining", "failed", "was draining after"),
    ],
)
@pytest.mark.anyio
async def test_drain_with_wait_follows_each_engine_until_it_is_drained(
    fleet, client, reached, outcome, cause
):
    fleet.drains_to = reached

    done = await drain(client, ["d0"], deadline_s=None, wait=True, timeout_s=0.02)

    change = done["changes"][0]
    assert (change["outcome"], change["waited"]["state"]) == (outcome, reached)
    assert cause is None or cause in change["error"]


@pytest.mark.anyio
async def test_readmit_sends_one_readmission_per_engine(fleet, client):
    fleet.set("p0", state="drained")
    fleet.set("d0", state="blocked")

    done = await readmit(client, ["p0", "d0"], timeout_s=1.0)

    assert outcomes(done) == [("readmit", "p0", "ok"), ("readmit", "d0", "ok")]
    assert [body for _, body, _ in fleet.sent] == [{"engines": ["p0"]}, {"engines": ["d0"]}]


@pytest.mark.anyio
async def test_readmit_returns_a_held_wave_as_one_set_then_the_other_engines(fleet, client):
    fleet.wave("d0", "d1")
    fleet.set("p0", state="drained")

    done = await readmit(client, ["d1", "p0", "d0"], timeout_s=1.0)

    assert [body for _, body, _ in fleet.sent] == [
        {"wave": True, "engines": ["d0", "d1"]},
        {"engines": ["p0"]},
    ]
    assert outcomes(done) == [
        ("readmit", "d0", "ok"),
        ("readmit", "d1", "ok"),
        ("readmit", "p0", "ok"),
    ]


@pytest.mark.anyio
async def test_readmit_of_part_of_a_held_wave_sends_nothing_and_names_the_rest(fleet, client):
    fleet.wave("d0", "d1", "d2")

    done = await readmit(client, ["d1", "p0"], timeout_s=1.0)

    assert outcomes(done) == [("readmit", "d1", "refused"), ("readmit", "p0", "not_sent")]
    assert "d0, d2" in done["error"]
    assert fleet.sent == []


@pytest.mark.anyio
async def test_a_refused_wave_gives_each_member_its_own_reason(fleet, client):
    fleet.wave("d0", "d1")
    fleet.answers[READMIT, "d0"] = (
        409,
        {"engines": {"d0": {"error": "health"}, "d1": {"error": "attestation"}}},
    )

    done = await readmit(client, ["d0", "d1"], timeout_s=1.0)

    assert [(c["engine"], c["error"]) for c in done["changes"]] == [
        ("d0", "health"),
        ("d1", "attestation"),
    ]


@pytest.mark.parametrize(
    ("state", "action", "outcome"),
    [
        ({"state": "drained"}, "readmit", "ok"),
        ({"state": "blocked"}, "readmit", "ok"),
        ({"state": "draining"}, "none", "degraded"),
        ({"state": "deadline_exceeded"}, "none", "degraded"),
        ({"state": "validating"}, "none", "degraded"),
        (None, "none", "degraded"),
    ],
    ids=["drained", "blocked", "draining", "deadline-exceeded", "validating", "ejected"],
)
@pytest.mark.anyio
async def test_reset_readmits_what_it_may_and_leaves_the_rest_to_the_router(
    fleet, client, configured, state, action, outcome
):
    if state is None:
        fleet.state["ejected"].append("d0")
    else:
        fleet.set("d0", **state)

    done = await reset(client, configured, timeout_s=1.0, env={})

    assert outcomes(done) == [(action, "d0", outcome)]
    assert done["outcome"] == outcome


@pytest.mark.anyio
async def test_reset_joins_a_missing_engine_and_leaves_a_member_the_file_does_not_name(
    fleet, client, configured
):
    fleet.set("x9", state="active")
    configured.append({"iid": "d1", "url": "${NODE_2_URL}", "role": "decode"})

    done = await reset(client, configured, timeout_s=1.0, env={"NODE_2_URL": "http://n2:8000"})

    assert outcomes(done) == [("none", "x9", "ok"), ("join", "d1", "ok")]
    assert fleet.sent[0][1] == {"iid": "d1", "url": "http://n2:8000", "role": "decode"}
    assert (done["outcome"], done["differences"]) == ("ok", [])


@pytest.mark.anyio
async def test_reset_refuses_an_endpoint_that_does_not_resolve_and_never_sends_it(
    fleet, client, configured
):
    configured.append({"iid": "d1", "url": "${NODE_2_URL}"})

    done = await reset(client, configured, timeout_s=1.0, env={})

    assert outcomes(done) == [("join", "d1", "refused")]
    assert "NODE_2_URL" in done["error"]
    assert fleet.sent == []


@pytest.mark.parametrize(
    ("state", "sent", "outcome"),
    [("drained", [{"wave": True, "engines": ["d0", "x9"]}], "ok"), ("draining", [], "degraded")],
    ids=["every-member-drained", "a-member-draining"],
)
@pytest.mark.anyio
async def test_reset_readmits_a_held_wave_once_every_member_is_drained(
    fleet, client, configured, state, sent, outcome
):
    fleet.wave("d0")
    fleet.wave("x9", state=state)

    done = await reset(client, configured, timeout_s=1.0, env={})

    assert [body for _, body, _ in fleet.sent] == sent
    assert done["outcome"] == outcome


@pytest.mark.anyio
async def test_a_reset_that_leaves_a_difference_is_degraded(fleet, client, configured):
    fleet.set("d0", state="drained")
    fleet.answers[READMIT, "d0"] = (200, {})

    done = await reset(client, configured, timeout_s=1.0, env={})

    assert done["outcome"] == "degraded"
    assert done["differences"] == [{"engine": "d0", "difference": "drained", "error": None}]


@pytest.mark.anyio
async def test_perform_reports_a_failed_read_as_a_failed_action(fleet, client, configured):
    fleet.down.update(fleet.urls)

    done = await perform("reset", client, fleet_engines=configured, timeout_s=1.0, env={})

    assert (done["outcome"], done["router"], done["changes"]) == ("failed", None, [])
    assert "no router answered" in done["error"]


@pytest.mark.parametrize(
    ("verb", "cause"), [("reset", "fleet file"), ("restart", "restart")], ids=["no-file", "unknown"]
)
@pytest.mark.anyio
async def test_perform_refuses_a_verb_it_cannot_run(client, verb, cause):
    with pytest.raises(ValueError, match=cause):
        await perform(verb, client, timeout_s=1.0, env={})


@pytest.mark.parametrize(
    ("body", "named"),
    [
        ({"error": {"message": "fenced", "reason": "lease"}}, ["fenced", "lease"]),
        ({"error": "busy"}, ["busy"]),
        ({"engines": {"d0": {"error": "health", "checks": ["attestation"]}}}, ["health", "attest"]),
        ({"join": {"failures": ["model identity"]}}, ["model identity"]),
        ({"detail": [{"loc": ["engines"]}]}, ["engines"]),
        ({}, ["HTTP 409"]),
    ],
    ids=["refusal", "error", "engine-checks", "join-failures", "detail", "empty"],
)
def test_router_error_names_the_routers_own_reason(body, named):
    reason = router_error(httpx.Response(409, json=body), "d0")

    assert all(part in reason for part in named)


@pytest.mark.parametrize(
    ("url", "env", "resolved"),
    [
        ("http://n2:8000", {}, "http://n2:8000"),
        ("${NODE_2_URL}", {"NODE_2_URL": "http://n2:8000"}, "http://n2:8000"),
    ],
    ids=["literal", "reference"],
)
def test_resolve_replaces_a_reference_with_its_variable(url, env, resolved):
    assert resolve({"iid": "d1", "url": url}, env)["url"] == resolved


@pytest.mark.parametrize(
    "env", [{}, {"NODE_2_URL": " "}, {"NODE_2_URL": "${OTHER}"}], ids=["unset", "blank", "nested"]
)
def test_resolve_refuses_a_reference_without_a_usable_value(env):
    with pytest.raises(ValueError, match=r"attestation_url \$\{NODE_2_URL\}"):
        resolve({"iid": "d1", "attestation_url": "${NODE_2_URL}"}, env)
