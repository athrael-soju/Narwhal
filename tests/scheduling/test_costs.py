"""Tests for prefill time predictions, placement costs and phase loads."""

from __future__ import annotations

import pytest

from narwhal.scheduling.control import SLO
from narwhal.scheduling.health import DriftTracker
from narwhal.scheduling.prefill import (
    batched_prefill_seconds,
    prefill_seconds,
    resident_prefill_seconds,
)
from narwhal.types import Instance


@pytest.mark.parametrize(
    ("cached", "seconds"),
    [
        pytest.param({}, 1.01, id="cold"),
        pytest.param({"e0": 900}, 0.11, id="warm"),
        pytest.param({"other": 900}, 1.01, id="cached-elsewhere"),
        pytest.param({"e0": 20_000}, 1.01, id="prefix-past-the-warm-domain"),
    ],
)
def test_prefill_seconds_prices_a_cached_prefix_inside_the_warm_fit(
    make_profile, request_for, cached, seconds
):
    profile = make_profile("e0", warm=True)

    price = prefill_seconds(profile, request_for("r", 1000, cached_tokens=cached))

    assert price == pytest.approx(seconds)


@pytest.mark.parametrize(
    ("fields", "cached", "seconds"),
    [pytest.param({}, 0, 1.0, id="cold"), pytest.param({"warm": True}, 900, 0.1, id="warm")],
)
def test_batched_prefill_leaves_out_the_per_batch_constant(make_profile, fields, cached, seconds):
    profile = make_profile("e0", **fields)

    assert batched_prefill_seconds(profile, 1000, cached) == pytest.approx(seconds)


def test_resident_prefill_sums_the_engines_prefill_legs(make_profile, request_for):
    inst = Instance("e0", "http://e0:8000")
    inst.prefill = {"a": request_for("a", 100), "b": request_for("b", 200)}

    assert resident_prefill_seconds(make_profile("e0"), inst) == pytest.approx(0.32)


def test_a_prefill_cost_ranks_resident_decode_tokens_before_seconds(build, request_for):
    scheduler = build("PD")
    d1 = scheduler.monitor.instances["d1"]
    scheduler.monitor.dispatched("d1", request_for("r0", 500, "decode"))
    scheduler.monitor.dispatched("d1", request_for("r1", 100))

    assert scheduler.cost(request_for("r2", 100), d1) == (500.0, pytest.approx(0.22))


def test_a_cold_prefill_cost_ignores_cache_evidence(build, request_for, store, make_profile):
    scheduler = build("P")
    store.put(make_profile("p0", warm=True))
    request = request_for("r", 1000, cached_tokens={"p0": 900})
    p0 = scheduler.monitor.instances["p0"]

    assert scheduler.cost(request, p0)[1] == pytest.approx(0.11)
    assert scheduler.cost(request, p0, warm=False)[1] == pytest.approx(1.01)


def test_the_probation_penalty_adds_seconds_to_prefill_and_tokens_to_decode(
    build, clock, request_for
):
    scheduler = build("PD", slo=SLO(ttft_s=1.0, tpot_s=0.125), health=DriftTracker(clock=clock))
    p0, d1 = scheduler.monitor.instances["p0"], scheduler.monitor.instances["d1"]
    prefill, decode = request_for("r", 100), request_for("r", 100, "decode")

    prefill_gap = scheduler.cost(prefill, p0, probation={"p0"})[1] - scheduler.cost(prefill, p0)[1]
    decode_gap = scheduler.cost(decode, d1, probation={"d1"})[1] - scheduler.cost(decode, d1)[1]

    assert (prefill_gap, decode_gap) == (pytest.approx(1.5), pytest.approx(12.0))


def test_a_cost_on_an_engine_without_a_profile_names_the_engine(build, request_for):
    scheduler = build("PD", unprofiled=("d1",))

    with pytest.raises(KeyError, match="d1"):
        scheduler.cost(request_for("r"), scheduler.monitor.instances["d1"])


@pytest.mark.parametrize(
    ("phase", "price", "margin", "meets"),
    [
        ("prefill", 1.0, 0.0, True),
        ("prefill", 1.1, 0.0, False),
        ("prefill", 1.1, 0.2, True),
        ("decode", 0.0, 0.0, True),
        ("decode", 0.5, 0.5, False),
    ],
)
def test_meets_slo_compares_the_price_with_its_phase_budget(
    build, request_for, phase, price, margin, meets
):
    scheduler = build("PD")

    assert scheduler.meets_slo(request_for("r", phase=phase), (0.0, price), ttft_margin=margin) is (
        meets
    )


def test_decode_share_is_the_held_part_of_the_slo_headroom(build, request_for):
    scheduler = build("PD")
    d1 = scheduler.monitor.instances["d1"]
    scheduler.monitor.dispatched("d1", request_for("r0", 10_000, "decode"))

    assert scheduler.decode_share(request_for("r1", 10_000, "decode"), d1) == pytest.approx(0.5)


def test_decode_share_is_infinite_without_headroom(build, request_for):
    scheduler = build("PD", slo=SLO(ttft_s=1.0, tpot_s=0.005))

    share = scheduler.decode_share(
        request_for("r", phase="decode"), scheduler.monitor.instances["d1"]
    )

    assert share == float("inf")


@pytest.fixture
def decoding(build, clock, request_for):
    """Stream one decode request on d1 with the given token gaps."""
    scheduler = build("PD")
    monitor = scheduler.monitor

    def run(gaps: list[float], rid: str = "r1"):
        monitor.dispatched("d1", request_for(rid, 100, "decode"))
        monitor.first_token("p0", rid)
        for gap in gaps:
            clock.advance(gap)
            monitor.output_token("d1", rid)
        return scheduler

    return run


def test_decode_load_scales_the_gap_above_the_idle_floor_to_the_tpot_target(decoding):
    scheduler = decoding([0.25, 0.03, 0.03])
    scheduler.monitor.roll_interval()

    assert scheduler.decode_load(scheduler.monitor.instances["d1"]) == pytest.approx(0.5)


def test_decode_load_counts_a_stalled_stream(decoding, clock):
    scheduler = decoding([0.25, 0.03])
    scheduler.monitor.roll_interval()
    clock.advance(0.09)

    assert scheduler.decode_load(scheduler.monitor.instances["d1"]) == pytest.approx(2.0)


def test_decode_load_is_zero_without_residents(build):
    scheduler = build("PD")

    assert scheduler.decode_load(scheduler.monitor.instances["d1"]) == 0.0


def test_decode_load_is_the_plain_ratio_when_the_idle_floor_misses_the_target(
    build, request_for, clock
):
    scheduler = build("PD", slo=SLO(ttft_s=1.0, tpot_s=0.005))
    monitor = scheduler.monitor
    monitor.dispatched("d1", request_for("r1", phase="decode"))
    monitor.first_token("p0", "r1")
    monitor.output_token("d1", "r1")
    clock.advance(0.01)
    monitor.output_token("d1", "r1")
    monitor.roll_interval()

    assert scheduler.decode_load(monitor.instances["d1"]) == pytest.approx(2.0)


def test_prefill_load_is_the_larger_of_resident_and_interval_price_over_ttft(
    build, request_for, clock
):
    scheduler = build("PPD", unprofiled=("p1",))
    monitor = scheduler.monitor
    monitor.dispatched("p0", request_for("r1", 490))
    clock.advance(1.0)
    monitor.roll_interval()
    monitor.first_token("p0", "r1")

    assert scheduler.prefill_load(monitor.instances["p0"]) == pytest.approx(0.5)
    assert scheduler.prefill_load(monitor.instances["p1"]) == 0.0


def test_pool_load_averages_the_engines_doing_a_phase(build, request_for):
    scheduler = build("PPD")
    scheduler.monitor.dispatched("p0", request_for("r1", 990))

    assert scheduler.pool_load(scheduler.monitor.instances["p0"].role) == pytest.approx(0.5)
