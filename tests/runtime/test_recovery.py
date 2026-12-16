"""Tests for engine selection during fleet recovery."""

from __future__ import annotations

import asyncio
import errno
from itertools import pairwise

import httpx
import pytest

from narwhal.config import EngineSpec
from narwhal.config.model import SharedDeviceAllocation
from narwhal.profiling.model import Profile
from narwhal.profiling.store import ProfileStore
from narwhal.runtime import monitoring
from narwhal.runtime.lifecycle.builds import accept_build
from narwhal.runtime.lifecycle.manager import RECOVERY_RETRY_S
from narwhal.runtime.lifecycle.readmission import _Readmission
from narwhal.runtime.lifecycle.records import ValidationOutcome
from narwhal.runtime.monitoring import readmit
from narwhal.types import Role

from .conftest import DECODE_FIT

SGLANG = {"backend": "sglang", "connector": "mooncake"}
SMALL = ("p0", "d0", "d1")
LARGE = ("p0", "p1", "p2", "d0", "d1", "d2", "d3")


class Fleet:
    """Fake engines with health and validation failures."""

    def __init__(self) -> None:
        self.silent: set[str] = set()
        self.broken: set[str] = set()
        self.unchecked: set[str] = set()
        self.validated: list[set[str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Answer a health check."""
        if request.url.host in self.silent:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json={})

    async def validate(self, router, engines, **options) -> ValidationOutcome:
        """Validation result of a group of engines."""
        self.validated.append(set(engines))
        outcome = ValidationOutcome(starts=dict.fromkeys(engines, 2000.0))
        if self.broken.intersection(engines):
            for iid in engines:
                outcome.fail(iid, "handoff failed")
        elif self.unchecked.intersection(engines):
            for iid in engines:
                outcome.fail_local(iid, "attestation not read")
        return outcome


@pytest.fixture
def fleet(monkeypatch) -> Fleet:
    """Healthy fake engines."""
    engines = Fleet()
    monkeypatch.setattr(monitoring, "validate_readmission", engines.validate)
    return engines


@pytest.fixture
def ejected_router(make_router, write_profiles, fleet, contract, clock):
    """Factory for routers with a fully ejected fleet."""

    def make(names=SMALL, pinned=(), shared=None, **options):
        if shared is None:
            write_profiles(list(names))
        specs = [
            EngineSpec(
                iid,
                f"http://{iid}:8000",
                role=Role.PREFILL if iid.startswith("p") else Role.DECODE,
                pin=iid in pinned,
                shared_device=shared,
            )
            for iid in names
        ]
        router = make_router(
            httpx.MockTransport(fleet),
            clock=clock,
            engine_contract=contract,
            engines=specs,
            **options,
        )
        for iid in names:
            router.scheduler.eject(iid, "liveness")
        return router

    return make


def live(router) -> set[str]:
    """Engines in service."""
    return {inst.iid for inst in router.scheduler.live_instances()}


@pytest.mark.parametrize("failed_before", [False, True], ids=["first", "after-a-failure"])
@pytest.mark.anyio
async def test_healthy_engines_return_while_another_engine_is_down(
    ejected_router, fleet, clock, failed_before
):
    router = ejected_router()
    if failed_before:
        fleet.broken.add("p0")
        assert await readmit(router, 0.0) == []
        clock.advance(RECOVERY_RETRY_S[0])
    fleet.silent.add("p0")

    assert set(await readmit(router, 0.0)) == {"d0", "d1"}

    assert live(router) == {"d0", "d1"}
    assert (router.lifecycle_blocked, router.lifecycle.wave_id) == ("", "")
    assert router.lifecycle.held_out() == {"p0": "ejected"}
    fleet.silent.clear()
    fleet.broken.clear()
    assert await readmit(router, 0.0) == ["p0"]


@pytest.mark.anyio
async def test_one_healthy_engine_waits_for_a_second_one(ejected_router, fleet):
    router = ejected_router()
    fleet.silent.update({"p0", "d0"})

    assert await readmit(router, 0.0) == []

    assert (fleet.validated, router.lifecycle.records) == ([], {})


@pytest.mark.parametrize("options", [{}, SGLANG], ids=["vllm", "sglang"])
@pytest.mark.parametrize(
    ("names", "working"),
    [
        (SMALL, {"p0", "d0"}),
        (SMALL, {"d0", "d1"}),
        (LARGE, {"p0", "d3"}),
        (LARGE, {"p1", "p2"}),
        (LARGE, {"d2", "d3"}),
    ],
)
@pytest.mark.anyio
async def test_two_working_engines_return_whichever_engines_are_broken(
    ejected_router, fleet, clock, options, names, working
):
    router = ejected_router(names, **options)
    fleet.broken = set(names) - working
    pairs = len(names) * (len(names) - 1) // 2

    for _ in range(1 + pairs):
        await readmit(router, 0.0)
        if live(router):
            break
        clock.advance(RECOVERY_RETRY_S[0])

    assert live(router) == working
    assert fleet.validated[0] == set(names)
    if options:
        roles = {router.monitor.instances[iid].role for iid in working}
        assert roles == {Role.PREFILL, Role.DECODE}


@pytest.mark.anyio
async def test_a_broken_engine_that_returns_late_does_not_delay_a_working_pair(
    ejected_router, fleet, clock
):
    router = ejected_router()
    fleet.silent.add("d1")
    fleet.broken.add("d0")
    for _ in range(20):
        assert await readmit(router, 0.0) == []
        clock.advance(RECOVERY_RETRY_S[-1])
    fleet.silent.clear()
    fleet.broken = {"d1"}

    for _ in range(4):
        if await readmit(router, 0.0):
            break
        clock.advance(RECOVERY_RETRY_S[-1])

    assert live(router) == {"p0", "d0"}


@pytest.mark.anyio
async def test_a_failed_recovery_probes_at_the_configured_interval(
    ejected_router, fleet, clock, monkeypatch
):
    router = ejected_router()
    fleet.broken.add("p0")
    assert await readmit(router, 10.0) == []
    clock.advance(10.0)
    assert await readmit(router, 10.0) == []
    fleet.silent.update({"p0", "d0"})
    clock.advance(RECOVERY_RETRY_S[0])
    probes = []

    async def healthy(url):
        probes.append(url)
        return False

    monkeypatch.setattr(router.engines, "healthy", healthy)
    for _ in range(30):
        await readmit(router, 10.0)
        clock.advance(1.0)

    assert len(probes) == 3 * len(SMALL)


@pytest.mark.anyio
async def test_a_recovery_keeps_the_role_of_an_engine_that_is_still_switching(
    ejected_router, fleet
):
    router = ejected_router(**SGLANG)
    router.scheduler.availability.switching.add("d0")
    fleet.silent.add("p0")

    assert set(await readmit(router, 0.0)) == {"d0", "d1"}

    assert router.monitor.instances["d0"].role is Role.DECODE
    assert router.monitor.instances["d1"].role is Role.PREFILL


@pytest.mark.parametrize("options", [{}, SGLANG], ids=["vllm", "sglang"])
@pytest.mark.anyio
async def test_pinned_engines_wait_for_an_engine_with_the_missing_role(
    ejected_router, fleet, options
):
    names = ("p0", "p1", "d0", "d1")
    router = ejected_router(names, pinned=names, **options)
    fleet.silent.update({"p0", "p1"})
    assert await readmit(router, 0.0) == []
    fleet.silent.clear()

    assert set(await readmit(router, 0.0)) == set(names)
    assert fleet.validated == [set(names)]


@pytest.mark.parametrize("pinned", [(), ("d0",)], ids=["unpinned", "one-pinned"])
@pytest.mark.anyio
async def test_a_recovering_sglang_engine_takes_the_role_of_the_engine_that_is_down(
    ejected_router, fleet, pinned
):
    router = ejected_router(pinned=pinned, **SGLANG)
    fleet.silent.add("p0")

    assert set(await readmit(router, 0.0)) == {"d0", "d1"}

    instances = router.monitor.instances
    assert {instances[iid].role for iid in ("d0", "d1")} == {Role.PREFILL, Role.DECODE}
    assert all(instances[iid].role is Role.DECODE for iid in pinned)


@pytest.mark.anyio
async def test_recovery_holds_roles_while_two_builds_accepted(ejected_router, fleet, upgrade):
    router = ejected_router(**SGLANG)
    router.builds.accept(upgrade, ["d1"])
    router.sync_builds()
    fleet.silent.add("p0")

    assert await readmit(router, 0.0) == []

    assert {router.monitor.instances[iid].role for iid in ("d0", "d1")} == {Role.DECODE}
    assert fleet.validated == []


@pytest.mark.anyio
async def test_recovery_pairs_engines_of_one_build(ejected_router, fleet, upgrade):
    router = ejected_router()
    accept_build(router, upgrade, ["d1"])
    router.record_build("d1", {"contract": upgrade.fields()})
    fleet.silent.add("d0")

    assert await readmit(router, 0.0) == []

    assert fleet.validated == []


@pytest.mark.anyio
async def test_a_recovery_keeps_roles_that_have_no_profiles_for_another_split(
    ejected_router, fleet, tmp_path
):
    store = ProfileStore(tmp_path / "profiles.json", load=False)
    for iid, role in (("p0", "prefill"), ("d0", "decode"), ("d1", "decode")):
        mix = {
            "colocated_group": "g",
            "colocated_prefill_engines": 1,
            "colocated_decode_engines": 2,
            "colocated_prefill_rps": 1.0,
            "colocated_decode_rps": 1.0,
            "colocated_target_role": role,
        }
        store.put(Profile(iid, 1e-7, 1e-4, 0.02, 1e-4, 0.01, nominal=True, **mix, **DECODE_FIT))
    router = ejected_router(shared=SharedDeviceAllocation("g", "GPU-1", 0.9, 0.3), **SGLANG)
    fleet.silent.add("p0")

    assert await readmit(router, 0.0) == []

    assert router.monitor.instances["d0"].role is Role.DECODE
    assert router.monitor.instances["d1"].role is Role.DECODE


@pytest.mark.anyio
async def test_a_failed_recovery_waits_longer_after_each_round(ejected_router, fleet, clock):
    router = ejected_router()
    fleet.silent.add("p0")
    fleet.broken.add("d0")
    started = []
    for _ in range(300):
        attempts = len(fleet.validated)
        await readmit(router, 10.0)
        if len(fleet.validated) > attempts:
            started.append(clock.now)
        clock.advance(1.0)

    waits = [later - earlier for earlier, later in pairwise(started)]

    assert waits[:8] == [wait for wait in RECOVERY_RETRY_S[:4] for _ in range(2)]


@pytest.mark.anyio
async def test_inconclusive_recovery_retries_without_backoff(ejected_router, fleet, clock):
    router = ejected_router()
    fleet.silent.add("p0")
    fleet.unchecked.add("d0")
    started = []
    for _ in range(60):
        attempts = len(fleet.validated)
        await readmit(router, 10.0)
        if len(fleet.validated) > attempts:
            started.append(clock.now)
        clock.advance(1.0)

    waits = [later - earlier for earlier, later in pairwise(started)]

    assert waits[:6] == [RECOVERY_RETRY_S[0]] * 6


@pytest.mark.anyio
async def test_a_recovery_leaves_the_roles_of_engines_that_an_operator_readmits(
    ejected_router, fleet, monkeypatch
):
    router = ejected_router(**SGLANG)
    probing, answered = asyncio.Event(), asyncio.Event()

    async def healthy(url):
        probing.set()
        await answered.wait()
        return "p0" not in url

    monkeypatch.setattr(router.engines, "healthy", healthy)
    recovery = asyncio.create_task(readmit(router, 0.0))
    await probing.wait()
    assert router.lifecycle.start_recovery_validation(list(SMALL), wave=True)
    router.lifecycle.readmitted(list(SMALL), ValidationOutcome(starts=dict.fromkeys(SMALL, 2000.0)))
    answered.set()

    assert await recovery == []
    assert router.monitor.instances["d0"].role is Role.DECODE
    assert router.monitor.instances["d1"].role is Role.DECODE
    assert live(router) == set(SMALL)


def test_a_wave_validation_contacts_only_its_own_engines(ejected_router):
    router = ejected_router()
    validation = _Readmission(
        router, ["d0", "d1"], wave=True, transport=None, candidates=(), profiles=None
    )

    assert validation._plan()

    assert {spec.iid for spec in validation.participants} == {"d0", "d1"}


@pytest.mark.parametrize(
    ("number", "raised"),
    [(errno.EMFILE, None), (errno.ENOENT, FileNotFoundError)],
    ids=["out-of-descriptors", "missing-file"],
)
@pytest.mark.anyio
async def test_sidecar_check_client_open_error_returns_none(
    ejected_router, monkeypatch, number, raised
):
    router = ejected_router()

    def no_client(*args, **kwargs):
        raise OSError(number, "no client")

    monkeypatch.setattr(monitoring.httpx, "AsyncClient", no_client)

    if raised is not None:
        with pytest.raises(raised):
            await monitoring.attested(router, list(SMALL))
        return
    assert await monitoring.attested(router, list(SMALL)) == []
