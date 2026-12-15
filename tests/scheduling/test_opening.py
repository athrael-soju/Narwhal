"""Tests for the opening split that the router starts a fleet at."""

from __future__ import annotations

from urllib.parse import urlsplit

import pytest

from narwhal.scheduling.opening import (
    open_fleet,
    open_split,
    opening_target,
    profiled_prefill,
    reference_prompts,
    resume_opening,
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


def test_longer_measured_prompts_open_more_prefill_engines(make_profile):
    reference = [make_profile(f"e{n}", **LIGHT_DECODE) for n in range(8)]
    measured = [
        make_profile(f"e{n}", **LIGHT_DECODE, prefill_min_tokens=1024, prefill_max_tokens=4096)
        for n in range(8)
    ]

    assert profiled_prefill(reference, 0.05, low=1, high=7) == 3
    assert profiled_prefill(measured, 0.05, low=1, high=7) == 4


def test_shorter_measured_prompts_open_fewer_prefill_engines(make_profile):
    profiles = [
        make_profile(f"e{n}", **FAST_PREFILL, prefill_min_tokens=256, prefill_max_tokens=1024)
        for n in range(8)
    ]

    assert profiled_prefill(profiles, 0.05, low=1, high=7) == 3


def test_reference_prompts_span_the_shared_measured_range(make_profile):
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


def test_configured_opening_within_minimums(build):
    scheduler = build("PDDDD", profile_fields=FAST_PREFILL)

    assert opening_target(scheduler, 3) == (3, "configured")
    assert opening_target(scheduler, 9) == (4, "configured")


def test_configured_opening_only_adds_prefill(build):
    scheduler = build("PPDDD")

    assert opening_target(scheduler, 1) == (2, "configured")


def test_unavailable_prefill_keeps_configured_roles(build):
    scheduler = build("PPDDDDDD")
    scheduler.availability.eject("p1", "test")

    assert opening_target(scheduler, 2) == (2, "configured")
    assert open_split(scheduler, 2) == 2
    assert scheduler.roles.flips == []


def test_configured_opening_keeps_min_decode(build):
    scheduler = build("PDDDDD", min_decode=3)

    assert opening_target(scheduler, 5) == (3, "configured")


def test_configured_opening_needs_no_profiles(build):
    scheduler = build("PDDD", unprofiled=("p0", "d1", "d2", "d3"))

    assert opening_target(scheduler, 2) == (2, "configured")
    assert opening_target(scheduler, 0) is None


def test_one_unprofiled_engine_keeps_roles(build):
    scheduler = build("PDDDDDDD", profile_fields=FAST_PREFILL, unprofiled=("d3",))

    assert opening_target(scheduler, 0) is None


def test_profiled_opening_names_its_source(build):
    scheduler = build("PDDDDDDD", profile_fields=FAST_PREFILL)

    assert opening_target(scheduler, 0) == (4, "profiles")


@pytest.mark.parametrize("out", [("d5", "d6", "d7"), ("p0",)], ids=["decode-out", "prefill-out"])
def test_opening_prices_every_engine(build, out):
    scheduler = build("PDDDDDDD", profile_fields=FAST_PREFILL)
    for iid in out:
        scheduler.availability.eject(iid, "test")

    assert opening_target(scheduler, 0) == (4, "profiles")
    assert open_split(scheduler, 4) == 4
    assert not set(out) & {flip.iid for flip in scheduler.roles.flips}


def test_unavailable_prefill_counts_toward_configured_split(build):
    scheduler = build("PDDD")
    scheduler.availability.eject("p0", "test")

    assert opening_target(scheduler, 3) == (3, "configured")
    assert open_split(scheduler, 3) == 3


def test_one_engine_keeps_its_role(build):
    assert opening_target(build("P"), 1) is None


@pytest.mark.parametrize("mix", [(1, 3), (2, 2)], ids=["measured-mix", "unmeasured-mix"])
def test_shared_device_keeps_roles(build, mix):
    scheduler = build("PDDD", profile_fields=SHARED_DEVICE)
    scheduler.profiles.bind_role_mix(
        dict.fromkeys(scheduler.monitor.instances, "gpu0"),
        lambda group: mix,
        lambda iid: scheduler.monitor.instances[iid].role,
    )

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


def test_opening_spreads_prefill_across_hosts(build):
    scheduler = build("PDDDPDDD")
    for n, inst in enumerate(scheduler.monitor.instances.values()):
        inst.url = f"http://{'ab'[n // 4]}:{8000 + n}"

    assert open_split(scheduler, 4) == 4
    hosts = sorted(urlsplit(i.url).hostname for i in scheduler.monitor.pool(Role.PREFILL))
    assert hosts == ["a", "a", "b", "b"]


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


def test_short_opening_resumes_when_engines_return(build):
    scheduler = build("PDDDDDDD")
    for iid in ("d1", "d2", "d3", "d4", "d5"):
        scheduler.availability.eject(iid, "test")

    open_fleet(scheduler, 4)
    assert len(scheduler.monitor.pool(Role.PREFILL)) == 2
    resume_opening(scheduler)
    assert len(scheduler.monitor.pool(Role.PREFILL)) == 2

    for iid in ("d1", "d2", "d3", "d4", "d5"):
        scheduler.availability.record_answer(iid, "health")
    resume_opening(scheduler)

    assert len(scheduler.monitor.pool(Role.PREFILL)) == 4
    assert scheduler.opening_short == 0


def test_role_change_ends_short_opening(build):
    scheduler = build("PDDDDDDD")
    for iid in ("d1", "d2", "d3", "d4", "d5"):
        scheduler.availability.eject(iid, "test")
    open_fleet(scheduler, 4)
    for iid in ("d1", "d2", "d3", "d4", "d5"):
        scheduler.availability.record_answer(iid, "health")

    assert scheduler.roles.flip(Role.PREFILL, "reactive", bypass_dwell=True) is not None
    resume_opening(scheduler)

    assert scheduler.opening_short == 0
    assert len(scheduler.monitor.pool(Role.PREFILL)) == 3


def test_advisory_opening_never_resumes(build):
    scheduler = build("PDDD", advisory=True)

    open_fleet(scheduler, 3)

    assert scheduler.opening_short == 0
