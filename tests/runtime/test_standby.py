"""Tests for the lease roles, lease renewal and standby takeover."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Callable

import httpx
import pytest

from narwhal.runtime import standby as standby_module
from narwhal.runtime import state
from narwhal.runtime.lease import FileLease, LeaseRecord
from narwhal.runtime.monitoring import monitor_once
from narwhal.runtime.standby import (
    LEASE_LOST_EXIT,
    control_ready,
    controls_fleet,
    lease_renew_loop,
    lease_role,
    open_if_due,
    ready,
    refusals_retried,
    standby_loop,
)
from narwhal.runtime.witness import Gate, StateFile
from narwhal.runtime.witness_lease import WitnessLease
from narwhal.types import Role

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


Answer = httpx.Response | Callable[[httpx.Request], httpx.Response]


class Primary:
    """Fake primary router that serves scripted answers and then stops answering."""

    def __init__(self, *answers: Answer) -> None:
        self.answers = list(answers)
        self.paths: list[str] = []
        self.authorizations: list[str | None] = []
        self.nonces: list[str | None] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Serve the next scripted answer, or refuse the connection when none is left."""
        self.paths.append(request.url.path)
        self.authorizations.append(request.headers.get("authorization"))
        if request.url.path == "/narwhal/handoff":
            self.nonces.append(request.headers.get(state.NONCE_HEADER))
        if not self.answers:
            raise httpx.ConnectError("primary stopped", request=request)
        answer = self.answers.pop(0)
        return answer if isinstance(answer, httpx.Response) else answer(request)


@pytest.fixture
def standby(make_router, write_profiles):
    """Standby router with profiles for its engines."""
    write_profiles(["p0", "d0", "d1"])
    router = make_router()
    router.standby = True
    return router


@pytest.fixture
def primary(make_router, lease_path):
    """Primary router that holds the file lease at epoch 1 and has served 12 requests."""
    router = make_router()
    router.lease = FileLease(lease_path, "router-a:1", 5.0)
    router.lease.claim()
    router.lease_epoch, router.lease_holder = 1, "router-a:1"
    router.served = 12
    return router


@pytest.fixture
def handoff(primary, token) -> Callable[[httpx.Request], httpx.Response]:
    """Response of the primary to a handoff request, signed over the nonce of the request."""
    return lambda request: signed(
        state.answer(primary, request.headers.get(state.NONCE_HEADER)), token
    )


@pytest.fixture
def earlier(token, earlier_signature) -> Callable[[dict], httpx.Response]:
    """Handoff response of a primary of the earlier release: version 2 with no nonce field."""

    def answer(doc: dict) -> httpx.Response:
        doc = {key: value for key, value in doc.items() if key != "nonce"}
        body = json.dumps(doc).encode()
        signature = earlier_signature(doc, body, token)
        return httpx.Response(200, content=body, headers={state.SIGNATURE_HEADER: signature})

    return answer


@pytest.fixture
def lease(lease_path, wall) -> FileLease:
    """File lease of the standby, on a wall clock past the expiry of the primary's lease."""
    wall.now = time.time() + 10.0
    return FileLease(lease_path, "router-b:1", 5.0, wall_clock=wall)


@pytest.fixture
def witness_lease(make_witness, tmp_path, witness_transport, token, clock, wall) -> WitnessLease:
    """Witness lease of the standby on a free witness whose lease time has passed."""
    witness = make_witness(StateFile(tmp_path / "lease.json"), max_ttl_s=5.0)
    clock.advance(5.0)
    return WitnessLease(
        "http://witness:8470",
        "router-b:1",
        5.0,
        token,
        transport=witness_transport(witness, Gate(token, wall_clock=wall)),
        wall_clock=wall,
        monotonic_clock=clock,
    )


async def shadow(router, lease, answers: Primary, token: str) -> None:
    """Run the standby against the fake primary until it takes over."""
    await standby_loop(
        router,
        PRIMARY,
        lease,
        probe_interval_s=0.001,
        takeover_after=1,
        transport=httpx.MockTransport(answers),
        token=token,
    )


READY = httpx.Response(200, json={})


@pytest.mark.anyio
async def test_a_standby_takes_over_with_the_primary_handoff_once_the_primary_stops(
    standby, handoff, lease, token
):
    answers = Primary(READY, handoff)

    await shadow(standby, lease, answers, token)

    assert answers.paths[:2] == ["/ready", "/narwhal/handoff"]
    assert answers.authorizations[1] == f"Bearer {token}"
    assert (standby.standby, standby.failover_blocked) == (False, "")
    assert (standby.lease_epoch, standby.lease_holder) == (2, "router-b:1")
    assert standby.served == 12
    assert standby.takeover_gap_s is not None
    saved = state.load(standby.cfg.state_path)
    assert (saved["counters"]["served"], saved["nonce"]) == (12, answers.nonces[0])


@pytest.mark.parametrize(
    ("version", "nonce", "match"),
    [
        pytest.param(3, "0f" * 16, "is not signed over the nonce of this request", id="replay"),
        pytest.param(3, None, "is not signed over the nonce of this request", id="no-nonce"),
        pytest.param(2, None, "version 2 from a primary that signs over a nonce", id="downgrade"),
    ],
)
@pytest.mark.anyio
async def test_a_standby_refuses_a_recorded_handoff_inside_the_age_window(
    standby, primary, handoff, lease, token, caplog, version, nonce, match
):
    primary.served = 5
    recorded = state.answer(primary, nonce)
    recorded["schema_version"] = version
    primary.served = 12
    answers = Primary(READY, signed(recorded, token), READY, handoff)

    await shadow(standby, lease, answers, token)

    assert f"refused the primary's handoff: handoff {match}" in caplog.text
    assert standby.served == 12
    assert len(set(answers.nonces)) == len(answers.nonces) == 2
    assert all(state.NONCE.fullmatch(sent) for sent in answers.nonces)


@pytest.mark.anyio
async def test_a_standby_logs_each_http_status_of_a_failed_handoff_request_once(
    standby, handoff, lease, token, caplog
):
    refused, bad_gateway = httpx.Response(422), httpx.Response(502)
    answers = Primary(READY, refused, READY, refused, READY, bad_gateway, READY, handoff)

    await shadow(standby, lease, answers, token)

    failures = [line for line in caplog.messages if line.startswith("handoff request failed")]
    assert failures == ["handoff request failed: HTTP 422", "handoff request failed: HTTP 502"]
    assert (standby.standby, standby.served) == (False, 12)


@pytest.mark.anyio
async def test_a_standby_takes_over_from_a_primary_of_the_earlier_release_and_warns(
    standby, primary, lease, token, caplog, earlier
):
    await shadow(standby, lease, Primary(READY, earlier(state.answer(primary, None))), token)

    assert (standby.standby, standby.served) == (False, 12)
    assert "the primary router-a:1 runs an earlier release" in caplog.text


@pytest.mark.parametrize(
    ("change", "lease_age_s"),
    [
        pytest.param({"holder": "router-c:1"}, 0.0, id="another-holder"),
        pytest.param({"epoch": 0}, 0.0, id="another-epoch"),
        pytest.param({}, 10.0, id="expired-lease"),
    ],
)
@pytest.mark.anyio
async def test_a_standby_refuses_an_earlier_release_handoff_that_the_lease_record_does_not_match(
    standby, primary, lease_path, lease, token, caplog, earlier, change, lease_age_s
):
    state.save(standby, state.snapshot(primary))
    if lease_age_s:
        past = time.time() - lease_age_s
        FileLease(lease_path, "router-a:1", 5.0, wall_clock=lambda: past).claim()
    primary.served = 5
    recorded = earlier({**state.answer(primary, None), **change})

    await shadow(standby, lease, Primary(READY, recorded), token)

    assert (standby.standby, standby.failover_blocked, standby.served) == (False, "", 12)
    assert "runs an earlier release" not in caplog.text


@pytest.mark.anyio
async def test_a_standby_starts_a_free_witness_lease_cold_without_a_handoff(
    standby, witness_lease, token
):
    await shadow(standby, witness_lease, Primary(), token)

    assert (standby.standby, standby.lease_epoch, standby.failover_blocked) == (False, 1, "")


@pytest.mark.anyio
async def test_cold_takeover_opens_at_configured_split(
    make_router, write_profiles, witness_lease, token
):
    write_profiles(["p0", "d0", "d1"])
    standby = make_router(opening_prefill=2)
    standby.standby = True
    await shadow(standby, witness_lease, Primary(), token)

    assert not standby.standby
    assert [flip.by for flip in standby.scheduler.roles.flips] == ["opening"]
    assert len(standby.monitor.pool(Role.PREFILL)) == 2


@pytest.mark.anyio
async def test_warm_takeover_keeps_handoff_roles(
    make_router, write_profiles, handoff, lease, token
):
    write_profiles(["p0", "d0", "d1"])
    standby = make_router(opening_prefill=2)
    standby.standby = standby.opening_due = True

    await shadow(standby, lease, Primary(READY, handoff), token)
    await monitor_once(standby)

    assert (standby.standby, standby.failover_blocked) == (False, "")
    assert standby.scheduler.roles.flips == []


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


class _ReleasedLease:
    """Lease that a stopping router released while its renewal was in flight."""

    def __init__(self) -> None:
        self.owned, self.epoch, self.holder, self.ttl_s = True, 5, "router-a:1", 5.0
        self.claims = 0

    def renew(self) -> bool:
        return False

    def read(self) -> LeaseRecord:
        return LeaseRecord(self.epoch, self.holder, 0.0, 0.0)

    def claim(self) -> bool:
        self.claims += 1
        self.epoch += 1
        return True

    def release(self) -> None:
        self.owned = False


class _BlipLease:
    """Lease whose first renewal fails while no other router claims it, and whose router stops."""

    def __init__(self, router, while_fenced: Callable[[], None]) -> None:
        self.owned, self.epoch, self.holder, self.ttl_s = True, 1, "router-a:1", 5.0
        self.router, self.while_fenced, self.renewals = router, while_fenced, 0

    def valid(self) -> bool:
        return True

    def renew(self) -> bool:
        self.renewals += 1
        self.router.stopping = self.renewals > 1
        return False

    def read(self) -> LeaseRecord:
        self.while_fenced()
        return LeaseRecord(self.epoch, self.holder, 0.0, 0.0)

    def claim(self) -> bool:
        self.epoch += 1
        return True


@pytest.mark.anyio
async def test_router_fenced_at_start_opens_once_it_serves(make_router, write_profiles):
    write_profiles(["p0", "d0", "d1"])
    router = make_router(opening_prefill=2)
    router.opening_due = True
    router.lease = _BlipLease(router, lambda: open_if_due(router))

    await lease_renew_loop(router, 0.0)
    assert router.scheduler.roles.flips == []
    # The lease set stopping only to end the renewal loop.
    router.stopping = False
    await monitor_once(router)
    router.scheduler.roles.flip(Role.DECODE, "test", bypass_cooldown=True, bypass_dwell=True)
    await monitor_once(router)

    assert [flip.by for flip in router.scheduler.roles.flips] == ["opening", "test"]
    assert len(router.monitor.pool(Role.PREFILL)) == 1


@pytest.mark.anyio
async def test_failed_opening_counts_as_a_controller_failure(make_router, write_profiles):
    write_profiles(["p0", "d0", "d1"])
    router = make_router(opening_prefill=2)
    router.opening_due = True

    def fail() -> None:
        raise RuntimeError("opening failed")

    router.lifecycle.open_when_ready = fail

    await monitor_once(router)

    assert router.monitoring.stages["controller"].last_class == "RuntimeError"


@pytest.mark.parametrize(
    "hold",
    [
        lambda router: setattr(router, "standby", True),
        lambda router: setattr(router, "stopping", True),
        lambda router: setattr(router.lifecycle, "identities_ready", False),
    ],
    ids=["standby", "stopping", "identities-pending"],
)
def test_due_opening_waits_for_a_serving_router(make_router, write_profiles, hold):
    write_profiles(["p0", "d0", "d1"])
    router = make_router(opening_prefill=2)
    router.opening_due = True
    hold(router)

    open_if_due(router)

    assert (router.opening_due, router.scheduler.roles.flips) == (True, [])


@pytest.mark.anyio
async def test_a_stopping_router_does_not_claim_back_the_lease_it_released(router):
    lost = []
    router.lease = _ReleasedLease()
    router.stopping = True

    await lease_renew_loop(router, 0.0, on_lost=lambda: lost.append(True))

    assert (router.lease.claims, router.lease_lost, lost) == (0, False, [])
    assert router.exit_status != LEASE_LOST_EXIT


@pytest.mark.parametrize("step", ["_takeover_problem", "announce_epoch", "identities"])
@pytest.mark.anyio
async def test_a_standby_that_loses_its_lease_during_a_takeover_exits_without_serving(
    standby, handoff, lease, clock, wall, token, monkeypatch, step
):
    lease = FileLease(
        lease.path, lease.holder, 5.0, wall_clock=wall, monotonic_clock=clock, sleep=clock.advance
    )
    renewed = threading.Event()
    renew = lease.renew

    def fail() -> bool:
        kept = renew()
        renewed.set()
        return kept

    async def lose(*_args: object, **_kwargs: object) -> str:
        wall.advance(5.0)
        clock.advance(5.0)
        renewal = asyncio.create_task(lease_renew_loop(standby, 0.001))
        assert await asyncio.to_thread(renewed.wait, 2.0)
        await asyncio.wait({renewal}, timeout=0.05)
        renewal.cancel()
        return ""

    if step == "identities":
        monkeypatch.setattr("narwhal.runtime.lifecycle.identity.allow_profile_recovery", lose)
    else:
        monkeypatch.setattr(standby_module, step, lose)
    monkeypatch.setattr(lease, "renew", fail)
    standby.lease = lease

    await asyncio.wait_for(shadow(standby, lease, Primary(READY, handoff), token), 5.0)

    assert (standby.standby, lease.valid(), standby.exit_status) == (True, False, LEASE_LOST_EXIT)
    assert standby.failover_blocked.startswith("lease expired")


@pytest.mark.anyio
async def test_a_router_that_stops_during_a_takeover_keeps_its_exit_status(
    standby, handoff, lease, token, monkeypatch
):
    async def stop(*_args: object, **_kwargs: object) -> str:
        standby.stopping = True
        lease.release()
        return ""

    monkeypatch.setattr(standby_module, "_takeover_problem", stop)
    standby.lease = lease

    await asyncio.wait_for(shadow(standby, lease, Primary(READY, handoff), token), 5.0)

    assert (standby.standby, standby.exit_status) == (True, 0)


@pytest.mark.anyio
async def test_a_refused_takeover_that_releases_the_lease_during_a_renewal_stays_refused(
    standby, handoff, lease, token, monkeypatch
):
    renewing, released, settled = threading.Event(), threading.Event(), asyncio.Event()
    renew, release = lease.renew, lease.release
    loop = asyncio.get_running_loop()

    def overlapped() -> bool:
        renewing.set()
        assert released.wait(2.0)
        monkeypatch.setattr(lease, "renew", renew)
        loop.call_soon_threadsafe(loop.call_later, 0.05, settled.set)
        return renew()

    def give_up() -> None:
        release()
        released.set()

    async def refuse(*_args: object) -> str:
        assert await asyncio.to_thread(renewing.wait, 2.0)
        return "profiles do not match"

    monkeypatch.setattr(lease, "renew", overlapped)
    monkeypatch.setattr(lease, "release", give_up)
    monkeypatch.setattr(standby_module, "_takeover_problem", refuse)
    standby.lease = lease
    renewal = asyncio.create_task(lease_renew_loop(standby, 0.001))

    await shadow(standby, lease, Primary(READY, handoff), token)
    await settled.wait()

    assert (standby.standby, standby.failover_blocked) == (True, "profiles do not match")
    assert (lease.owned, standby.lease_lost, renewal.done()) == (False, False, False)
    renewal.cancel()
