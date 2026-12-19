"""Tests for request residency, decode timing and the decode and prefill corrections."""

from __future__ import annotations

import random
from itertools import pairwise

import pytest

from narwhal.scheduling.monitor import InstanceMonitor
from narwhal.scheduling.prefill import prefill_seconds
from narwhal.types import Instance, Request, Role


@pytest.fixture
def monitor(clock, store, make_profile):
    """Monitor over p0, d1 and d2 with a constant 0.25 s profiled token interval."""
    monitor = InstanceMonitor(
        clock,
        store,
        decode_correction_min=0.5,
        decode_correction_max=1.6,
        decode_correction_alpha=0.5,
        decode_correction_min_samples=2,
    )
    for iid, role in (("p0", Role.PREFILL), ("d1", Role.DECODE), ("d2", Role.DECODE)):
        monitor.add(Instance(iid, f"http://{iid}:8000", role))
        store.put(make_profile(iid, tpot_slope=0.0, tpot_intercept=0.25))
    return monitor


@pytest.fixture
def stream(monitor, clock, request_for):
    """Prefill a request on p0 and stream it on a decode engine with the given gaps."""

    def run(rid: str, gaps: list[float], on: str = "d1", input_len: int = 100):
        monitor.dispatched("p0", request_for(rid, input_len))
        monitor.first_token("p0", rid)
        leg = request_for(rid, input_len, "decode", prefill_instance="p0")
        monitor.dispatched(on, leg)
        for gap in gaps:
            clock.advance(gap)
            monitor.output_token(on, rid)
        return leg

    return run


def test_dispatched_prefill_is_resident_until_the_first_token(monitor, request_for):
    changes = []
    monitor.on_capacity_change = lambda: changes.append(1)
    request = request_for("r1")
    monitor.waiting["r1"] = request

    monitor.dispatched("p0", request)

    assert (list(monitor.instances["p0"].prefill), request.prefill_instance) == (["r1"], "p0")
    assert (monitor.waiting, monitor.requests_sent["p0"]) == ({}, 1)
    monitor.first_token("p0", "r1")
    assert monitor.instances["p0"].prefill == {}
    assert changes == [1]


def test_output_tokens_grow_the_leg_and_the_engines_decoding_set(monitor, stream):
    leg = stream("r1", [0.5, 0.5, 0.5])

    assert leg.output_len == 3
    assert monitor.decoding("d1") == (1, 103)
    assert monitor.instances["d1"].decode_tokens() == 103


def test_roll_interval_publishes_the_mean_gap_and_the_handoff_delay(monitor, stream):
    stream("r0", [0.1])
    stream("r1", [1.0, 0.25, 0.75])

    assert monitor.current_token_interval("d1") == 0.5
    assert monitor.mean_token_interval("d1") == 0.0
    monitor.roll_interval()
    assert (monitor.mean_token_interval("d1"), monitor.handoff_delay("d1")) == (0.5, 1.0)
    assert monitor.current_token_interval("d1") == 0.0


def test_a_new_engine_leaves_its_first_handoff_out_of_the_handoff_delay(monitor, stream):
    stream("r0", [5.0])
    stream("r1", [1.0])

    monitor.roll_interval()

    assert monitor.handoff_delay("d1") == 1.0


def test_handoffs_that_overlap_the_first_after_a_cold_start_are_left_out(
    monitor, clock, request_for
):
    for rid in ("r1", "r2"):
        monitor.dispatched("p0", request_for(rid, 100))
        monitor.first_token("p0", rid)
        monitor.dispatched("d1", request_for(rid, 100, "decode", prefill_instance="p0"))
    clock.advance(5.0)
    monitor.output_token("d1", "r1")
    clock.advance(0.1)
    monitor.output_token("d1", "r2")

    monitor.roll_interval()

    assert monitor.handoff_delay("d1") == 0.0


def test_cold_start_leaves_out_the_next_handoff_of_a_warm_engine(monitor, stream):
    stream("r0", [0.1])
    monitor.cold_start("d1")
    stream("r1", [4.0])
    stream("r2", [1.0])

    monitor.roll_interval()

    assert monitor.handoff_delay("d1") == 1.0


def test_a_quiet_interval_keeps_the_published_gap(monitor, stream):
    stream("r1", [0.5, 0.5])
    monitor.roll_interval()

    monitor.roll_interval()

    assert monitor.mean_token_interval("d1") == 0.5


def test_decode_correction_moves_toward_the_bounded_observed_ratio(monitor, stream):
    stream("r1", [0.5, 0.5, 0.5])

    monitor.roll_interval()

    assert monitor.decode_correction("d1") == pytest.approx(1.3)


def test_decode_correction_holds_without_enough_samples(monitor, stream):
    stream("r1", [0.5, 0.5])

    monitor.roll_interval()

    assert monitor.decode_correction("d1") == 1.0


def test_prefill_on_the_decode_engine_holds_the_correction(monitor, stream, request_for, clock):
    stream("r1", [0.5, 0.5])
    monitor.dispatched("d1", request_for("r2"))
    assert monitor.decode_profile_eligible("d1") is False
    clock.advance(0.5)
    monitor.output_token("d1", "r1")
    monitor.first_token("d1", "r2")
    clock.advance(0.5)
    monitor.output_token("d1", "r1")

    monitor.roll_interval()

    assert monitor.decode_correction("d1") == 1.0


def test_prefill_correction_moves_toward_the_served_to_priced_ratio(monitor, serve_prefill):
    serve_prefill(monitor, "p0", 1.3)

    monitor.roll_interval()

    assert monitor.prefill_correction("p0") == pytest.approx(1.06)


def test_prefill_correction_moves_only_after_the_minimum_legs(monitor, serve_prefill):
    serve_prefill(monitor, "p0", 1.3, legs=7)
    monitor.roll_interval()
    assert monitor.prefill_correction("p0") == 1.0

    serve_prefill(monitor, "p0", 1.3, legs=1)
    monitor.roll_interval()

    assert monitor.prefill_correction("p0") == pytest.approx(1.06)


@pytest.mark.parametrize(("ratio", "bound"), [(3.0, 2.0), (0.5, 1.0)], ids=["cap", "floor"])
def test_prefill_correction_stays_within_its_bounds(monitor, serve_prefill, ratio, bound):
    seen = []
    for _ in range(100):
        serve_prefill(monitor, "p0", ratio)
        monitor.roll_interval()
        seen.append(monitor.prefill_correction("p0"))

    assert 1.0 <= min(seen) <= max(seen) <= 2.0
    assert seen[-1] == pytest.approx(bound)


@pytest.mark.parametrize(
    ("case", "correction"),
    [
        ("alone", 1.06),
        ("queued", 1.0),
        ("joined", 1.0),
        ("decoding", 1.0),
        ("retried", 1.0),
        ("borrowed", 1.0),
    ],
)
def test_only_first_attempts_alone_on_their_engine_move_the_prefill_correction(
    monitor, request_for, case, correction
):
    profile = monitor.profiles.get("p0")
    for n in range(8):
        leg = request_for(f"r{n}", 1000, borrowed=case == "borrowed")
        other = request_for(f"o{n}", 1000, "decode" if case == "decoding" else "prefill")
        monitor.dispatched("p0", leg)
        if case in ("queued", "decoding"):
            monitor.dispatched("p0", other)
        if case == "queued":
            monitor.prefill_sent("p0", other.rid)
        monitor.prefill_sent("p0", leg.rid)
        if case == "joined":
            monitor.dispatched("p0", other)
            monitor.prefill_sent("p0", other.rid)
        served_s = 1.3 * prefill_seconds(profile, leg)
        monitor.prefill_served("p0", leg.rid, served_s, attempt=2 if case == "retried" else 1)
        monitor.first_token("p0", leg.rid)
        monitor.finished("p0", other.rid)

    monitor.roll_interval()

    assert monitor.prefill_correction("p0") == pytest.approx(correction)


@pytest.mark.parametrize(
    ("seats", "correction"), [(2, 1.06), (1, 1.0)], ids=["seated", "waited-for-a-seat"]
)
def test_a_prefill_whose_decode_leg_waited_for_a_seat_leaves_the_correction(
    monitor, request_for, seats, correction
):
    monitor.sequence_limit = lambda iid: seats if iid == "d1" else 0
    profile = monitor.profiles.get("p0")
    for n in range(8):
        leg = request_for(f"r{n}", 1000)
        monitor.dispatched("d1", request_for(f"o{n}", 1000, "decode"))
        monitor.dispatched("p0", leg)
        monitor.dispatched("d1", request_for(leg.rid, 1000, "decode"))
        monitor.prefill_sent("p0", leg.rid)
        monitor.prefill_served("p0", leg.rid, 1.3 * prefill_seconds(profile, leg), attempt=1)
        monitor.first_token("p0", leg.rid)
        monitor.finished("d1", f"o{n}")
        monitor.finished("d1", leg.rid)

    monitor.roll_interval()

    assert monitor.prefill_correction("p0") == pytest.approx(correction)


def test_decode_gaps_after_a_prefill_boundary_are_eligible_again(
    monitor, stream, request_for, clock
):
    stream("r1", [0.5])
    clock.advance(0.25)
    monitor.dispatched("d1", request_for("r2"))
    monitor.first_token("d1", "r2")
    monitor.roll_interval()
    assert monitor.decode_profile_eligible("d1") is False

    monitor.output_token("d1", "r1")
    monitor.roll_interval()

    assert monitor.decode_profile_eligible("d1") is True


def test_stalled_gap_is_the_longest_open_gap_of_a_running_stream(monitor, stream, clock):
    stream("r1", [0.5])
    stream("r2", [0.5])
    monitor.output_ended("r1")
    clock.advance(3.0)

    assert monitor.stalled_gap("d1") == 3.0
    monitor.output_ended("r2")
    assert monitor.stalled_gap("d1") == 0.0


def test_held_back_stream_is_timed_when_it_ends(monitor, stream, clock):
    stream("r0", [0.1])
    stream("r1", [])
    clock.advance(0.5)
    monitor.output_started("d1", "r1")
    monitor.finished("d1", "r0")
    clock.advance(3.0)

    assert monitor.stalled_gap("d1") == 0.0
    monitor.output_token("d1", "r1")
    monitor.output_counted("d1", "r1", 2)
    assert monitor.current_token_interval("d1") == 0.0
    clock.advance(1.0)
    monitor.output_ended("r1")
    monitor.output_counted("d1", "r1", 41)
    assert monitor.current_token_interval("d1") == 0.1
    monitor.roll_interval()
    assert monitor.handoff_delay("d1") == 0.5


def test_decode_elapsed_counts_from_the_first_token(monitor, stream, clock):
    stream("r1", [0.5])
    clock.advance(1.0)

    assert monitor.decode_elapsed("r1") == 1.5
    assert monitor.decode_elapsed("unknown") == 0.0


def test_pending_handoffs_count_legs_that_have_not_pulled_their_kv(monitor, stream, request_for):
    stream("r1", [0.5])
    stream("r2", [])
    monitor.waiting["r3"] = request_for("r3", phase="decode", prefill_instance="p0")

    assert monitor.pending_handoffs("p0") == 2
    assert monitor.pending_handoffs("d1") == 0


def test_finished_clears_a_requests_residency_and_tokens(monitor, stream):
    stream("r1", [0.5, 0.5])

    monitor.finished("d1", "r1")

    assert monitor.instances["d1"].decode == {}
    assert monitor.decoding("d1") == (0, 0)
    assert monitor.stalled_gap("d1") == 0.0


def test_a_redispatched_decode_leg_replaces_its_tokens(monitor, stream, request_for):
    stream("r1", [0.5, 0.5])

    monitor.dispatched("d1", request_for("r1", 50, "decode"))

    assert monitor.instances["d1"].decode_tokens() == 50
    assert monitor.decoding("d1") == (0, 0)


def test_remove_drops_an_engine_and_reports_lost_residents(monitor, stream):
    changes = []
    monitor.on_capacity_change = lambda: changes.append(1)
    stream("r1", [0.5])
    changes.clear()

    monitor.remove("d1")
    monitor.finished("d1", "r1")
    monitor.output_token("d1", "r1")

    assert "d1" not in monitor.instances
    assert "d1" not in monitor.requests_sent
    assert changes == [1, 1]


def test_sent_counts_only_member_engines(monitor):
    monitor.sent("p0", "gone", "p0")

    assert monitor.requests_sent == {"p0": 2, "d1": 0, "d2": 0}


def test_pool_returns_the_engines_of_a_role(monitor):
    assert [i.iid for i in monitor.pool(Role.DECODE)] == ["d1", "d2"]


def test_legs_past_the_sequence_limit_wait_for_a_seat(monitor, stream):
    monitor.sequence_limit = lambda iid: 1
    stream("r1", [])
    stream("r2", [])

    seated, waiting = monitor.seat_legs("d1")

    assert ([r.rid for r in seated], [r.rid for r in waiting]) == (["r1"], ["r2"])
    assert monitor.seat_waiting() == {"r2"}


def test_a_seat_waiting_request_adds_no_prefill_work(monitor, request_for):
    monitor.sequence_limit = lambda iid: 1
    monitor.dispatched("d1", request_for("r1", phase="decode"))
    monitor.dispatched("p0", request_for("r2", 400))
    monitor.dispatched("p0", request_for("r3", 400))
    alone = monitor.running_prefill_seconds("p0")

    monitor.dispatched("d1", request_for("r2", 400, "decode"))

    assert alone == pytest.approx(0.81)
    assert monitor.running_prefill_seconds("p0") == pytest.approx(0.41)
    monitor.finished("d1", "r1")
    assert monitor.running_prefill_seconds("p0") == pytest.approx(0.81)


def test_sent_prefills_lead_the_engine_in_the_order_they_were_sent(monitor, request_for):
    for rid in ("a", "b", "c"):
        monitor.dispatched("p0", request_for(rid))

    monitor.prefill_sent("p0", "c")
    monitor.prefill_sent("p0", "a")
    monitor.first_token("p0", "c")
    monitor.dispatched("p0", request_for("d"))
    monitor.prefill_sent("p0", "d")

    assert list(monitor.instances["p0"].prefill) == ["a", "d", "b"]


def test_mean_prefill_price_integrates_resident_prefill_over_the_interval(
    monitor, request_for, clock
):
    monitor.roll_interval()
    monitor.dispatched("p0", request_for("r1", 990))
    clock.advance(1.0)
    monitor.first_token("p0", "r1")
    clock.advance(1.0)

    monitor.roll_interval()

    assert monitor.mean_prefill_price("p0") == pytest.approx(0.5)


def test_running_prefill_is_free_without_a_profile(clock, request_for):
    monitor = InstanceMonitor(clock)
    monitor.add(Instance("p0", "http://p0:8000", Role.PREFILL))
    monitor.dispatched("p0", request_for("r1"))

    assert monitor.running_prefill_seconds("p0") == 0.0


def lend(monitor, request):
    monitor.dispatched("d1", request)
    monitor.prefill_sent("d1", request.rid)


LENDER = {
    "tpot_slope": 0.0,
    "tpot_intercept": 0.25,
    "decode_prefill_slowdown": 0.5,
    "decode_prefill_max_share": 0.5,
}


@pytest.fixture
def lending(monitor, store, make_profile, stream, request_for, clock):
    """Monitor whose d1 can lend prefill, with one stream running on it."""
    store.put(make_profile("d1", **LENDER))
    stream("r1", [0.5])
    return monitor


@pytest.fixture
def slow_lending(lending, store, make_profile):
    """Lending monitor whose d1 prefill curve has a 0.3 s constant."""
    store.put(make_profile("d1", **LENDER, ttft_c=0.3))
    return lending


def test_a_gap_beside_a_borrowed_prefill_leaves_out_its_priced_stall(lending, request_for, clock):
    lend(lending, request_for("b1", 990, borrowed=True))
    clock.advance(1.0)
    lending.first_token("d1", "b1")
    lending.output_token("d1", "r1")

    assert lending.current_token_interval("d1") == pytest.approx(0.5)


def test_queued_borrowed_legs_are_priced_one_after_another(lending, request_for, clock):
    lend(lending, request_for("b1", 490, borrowed=True))
    lend(lending, request_for("b2", 490, borrowed=True))
    lending.finished("d1", "b1")
    clock.advance(0.5)

    # b2 moves up to the start and, alone in the queue, carries the curve constant.
    assert lending.stalled_gap("d1") == pytest.approx(0.25)
    clock.advance(0.5)
    assert lending.stalled_gap("d1") == pytest.approx(0.75)


def test_borrowed_legs_share_one_curve_constant(lending, request_for, clock):
    lend(lending, request_for("b1", 490, borrowed=True))
    lend(lending, request_for("b2", 490, borrowed=True))
    clock.advance(1.0)

    assert lending.stalled_gap("d1") == pytest.approx(1.0 - 0.5 * (0.5 + 0.49))


def test_a_leg_sent_behind_an_overrunning_one_starts_when_it_is_sent(lending, request_for, clock):
    lend(lending, request_for("b1", 490, borrowed=True))
    clock.advance(0.6)
    lend(lending, request_for("b2", 490, borrowed=True))
    clock.advance(0.6)

    # b1 runs [0, 0.6] and b2, sharing its constant, [0.6, 1.09].
    assert lending.stalled_gap("d1") == pytest.approx(1.2 - 0.5 * 1.09)


def test_a_leg_that_ends_before_one_lent_ahead_of_it_moves_the_later_legs_behind_that_one(
    lending, request_for, clock
):
    for rid in ("b1", "b2", "b3"):
        lend(lending, request_for(rid, 490, borrowed=True))
    clock.advance(0.2)
    lending.finished("d1", "b2")
    clock.advance(0.8)

    # b1 keeps [0, 0.5] and the constant; b2 never started; b3 takes [0.5, 0.99].
    assert lending.stalled_gap("d1") == pytest.approx(1.0 - 0.5 * (0.5 + 0.49))


def test_a_leg_that_overran_past_the_start_of_the_next_keeps_that_leg_started(
    slow_lending, request_for, clock
):
    lend(slow_lending, request_for("b1", 700, borrowed=True))
    lend(slow_lending, request_for("b2", 400, borrowed=True))
    clock.advance(1.2)
    before = slow_lending.stalled_gap("d1")
    slow_lending.first_token("d1", "b1")

    # b1 was priced for [0, 1.0] and b2 for [1.0, 1.4]; b2 keeps its start and, alone in the
    # queue, runs until 1.7 with the curve constant.
    assert before == pytest.approx(0.6)
    assert slow_lending.stalled_gap("d1") == pytest.approx(0.6)
    clock.advance(0.4)
    assert slow_lending.stalled_gap("d1") == pytest.approx(1.6 - 0.5 * 1.6)


def test_the_legs_left_after_one_finishes_share_one_curve_constant(
    slow_lending, request_for, clock
):
    for rid in ("b1", "b2", "b3"):
        lend(slow_lending, request_for(rid, 400, borrowed=True))
    clock.advance(0.7)
    slow_lending.first_token("d1", "b1")
    clock.advance(0.4)
    slow_lending.first_token("d1", "b2")
    clock.advance(0.9)

    # b2 and b3 queue from 0.7 s and end at 0.7 + 0.4 * 2 + 0.3 = 1.8 s, not at 0.7 * 3 = 2.1 s.
    assert slow_lending.stalled_gap("d1") == pytest.approx(2.0 - 0.5 * 1.8)


def test_legs_still_running_after_the_first_finishes_late_cover_the_gap_once(
    lending, request_for, clock
):
    for rid in ("b1", "b2", "b3"):
        lend(lending, request_for(rid, 490, borrowed=True))
    clock.advance(1.6)
    lending.first_token("d1", "b1")
    clock.advance(0.4)

    # b1 keeps [0, 0.5], b2 runs [0.5, 1.6] and b3 [1.6, 2.09]: the whole gap is priced once.
    assert lending.stalled_gap("d1") == pytest.approx(2.0 - 0.5 * 2.0)
    lending.output_token("d1", "r1")
    assert lending.current_token_interval("d1") == pytest.approx(1.0)


def test_a_warm_leg_left_alone_carries_its_own_curve_constant(
    lending, store, make_profile, request_for, clock
):
    store.put(make_profile("d1", warm=True, **LENDER, ttft_c=0.3, cached_ttft_c=0.1))
    lend(lending, request_for("cold", 400, borrowed=True))
    lend(lending, request_for("warm", 1000, borrowed=True, cached_tokens={"d1": 300}))
    clock.advance(0.1)
    lending.first_token("d1", "cold")
    clock.advance(1.1)

    # The warm leg runs [0.1, 0.9]: 0.7 s of its own prefill and its 0.1 s constant.
    assert lending.stalled_gap("d1") == pytest.approx(1.2 - 0.5 * 0.9)


def test_a_borrowed_leg_slows_the_lender_from_when_its_prefill_is_sent(lending, request_for, clock):
    lending.dispatched("d1", request_for("b1", 490, borrowed=True))
    clock.advance(0.4)
    lending.prefill_sent("d1", "b1")
    clock.advance(0.2)

    assert lending.stalled_gap("d1") == pytest.approx(0.6 - 0.5 * 0.2)


def test_borrowed_legs_are_lent_in_the_order_their_prefills_are_sent(
    slow_lending, request_for, clock
):
    slow_lending.dispatched("d1", request_for("b1", 700, borrowed=True))
    slow_lending.dispatched("d1", request_for("b2", 400, borrowed=True))
    slow_lending.prefill_sent("d1", "b2")
    slow_lending.prefill_sent("d1", "b1")
    clock.advance(0.7)
    slow_lending.first_token("d1", "b2")
    clock.advance(0.7)

    # b2 runs [0, 0.7] with the constant and b1 from 0.7 behind it.
    assert slow_lending.stalled_gap("d1") == pytest.approx(1.4 - 0.5 * 1.4)


@pytest.mark.parametrize("seed", range(40))
def test_lent_spans_stay_apart_and_follow_the_borrowed_legs_sent_and_running(
    lending, store, make_profile, request_for, clock, seed
):
    store.put(make_profile("d1", warm=True, **LENDER, ttft_c=0.3, cached_ttft_c=0.1))
    rng = random.Random(seed)
    placed: dict[str, Request] = {}
    sent: set[str] = set()
    last_token = clock()
    for step in range(60):
        event = rng.choices(
            ["place", "send", "first", "finish", "retry", "advance", "token"], [4, 4, 3, 2, 1, 5, 2]
        )[0]
        unsent = sorted(set(placed) - sent)
        if event == "place":
            cached = rng.choice([0, 0, 200, 500])
            request = request_for(
                f"b{step}",
                rng.choice([100, 300, 400, 700, 1200]),
                borrowed=True,
                cached_tokens={"d1": cached} if cached else {},
            )
            placed[request.rid] = request
            lending.dispatched("d1", request)
        elif event == "send" and unsent:
            rid = rng.choice(unsent)
            lending.prefill_sent("d1", rid)
            sent.add(rid)
        elif event in ("first", "finish") and placed:
            rid = rng.choice(sorted(sent if event == "first" else placed) or [None])
            if rid is not None:
                (lending.first_token if event == "first" else lending.finished)("d1", rid)
                placed.pop(rid)
                sent.discard(rid)
        elif event == "retry" and placed:
            rid = rng.choice(sorted(placed))
            lending.finished("d1", rid)
            lending.dispatched("d1", placed[rid])
            sent.discard(rid)
        elif event == "advance":
            clock.advance(rng.choice([0.05, 0.1, 0.2, 0.3, 0.5, 1.0]))
        elif event == "token":
            lending.output_token("d1", "r1")
            last_token = clock()

        spans = sorted(lending._lent.get("d1", []), key=lambda w: (w.start, w.end))
        assert all(w.end >= w.start for w in spans)
        assert all(b.start >= a.end - 1e-9 for a, b in pairwise(spans))
        assert {w.rid for w in spans if w.rid is not None} == sent
        gap = clock() - last_token
        assert gap * 0.5 - 1e-9 <= lending.stalled_gap("d1") <= gap + 1e-9

    for rid in list(placed):
        lending.finished("d1", rid)
    assert not lending._prefill_sent.get("d1")
    assert all(w.rid is None for w in lending._lent.get("d1", []))


def test_an_engine_that_missed_a_first_token_stalls_until_one_of_its_legs_streams(
    monitor, request_for
):
    monitor.dispatched("d1", request_for("r1", phase="decode", prefill_instance="p0"))
    monitor.missed_first_token("d1")

    assert (monitor.decode_stalled("d1"), monitor.decode_stalled("d2")) == (True, False)
    monitor.output_token("d1", "r1")
    assert monitor.decode_stalled("d1") is False


def _decode_leg(monitor, clock, request_for, rid, on="d1"):
    monitor.dispatched(on, request_for(rid, phase="decode", prefill_instance="p0"))
    monitor.leg_started(on, rid, 1.0)
    clock.advance(0.1)


def test_a_leg_on_a_busy_engine_is_queued_until_a_later_leg_has_its_first_token(
    monitor, clock, request_for
):
    _decode_leg(monitor, clock, request_for, "earlier")
    _decode_leg(monitor, clock, request_for, "r1")
    monitor.output_token("d1", "earlier")
    assert monitor.queued("d1", "r1") is True
    clock.advance(1.5)
    assert monitor.queued("d1", "r1") is False
    monitor.output_token("d1", "earlier")
    assert monitor.queued("d1", "r1") is True

    _decode_leg(monitor, clock, request_for, "later")
    monitor.output_token("d1", "later")

    assert monitor.queued("d1", "r1") is False


@pytest.mark.parametrize("case", ["alone", "other-engine", "other-waits", "streaming", "finished"])
def test_a_leg_is_not_queued(monitor, clock, request_for, case):
    _decode_leg(monitor, clock, request_for, "r1")
    if case != "alone":
        on = "d2" if case == "other-engine" else "d1"
        _decode_leg(monitor, clock, request_for, "other", on=on)
    if case == "streaming":
        monitor.output_token("d1", "r1")
    if case == "finished":
        monitor.finished("d1", "r1")

    assert monitor.queued("d1", "r1") is False


def test_a_stalled_engine_with_no_leg_awaiting_a_first_token_takes_one_more(monitor, request_for):
    monitor.dispatched("d1", request_for("r1", phase="decode", prefill_instance="p0"))
    monitor.missed_first_token("d1")
    monitor.finished("d1", "r1")

    assert monitor.decode_stalled("d1") is False
    monitor.dispatched("d1", request_for("r2", phase="decode", prefill_instance="p0"))
    assert monitor.decode_stalled("d1") is True


def test_the_first_token_that_clears_a_stall_wakes_waiting_legs(monitor, request_for):
    changes = []
    monitor.on_capacity_change = lambda: changes.append(1)
    monitor.dispatched("d1", request_for("r1", phase="decode", prefill_instance="p0"))
    monitor.missed_first_token("d1")

    monitor.output_token("d1", "r1")
    monitor.output_token("d1", "r1")

    assert changes == [1]


def test_removing_an_engine_forgets_its_stall(monitor, request_for):
    monitor.missed_first_token("d1")
    monitor.remove("d1")
    monitor.add(Instance("d1", "http://d1:8000", Role.DECODE))
    monitor.dispatched("d1", request_for("r1", phase="decode", prefill_instance="p0"))

    assert monitor.decode_stalled("d1") is False


@pytest.mark.parametrize(
    ("borrowed", "sent", "elapsed", "seconds"),
    [
        pytest.param(True, False, 0.0, 0.11, id="placed"),
        pytest.param(True, True, 0.05, 0.06, id="half-run"),
        pytest.param(True, True, 0.5, 0.0, id="past-its-prediction"),
        pytest.param(False, True, 0.0, 0.0, id="own-prefill"),
    ],
)
def test_lent_prefill_s_counts_remaining_borrowed_legs(
    lending, request_for, clock, borrowed, sent, elapsed, seconds
):
    lending.dispatched("d1", request_for("b1", 100, borrowed=borrowed))
    if sent:
        lending.prefill_sent("d1", "b1")
    clock.advance(elapsed)

    assert lending.lent_prefill_s("d1") == pytest.approx(seconds)


def test_lent_prefill_s_prices_cold_with_extra_request(lending, store, make_profile, request_for):
    store.put(make_profile("d1", warm=True, **LENDER))
    lending.dispatched("d1", request_for("b1", 100, borrowed=True, cached_tokens={"d1": 90}))

    assert lending.lent_prefill_s("d1") == pytest.approx(0.11)
    assert lending.lent_prefill_s("d1", request_for("r9", 200)) == pytest.approx(0.31)


def test_handoff_delay_skips_lent_prefill_handoffs(lending, stream, request_for):
    lend(lending, request_for("b1", 990, borrowed=True))
    stream("r2", [1.2])
    stream("r3", [0.3])

    lending.roll_interval()

    assert lending.handoff_delay("d1") == pytest.approx(0.3)


def test_late_handoff_stays_out_of_handoff_delay(monitor, stream, request_for, clock):
    stream("r0", [0.1])
    for rid, gap in (("r1", 1.0), ("r2", 0.4)):
        monitor.dispatched("p0", request_for(rid, 100))
        monitor.first_token("p0", rid)
        monitor.dispatched("d1", request_for(rid, 100, "decode", prefill_instance="p0"))
        monitor.leg_started("d1", rid, 2.0, calibrated_s=0.5)
        clock.advance(gap)
        monitor.output_token("d1", rid)

    monitor.roll_interval()

    assert monitor.handoff_delay("d1") == pytest.approx(0.4)


def test_finished_leg_drops_handoff_cap(monitor, stream, request_for, clock):
    stream("r0", [0.1])
    for capped in (True, False):
        monitor.dispatched("p0", request_for("r1", 100))
        monitor.first_token("p0", "r1")
        monitor.dispatched("d1", request_for("r1", 100, "decode", prefill_instance="p0"))
        monitor.leg_started("d1", "r1", 2.0, calibrated_s=0.5 if capped else None)
        if capped:
            monitor.finished("d1", "r1")
    clock.advance(1.0)
    monitor.output_token("d1", "r1")

    monitor.roll_interval()

    assert monitor.handoff_delay("d1") == pytest.approx(1.0)


def test_first_token_slack_ignores_seat_wait(monitor, request_for, clock):
    monitor.dispatched("d1", request_for("x", 100, "decode", prefill_instance="p0"))
    monitor.leg_started("d1", "x", 1.0, calibrated_s=0.3)
    clock.advance(0.1)
    assert monitor.first_token_slack("d1") == pytest.approx(0.2)
    clock.advance(0.4)
    assert monitor.first_token_slack("d1") == 0.0


def test_decode_leg_keeps_deadline_until_first_token(monitor, request_for, clock):
    monitor.dispatched("d1", request_for("x", 100, "decode", prefill_instance="p0"))
    monitor.leg_started("d1", "x", 0.5)
    clock.advance(0.2)

    assert monitor.first_token_slack("d1") == pytest.approx(0.3)
    assert monitor.first_token_slack("d2") == float("inf")
    assert monitor.awaiting_first_token("d1") == 1
    monitor.finished("d2", "x")
    assert monitor.first_token_slack("d1") == pytest.approx(0.3)
    monitor.output_token("d1", "x")
    assert monitor.first_token_slack("d1") == float("inf")
    assert monitor.awaiting_first_token("d1") == 0


def test_an_overdue_leg_leaves_its_engine_no_first_token_slack(monitor, request_for, clock):
    for rid, limit_s in (("x", 0.5), ("y", 2.0)):
        monitor.dispatched("d1", request_for(rid, 100, "decode", prefill_instance="p0"))
        monitor.leg_started("d1", rid, limit_s)
    clock.advance(1.0)
    assert monitor.first_token_slack("d1") == 0.0

    monitor.finished("d1", "x")

    assert monitor.first_token_slack("d1") == pytest.approx(1.0)


def test_prefill_engine_holds_unpulled_kv(monitor, request_for):
    monitor.dispatched("d1", request_for("x", 300, "decode", prefill_instance="d2"))
    monitor.waiting["y"] = request_for("y", 200, "decode", prefill_instance="d2")

    assert monitor.pending_handoff_tokens("d2") == 500
    monitor.output_token("d1", "x")
    assert monitor.pending_handoff_tokens("d2") == 200
