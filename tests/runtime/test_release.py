"""Tests for the schedule of peer release rounds and the producers that they probe through."""

from __future__ import annotations

import pytest

from narwhal.config import EngineSpec
from narwhal.engines.fabric import FabricLifecycle
from narwhal.runtime.release import PeerRelease, release_round, released_engines
from narwhal.types import Role


class Fabric(FabricLifecycle):
    """Fabric with release rounds at 0 s and 10 s and a 5 s retry."""

    release_after_s = (0.0, 10.0)
    release_retry_s = 5.0


@pytest.fixture
def release(clock) -> PeerRelease:
    """Peer release schedule on the fake clock."""
    return PeerRelease(clock, Fabric())


def test_a_released_engine_gets_each_round_when_it_falls_due(release, clock):
    release.track({"d0": "ejected"})

    assert release.due() == ["d0"]
    assert release.due() == []
    clock.advance(10.0)
    assert release.due() == ["d0"]
    assert release.snapshot() == {"d0": {"rounds": 2, "next_round_s": None}}


def test_a_new_reason_starts_the_schedule_again(release, clock):
    release.track({"d0": "ejected"})
    release.due()
    clock.advance(3.0)

    release.track({"d0": "drained"})

    assert release.snapshot() == {"d0": {"rounds": 0, "next_round_s": 0.0}}


def test_an_engine_back_in_placement_leaves_the_schedule(release):
    release.track({"d0": "ejected"})

    release.track({})

    assert release.snapshot() == {}
    assert release.due() == []


def test_an_engine_that_left_the_fleet_keeps_its_remaining_rounds(release, clock):
    release.track({"d0": "ejected"})
    release.due()

    release.forget("d0")
    release.track({})
    clock.advance(10.0)

    assert release.departed() == ["d0"]
    assert release.due() == ["d0"]
    release.track({})
    assert release.departed() == []


def test_released_engines_name_ejected_and_held_engines(router):
    router.scheduler.eject("d1", "liveness")
    router.lifecycle.begin(["d0"], wave=False, deadline_s=30.0)
    router.lifecycle.record_old_identity("d0", 1500.0)

    assert released_engines(router) == {"d1": "ejected", "d0": "drained"}


@pytest.mark.anyio
async def test_release_round_probes_consumer_through_producer_of_its_build(
    make_router, upgrade, monkeypatch
):
    pinned = [("p0", Role.PREFILL), ("p1", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE)]
    engines = [EngineSpec(iid, f"http://{iid}:8000", role, pin=True) for iid, role in pinned]
    router = make_router(engines=engines)
    router.builds.accept(upgrade, ["p0", "d1"])
    for iid in ("p0", "d1"):
        router.builds.record(iid, upgrade)
    router.sync_builds()
    probes: dict[str, str | None] = {}

    async def probe_inference(url, *, prefill_url=None, **options):
        probes[url] = prefill_url

    monkeypatch.setattr(router.engines, "probe_inference", probe_inference)

    await release_round(router, ["d9"])

    assert probes == {"http://d0:8000": "http://p1:8000", "http://d1:8000": "http://p0:8000"}
