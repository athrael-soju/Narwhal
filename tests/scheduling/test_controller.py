"""Tests for reactive role moves, urgent recoveries and consolidation evidence."""

from __future__ import annotations

import random

import pytest

from narwhal.profiling.store import ProfileStore
from narwhal.scheduling.control import Thresholds
from narwhal.scheduling.reactive import Departure
from narwhal.types import Role


@pytest.fixture
def fleet(build, controller_for, clock):
    """Builder for controllers over a fleet with no cooldown, 10 s after start."""

    def make(roles: str, *, controller: dict | None = None, **kwargs):
        kwargs.setdefault("thresholds", Thresholds(cooldown_s=0.0, sustained_intervals=1))
        scheduler = build(roles, **kwargs)
        made = controller_for(scheduler, **(controller or {}))
        clock.advance(10.0)
        return made

    return make


@pytest.fixture
def offer(clock):
    """Record evenly spaced arrivals over the last 10 s."""

    def record(controller, count: int, input_len: int, wanted_len: int) -> None:
        for n in range(count):
            controller.saw_arrival(
                input_len, wanted_len=wanted_len, at=clock() - 10.0 + n * 10.0 / count
            )

    return record


def last_decision(controller):
    """Latest controller decision."""
    return controller.scheduler.roles.control_snapshot()["last_decision"]


@pytest.fixture
def prefill_heavy(fleet, offer):
    """Reactive controller over one prefill and three decode engines with long-prompt arrivals."""
    controller = fleet("PDDD")
    offer(controller, 30, 1000, 10)
    return controller


@pytest.fixture
def decode_heavy(fleet, offer):
    """Builder for controllers over three prefill and one decode engine with long outputs."""

    def make(**kwargs):
        controller = fleet("PPPD", **kwargs)
        offer(controller, 30, 10, 4000)
        return controller

    return make


def test_prefill_demand_moves_a_decode_engine_to_prefill(prefill_heavy):
    moved = prefill_heavy.step()

    assert (moved.iid, moved.role) == ("d1", Role.PREFILL)
    decision = last_decision(prefill_heavy)
    assert (decision["result"], decision["prefill"], decision["decode"]) == ("applied", 2, 2)
    assert decision["eligibility_rule"] == "source_shrink"
    assert (decision["prefill_work"], decision["projected_ttft_ratio"]) == (3.0, 1.875)


def test_decode_demand_moves_a_prefill_engine_to_decode_and_restarts_evidence(decode_heavy):
    controller = decode_heavy()

    moved = controller.step()

    assert (moved.iid, moved.role) == ("p0", Role.DECODE)
    assert controller.safety.risk_handoff() == {
        "kind": "p_to_d_recovery",
        "age_s": 0.0,
        "events": {"p_to_d_recovery": 1},
    }


def test_the_next_evaluation_waits_for_step_s(prefill_heavy, clock):
    prefill_heavy.step()
    decisions = prefill_heavy.scheduler.roles.control_snapshot()["decisions"]

    assert prefill_heavy.step() is None
    assert prefill_heavy.scheduler.roles.control_snapshot()["decisions"] == decisions


def test_lapsed_urgent_wakeup_returns_early(decode_heavy, clock):
    controller = decode_heavy(
        controller={"confirmations": 2},
        thresholds=Thresholds(cooldown_s=0.0, sustained_intervals=1, expand=100.0),
    )
    controller.step()
    clock.advance(1.0)
    decisions = controller.scheduler.roles.control_snapshot()["decisions"]

    assert controller.step(urgent=True, scheduled=False) is None
    assert controller.scheduler.roles.control_snapshot()["decisions"] == decisions
    assert controller.step().iid == "p0"


def evaluated_passes(controller, clock, passes: int, pass_s: float) -> list[int]:
    """Numbers, from 1, of the monitor passes on which the controller recorded a decision."""
    evaluated = []
    for number in range(1, passes + 1):
        clock.advance(pass_s)
        decisions = controller.scheduler.roles.control_snapshot()["decisions"]
        controller.step()
        if controller.scheduler.roles.control_snapshot()["decisions"] != decisions:
            evaluated.append(number)
    return evaluated


def test_early_monitor_passes_keep_evaluations_on_step_grid(fleet, clock):
    controller = fleet("PDDD", controller={"step_s": 5.0})
    controller.step()

    assert evaluated_passes(controller, clock, 30, 0.999) == [6, 11, 16, 21, 26]


@pytest.mark.parametrize(("late_s", "evaluated"), [(1.2, [1, 5]), (1.6, [1, 6])])
def test_late_monitor_pass_keeps_step_grid_within_one_and_a_half_intervals(
    fleet, clock, late_s, evaluated
):
    controller = fleet("PDDD", controller={"step_s": 5.0, "monitor_interval_s": 1.0})
    controller.step()
    clock.advance(4.0 + late_s)

    assert evaluated_passes(controller, clock, 6, 1.0) == evaluated


def test_monitor_pass_a_whole_step_late_restarts_step_grid(fleet, clock):
    controller = fleet("PDDD", controller={"step_s": 5.0, "monitor_interval_s": 4.0})
    clock.advance(0.5)
    controller.step()

    assert evaluated_passes(controller, clock, 2, 4.0) == [2]


def test_long_gap_resumes_evaluations_without_catch_up(fleet, clock):
    controller = fleet("PDDD", controller={"step_s": 5.0})
    controller.step()
    clock.advance(62.5)

    assert evaluated_passes(controller, clock, 12, 1.0) == [1, 6, 11]


@pytest.mark.parametrize(("offset", "evaluated"), [(0.5, [1]), (1.0, [2])])
def test_urgent_evaluation_takes_a_step_only_when_due(queued, clock, offset, evaluated):
    queued.step()
    clock.advance(offset)
    queued.note_prefill_risk(queued.monitor.waiting["q2"])
    queued.step(urgent=True, scheduled=True)
    queued.clear_prefill_risk()

    assert last_decision(queued)["decision_basis"] == "projected_ttft_recovery"
    assert evaluated_passes(queued, clock, 2, 0.5) == evaluated


def test_new_prefill_engine_with_stalled_streams_keeps_role(prefill_heavy, request_for, clock):
    monitor = prefill_heavy.monitor
    for iid in ("d1", "d2", "d3"):
        monitor.dispatched(iid, request_for(f"r-{iid}", 100, "decode"))
        monitor.first_token("p0", f"r-{iid}")
        monitor.output_token(iid, f"r-{iid}")
    moved = prefill_heavy.step()
    for tick in range(1, 81):
        clock.advance(0.015)
        for iid in {"d1", "d2", "d3"} - {moved.iid}:
            monitor.output_token(iid, f"r-{iid}")
        if tick == 60:
            monitor.roll_interval()

    prefill_heavy.step()

    assert monitor.instances[moved.iid].role is Role.PREFILL
    assert last_decision(prefill_heavy)["observed_decode_ratio"] < 1.0


@pytest.fixture
def required() -> list[int]:
    """Required confirmation count of each move in the phases replay."""
    return []


@pytest.fixture
def phases(build, controller_for, clock, required):
    """Function that replays arrival phases on eight engines and returns the controller's moves."""
    scheduler = build("PDDDDDDD", thresholds=Thresholds(cooldown_s=10.0, sustained_intervals=3))
    controller = controller_for(
        scheduler,
        confirmations=2,
        step_s=5.0,
        window_s=120.0,
        evidence_span_s=60.0,
        evidence_max_span_s=120.0,
    )
    flip = scheduler.roles.flip

    def slow_flip(*args, **kwargs):
        """Move an engine 2 ms after the evaluation reads the clock, as a router does."""
        clock.advance(0.002)
        return flip(*args, **kwargs)

    scheduler.roles.flip = slow_flip

    def run(
        seconds: int, rate: int, input_len: int, wanted_len: int, *, pass_s: float = 1.0
    ) -> list[tuple[float, int]]:
        moves = []
        at = clock()
        for _ in range(seconds):
            for n in range(rate):
                controller.saw_arrival(input_len, wanted_len=wanted_len, at=at + n / rate)
            at += pass_s
            clock.now = at
            scheduler.monitor.roll_interval()
            if (moved := controller.step()) is not None:
                moves.append((at, 1 if moved.role is Role.PREFILL else -1))
                required.append(last_decision(controller)["required_confirmations"])
        return moves

    return run


CHAT = (8, 95, 1000)
LONG = (3, 1000, 500)
DOCUMENTS = (5, 1200, 150)
REASONING = (6, 200, 800)


@pytest.mark.parametrize(
    ("earlier", "phase", "pass_s", "headings", "counts"),
    [
        ((), LONG, 1.0, [1, 1, 1], [3, 1, 3]),
        ((LONG,), (4, 380, 1000), 1.0, [-1, -1], [1, 3]),
        ((LONG,), (5, 300, 800), 1.0, [-1], [3]),
        ((LONG,), (6, 210, 800), 1.0, [-1, -1], [3, 3]),
        ((DOCUMENTS,), CHAT, 1.0, [-1] * 5, [1, 1, 1, 1, 3]),
        # With 0.999 s passes, the monitor passes run ahead of the controller's steps.
        ((), (4, 1200, 300), 0.999, [1, 1, 1, 1], [1, 1, 1, 3]),
    ],
    ids=[
        "chat-to-long",
        "long-to-code",
        "long-to-mixed",
        "long-to-reasoning",
        "documents-to-chat",
        "chat-to-long-documents-early-passes",
    ],
)
def test_phase_change_settles_within_60_s(
    phases, clock, required, earlier, phase, pass_s, headings, counts
):
    for before in (CHAT, *earlier):
        phases(300, *before, pass_s=pass_s)
    shifted = clock()

    moves = phases(300, *phase, pass_s=pass_s)

    assert [heading for _, heading in moves] == headings
    assert required[-len(moves) :] == counts
    assert moves[-1][0] - shifted <= 60.0


# Ten seconds into the code phase, recent demand leaves four prefill engines at a TTFT ratio of
# 0.75, above shrink, and four decode engines at a TPOT ratio of 1.80, above expand.
def test_decode_surge_at_phase_change_moves_to_decode_at_once(phases, clock, required):
    phases(300, *CHAT)
    phases(300, 4, 1200, 300)
    shifted = clock()

    moves = phases(30, 4, 600, 1000)

    assert moves[0][1] == -1
    assert round(moves[0][0] - shifted, 3) == 15.0
    assert required[-len(moves)] == 1


def test_phase_change_holds_split_both_roles_need(phases):
    phases(300, *CHAT)
    phases(300, *LONG)

    assert phases(120, 4, 700, 1000) == []


def test_documents_to_chat_settles_on_time_with_slipped_passes(phases, clock, required):
    phases(300, *CHAT, pass_s=0.999)
    phases(300, *DOCUMENTS, pass_s=0.999)
    shifted = clock()

    moves = phases(300, *CHAT, pass_s=0.999)

    assert [heading for _, heading in moves] == [-1] * 5
    assert moves[-1][0] - shifted <= 60.0 + 0.999
    assert required[-len(moves) :] == [1, 1, 1, 1, 3]


@pytest.mark.parametrize(
    ("after", "headings"),
    [(CHAT, [1, 1, -1, -1]), (REASONING, [1, 1, -1])],
    ids=["chat", "reasoning"],
)
def test_long_prompt_burst_end_releases_prefill_engine(phases, after, headings):
    phases(300, *CHAT)

    moves = phases(40, *LONG) + phases(150, *after)

    assert [heading for _, heading in moves] == headings


@pytest.mark.parametrize(
    ("steady", "burst", "seconds"),
    # With 220-token prompts, the TTFT ratio after a move from four prefill engines to three
    # is 0.55, above the shrink threshold of 0.5.
    [(LONG, (7, 300, 300), 30), (CHAT, (5, 300, 800), 20), (LONG, (6, 220, 800), 20)],
    ids=["short-prompts", "mixed", "reasoning"],
)
def test_burst_keeps_split(phases, steady, burst, seconds):
    phases(300, *steady)

    moves = phases(seconds, *burst) + phases(200, *steady)

    assert moves == []


def test_arrival_gap_keeps_departure_leading(phases, clock):
    phases(300, *CHAT)
    resumed = clock() + 45.0

    moves = phases(20, *LONG) + phases(25, 0, 0, 0) + phases(120, *LONG)

    assert [heading for _, heading in moves] == [1, 1, 1]
    assert moves[-1][0] - resumed <= 60.0


def test_arrival_gap_holds_reverse_of_decode_departure(phases):
    phases(300, *DOCUMENTS)

    moves = phases(20, *REASONING) + phases(25, 0, 0, 0) + phases(120, *REASONING)

    assert moves
    assert {heading for _, heading in moves} == {-1}


def test_sparse_long_prompts_move_back_after_decode_lead_breaks(phases):
    phases(300, *LONG)
    moves = phases(40, *CHAT)
    for _ in range(4):
        moves += phases(1, 1, 15000, 100) + phases(7, 0, 0, 0)

    assert [heading for _, heading in moves] == [-1, -1, -1, 1]


def test_sparse_long_prompts_release_held_reverse_after_lull(phases):
    phases(300, *LONG)
    moves = phases(40, *CHAT) + phases(15, 0, 0, 0)
    for _ in range(4):
        moves += phases(1, 1, 15000, 100) + phases(7, 0, 0, 0)

    assert [heading for _, heading in moves] == [-1, -1, -1, 1]


def test_sparse_long_prompts_lift_decode_limit_in_prefill_departure(phases):
    phases(300, *REASONING)
    moves = phases(10, *LONG)
    for _ in range(8):
        moves += phases(1, 1, 25000, 100) + phases(7, 0, 0, 0)

    assert [at - moves[0][0] for at, _ in moves] == [0.0, 50.0]


def test_single_long_prompt_holds_reverse_of_decode_departure(phases):
    phases(300, *LONG)
    moves = phases(20, *CHAT) + phases(12, 0, 0, 0) + phases(1, 1, 25000, 100)
    moves += phases(7, 0, 0, 0) + phases(100, *CHAT)

    assert moves
    assert {heading for _, heading in moves} == {-1}


@pytest.mark.parametrize(
    ("steady", "burst", "seconds", "expected"),
    [
        # The burst leaves three decode engines above expand, so the first move comes 10 s in.
        (DOCUMENTS, (4, 700, 1000), 30, [(-1, True), (-1, True), (1, False), (1, False)]),
        (CHAT, DOCUMENTS, 15, [(1, True), (-1, False)]),
    ],
    ids=["decode-30-s", "prefill-15-s"],
)
def test_burst_departure_stops_when_burst_ends(phases, clock, steady, burst, seconds, expected):
    phases(300, *steady)
    started = clock()

    moves = phases(seconds, *burst) + phases(200, *steady)

    assert [(move, at - started <= seconds) for at, move in moves] == expected


def test_move_into_favored_split_waits_confirmation_period(phases, required):
    phases(300, *CHAT)

    moves = phases(60, 3, 800, 500)

    assert [at - moves[0][0] for at, _ in moves] == [0.0, 10.0, 25.0]
    assert required[-3:] == [1, 1, 3]


@pytest.mark.parametrize("seed", [5, 9, 10])
def test_noisy_long_prompts_move_one_way(phases, seed):
    rng = random.Random(seed)
    phases(300, *CHAT)

    moves = []
    for _ in range(240):
        rate, input_len, wanted_len = (round(rng.gauss(mean, mean / 2)) for mean in LONG)
        moves += phases(1, max(rate, 0), max(input_len, 1), max(wanted_len, 1))

    assert moves
    assert {heading for _, heading in moves} == {1}


@pytest.mark.parametrize(
    ("phase", "headings", "counts"),
    [
        pytest.param((4, 600, 400), [1, 1, 1], [1, 1, 3], id="within-margin"),
        pytest.param((8, 1000, 300), [1, 1], [3, 3], id="above-expand"),
    ],
)
def test_later_departure_move_keeps_full_count_near_target(
    phases, required, phase, headings, counts
):
    phases(300, *CHAT)

    moves = phases(120, *phase)

    assert [heading for _, heading in moves] == headings
    assert required[-len(moves) :] == counts


def test_later_departure_move_keeps_decode_within_expand(phases):
    phases(300, *CHAT)

    assert [heading for _, heading in phases(120, 8, 2000, 200)] == [1]


# With 101-token prompts, one prefill engine has a TTFT ratio of 1.01 and seven decode engines a
# TPOT ratio of 1.13. Two prefill engines leave the six decode engines at a TPOT ratio of 1.32.
def test_later_departure_move_lowers_objective_above_expand(phases, clock, required):
    phases(300, *CHAT)
    phases(300, *DOCUMENTS)
    shifted = clock()

    moves = phases(300, 8, 101, 1000)

    assert [heading for _, heading in moves] == [-1] * 5
    assert required[-1] == 3
    assert moves[-1][0] - shifted <= 65.0


@pytest.mark.parametrize("pass_s", [1.0, 0.999])
def test_early_monitor_passes_keep_phase_change_settle_time(phases, clock, pass_s):
    phases(300, *CHAT, pass_s=pass_s)
    shifted = clock()

    moves = phases(300, 4, 1200, 300, pass_s=pass_s)

    assert [heading for _, heading in moves] == [1, 1, 1, 1]
    assert moves[-1][0] - shifted < 46.0


def test_early_monitor_passes_keep_moves_to_decode_one_cooldown_apart_on_grid(phases):
    for phase in (CHAT, DOCUMENTS):
        phases(300, *phase, pass_s=0.999)

    moves = phases(300, *REASONING, pass_s=0.999)

    assert [heading for _, heading in moves] == [-1, -1, -1, -1]
    first, second, third, _ = (at for at, _ in moves)
    assert (round(second - first, 3), round(third - second, 3)) == (9.99, 9.99)


def test_monitor_stall_keeps_moves_to_decode_one_cooldown_apart(phases, clock):
    for phase in (CHAT, DOCUMENTS):
        phases(300, *phase)
    moves = phases(21, *CHAT)
    clock.advance(7.0)

    moves += phases(15, *CHAT)

    assert [heading for _, heading in moves] == [-1, -1, -1]
    assert moves[2][0] - moves[1][0] >= 9.0


@pytest.mark.parametrize(
    ("long_s", "after_s"),
    [(36, 24.975), (120, 40.959), (124, 11.988)],
    ids=["lead", "unsettled", "settled"],
)
def test_early_monitor_passes_keep_reverse_move_time(phases, clock, long_s, after_s):
    phases(300, *CHAT, pass_s=0.999)
    phases(long_s, *LONG, pass_s=0.999)
    resumed = clock()

    moves = phases(60, *CHAT, pass_s=0.999)

    assert moves[0][1] == -1
    assert round(moves[0][0] - resumed, 3) == after_s


def test_early_monitor_passes_keep_steady_demand_move_time(phases, clock):
    phases(300, *CHAT, pass_s=0.999)
    phases(20, *LONG, pass_s=0.999)
    resumed = clock()

    moves = phases(120, 5, 300, 800, pass_s=0.999)

    assert [heading for _, heading in moves] == [1, 1]
    assert round(moves[-1][0] - resumed, 3) == 105.894


def test_window_prefill_surge_lifts_decode_limit(fleet, clock):
    controller = fleet("PDDD")
    for n in range(30):
        controller.saw_arrival(1000, wanted_len=200, at=clock() - 30.0 + n * 25.0 / 30)
    for n in range(3):
        controller.saw_arrival(50, wanted_len=200, at=clock() - 0.9 + n * 0.3)

    assert controller.step().iid == "d1"
    decision = last_decision(controller)
    assert decision["eligibility_rule"] == "source_shrink"
    assert 0.5 < decision["projected_tpot_ratio"] <= 1.0


def test_decode_surge_holds_move_to_prefill(fleet, clock):
    controller = fleet("PDDD")
    for n in range(20):
        controller.saw_arrival(300, wanted_len=100, at=clock() - 30.0 + n * 1.25)
    for n in range(3):
        controller.saw_arrival(50, wanted_len=2000, at=clock() - 0.9 + n * 0.3)

    assert controller.step() is None
    decision = last_decision(controller)
    assert (decision["prefill"], decision["reason"]) == (
        2,
        "projected decode pressure blocks consolidation",
    )
    assert 0.5 < decision["projected_tpot_ratio"] <= 1.0


def test_decode_pressure_below_expand_keeps_prefill_engine(fleet, offer):
    controller = fleet("PPPD")
    offer(controller, 30, 400, 300)

    assert controller.step() is None
    decision = last_decision(controller)
    assert (decision["prefill"], decision["projected_ttft_ratio"]) == (2, 0.75)
    assert decision["reason"] == "projected prefill pressure blocks consolidation"


# Four 1,000-token prompts in the 10 s since the controller started are 0.4 engines of prefill
# work, a TTFT ratio of exactly 0.5 on one prefill engine at 0.8 utilization.
@pytest.mark.parametrize(
    ("input_len", "role"),
    [(1000, Role.DECODE), (1010, None)],
    ids=["at-shrink", "above-shrink"],
)
def test_move_to_decode_needs_prefill_ratio_at_most_shrink(fleet, clock, input_len, role):
    controller = fleet("PPDD")
    for _ in range(4):
        controller.saw_arrival(input_len, wanted_len=1500, at=clock() - 5.0)

    moved = controller.step()

    assert (moved.role if moved else None) is role
    assert last_decision(controller)["eligibility_rule"] == "source_shrink"


# Four 200-token prompts in the last second are 0.8 engines of recent prefill work, a TTFT ratio
# of exactly 1.0 on one prefill engine at 0.8 utilization. Two decode engines have a TPOT ratio
# of 1.315, so the move lowers the objective with either prompt length.
@pytest.mark.parametrize("input_len", [200, 202], ids=["at-expand", "above-expand"])
def test_later_departure_move_to_decode_lowers_objective(fleet, clock, input_len):
    controller = fleet("PPDD")
    for _ in range(4):
        controller.saw_arrival(input_len, wanted_len=700, at=clock() - 0.5)
    controller.reactive.departure = Departure(-1, clock() - 30.0, moved=True)

    moved = controller.step()

    assert moved.role is Role.DECODE
    decision = last_decision(controller)
    assert decision["projected_ttft_ratio"] == input_len / 200
    assert decision["objective"] + decision["objective_delta"] == pytest.approx(1.315, abs=1e-3)


# Four 400-token prompts in the last second leave two decode engines at a TPOT ratio of 1.76,
# and the move lowers the objective. Three waiting 1000-token prompts raise the prefill load.
@pytest.mark.parametrize(
    ("waiting", "role"), [(0, None), (3, Role.PREFILL)], ids=["idle", "loaded"]
)
def test_later_departure_move_to_prefill_above_expand_needs_prefill_load(
    fleet, clock, request_for, waiting, role
):
    controller = fleet("PDDD")
    for _ in range(4):
        controller.saw_arrival(400, wanted_len=700, at=clock() - 0.5)
    for n in range(waiting):
        request = request_for(f"q{n}", 1000, arrived_at=clock() - 0.5, wanted_len=10)
        controller.monitor.waiting[request.rid] = request
    controller.reactive.departure = Departure(1, clock() - 30.0, moved=True)

    moved = controller.step()

    assert (moved.role if moved else None) is role
    decision = last_decision(controller)
    assert decision["projected_tpot_ratio"] == pytest.approx(1.761, abs=1e-3)
    assert decision["objective_delta"] > 0.05


def test_advisory_control_records_the_move_without_making_it(fleet, offer):
    controller = fleet("PDDD", advisory=True)
    offer(controller, 30, 1000, 10)

    assert controller.step() is None
    assert last_decision(controller)["result"] == "advisory"
    assert controller.monitor.instances["d1"].role is Role.DECODE


def test_moves_wait_for_the_required_confirmations(decode_heavy, clock):
    controller = decode_heavy(
        controller={"confirmations": 2},
        thresholds=Thresholds(cooldown_s=0.0, sustained_intervals=1, expand=100.0),
    )

    assert controller.step() is None
    assert last_decision(controller)["reason"] == "waiting for sustained demand"
    clock.advance(1.0)
    assert controller.step().iid == "p0"


@pytest.mark.parametrize(
    ("prepare", "reason"),
    [
        pytest.param(lambda c: None, "insufficient demand history", id="no-arrivals"),
        pytest.param(
            lambda c: setattr(c.demand, "unsized_pending", 5),
            "incomplete demand requires observed phase pressure and fleet profiles",
            id="unsized-offers",
        ),
        pytest.param(
            lambda c: [c.scheduler.eject(iid, "drift") for iid in ("d2", "d3")],
            "fleet health is changing",
            id="no-live-decode",
        ),
    ],
)
def test_an_evaluation_without_a_basis_for_a_move_holds(fleet, prepare, reason):
    controller = fleet("PPDD")
    prepare(controller)

    assert controller.step() is None
    decision = last_decision(controller)
    assert (decision["result"], decision["reason"]) == ("held", reason)
    assert (decision["prefill"], decision["decode"]) == (2, 2)


def test_a_balanced_split_holds_below_the_movement_margin(fleet, offer):
    controller = fleet("PPDD")
    offer(controller, 10, 100, 10)

    assert controller.step() is None
    assert last_decision(controller)["result"] == "held"


def test_an_evaluation_restores_the_prefill_floor_first(fleet):
    controller = fleet("PDDD", pinned=frozenset({"d1"}))
    controller.scheduler.eject("p0", "drift")

    moved = controller.step()

    assert (moved.iid, moved.role) == ("d2", Role.PREFILL)
    assert last_decision(controller)["reason"] == "restore min_prefill"
    assert controller.within_floors(1) is True
    assert controller.within_floors(4) is False


def test_later_departure_move_ignores_ejected_engine(fleet, offer, clock):
    controller = fleet("PPDDD")
    controller.scheduler.eject("d4", "drift")
    offer(controller, 30, 1000, 10)
    controller.reactive.departure = Departure(1, clock() - 30.0, moved=True)

    moved = controller.step()

    assert moved.role is Role.PREFILL
    live = controller.scheduler.live_instances
    assert (len(live(Role.PREFILL)), len(live(Role.DECODE))) == (3, 1)
    assert last_decision(controller)["eligibility_rule"] == "source_shrink"


@pytest.mark.parametrize(
    ("roles", "ejected"),
    [
        pytest.param("PPDDD", "d4", id="decode-ejected"),
        pytest.param("PPPDD", "p2", id="prefill-ejected"),
    ],
)
def test_min_decode_counts_only_live_engines(fleet, offer, roles, ejected):
    controller = fleet(roles, min_decode=2)
    controller.scheduler.eject(ejected, "drift")
    offer(controller, 30, 1000, 10)

    assert controller.step() is None
    decision = last_decision(controller)
    assert (decision["result"], decision["reason"]) == (
        "held",
        "min_decode blocks the adjacent split",
    )
    assert decision["role_floors_safe"] is False
    assert controller.scheduler.roles.control_snapshot()["flips_refused"] == 0
    assert len(controller.scheduler.live_instances(Role.DECODE)) == 2


@pytest.fixture
def queued(fleet, offer, request_for, clock):
    """Reactive controller with three long prompts waiting for prefill."""
    controller = fleet("PDDD")
    offer(controller, 10, 100, 10)
    for n in range(3):
        request = request_for(f"q{n}", 1000, arrived_at=clock() - 0.5, wanted_len=10)
        controller.monitor.waiting[request.rid] = request
    return controller


def test_a_projected_ttft_breach_moves_a_decode_engine_to_prefill_at_once(queued):
    assert queued.note_prefill_risk(queued.monitor.waiting["q2"]) is True
    assert queued.note_prefill_risk(queued.monitor.waiting["q1"]) is True

    moved = queued.step(urgent=True)

    assert moved.role is Role.PREFILL
    decision = last_decision(queued)
    assert decision["eligibility_rule"] == "projected_ttft_recovery"
    assert (decision["trigger_rid"], decision["urgent_signals"]) == ("q2", 2)
    assert decision["projected_ttft_s"] == pytest.approx(3.52)
    assert queued.prefill_risk_pending is True


def test_a_projected_ttft_breach_moves_to_prefill_in_a_decode_departure(queued, clock):
    departure = Departure(-1, clock() - 30.0, moved=True)
    queued.reactive.departure = departure
    queued.note_prefill_risk(queued.monitor.waiting["q2"])

    moved = queued.step(urgent=True)

    assert (moved.role if moved else None) is Role.PREFILL
    assert last_decision(queued)["eligibility_rule"] == "projected_ttft_recovery"
    assert queued.reactive.departure == departure


def test_a_slot_wait_refusal_in_a_prefill_departure_holds(refused, clock):
    controller = refused()
    controller.reactive.departure = Departure(1, clock() - 30.0, moved=True)
    assert controller.note_slot_refusal() is True

    assert controller.step(urgent=True) is None
    assert last_decision(controller)["reason"] == "departure toward prefill holds the reverse move"


def test_surge_releases_held_reverse_on_incomplete_demand(queued, clock):
    queued.saw_arrival(3000, wanted_len=0, at=clock() - 1.0)
    queued.reactive.departure = Departure(-1, clock() - 30.0, moved=True)

    moved = queued.step()

    assert moved.role is Role.PREFILL
    assert last_decision(queued)["demand_complete"] is False


def test_one_recent_arrival_holds_reverse_on_incomplete_demand(queued, clock):
    queued.saw_arrival(3000, wanted_len=0, at=clock() - 2.0)
    queued.reactive.departure = Departure(-1, clock() - 30.0, moved=True)

    assert queued.step() is None
    decision = last_decision(queued)
    assert decision["reason"] == "departure toward decode holds the reverse move"
    assert decision["demand_complete"] is False


@pytest.mark.parametrize(("input_len", "role"), [(1000, None), (2000, Role.PREFILL)])
def test_two_recent_prompts_need_window_ttft_above_shrink(fleet, clock, input_len, role):
    controller = fleet("PDDD")
    for n in range(10):
        controller.saw_arrival(100, wanted_len=100, at=clock() - 10.0 + n * 0.8)
    for _ in range(2):
        controller.saw_arrival(input_len, wanted_len=100, at=clock() - 0.5)
    controller.reactive.departure = Departure(-1, clock() - 30.0, moved=True)

    moved = controller.step()

    assert (moved.role if moved else None) is role


def test_a_projected_ttft_risk_lapses_when_the_queue_drains(queued, clock):
    queued.note_prefill_risk(queued.monitor.waiting["q2"])
    queued.monitor.waiting.clear()

    assert queued.consume_prefill_risk(clock()) is None
    assert queued.prefill_risk_pending is False


def test_a_projection_within_the_ttft_target_arms_nothing(queued, request_for):
    queued.monitor.waiting.clear()

    assert queued.note_prefill_risk(request_for("r", 100)) is False
    queued.note_prefill_risk(request_for("r", 5000))
    queued.clear_prefill_risk()
    assert queued.prefill_risk_pending is False


def test_projected_ttft_recovery_holds_without_fleet_profiles(
    fleet, offer, store, request_for, clock, tmp_path
):
    controller = fleet("PDDD")
    offer(controller, 10, 100, 10)
    controller.monitor.waiting["q"] = request_for("q", 3000, arrived_at=clock())
    controller.note_prefill_risk(controller.monitor.waiting["q"])
    controller.scheduler.profiles = ProfileStore(tmp_path / "prefill-only.json", load=False)
    controller.scheduler.profiles.put(store.get("p0"))

    assert controller.step(urgent=True) is None
    assert last_decision(controller)["reason"] == "projected TTFT recovery requires fleet profiles"


@pytest.fixture
def refused(decode_heavy, request_for):
    """Builder for decode-heavy controllers with one slot wait refusal recorded."""

    def make(**kwargs):
        controller = decode_heavy(controller={"decode_recovery": True}, **kwargs)
        controller.scheduler.slot_refusals.note(request_for("r", 10, wanted_len=4000))
        return controller

    return make


def test_a_slot_wait_refusal_moves_a_prefill_engine_to_decode_early(refused, clock):
    controller = refused()

    assert controller.note_slot_refusal() is True
    moved = controller.step(urgent=True)

    assert moved.role is Role.DECODE
    decision = last_decision(controller)
    assert (decision["eligibility_rule"], decision["urgent_signals"]) == (
        "early_decode_recovery",
        1,
    )
    assert controller.note_slot_refusal() is False
    clock.advance(1.0)
    assert controller.decode_risk_pending is True
    controller.clear_decode_risk()
    assert controller.decode_risk_pending is False


def test_a_slot_wait_refusal_inside_the_cooldown_arms_nothing(refused):
    controller = refused(thresholds=Thresholds(cooldown_s=60.0))

    assert controller.note_slot_refusal() is False
    assert controller.consume_decode_risk() is None


def test_an_old_slot_wait_refusal_lapses(refused, clock):
    controller = refused()
    clock.advance(5.0)

    controller.note_slot_refusal()

    assert controller.consume_decode_risk() is None


def test_an_engine_side_switch_holds_its_busy_donor_until_it_is_idle(
    decode_heavy, request_for, clock
):
    controller = decode_heavy()
    scheduler = controller.scheduler
    scheduler.switch_requires_idle = True
    for iid in ("p0", "p1", "p2"):
        scheduler.monitor.dispatched(iid, request_for(f"r-{iid}", 10, wanted_len=4000))

    assert controller.step() is None
    donor = scheduler.roles.held_donor
    assert scheduler.held_for_switch() == {donor}
    scheduler.monitor.first_token(donor, f"r-{donor}")
    clock.advance(1.0)
    assert controller.step().iid == donor


def test_membership_changes_drop_a_switch_approval(decode_heavy, request_for):
    controller = decode_heavy()
    controller.scheduler.switch_requires_idle = True
    for iid in ("p0", "p1", "p2"):
        controller.scheduler.monitor.dispatched(iid, request_for(f"r-{iid}", 10, wanted_len=4000))
    controller.step()

    controller.membership_changed()

    assert controller.scheduler.switch_holds == {}
    assert controller.reactive.drain is None


def test_consolidation_evidence_reports_its_blocking_gate(fleet, offer, clock):
    controller = fleet("PPDD")
    safety = controller.safety

    assert safety.consolidation_evidence_snapshot()["blocked_gate"] == "evidence"
    offer(controller, 10, 100, 10)
    controller.step()
    clock.advance(1.0)
    assert safety.consolidation_evidence_snapshot()["blocked_gate"] == "none"
    safety.note_risk_event("first_token_timeout")
    snapshot = safety.consolidation_evidence_snapshot()
    assert (snapshot["blocked_gate"], snapshot["risk_kind"]) == ("risk", "first_token_timeout")
    assert snapshot["risk_events"] == {"first_token_timeout": 1, "p_to_d_recovery": 0}


def test_a_risk_restores_from_a_handoff_and_closes_after_the_max_span(fleet, clock):
    controller = fleet("PPDD")
    safety = controller.safety

    assert safety.risk_handoff() is None
    assert safety.restore_risk(kind="first_token_timeout", age_s=40.0, events={"x": 2}) is True
    evidence = safety.capture(clock())
    assert (evidence.closed, evidence.allowed, evidence.risk_age_s) == (True, True, 40.0)
    assert safety.risk_handoff()["events"] == {"x": 2}
    assert safety.restore_risk(kind=None, age_s=0.0, events={}) is False
    assert safety.risk_handoff() is None


def test_project_prefill_projects_fifo_completion_on_the_live_prefill_pool(queued, clock):
    projection = queued.scorer.project_prefill(clock())

    # q2 waits 0.5 s behind two 1,000-token prompts that share one 10 ms constant.
    assert (projection.rid, projection.waiting_prefill) == ("q2", 3)
    assert projection.projected_ttft_s == pytest.approx(0.5 + 1.01 + 1.0 + 1.01)
    assert projection.queued_prefill_s == pytest.approx(1.01 + 1.0 + 1.0)
    assert projection.breached is True
    assert projection.ratio == pytest.approx(3.52)


def test_a_prefill_correction_raises_role_controls_prefill_pressure_by_its_ratio(
    queued, serve_prefill, request_for, clock
):
    queued.monitor.dispatched("p0", request_for("r", 100))

    def pressures():
        projection = queued.scorer.project_prefill(clock())
        snapshot = queued.scorer.capture(
            clock(), queued.last_demand, utilization=0.8, observed_load=(0.0, 0.0)
        )
        demand, _ = queued.demand.estimate(clock(), window_s=60.0, step_s=1.0)
        return (
            projection.projected_ttft_s - 0.5,
            projection.queued_prefill_s,
            snapshot.resident_prefill_s,
            snapshot.queued_prefill_s,
            demand,
            queued.scheduler.pool_load(Role.PREFILL),
        )

    uncorrected = pressures()
    queued.monitor.prefill_correction_alpha = 1.0
    serve_prefill(queued.monitor, "p0", 1.3)
    queued.monitor.roll_interval()

    assert queued.monitor.prefill_correction("p0") == pytest.approx(1.3)
    assert pressures() == pytest.approx(tuple(1.3 * value for value in uncorrected))


@pytest.mark.parametrize(
    ("resident", "queued_s"),
    [
        pytest.param(False, 1.01 + 1.0 + 1.0, id="idle-engine-adds-one-constant"),
        pytest.param(True, 1.0 + 1.0 + 1.0, id="loaded-engine-adds-none"),
    ],
)
def test_captured_queued_prefill_counts_the_curve_constant_once_per_engine(
    queued, request_for, clock, resident, queued_s
):
    if resident:
        queued.monitor.dispatched("p0", request_for("r", 100))

    snapshot = queued.scorer.capture(
        clock(), queued.last_demand, utilization=0.8, observed_load=(0.0, 0.0)
    )

    assert snapshot.queued_prefill_s == pytest.approx(queued_s)
    assert snapshot.resident_prefill_s == pytest.approx(queued_s + (0.11 if resident else 0.0))


@pytest.fixture
def captured(fleet, offer, store, make_profile, request_for, clock):
    """Builder for the split snapshot of a fleet with given prefill profiles and requests."""

    def make(roles, profiles, *, resident=(), waiting=()):
        controller = fleet(roles)
        offer(controller, 10, 100, 10)
        for iid, fields in profiles.items():
            store.put(make_profile(iid, **fields))
        for iid, request in resident:
            controller.monitor.dispatched(iid, request)
        for request in waiting:
            controller.monitor.waiting[request.rid] = request
        return controller.scorer.capture(
            clock(), controller.last_demand, utilization=0.8, observed_load=(0.0, 0.0)
        )

    return make


def test_captured_queued_prefill_takes_the_engine_with_the_shortest_full_prefill(
    captured, request_for
):
    snapshot = captured(
        "PPDD",
        {"p0": {"ttft_b": 0.0009, "ttft_c": 0.3}},
        waiting=[request_for("q", 100)],
    )

    assert snapshot.queued_prefill_s == pytest.approx(0.11)


def test_captured_queued_prefill_adds_the_constant_a_loaded_engine_lacks(captured, request_for):
    # The warm resident runs with a 10 ms constant; a cold prompt pays 300 ms alone.
    snapshot = captured(
        "PDDD",
        {"p0": {"warm": True, "ttft_c": 0.3}},
        resident=[("p0", request_for("r", 1000, cached_tokens={"p0": 900}))],
        waiting=[request_for("q", 100)],
    )

    assert snapshot.queued_prefill_s == pytest.approx(0.1 + 0.29)
    assert snapshot.resident_prefill_s == pytest.approx(0.11 + 0.39)


@pytest.mark.parametrize("busy", ["p0", "p1"])
def test_captured_queued_prefill_takes_the_idle_one_of_two_identical_engines(
    captured, request_for, busy
):
    snapshot = captured(
        "PPDD",
        {"p0": {"ttft_c": 0.3}, "p1": {"ttft_c": 0.3}},
        resident=[(busy, request_for("r", 100))],
        waiting=[request_for("q", 100)],
    )

    assert snapshot.queued_prefill_s == pytest.approx(0.4)


def test_captured_queued_prefill_queues_waiting_requests_by_arrival(captured, request_for, clock):
    # Warm on p0 the older request takes 0.2 s and the newer 1.2 s; cold on p1, 1.3 s and 2.3 s.
    engine = {"warm": True, "ttft_c": 0.3, "cached_ttft_c": 0.1}
    newer = request_for("w0", 2000, cached_tokens={"p0": 900}, arrived_at=clock() - 0.1)
    older = request_for("w1", 1000, cached_tokens={"p0": 900}, arrived_at=clock() - 0.5)

    snapshot = captured("PPDD", {"p0": engine, "p1": engine}, waiting=[newer, older])

    # Both go to p0, where the newer one shares the older one's constant: 0.2 + 1.1.
    assert snapshot.queued_prefill_s == pytest.approx(1.3)


def test_capture_reads_the_prefill_pool_from_one_engine_list(
    fleet, offer, request_for, clock, monkeypatch
):
    controller = fleet("PPDD")
    offer(controller, 10, 100, 10)
    controller.monitor.waiting["q"] = request_for("q", 100, arrived_at=clock())
    controller.scheduler.quarantine("p1", 5.0)
    availability = controller.scheduler.availability
    read = availability.live_instances

    def live_instances(role=None, **kwargs):
        instances = read(role, **kwargs)
        clock.advance(5.0)  # p1's quarantine ends before any later read
        return instances

    monkeypatch.setattr(availability, "live_instances", live_instances)

    snapshot = controller.scorer.capture(
        clock(), controller.last_demand, utilization=0.8, observed_load=(0.0, 0.0)
    )

    assert snapshot.queued_prefill_s > 0.0


def test_project_prefill_needs_profiles_for_the_whole_pool(fleet, request_for, clock):
    controller = fleet("PDD", unprofiled=("p0",))

    assert controller.scorer.project_prefill(clock(), request_for("r", 100)) is None


def test_a_split_without_an_engine_in_a_role_scores_infinite(prefill_heavy, clock):
    snapshot = prefill_heavy.scorer.capture(
        clock(), prefill_heavy.last_demand, utilization=0.8, observed_load=(0.0, 0.0)
    )

    assert snapshot.score(4).objective == float("inf")
    assert snapshot.score(1, include_resident=False).ttft_ratio == 0.0


def test_an_engine_switching_to_prefill_counts_toward_the_prefill_minimum(build, controller_for):
    scheduler = build("PDDD")
    scheduler.on_flip = lambda inst, role: scheduler.availability.switching.add(inst.iid)
    controller = controller_for(scheduler)
    scheduler.eject("p0", "liveness")

    assert controller.restore_floor() == 1
    assert controller.restore_floor() == 0

    assert [flip.iid for flip in scheduler.roles.flips] == ["d1"]
