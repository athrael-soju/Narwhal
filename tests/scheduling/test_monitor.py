"""Tests for request residency, decode timing and the decode correction."""

from __future__ import annotations

import pytest

from narwhal.scheduling.monitor import InstanceMonitor
from narwhal.types import Instance, Role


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

    assert alone == pytest.approx(0.82)
    assert monitor.running_prefill_seconds("p0") == pytest.approx(0.41)
    monitor.finished("d1", "r1")
    assert monitor.running_prefill_seconds("p0") == pytest.approx(0.82)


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


@pytest.fixture
def lending(monitor, store, make_profile, stream, request_for, clock):
    """Monitor whose d1 can lend prefill, with one stream running on it."""
    store.put(
        make_profile(
            "d1",
            tpot_slope=0.0,
            tpot_intercept=0.25,
            decode_prefill_slowdown=0.5,
            decode_prefill_max_share=0.5,
        )
    )
    stream("r1", [0.5])
    return monitor


def test_a_gap_beside_a_borrowed_prefill_leaves_out_its_priced_stall(lending, request_for, clock):
    lending.dispatched("d1", request_for("b1", 990, borrowed=True))
    clock.advance(1.0)
    lending.first_token("d1", "b1")
    lending.output_token("d1", "r1")

    assert lending.current_token_interval("d1") == pytest.approx(0.5)


def test_queued_borrowed_legs_are_priced_one_after_another(lending, request_for, clock):
    lending.dispatched("d1", request_for("b1", 490, borrowed=True))
    lending.dispatched("d1", request_for("b2", 490, borrowed=True))
    lending.finished("d1", "b1")
    clock.advance(0.5)

    assert lending.stalled_gap("d1") == pytest.approx(0.25)
    clock.advance(0.5)
    assert lending.stalled_gap("d1") == pytest.approx(0.75)


def test_an_engine_that_missed_a_first_token_stalls_until_one_of_its_legs_streams(
    monitor, request_for
):
    monitor.dispatched("d1", request_for("r1", phase="decode", prefill_instance="p0"))
    monitor.missed_first_token("d1")

    assert (monitor.decode_stalled("d1"), monitor.decode_stalled("d2")) == (True, False)
    monitor.output_token("d1", "r1")
    assert monitor.decode_stalled("d1") is False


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
