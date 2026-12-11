"""Tests for the router's lease epoch at the engine sidecars and its refusals."""

from __future__ import annotations

import asyncio
import errno
from collections.abc import Callable
from typing import NamedTuple

import httpx
import pytest

from narwhal.backends.sglang import role_switch
from narwhal.backends.sglang.identity import SglangIdentity
from narwhal.backends.sglang.runtime import PENDING_RELEASES
from narwhal.config import EngineContract, EngineSpec
from narwhal.engines.attestation import AttestationDocument, EngineIdentity
from narwhal.engines.attestation_server import build_app
from narwhal.engines.fence import FENCE_PATH, WRITE_PATH, FenceGate, FenceMark
from narwhal.runtime import state
from narwhal.runtime.control import Standby, take_control
from narwhal.runtime.fencing import announce_epoch
from narwhal.runtime.lease import FileLease
from narwhal.runtime.monitoring import run_controller
from narwhal.runtime.standby import LEASE_LOST_EXIT, standby_loop
from narwhal.serving.router import routing
from narwhal.types import Role

from ..conftest import ATTESTATION_KEY, out_of_descriptors
from .conftest import ENGINES

pytestmark = pytest.mark.anyio

KEY = "engine-key"
SWITCH = "/pd_role_switch"
STARTED = 1_700_000_000.5


class Fleet(httpx.AsyncBaseTransport):
    """SGLang engines in the prefill role and their fenced sidecars, by host and port."""

    def __init__(self, tmp_path, *, fenced: bool = True) -> None:
        self.writes: list[str] = []
        self.refusals: list[str] = []
        self.exhausted = 0
        self.sent: list[httpx.Request] = []
        self.marks = {iid: FenceMark(tmp_path / f"{iid}-fence.json") for iid, _ in ENGINES}
        self.sidecars = {
            iid: httpx.ASGITransport(
                build_app(
                    AttestationDocument(EngineContract(), {}),
                    f"http://{iid}:8000",
                    EngineIdentity("1", STARTED),
                    transport=httpx.MockTransport(self.engine),
                    reader=SglangIdentity(),
                    process=lambda: STARTED,
                    headers={"authorization": f"Bearer {KEY}"},
                    signing_key=ATTESTATION_KEY.encode(),
                    attestation_url=f"http://{iid}:8010/v1/attestation",
                    fence=FenceGate(KEY, mark) if fenced else None,
                    write_paths=(SWITCH,),
                )
            )
            for iid, mark in self.marks.items()
        }

    def engine(self, request: httpx.Request) -> httpx.Response:
        """Engine response with the prefill role or a queued error."""
        if request.url.path == SWITCH:
            if self.refusals:
                message = self.refusals.pop()
                return httpx.Response(400, json={"success": False, "message": message})
            self.writes.append(request.url.host)
            return httpx.Response(200, json={"success": True})
        return httpx.Response(
            200, json={"version": "1", "internal_states": [{"disaggregation_mode": "prefill"}]}
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Response from the sidecar on port 8010 or the engine of the request's host."""
        self.sent.append(request)
        if self.exhausted and request.url.path.endswith(SWITCH):
            self.exhausted -= 1
            raise out_of_descriptors()
        if request.url.port == 8010:
            return await self.sidecars[request.url.host].handle_async_request(request)
        return self.engine(request)

    def raise_fence(self, epoch: int) -> None:
        """Raise every sidecar's fence, as a router that claimed the epoch does."""
        for mark in self.marks.values():
            mark.admit(epoch)


@pytest.fixture
def fleet(tmp_path) -> Fleet:
    """Fenced SGLang fleet of the three engines."""
    return Fleet(tmp_path)


@pytest.fixture
def make_sglang(make_router, monkeypatch, lease_path):
    """Make an SGLang router with the engine key, sidecars and, unless told otherwise, a lease."""
    monkeypatch.setenv("NARWHAL_TEST_KEY", KEY)

    def make(transport: httpx.AsyncBaseTransport, *, epoch: int | None = 2):
        engines = [
            EngineSpec(
                iid,
                f"http://{iid}:8000",
                role=role,
                attestation_url=f"http://{iid}:8010/v1/attestation",
            )
            for iid, role in ENGINES
        ]
        router = make_router(
            transport,
            engines=engines,
            backend="sglang",
            connector="mooncake",
            engine_api_key_env="NARWHAL_TEST_KEY",
        )
        if epoch is not None:
            router.lease = FileLease(lease_path, "router-a:1", 5.0)
            router.lease_epoch = epoch
        return router

    return make


async def test_a_role_write_of_the_lease_holder_reaches_the_engine_through_its_sidecar(
    fleet, make_sglang
):
    router = make_sglang(fleet)
    fleet.raise_fence(2)

    error = await router.switch_role("d0", Role.DECODE)

    assert error is None
    assert fleet.writes == ["d0"]
    written = [r for r in fleet.sent if r.url.path.endswith(SWITCH)]
    assert [(r.url.port, r.url.path) for r in written] == [(8010, WRITE_PATH + SWITCH)]
    assert fleet.marks["d0"].epoch == 2


async def test_a_controller_switch_waits_for_the_kv_releases_of_the_engine(
    fleet, make_sglang, monkeypatch
):
    monkeypatch.setattr(role_switch, "IDLE_WAIT_S", 0.001)
    monkeypatch.setattr(role_switch, "IDLE_POLL_S", 0.002)
    router = make_sglang(fleet)
    fleet.raise_fence(2)
    fleet.refusals = [PENDING_RELEASES] * 3

    await router._apply_switch("d0", Role.DECODE)

    assert fleet.writes == ["d0"]
    assert "d0" not in router.scheduler.ejected


class Wait(NamedTuple):
    """Wait of a role switch and the view of the engine while it lasted."""

    seconds: float
    placed: bool
    counted: bool
    held: list[dict]


class Waits:
    """Stand-in for the router's asyncio module that records each wait of a role switch."""

    def __init__(self, router, iid: str) -> None:
        self.router = router
        self.iid = iid
        self.seen: list[Wait] = []
        self.on_wait: Callable[[], None] | None = None
        self.held_after: bool | None = None
        self.parked = asyncio.Event()

    def __getattr__(self, name: str):
        return getattr(asyncio, name)

    async def sleep(self, wait: float) -> None:
        """Record the wait, whether the engine is placed, counts toward its role and is held."""
        scheduler = self.router.scheduler
        self.seen.append(
            Wait(
                wait,
                self.iid in {i.iid for i in scheduler.live_instances()},
                self.iid in {i.iid for i in scheduler.live_instances(switching=True)},
                scheduler.holds_snapshot()["role_switch"],
            )
        )
        if self.on_wait is not None:
            self.on_wait()
            self.held_after = self.iid in scheduler.availability.switch_waits


@pytest.fixture
def waits(monkeypatch):
    """Make a recorder of the waits of a router's role switches."""

    def make(router, iid: str = "d0") -> Waits:
        recorder = Waits(router, iid)
        monkeypatch.setattr(routing, "asyncio", recorder)
        return recorder

    return make


async def test_a_role_switch_out_of_descriptors_waits_out_of_placement_until_it_runs(
    fleet, make_sglang, waits
):
    router = make_sglang(fleet)
    fleet.raise_fence(2)
    fleet.exhausted = 7
    recorder = waits(router)

    await router._apply_switch("d0", Role.DECODE)

    assert [wait.seconds for wait in recorder.seen] == [1.0, 2.0, 4.0, 8.0, 15.0, 15.0, 15.0]
    assert all(wait.counted and not wait.placed for wait in recorder.seen)
    assert [(row["iid"], row["role"]) for row in recorder.seen[-1].held] == [("d0", "decode")]
    assert recorder.seen[-1].held[0]["error"] == "ConnectError: All connection attempts failed"
    assert fleet.writes == ["d0"]
    assert not router.scheduler.ejected
    availability = router.scheduler.availability
    assert "d0" not in availability.switching | availability.switch_waits.keys()
    assert router.scheduler.holds_snapshot()["role_switch"] == []
    assert "d0" in {inst.iid for inst in router.scheduler.live_instances(Role.DECODE)}


def rejoin(router) -> None:
    """Remove d0 from the fleet and add it again under the same ID."""
    spec = router.membership.spec("d0")
    router.apply_membership(router.membership.left("d0"))
    router.apply_membership(router.membership.joined(spec))


STOPS = {
    "draining": lambda router: router.scheduler.drain("d0"),
    "ejected": lambda router: router.scheduler.eject("d0", "liveness"),
    "left": lambda router: router.apply_membership(router.membership.left("d0")),
    "rejoined": rejoin,
    "reassigned": lambda router: setattr(router.monitor.instances["d0"], "role", Role.PREFILL),
    "lease-lost": lambda router: setattr(router, "lease_lost", True),
}


REASONS = {
    "draining": "the engine is draining",
    "ejected": "the engine was ejected",
    "left": "the engine left the fleet",
    "rejoined": "the engine left the fleet and joined again",
    "reassigned": "the router now holds the engine in the prefill role",
    "lease-lost": "the router lost its lease",
}


@pytest.mark.parametrize("stop", sorted(STOPS))
async def test_a_waiting_role_switch_stops_without_an_ejection_when_it_no_longer_applies(
    fleet, make_sglang, waits, caplog, stop
):
    router = make_sglang(fleet)
    fleet.raise_fence(2)
    fleet.exhausted = 9
    recorder = waits(router)
    recorder.on_wait = lambda: len(recorder.seen) == 2 and STOPS[stop](router)

    await router._apply_switch("d0", Role.DECODE)

    assert len(recorder.seen) == 2
    assert recorder.held_after is (stop not in {"left", "rejoined"})
    assert fleet.exhausted == 7
    assert fleet.writes == []
    assert router.scheduler.availability.ejections[("d0", "role_switch")] == 0
    assert "d0" not in router.scheduler.availability.switch_waits
    assert f"role switch of d0 to decode stopped: {REASONS[stop]}\n" in caplog.text
    assert "role switch of d0 to decode failed" not in caplog.text


async def test_a_stopped_role_switch_leaves_the_wait_of_a_later_switch(fleet, make_sglang, waits):
    router = make_sglang(fleet)
    fleet.raise_fence(2)
    fleet.exhausted = 9
    recorder = waits(router)
    availability = router.scheduler.availability

    def later() -> None:
        if len(recorder.seen) == 2:
            rejoin(router)
            availability.wait_for_switch("d0", Role.DECODE, "later switch")

    recorder.on_wait = later

    await router._apply_switch("d0", Role.DECODE)

    assert availability.switch_waits["d0"].error == "later switch"


async def test_a_waiting_role_switch_keeps_the_controller_from_moving_more_engines(
    make_router, monkeypatch, waits
):
    monkeypatch.setenv("NARWHAL_TEST_KEY", KEY)

    def exhausted(request: httpx.Request) -> httpx.Response:
        raise out_of_descriptors()

    names = [("p0", Role.PREFILL), ("p1", Role.PREFILL), ("p2", Role.PREFILL)]
    names += [("p3", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE)]
    router = make_router(
        httpx.MockTransport(exhausted),
        engines=[EngineSpec(iid, f"http://{iid}:8000", role=role) for iid, role in names],
        backend="sglang",
        connector="mooncake",
        engine_api_key_env="NARWHAL_TEST_KEY",
        min_decode=2,
    )
    recorder = waits(router, "p0")
    parked = asyncio.Event()

    async def park(wait: float) -> None:
        recorder.seen.append(Wait(wait, False, False, []))
        parked.set()
        await asyncio.Event().wait()

    recorder.sleep = park
    router.scheduler.eject("d1", "liveness")

    for _ in range(4):
        run_controller(router, scheduled=False)
        await parked.wait()

    roles = {iid: inst.role for iid, inst in router.monitor.instances.items()}
    assert sorted(iid for iid, role in roles.items() if role is Role.DECODE) == ["d0", "d1", "p0"]
    assert sorted(router.scheduler.availability.switch_waits) == ["p0"]
    assert not router.scheduler.roles.below_decode_floor()
    for task in list(router.role_switches):
        task.cancel()
    await asyncio.gather(*router.role_switches, return_exceptions=True)


async def test_the_controller_moves_no_engine_while_a_role_switch_waits(fleet, make_sglang):
    router = make_sglang(fleet)
    roles = router.scheduler.roles
    router.scheduler.availability.wait_for_switch("d1", Role.DECODE, "ConnectError")

    moved = roles.flip(Role.PREFILL, "reactive", bypass_cooldown=True, bypass_dwell=True)

    assert moved is None
    assert roles.flips_refused[-1][2] == "role switch of d1 waits for the router's own resources"
    del router.scheduler.availability.switch_waits["d1"]
    assert roles.flip(Role.PREFILL, "reactive", bypass_cooldown=True, bypass_dwell=True)
    await asyncio.gather(*router.role_switches)


async def test_a_role_switch_the_engine_refuses_after_a_local_failure_ejects_it(
    fleet, make_sglang, waits
):
    router = make_sglang(fleet)
    fleet.raise_fence(2)
    fleet.exhausted = 1
    fleet.refusals = ["role change refused"]
    waits(router)

    await router._apply_switch("d0", Role.DECODE)

    assert fleet.writes == []
    assert router.scheduler.ejected.keys() == {"d0"}


async def test_a_role_switch_that_cannot_open_its_client_tries_again(
    fleet, make_sglang, monkeypatch
):
    monkeypatch.setattr(routing, "LOCAL_SWITCH_RETRY_S", (0.0,))
    router = make_sglang(fleet)
    fleet.raise_fence(2)
    real = httpx.AsyncClient
    opened: list[bool] = []

    def client(*args, **kwargs):
        if not opened:
            opened.append(True)
            raise OSError(errno.EMFILE, "Too many open files")
        return real(*args, **kwargs)

    monkeypatch.setattr(routing.httpx, "AsyncClient", client)

    await router._apply_switch("d0", Role.DECODE)

    assert fleet.writes == ["d0"]
    assert "d0" not in router.scheduler.ejected


async def test_a_former_primary_refused_by_a_sidecar_treats_it_as_a_lost_lease(
    fleet, make_sglang, caplog
):
    router = make_sglang(fleet, epoch=2)
    stopped: list[bool] = []
    router.on_lease_lost = lambda: stopped.append(True)
    fleet.raise_fence(3)

    await router._apply_switch("d0", Role.DECODE)

    assert fleet.writes == []
    assert (router.standby, router.lease_lost, router.exit_status) == (True, True, LEASE_LOST_EXIT)
    assert router.failover_blocked == "a sidecar refused lease epoch 2: it has seen epoch 3"
    assert stopped == [True]
    assert "d0" not in router.scheduler.ejected
    assert "router fenced at epoch 2" in caplog.text


async def test_a_router_without_a_lease_sends_its_role_writes_to_the_engine(fleet, make_sglang):
    router = make_sglang(fleet, epoch=None)
    fleet.raise_fence(9)

    error = await router.switch_role("d0", Role.DECODE)

    assert error is None
    assert fleet.writes == ["d0"]
    assert all(request.url.port == 8000 for request in fleet.sent)


async def test_a_router_and_a_sidecar_of_the_earlier_release_keep_unfenced_role_writes(
    tmp_path, make_sglang, caplog
):
    fleet = Fleet(tmp_path, fenced=False)
    router = make_sglang(fleet)

    error = await router.switch_role("d0", Role.DECODE)

    assert error is None
    assert fleet.writes == ["d0"]
    assert "the sidecar http://d0:8010 has no lease fence" in caplog.text


async def test_announcing_the_epoch_raises_every_sidecar_fence(fleet, make_sglang):
    router = make_sglang(fleet, epoch=4)

    assert await announce_epoch(router) == ""
    assert {iid: mark.epoch for iid, mark in fleet.marks.items()} == {
        "p0": 4,
        "d0": 4,
        "d1": 4,
    }


async def test_a_primary_whose_claim_a_sidecar_fences_stays_blocked_and_releases_the_lease(
    fleet, make_sglang, lease_path
):
    router = make_sglang(fleet, epoch=None)
    router.lease = FileLease(lease_path, "router-a:1", 5.0)
    fleet.raise_fence(3)

    tasks = await take_control(router, Standby(), renew_interval_s=60.0, token="t", on_lost=list)
    for task in tasks:
        task.cancel()

    assert router.lease_epoch == 1
    assert router.standby
    assert router.failover_blocked == (
        "the sidecar of p0 refused lease epoch 1: it has seen epoch 3"
    )
    assert FileLease(lease_path, "router-b:1", 5.0).claim()


async def test_a_standby_takes_over_after_raising_the_fence_of_every_sidecar(
    fleet, make_sglang, write_profiles, lease_path, token
):
    write_profiles(["p0", "d0", "d1"])
    primary = make_sglang(fleet, epoch=1)
    primary.lease = FileLease(lease_path, "router-a:1", 0.5)
    primary.lease.claim()
    primary.lease_holder = "router-a:1"
    doc = state.answer(primary, None)
    standby = make_sglang(fleet, epoch=None)
    standby.standby = True
    state.save(standby, doc)
    lease = FileLease(lease_path, "router-b:1", 5.0, wall_clock=lambda: doc["at"] + 1.0)
    standby.lease = lease

    await standby_loop(
        standby,
        "http://router-a:8000",
        lease,
        probe_interval_s=0.001,
        takeover_after=1,
        transport=httpx.MockTransport(lambda request: httpx.Response(503)),
        token=token,
    )

    assert (standby.standby, standby.lease_epoch, standby.failover_blocked) == (False, 2, "")
    assert {mark.epoch for mark in fleet.marks.values()} == {2}
    assert fleet.sent[0].url.path == FENCE_PATH
