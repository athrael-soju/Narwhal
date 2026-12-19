"""Reactive policy that chooses and confirms role moves between adjacent splits."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from ..types import Instance, Role
from .demand import Demand, OutputEstimates, rounded
from .scoring import PrefillProjection, SplitScore, SplitSnapshot, decision_details

if TYPE_CHECKING:
    from .consolidation import ConsolidationEvidence
    from .controller import DecodeRecovery, PrefillRecovery, ReactiveController

# Candidate score, pressure ratio of the source role, objective improvement, KV capacity safe,
# decode profile covered, mixed pressure, role floors kept.
Evaluation = tuple[SplitScore, float, float, bool, bool, bool, bool]


def outside_tolerance(recent: float, window: float, tolerance: float) -> bool:
    """Whether two demand estimates differ by more than a tolerance."""
    return abs(recent - window) > tolerance * max(recent, window)


@dataclass(frozen=True)
class ShortView:
    """Demand and split scores over the short confirmation horizon."""

    demand: Demand
    current: SplitScore
    adjacent: dict[int, SplitScore]


@dataclass(frozen=True)
class Departure:
    """Shift of recent demand away from a settled split, with its direction."""

    heading: int
    started_at: float
    moved: bool = False
    leading: bool = True
    reverses: bool = False


@dataclass(frozen=True)
class SwitchDrain:
    """Approved move to decode that waits for its donor engine to drain."""

    prefill: int
    donor: str
    approved_at: float
    rule: str
    confirmations: int


class ReactivePolicy:
    """Policy that scores the adjacent splits and moves one engine once a move is confirmed."""

    def __init__(self) -> None:
        self.proposal: tuple[int, bool, str] | None = None
        self.confirmations = 0
        self.settled_since: float | None = None
        self.balanced_since: float | None = None
        self.departure: Departure | None = None
        self.unsettled_since: float | None = None
        self.lead_break_since: float | None = None
        self.drain: SwitchDrain | None = None
        self.early_decode_at: float | None = None

    def interrupt(self) -> None:
        """Restart the settled and steady demand timers."""
        self.settled_since = self.balanced_since = None

    def reset(self, controller: ReactiveController) -> None:
        """Drop the pending proposal, the approved drain and the departure."""
        self._release(controller, self.drain)
        controller.scheduler.switch_holds.clear()
        self.proposal, self.confirmations = None, 0
        self.drain = None
        self.departure = None
        self.settled_since = self.balanced_since = None
        self.unsettled_since = self.lead_break_since = None

    def step(
        self,
        controller: ReactiveController,
        *,
        prefill_recovery: PrefillRecovery | None = None,
        decode_recovery: DecodeRecovery | None = None,
        advance_cadence: bool = True,
    ) -> Instance | None:
        """Evaluate the adjacent splits and move one engine when a move qualifies."""
        now = controller._clock()
        urgent: PrefillRecovery | DecodeRecovery | None = prefill_recovery or decode_recovery
        urgent_heading = 1 if prefill_recovery is not None else -1
        urgent_rule = (
            "projected_ttft_recovery" if prefill_recovery is not None else "early_decode_recovery"
        )
        decode_urgent = decode_recovery is not None
        adjusted = controller.restore_floor()
        if adjusted:
            controller._last_step = now
            flip = controller.scheduler.roles.flips[-1]
            return controller.monitor.instances.get(flip.iid)
        observed_load = (
            controller.scheduler.pool_load(Role.PREFILL),
            controller.scheduler.pool_load(Role.DECODE),
        )
        if not decode_urgent:
            controller.scheduler.roles.observe_control_load(*observed_load)
        due = advance_cadence and controller.advance_step(now)
        if urgent is None and not due:
            return None

        if any(
            controller.monitor.pool(role) and not controller.scheduler.live_instances(role)
            for role in (Role.PREFILL, Role.DECODE)
        ):
            self._hold_unlive(
                controller, now, urgent, urgent_heading, urgent_rule, decode_urgent=decode_urgent
            )
            return None

        controller.scorer.recheck(controller.monitor.waiting.values())
        estimates = controller.demand.refresh_output_estimates()
        correction = controller.demand._decode_correction()
        prefill, decode = controller._demand(now, estimates=estimates, correction=correction)
        demand = replace(
            controller.last_demand,
            arrivals=controller.demand.arrival_count(),
            output_observations=controller.demand.observed_decode.count(),
        )
        controller.last_demand = demand
        snapshot = controller.scorer.capture(
            now,
            demand,
            utilization=controller.utilization,
            observed_load=observed_load,
            estimates=estimates,
            correction=correction,
            window_s=controller.window_s,
            step_s=controller.step_s,
            refused_span_s=controller.step_s
            * max(controller.confirmations_needed, controller.scheduler.th.sustained_intervals),
        )
        n = snapshot.current_prefill + snapshot.current_decode
        current_p = snapshot.current_prefill
        current = snapshot.score(current_p)
        recovery = not demand.complete
        recovery_prefill = snapshot.prefill_recovery_ratio
        recovery_ready = (
            max(recovery_prefill, snapshot.decode_pressure) >= controller.scheduler.th.expand
            and snapshot.profiles_complete
        )
        recovery_projection = prefill_recovery.projection if prefill_recovery is not None else None
        urgent_ready = recovery_projection is not None and snapshot.profiles_complete
        decode_ready = decode_recovery is not None and snapshot.profiles_complete
        if (urgent is not None and not snapshot.profiles_complete) or (
            urgent is None
            and (
                demand.arrivals < controller.min_arrivals
                or (not recovery and prefill + decode < controller.demand_floor)
                or (recovery and not recovery_ready)
            )
        ):
            self._hold_unready(
                controller,
                now,
                demand,
                snapshot,
                observed_load,
                prefill_recovery,
                decode_recovery,
                urgent_heading,
                urgent_rule,
            )
            return None

        evidence = controller.safety.capture(now, estimates=estimates, correction=correction)
        envelope_demand = replace(demand, decode_engines=evidence.envelope_decode_engines)
        th = controller.scheduler.th
        confirmation_s = controller.step_s * max(
            controller.confirmations_needed, th.sustained_intervals
        )
        steady_work, steady_s, steady = self._steady(
            controller, now, urgent, demand, evidence, estimates, correction, confirmation_s
        )
        candidate_prefills = (
            (current_p + urgent_heading,) if urgent is not None else (current_p - 1, current_p + 1)
        )
        adjacent = [
            snapshot.score(
                candidate_p,
                envelope_demand if candidate_p > current_p else None,
            )
            for candidate_p in candidate_prefills
            if 0 < candidate_p < n
            and (
                urgent is not None
                or not recovery
                or (recovery_prefill if candidate_p > current_p else snapshot.decode_pressure)
                >= controller.scheduler.th.expand
            )
        ]
        short = (
            None
            if urgent is not None or recovery
            else self._short_view(
                controller, now, current_p, confirmation_s, observed_load, estimates, correction
            )
        )
        if urgent is None:
            self._track_departure(
                controller, now, current, adjacent, demand, short, confirmation_s=confirmation_s
            )
        departure = self.departure
        # From two arrivals the controller reads a rate, and from one only the size of a prompt.
        surge_view = (
            self._short_view(
                controller,
                now,
                current_p,
                confirmation_s,
                observed_load,
                estimates,
                correction,
                min_arrivals=2,
            )
            if short is None and departure is not None and urgent is None
            else short
        )
        short_current = short.current if short is not None else current
        short_demand = short.demand if short is not None else demand

        decode_need = max(
            current.tpot_ratio,
            current.decode_queue_ratio,
            short_current.tpot_ratio,
            short_current.decode_queue_ratio,
        )
        held_reverse = {
            candidate.prefill
            for candidate in adjacent
            if prefill_recovery is None
            and departure is not None
            and departure.moved
            and departure.leading
            and candidate.prefill - current_p == -departure.heading
        }
        horizons: dict[str, object] = {
            "steady_horizon_s": rounded(confirmation_s),
            "steady_prefill_work": rounded(steady_work[0]) if steady_work is not None else None,
            "steady_decode_work": rounded(steady_work[1]) if steady_work is not None else None,
            "steady_demand_s": rounded(steady_s) if steady_s is not None else None,
        }
        if departure is not None:
            horizons["departure_age_s"] = rounded(now - departure.started_at)
            horizons["departure_reverses"] = departure.reverses
        urgent_candidate = (
            _urgent_candidate(controller, now, recovery_projection)
            if urgent_ready and recovery_projection is not None
            else None
        )

        short_ttft = {p: score.ttft_ratio for p, score in (short.adjacent if short else {}).items()}
        prefill_relief = (
            not urgent_ready
            and max(current.ttft_ratio, short_current.ttft_ratio) > th.shrink
            and (evidence.blocked_gate != "risk" or evidence.risk_kind == "p_to_d_recovery")
        )
        prefill_surge = (
            prefill_relief
            and (
                (surge_view.current.ttft_ratio if surge_view is not None else 0.0)
                if departure is not None
                else max(current.ttft_ratio, short_current.ttft_ratio)
            )
            > th.expand
        )
        decode_surge = decode_need > th.expand
        reverses_prefill_move = decode_ready and any(
            flip.to is Role.PREFILL and now - flip.at < confirmation_s
            for flip in controller.scheduler.roles.flips
        )
        early_decode_recent = (
            self.early_decode_at is not None and now - self.early_decode_at < confirmation_s
        )
        choice = _Choice(
            controller=controller,
            now=now,
            current=current,
            demand=demand,
            envelope_demand=envelope_demand,
            short_current=short_current,
            short_demand=short_demand,
            snapshot=snapshot,
            evidence=evidence,
            departure=departure,
            held_reverse=held_reverse,
            horizons=horizons,
            short_ttft=short_ttft,
            decode_need=decode_need,
            observed_load=observed_load,
            recovery=recovery,
            steady=steady,
            prefill_relief=prefill_relief,
            prefill_surge=prefill_surge,
            decode_surge=decode_surge,
            urgent_rule=urgent_rule,
            urgent_ready=urgent_ready,
            decode_ready=decode_ready,
            prefill_recovery=prefill_recovery,
            decode_recovery=decode_recovery,
            urgent_candidate=urgent_candidate,
            reverses_prefill_move=reverses_prefill_move,
            early_decode_recent=early_decode_recent,
            confirmation_s=confirmation_s,
        )
        evaluations = choice.price(adjacent, short)
        eligible = [row for row in evaluations if choice.admitted(row)]
        approved = self.drain
        drain = (
            None
            if decode_urgent
            else self._standing_drain(controller, now, current_p, evaluations, eligible)
        )
        if drain is not None:
            eligible = [row for row in evaluations if row[0].prefill == drain.prefill]
        if not eligible:
            self._hold_ineligible(controller, choice, evaluations, approved, decode_urgent)
            return None
        return self._move(controller, choice, eligible, drain, approved, decode_urgent)

    def _hold_unlive(
        self,
        controller: ReactiveController,
        now: float,
        urgent: PrefillRecovery | DecodeRecovery | None,
        urgent_heading: int,
        urgent_rule: str,
        *,
        decode_urgent: bool,
    ) -> None:
        """Record a held decision while a role has no live engine."""
        if not decode_urgent:
            self.proposal, self.confirmations = None, 0
            self._release(controller, self.drain)
            self.drain = None
            self.settled_since = self.balanced_since = None
        current_p = len(controller.monitor.pool(Role.PREFILL))
        n = len(controller.monitor.instances)
        proposed_p = min(max(current_p + urgent_heading, 0), n) if urgent is not None else current_p
        health_details = None
        if urgent is not None:
            health_details = {
                **urgent.details(now),
                "current_prefill": current_p,
                "current_decode": n - current_p,
                "decision_basis": urgent_rule,
                "eligibility_rule": urgent_rule,
            }
        controller.scheduler.roles.record_decision(
            prefill=proposed_p,
            decode=n - proposed_p,
            by="reactive",
            reason="fleet health is changing",
            result="held",
            details=health_details,
        )

    def _hold_unready(
        self,
        controller: ReactiveController,
        now: float,
        demand: Demand,
        snapshot: SplitSnapshot,
        observed_load: tuple[float, float],
        prefill_recovery: PrefillRecovery | None,
        decode_recovery: DecodeRecovery | None,
        urgent_heading: int,
        urgent_rule: str,
    ) -> None:
        """Record a held decision when demand history or fleet profiles are insufficient."""
        urgent = prefill_recovery or decode_recovery
        decode_urgent = decode_recovery is not None
        recovery = not demand.complete
        observed_prefill, observed_decode = observed_load
        recovery_prefill = snapshot.prefill_recovery_ratio
        n = snapshot.current_prefill + snapshot.current_decode
        current_p = snapshot.current_prefill
        if not decode_urgent:
            self.proposal, self.confirmations = None, 0
            self._release(controller, self.drain)
            self.drain = None
        if urgent is None:
            self.settled_since = self.balanced_since = None
        details: dict[str, object] = {
            "prefill_work": rounded(demand.prefill_engines),
            "decode_work": rounded(demand.decode_engines),
            "arrivals": demand.arrivals,
            "output_observations": demand.output_observations,
            "demand_complete": demand.complete,
            "arrivals_beyond_profile": demand.arrivals_beyond_profile,
            "unsized_offers": demand.unsized_offers,
            "observed_prefill_ratio": rounded(observed_prefill),
            "recovery_prefill_ratio": rounded(recovery_prefill),
            "queued_prefill_s": rounded(snapshot.queued_prefill_s),
            "observed_decode_ratio": rounded(observed_decode),
            "recovery_decode_ratio": rounded(snapshot.decode_pressure),
        }
        if urgent is not None:
            details.update(urgent.details(now))
            details["current_prefill"] = current_p
            details["current_decode"] = n - current_p
            details["decision_basis"] = urgent_rule
            details["eligibility_rule"] = urgent_rule
        proposed_p = min(max(current_p + urgent_heading, 0), n) if urgent is not None else current_p
        controller.scheduler.roles.record_decision(
            prefill=proposed_p,
            decode=n - proposed_p,
            by="reactive",
            reason=(
                "projected TTFT recovery requires fleet profiles"
                if prefill_recovery is not None
                else "early decode recovery requires fleet profiles"
                if decode_recovery is not None
                else (
                    "incomplete demand requires observed phase pressure and fleet profiles"
                    if recovery
                    else "insufficient demand history"
                )
            ),
            result="held",
            details=details,
        )

    def _steady(
        self,
        controller: ReactiveController,
        now: float,
        urgent: PrefillRecovery | DecodeRecovery | None,
        demand: Demand,
        evidence: ConsolidationEvidence,
        estimates: OutputEstimates,
        correction: float,
        confirmation_s: float,
    ) -> tuple[tuple[float, float] | None, float | None, bool]:
        """Confirmation-horizon demand and whether it has matched the window demand long enough."""
        recovery = not demand.complete
        steady_work: tuple[float, float] | None = None
        if urgent is None:
            if not recovery:
                steady_work = controller._demand(
                    now, horizon_s=confirmation_s, estimates=estimates, correction=correction
                )
            tolerance = controller.safety.demand_rise_tolerance
            if steady_work is None or any(
                outside_tolerance(recent, window, tolerance)
                for recent, window in (
                    (steady_work[0], demand.prefill_engines),
                    (steady_work[1], demand.decode_engines),
                )
            ):
                self.balanced_since = None
            elif self.balanced_since is None:
                self.balanced_since = controller.step_at
        steady_s = (
            now - self.balanced_since
            if self.balanced_since is not None and urgent is None
            else None
        )
        steady = (
            evidence.closed
            and steady_s is not None
            and steady_s >= controller.safety.evidence_span_s
        )
        return steady_work, steady_s, steady

    def _hold_ineligible(
        self,
        controller: ReactiveController,
        choice: _Choice,
        evaluations: list[Evaluation],
        approved: SwitchDrain | None,
        decode_urgent: bool,
    ) -> None:
        """Record a held decision when no adjacent split is admitted."""
        current = choice.current
        if not decode_urgent:
            self._release(controller, approved)
            if controller.scheduler.held_for_switch():
                controller.scheduler.renew_draining_holds()
            else:
                self.proposal, self.confirmations = None, 0
        held: Evaluation = (
            min(evaluations, key=lambda row: (row[0].objective, row[0].prefill))
            if evaluations
            else (
                current,
                0.0,
                0.0,
                True,
                current.decode_profile_covered,
                False,
                not decode_urgent,
            )
        )
        candidate = held[0]
        controller.scheduler.roles.record_decision(
            prefill=candidate.prefill,
            decode=candidate.decode,
            by="reactive",
            reason=choice.held_reason(held),
            result="held",
            details=choice.describe(held),
        )

    def _move(
        self,
        controller: ReactiveController,
        choice: _Choice,
        eligible: list[Evaluation],
        drain: SwitchDrain | None,
        approved: SwitchDrain | None,
        decode_urgent: bool,
    ) -> Instance | None:
        """Confirm the best admitted split and move one engine toward it."""
        now, th, current, current_p = choice.now, choice.th, choice.current, choice.current_p
        recovery, departure = choice.recovery, choice.departure
        departure_moves, held_reverse = choice.departure_moves, choice.held_reverse
        chosen = min(eligible, key=lambda row: (row[0].objective, row[0].prefill))
        candidate = chosen[0]
        eligibility_rule = choice.rule(chosen) if drain is None else drain.rule
        candidate_p = candidate.prefill
        direction = 1 if candidate_p > current_p else -1
        details = choice.describe(chosen)
        details["eligibility_rule"] = eligibility_rule
        destination_ratio = current.ttft_ratio if direction > 0 else choice.decode_need
        confirmations = (
            1
            if choice.urgent_ready
            or choice.decode_ready
            or (
                eligibility_rule == "settled_departure"
                and (chosen[1] <= th.shrink or choice.decode_overflow_move(chosen))
            )
            or choice.onward_move(chosen)
            or (
                not recovery
                and eligibility_rule == "source_shrink"
                and chosen[1] <= th.shrink
                and destination_ratio >= controller.scheduler.th.expand
            )
            else max(
                controller.confirmations_needed,
                controller.scheduler.th.sustained_intervals,
            )
        )
        proposal = candidate_p, recovery, eligibility_rule
        if decode_urgent:
            count = confirmations
        elif drain is not None:
            count = confirmations = self.confirmations = drain.confirmations
        else:
            count = self._confirm(proposal)
        details["confirmations"] = count
        details["required_confirmations"] = confirmations
        if count < confirmations:
            self._release(controller, approved)
            controller.scheduler.roles.record_decision(
                prefill=candidate.prefill,
                decode=candidate.decode,
                by="reactive",
                reason="waiting for sustained demand",
                result="held",
                details=details,
            )
            return None

        if not decode_urgent or (self.proposal is not None and self.proposal[0] == candidate_p):
            self.proposal, self.confirmations = None, 0
        self.settled_since = None
        target = Role.PREFILL if direction > 0 else Role.DECODE
        moved = controller.scheduler.roles.flip(target, "reactive", decision_details=details)
        if moved is None and not decode_urgent and controller.scheduler.held_for_switch():
            self.proposal, self.confirmations = proposal, confirmations
        donor = controller.scheduler.roles.held_donor
        if moved is None and target is Role.DECODE and donor is not None:
            approved_at = drain.approved_at if drain is not None else now
            self.drain = SwitchDrain(
                candidate_p, donor, approved_at, eligibility_rule, confirmations
            )
        else:
            self.drain = None
        if approved is not None and approved.donor != donor:
            self._release(controller, approved)
        if moved is not None and departure is not None and not decode_urgent:
            if candidate_p in departure_moves:
                self.departure = replace(departure, moved=True)
            elif candidate_p in held_reverse or (
                departure.moved and direction == departure.heading
            ):
                self.departure = None
        if moved is not None and eligibility_rule == "early_decode_recovery":
            self.early_decode_at = now
        if moved is not None and target is Role.DECODE:
            controller.safety.note_risk_event("p_to_d_recovery", at=now)
        return moved

    def _confirm(self, proposal: tuple[int, bool, str]) -> int:
        if self.proposal is not None and proposal[:2] == self.proposal[:2]:
            self.confirmations += 1
        else:
            self.confirmations = 1
        self.proposal = proposal
        return self.confirmations

    def _standing_drain(
        self,
        controller: ReactiveController,
        now: float,
        current_p: int,
        evaluations: list[Evaluation],
        eligible: list[Evaluation],
    ) -> SwitchDrain | None:
        """Approved drain that still stands at this evaluation."""
        drain, self.drain = self.drain, None
        if drain is None:
            return None
        scheduler = controller.scheduler
        if drain.prefill != current_p - 1 or drain.donor not in scheduler.held_for_switch():
            return None
        row = next((row for row in evaluations if row[0].prefill == drain.prefill), None)
        if row is not None and row in eligible:
            drain = replace(drain, approved_at=now)
        elif now - drain.approved_at > scheduler.switch_hold_s:
            return None
        if (
            row is None
            or any(other[0].prefill > current_p for other in eligible)
            or (
                row not in eligible
                and (
                    not (row[4] and row[6])
                    or row[1] > scheduler.th.expand
                    or row[2] < controller.movement_margin
                    or (row[2] <= 0.0 and drain.rule == "mixed_pressure")
                )
            )
        ):
            self.proposal, self.confirmations = None, 0
            return None
        self.drain = drain
        return drain

    @staticmethod
    def _release(controller: ReactiveController, drain: SwitchDrain | None) -> None:
        if drain is not None:
            controller.scheduler.switch_holds.pop(drain.donor, None)

    @staticmethod
    def _short_view(
        controller: ReactiveController,
        now: float,
        current_p: int,
        short_s: float,
        observed_load: tuple[float, float],
        estimates: OutputEstimates,
        correction: float,
        *,
        min_arrivals: int | None = None,
    ) -> ShortView | None:
        """Short-horizon demand and scores, or None with too few recent arrivals."""
        arrivals = controller.demand.arrival_count(now - short_s)
        if arrivals < (controller.min_arrivals if min_arrivals is None else min_arrivals):
            return None
        prefill, decode = controller.demand.estimate(
            now,
            window_s=short_s,
            step_s=controller.step_s,
            horizon_s=short_s,
            estimates=estimates,
            correction=correction,
            resident_s=controller.step_s,
        )
        demand = replace(
            controller.last_demand,
            prefill_engines=prefill,
            decode_engines=decode,
            arrivals=arrivals,
        )
        snapshot = controller.scorer.capture(
            now,
            demand,
            utilization=controller.utilization,
            observed_load=observed_load,
            estimates=estimates,
            correction=correction,
            window_s=short_s,
            step_s=controller.step_s,
            resident_s=controller.step_s,
            prefills=range(current_p - 1, current_p + 2),
        )
        n = snapshot.current_prefill + snapshot.current_decode
        return ShortView(
            demand,
            snapshot.score(current_p),
            {
                p: snapshot.score(p)
                for p in (current_p - 1, current_p + 1)
                if 0 < p < n and controller.within_floors(p)
            },
        )

    @staticmethod
    def _reverses(controller: ReactiveController, now: float, heading: int) -> bool:
        """Whether a heading opposes every recent reactive move."""
        span_s = controller.safety.evidence_span_s
        target = Role.PREFILL if heading > 0 else Role.DECODE
        moves = [
            flip
            for flip in controller.scheduler.roles.flips
            if flip.by == "reactive" and now - flip.at <= controller.window_s + span_s
        ]
        return (
            bool(moves)
            and now - moves[-1].at >= span_s
            and all(flip.to is not target for flip in moves)
        )

    def _track_departure(
        self,
        controller: ReactiveController,
        now: float,
        current: SplitScore,
        adjacent: list[SplitScore],
        demand: Demand,
        short: ShortView | None,
        *,
        confirmation_s: float,
    ) -> None:
        """Update the settled timers and the departure from short-horizon demand."""
        margin = controller.movement_margin
        window_gain = max(
            (
                current.objective - c.objective
                for c in adjacent
                if controller.within_floors(c.prefill)
            ),
            default=0.0,
        )
        heading = 0
        shifted = False
        if short is not None and short.adjacent:
            best = min(short.adjacent.values(), key=lambda c: (c.objective, c.prefill))
            if short.current.objective - best.objective >= margin:
                heading = 1 if best.prefill > current.prefill else -1
            tolerance = controller.safety.demand_rise_tolerance
            shifted = any(
                outside_tolerance(recent, window, tolerance)
                for recent, window in (
                    (short.demand.prefill_engines, demand.prefill_engines),
                    (short.demand.decode_engines, demand.decode_engines),
                )
            )
        departure = self.departure
        breaks_lead = (
            short is not None
            and departure is not None
            and departure.moved
            and departure.leading
            and (heading == -departure.heading or not shifted)
        )
        if not breaks_lead:
            self.lead_break_since = None
        elif self.lead_break_since is None:
            self.lead_break_since = controller.step_at
        if departure is not None and (
            now - departure.started_at >= controller.window_s
            or (not departure.moved and heading != departure.heading)
        ):
            self.departure = None
        elif (
            departure is not None
            and self.lead_break_since is not None
            and now - self.lead_break_since >= controller.step_s
        ):
            self.departure = replace(departure, leading=False)
        if self.departure is None and heading and shifted and self.settled_since is not None:
            reverses = self._reverses(controller, now, heading)
            settled_s = controller.safety.evidence_span_s - (confirmation_s if reverses else 0.0)
            if now - self.settled_since >= settled_s:
                self.departure = Departure(heading, controller.step_at, reverses=reverses)
        if heading or window_gain >= margin:
            if self.unsettled_since is None:
                self.unsettled_since = controller.step_at
            if now - self.unsettled_since >= controller.step_s:
                self.settled_since = None
        else:
            self.unsettled_since = None
            if self.settled_since is None:
                self.settled_since = controller.step_at


def _decode_ratio(score: SplitScore) -> float:
    return max(score.tpot_ratio, score.decode_queue_ratio)


def _urgent_candidate(
    controller: ReactiveController, now: float, projection: PrefillProjection
) -> PrefillProjection | None:
    """Most pessimistic TTFT projection with one decode engine added to the prefill pool."""
    focus = controller.monitor.waiting.get(projection.rid)
    projections = [
        candidate
        for donor in controller.scheduler.live_instances(Role.DECODE)
        if (
            candidate := controller.scorer.project_prefill(
                now,
                focus,
                additional_prefill=(donor,),
            )
        )
        is not None
    ]
    if not projections:
        return None
    return max(projections, key=lambda candidate: candidate.projected_ttft_s)


@dataclass
class _Choice:
    """Inputs of one evaluation and the rules that admit a candidate split."""

    controller: ReactiveController
    now: float
    current: SplitScore
    demand: Demand
    envelope_demand: Demand
    short_current: SplitScore
    short_demand: Demand
    snapshot: SplitSnapshot
    evidence: ConsolidationEvidence
    departure: Departure | None
    held_reverse: set[int]
    horizons: dict[str, object]
    short_ttft: dict[int, float]
    decode_need: float
    observed_load: tuple[float, float]
    recovery: bool
    steady: bool
    prefill_relief: bool
    prefill_surge: bool
    decode_surge: bool
    urgent_rule: str
    urgent_ready: bool
    decode_ready: bool
    prefill_recovery: PrefillRecovery | None
    decode_recovery: DecodeRecovery | None
    urgent_candidate: PrefillProjection | None
    reverses_prefill_move: bool
    early_decode_recent: bool
    confirmation_s: float
    departure_moves: dict[int, SplitScore] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.th = self.controller.scheduler.th
        self.current_p = self.current.prefill
        self.recovery_prefill = self.snapshot.prefill_recovery_ratio
        self.recovery_projection = (
            self.prefill_recovery.projection if self.prefill_recovery is not None else None
        )

    def price(self, adjacent: list[SplitScore], short: ShortView | None) -> list[Evaluation]:
        """Adjacent split evaluations, on short-horizon scores where a departure leads."""
        current_p, departure = self.current_p, self.departure
        window_rows = {c.prefill: self.evaluate(c, self.current) for c in adjacent}
        self.departure_moves = {
            p: score
            for p, score in (short.adjacent.items() if short is not None else ())
            if departure is not None
            and departure.leading
            and (
                not departure.moved
                or departure.reverses
                or self.now - departure.started_at >= self.confirmation_s
            )
            and p - current_p == departure.heading
            and p in window_rows
            and not window_rows[p][5]
        }
        return [
            self.evaluate(self.departure_moves[p], self.short_current)
            if p in self.departure_moves
            else row
            for p, row in window_rows.items()
        ]

    def surge_move(self, row: Evaluation) -> bool:
        """Whether a move to prefill answers a prefill surge that decode can afford."""
        return self.prefill_surge and row[0].prefill > self.current_p and row[1] <= self.th.expand

    def decode_surge_move(self, row: Evaluation) -> bool:
        """Whether a move to decode, in a decode surge, keeps the prefill ratio at most expand."""
        return self.decode_surge and row[0].prefill < self.current_p and row[1] <= self.th.expand

    def decode_overflow_move(self, row: Evaluation) -> bool:
        """Whether a decode surge move leaves the decode ratio above expand."""
        return self.decode_surge_move(row) and _decode_ratio(row[0]) > self.th.expand

    def surge_lifts_limit(self, row: Evaluation) -> bool:
        """Whether a surge lifts the source limit, after confirmation_s on settled_departure."""
        if (
            self.rule(row) == "settled_departure"
            and self.departure is not None
            and self.now - self.departure.started_at < self.confirmation_s
            and not self.decode_overflow_move(row)
        ):
            return False
        return self.surge_move(row) or self.decode_surge_move(row)

    def later_departure_move(self, row: Evaluation) -> bool:
        """Whether a candidate is a later departure move with its source ratio at most expand."""
        return (
            self.departure is not None
            and self.departure.moved
            and row[0].prefill in self.departure_moves
            and row[1] <= self.th.expand
        )

    def mixed_departure_move(self, row: Evaluation) -> bool:
        """Whether a later departure move under mixed pressure lowers the objective."""
        return (
            self.departure is not None
            and self.departure.moved
            and row[0].prefill in self.departure_moves
            and row[2] > 0.0
            and self.snapshot.profiles_complete
            and self.mixed_pressure(row[0])
        )

    def mixed_pressure(self, candidate: SplitScore) -> bool:
        """Whether the role that gains an engine needs it and the losing role ends above shrink."""
        th = self.th
        if candidate.prefill > self.current_p:
            return max(candidate.tpot_ratio, candidate.decode_queue_ratio) > th.shrink and (
                self.recovery_prefill >= th.expand or self.urgent_ready
            )
        return (
            candidate.ttft_ratio > th.shrink
            or th.shrink < self.short_ttft.get(candidate.prefill, 0.0) <= th.expand
        ) and (self.decode_need >= th.expand or self.decode_ready)

    def demand_ratios(self, prefill: int) -> tuple[float, float]:
        """TTFT and TPOT ratios of a split on recent demand, without the work on the engines."""
        decode = self.snapshot.current_prefill + self.snapshot.current_decode - prefill
        utilization = self.controller.utilization
        return (
            self.short_demand.prefill_engines / (prefill * utilization),
            self.short_demand.decode_engines / (decode * utilization),
        )

    def onward_move(self, row: Evaluation) -> bool:
        """Whether the controller makes a later departure move after one evaluation."""
        nearer = row[0].prefill
        further = 2 * nearer - self.current_p
        live = self.snapshot.current_prefill + self.snapshot.current_decode
        departure = self.departure
        if not (
            departure is not None
            and self.later_departure_move(row)
            and self.now - departure.started_at >= self.confirmation_s + self.controller.step_s
            and further < live
            and self.controller.within_floors(further)
        ):
            return False
        ttft_ratio, tpot_ratio = self.demand_ratios(further)
        losing = tpot_ratio if further > nearer else ttft_ratio
        gain = max(self.demand_ratios(nearer)) - max(ttft_ratio, tpot_ratio)
        return gain >= self.controller.movement_margin and losing <= self.th.expand

    def evaluate(self, candidate: SplitScore, base: SplitScore) -> Evaluation:
        """Guard results and improvement of a candidate split against a base score."""
        current_p = self.current_p
        return (
            candidate,
            (
                max(candidate.tpot_ratio, candidate.decode_queue_ratio)
                if candidate.prefill > current_p
                else max(candidate.ttft_ratio, self.short_ttft.get(candidate.prefill, 0.0))
            ),
            base.objective - candidate.objective,
            (
                candidate.decode_kv_capacity_tokens is None
                or candidate.decode_tokens_per_engine <= candidate.decode_kv_capacity_tokens
                or candidate.prefill < current_p
            ),
            candidate.decode_profile_covered,
            base is self.current
            and (
                candidate.prefill > current_p
                or self.departure is None
                or not self.departure.leading
            )
            and self.mixed_pressure(candidate),
            self.controller.within_floors(candidate.prefill),
        )

    def rule(self, row: Evaluation) -> str:
        """Name of the eligibility rule that applies to a candidate."""
        candidate, source_ratio, mixed = row[0], row[1], row[5]
        if self.urgent_ready or self.decode_ready:
            return self.urgent_rule
        if mixed:
            return "mixed_pressure"
        if candidate.prefill in self.departure_moves:
            return (
                "source_shrink"
                if self.departure is not None and self.departure.moved
                else "settled_departure"
            )
        if self.steady and self.th.shrink < source_ratio <= self.th.expand:
            return "steady_demand"
        return "source_shrink"

    def source_safe(self, row: Evaluation) -> bool:
        """Whether the role that gives up an engine stays within its pressure limit."""
        return (
            row[1] <= self.th.shrink
            or row[5]
            or self.rule(row) == "steady_demand"
            or self.surge_lifts_limit(row)
            or self.later_departure_move(row)
            or self.mixed_departure_move(row)
        )

    def reverses_early_decode(self, row: Evaluation) -> bool:
        """Whether a move to prefill would undo a recent early decode recovery."""
        return (
            self.early_decode_recent
            and row[0].prefill > self.current_p
            and self.rule(row) == "source_shrink"
            and not self.surge_move(row)
        )

    def admitted(self, row: Evaluation) -> bool:
        """Whether a candidate split passes every guard for a move."""
        candidate, source_ratio, improvement, capacity_safe, covered, mixed, floors = row
        shrink = self.th.shrink
        if not (
            capacity_safe
            and covered
            and floors
            and (candidate.prefill < self.current_p or self.evidence.allowed or self.prefill_relief)
            and (candidate.prefill not in self.held_reverse or self.surge_move(row))
            and not self.reverses_early_decode(row)
        ):
            return False
        if self.urgent_ready and self.recovery_projection is not None:
            ttft_improvement = (
                self.recovery_projection.projected_ttft_s - self.urgent_candidate.projected_ttft_s
                if self.urgent_candidate is not None
                else 0.0
            )
            return ttft_improvement > 0.0 and (
                (mixed and improvement > 0.0) or (not mixed and source_ratio <= shrink)
            )
        if self.decode_ready:
            return (
                not self.reverses_prefill_move
                and _decode_ratio(candidate) < _decode_ratio(self.current)
            ) and ((mixed and improvement > 0.0) or (not mixed and source_ratio <= shrink))
        return (
            self.source_safe(row)
            and improvement >= self.controller.movement_margin
            and (not mixed or improvement > 0.0)
            and (not mixed or self.snapshot.profiles_complete)
        )

    def describe(self, row: Evaluation) -> dict[str, object]:
        """Decision record fields for a candidate."""
        candidate, _, _, capacity_safe, _, _, floors_safe = row
        current, current_p, now = self.current, self.current_p, self.now
        departure_move = candidate.prefill in self.departure_moves
        details = (
            decision_details(self.short_current, candidate, self.short_demand)
            if departure_move
            else decision_details(
                current,
                candidate,
                self.envelope_demand if candidate.prefill > current_p else self.demand,
            )
        )
        if candidate.prefill > current_p:
            details.update(self.evidence.details())
        details["eligibility_rule"] = self.rule(row)
        details["demand_horizon_s"] = rounded(
            self.confirmation_s if departure_move else self.controller.window_s
        )
        details.update(self.horizons)
        observed_prefill, observed_decode = self.observed_load
        details["observed_prefill_ratio"] = rounded(observed_prefill)
        details["recovery_prefill_ratio"] = rounded(self.recovery_prefill)
        details["queued_prefill_s"] = rounded(self.snapshot.queued_prefill_s)
        details["observed_decode_ratio"] = rounded(observed_decode)
        details["decode_capacity_safe"] = capacity_safe
        details["role_floors_safe"] = floors_safe
        details["source_pressure_safe"] = self.source_safe(row)
        prefill_recovery, urgent_candidate = self.prefill_recovery, self.urgent_candidate
        if prefill_recovery is not None:
            details.update(prefill_recovery.details(now))
            details["decision_basis"] = "projected_ttft_recovery"
            if urgent_candidate is not None:
                details.update(
                    {
                        "candidate_projected_ttft_s": rounded(urgent_candidate.projected_ttft_s),
                        "candidate_projected_ttft_ratio": rounded(urgent_candidate.ratio),
                        "projected_ttft_improvement_s": rounded(
                            prefill_recovery.projection.projected_ttft_s
                            - urgent_candidate.projected_ttft_s
                        ),
                    }
                )
        if self.decode_recovery is not None:
            details.update(self.decode_recovery.details(now))
            details["decision_basis"] = "early_decode_recovery"
            details["current_decode_ratio"] = rounded(_decode_ratio(current))
            details["candidate_decode_ratio"] = rounded(_decode_ratio(candidate))
            details["projected_decode_improvement"] = rounded(
                _decode_ratio(current) - _decode_ratio(candidate)
            )
        return details

    def held_reason(self, held: Evaluation) -> str:
        """Reason that no candidate was admitted."""
        controller, current, current_p = self.controller, self.current, self.current_p
        evidence, snapshot = self.evidence, self.snapshot
        recovery_projection = (
            self.prefill_recovery.projection if self.prefill_recovery is not None else None
        )
        urgent_ready, decode_ready = self.urgent_ready, self.decode_ready
        urgent_candidate = self.urgent_candidate
        candidate, _, improvement, capacity_safe, profile_covered, mixed_pressure, floors_safe = (
            held
        )
        if not floors_safe:
            floor = "min_decode" if candidate.prefill > current_p else "min_prefill"
            reason = f"{floor} blocks the adjacent split"
        elif candidate.prefill in self.held_reverse and not self.surge_move(held):
            toward = "decode" if candidate.prefill > current_p else "prefill"
            reason = f"departure toward {toward} holds the reverse move"
        elif self.reverses_prefill_move:
            reason = "early decode recovery holds the reverse of a recent move to prefill"
        elif self.reverses_early_decode(held):
            reason = "a recent early decode recovery move holds the reverse move to prefill"
        elif candidate.prefill > current_p and not (evidence.allowed or self.prefill_relief):
            reason = evidence.reason
        elif mixed_pressure and not snapshot.profiles_complete:
            reason = "mixed pressure requires fleet profiles"
        elif (
            urgent_ready
            and recovery_projection is not None
            and (
                urgent_candidate is None
                or urgent_candidate.projected_ttft_s >= recovery_projection.projected_ttft_s
            )
        ):
            reason = "projected TTFT recovery requires a strict prefill improvement"
        elif decode_ready and _decode_ratio(candidate) >= _decode_ratio(current):
            reason = "early decode recovery requires a strict decode improvement"
        elif not profile_covered:
            reason = "decode profile does not cover proposed work"
        elif not capacity_safe:
            reason = "projected decode work exceeds KV capacity"
        elif (urgent_ready or decode_ready) and mixed_pressure and improvement <= 0.0:
            reason = "mixed pressure requires a lower projected objective"
        elif not self.source_safe(held):
            source = "decode" if candidate.prefill > current_p else "prefill"
            reason = f"projected {source} pressure blocks consolidation"
        elif improvement < controller.movement_margin or (mixed_pressure and improvement <= 0):
            reason = "projected improvement is below the movement margin"
        else:
            reason = "operator constraints leave no adjacent split"
        return reason
