"""Tests for the opening split that the router starts a fleet at."""

from __future__ import annotations

from urllib.parse import urlsplit

import pytest

from narwhal.scheduling.opening import (
    open_split,
    opening_target,
    profiled_prefill,
    reference_prompts,
)
from narwhal.types import Role

# Prefill of a 1,024-token prompt takes 0.31 s, so four of eight engines prefill.
FAST_PREFILL = {"ttft_b": 0.0003}

SHARED_DEVICE = {
    "colocated_group": "gpu0",
    "colocated_target_role": "decode",
    "colocated_prefill_engines": 1,
    "colocated_decode_engines": 3,
    "colocated_prefill_rps": 1.0,
    "colocated_decode_rps": 1.0,
}


def test_slower_decode_opens_more_decode_engines(make_profile):
    fast = [make_profile(f"e{n}", **FAST_PREFILL) for n in range(8)]
    slow = [make_profile(f"e{n}", **FAST_PREFILL, tpot_slope=4e-6) for n in range(8)]

    assert profiled_prefill(fast, 0.05, low=1, high=7) == 4
    assert profiled_prefill(slow, 0.05, low=1, high=7) == 2


def test_batch_constant_leaves_the_opening(make_profile):
    profiles = [make_profile(f"e{n}", **FAST_PREFILL, ttft_c=1.0) for n in range(8)]

    assert profiled_prefill(profiles, 0.05, low=1, high=7) == 4


def test_queue_time_opens_more_prefill_engines(make_profile):
    profiles = [
        make_profile(f"e{n}", **FAST_PREFILL, ttft_queue_b=0.0003, ttft_queue_c=0.0)
        for n in range(8)
    ]

    assert profiled_prefill(profiles, 0.05, low=1, high=7) == 5


def test_opening_stays_within_bounds(make_profile):
    profiles = [make_profile(f"e{n}", **FAST_PREFILL) for n in range(8)]

    assert profiled_prefill(profiles, 0.05, low=1, high=2) == 2
    assert profiled_prefill(profiles, 0.05, low=6, high=7) == 6


def test_uncovered_reference_keeps_roles(make_profile):
    profiles = [make_profile(f"e{n}", prefill_max_tokens=512) for n in range(4)]

    assert profiled_prefill(profiles, 0.05, low=1, high=3) is None


# Prefill of a 1,024-token prompt takes 0.05 s and decode slows little with context.
LIGHT_DECODE = {"ttft_b": 0.00005, "tpot_slope": 1e-7}


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        (LIGHT_DECODE, 3),
        (LIGHT_DECODE | {"prefill_min_tokens": 1024, "prefill_max_tokens": 4096}, 4),
        (FAST_PREFILL, 4),
        (FAST_PREFILL | {"prefill_min_tokens": 256, "prefill_max_tokens": 1024}, 3),
    ],
    ids=["reference", "longer-prompts", "fast-reference", "shorter-prompts"],
)
def test_measured_prompt_range_sets_opening(make_profile, fields, expected):
    profiles = [make_profile(f"e{n}", **fields) for n in range(8)]

    assert profiled_prefill(profiles, 0.05, low=1, high=7) == expected


def test_opening_falls_least_short_across_prompts(make_profile):
    # The best split is 3 / 5 at 256 tokens and 5 / 3 at 1,024 and 4,096 tokens.
    profiles = [
        make_profile(
            f"e{n}",
            **LIGHT_DECODE | {"ttft_b": 0.0001},
            prefill_min_tokens=256,
            prefill_max_tokens=4096,
        )
        for n in range(8)
    ]

    assert profiled_prefill(profiles, 0.05, low=1, high=7) == 4


def test_reference_prompts_span_shared_measured_range(make_profile):
    profiles = [
        make_profile("e0", prefill_min_tokens=512, prefill_max_tokens=8192),
        make_profile("e1", prefill_min_tokens=1024, prefill_max_tokens=4096),
    ]

    assert reference_prompts(profiles) == (1024, 2048, 4096)


def test_unmeasured_range_prices_the_reference_prompt(make_profile):
    profiles = [
        make_profile("e0", prefill_min_tokens=512, prefill_max_tokens=8192),
        make_profile("e1"),
    ]

    assert reference_prompts(profiles) == (1024,)


def test_disjoint_measured_ranges_keep_roles(make_profile):
    profiles = [
        make_profile(f"e{n}", prefill_min_tokens=low, prefill_max_tokens=low * 2)
        for n, low in enumerate((1024, 1024, 4096, 4096))
    ]

    assert reference_prompts(profiles) is None
    assert profiled_prefill(profiles, 0.05, low=1, high=3) is None


@pytest.mark.parametrize(
    ("roles", "kwargs", "configured", "expected"),
    [
        ("PDDDD", {}, 3, 3),
        ("PDDDD", {}, 9, 4),
        ("PDDDDD", {"min_decode": 3}, 5, 3),
        ("PPDDD", {}, 1, 2),
    ],
    ids=["within", "above-engines", "min-decode", "only-adds-prefill"],
)
def test_configured_opening_within_bounds(build, roles, kwargs, configured, expected):
    scheduler = build(roles, **kwargs)

    assert opening_target(scheduler, configured) == (expected, "configured")


def test_unavailable_prefill_keeps_configured_roles(build):
    scheduler = build("PPDDDDDD")
    scheduler.availability.eject("p1", "test")

    assert opening_target(scheduler, 2) == (2, "configured")
    assert open_split(scheduler, 2) == 2
    assert scheduler.roles.flips == []


def test_configured_opening_needs_no_profiles(build):
    scheduler = build("PDDD", unprofiled=("p0", "d1", "d2", "d3"))

    assert opening_target(scheduler, 2) == (2, "configured")
    assert opening_target(scheduler, 0) is None


def test_one_unprofiled_engine_keeps_roles(build):
    scheduler = build("PDDDDDDD", profile_fields=FAST_PREFILL, unprofiled=("d3",), min_decode=2)

    assert opening_target(scheduler, 0) is None


def test_profiled_opening_names_its_source(build):
    scheduler = build("PDDDDDDD", profile_fields=FAST_PREFILL)

    assert opening_target(scheduler, 0) == (4, "profiles")


@pytest.mark.parametrize("out", [("d1", "d2", "d3"), ("p0",)], ids=["decode-out", "prefill-out"])
def test_opening_prices_every_engine(build, out):
    scheduler = build("PDDDDDDD", profile_fields=FAST_PREFILL)
    for iid in out:
        scheduler.availability.eject(iid, "test")

    assert opening_target(scheduler, 0) == (4, "profiles")
    assert open_split(scheduler, 4) == 4
    assert not set(out) & {flip.iid for flip in scheduler.roles.flips}


def test_one_engine_keeps_its_role(build):
    assert opening_target(build("P"), 1) is None


def test_shared_device_keeps_roles(build):
    scheduler = build("PDDD", profile_fields=SHARED_DEVICE)

    assert opening_target(scheduler, 0) is None
    assert opening_target(scheduler, 2) is None


def test_pinned_decode_engines_keep_roles(build):
    scheduler = build("PDDD", pinned={"d1", "d2", "d3"})

    assert opening_target(scheduler, 3) is None


def test_opening_moves_decode_engines_to_prefill(build):
    scheduler = build("PDDDDDDD")

    assert open_split(scheduler, 4) == 4
    assert [flip.by for flip in scheduler.roles.flips] == ["opening"] * 3
    assert {flip.to for flip in scheduler.roles.flips} == {Role.PREFILL}


@pytest.mark.parametrize(
    ("roles", "hosts", "split", "expected"),
    [
        ("PDDDDDDD", "aaaaaaaa", 4, ["a", "a", "a", "a"]),
        ("PDDDDDDD", "aaaabbbb", 2, ["a", "b"]),
        ("PDDDPDDD", "aaaabbbb", 4, ["a", "a", "b", "b"]),
    ],
    ids=["one-host", "one-prefill-host", "both-hosts"],
)
def test_opening_spreads_prefill_across_hosts(build, roles, hosts, split, expected):
    scheduler = build(roles)
    for n, inst in enumerate(scheduler.monitor.instances.values()):
        inst.url = f"http://{hosts[n]}:{8000 + n}"

    assert open_split(scheduler, split) == split
    hosts = sorted(urlsplit(i.url).hostname for i in scheduler.monitor.pool(Role.PREFILL))
    assert hosts == expected


def test_opening_counts_switching_engines(build):
    scheduler = build("PDDDDDDD")
    scheduler.on_flip = lambda inst, role: scheduler.availability.switching.add(inst.iid)

    assert open_split(scheduler, 4) == 4
    assert len(scheduler.monitor.pool(Role.PREFILL)) == 4


def test_opening_stops_at_pinned_engines(build):
    scheduler = build("PDDD", pinned={"d1", "d2", "d3"})

    assert open_split(scheduler, 3) == 1
    assert scheduler.roles.flips == []


def test_advisory_opening_records_first_move(build):
    scheduler = build("PDDD", advisory=True)

    assert open_split(scheduler, 3) == 1
    assert scheduler.roles.flips == []
    assert scheduler.roles.control_snapshot()["decisions"] == {"opening:advisory": 1}
