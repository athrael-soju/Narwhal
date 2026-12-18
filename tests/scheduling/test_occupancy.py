"""Tests for decode occupancy projection, slot wait headroom and decode admission checks."""

from __future__ import annotations

import math

import pytest

from narwhal.scheduling.scheduler.occupancy import (
    SlotRefusals,
    SlotWaitHeadroom,
    decode_admits,
    decode_check,
    decode_occupancy,
    decode_refusal,
    decode_span,
    peak_holds,
    remaining_output,
)


@pytest.mark.parametrize(
    ("estimate", "fields", "left"),
    [
        pytest.param(50, {"output_len": 10}, 40, id="estimate-ahead"),
        pytest.param(5, {"output_len": 10, "wanted_len": 30}, 20, id="requested-cap"),
        pytest.param(5, {"output_len": 40, "wanted_len": 30}, 0, id="past-the-cap"),
        pytest.param(0, {"output_len": 10}, None, id="unknown"),
    ],
)
def test_remaining_output_uses_the_estimate_then_the_requested_cap(
    request_for, estimate, fields, left
):
    assert remaining_output(request_for("r", **fields), lambda r: estimate) == left


def test_decode_span_holds_the_prompt_and_output_until_the_last_token(request_for):
    request = request_for("r", 100, output_len=10, wanted_len=30)

    assert decode_span(request, 5.0, 0.5, lambda r: 0) == (5.0, 15.0, 130)
    assert decode_span(request_for("r", 100), 5.0, 0.5, lambda r: 0) == (5.0, math.inf, 100)


def test_peak_holds_counts_overlapping_holds_inside_the_span():
    spans = [(0.0, 10.0, 100), (5.0, 15.0, 200), (10.0, 20.0, 400), (30.0, 40.0, 800)]

    assert peak_holds(spans, 2.0, 25.0) == (2, 600.0)
    assert peak_holds(spans, 2.0, 25.0, held=1, held_kv=50.0) == (3, 650.0)


def test_slot_wait_headroom_is_zero_until_enough_samples(clock):
    headroom = SlotWaitHeadroom(clock, quantile=0.5, min_samples=3)
    headroom.note(1.0)
    headroom.note(2.0)

    assert headroom.seconds() == 0.0
    headroom.note(3.0)
    assert headroom.seconds() == 2.0
    assert headroom.seconds(limit_s=1.5) == 1.5


def test_slot_wait_headroom_forgets_samples_past_its_window(clock):
    headroom = SlotWaitHeadroom(clock, quantile=0.5, window_s=10.0, min_samples=1)
    headroom.note(5.0)
    clock.advance(6.0)
    headroom.note(-1.0)

    assert headroom.seconds() == 5.0
    clock.advance(6.0)
    assert headroom.seconds() == 0.0


def test_slot_refusals_report_recent_refusals_as_decode_legs(clock, request_for):
    refusals = SlotRefusals(clock, retained_s=10.0)
    refusals.note(request_for("r0", output_len=4))
    clock.advance(11.0)
    refusals.note(request_for("r1"))
    clock.advance(1.0)
    refusals.note(request_for("r2"))

    assert [(r.rid, r.phase.value, r.output_len) for r in refusals.since(5.0)] == [
        ("r1", "decode", 0),
        ("r2", "decode", 0),
    ]
    assert [r.rid for r in refusals.since(0.5)] == ["r2"]
    assert refusals.latest_at() == 1012.0


def test_slot_refusals_busiest_returns_the_step_with_the_most_refusals(clock, request_for):
    refusals = SlotRefusals(clock)
    assert refusals.latest_at() is None
    refusals.note(request_for("r0"))
    clock.advance(5.0)
    refusals.note(request_for("r1"))
    refusals.note(request_for("r2"))

    assert [r.rid for r in refusals.busiest(2.0, 10.0)] == ["r1", "r2"]
    assert refusals.busiest(0.0, 10.0) == []


def test_decode_occupancy_needs_live_decode_engines_with_request_limits(build):
    assert decode_occupancy(build("P"), 100) is None
    assert decode_occupancy(build("PD", unprofiled=("d1",)), 100) is None


def test_decode_occupancy_projects_residents_and_queued_handoffs(build, request_for, clock):
    scheduler = build("PD", profile_fields={"tpot_slope": 0.0, "tpot_intercept": 0.01})
    monitor = scheduler.monitor
    monitor.dispatched("d1", request_for("r0", 100, "decode", wanted_len=100))
    monitor.dispatched("p0", request_for("r1", 990, arrived_at=999.5, wanted_len=50))
    monitor.waiting["r2"] = request_for("r2", 100, "decode", wanted_len=10)

    occupancy = decode_occupancy(scheduler, 100)

    assert (occupancy.slots, occupancy.tokens) == (64, 100_000.0)
    assert occupancy.step == pytest.approx(0.01)
    assert occupancy.residents == (pytest.approx((0.0, 1.0, 200)),)
    assert occupancy.queued == (
        pytest.approx((0.0, 0.1, 110)),
        pytest.approx((1.0, 1.5, 1040)),
    )
    assert occupancy.deadlines == (1.0, 0.5)
    assert occupancy.ends == {("d1", "r0"): pytest.approx(1.0)}


def test_decode_occupancy_counts_one_build(build, request_for):
    scheduler = build("PPDD", profile_fields={"tpot_slope": 0.0, "tpot_intercept": 0.01})
    scheduler.builds = {"p0": "current", "p1": "next", "d2": "current", "d3": "next"}
    scheduler.monitor.dispatched("d2", request_for("r0", 100, "decode", wanted_len=100))
    scheduler.monitor.dispatched("p0", request_for("r1", 990, wanted_len=50))
    scheduler.monitor.waiting["w0"] = request_for("w0", 100, "decode", prefill_instance="p1")

    current = decode_occupancy(scheduler, 100, build="current")
    upcoming = decode_occupancy(scheduler, 100, build="next")

    assert (current.slots, len(current.residents), len(current.queued)) == (64, 1, 1)
    assert (upcoming.slots, upcoming.residents, len(upcoming.queued)) == (64, (), 1)


def test_decode_occupancy_leaves_out_excluded_engines(build, request_for):
    scheduler = build("PDD", unprofiled=("d2",))
    scheduler.monitor.dispatched("d2", request_for("r0", 100, "decode", wanted_len=100))

    occupancy = decode_occupancy(scheduler, 100, exclude={"d2"})

    assert [inst.iid for inst in occupancy.engines] == ["d1"]
    assert (occupancy.slots, occupancy.residents) == (64, ())


def test_decode_occupancy_skips_single_leg_prefill(build, request_for):
    scheduler = build("PD", profile_fields={"tpot_slope": 0.0, "tpot_intercept": 0.01})
    scheduler.monitor.dispatched("p0", request_for("r1", 990, wanted_len=1, single_leg=True))

    assert decode_occupancy(scheduler, 100).queued == ()


def test_occupancy_schedule_starts_holds_as_slots_free(build, request_for):
    scheduler = build("PD", profile_fields={"tpot_slope": 0.0, "tpot_intercept": 0.01})
    monitor = scheduler.monitor
    monitor.dispatched("d1", request_for("r0", 100, "decode", wanted_len=100))
    monitor.waiting["r1"] = request_for("r1", 100, "decode", wanted_len=10)
    occupancy = decode_occupancy(scheduler, 100)

    started, joined = occupancy.schedule(1, ((0.5, 0.7, 50),))

    assert started == (pytest.approx((1.0, 1.1, 110)),)
    assert joined == (pytest.approx((1.1, 1.3, 50)),)
    assert occupancy.schedule(0)[0] == ((math.inf, math.inf, 110),)


def test_a_seat_limit_queues_legs_inside_the_engine(build, request_for):
    scheduler = build("PD", profile_fields={"tpot_slope": 0.0, "tpot_intercept": 0.01})
    monitor = scheduler.monitor
    monitor.sequence_limit = lambda iid: 1
    monitor.dispatched("d1", request_for("r0", 100, "decode", wanted_len=100))
    monitor.dispatched("d1", request_for("r1", 100, "decode", wanted_len=10))
    monitor.dispatched("p0", request_for("r1", 100, wanted_len=10))

    occupancy = decode_occupancy(scheduler, 100, seats={"d1": 2})

    assert occupancy.slots == 2
    assert occupancy.ends == {("d1", "r0"): pytest.approx(1.0), ("d1", "r1"): pytest.approx(1.21)}
    assert occupancy.queued == (pytest.approx((0.0, 0.21, 110)),)


@pytest.mark.parametrize(("queue_unattested", "queued"), [(False, 0), (True, 1)])
def test_legs_past_an_unattested_limit_queue_only_on_request(
    build, request_for, queue_unattested, queued
):
    scheduler = build("PD", profile_fields={"decode_max_requests": 1})
    for rid in ("r0", "r1"):
        scheduler.monitor.dispatched("d1", request_for(rid, 100, "decode", wanted_len=10))

    occupancy = decode_occupancy(scheduler, 100, queue_unattested=queue_unattested)

    assert len(occupancy.queued) == queued


def test_decode_check_admits_a_request_on_an_idle_fleet(build, request_for):
    scheduler = build("PD")
    request = request_for("r", 100, wanted_len=10)

    assert decode_check(scheduler, request).refusal is None
    assert decode_admits(scheduler, request) is True
    assert decode_refusal(build("P"), request) is None


@pytest.fixture
def busy(build, request_for):
    """Builder for schedulers whose decode engine holds the given resident legs."""

    def make(*residents: tuple[int, int], **profile_fields):
        scheduler = build("PD", profile_fields=profile_fields)
        for n, (input_len, wanted_len) in enumerate(residents):
            leg = request_for(f"r{n}", input_len, "decode", wanted_len=wanted_len)
            scheduler.monitor.dispatched("d1", leg)
        return scheduler

    return make


def test_decode_check_refuses_a_slot_wait_past_the_ttft_budget(busy, request_for):
    scheduler = busy((100, 1000), decode_max_requests=1)

    check = decode_check(scheduler, request_for("r", 100, wanted_len=10), ready_s=0.2)

    assert check.refusal == "slot_wait"
    assert check.slot_wait_s == pytest.approx(9.9)


def test_slot_headroom_and_margin_widen_or_narrow_the_slot_wait_budget(busy, request_for):
    scheduler = busy((100, 50), decode_max_requests=1)
    request = request_for("r", 100, wanted_len=10)

    assert decode_refusal(scheduler, request, ready_s=0.2) is None
    assert decode_refusal(scheduler, request, ready_s=0.2, slot_headroom_s=0.5) == "slot_wait"
    assert decode_refusal(scheduler, request, ready_s=0.2, ttft_s=0.1, slot_headroom_s=0.5) is None


def test_decode_check_refuses_work_past_the_kv_capacity(busy, request_for):
    scheduler = busy((600, 100), kv_capacity_tokens=1000, decode_max_kv_tokens=1000)

    check = decode_check(scheduler, request_for("r", 600, wanted_len=100))

    assert check.refusal == "kv_capacity"


def test_decode_check_refuses_a_request_that_misses_tpot_beside_the_residents(busy, request_for):
    scheduler = busy((39_000, 1000))

    assert decode_refusal(scheduler, request_for("r", 2000, wanted_len=10)) == "tpot"


def test_decode_check_admits_a_request_that_fits_once_residents_finish(busy, request_for):
    scheduler = busy((39_000, 1), (100, 1000), decode_max_requests=2)

    assert decode_refusal(scheduler, request_for("r", 2000, wanted_len=10)) is None


def test_decode_check_passes_a_request_no_engine_could_serve_alone(busy, request_for):
    scheduler = busy((100, 10))

    assert decode_refusal(scheduler, request_for("r", 60_000, wanted_len=10)) is None


def test_queued_handoffs_finish_prefill_before_a_request_placed_behind_them(build, request_for):
    # Prefill takes 1 ms per token plus a constant of 100 ms; a decode step takes 10 ms.
    scheduler = build(
        "PD",
        profile_fields={
            "ttft_c": 0.1,
            "tpot_slope": 0.0,
            "tpot_intercept": 0.01,
            "decode_max_requests": 1,
        },
    )
    scheduler.monitor.dispatched("d1", request_for("r", 50, "decode", wanted_len=10))
    for n in range(5):
        scheduler.monitor.dispatched("p0", request_for(f"q{n}", 50, wanted_len=10))
    request = request_for("new", 50, wanted_len=10)
    ready_s = scheduler.prefill_ready_s(request, scheduler.monitor.instances["p0"])

    occupancy = decode_occupancy(scheduler, 50)
    started, ((start, _, _),) = occupancy.schedule(1, ((ready_s, ready_s + 0.1, 60),))

    assert ready_s == pytest.approx(0.5)
    handoffs = [first for first, _, _ in occupancy.queued]
    assert handoffs == pytest.approx([0.15, 0.2, 0.25, 0.3, 0.35])
    assert start == pytest.approx(max(end for _, end, _ in started))


def test_queued_handoffs_follow_the_order_prefills_reach_the_engine(build, request_for):
    # Prefill takes 1 ms per token plus a constant of 100 ms.
    scheduler = build("PD", profile_fields={"ttft_c": 0.1})
    scheduler.monitor.dispatched("p0", request_for("held", 300, wanted_len=10))
    scheduler.monitor.dispatched("p0", request_for("sent", 50, wanted_len=10))
    scheduler.monitor.prefill_sent("p0", "sent")

    occupancy = decode_occupancy(scheduler, 50)

    assert [(first, kv) for first, _, kv in occupancy.queued] == [
        (pytest.approx(0.15), 60),
        (pytest.approx(0.45), 310),
    ]
