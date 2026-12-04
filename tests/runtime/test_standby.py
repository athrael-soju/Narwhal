"""Tests for the lease roles, lease renewal and standby takeover."""

from __future__ import annotations

import json
import time

import httpx
import pytest

from narwhal.runtime import state
from narwhal.runtime.lease import FileLease
from narwhal.runtime.standby import (
    LEASE_LOST_EXIT,
    control_ready,
    controls_fleet,
    lease_renew_loop,
    lease_role,
    ready,
    refusals_retried,
    standby_loop,
)
from narwhal.runtime.witness import Gate, StateFile
from narwhal.runtime.witness_lease import WitnessLease

PRIMARY = "http://router-a:8000"


@pytest.mark.parametrize(
    ("standby", "blocked", "lapsed", "role"),
    [
        (False, "", False, "active"),
        (True, "", False, "standby"),
        (False, "", True, "fenced"),
        (True, "lease unavailable", False, "fenced"),
    ],
    ids=["active", "standby", "lapsed", "blocked"],
)
def test_lease_role_reports_the_router_part_in_the_pair(
    router, lease_path, clock, standby, blocked, lapsed, role
):
    router.lease = FileLease(lease_path, "router-a:1", 5.0, monotonic_clock=clock)
    router.lease.claim()
    router.standby = standby
    router.failover_blocked = blocked
    if lapsed:
        clock.advance(5.0)

    assert lease_role(router) == role
    assert controls_fleet(router) is (role == "active")


def test_a_router_without_a_lease_controls_the_fleet_and_is_ready(router):
    assert (lease_role(router), controls_fleet(router), ready(router)) == ("active", True, True)


def test_degraded_monitoring_withdraws_control_readiness(router):
    router.monitoring.degraded = "OSError:health"

    assert controls_fleet(router)
    assert not control_ready(router)
    assert not ready(router)


def test_a_standby_that_sees_the_primary_has_its_refusals_retried(router):
    router.standby = True
    router.primary_seen = True

    assert refusals_retried(router)


@pytest.mark.anyio
async def test_renewal_loop_requires_a_lease(router):
    with pytest.raises(ValueError, match="lease"):
        await lease_renew_loop(router, 0.0)


@pytest.mark.anyio
async def test_a_router_whose_lease_another_router_claimed_fences_and_exits(
    router, lease_path, clock, wall, caplog
):
    lost = []
    router.lease = FileLease(lease_path, "router-a:1", 5.0, wall_clock=wall, monotonic_clock=clock)
    router.lease.claim()
    wall.advance(5.0)
    FileLease(lease_path, "router-b:1", 5.0, wall_clock=wall).claim()

    await lease_renew_loop(router, 0.0, on_lost=lambda: lost.append(True))

    assert (router.standby, router.lease_lost, router.exit_status) == (True, True, LEASE_LOST_EXIT)
    assert router.failover_blocked == "lease renewal failed"
    assert lost == [True]
    assert "router fenced at epoch 1: the router no longer holds the lease; exiting" in caplog.text


def signed(doc: dict, token: str) -> httpx.Response:
    """Handoff response signed with the control token."""
    body = json.dumps(doc).encode()
    return httpx.Response(
        200, content=body, headers={state.SIGNATURE_HEADER: state.sign(doc, body, token)}
    )


class Primary:
    """Fake primary router that serves scripted answers and then stops answering."""

    def __init__(self, *answers: httpx.Response) -> None:
        self.answers = list(answers)
        self.paths: list[str] = []
        self.authorizations: list[str | None] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Serve the next scripted answer, or refuse the connection when none is left."""
        self.paths.append(request.url.path)
        self.authorizations.append(request.headers.get("authorization"))
        if not self.answers:
            raise httpx.ConnectError("primary stopped", request=request)
        return self.answers.pop(0)


@pytest.fixture
def standby(make_router, write_profiles):
    """Standby router with profiles for its engines."""
    write_profiles(["p0", "d0", "d1"])
    router = make_router()
    router.standby = True
    return router


@pytest.fixture
def handoff(make_router, lease_path, token) -> httpx.Response:
    """Signed handoff of a primary that holds the file lease at epoch 1."""
    primary = make_router()
    primary.lease = FileLease(lease_path, "router-a:1", 5.0)
    primary.lease.claim()
    primary.lease_epoch, primary.lease_holder = 1, "router-a:1"
    primary.served = 12
    return signed(state.snapshot(primary), token)


@pytest.mark.anyio
async def test_a_standby_takes_over_with_the_primary_handoff_once_the_primary_stops(
    standby, handoff, lease_path, token, wall
):
    wall.now = time.time() + 10.0
    lease = FileLease(lease_path, "router-b:1", 5.0, wall_clock=wall)
    answers = Primary(httpx.Response(200, json={}), handoff)

    await standby_loop(
        standby,
        PRIMARY,
        lease,
        probe_interval_s=0.001,
        takeover_after=1,
        transport=httpx.MockTransport(answers),
        token=token,
    )

    assert answers.paths[:2] == ["/ready", "/narwhal/handoff"]
    assert answers.authorizations[1] == f"Bearer {token}"
    assert (standby.standby, standby.failover_blocked) == (False, "")
    assert (standby.lease_epoch, standby.lease_holder) == (2, "router-b:1")
    assert standby.served == 12
    assert standby.takeover_gap_s is not None
    assert state.load(standby.cfg.state_path)["counters"]["served"] == 12


@pytest.mark.anyio
async def test_a_standby_starts_a_free_witness_lease_cold_without_a_handoff(
    standby, make_witness, tmp_path, witness_transport, token, clock, wall
):
    witness = make_witness(StateFile(tmp_path / "lease.json"), max_ttl_s=5.0)
    clock.advance(5.0)
    lease = WitnessLease(
        "http://witness:8470",
        "router-b:1",
        5.0,
        token,
        transport=witness_transport(witness, Gate(token, wall_clock=wall)),
        wall_clock=wall,
        monotonic_clock=clock,
    )

    await standby_loop(
        standby,
        PRIMARY,
        lease,
        probe_interval_s=0.001,
        takeover_after=1,
        transport=httpx.MockTransport(Primary()),
        token=token,
    )

    assert (standby.standby, standby.lease_epoch, standby.failover_blocked) == (False, 1, "")


@pytest.mark.anyio
async def test_a_handoff_of_an_unknown_schema_stops_the_standby_and_names_why(
    standby, lease_path, token
):
    bad = {"schema": "other", "at": time.time()}
    answers = Primary(httpx.Response(200, json={}), signed(bad, token))

    await standby_loop(
        standby,
        PRIMARY,
        FileLease(lease_path, "router-b:1", 5.0),
        probe_interval_s=0.001,
        transport=httpx.MockTransport(answers),
        token=token,
    )

    assert standby.failover_blocked.startswith("standby polling stopped: ContractVersionError")
    assert not standby.primary_seen
