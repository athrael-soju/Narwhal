"""Tests for role changes, their guards and engine-side switches."""

from __future__ import annotations

import pytest

from narwhal.scheduling.control import Thresholds
from narwhal.types import Role


@pytest.fixture
def events():
    """Empty list that collects control events."""
    return []


@pytest.fixture
def fleet(build, events, clock):
    """Builder for schedulers with a 10 s cooldown that has elapsed."""

    def make(roles: str = "PPDD", **kwargs):
        kwargs.setdefault("thresholds", Thresholds(cooldown_s=10.0))
        scheduler = build(roles, on_control_event=events.append, **kwargs)
        clock.advance(10.0)
        return scheduler

    return make


def test_a_move_to_prefill_takes_the_least_busy_decode_engine(fleet, request_for, events):
    scheduler = fleet()
    scheduler.monitor.dispatched("d2", request_for("r0", phase="decode"))
    flipped = []
    scheduler.on_flip = lambda inst, role: flipped.append((inst.iid, role))

    moved = scheduler.roles.flip(Role.PREFILL, "reactive")

    assert moved.iid == "d3"
    assert moved.role is Role.PREFILL
    assert flipped == [("d3", Role.PREFILL)]
    assert events[-1]["event"] == "controller_decision"
    assert (events[-1]["result"], events[-1]["prefill"], events[-1]["decode"]) == ("applied", 3, 1)
    assert events[-1]["reason"] == "post-move objective improved"


def test_a_move_records_the_resident_work_the_engine_carries(fleet, request_for, clock):
    scheduler = fleet()
    scheduler.monitor.dispatched("p0", request_for("r0"))
    scheduler.monitor.dispatched("p1", request_for("r1"))
    scheduler.monitor.dispatched("p1", request_for("r2"))

    scheduler.roles.flip(Role.DECODE, "reactive")
    flip = scheduler.roles.flips[-1]

    assert (flip.iid, flip.to, flip.prefill_inflight, flip.resident_ids) == (
        "p0",
        Role.DECODE,
        1,
        frozenset({"r0"}),
    )
    clock.advance(2.0)
    scheduler.roles.settle_drains()
    assert flip.drained_s is None
    scheduler.monitor.first_token("p0", "r0")
    scheduler.roles.settle_drains()
    assert flip.drained_s == 2.0


@pytest.mark.parametrize(
    ("roles", "target", "kwargs", "reason"),
    [
        pytest.param("PDDD", Role.DECODE, {}, "prefill floor keeps the last", id="last-prefill"),
        pytest.param("PPPD", Role.DECODE, {"min_prefill": 3}, "min_prefill", id="min-prefill"),
        pytest.param("PPDD", Role.PREFILL, {"min_decode": 2}, "min_decode", id="min-decode"),
        pytest.param(
            "PPDD", Role.PREFILL, {"pinned": frozenset({"d2", "d3"})}, "pins", id="pinned"
        ),
        pytest.param(
            "PPDD",
            Role.PREFILL,
            {"thresholds": Thresholds(flip_resident_guard=1)},
            "flip_resident_guard",
            id="resident-guard",
        ),
    ],
)
def test_a_move_that_breaks_a_guard_is_refused_with_its_reason(
    fleet, request_for, events, roles, target, kwargs, reason
):
    scheduler = fleet(roles, **kwargs)
    for inst in scheduler.monitor.pool(Role.DECODE):
        for n in range(2):
            scheduler.monitor.dispatched(inst.iid, request_for(f"{inst.iid}-{n}", phase="decode"))

    assert scheduler.roles.flip(target, "reactive") is None
    assert events[-1]["result"] == "blocked"
    assert reason in events[-1]["reason"]
    assert reason in scheduler.roles.flips_refused[-1][2]


def test_roles_hold_while_two_builds_accepted(fleet, events):
    scheduler = fleet("PPDD")
    scheduler.builds = {"p0": "current", "p1": "current", "d2": "current", "d3": "next"}

    assert scheduler.roles.flip(Role.PREFILL, "reactive") is None
    assert events[-1]["result"] == "blocked"
    assert "two engine builds" in events[-1]["reason"]


def test_a_move_to_decode_waits_out_the_cooldown(build, clock, events):
    scheduler = build(
        "PPDD", thresholds=Thresholds(cooldown_s=10.0), on_control_event=events.append
    )

    assert scheduler.roles.decode_move_waits() is True
    assert scheduler.roles.flip(Role.DECODE, "reactive") is None
    assert "cooldown" in events[-1]["reason"]
    assert scheduler.roles.flip(Role.DECODE, "decode_floor", bypass_cooldown=True).iid == "p0"
    assert scheduler.roles.decode_move_waits() is True


def test_a_moved_engine_dwells_in_its_new_role(fleet, clock):
    scheduler = fleet("PPDD", thresholds=Thresholds(cooldown_s=0.0, dwell_s=5.0))
    scheduler.roles.joined("p1")
    scheduler.roles.flip(Role.DECODE, "reactive")

    assert (
        scheduler.roles.flip(Role.PREFILL, "reactive", candidate=scheduler.monitor.instances["p0"])
        is None
    )
    assert scheduler.roles.flips_refused[-1][2] == "source engine dwell has not elapsed"
    assert scheduler.roles.decode_move_waits() is True
    clock.advance(5.0)
    assert scheduler.roles.flip(Role.PREFILL, "reactive").iid == "p0"
    assert scheduler.roles.control_snapshot()["flip_reversals"] == 1


def test_advisory_mode_records_the_move_and_leaves_roles_unchanged(fleet, events):
    scheduler = fleet(advisory=True)

    assert scheduler.roles.flip(Role.PREFILL, "reactive", decision_details={"x": 1}) is None
    assert scheduler.monitor.instances["d2"].role is Role.DECODE
    assert (events[-1]["result"], events[-1]["applied"], events[-1]["x"]) == ("advisory", False, 1)
    snapshot = scheduler.roles.control_snapshot()
    assert (snapshot["advisory"], snapshot["decisions"], snapshot["flips_refused"]) == (
        True,
        {"reactive:advisory": 1},
        1,
    )


def test_control_snapshot_counts_moves_and_inflight_work(fleet, request_for):
    scheduler = fleet()
    scheduler.monitor.dispatched("d2", request_for("r0", phase="decode"))
    scheduler.monitor.dispatched("d3", request_for("r1", phase="decode"))

    scheduler.roles.flip(Role.PREFILL, "reactive")

    snapshot = scheduler.roles.control_snapshot()
    assert snapshot["flips"] == {"reactive:prefill": 1}
    assert snapshot["flip_inflight"] == {"prefill": 0, "decode": 1}
    assert snapshot["last_decision"]["by"] == "reactive"


def test_restore_decode_floor_moves_a_prefill_engine_inside_the_cooldown(build, events):
    scheduler = build("PPPD", min_decode=2, on_control_event=events.append)

    moved = scheduler.roles.restore_decode_floor()

    assert moved.role is Role.DECODE
    assert events[-1] == {
        "event": "decode_floor_restored",
        "at": 1000.0,
        "iid": moved.iid,
        "live_decode": 2,
        "min_decode": 2,
    }
    assert scheduler.roles.decode_floor_snapshot() == {
        "min_decode": 2,
        "live_decode": 2,
        "below_floor": False,
        "restoration_moves": 1,
    }
    assert scheduler.roles.restore_decode_floor() is None


def test_restore_decode_floor_stops_when_no_engine_can_move(build):
    scheduler = build("PD", min_decode=2)

    assert scheduler.roles.restore_decode_floor() is None
    assert scheduler.roles.decode_floor_snapshot()["below_floor"] is True


def test_sustained_decode_panic_bypasses_the_cooldown(build, request_for, clock):
    scheduler = build("PPD", thresholds=Thresholds(panic_ratio=1.5, sustained_intervals=2))
    monitor = scheduler.monitor
    monitor.dispatched("d2", request_for("r1", phase="decode"))
    monitor.first_token("p0", "r1")
    monitor.output_token("d2", "r1")
    clock.advance(1.0)
    for _ in range(2):
        scheduler.roles.observe_control_load(0.0, 2.0)

    assert scheduler.roles.decode_move_waits() is False
    assert scheduler.roles.flip(Role.DECODE, "reactive") is not None
    assert scheduler.roles.panic_bypasses == 1


@pytest.fixture
def switching(fleet, request_for):
    """Scheduler that requires an idle donor, with both prefill engines busy."""
    scheduler = fleet()
    scheduler.switch_requires_idle = True
    scheduler.monitor.dispatched("p0", request_for("r0", 500))
    scheduler.monitor.dispatched("p1", request_for("r1", 100))
    return scheduler


def test_an_engine_side_switch_holds_the_least_busy_busy_donor(switching):
    assert switching.roles.flip(Role.DECODE, "reactive") is None
    assert switching.roles.held_donor == "p1"
    assert switching.held_for_switch() == {"p1"}
    assert "holding p1" in switching.roles.flips_refused[-1][2]


def test_an_engine_side_switch_moves_an_idle_donor_and_ends_holds(switching):
    switching.roles.flip(Role.DECODE, "reactive")
    switching.monitor.first_token("p1", "r1")

    assert switching.roles.flip(Role.DECODE, "reactive").iid == "p1"
    assert switching.switch_holds == {}


def test_an_advisory_engine_side_switch_holds_no_donor(switching):
    switching.advisory = True

    switching.roles.flip(Role.DECODE, "reactive")

    assert switching.switch_holds == {}
    assert "no idle prefill engine" in switching.roles.flips_refused[-1][2]


def test_forget_and_membership_changes_drop_role_state(switching):
    switching.roles.flip(Role.DECODE, "reactive")

    switching.roles.membership_changed()
    switching.roles.forget("p1")

    assert switching.roles.held_donor is None


def test_shared_device_profiles_exclude_an_unmeasured_role_mix(fleet, store, make_profile):
    scheduler = fleet("PD")
    for iid, role in (("p0", "prefill"), ("d1", "decode")):
        store.put(
            make_profile(
                iid,
                colocated_group="g0",
                colocated_target_role=role,
                colocated_prefill_engines=1,
                colocated_decode_engines=1,
                colocated_prefill_rps=1.0,
                colocated_decode_rps=1.0,
            )
        )

    donor, reason = scheduler.roles.planned_donor(Role.PREFILL)

    assert donor is None
    assert "shared-device" in reason


def test_a_move_to_decode_leaves_the_engines_next_handoff_out_of_its_delay(
    fleet, request_for, clock
):
    scheduler = fleet()
    monitor = scheduler.monitor
    for engine in ("p0", "p1"):
        monitor.dispatched(engine, request_for(f"warm-{engine}", phase="decode"))
        monitor.first_token("d2", f"warm-{engine}")
        monitor.output_token(engine, f"warm-{engine}")
        monitor.finished(engine, f"warm-{engine}")

    moved = scheduler.roles.flip(Role.DECODE, "reactive")
    for rid, handoff in (("r1", 4.0), ("r2", 1.0)):
        monitor.dispatched(moved.iid, request_for(rid, phase="decode"))
        monitor.first_token("p1", rid)
        clock.advance(handoff)
        monitor.output_token(moved.iid, rid)
    monitor.roll_interval()

    assert monitor.handoff_delay(moved.iid) == 1.0


def test_the_flip_cost_of_a_prefill_engine_counts_one_curve_constant(fleet, request_for):
    scheduler = fleet("PD")
    for rid, length in (("r0", 100), ("r1", 200)):
        scheduler.monitor.dispatched("p0", request_for(rid, length))

    cost = scheduler.roles.flip_cost(scheduler.monitor.instances["p0"])

    assert cost == (1.0, pytest.approx(0.1 + 0.2 + 0.01))


def test_an_engine_switching_to_decode_counts_toward_the_decode_minimum(fleet):
    scheduler = fleet("PPPD")
    scheduler.on_flip = lambda inst, role: scheduler.availability.switching.add(inst.iid)
    scheduler.eject("d3", "liveness")

    assert scheduler.roles.restore_decode_floor().iid == "p0"
    assert scheduler.roles.restore_decode_floor() is None

    assert [flip.iid for flip in scheduler.roles.flips] == ["p0"]


def test_a_transfer_refresh_of_the_last_decode_engine_moves_no_engine(fleet):
    scheduler = fleet("PPD")
    scheduler.availability.switching.add("d2")

    assert scheduler.roles.restore_decode_floor() is None
    assert scheduler.roles.flips == []


def test_an_ejected_engine_that_switches_role_leaves_decode_below_its_minimum(fleet):
    scheduler = fleet("PPD")
    scheduler.availability.switching.add("d2")
    scheduler.eject("d2", "liveness")

    assert scheduler.roles.restore_decode_floor().iid == "p0"


def test_a_busy_decode_engine_held_for_a_refresh_leaves_decode_below_its_minimum(
    fleet, request_for
):
    scheduler = fleet("PPD")
    scheduler.monitor.dispatched("d2", request_for("r0", phase="decode"))
    scheduler.availability.switching.add("d2")

    assert scheduler.roles.restore_decode_floor().iid == "p0"


@pytest.mark.parametrize(
    ("roles", "busy", "requires_idle", "donors"),
    [
        pytest.param("PPD", ["p0", "p1"], True, ["p0", "p1"], id="busy-prefill"),
        pytest.param("PPD", ["p0"], True, [], id="idle-prefill"),
        pytest.param("PD", ["p0"], True, [], id="last-prefill"),
        pytest.param("PPDD", ["p0", "p1"], True, [], id="decode-left"),
        pytest.param("PPD", ["p0", "p1"], False, [], id="busy-engines-switch"),
    ],
)
def test_busy_donors_are_the_engines_that_a_lost_decode_role_waits_for(
    fleet, request_for, roles, busy, requires_idle, donors
):
    scheduler = fleet(roles)
    scheduler.switch_requires_idle = requires_idle
    for iid in busy:
        scheduler.monitor.dispatched(iid, request_for(f"r-{iid}"))
    scheduler.eject(f"d{roles.index('D')}", "liveness")

    assert [inst.iid for inst in scheduler.roles.busy_donors(Role.DECODE)] == donors
