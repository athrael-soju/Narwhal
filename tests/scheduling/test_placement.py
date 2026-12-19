"""Tests for prefill and decode placement, prefill lending and drift ejection."""

from __future__ import annotations

import dataclasses

import pytest

from narwhal.scheduling.health import DriftTracker
from narwhal.types import Role

LENDER = {"decode_prefill_slowdown": 0.5, "decode_prefill_max_share": 0.9}


def test_a_prefill_goes_to_the_engine_with_the_least_resident_prefill(build, request_for):
    scheduler = build("PPD")
    scheduler.monitor.dispatched("p0", request_for("r0", 500))

    assert scheduler.schedule(request_for("r1")).iid == "p1"
    assert scheduler.unserved == 0


def test_a_placement_past_the_ttft_budget_counts_as_unserved(build, request_for):
    scheduler = build("PD")

    assert scheduler.schedule(request_for("r1", 2000)).iid == "p0"
    assert scheduler.unserved == 1


def test_schedule_fails_without_a_live_engine(build, request_for):
    scheduler = build("P")
    scheduler.eject("p0", "drift")

    with pytest.raises(RuntimeError, match="no schedulable instances"):
        scheduler.schedule(request_for("r1"))


def test_schedule_fails_when_pins_leave_no_engine_for_the_role(build, request_for):
    scheduler = build("PD", pinned=frozenset({"d1"}))
    scheduler.eject("p0", "drift")

    with pytest.raises(RuntimeError, match="pinned roles"):
        scheduler.schedule(request_for("r1"))


def test_a_decode_leg_goes_to_the_engine_with_fewer_resident_prefill_tokens(build, request_for):
    scheduler = build("PDD")
    scheduler.monitor.dispatched("d1", request_for("b1", 100, borrowed=True))

    assert scheduler.schedule(request_for("r1", phase="decode")).iid == "d2"


def test_a_decode_leg_goes_to_the_engine_with_the_smaller_decode_share(build, request_for):
    scheduler = build("PDD")
    scheduler.monitor.dispatched("d1", request_for("r0", 5000, "decode"))

    assert scheduler.schedule(request_for("r1", phase="decode")).iid == "d2"


def test_a_decode_leg_avoids_its_own_producer(build, request_for):
    scheduler = build("PDD")
    scheduler.monitor.dispatched("d2", request_for("r0", 5000, "decode"))

    leg = request_for("r1", phase="decode", prefill_instance="d1")

    assert scheduler.schedule(leg).iid == "d2"


def test_a_decode_leg_avoids_a_consumer_with_a_stale_handoff(build, request_for):
    scheduler = build("PDD")
    scheduler.monitor.dispatched("d2", request_for("r0", 5000, "decode"))
    scheduler.stale_handoff = lambda producer, consumer: consumer == "d1"

    leg = request_for("r1", phase="decode", prefill_instance="p0")

    assert scheduler.schedule(leg).iid == "d2"
    assert scheduler.has_fresh_consumer("p0", scheduler.live_instances(Role.DECODE)) is True


def test_decode_leg_stays_in_producer_build(build, request_for):
    scheduler = build("PPDD")
    scheduler.builds = {"p0": "current", "p1": "next", "d2": "current", "d3": "next"}
    scheduler.monitor.dispatched("d3", request_for("r0", 5000, "decode"))

    leg = request_for("r1", phase="decode", prefill_instance="p1")

    assert scheduler.schedule(leg).iid == "d3"


def test_prefill_avoids_producer_with_only_other_build_fresh(build, request_for):
    scheduler = build("PPDD")
    scheduler.builds = {"p0": "current", "p1": "next", "d2": "current", "d3": "next"}
    scheduler.stale_handoff = lambda producer, consumer: (producer, consumer) == ("p1", "d3")
    scheduler.monitor.dispatched("p0", request_for("r0", 500))

    assert scheduler.schedule(request_for("r1")).iid == "p0"


def test_lone_next_build_engine_stays_out_of_placement(build, request_for):
    scheduler = build("PPD")
    scheduler.builds = {"p0": "current", "p1": "next", "d2": "current"}
    scheduler.monitor.dispatched("p0", request_for("r0", 500))

    assert scheduler.schedule(request_for("r1")).iid == "p0"


def test_a_decode_leg_avoids_an_engine_stalled_on_a_missed_first_token(build, request_for):
    scheduler = build("PDD")
    scheduler.monitor.dispatched("d2", request_for("r0", 5000, "decode"))
    scheduler.monitor.dispatched("d1", request_for("r1", phase="decode", prefill_instance="p0"))
    scheduler.monitor.missed_first_token("d1")

    leg = request_for("r2", phase="decode", prefill_instance="p0")

    assert scheduler.schedule(leg).iid == "d2"


def test_a_decode_leg_takes_a_stalled_engine_when_no_other_remains(build, request_for):
    scheduler = build("PD")
    scheduler.monitor.dispatched("d1", request_for("r1", phase="decode", prefill_instance="p0"))
    scheduler.monitor.missed_first_token("d1")

    leg = request_for("r2", phase="decode", prefill_instance="p0")

    assert scheduler.schedule(leg).iid == "d1"


def test_a_donor_held_for_a_role_switch_takes_no_placement_until_the_hold_lapses(
    build, request_for, clock
):
    scheduler = build("PPD")
    scheduler.monitor.dispatched("p1", request_for("r0", 500))
    scheduler.hold_for_switch("p0")

    assert scheduler.schedule(request_for("r1")).iid == "p1"
    clock.advance(scheduler.switch_hold_s + 1.0)
    assert scheduler.schedule(request_for("r2")).iid == "p0"


def test_renew_draining_holds_extends_the_hold_of_a_busy_donor(build, request_for, clock):
    scheduler = build("PPD")
    scheduler.monitor.dispatched("p0", request_for("r0"))
    scheduler.hold_for_switch("p0")
    clock.advance(10.0)

    scheduler.renew_draining_holds()
    clock.advance(10.0)

    assert scheduler.held_for_switch() == {"p0"}


def test_a_cached_prefix_places_warm_and_records_the_cold_choice(
    build, store, make_profile, request_for
):
    scheduler = build("PPD")
    store.put(make_profile("p1", warm=True))
    request = request_for("r1", 1000, cached_tokens={"p1": 900}, cache_sequences={"p1": 7})

    assert scheduler.schedule(request).iid == "p1"
    assert request.cache_placement == {
        "placed_iid": "p1",
        "placed_cached_tokens": 900,
        "evidence_sequence": 7,
        "predicted_prefill_s": pytest.approx(0.11),
        "cold_prefill_s": pytest.approx(1.01),
        "prefill_correction": 1.0,
        "cold_choice_iid": "p0",
    }


@pytest.fixture
def lending(build):
    """Scheduler over one prefill and two decode engines that can lend prefill."""
    return build("PDD", prefill_on_decode=True, profile_fields=LENDER)


def test_a_prefill_borrows_a_decode_engine_when_no_prefill_engine_meets_ttft(lending, request_for):
    lending.monitor.dispatched("p0", request_for("r0", 990))
    request = request_for("r1", 100)

    assert lending.schedule(request).iid == "d1"
    assert request.borrowed is True


def test_single_leg_borrow_ignores_own_handoff(lending, request_for):
    lending.monitor.dispatched("p0", request_for("r0", 990))
    lending.handoff_s = lambda: 1.95
    request = request_for("r1", 100, single_leg=True)

    assert lending.schedule(request).iid == "d1"
    assert request.borrowed is True


def test_single_leg_borrow_ignores_decode_slot_wait(lending, request_for):
    lending.monitor.dispatched("p0", request_for("r0", 990))
    lending.slot_wait = lambda *_: 1.0
    request = request_for("r1", 100, single_leg=True)

    assert lending.schedule(request).iid == "d1"
    assert request.borrowed is True


def test_single_leg_stays_on_prefill_while_decode_legs_queue(lending, request_for):
    lending.monitor.dispatched("p0", request_for("r0", 990))
    lending.monitor.waiting["w0"] = request_for("w0", 100, "decode")
    request = request_for("r1", 100, single_leg=True)

    assert lending.schedule(request).iid == "p0"


def test_single_leg_borrow_counts_handoff_of_waiting_legs(lending, request_for):
    leg = request_for("x", 100, "decode", prefill_instance="p0", wanted_len=10)
    lending.monitor.dispatched("d1", leg)
    lending.monitor.leg_started("d1", "x", 0.6)
    lending.handoff_s = lambda: 0.1

    assert (
        lending.borrows(request_for("r1", 400, single_leg=True), lending.monitor.instances["d1"])
        is False
    )


def test_a_single_leg_first_token_is_its_wait_and_prefill(lending, request_for, clock):
    lending.handoff_s = lambda: 1.0
    request = request_for("r1", 100, arrived_at=clock() - 0.5, single_leg=True)

    first = lending.first_token_s(request, lending.monitor.instances["p0"], 0.25)

    assert first == pytest.approx(0.75)


def test_a_prefill_stays_on_a_prefill_engine_that_meets_ttft(lending, request_for):
    request = request_for("r1", 100)

    assert lending.schedule(request).iid == "p0"
    assert request.borrowed is False


def test_a_prefill_stays_on_a_prefill_engine_when_no_lender_meets_ttft(lending, request_for):
    lending.monitor.dispatched("p0", request_for("r0", 990))

    assert lending.schedule(request_for("r1", 2000)).iid == "p0"


@pytest.mark.parametrize(
    ("wanted_len", "share", "borrows"),
    [
        pytest.param(0, 0.9, False, id="unknown-remaining-output"),
        pytest.param(10, 0.9, True, id="short-stream"),
        pytest.param(10, 0.01, False, id="share-past-the-envelope"),
    ],
)
def test_a_decode_engine_lends_prefill_inside_its_envelope(
    lending, request_for, store, make_profile, wanted_len, share, borrows
):
    store.put(make_profile("d1", decode_prefill_slowdown=0.5, decode_prefill_max_share=share))
    lending.monitor.dispatched("d1", request_for("r0", 100, "decode", wanted_len=wanted_len))

    assert lending.borrows(request_for("r1", 100), lending.monitor.instances["d1"]) is borrows


def test_a_stream_that_would_miss_tpot_keeps_its_engine_from_lending(lending, request_for):
    lending.monitor.dispatched("d1", request_for("r0", 100, "decode", wanted_len=2))

    assert lending.borrows(request_for("r1", 5000), lending.monitor.instances["d1"]) is False


@pytest.mark.parametrize(
    "setting",
    ["off", "pinned", "last-decode", "no-share-fit", "past-kv-domain"],
)
def test_a_decode_engine_that_cannot_lend_is_never_borrowed(
    build, request_for, store, make_profile, setting
):
    scheduler = build(
        "PDD" if setting != "last-decode" else "PD",
        prefill_on_decode=setting != "off",
        pinned=frozenset({"d1"}) if setting == "pinned" else frozenset(),
        profile_fields=LENDER,
    )
    if setting == "no-share-fit":
        store.put(make_profile("d1"))
    length = 200_000 if setting == "past-kv-domain" else 100

    assert scheduler.borrows(request_for("r1", length), scheduler.monitor.instances["d1"]) is False


def test_admission_prices_a_busy_decode_engine_out_without_live_prefill(build, request_for):
    scheduler = build("PDD")
    scheduler.eject("p0", "drift")
    scheduler.monitor.dispatched("d1", request_for("r0", phase="decode"))
    request = request_for("r1", 100)

    assert scheduler.prefill_admission_price(request, scheduler.monitor.instances["d1"]) == float(
        "inf"
    )
    assert scheduler.prefill_admission_price(
        request, scheduler.monitor.instances["d2"]
    ) == pytest.approx(0.11)


def test_cheapest_own_prefill_prices_the_request_alone(build, request_for):
    scheduler = build("PPD", unprofiled=("p1",))
    scheduler.monitor.dispatched("p0", request_for("r0", 500))
    request = request_for("r1", 100)

    assert scheduler.cheapest_own_prefill(request) == pytest.approx(0.11)
    assert scheduler.prefill_ready_s(request, scheduler.monitor.instances["p0"]) == (
        pytest.approx(0.62)
    )
    assert scheduler.prefill_ready_s(request, scheduler.monitor.instances["p1"]) == 0.0


@pytest.mark.parametrize(
    ("ratio", "correction"), [(1.3, 1.3), (3.0, 2.0), (0.7, 1.0)], ids=["slower", "cap", "floor"]
)
def test_served_prefill_time_scales_the_next_prompts_prefill_prices(
    build, request_for, serve_prefill, ratio, correction
):
    scheduler = build("PD")
    p0 = scheduler.monitor.instances["p0"]
    scheduler.monitor.dispatched("p0", request_for("queued", 500))
    request = request_for("next", 1000)

    def prices():
        return [
            scheduler.cost(request, p0)[1],
            scheduler.prefill_ready_s(request, p0),
            scheduler.cheapest_own_prefill(request),
        ]

    profiled = prices()
    for _ in range(60):
        serve_prefill(scheduler.monitor, "p0", ratio)
        scheduler.monitor.roll_interval()

    assert prices() == pytest.approx([correction * price for price in profiled], rel=1e-4)


def test_prefill_borrows_idle_decode_before_busy_prefill(lending, request_for):
    lending.monitor.dispatched("p0", request_for("r0", 300))
    request = request_for("r1", 100)

    assert lending.schedule(request).iid == "d1"
    assert request.borrowed is True
    assert lending.unserved == 0


def test_lender_skips_when_decode_delay_exceeds_gain(lending, request_for):
    lending.monitor.dispatched("p0", request_for("r0", 300))
    for iid in ("d1", "d2"):
        for n in range(20):
            lending.monitor.dispatched(iid, request_for(f"{iid}-{n}", 100, "decode", wanted_len=10))
    request = request_for("r1", 100)

    assert lending.borrows(request, lending.monitor.instances["d1"]) is True
    assert lending.schedule(request).iid == "p0"


@pytest.mark.parametrize("wait", ["queued", "seat"])
def test_decode_does_not_lend_when_decode_waits_for_seat(lending, request_for, wait):
    lending.monitor.dispatched("p0", request_for("r0", 990))
    if wait == "queued":
        lending.monitor.waiting["w0"] = request_for("w0", 100, "decode")
    else:
        lending.monitor.sequence_limit = lambda iid: 1 if iid == "d2" else 0
        for n in range(2):
            lending.monitor.dispatched("d2", request_for(f"w{n}", 100, "decode", wanted_len=10))
    request = request_for("r1", 100)

    assert lending.borrows(request, lending.monitor.instances["d1"]) is False
    assert lending.schedule(request).iid == "p0"


def test_busy_prefill_keeps_request_without_lending(build, request_for):
    scheduler = build("PDD", profile_fields=LENDER)
    scheduler.monitor.dispatched("p0", request_for("r0", 300))
    request = request_for("r1", 100)

    assert scheduler.schedule(request).iid == "p0"
    assert request.borrowed is False


@pytest.mark.parametrize(
    ("waited", "iid", "unserved"),
    [
        pytest.param(0.5, "d1", 0, id="first-token-inside-the-budget"),
        pytest.param(0.95, "p0", 0, id="first-token-past-the-budget"),
    ],
)
def test_placement_counts_wait_time_against_ttft(
    lending, request_for, clock, waited, iid, unserved
):
    lending.monitor.dispatched("p0", request_for("r0", 300))
    request = request_for("r1", 100, arrived_at=clock.now - waited)

    assert lending.schedule(request).iid == iid
    # The unserved count still asks only whether a prefill price meets the target.
    assert lending.unserved == unserved


def test_admission_margin_widens_placement_budget(lending, request_for, clock):
    lending.monitor.dispatched("p0", request_for("r0", 300))
    lending.ttft_margin = 0.5

    assert lending.schedule(request_for("r1", 100, arrived_at=clock.now - 0.95)).iid == "d1"


def test_first_token_uses_shortest_lent_prefill_wait(lending, request_for):
    lending.monitor.dispatched("d1", request_for("b1", 500, borrowed=True))
    lending.monitor.dispatched("d2", request_for("b2", 200, borrowed=True))
    request = request_for("r1", 100)
    p0, d2 = lending.monitor.instances["p0"], lending.monitor.instances["d2"]

    assert lending.first_token_s(request, p0, 0.11) == pytest.approx(0.21)
    assert lending.first_token_s(request, d2, 0.11) == pytest.approx(0.51)


def test_role_switch_clears_lent_prefill_wait(lending, request_for):
    lending.monitor.dispatched("d1", request_for("b1", 500, borrowed=True))
    lending.monitor.dispatched("d2", request_for("b2", 200, borrowed=True))
    lending.monitor.instances["d2"].role = Role.PREFILL
    request = request_for("r1", 100)

    assert lending.first_token_s(request, lending.monitor.instances["p0"], 0.11) == (
        pytest.approx(0.51)
    )


def test_engine_held_for_role_switch_does_not_lend(lending, request_for):
    lending.monitor.dispatched("p0", request_for("r0", 300))
    lending.hold_for_switch("d1")
    request = request_for("r1", 100)

    assert lending.borrows(request, lending.monitor.instances["d1"]) is False
    assert lending.schedule(request).iid == "d2"


@pytest.mark.parametrize(
    ("limit_s", "lends"),
    [
        pytest.param(0.3, False, id="lent-prefill-past-the-deadline"),
        pytest.param(0.5, False, id="lent-prefill-past-its-share-of-the-deadline"),
        pytest.param(0.6, True, id="lent-prefill-inside-its-share-of-the-deadline"),
    ],
)
def test_lender_respects_awaiting_first_token_deadline(lending, request_for, limit_s, lends):
    lending.monitor.dispatched("p0", request_for("r0", 990))
    leg = request_for("x", 100, "decode", prefill_instance="p0", wanted_len=10)
    lending.monitor.dispatched("d1", leg)
    lending.monitor.leg_started("d1", "x", limit_s)
    request = request_for("r1", 400)

    # The 400-token prefill takes 0.41 s, and the leg awaits its first token until it ends.
    # It may fill 80% of the time the leg has left.
    assert lending.borrows(request, lending.monitor.instances["d1"]) is lends
    assert lending.borrows(request, lending.monitor.instances["d2"]) is True


def test_next_lent_prefill_avoids_new_decode_leg(lending, request_for):
    lending.monitor.dispatched("d1", request_for("b1", 300, borrowed=True))
    leg = request_for("x", 100, "decode", prefill_instance="p0", wanted_len=10)
    decode = lending.schedule(leg)
    lending.monitor.dispatched(decode.iid, leg)
    lending.monitor.leg_started(decode.iid, "x", 0.2)
    lending.monitor.dispatched("p0", request_for("r0", 600))
    request = request_for("r1", 300)

    chosen = lending.schedule(request)

    assert decode.iid == "d2"
    assert (chosen.iid, request.borrowed) == ("d1", True)


@pytest.mark.parametrize(
    ("started", "iid"),
    [
        pytest.param(True, "d1", id="decoding-streams-slow-by-a-share"),
        pytest.param(False, "p0", id="legs-awaiting-a-first-token-wait-it-all"),
    ],
)
def test_awaiting_leg_counts_full_lent_prefill(lending, request_for, started, iid):
    lending.monitor.dispatched("p0", request_for("r0", 300))
    for engine in ("d1", "d2"):
        for n in range(3):
            rid = f"{engine}-{n}"
            lending.monitor.dispatched(engine, request_for(rid, 100, "decode", wanted_len=10))
            if started:
                lending.monitor.output_token(engine, rid)

    # Lending gains 0.31 s. Three decoding streams lose 3 x 0.5 x 0.11 s, three waiting legs
    # 3 x 0.11 s.
    assert lending.schedule(request_for("r1", 100)).iid == iid


def test_lender_must_beat_margin(lending, request_for):
    # The busy prefill engine projects the first token 0.04 s after the idle lender.
    lending.monitor.dispatched("p0", request_for("r0", 40))
    request = request_for("r1", 100)

    assert lending.borrows(request, lending.monitor.instances["d1"]) is True
    assert lending.schedule(request).iid == "p0"


def test_stalled_decode_engine_does_not_lend(lending, request_for):
    lending.monitor.dispatched("p0", request_for("r0", 300))
    lending.monitor.dispatched("d1", request_for("x", 100, "decode", wanted_len=10))
    lending.monitor.missed_first_token("d1")
    request = request_for("r1", 100)

    assert lending.borrows(request, lending.monitor.instances["d1"]) is False
    assert lending.schedule(request).iid == "d2"


def test_only_decode_engine_of_build_does_not_lend(build, request_for):
    scheduler = build("PPDDD", prefill_on_decode=True, profile_fields=LENDER)
    scheduler.builds = {"p0": "current", "d2": "current", "d3": "current"}
    scheduler.builds |= {"p1": "next", "d4": "next"}
    request = request_for("r1", 100)

    lends = {
        iid: scheduler.borrows(request, scheduler.monitor.instances[iid])
        for iid in ("d2", "d3", "d4")
    }

    assert lends == {"d2": True, "d3": True, "d4": False}


def test_probation_decode_engine_does_not_lend(build, request_for, clock):
    health = DriftTracker(clock=clock, window_s=1.0, min_samples=1, probation_windows=1)
    health.penalty_s = 0.0
    scheduler = build("PDD", prefill_on_decode=True, profile_fields=LENDER, health=health)
    for residual in (1.0, 3.0):
        health.note("d1", residual)
        clock.advance(1.0)
        health.tick()
    assert health.probation_set() == {"d1"}
    scheduler.monitor.dispatched("p0", request_for("r0", 300))
    request = request_for("r1", 100)

    assert scheduler.borrows(request, scheduler.monitor.instances["d1"]) is False
    assert scheduler.schedule(request).iid == "d2"


def test_decode_engine_reserves_lent_kv_room(lending, request_for, store, make_profile):
    store.put(make_profile("d1", **LENDER, decode_max_kv_tokens=1000))
    lending.monitor.dispatched("d2", request_for("x", 800, "decode", prefill_instance="d1"))
    request = request_for("r1", 300)

    assert lending.borrows(request, lending.monitor.instances["d1"]) is False
    lending.monitor.output_token("d2", "x")
    assert lending.borrows(request, lending.monitor.instances["d1"]) is True


@pytest.mark.parametrize(
    ("slots_free_s", "iid"),
    [
        pytest.param(0.5, "p0", id="slot-frees-after-the-lender-ends"),
        pytest.param(0.05, "d1", id="slot-frees-before-the-lender-ends"),
    ],
)
def test_no_lending_when_request_waits_for_decode_slot(lending, request_for, slots_free_s, iid):
    # p0 ends the prefill in 0.71 s, after a slot frees; a lender would end it in 0.11 s.
    lending.monitor.dispatched("p0", request_for("r0", 600))
    lending.slot_wait = lambda request, ready_s: max(0.0, slots_free_s - ready_s)
    request = request_for("r1", 100)

    assert lending.schedule(request).iid == iid


def test_cached_request_priced_cold_on_lender(lending, request_for, store, make_profile):
    store.put(make_profile("d1", warm=True, **LENDER))
    # Evidence, perhaps stale, says d1 holds most of the prompt, which takes 0.41 s cold.
    request = request_for("r1", 400, cached_tokens={"d1": 390})

    assert lending.schedule(request).iid == "p0"
    assert request.borrowed is False


@pytest.mark.parametrize(
    ("busy", "length", "seated", "placed"),
    [
        pytest.param(300, 100, {"d1", "d2"}, "d1", id="lending-pays-against-the-full-engine"),
        pytest.param(40, 100, {"d1", "d2"}, None, id="lending-gains-less-than-the-margin"),
        pytest.param(990, 1500, {"d1", "d2"}, None, id="no-engine-meets-the-budget"),
        pytest.param(40, 100, {"p0", "d1", "d2"}, "p0", id="prefill-engine-with-a-seat"),
    ],
)
def test_request_waits_for_unseated_prefill_engine(
    lending, request_for, busy, length, seated, placed
):
    lending.monitor.dispatched("p0", request_for("r0", busy))
    request = request_for("r1", length)

    chosen = lending.place(request, seated=seated)

    assert (chosen.iid if chosen is not None else None) == placed


@pytest.fixture
def drifting(build, clock, request_for):
    """Builder for schedulers whose d1 decodes at its profile, then four times slower."""

    def make(roles: str, **kwargs):
        scheduler = build(
            roles,
            **kwargs,
            profile_fields={"tpot_slope": 0.0, "tpot_intercept": 0.25},
            health=DriftTracker(
                clock=clock, window_s=1.0, min_samples=1, probation_windows=1, evict_windows=1
            ),
        )
        monitor = scheduler.monitor
        monitor.dispatched("d1", request_for("r1", phase="decode"))
        monitor.first_token("p0", "r1")
        monitor.output_token("d1", "r1")
        for gaps in ([0.25] * 4, [0.25] * 4, [1.0], [1.0]):
            for gap in gaps:
                clock.advance(gap)
                monitor.output_token("d1", "r1")
            scheduler.health_pass()
            monitor.roll_interval()
        return scheduler

    return make


def test_health_pass_ejects_an_engine_whose_drift_reaches_eviction(drifting):
    scheduler = drifting("PDD")

    assert scheduler.ejected == {"d1": 1004.0}
    assert scheduler.health.probation_set() == set()


def test_health_pass_keeps_a_drifting_engine_that_alone_serves_its_role(drifting):
    scheduler = drifting("PD", pinned=frozenset({"p0"}))

    assert scheduler.ejected == {}
    assert scheduler.health.probation_set() == {"d1"}


def test_health_pass_pauses_drift_scoring_beside_prefill(build, clock, request_for):
    scheduler = build("PD", health=DriftTracker(clock=clock))
    scheduler.monitor.dispatched("d1", request_for("r1", 100, borrowed=True))

    scheduler.health_pass()

    assert scheduler.health.window_stats()["d1"]["prefill_paused"] is True


def test_forget_drops_an_engines_scheduling_state(build, clock, request_for):
    scheduler = build("PPD", health=DriftTracker(clock=clock))
    scheduler.hold_for_switch("p1")
    scheduler.health.note("p1", 1.0)
    scheduler.eject("p1", "drift")

    scheduler.forget("p1")

    assert (scheduler.switch_holds, scheduler.ejected, scheduler.health.window_stats()) == (
        {},
        {},
        {},
    )


def test_handoff_s_leaves_out_a_decode_engine_without_a_handoff(build, request_for, clock):
    scheduler = build("PDD")
    monitor = scheduler.monitor
    monitor.dispatched("d1", request_for("r0", phase="decode"))
    monitor.first_token("p0", "r0")
    monitor.output_token("d1", "r0")
    monitor.dispatched("d1", request_for("r1", phase="decode"))
    monitor.first_token("p0", "r1")
    clock.advance(0.5)
    monitor.output_token("d1", "r1")
    monitor.roll_interval()

    assert scheduler.handoff_s() == pytest.approx(0.5)


def test_handoff_s_weighs_each_completed_handoff_equally(build, request_for, clock):
    scheduler = build("PDDD")
    monitor = scheduler.monitor
    for iid, delays in {"d1": (0.0, 0.9), "d2": (0.0, 0.1, 0.1, 0.1)}.items():
        for n, delay in enumerate(delays):
            rid = f"{iid}-{n}"
            monitor.dispatched(iid, request_for(rid, phase="decode"))
            monitor.first_token("p0", rid)
            clock.advance(delay)
            monitor.output_token(iid, rid)
    monitor.roll_interval()

    assert scheduler.handoff_s() == pytest.approx(0.3)
    monitor.roll_interval()
    assert scheduler.handoff_s() == 0.0


def test_an_engine_on_probation_leaves_it_in_the_prefill_role_once_its_streams_end(
    build, request_for, clock
):
    health = DriftTracker(clock=clock, window_s=1.0, min_samples=1, probation_windows=1)
    scheduler = build("PDD", health=health)
    for residual in (1.0, 3.0):
        health.note("d1", residual)
        clock.advance(1.0)
        health.tick()
    scheduler.monitor.dispatched("d1", request_for("r0", phase="decode"))
    scheduler.monitor.instances["d1"].role = Role.PREFILL
    scheduler.health_pass()
    assert health.probation_set() == {"d1"}

    scheduler.monitor.finished("d1", "r0")
    scheduler.health_pass()

    assert health.probation_set() == set()


@pytest.mark.parametrize(
    ("pinned", "warm", "unknown_caches", "expected"),
    [
        ((), False, (), False),
        ((), True, (), False),
        ((), True, ("p0",), True),
        ((), False, ("p0",), False),
        (("d1",), True, ("d1",), False),
    ],
    ids=["too-slow", "known-cache", "unknown-cache", "no-warm-fit", "pinned-decode"],
)
def test_the_fleet_may_prefill_a_prompt_from_an_unknown_cache(
    build, make_profile, request_for, pinned, warm, unknown_caches, expected
):
    scheduler = build("PD")
    coefficients = ("ttft_a", "ttft_b", "ttft_c", "ttft_d", "cv_mape")
    limits = {"min_prefix": 1, "max_prefix": 99, "min_suffix": 1, "max_suffix": 99}
    fit = {f"cached_{name}": 0.0 for name in coefficients} if warm else {}
    if warm:
        fit |= {f"cached_{name}_tokens": limit for name, limit in limits.items()}
    for iid in ("p0", "d1"):
        scheduler.profiles.put(dataclasses.replace(make_profile(iid), **fit))
    scheduler.pinned = frozenset(pinned)

    found = scheduler.fleet_may_prefill_within(request_for("r0", 100), 0.05, unknown_caches)

    assert found is expected


def test_the_fleet_may_prefill_a_prompt_after_a_change_of_the_role_mix(
    build, make_profile, request_for, monkeypatch
):
    scheduler = build("PD")
    slow = make_profile("p0")
    fast = dataclasses.replace(slow, ttft_b=0.0, ttft_c=0.01)
    monkeypatch.setattr(scheduler.profiles, "profiles_for_engine", lambda iid: (slow, fast))

    assert scheduler.fleet_may_prefill_within(request_for("r0", 100), 0.05)
