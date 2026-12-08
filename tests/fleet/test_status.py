"""Tests for the `status` report of a fleet against its fleet file and its routers."""

from __future__ import annotations

import pytest

from narwhal.fleet.actions import status

from .conftest import HOLDER, STANDBY


@pytest.mark.anyio
async def test_a_fleet_that_matches_its_file_with_a_standby_is_ok(fleet, client, configured):
    found = await status(client, configured, timeout_s=1.0)

    assert (found["outcome"], found["error"], found["router"]) == ("ok", None, HOLDER)
    assert found["lease"] == {"router": HOLDER, "epoch": 3, "holder": "r0"}
    assert found["differences"] == []
    assert [(r["url"], r["ready"]) for r in found["routers"]] == [(HOLDER, True), (STANDBY, False)]
    assert [
        (row["engine"], row["role"], row["state"]) for row in found["membership"]["engines"]
    ] == [
        ("p0", "prefill", "active"),
        ("d0", "decode", "active"),
    ]


@pytest.mark.anyio
async def test_status_reports_the_holder_when_the_other_router_never_answers(slow_fleet):
    found = await status(slow_fleet.client(STANDBY, HOLDER), None, timeout_s=30.0)

    assert (found["router"], found["outcome"]) == (HOLDER, "degraded")
    assert found["error"] == f"no router stands by to take over: {STANDBY} is no answer"


@pytest.mark.anyio
async def test_without_a_fleet_file_status_reports_no_differences(client):
    found = await status(client, None, timeout_s=1.0)

    assert (found["outcome"], found["differences"]) == ("ok", None)


@pytest.mark.anyio
async def test_the_role_comes_from_the_router_pools_after_a_role_switch(fleet, client):
    fleet.state["pools"] = {"prefill": ["p0", "d0"], "decode": []}

    found = await status(client, None, timeout_s=1.0)

    assert [row["role"] for row in found["membership"]["engines"]] == ["prefill", "prefill"]


@pytest.mark.parametrize(
    ("change", "difference"),
    [
        (lambda f: f.membership["engines"].pop(), {"engine": "d0", "difference": "not_a_member"}),
        (
            lambda f: f.set("d0", state="drained", error="held"),
            {"engine": "d0", "difference": "drained", "error": "held"},
        ),
        (
            lambda f: f.set("d0", state="blocked", error="fabric", relaunch=True),
            {"engine": "d0", "difference": "blocked", "error": "fabric", "relaunch": True},
        ),
        (
            lambda f: f.state["ejected"].append("d0"),
            {"engine": "d0", "difference": "ejected", "error": None},
        ),
        (
            lambda f: f.state["quarantined"].append("d0"),
            {"engine": "d0", "difference": "quarantined", "error": None},
        ),
        (
            lambda f: f.set("x9", state="active"),
            {"engine": "x9", "difference": "not_in_fleet_file"},
        ),
    ],
    ids=["not-a-member", "drained", "blocked-needs-relaunch", "ejected", "quarantined", "extra"],
)
@pytest.mark.anyio
async def test_an_engine_that_differs_from_the_fleet_file_degrades_the_fleet(
    fleet, client, configured, change, difference
):
    change(fleet)

    found = await status(client, configured, timeout_s=1.0)

    assert found["outcome"] == "degraded"
    assert found["differences"] == [difference]


@pytest.mark.anyio
async def test_a_lease_holder_that_is_not_ready_degrades_the_fleet(fleet, client):
    fleet.ready[HOLDER] = (503, {"reason": "whole-wave drain w1"})

    found = await status(client, None, timeout_s=1.0)

    assert found["outcome"] == "degraded"
    assert HOLDER in found["error"]
    assert "whole-wave drain w1" in found["error"]


@pytest.mark.parametrize(
    "standby",
    [
        lambda f: f.ready.__setitem__(STANDBY, (503, {"reason": "no fresh handoff"})),
        lambda f: f.down.add(STANDBY),
    ],
    ids=["blocked-takeover", "no-answer"],
)
@pytest.mark.anyio
async def test_a_pair_whose_other_router_does_not_stand_by_is_degraded(fleet, client, standby):
    standby(fleet)

    found = await status(client, None, timeout_s=1.0)

    assert found["outcome"] == "degraded"
    assert "no router stands by" in found["error"]
    assert STANDBY in found["error"]


@pytest.mark.anyio
async def test_a_single_router_needs_no_standby(fleet):
    found = await status(fleet.client(HOLDER), None, timeout_s=1.0)

    assert found["outcome"] == "ok"


@pytest.mark.parametrize(
    ("outage", "cause"),
    [
        (lambda f: setattr(f, "holder", None), "shadowing"),
        (lambda f: f.down.update(f.urls), "no router answered"),
        (lambda f: setattr(f, "state", []), "no JSON object"),
    ],
    ids=["no-holder", "no-answer", "not-an-object"],
)
@pytest.mark.anyio
async def test_status_fails_when_no_router_controls_the_fleet(fleet, client, outage, cause):
    outage(fleet)

    found = await status(client, None, timeout_s=0.02)

    assert (found["outcome"], found["router"]) == ("failed", None)
    assert cause in found["error"]
    assert len(found["routers"]) == 2
