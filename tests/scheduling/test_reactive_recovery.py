"""How the reactive controller recovers TTFT and early decode, and holds occupied transitions."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace

import httpx

from narwhal.profiling.model import Profile
from narwhal.scheduling.controller import ReactiveController
from narwhal.scheduling.reactive import Departure
from narwhal.serving.response import RequestStreamResponse
from narwhal.serving.schemas import ControllerDecisionOut
from narwhal.serving.seats import prefill_seats
from narwhal.types import Phase, Request, Role
from tests.scheduling.reactive_fleets import Fleet
from tests.wire import engine_transports


class ProjectedTTFTRecoveryTests(unittest.TestCase):
    """An offer's projected TTFT breach wakes one guarded evaluation of the adjacent D-to-P move."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.fleet = Fleet(directory.name)
        self.addCleanup(self.fleet.telemetry.stop)
        self.fleet.pressure = {Role.PREFILL: 0.1, Role.DECODE: 0.4}
        self.assertIsNone(self.fleet.controller.step())

    def queue(self, count: int, *, input_len: int = 100) -> list[Request]:
        """Publish FIFO prefill work at the current monotonic time."""
        requests = []
        for index in range(count):
            request = Request(
                f"urgent-{index}",
                input_len,
                wanted_len=10,
                arrived_at=self.fleet.now,
            )
            self.fleet.monitor.waiting[request.rid] = request
            requests.append(request)
        return requests

    def test_offer_wakes_before_cadence_and_applies_one_adjacent_move(self) -> None:
        fleet = self.fleet
        last_step = fleet.controller._last_step
        requests = self.queue(11)
        fleet.now += 0.1
        self.assertTrue(fleet.controller.note_prefill_risk(requests[-1]))
        moved = fleet.controller.step(urgent=True)
        self.assertIsNotNone(moved)
        self.assertLess(fleet.now - last_step, fleet.controller.step_s)
        self.assertEqual(len(fleet.monitor.pool(Role.PREFILL)), 2)
        decision = fleet.scheduler.roles._last_decision
        self.assertEqual(decision["eligibility_rule"], "projected_ttft_recovery")
        self.assertLess(decision["event_to_evaluation_s"], 0.8)
        self.assertGreater(decision["projected_ttft_s"], fleet.scheduler.slo.ttft_s)
        self.assertGreater(decision["projected_ttft_improvement_s"], 0)

    def test_prompts_beyond_the_profile_leave_fleet_profiles_complete(self) -> None:
        fleet = self.fleet
        for row in fleet.profiles.all_profiles():
            fleet.profiles.put(replace(row, prefill_max_tokens=50))
        fleet.monitor.dispatched("e0", Request("resident", 100, wanted_len=10))
        requests = self.queue(11)
        fleet.now += 0.1
        self.assertTrue(fleet.controller.note_prefill_risk(requests[-1]))
        self.assertIsNotNone(fleet.controller.step(urgent=True))
        decision = fleet.scheduler.roles._last_decision
        self.assertEqual(decision["eligibility_rule"], "projected_ttft_recovery")
        self.assertEqual(len(fleet.monitor.pool(Role.PREFILL)), 2)

    def test_concurrent_risky_offers_coalesce_into_one_evaluation(self) -> None:
        fleet = self.fleet
        requests = self.queue(12)
        self.assertTrue(fleet.controller.note_prefill_risk(requests[-2]))
        self.assertTrue(fleet.controller.note_prefill_risk(requests[-1]))
        self.assertIsNotNone(fleet.controller.step(urgent=True))
        self.assertEqual(len(fleet.scheduler.roles.flips), 1)
        self.assertEqual(fleet.scheduler.roles._last_decision["urgent_signals"], 2)

    def test_drained_queue_clears_the_coalesced_event(self) -> None:
        fleet = self.fleet
        requests = self.queue(11)
        self.assertTrue(fleet.controller.note_prefill_risk(requests[-1]))
        fleet.monitor.waiting.clear()
        self.assertIsNone(fleet.controller.step(urgent=True))
        self.assertEqual(fleet.scheduler.roles.flips, [])
        self.assertIsNone(fleet.controller._prefill_urgency)

    def test_new_control_epoch_clears_urgent_state(self) -> None:
        fleet = self.fleet
        request = self.queue(11)[-1]
        self.assertTrue(fleet.controller.note_prefill_risk(request))
        fleet.controller.clear_prefill_risk()
        self.assertIsNone(fleet.controller._prefill_urgency)
        self.assertIsNone(fleet.controller.step(urgent=True))

    def test_isolated_large_prompt_records_zero_candidate_gain(self) -> None:
        fleet = self.fleet
        request = self.queue(1, input_len=1100)[0]
        self.assertTrue(fleet.controller.note_prefill_risk(request))
        self.assertIsNone(fleet.controller.step(urgent=True))
        decision = fleet.scheduler.roles._last_decision
        self.assertEqual(
            decision["reason"],
            "projected TTFT recovery requires a strict prefill improvement",
        )
        self.assertEqual(decision["projected_ttft_improvement_s"], 0.0)

    def test_persistent_risk_progresses_through_separate_adjacent_moves(self) -> None:
        fleet = self.fleet
        requests = self.queue(25)
        self.assertTrue(fleet.controller.note_prefill_risk(requests[-1]))
        self.assertIsNotNone(fleet.controller.step(urgent=True))
        self.assertEqual(len(fleet.monitor.pool(Role.PREFILL)), 2)
        self.assertTrue(fleet.controller.prefill_risk_pending)
        self.assertIsNotNone(fleet.controller.step(urgent=True))
        self.assertEqual(len(fleet.monitor.pool(Role.PREFILL)), 3)
        self.assertEqual([flip.to for flip in fleet.scheduler.roles.flips], [Role.PREFILL] * 2)

    def test_urgent_move_retains_profile_capacity_evidence_and_floor_guards(self) -> None:
        fleet = self.fleet
        requests = self.queue(11)
        fleet.profiles._by_id.pop("e5")
        self.assertTrue(fleet.controller.note_prefill_risk(requests[-1]))
        self.assertIsNone(fleet.controller.step(urgent=True))
        self.assertEqual(
            fleet.scheduler.roles._last_decision["reason"],
            "projected TTFT recovery requires fleet profiles",
        )

        fleet.profiles.put(
            Profile(
                "e5",
                0.0,
                0.001,
                0.0,
                0.000001,
                0.001,
                kv_capacity_tokens=100_000,
                decode_min_requests=1,
                decode_max_requests=100,
                decode_min_kv_tokens=1,
                decode_max_kv_tokens=100_000,
                decode_fit_mape=0.0,
                decode_cv_mape=0.0,
            )
        )
        fleet.scheduler.min_decode = 5
        self.assertTrue(fleet.controller.note_prefill_risk(requests[-1]))
        self.assertIsNone(fleet.controller.step(urgent=True))
        self.assertEqual(
            fleet.scheduler.roles._last_decision["reason"], "min_decode blocks the adjacent split"
        )

        fleet.scheduler.min_decode = 1
        fleet.controller.safety.note_risk_event("first_token_timeout")
        self.assertTrue(fleet.controller.note_prefill_risk(requests[-1]))
        self.assertIsNone(fleet.controller.step(urgent=True))
        self.assertEqual(fleet.scheduler.roles._last_decision["evidence_blocked_gate"], "risk")

    def test_urgent_move_retains_decode_capacity_guard(self) -> None:
        fleet = self.fleet
        requests = self.queue(11)
        requests[0].wanted_len = 1_000_000
        self.assertTrue(fleet.controller.note_prefill_risk(requests[-1]))
        self.assertIsNone(fleet.controller.step(urgent=True))
        decision = fleet.scheduler.roles._last_decision
        self.assertEqual(decision["reason"], "decode profile does not cover proposed work")
        self.assertGreater(decision["pending_decode_tokens"], decision["decode_kv_capacity_tokens"])

    def test_urgent_move_retains_pin_dwell_and_resident_guards(self) -> None:
        fleet = self.fleet
        requests = self.queue(11)
        fleet.scheduler.pinned = frozenset(f"e{index}" for index in range(1, 6))
        self.assertTrue(fleet.controller.note_prefill_risk(requests[-1]))
        self.assertIsNone(fleet.controller.step(urgent=True))
        self.assertIn("pins", fleet.scheduler.roles._last_decision["reason"])

        fleet.scheduler.pinned = frozenset()
        fleet.scheduler.roles._last_flip = {f"e{index}": fleet.now for index in range(1, 6)}
        self.assertTrue(fleet.controller.note_prefill_risk(requests[-1]))
        self.assertIsNone(fleet.controller.step(urgent=True))
        self.assertEqual(
            fleet.scheduler.roles._last_decision["reason"], "source engine dwell has not elapsed"
        )

        fleet.scheduler.roles._last_flip.clear()
        fleet.scheduler.th.flip_resident_guard = 2
        for iid in ("e1", "e2", "e3", "e4", "e5"):
            for index in range(3):
                fleet.monitor.dispatched(
                    iid,
                    Request(f"resident-{iid}-{index}", 100, phase=Phase.DECODE),
                )
        self.assertTrue(fleet.controller.note_prefill_risk(requests[-1]))
        self.assertIsNone(fleet.controller.step(urgent=True))
        self.assertIn("flip_resident_guard", fleet.scheduler.roles._last_decision["reason"])

    def test_urgent_move_uses_a_live_donor_while_an_engine_is_unavailable(self) -> None:
        """With one engine unavailable, projected-TTFT recovery flips another engine to prefill."""
        fleet = self.fleet
        requests = self.queue(11)
        fleet.scheduler.drain("e5")
        self.assertTrue(fleet.controller.note_prefill_risk(requests[-1]))
        moved = fleet.controller.step(urgent=True)
        self.assertIsNotNone(moved)
        self.assertNotEqual(moved.iid, "e5")
        self.assertEqual(fleet.scheduler.roles.flips[-1].to, Role.PREFILL)


class EarlyDecodeRecoveryTests(unittest.TestCase):
    """Decode pressure wakes one guarded evaluation of the adjacent P-to-D move."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.fleet = Fleet(directory.name)
        self.addCleanup(self.fleet.telemetry.stop)
        fleet = self.fleet
        for iid in ("e1", "e2"):
            fleet.monitor.instances[iid].role = Role.PREFILL
        # Observed decode load stays below expand while decode slots run full.
        fleet.pressure = {Role.PREFILL: 0.3, Role.DECODE: 0.5}
        fleet.controller.decode_recovery_enabled = True
        self.assertIsNone(fleet.controller.step())
        for iid in fleet.monitor.instances:
            fleet.profiles.put(replace(fleet.profiles.get(iid), decode_max_requests=4))
        for iid in ("e3", "e4", "e5"):
            for index in range(4):
                fleet.monitor.dispatched(
                    iid, Request(f"{iid}-{index}", 100, phase=Phase.DECODE, wanted_len=400)
                )
        fleet.now += 0.1

    def refuse(self, count: int = 1) -> None:
        """Refuse `count` requests for their decode slot wait, as admission does."""
        for index in range(count):
            self.fleet.scheduler.slot_refusals.note(
                Request(f"refused-{index}", 100, wanted_len=400)
            )
            self.assertTrue(self.fleet.controller.note_slot_refusal())

    def reason(self) -> str:
        return str(self.fleet.scheduler.roles._last_decision["reason"])

    def next_evaluation(self) -> None:
        """Advance past the spacing between early decode evaluations."""
        self.fleet.now += self.fleet.controller.step_s + 0.5

    def test_off_by_default_arms_nothing(self) -> None:
        fleet = self.fleet
        default = ReactiveController(
            fleet.monitor,
            fleet.scheduler,
            clock=lambda: fleet.now,
            window_s=120.0,
            confirmations=2,
            utilization=0.8,
            min_arrivals=10,
            demand_floor=0.1,
        )
        self.assertFalse(default.decode_recovery_enabled)
        fleet.controller.decode_recovery_enabled = False
        fleet.scheduler.slot_refusals.note(Request("refused", 100, wanted_len=400))
        self.assertFalse(fleet.controller.note_slot_refusal())
        self.assertFalse(fleet.controller.decode_risk_pending)
        before = fleet.scheduler.roles._last_decision
        self.assertIsNone(fleet.controller.step(urgent=True))
        self.assertIs(fleet.scheduler.roles._last_decision, before)
        self.assertEqual(fleet.scheduler.roles.flips, [])

    def test_slot_refusal_wakes_before_cadence_and_applies_one_move_to_decode(self) -> None:
        fleet = self.fleet
        last_step = fleet.controller._last_step
        self.refuse()
        self.assertTrue(fleet.controller.decode_risk_pending)
        moved = fleet.controller.step(urgent=True)
        self.assertIsNotNone(moved)
        self.assertLess(fleet.now - last_step, fleet.controller.step_s)
        self.assertEqual(fleet.controller._last_step, last_step)
        self.assertEqual(len(fleet.monitor.pool(Role.DECODE)), 4)
        self.assertEqual([flip.to for flip in fleet.scheduler.roles.flips], [Role.DECODE])
        decision = fleet.scheduler.roles._last_decision
        self.assertEqual(
            (decision["result"], decision["eligibility_rule"], decision["decision_basis"]),
            ("applied", "early_decode_recovery", "early_decode_recovery"),
        )
        self.assertEqual(decision["urgent_signals"], 1)
        self.assertEqual(decision["required_confirmations"], 1)
        self.assertLess(decision["observed_decode_ratio"], fleet.scheduler.th.expand)
        self.assertLess(decision["candidate_decode_ratio"], decision["current_decode_ratio"])
        self.assertGreater(decision["projected_decode_improvement"], 0)
        self.assertLessEqual(decision["projected_ttft_ratio"], fleet.scheduler.th.shrink)
        self.assertEqual(decision["event_to_evaluation_s"], 0.0)
        # A move to decode re-arms the consolidation evidence window.
        self.assertEqual(fleet.controller.safety._risk_kind, "p_to_d_recovery")
        self.assertFalse(fleet.controller.decode_risk_pending)
        ControllerDecisionOut.model_validate(decision)

    def test_decode_load_without_a_recent_refusal_runs_no_evaluation(self) -> None:
        fleet = self.fleet
        fleet.pressure[Role.DECODE] = 3.3
        self.assertGreaterEqual(fleet.scheduler.pool_load(Role.DECODE), fleet.scheduler.th.expand)
        before = fleet.scheduler.roles._last_decision
        self.assertIsNone(fleet.controller.step(urgent=True))
        # A refusal older than step_s leaves the event without a decision at any decode load.
        fleet.scheduler.slot_refusals.note(Request("refused", 100, wanted_len=400))
        self.assertTrue(fleet.controller.note_slot_refusal())
        self.next_evaluation()
        # A scheduled pass has just run, so this wake evaluates only the decode event.
        fleet.controller._last_step = fleet.now
        self.assertIsNone(fleet.controller.step(urgent=True))
        self.assertFalse(fleet.controller.decode_risk_pending)
        self.assertIs(fleet.scheduler.roles._last_decision, before)
        self.assertEqual(fleet.scheduler.roles.flips, [])

    def test_concurrent_refusals_coalesce_into_one_evaluation(self) -> None:
        fleet = self.fleet
        self.refuse(3)
        self.assertIsNotNone(fleet.controller.step(urgent=True))
        self.assertEqual(len(fleet.scheduler.roles.flips), 1)
        decision = fleet.scheduler.roles._last_decision
        self.assertEqual(decision["urgent_signals"], 3)

    def test_pressure_gone_at_evaluation_drops_the_event_without_a_decision(self) -> None:
        fleet = self.fleet
        # No refusal within step_s and observed decode load below expand.
        self.assertTrue(fleet.controller.note_slot_refusal())
        before = fleet.scheduler.roles._last_decision
        self.assertIsNone(fleet.controller.step(urgent=True))
        self.assertIs(fleet.scheduler.roles._last_decision, before)
        self.assertFalse(fleet.controller.decode_risk_pending)
        self.assertEqual(fleet.scheduler.roles.flips, [])

    def test_new_control_epoch_clears_the_decode_event(self) -> None:
        fleet = self.fleet
        self.refuse()
        fleet.controller.clear_decode_risk()
        self.assertFalse(fleet.controller.decode_risk_pending)
        self.assertIsNone(fleet.controller.step(urgent=True))
        self.assertEqual(fleet.scheduler.roles.flips, [])

    def test_projected_ttft_recovery_takes_precedence_and_the_decode_event_waits(self) -> None:
        fleet = self.fleet
        for index in range(40):
            request = Request(f"urgent-{index}", 100, wanted_len=10, arrived_at=fleet.now)
            fleet.monitor.waiting[request.rid] = request
        self.assertTrue(fleet.controller.note_prefill_risk(request))
        self.refuse()
        self.assertIsNotNone(fleet.controller.step(urgent=True))
        self.assertEqual(
            fleet.scheduler.roles._last_decision["eligibility_rule"], "projected_ttft_recovery"
        )
        self.assertTrue(fleet.controller.decode_risk_pending)
        fleet.monitor.waiting.clear()
        # The waiting decode evaluation runs next and holds the reverse of the move to prefill.
        self.assertIsNone(fleet.controller.step(urgent=True))
        decision = fleet.scheduler.roles._last_decision
        self.assertEqual(
            (decision["eligibility_rule"], decision["reason"]),
            (
                "early_decode_recovery",
                "early decode recovery holds the reverse of a recent move to prefill",
            ),
        )
        self.assertEqual([flip.to for flip in fleet.scheduler.roles.flips], [Role.PREFILL])
        self.assertFalse(fleet.controller.decode_risk_pending)

    def test_urgent_move_retains_profile_floor_and_departure_guards(self) -> None:
        fleet = self.fleet
        profile = fleet.profiles._by_id.pop("e5")
        self.refuse()
        self.assertIsNone(fleet.controller.step(urgent=True))
        decision = fleet.scheduler.roles._last_decision
        self.assertEqual(decision["reason"], "early decode recovery requires fleet profiles")
        self.assertEqual(
            (decision["eligibility_rule"], decision["prefill"]), ("early_decode_recovery", 2)
        )
        fleet.profiles.put(profile)

        self.next_evaluation()
        fleet.scheduler.min_prefill = 3
        self.refuse()
        self.assertIsNone(fleet.controller.step(urgent=True))
        self.assertEqual(self.reason(), "min_prefill blocks the adjacent split")
        fleet.scheduler.min_prefill = 1

        self.next_evaluation()
        fleet.controller.reactive.departure = Departure(1, fleet.now, moved=True)
        self.refuse()
        self.assertIsNone(fleet.controller.step(urgent=True))
        self.assertEqual(self.reason(), "departure toward prefill holds the reverse move")
        self.assertEqual(fleet.scheduler.roles.flips, [])

    def test_cooldown_and_dwell_arm_no_evaluation_and_pins_hold_the_move(self) -> None:
        fleet = self.fleet
        roles = fleet.scheduler.roles
        fleet.scheduler.slot_refusals.note(Request("refused", 100, wanted_len=400))
        roles._last_p2d_flip = fleet.now
        self.assertFalse(fleet.controller.note_slot_refusal())
        self.assertFalse(fleet.controller.decode_risk_pending)
        roles._last_p2d_flip = 0.0

        roles._last_flip = dict.fromkeys(("e0", "e1", "e2"), fleet.now)
        self.assertFalse(fleet.controller.note_slot_refusal())
        self.assertFalse(fleet.controller.decode_risk_pending)
        roles._last_flip.clear()

        fleet.scheduler.pinned = frozenset({"e0", "e1", "e2"})
        self.refuse()
        self.assertIsNone(fleet.controller.step(urgent=True))
        self.assertIn("pins", self.reason())
        self.assertEqual(fleet.scheduler.roles.flips, [])

    def test_a_cooldown_that_starts_after_arming_drops_the_event(self) -> None:
        fleet = self.fleet
        self.refuse()
        self.assertTrue(fleet.controller.decode_risk_pending)
        last = fleet.scheduler.roles._last_decision
        fleet.scheduler.roles._last_p2d_flip = fleet.now
        self.assertIsNone(fleet.controller.step(urgent=True, scheduled=False))
        self.assertIsNone(fleet.controller._decode_urgency)
        self.assertIs(fleet.scheduler.roles._last_decision, last)

    def test_no_split_with_one_more_decode_engine_reports_the_prefill_floor(self) -> None:
        fleet = self.fleet
        for iid in ("e1", "e2"):
            fleet.monitor.instances[iid].role = Role.DECODE
        self.refuse()
        self.assertIsNone(fleet.controller.step(urgent=True))
        self.assertEqual(self.reason(), "min_prefill blocks the adjacent split")

    def test_mixed_pressure_without_a_lower_objective_holds_the_move(self) -> None:
        fleet = self.fleet
        # Prefill load above shrink at 2P makes the move mixed, at a higher objective.
        fleet.pressure[Role.PREFILL] = 1.8
        self.refuse()
        self.assertIsNone(fleet.controller.step(urgent=True))
        decision = fleet.scheduler.roles._last_decision
        self.assertEqual(decision["reason"], "mixed pressure requires a lower projected objective")
        self.assertGreater(decision["projected_ttft_ratio"], fleet.scheduler.th.shrink)
        self.assertGreater(decision["projected_decode_improvement"], 0)
        self.assertLessEqual(decision["objective_delta"], 0)

    def test_a_scheduled_pass_runs_the_regular_evaluation_and_leaves_the_event(self) -> None:
        fleet = self.fleet
        self.refuse()
        fleet.advance()
        fleet.scheduler.slot_refusals.note(Request("refused-late", 100, wanted_len=400))
        fleet.controller.step(urgent=True, scheduled=True)
        decision = fleet.scheduler.roles._last_decision
        self.assertEqual(decision["at"], fleet.now)
        self.assertNotEqual(decision.get("eligibility_rule"), "early_decode_recovery")
        self.assertEqual(fleet.controller._last_step, fleet.now)
        self.assertTrue(fleet.controller.decode_risk_pending)
        self.assertIsNotNone(fleet.controller.step(urgent=True))
        self.assertEqual(
            fleet.scheduler.roles._last_decision["eligibility_rule"], "early_decode_recovery"
        )

    def test_persistent_pressure_evaluates_once_per_step(self) -> None:
        fleet = self.fleet
        fleet.pressure[Role.DECODE] = 3.3
        for advisory in (True, False):
            with self.subTest(advisory=advisory):
                fleet.scheduler.advisory = advisory
                fleet.controller._decode_evaluated_at = None
                events: list[dict] = []
                fleet.scheduler.on_control_event = events.append
                # Each second, a monitor pass and a refusal wake control.
                for _ in range(20):
                    fleet.advance(1)
                    fleet.controller.step()
                    fleet.scheduler.slot_refusals.note(Request("refused", 100, wanted_len=400))
                    fleet.controller.note_slot_refusal()
                    fleet.controller.step(urgent=True, scheduled=False)
                decisions = [
                    row
                    for row in events
                    if row["event"] == "controller_decision"
                    and row.get("eligibility_rule") == "early_decode_recovery"
                ]
                self.assertLessEqual(len(decisions), 20 // int(fleet.controller.step_s))
                self.assertTrue(decisions)
                if advisory:
                    self.assertEqual(len(decisions), 4)
                    self.assertEqual({row["result"] for row in decisions}, {"advisory"})
                else:
                    self.assertNotIn(
                        "decode cooldown has not elapsed", {row["reason"] for row in decisions}
                    )

    def test_early_decode_passes_leave_the_panic_count(self) -> None:
        fleet = self.fleet
        fleet.scheduler.th.panic_ratio = 1.0
        fleet.pressure[Role.DECODE] = 6.0
        roles = fleet.scheduler.roles
        roles._panic_sustained = 2
        fleet.scheduler.min_prefill = 3
        self.refuse()
        self.assertIsNone(fleet.controller.step(urgent=True))
        self.assertEqual(roles._panic_sustained, 2)

    def test_an_applied_early_decode_move_keeps_an_open_departure(self) -> None:
        fleet = self.fleet
        policy = fleet.controller.reactive
        departure = Departure(-1, fleet.now, moved=True)
        policy.departure = departure
        self.refuse()
        self.assertIsNotNone(fleet.controller.step(urgent=True))
        self.assertIs(policy.departure, departure)

    def test_an_approved_early_decode_move_waits_for_its_draining_donor(self) -> None:
        fleet = self.fleet
        policy = fleet.controller.reactive
        fleet.scheduler.switch_requires_idle = True
        for iid in ("e0", "e1", "e2"):
            fleet.monitor.dispatched(iid, Request(f"busy-{iid}", 100, wanted_len=10))
        policy.proposal, policy.confirmations = (4, False, "mixed_pressure"), 2
        self.refuse()
        self.assertIsNone(fleet.controller.step(urgent=True))
        self.assertIn("holding", self.reason())
        drain = policy.drain
        self.assertEqual(
            (drain.prefill, drain.rule, drain.confirmations), (2, "early_decode_recovery", 1)
        )
        self.assertEqual(fleet.scheduler.held_for_switch(), {drain.donor})
        self.assertEqual((policy.proposal, policy.confirmations), ((4, False, "mixed_pressure"), 2))
        # The next scheduled pass asks for the approved move and switches the idle donor.
        fleet.monitor.finished(drain.donor, f"busy-{drain.donor}")
        fleet.scheduler.slot_refusals.note(Request("refused-late", 100, wanted_len=400))
        moved = fleet.step()
        self.assertIsNotNone(moved)
        self.assertEqual(moved.iid, drain.donor)
        decision = fleet.scheduler.roles._last_decision
        self.assertEqual(
            (decision["result"], decision["eligibility_rule"]), ("applied", "early_decode_recovery")
        )

    def confirmation_span(self) -> float:
        controller = self.fleet.controller
        return controller.step_s * max(
            controller.confirmations_needed, self.fleet.scheduler.th.sustained_intervals
        )

    def test_a_scheduled_move_to_prefill_waits_out_the_span_after_an_early_move(self) -> None:
        fleet = self.fleet
        self.refuse()
        self.assertIsNotNone(fleet.controller.step(urgent=True))
        moved_at = fleet.now
        # The decode residents finish, and projected prefill load at 2P lies between shrink and
        # expand: the scheduled path prices source_shrink back to 3P.
        for inst in list(fleet.monitor.instances.values()):
            for rid in list(inst.decode):
                fleet.monitor.finished(inst.iid, rid)
        fleet.pressure[Role.PREFILL] = 1.6
        rows = []
        for _ in range(6):
            fleet.step()
            rows.append(dict(fleet.scheduler.roles._last_decision))
        within = [row for row in rows if row["at"] - moved_at < self.confirmation_span() - 1.0]
        self.assertTrue(within)
        for row in within:
            self.assertEqual(
                (row["result"], row["prefill"], row["eligibility_rule"], row["reason"]),
                (
                    "held",
                    3,
                    "source_shrink",
                    "a recent early decode recovery move holds the reverse move to prefill",
                ),
            )
            self.assertLessEqual(row["projected_ttft_ratio"], fleet.scheduler.th.expand)
        applied = [row for row in rows if row["result"] == "applied"]
        self.assertEqual(len(applied), 1)
        self.assertEqual(applied[0]["eligibility_rule"], "source_shrink")
        self.assertGreaterEqual(applied[0]["at"] - moved_at, self.confirmation_span())
        self.assertEqual(
            [flip.to for flip in fleet.scheduler.roles.flips], [Role.DECODE, Role.PREFILL]
        )

    def test_a_surge_move_to_prefill_still_reverses_an_early_move(self) -> None:
        fleet = self.fleet
        self.refuse()
        self.assertIsNotNone(fleet.controller.step(urgent=True))
        moved_at = fleet.now
        for inst in list(fleet.monitor.instances.values()):
            for rid in list(inst.decode):
                fleet.monitor.finished(inst.iid, rid)
        # Projected prefill load above expand at 2P makes the move to prefill a surge move.
        fleet.pressure[Role.PREFILL] = 2.4
        self.assertIsNotNone(fleet.step())
        decision = fleet.scheduler.roles._last_decision
        self.assertEqual(
            (decision["result"], decision["prefill"], decision["eligibility_rule"]),
            ("applied", 3, "source_shrink"),
        )
        self.assertGreater(decision["observed_prefill_ratio"], fleet.scheduler.th.expand)
        self.assertLess(decision["at"] - moved_at, self.confirmation_span())

    def test_an_early_move_waits_out_the_span_after_a_move_to_prefill(self) -> None:
        fleet = self.fleet
        self.assertIsNotNone(fleet.scheduler.roles.flip(Role.PREFILL, "reactive"))
        self.refuse()
        self.assertIsNone(fleet.controller.step(urgent=True))
        decision = fleet.scheduler.roles._last_decision
        self.assertEqual(
            (decision["result"], decision["eligibility_rule"], decision["reason"]),
            (
                "held",
                "early_decode_recovery",
                "early decode recovery holds the reverse of a recent move to prefill",
            ),
        )
        fleet.now += self.confirmation_span() + 0.5
        self.refuse()
        self.assertIsNotNone(fleet.controller.step(urgent=True))
        self.assertEqual(
            [flip.to for flip in fleet.scheduler.roles.flips], [Role.PREFILL, Role.DECODE]
        )

    def test_no_strict_decode_improvement_holds_the_move(self) -> None:
        fleet = self.fleet
        for inst in list(fleet.monitor.instances.values()):
            for rid in list(inst.decode):
                fleet.monitor.finished(inst.iid, rid)
        # Decode residents on every engine keep the resident batch of each split.
        for iid in fleet.monitor.instances:
            fleet.profiles.put(replace(fleet.profiles.get(iid), decode_max_requests=100))
            for index in range(2):
                fleet.monitor.dispatched(
                    iid, Request(f"{iid}-{index}", 5_000, phase=Phase.DECODE, wanted_len=10)
                )
        fleet.pressure[Role.DECODE] = 0.0
        self.refuse()
        self.assertIsNone(fleet.controller.step(urgent=True))
        decision = fleet.scheduler.roles._last_decision
        self.assertEqual(
            decision["reason"], "early decode recovery requires a strict decode improvement"
        )
        self.assertEqual(decision["projected_decode_improvement"], 0.0)
        self.assertEqual(fleet.scheduler.roles.flips, [])

    def test_held_evaluation_keeps_the_settled_run_departure_and_cadence(self) -> None:
        fleet = self.fleet
        policy = fleet.controller.reactive
        departure = Departure(-1, fleet.now)
        policy.departure = departure
        policy.settled_since, policy.balanced_since = 10.0, 20.0
        last_step = fleet.controller._last_step
        fleet.scheduler.min_prefill = 3
        self.refuse()
        self.assertIsNone(fleet.controller.step(urgent=True))
        decision = fleet.scheduler.roles._last_decision
        self.assertEqual(
            (decision["result"], decision["eligibility_rule"]), ("held", "early_decode_recovery")
        )
        self.assertIsNone(decision["steady_demand_s"])
        self.assertIs(policy.departure, departure)
        self.assertEqual((policy.settled_since, policy.balanced_since), (10.0, 20.0))
        self.assertEqual(fleet.controller._last_step, last_step)


class OccupiedTransitionTests(unittest.IsolatedAsyncioTestCase):
    async def test_resident_completion_and_cancellation_keep_original_decode(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        dispatches = []

        def engine(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            phase = (
                "prefill"
                if body.get("kv_transfer_params", {}).get("do_remote_decode")
                else "decode"
            )
            dispatches.append((request.url.host, phase, body["prompt"]))
            if phase == "prefill":
                return httpx.Response(
                    200,
                    json={
                        "kv_transfer_params": {
                            "remote_engine_id": request.url.host,
                            "remote_block_ids": [1],
                            "remote_host": "stub",
                            "remote_port": 0,
                        }
                    },
                )
            chunks = [
                "data: " + json.dumps({"choices": [{"text": str(index), "token_ids": [index]}]})
                for index in range(3)
            ]
            return httpx.Response(200, text="\n\n".join([*chunks, "data: [DONE]", ""]))

        fleet = Fleet(directory.name, **engine_transports(engine))
        self.addCleanup(fleet.telemetry.stop)
        self.addCleanup(fleet.journal.close)
        self.addAsyncCleanup(fleet.router.engines.aclose)
        router = fleet.router
        streams = []

        async def request(prompt):
            response = await router.serve(
                "/v1/completions",
                {
                    "prompt": prompt,
                    "max_tokens": 3,
                    "stream": True,
                },
                {},
            )
            self.assertIsInstance(response, RequestStreamResponse)
            self.addAsyncCleanup(response.aclose)
            streams.append(response)
            return response

        # Pins constrain role changes only; e1's much larger decode headroom makes it the
        # occupied source.
        fleet.scheduler.pinned = frozenset(f"e{i}" for i in range(2, 6))
        e1 = fleet.profiles.get("e1")
        fleet.profiles.put(
            replace(
                e1,
                tpot_intercept=0.0001,
                tpot_slope=e1.tpot_slope / 100,
                decode_max_kv_tokens=e1.decode_max_kv_tokens * 100,
                kv_capacity_tokens=e1.kv_capacity_tokens * 100,
            )
        )
        for index in range(5):
            response = await request(f"old{index}")
            # The engine's one transport read reaches the client as one write.
            frames = [
                frame for frame in (await anext(response.body_iterator)).split("\n\n") if frame
            ]
            self.assertEqual(frames[-1], "data: [DONE]")
            texts = [
                json.loads(f.removeprefix("data: "))["choices"][0]["text"] for f in frames[:-1]
            ]
            self.assertEqual(texts, ["0", "1", "2"])
        first, cancelled = streams[0], streams[1]
        self.assertEqual(first.lifecycle.decode_iid, "e1")
        self.assertEqual(cancelled.lifecycle.decode_iid, "e1")
        self.assertIsNone(fleet.step())
        self.assertIsNone(fleet.step())
        moved = fleet.step()
        self.assertIsNotNone(moved, fleet.scheduler.roles._last_decision)
        self.assertEqual(moved.iid, "e1")
        flip = fleet.scheduler.roles.flips[-1]
        self.assertEqual(
            flip.resident_ids, frozenset(response.lifecycle.rid for response in streams)
        )
        self.assertIsNone(flip.drained_s)
        self.assertIs(
            fleet.monitor.instances["e1"].decode[first.lifecycle.rid], first.lifecycle.request
        )
        # With e0's prefill seats held, a fresh original selects e1 in its new role.
        busy = [f"busy{index}" for index in range(max(1, prefill_seats(router, "e0")))]
        for rid in busy:
            fleet.monitor.dispatched("e0", Request(rid, 100))
        fresh = await request("fresh")
        self.assertEqual(fresh.lifecycle.prefill_iid, "e1")
        self.assertNotEqual(fresh.lifecycle.decode_iid, "e1")
        self.assertEqual(len(fleet.scheduler.roles.flips), 1)
        self.assertEqual(first.lifecycle.decode_iid, "e1")
        fleet.scheduler.roles.settle_drains()
        self.assertIsNone(flip.drained_s)
        # Cancellation and successful completion both release exactly once.
        await cancelled.aclose()
        await cancelled.aclose()
        fleet.scheduler.roles.settle_drains()
        self.assertIsNone(flip.drained_s)
        self.assertEqual(cancelled.lifecycle.decode_iid, "e1")
        self.assertEqual(set(moved.decode), flip.resident_ids - {cancelled.lifecycle.rid})
        fleet.advance(1)
        for response in streams:
            if response is not cancelled:
                remaining = [chunk async for chunk in response.body_iterator]
                done = sum("[DONE]" in chunk for chunk in remaining)
                self.assertEqual(done, 1 if response is fresh else 0)
                await response.aclose()
                self.assertEqual(response.lifecycle.tokens, 3)
        for rid in busy:
            fleet.monitor.finished("e0", rid)
        fleet.scheduler.roles.settle_drains()
        self.assertEqual(flip.drained_s, 1.0)
        self.assertEqual(
            (router.offered, router.served, router.cancelled, router.failed), (6, 5, 1, 0)
        )
        self.assertEqual(router.inflight, 0)
        self.assertEqual(router._seat_since, {})
        self.assertTrue(
            all(not i.decode and not i.prefill for i in fleet.monitor.instances.values())
        )
        rows = [json.loads(line) for line in fleet.journal.path.read_text().splitlines()]
        terminal = [row for row in rows if "terminal" in row]
        self.assertEqual(len(terminal), 6)
        self.assertEqual(len({row["rid"] for row in terminal}), 6)
        self.assertTrue(
            all(row["decode_iid"] == "e1" for row in terminal if row["rid"] in flip.resident_ids)
        )
        self.assertEqual({row["terminal"] for row in terminal}, {"completed", "cancelled"})
        self.assertTrue(all(row["attempts"] == row["decode_attempts"] == 1 for row in terminal))
        self.assertEqual(
            [row["decode_iid"] for row in terminal if row["rid"] == first.lifecycle.rid], ["e1"]
        )
        self.assertEqual(len(dispatches), 12)
