"""Check adjacent reactive role changes with deterministic CPU tests."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from unittest.mock import patch

from narwhal.profiling.model import Profile
from narwhal.scheduling.demand import Demand
from narwhal.scheduling.reactive import Departure, ReactivePolicy
from narwhal.serving.schemas import ControllerDecisionOut
from narwhal.types import Phase, Request, Role
from tests.scheduling.reactive_fleets import Fleet


class MixedPressureTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.fleet = Fleet(directory.name)
        self.addCleanup(self.fleet.telemetry.stop)

    def test_prefill_recovers_above_decode_shrink_after_confirmation(self) -> None:
        fleet = self.fleet
        self.assertIsNone(fleet.step())
        decision = fleet.scheduler.roles._last_decision
        self.assertEqual((decision["prefill"], decision["decode"]), (2, 4))
        self.assertGreater(decision["projected_tpot_ratio"], fleet.scheduler.th.shrink)
        self.assertGreater(decision["objective_delta"], fleet.controller.movement_margin)
        self.assertTrue(decision["decode_profile_covered"])
        self.assertTrue(decision["evidence_closed"])
        self.assertEqual(decision["reason"], "waiting for sustained demand")
        self.assertIsNone(fleet.step())
        self.assertIsNotNone(fleet.step())
        self.assertEqual(len(fleet.monitor.pool(Role.PREFILL)), 2)
        self.assertEqual(len(fleet.scheduler.roles.flips), 1)

    def test_decode_recovers_above_prefill_expand_when_decode_is_over_budget(self) -> None:
        fleet = self.fleet
        for iid in ("e1", "e2", "e3"):
            fleet.monitor.instances[iid].role = Role.PREFILL
        # At 4P2D decode runs at 1.5; at 3P3D prefill projects 1.1 and decode 1.0.
        fleet.pressure = {Role.PREFILL: 3.3, Role.DECODE: 3.0}
        rows = []
        for _ in range(6):
            fleet.step()
            rows.append(dict(fleet.scheduler.roles._last_decision))
        applied = [row for row in rows if row["result"] == "applied"]
        self.assertEqual(len(applied), 1)
        row = applied[0]
        self.assertEqual((row["current_prefill"], row["prefill"]), (4, 3))
        self.assertEqual(row["eligibility_rule"], "mixed_pressure")
        self.assertGreater(row["projected_ttft_ratio"], fleet.scheduler.th.expand)
        self.assertEqual(len(fleet.monitor.pool(Role.DECODE)), 3)
        ControllerDecisionOut.model_validate(row)

    def test_early_decode_passes_keep_the_scheduled_proposal_and_its_count(self) -> None:
        """Early decode evaluations between scheduled passes leave moves to prefill on schedule."""
        splits = {}
        for enabled in (False, True):
            directory = tempfile.TemporaryDirectory()
            self.addCleanup(directory.cleanup)
            fleet = Fleet(directory.name)
            self.addCleanup(fleet.telemetry.stop)
            fleet.controller.decode_recovery_enabled = enabled
            urgent = []
            for index in range(6):
                fleet.step()
                fleet.scheduler.slot_refusals.note(Request(f"refused-{index}", 100, wanted_len=10))
                if fleet.controller.note_slot_refusal():
                    fleet.controller.step(urgent=True, scheduled=False)
                    urgent.append(fleet.scheduler.roles._last_decision["eligibility_rule"])
            self.assertEqual(bool(urgent), enabled)
            self.assertEqual(set(urgent), {"early_decode_recovery"} if enabled else set())
            splits[enabled] = len(fleet.monitor.pool(Role.PREFILL))
        self.assertEqual(splits, {False: 3, True: 3})

    def test_configured_confirmation_count_and_transient_reset(self) -> None:
        fleet = self.fleet
        fleet.controller.confirmations_needed = 4
        self.assertIsNone(fleet.step())
        fleet.pressure[Role.PREFILL] = 0.9
        self.assertIsNone(fleet.step())
        self.assertEqual(fleet.controller.reactive.confirmations, 0)
        fleet.pressure[Role.PREFILL] = 6.0
        for _ in range(3):
            self.assertIsNone(fleet.step())
        self.assertIsNotNone(fleet.step())

    def test_a_draining_switch_donor_keeps_the_confirmed_move(self) -> None:
        fleet = self.fleet
        fleet.scheduler.switch_requires_idle = True
        decodes = fleet.monitor.pool(Role.DECODE)
        for index, inst in enumerate(decodes):
            inst.decode[f"r{index}"] = Request(f"r{index}", 100)
        # Scoring a move while it waits for confirmation holds no engine.
        self.assertIsNone(fleet.step())
        self.assertEqual(fleet.scheduler.held_for_switch(), set())
        self.assertIsNone(fleet.confirm())
        self.assertIn("holding", fleet.scheduler.roles._last_decision["reason"])
        (held,) = fleet.scheduler.held_for_switch()
        # Only a move to decode keeps its approval while the donor drains.
        self.assertIsNone(fleet.controller.reactive.drain)
        # Passes without an eligible move keep the proposal and the hold while the donor drains.
        fleet.pressure[Role.PREFILL] = 0.9
        for _ in range(4):
            self.assertIsNone(fleet.step())
        self.assertEqual(fleet.scheduler.held_for_switch(), {held})
        fleet.pressure[Role.PREFILL] = 6.0
        fleet.monitor.instances[held].decode.clear()
        moved = fleet.step()
        self.assertIsNotNone(moved)
        self.assertEqual(moved.iid, held)

    def approve_drain(self) -> str:
        """Approve 3P to 2P on busy SGLang engines and return the held prefill donor."""
        fleet = self.fleet
        fleet.scheduler.switch_requires_idle = True
        for iid in ("e1", "e2"):
            fleet.monitor.instances[iid].role = Role.PREFILL
        for inst in fleet.monitor.instances.values():
            residents = inst.prefill if inst.role is Role.PREFILL else inst.decode
            residents[inst.iid] = Request(inst.iid, 100, wanted_len=10)
        fleet.pressure = {Role.PREFILL: 0.3, Role.DECODE: 6.0}
        self.assertIsNone(fleet.step())
        drain = fleet.controller.reactive.drain
        self.assertEqual(fleet.scheduler.held_for_switch(), {drain.donor})
        return drain.donor

    def test_a_move_to_prefill_ends_a_drain_and_holds_its_own_donor(self) -> None:
        fleet = self.fleet
        donor = self.approve_drain()
        # A prefill surge with decode load below shrink at 4P admits the move at once.
        fleet.pressure = {Role.PREFILL: 6.0, Role.DECODE: 0.9}
        self.assertIsNone(fleet.step())
        decision = fleet.scheduler.roles._last_decision
        self.assertEqual((decision["current_prefill"], decision["prefill"]), (3, 4))
        (held,) = fleet.scheduler.held_for_switch()
        self.assertNotEqual(held, donor)
        self.assertIs(fleet.monitor.instances[held].role, Role.DECODE)
        self.assertIsNone(fleet.controller.reactive.drain)

    def test_a_waiting_move_to_prefill_releases_a_drain_donor(self) -> None:
        fleet = self.fleet
        self.approve_drain()
        fleet.pressure = {Role.PREFILL: 6.0, Role.DECODE: 2.5}
        self.assertIsNone(fleet.step())
        decision = fleet.scheduler.roles._last_decision
        self.assertEqual(decision["prefill"], 4)
        self.assertEqual(decision["reason"], "waiting for sustained demand")
        self.assertEqual(fleet.scheduler.held_for_switch(), set())
        self.assertIsNone(fleet.controller.reactive.drain)

    def test_sustained_mixed_pressure_converges_without_oscillation(self) -> None:
        fleet = self.fleet
        for index in range(60):
            noise = 0.05 if index % 2 else -0.05
            fleet.pressure = {Role.PREFILL: 6.0 + noise, Role.DECODE: 6.0 - noise}
            fleet.step()
        self.assertEqual(len(fleet.monitor.pool(Role.PREFILL)), 3)
        self.assertEqual([flip.to for flip in fleet.scheduler.roles.flips], [Role.PREFILL] * 2)
        self.assertGreater(fleet.scheduler.pool_load(Role.PREFILL), 1.0)
        self.assertGreater(fleet.scheduler.pool_load(Role.DECODE), 1.0)

    def test_open_departure_keeps_window_pricing_under_mixed_pressure(self) -> None:
        fleet = self.fleet
        policy = fleet.controller.reactive
        policy.departure = Departure(1, fleet.now)
        self.assertIsNotNone(fleet.confirm())
        decision = fleet.scheduler.roles._last_decision
        self.assertEqual(decision["result"], "applied")
        self.assertEqual(decision["eligibility_rule"], "mixed_pressure")
        self.assertEqual(decision["demand_horizon_s"], fleet.controller.window_s)
        self.assertEqual(decision["required_confirmations"], 3)
        self.assertFalse(policy.departure.moved)

    def test_candidate_uses_its_colocated_prefill_cost(self) -> None:
        """A 2P/4D candidate is priced from the profile rows measured at 2P/4D."""
        fleet = self.fleet
        for iid in fleet.monitor.instances:
            base = fleet.profiles.get(iid)
            for prefill, decode, multiplier in ((1, 5, 1.0), (2, 4, 10.0)):
                fleet.profiles.put(
                    replace(
                        base,
                        ttft_b=base.ttft_b * multiplier,
                        colocated_group="gpu-0",
                        colocated_target_role=(
                            Role.PREFILL.value
                            if iid == "e0" or (prefill == 2 and iid == "e1")
                            else Role.DECODE.value
                        ),
                        colocated_prefill_engines=prefill,
                        colocated_decode_engines=decode,
                        colocated_prefill_rps=1.0,
                        colocated_decode_rps=1.0,
                    )
                )
        fleet.profiles.bind_role_mix(
            dict.fromkeys(fleet.monitor.instances, "gpu-0"),
            lambda group: (1, 5),
            lambda iid: fleet.monitor.instances[iid].role,
        )
        fleet.controller._demand(fleet.now)
        snapshot = fleet.controller.scorer.capture(
            fleet.now,
            fleet.controller.last_demand,
            utilization=fleet.controller.utilization,
            observed_load=(0.0, 0.0),
            window_s=fleet.controller.window_s,
            step_s=fleet.controller.step_s,
        )
        self.assertEqual(len(snapshot.profile_options[1][1]), 6)
        self.assertGreater(
            snapshot.score(2).ttft_ratio,
            snapshot.score(1).ttft_ratio,
        )
        # Offered prompts beyond the candidate's prefill sweep leave its decode coverage intact.
        narrow_prefill = replace(
            snapshot,
            profile_options=(
                (
                    2,
                    tuple(
                        replace(p, prefill_max_tokens=50) for p in snapshot.profile_options[1][1]
                    ),
                ),
            ),
        )
        self.assertTrue(narrow_prefill.score(2).decode_profile_covered)

    def test_donor_selection_requires_the_measured_destination_roles(self) -> None:
        fleet = self.fleet
        for iid in fleet.monitor.instances:
            base = fleet.profiles.get(iid)
            for prefill, decode in ((1, 5), (2, 4)):
                fleet.profiles.put(
                    replace(
                        base,
                        colocated_group="gpu-0",
                        colocated_target_role=(
                            "prefill" if iid == "e0" or (prefill == 2 and iid == "e2") else "decode"
                        ),
                        colocated_prefill_engines=prefill,
                        colocated_decode_engines=decode,
                        colocated_prefill_rps=1.0,
                        colocated_decode_rps=1.0,
                    )
                )
        fleet.profiles.bind_role_mix(
            dict.fromkeys(fleet.monitor.instances, "gpu-0"),
            lambda group: (
                len(fleet.monitor.pool(Role.PREFILL)),
                len(fleet.monitor.pool(Role.DECODE)),
            ),
            lambda iid: fleet.monitor.instances[iid].role,
        )
        donor, reason = fleet.scheduler.roles.planned_donor(Role.PREFILL)
        self.assertEqual(donor.iid, "e2")
        self.assertEqual(reason, "")
        nominated, reason = fleet.scheduler.roles.planned_donor(
            Role.PREFILL, candidate=fleet.monitor.instances["e1"]
        )
        self.assertIsNone(nominated)
        self.assertIn("measured", reason)
        fleet.scheduler.pinned = frozenset({"e2"})
        self.assertIsNone(fleet.scheduler.roles.planned_donor(Role.PREFILL)[0])

    def _colocated_candidate(self, **changes) -> None:
        fleet = self.fleet
        for iid in fleet.monitor.instances:
            base = fleet.profiles.get(iid)
            for prefill, decode in ((1, 5), (2, 4)):
                row = replace(
                    base,
                    colocated_group="gpu-0",
                    colocated_target_role=(
                        "prefill" if iid == "e0" or (prefill == 2 and iid == "e1") else "decode"
                    ),
                    colocated_prefill_engines=prefill,
                    colocated_decode_engines=decode,
                    colocated_prefill_rps=1.0,
                    colocated_decode_rps=1.0,
                )
                fleet.profiles.put(replace(row, **changes) if prefill == 2 else row)
        fleet.profiles.bind_role_mix(
            dict.fromkeys(fleet.monitor.instances, "gpu-0"),
            lambda group: (
                len(fleet.monitor.pool(Role.PREFILL)),
                len(fleet.monitor.pool(Role.DECODE)),
            ),
            lambda iid: fleet.monitor.instances[iid].role,
        )

    def test_candidate_pending_decode_domain_blocks_role_change(self) -> None:
        fleet = self.fleet
        self._colocated_candidate(decode_max_kv_tokens=50)
        fleet.monitor.waiting["pending"] = Request("pending", 100, wanted_len=10)
        self.assertIsNone(fleet.confirm())
        self.assertFalse(fleet.scheduler.roles._last_decision["decode_profile_covered"])
        self.assertEqual(
            fleet.scheduler.roles._last_decision["reason"],
            "decode profile does not cover proposed work",
        )
        self.assertEqual(fleet.scheduler.roles.flips, [])

    def test_candidate_checks_inflight_decode_domain(self) -> None:
        fleet = self.fleet
        self._colocated_candidate()
        fleet.monitor.dispatched("e0", Request("pending", 100, wanted_len=10))
        snapshot = fleet.controller.scorer.capture(
            fleet.now,
            Demand(0.0, 0.0, 0, 0),
            utilization=0.8,
            observed_load=(0.0, 0.0),
        )
        self.assertEqual(snapshot.offered_outputs, ())
        candidates = dict(snapshot.profile_options)[2]
        for bounds, covered in (
            ({"decode_max_kv_tokens": 50}, False),
            ({"prefill_max_tokens": 50}, True),
            ({"decode_min_kv_tokens": 200, "prefill_min_tokens": 200}, True),
        ):
            with self.subTest(bounds=bounds):
                narrowed = replace(
                    snapshot,
                    profile_options=((2, tuple(replace(p, **bounds) for p in candidates)),),
                )
                self.assertEqual(narrowed.score(2).decode_profile_covered, covered)
        self.assertIsNotNone(fleet.confirm())

    def test_prefill_below_expand_preserves_source_shrink_gate(self) -> None:
        fleet = self.fleet
        fleet.pressure[Role.PREFILL] = 0.9
        self.assertIsNone(fleet.confirm())
        self.assertEqual(fleet.scheduler.roles._last_decision["eligibility_rule"], "source_shrink")
        self.assertEqual(fleet.scheduler.roles.flips, [])

    def test_ordinary_urgent_consolidation_keeps_single_confirmation(self) -> None:
        fleet = self.fleet
        fleet.pressure[Role.DECODE] = 0.4
        self.assertIsNotNone(fleet.step())
        self.assertEqual(fleet.scheduler.roles._last_decision["eligibility_rule"], "source_shrink")
        self.assertEqual(fleet.scheduler.roles._last_decision["required_confirmations"], 1)

    def test_zero_margin_still_requires_strict_mixed_pressure_improvement(self) -> None:
        fleet = self.fleet
        fleet.controller.movement_margin = 0.0
        fleet.pressure = {Role.PREFILL: 1.5, Role.DECODE: 6.0}
        self.assertIsNone(fleet.confirm())
        self.assertEqual(fleet.scheduler.roles._last_decision["objective_delta"], 0.0)
        self.assertEqual(fleet.scheduler.roles.flips, [])

    def test_incomplete_demand_requires_observed_pressure(self) -> None:
        fleet = self.fleet
        fleet.controller.saw_arrival(100, wanted_len=0, at=fleet.now)
        fleet.pressure = {Role.PREFILL: 0.9, Role.DECODE: 0.9}
        self.assertIsNone(fleet.confirm())
        self.assertIn("incomplete demand requires", fleet.scheduler.roles._last_decision["reason"])
        fleet.pressure = {Role.PREFILL: 6.0, Role.DECODE: 6.0}
        self.assertIsNotNone(fleet.confirm())
        self.assertFalse(fleet.scheduler.roles._last_decision["demand_complete"])
        self.assertEqual(
            fleet.scheduler.roles._last_decision["decision_basis"], "prefill_pressure_recovery"
        )

    def test_prompts_beyond_every_profile_keep_demand_complete(self) -> None:
        fleet = self.fleet
        for row in fleet.profiles.all_profiles():
            fleet.profiles.put(replace(row, prefill_max_tokens=50))
        self.assertIsNotNone(fleet.confirm())
        decision = fleet.scheduler.roles._last_decision
        self.assertTrue(decision["demand_complete"])
        self.assertEqual(decision["decision_basis"], "demand_projection")
        self.assertGreater(decision["arrivals_beyond_profile"], 0)
        ControllerDecisionOut.model_validate(decision)

    def test_retained_unsized_offer_with_parsed_arrivals_prices_complete_demand(self) -> None:
        fleet = self.fleet
        demand = fleet.controller.demand
        demand.unsized_pending += 1
        demand.resolve_unsized(at=fleet.now, retain=True)
        self.assertIsNotNone(fleet.confirm())
        decision = fleet.scheduler.roles._last_decision
        self.assertTrue(decision["demand_complete"])
        self.assertEqual(decision["decision_basis"], "demand_projection")
        self.assertEqual(decision["unsized_offers"], 1)
        ControllerDecisionOut.model_validate(decision)

    def test_held_decisions_report_beyond_profile_and_unsized_counts(self) -> None:
        fleet = self.fleet
        for row in fleet.profiles.all_profiles():
            fleet.profiles.put(replace(row, prefill_max_tokens=50))
        demand = fleet.controller.demand
        demand.unsized_pending += 1
        demand.resolve_unsized(at=fleet.now, retain=True)
        fleet.controller.saw_arrival(100, wanted_len=0, at=fleet.now)
        fleet.pressure = {Role.PREFILL: 0.9, Role.DECODE: 0.9}
        self.assertIsNone(fleet.step())
        decision = fleet.scheduler.roles._last_decision
        self.assertIn("incomplete demand requires", decision["reason"])
        self.assertGreater(decision["arrivals_beyond_profile"], 0)
        self.assertEqual(decision["unsized_offers"], 1)
        ControllerDecisionOut.model_validate(decision)

    def test_demand_prices_outputs_past_the_profiled_decode_length(self) -> None:
        fleet = self.fleet
        profiles = tuple(
            replace(p, decode_max_output_tokens=4) for p in fleet.profiles.all_profiles()
        )
        demand = fleet.controller.demand
        demand.saw_arrival(100, wanted_len=64, at=fleet.now)
        priced = demand.price_profiles(fleet.now, window_s=60.0, step_s=1.0, profiles=profiles)
        self.assertTrue(priced.complete)
        self.assertGreater(priced.decode_engines, 0.0)

    def test_demand_prices_prompts_below_the_profiled_prefill_sweep_at_its_shortest(self) -> None:
        fleet = self.fleet
        profiles = tuple(replace(p, prefill_min_tokens=100) for p in fleet.profiles.all_profiles())

        def offered(length: int):
            model = type(fleet.controller.demand)(
                fleet.monitor, fleet.scheduler, lambda: fleet.now, window_s=60.0, bucket_s=1.0
            )
            model.saw_arrival(length, wanted_len=4, at=fleet.now)
            return model.price_profiles(fleet.now, window_s=60.0, step_s=1.0, profiles=profiles)

        short, shortest = offered(10), offered(100)
        self.assertTrue(short.complete)
        self.assertGreater(short.prefill_engines, 0.0)
        self.assertAlmostEqual(short.prefill_engines, shortest.prefill_engines)

    def test_decode_capacity_prices_length_buckets_at_or_above_exact_demand(self) -> None:
        fleet = self.fleet
        profiles = fleet.profiles.all_profiles()
        demand = fleet.controller.demand
        shapes = [(400 + i, 200 + (7 * i) % 100) for i in range(200)]
        for input_len, wanted_len in shapes:
            demand.saw_arrival(input_len, wanted_len=wanted_len, at=fleet.now)

        def price() -> float:
            return demand.price_profiles(
                fleet.now, window_s=60.0, step_s=1.0, profiles=profiles
            ).decode_engines

        original = Profile.decode_rps
        with patch.object(Profile, "decode_rps", autospec=True, side_effect=original) as rps:
            bucketed = price()
        self.assertLess(rps.call_count, len(shapes) * len(profiles) / 2)
        with patch.object(type(demand), "_capacity_bucket", staticmethod(lambda tokens: tokens)):
            exact = price()
        self.assertGreater(exact, 0.0)
        self.assertGreaterEqual(bucketed, exact)
        self.assertLess(bucketed, exact * 1.2)

    def test_state_snapshots_reuse_the_controller_output_estimates(self) -> None:
        fleet = self.fleet
        demand = fleet.controller.demand
        demand.refresh_output_estimates()
        with patch.object(demand, "_output_estimates", wraps=demand._output_estimates) as rebuild:
            fleet.controller.safety.consolidation_evidence_snapshot()
            fleet.controller.safety.consolidation_evidence_snapshot()
            rebuild.assert_not_called()
            fleet.now += demand.window_s
            fleet.controller.safety.consolidation_evidence_snapshot()
            rebuild.assert_called_once()

    def test_state_snapshots_capture_evidence_once_per_demand_bucket(self) -> None:
        fleet = self.fleet
        safety = fleet.controller.safety
        with patch.object(safety, "capture", wraps=safety.capture) as capture:
            first = safety.consolidation_evidence_snapshot()
            self.assertEqual(safety.consolidation_evidence_snapshot(), first)
            self.assertEqual(capture.call_count, 1)
            safety.note_risk_event("first_token_timeout", at=fleet.now)
            self.assertEqual(
                safety.consolidation_evidence_snapshot()["risk_events"]["first_token_timeout"], 1
            )
            self.assertEqual(capture.call_count, 2)
            fleet.now += fleet.controller.demand.arrivals.bucket_s
            safety.consolidation_evidence_snapshot()
            self.assertEqual(capture.call_count, 3)

    def test_demand_prices_each_arrival_shape_once_per_profile_set(self) -> None:
        fleet = self.fleet
        profiles = fleet.profiles.all_profiles()
        demand = fleet.controller.demand
        for index in range(20):
            demand.saw_arrival(400 + index, wanted_len=200, at=fleet.now)

        def price(prefill_iids=None) -> float:
            return demand.price_profiles(
                fleet.now, window_s=60.0, step_s=1.0, profiles=profiles, prefill_iids=prefill_iids
            ).prefill_engines

        with patch.object(
            type(demand), "_arrival_price", wraps=type(demand)._arrival_price
        ) as arrival_price:
            first = price()
            shapes = arrival_price.call_count
            self.assertGreaterEqual(shapes, 20)
            self.assertEqual(price(), first)
            self.assertEqual(arrival_price.call_count, shapes)
            price({profiles[0].iid})
            self.assertEqual(arrival_price.call_count, 2 * shapes)
            # Split scoring alternates prefill pools; each keeps its prices.
            self.assertEqual(price(), first)
            price({profiles[0].iid})
            self.assertEqual(arrival_price.call_count, 2 * shapes)

    def test_missing_fleet_profile_blocks_mixed_pressure(self) -> None:
        fleet = self.fleet
        fleet.profiles._by_id.pop("e5")
        self.assertIsNone(fleet.confirm())
        self.assertEqual(
            fleet.scheduler.roles._last_decision["reason"], "mixed pressure requires fleet profiles"
        )

    def queued_prefill(self) -> None:
        fleet = self.fleet
        # An uncapped prompt leaves demand incomplete while no output has been delivered.
        fleet.controller.saw_arrival(100, wanted_len=0, at=fleet.now)
        for index in range(4):
            fleet.monitor.dispatched("e0", Request(f"active{index}", 100, wanted_len=10))
        for index in range(20):
            request = Request(f"queued{index}", 100, wanted_len=10)
            fleet.monitor.waiting[request.rid] = request

    def test_backlog_recovers_across_active_pressure_dips(self) -> None:
        fleet = self.fleet
        self.queued_prefill()
        for index, pressure in enumerate((1.2, 0.8, 0.7)):
            fleet.pressure[Role.PREFILL] = pressure
            moved = fleet.step()
            self.assertEqual(moved is not None, index == 2)
            decision = fleet.scheduler.roles._last_decision
            if index < 2:
                self.assertEqual(fleet.controller.reactive.confirmations, index + 1)
            self.assertFalse(decision["demand_complete"])
        self.assertGreater(decision["recovery_prefill_ratio"], 1)
        self.assertEqual(len(fleet.monitor.pool(Role.PREFILL)), 2)

    def test_clearing_backlog_resets_recovery_confirmation(self) -> None:
        fleet = self.fleet
        self.queued_prefill()
        fleet.pressure = {Role.PREFILL: 0.8, Role.DECODE: 0.4}
        self.assertIsNone(fleet.step())
        waiting = dict(fleet.monitor.waiting)
        fleet.monitor.waiting.clear()
        self.assertIsNone(fleet.step())
        self.assertEqual(fleet.controller.reactive.confirmations, 0)
        fleet.monitor.waiting.update(waiting)
        self.assertIsNone(fleet.step())
        self.assertIsNone(fleet.step())
        self.assertIsNotNone(fleet.step())
        self.assertFalse(fleet.scheduler.roles._last_decision["demand_complete"])

    def test_backlog_does_not_bypass_decode_capacity(self) -> None:
        fleet = self.fleet
        self.queued_prefill()
        fleet.monitor.waiting["large"] = Request("large", 100, wanted_len=1_000_000)
        fleet.pressure = {Role.PREFILL: 0.8, Role.DECODE: 0.4}
        self.assertIsNone(fleet.confirm())
        self.assertEqual(fleet.scheduler.roles.flips, [])
        self.assertFalse(fleet.scheduler.roles._last_decision["demand_complete"])
        self.assertGreater(
            fleet.scheduler.roles._last_decision["pending_decode_tokens"],
            fleet.scheduler.roles._last_decision["decode_kv_capacity_tokens"],
        )

    def test_decode_waiters_do_not_supply_prefill_recovery_pressure(self) -> None:
        fleet = self.fleet
        self.queued_prefill()
        for request in fleet.monitor.waiting.values():
            request.phase = Phase.DECODE
        fleet.pressure = {Role.PREFILL: 0.8, Role.DECODE: 0.4}
        self.assertIsNone(fleet.confirm())
        self.assertFalse(fleet.scheduler.roles._last_decision["demand_complete"])
        self.assertEqual(fleet.scheduler.roles._last_decision["queued_prefill_s"], 0)
        self.assertEqual(fleet.scheduler.roles.flips, [])

    def test_resident_batch_outside_profile_blocks_move(self) -> None:
        fleet = self.fleet
        profile = fleet.profiles.get("e1")
        fleet.profiles.put(replace(profile, decode_max_requests=1))
        for index in range(2):
            fleet.monitor.dispatched("e1", Request(f"resident{index}", 100, phase=Phase.DECODE))
        self.assertIsNone(fleet.confirm())
        self.assertEqual(
            fleet.scheduler.roles._last_decision["reason"],
            "decode profile does not cover proposed work",
        )
        self.assertEqual(len(fleet.monitor.instances["e1"].decode), 2)

    # The next three tests characterize the existing decode coverage guard, which the profiled
    # request maximum feeds. They pass before and after the profiler measures decode up to each
    # engine's sequence limit; that change decides which maximum the guard reads.

    def _decode_overload(self, profiled: int, residents: int) -> None:
        """Hold `residents` decode streams on each of four decode engines under decode pressure."""
        fleet = self.fleet
        fleet.monitor.instances["e1"].role = Role.PREFILL
        for iid in fleet.monitor.instances:
            fleet.profiles.put(replace(fleet.profiles.get(iid), decode_max_requests=profiled))
        for iid in ("e2", "e3", "e4", "e5"):
            for index in range(residents):
                fleet.monitor.dispatched(iid, Request(f"{iid}-{index}", 100, phase=Phase.DECODE))
        fleet.pressure = {Role.PREFILL: 0.4, Role.DECODE: 6.0}

    def test_decode_move_coverage_ends_at_the_profiled_request_maximum(self) -> None:
        # Moving from four to five decode engines spreads four engines' residents over
        # five, so a profile measured to 48 requests covers up to 60 residents per engine.
        for profiled, residents, covered in (
            (48, 60, True),
            (48, 61, False),
            (64, 61, True),
            (64, 80, True),
            (64, 81, False),
        ):
            with self.subTest(profiled=profiled, residents=residents):
                self.setUp()
                self._decode_overload(profiled, residents)
                snapshot = self.fleet.controller.scorer.capture(
                    self.fleet.now,
                    Demand(0.1, 3.0, 30, 0),
                    utilization=0.8,
                    observed_load=(0.1, 1.0),
                )
                candidate = snapshot.score(1)
                self.assertEqual(candidate.decode_requests_per_engine, 4 * residents / 5)
                self.assertEqual(candidate.decode_profile_covered, covered)

    def test_legs_waiting_for_a_seat_count_as_decode_queue_not_batch(self) -> None:
        # Each engine runs 64 sequences, so 17 of its 81 legs wait inside it for a seat.
        self._decode_overload(64, 81)
        self.fleet.monitor.sequence_limit = lambda iid: 64
        snapshot = self.fleet.controller.scorer.capture(
            self.fleet.now,
            Demand(0.1, 3.0, 30, 0),
            utilization=0.8,
            observed_load=(0.1, 1.0),
        )
        self.assertEqual(snapshot.resident_decode_requests, 4 * 64)
        current, candidate = snapshot.score(2), snapshot.score(1)
        self.assertEqual(candidate.decode_requests_per_engine, 4 * 64 / 5)
        self.assertTrue(candidate.decode_profile_covered)
        self.assertTrue(current.decode_profile_covered)
        # The waiting legs raise the decode wait at four engines above the handoff floor.
        floor = self.fleet.scheduler.handoff_s() * 4 / self.fleet.scheduler.slo.ttft_s
        self.assertGreater(dict(snapshot.decode_wait_ratios)[4], floor / 4)
        self.assertGreater(current.decode_queue_ratio, 0.0)

    def test_requests_refused_for_slot_wait_count_as_decode_demand(self) -> None:
        # Admission keeps the decode queue inside the TTFT budget, so the requests it refused
        # carry the decode pool's shortfall.
        fleet = self.fleet
        fleet.monitor.instances["e1"].role = Role.PREFILL
        for iid in fleet.monitor.instances:
            fleet.profiles.put(replace(fleet.profiles.get(iid), decode_max_requests=4))
        for iid in ("e2", "e3", "e4", "e5"):
            for index in range(4):
                fleet.monitor.dispatched(
                    iid, Request(f"{iid}-{index}", 100, phase=Phase.DECODE, wanted_len=400)
                )

        def ratios(step_s):
            snapshot = fleet.controller.scorer.capture(
                fleet.now,
                Demand(0.1, 3.0, 30, 0),
                utilization=0.8,
                observed_load=(0.1, 1.0),
                window_s=fleet.controller.window_s if step_s else None,
                step_s=step_s,
            )
            return dict(snapshot.decode_wait_ratios)

        quiet = ratios(fleet.controller.step_s)
        for index in range(40):
            fleet.scheduler.slot_refusals.note(Request(f"refused{index}", 100, wanted_len=400))
        refused = ratios(fleet.controller.step_s)
        self.assertGreater(refused[4], 1.0)
        self.assertGreater(refused[4], refused[5])
        self.assertGreater(refused[4], quiet[4])
        # Without a controller step the refusals are left out.
        self.assertEqual(ratios(None), quiet)

    def test_requests_held_by_a_waiting_decode_leg_add_no_prefill_work(self) -> None:
        self._decode_overload(64, 64)
        self.fleet.monitor.sequence_limit = lambda iid: 64
        base = self.fleet.controller.scorer.capture(
            self.fleet.now, Demand(0.1, 3.0, 30, 0), utilization=0.8, observed_load=(0.1, 1.0)
        )
        for index in range(8):
            leg = Request(f"gated{index}", 4_000)
            self.fleet.monitor.dispatched("e1", leg)
            leg.phase = Phase.DECODE
            self.fleet.monitor.dispatched("e2", leg)
        gated = self.fleet.controller.scorer.capture(
            self.fleet.now, Demand(0.1, 3.0, 30, 0), utilization=0.8, observed_load=(0.1, 1.0)
        )
        self.assertEqual(gated.resident_prefill_s, base.resident_prefill_s)
        self.assertEqual(gated.pending_decode_requests, base.pending_decode_requests + 8)
        self.assertEqual(self.fleet.scheduler.prefill_load(self.fleet.monitor.instances["e1"]), 0)

    def test_decode_residents_past_the_profile_hold_the_move_toward_decode(self) -> None:
        self._decode_overload(48, 61)
        for _ in range(6):
            self.assertIsNone(self.fleet.step())
            decision = self.fleet.scheduler.roles._last_decision
            self.assertEqual(decision["prefill"], 1)
            self.assertEqual(decision["reason"], "decode profile does not cover proposed work")
        self.assertEqual(len(self.fleet.monitor.pool(Role.DECODE)), 4)

    def test_a_profile_measured_past_the_residents_lets_decode_expand(self) -> None:
        self._decode_overload(64, 61)
        self.assertIsNotNone(self.fleet.step())
        self.assertEqual(self.fleet.scheduler.roles._last_decision["result"], "applied")
        self.assertEqual(len(self.fleet.monitor.pool(Role.DECODE)), 5)

    def test_sticky_decode_residents_keep_their_measured_batch_after_role_change(self) -> None:
        fleet = self.fleet
        for index in range(1, 6):
            iid = f"e{index}"
            profile = fleet.profiles.get(iid)
            fleet.profiles.put(replace(profile, decode_max_kv_tokens=1_200))
            fleet.monitor.dispatched(iid, Request(f"resident{index}", 1_000, phase=Phase.DECODE))
        snapshot = fleet.controller.scorer.capture(
            fleet.now,
            Demand(1.0, 0.1, 10, 10),
            utilization=0.8,
            observed_load=(0.0, 0.0),
        )
        candidate = snapshot.score(2)
        self.assertEqual(candidate.decode_tokens_per_engine, 1_000)
        self.assertTrue(candidate.decode_profile_covered)

    def test_pending_output_exceeding_kv_blocks_move(self) -> None:
        fleet = self.fleet
        # Pending output is priced before decode dispatch, against physical KV capacity.
        fleet.monitor.waiting["pending"] = Request("pending", 1, wanted_len=1_000_000)
        self.assertIsNone(fleet.confirm())
        decision = fleet.scheduler.roles._last_decision
        self.assertGreater(decision["pending_decode_tokens"], decision["decode_kv_capacity_tokens"])
        self.assertEqual(decision["pending_decode_requests"], 1)
        self.assertEqual(fleet.scheduler.roles.flips, [])

    def test_waiting_decode_work_does_not_expand_the_active_batch(self) -> None:
        fleet = self.fleet
        for iid in fleet.monitor.instances:
            fleet.profiles.put(replace(fleet.profiles.get(iid), decode_max_requests=2))
        fleet.monitor.instances["e1"].role = Role.PREFILL
        fleet.monitor.instances["e2"].role = Role.PREFILL
        for iid, count in (("e3", 2), ("e4", 1), ("e5", 1)):
            for index in range(count):
                fleet.monitor.dispatched(
                    iid, Request(f"{iid}-active-{index}", 100, phase=Phase.DECODE)
                )
        for index in range(100):
            request = Request(f"queued-{index}", 100, wanted_len=10, phase=Phase.DECODE)
            fleet.monitor.waiting[request.rid] = request
        snapshot = fleet.controller.scorer.capture(
            fleet.now,
            Demand(0.1, 3.0, 30, 0),
            utilization=0.8,
            observed_load=(0.1, 1.0),
        )
        expand_decode = snapshot.score(2)
        shrink_decode = snapshot.score(4)
        self.assertTrue(expand_decode.decode_profile_covered)
        self.assertLessEqual(expand_decode.decode_requests_per_engine, 2)
        self.assertTrue(shrink_decode.decode_profile_covered)
        self.assertGreater(shrink_decode.decode_queue_ratio, expand_decode.decode_queue_ratio)
        self.assertEqual(shrink_decode.pending_decode_requests, 100)

    def test_a_measured_handoff_delay_is_decode_pressure_scaled_by_decode_count(self) -> None:
        fleet = self.fleet
        fleet.monitor.instances["e1"].role = Role.PREFILL
        fleet.monitor.instances["e2"].role = Role.PREFILL
        engines = len(fleet.monitor.instances)
        decode = len(fleet.monitor.pool(Role.DECODE))
        with patch.object(fleet.scheduler, "handoff_s", return_value=fleet.scheduler.slo.ttft_s):
            snapshot = fleet.controller.scorer.capture(
                fleet.now,
                Demand(0.1, 0.1, 30, 0),
                utilization=0.8,
                observed_load=(0.1, 0.1),
            )
        for prefill in (1, 2, 3):
            self.assertAlmostEqual(
                snapshot.score(prefill).decode_queue_ratio, decode / (engines - prefill)
            )

    def test_idle_candidate_decoder_does_not_create_fractional_batch(self) -> None:
        fleet = self.fleet
        fleet.monitor.instances["e1"].role = Role.PREFILL
        fleet.monitor.instances["e2"].role = Role.PREFILL
        for iid in ("e3", "e4", "e5"):
            fleet.monitor.dispatched(iid, Request(f"{iid}-active", 100, phase=Phase.DECODE))
        snapshot = fleet.controller.scorer.capture(
            fleet.now,
            Demand(0.1, 2.0, 30, 0),
            utilization=0.8,
            observed_load=(0.1, 1.0),
        )
        expanded = snapshot.score(2)
        self.assertEqual(expanded.decode_requests_per_engine, 0.75)
        self.assertTrue(expanded.decode_profile_covered)

    def test_flip_resident_guard_blocks_a_heavy_donor(self) -> None:
        fleet = self.fleet
        fleet.scheduler.th.flip_resident_guard = 2
        for iid in ("e1", "e2", "e3", "e4", "e5"):
            for index in range(3):
                fleet.monitor.dispatched(iid, Request(f"{iid}-r{index}", 100, phase=Phase.DECODE))
        self.assertIsNone(fleet.confirm())
        self.assertIn("flip_resident_guard", fleet.scheduler.roles._last_decision["reason"])
        self.assertEqual(fleet.scheduler.roles.flips, [])
        fleet.scheduler.th.flip_resident_guard = 3
        self.assertIsNotNone(fleet.confirm())

    def test_evidence_risk_window_is_not_bypassed(self) -> None:
        fleet = self.fleet
        fleet.controller.safety.note_risk_event("first_token_timeout")
        self.assertIsNone(fleet.confirm())
        self.assertEqual(fleet.scheduler.roles._last_decision["evidence_blocked_gate"], "risk")
        fleet.advance(60)
        self.assertIsNotNone(fleet.confirm())

    def test_rising_decode_demand_yields_to_prefill_pressure(self) -> None:
        fleet = self.fleet
        # The trend gate compares the burst's short-horizon rate with a filled long window.
        fleet.advance(60)
        for index in range(200):
            fleet.controller.saw_arrival(100, wanted_len=100, at=fleet.now - 5 + index / 100)
        # Prefill pressure above shrink moves toward prefill through the trend gate.
        self.assertIsNotNone(fleet.confirm())
        decision = fleet.scheduler.roles._last_decision
        self.assertEqual(decision["evidence_blocked_gate"], "trend")
        self.assertGreater(decision["projected_ttft_ratio"], 0.0)

    def test_short_horizon_prefill_pressure_holds_a_move_toward_decode(self) -> None:
        original = ReactivePolicy._short_view
        moved = {}
        for burst in (False, True):

            def short_view(*args, burst=burst, **kwargs):
                view = original(*args, **kwargs)
                if view is None or not burst:
                    return view
                # Short-horizon demand puts the decode-ward split above its TTFT target.
                adjacent = {
                    p: replace(score, ttft_ratio=2.0) if p == 1 else score
                    for p, score in view.adjacent.items()
                }
                return replace(view, adjacent=adjacent)

            directory = tempfile.TemporaryDirectory()
            self.addCleanup(directory.cleanup)
            fleet = Fleet(directory.name)
            self.addCleanup(fleet.telemetry.stop)
            fleet.monitor.instances["e1"].role = Role.PREFILL
            fleet.pressure = {Role.PREFILL: 0.2, Role.DECODE: 6.0}
            with patch.object(ReactivePolicy, "_short_view", side_effect=short_view):
                for _ in range(4):
                    fleet.step()
            moved[burst] = len(fleet.monitor.pool(Role.PREFILL)) < 2
            if burst:
                decision = fleet.scheduler.roles._last_decision
                self.assertEqual(decision["prefill"], 1)
                self.assertEqual(
                    decision["reason"], "projected prefill pressure blocks consolidation"
                )
        self.assertEqual(moved, {False: True, True: False})

    def test_floor_diagnostic_retains_lower_objective_candidate(self) -> None:
        fleet = self.fleet
        fleet.scheduler.min_decode = 5
        self.assertIsNone(fleet.confirm())
        decision = fleet.scheduler.roles._last_decision
        self.assertEqual(decision["reason"], "min_decode blocks the adjacent split")
        self.assertEqual(decision["prefill"], 2)
        self.assertGreater(decision["objective_delta"], 0)

    def test_prefill_floor_blocks_reverse_move(self) -> None:
        fleet = self.fleet
        self.assertIsNotNone(fleet.confirm())
        fleet.scheduler.min_prefill = 2
        fleet.pressure = {Role.PREFILL: 0.1, Role.DECODE: 12.0}
        self.assertIsNone(fleet.step())
        self.assertEqual(
            fleet.scheduler.roles._last_decision["reason"], "min_prefill blocks the adjacent split"
        )

    def test_pins_and_dwell_expose_specific_refusal(self) -> None:
        fleet = self.fleet
        fleet.scheduler.pinned = frozenset(f"e{i}" for i in range(1, 6))
        self.assertIsNone(fleet.confirm())
        self.assertIn("pins", fleet.scheduler.roles._last_decision["reason"])
        fleet.scheduler.pinned = frozenset()
        fleet.scheduler.roles._last_flip = {f"e{i}": fleet.now for i in range(1, 6)}
        self.assertIsNone(fleet.confirm())
        self.assertEqual(
            fleet.scheduler.roles._last_decision["reason"], "source engine dwell has not elapsed"
        )
        self.assertIsNotNone(fleet.confirm())

    def test_decode_recovery_still_obeys_cooldown(self) -> None:
        fleet = self.fleet
        self.assertIsNotNone(fleet.confirm())
        fleet.pressure = {Role.PREFILL: 0.1, Role.DECODE: 12.0}
        fleet.scheduler.roles._last_p2d_flip = fleet.now
        self.assertIsNone(fleet.step())
        self.assertEqual(
            fleet.scheduler.roles._last_decision["reason"], "decode cooldown has not elapsed"
        )
        self.assertIsNotNone(fleet.step())
        self.assertEqual(fleet.scheduler.roles.flips[-1].to, Role.DECODE)

    def test_advisory_holds_and_unavailable_engines_leave_the_scored_split(self) -> None:
        """An unavailable engine drops out of scoring; a role with no live engine holds control."""
        fleet = self.fleet
        fleet.scheduler.advisory = True
        self.assertIsNone(fleet.confirm())
        self.assertEqual(fleet.scheduler.roles._last_decision["result"], "advisory")
        self.assertEqual(fleet.scheduler.roles.flips, [])
        fleet.scheduler.advisory = False
        fleet.scheduler.drain("e5")
        moved = fleet.confirm()
        self.assertIsNotNone(moved)
        self.assertNotEqual(moved.iid, "e5")
        decision = fleet.scheduler.roles._last_decision
        self.assertEqual(decision["current_prefill"] + decision["current_decode"], 5)
        live = fleet.scheduler.live_instances()
        fleet.scheduler.pinned = frozenset(inst.iid for inst in live)
        for inst in fleet.scheduler.live_instances(Role.DECODE):
            fleet.scheduler.drain(inst.iid)
        self.assertIsNone(fleet.confirm())
        self.assertEqual(fleet.scheduler.roles._last_decision["reason"], "fleet health is changing")
