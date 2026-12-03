"""Test the peer release rounds after an engine leaves placement."""

from __future__ import annotations

import pytest

from narwhal.engines.fabric import FabricLifecycle
from narwhal.runtime.release import PeerRelease, released_engines


class Fabric(FabricLifecycle):
    """Fabric with release rounds at 0 s and 10 s, retried after 5 s."""

    release_after_s = (0.0, 10.0)
    release_retry_s = 5.0


@pytest.fixture
def release(clock) -> PeerRelease:
    """Build a peer release schedule on the manual clock."""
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
