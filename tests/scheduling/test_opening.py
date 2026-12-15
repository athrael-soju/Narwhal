"""Tests for the opening split that the router starts a fleet at."""

from __future__ import annotations

import pytest

from narwhal.scheduling.opening import open_split, opening_target, profiled_prefill
from narwhal.types import Role


def on_hosts(scheduler, *hosts):
    """Place each engine, in order, on the named host."""
    for inst, host in zip(scheduler.monitor.instances.values(), hosts, strict=True):
        inst.url = f"http://{host}:{8000 + int(inst.iid[1:])}"
    return scheduler


def prefill_hosts(scheduler):
    return sorted(
        inst.url.split(":")[1].strip("/")
        for inst in scheduler.monitor.instances.values()
        if inst.role is Role.PREFILL
    )


def test_profiles_with_slower_decode_open_with_more_decode_engines(make_profile):
    fast = [make_profile(f"e{n}") for n in range(8)]
    slow = [make_profile(f"e{n}", tpot_slope=4e-6) for n in range(8)]

    faster = profiled_prefill(fast, 0.05, low=1, high=7)
    slower = profiled_prefill(slow, 0.05, low=1, high=7)

    assert faster is not None
    assert slower is not None
    assert slower < faster


def test_profiles_keep_the_opening_within_its_bounds(make_profile):
    profiles = [make_profile(f"e{n}") for n in range(8)]

    assert profiled_prefill(profiles, 0.05, low=1, high=2) == 2
    assert profiled_prefill(profiles, 0.05, low=7, high=7) == 7


def test_profiles_that_miss_the_reference_request_keep_the_roles(make_profile):
    profiles = [make_profile(f"e{n}", prefill_max_tokens=512) for n in range(4)]

    assert profiled_prefill(profiles, 0.05, low=1, high=3) is None


def test_a_configured_opening_wins_within_the_role_minimums(build):
    scheduler = on_hosts(build("PDDDD"), *["h"] * 5)

    assert opening_target(scheduler, 3) == (3, "configured")
    assert opening_target(scheduler, 9) == (4, "configured")


def test_an_opening_from_the_profiles_names_its_source(build):
    scheduler = on_hosts(build("PDDDDDDD"), *["h"] * 8)

    prefill, source = opening_target(scheduler, 0)

    assert source == "profiles"
    assert 1 <= prefill <= 7


@pytest.mark.parametrize(
    ("roles", "fields"),
    [
        pytest.param("P", {}, id="one-engine"),
        pytest.param(
            "PDDD",
            {
                "colocated_group": "gpu0",
                "colocated_target_role": "decode",
                "colocated_prefill_engines": 1,
                "colocated_decode_engines": 3,
                "colocated_prefill_rps": 1.0,
                "colocated_decode_rps": 1.0,
            },
            id="shared-device",
        ),
    ],
)
def test_fleets_the_opening_cannot_price_keep_their_roles(build, roles, fields):
    scheduler = on_hosts(build(roles, profile_fields=fields), *["h"] * len(roles))

    assert opening_target(scheduler, 0) is None


def test_two_hosts_open_with_prefill_on_both(build):
    scheduler = on_hosts(build("PDDDDDDD"), "a", "a", "a", "a", "b", "b", "b", "b")

    prefill, _ = opening_target(scheduler, 1)
    reached = open_split(scheduler, prefill)

    assert (prefill, reached) == (2, 2)
    assert prefill_hosts(scheduler) == ["a", "b"]


def test_opening_spreads_prefill_across_hosts(build):
    scheduler = on_hosts(build("PDDDDDDD"), "a", "a", "a", "a", "b", "b", "b", "b")

    assert open_split(scheduler, 4) == 4
    assert prefill_hosts(scheduler) == ["a", "a", "b", "b"]
    assert [flip.by for flip in scheduler.roles.flips] == ["opening"] * 3


def test_opening_below_the_current_split_moves_engines_to_decode(build):
    scheduler = on_hosts(build("PPPPPDDD"), *["h"] * 8)

    assert open_split(scheduler, 3) == 3
    assert {flip.to for flip in scheduler.roles.flips} == {Role.DECODE}


def test_opening_stops_where_the_role_guards_refuse(build):
    scheduler = on_hosts(build("PDDD", advisory=True), *["h"] * 4)

    assert open_split(scheduler, 3) == 1
    assert scheduler.roles.flips == []
