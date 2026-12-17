"""Reactive role controller and its urgent recovery signals."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

from ..types import Instance, Request, Role
from .consolidation import ConsolidationSafety
from .demand import ArrivalObservation, Demand, DemandModel, OutputEstimates, rounded
from .monitor import InstanceMonitor
from .reactive import ReactivePolicy
from .scheduler.placement import GlobalScheduler
from .scoring import PrefillProjection, SplitScorer

log = logging.getLogger("narwhal.controller")


@dataclass
class PrefillUrgency:
    """Pending signal that a waiting request is projected to miss the TTFT target."""

    signaled_at: float
    initial_projected_ttft_s: float
    signals: int = 1


@dataclass(frozen=True)
class PrefillRecovery:
    """Confirmed TTFT risk passed to an urgent evaluation."""

    signaled_at: float
    initial_projected_ttft_s: float
    signals: int
    projection: PrefillProjection

    def details(self, now: float) -> dict[str, object]:
        """Recovery fields for a controller decision record."""
        return {
            **self.projection.details(),
            "initial_projected_ttft_s": rounded(self.initial_projected_ttft_s),
            "urgent_signals": self.signals,
            "event_to_evaluation_s": rounded(max(0.0, now - self.signaled_at)),
        }


@dataclass
class DecodeUrgency:
    """Pending signal that a request was refused for decode slot wait."""

    signaled_at: float
    signals: int = 1


@dataclass(frozen=True)
class DecodeRecovery:
    """Slot refusal signal passed to an urgent evaluation."""

    signaled_at: float
    signals: int

    def details(self, now: float) -> dict[str, object]:
        """Recovery fields for a controller decision record."""
        return {
            "urgent_signals": self.signals,
            "event_to_evaluation_s": rounded(max(0.0, now - self.signaled_at)),
        }


class ReactiveController:
    """Role controller that moves engines between prefill and decode as demand changes."""

    def __init__(
        self,
        monitor: InstanceMonitor,
        scheduler: GlobalScheduler,
        *,
        clock: Callable[[], float],
        window_s: float,
        confirmations: int,
        utilization: float,
        min_arrivals: int,
        demand_floor: float,
        step_s: float = 5.0,
        monitor_interval_s: float = 1.0,
        movement_margin: float = 0.05,
        evidence_span_s: float = 60.0,
        evidence_max_span_s: float = 120.0,
        evidence_min_arrivals: int = 10,
        demand_rise_tolerance: float = 0.25,
        decode_recovery: bool = False,
    ) -> None:
        self.monitor = monitor
        self.scheduler = scheduler
        self._clock = clock
        self.window_s = window_s
        self.confirmations_needed = confirmations
        self.utilization = utilization
        self.min_arrivals = min_arrivals
        self.demand_floor = demand_floor
        self.step_s = step_s
        self.monitor_interval_s = monitor_interval_s
        self.movement_margin = movement_margin
        self._last_step = clock()
        self.demand = DemandModel(
            monitor,
            scheduler,
            clock,
            window_s=window_s,
            bucket_s=min(1.0, step_s, evidence_span_s),
        )
        self.reactive = ReactivePolicy()
        self.scorer = SplitScorer(self.demand)
        self._prefill_urgency: PrefillUrgency | None = None
        self.decode_recovery_enabled = decode_recovery
        self._decode_urgency: DecodeUrgency | None = None
        self._decode_evaluated_at: float | None = None
        self.safety = ConsolidationSafety(
            self,
            evidence_span_s=evidence_span_s,
            evidence_max_span_s=evidence_max_span_s,
            evidence_min_arrivals=evidence_min_arrivals,
            demand_rise_tolerance=demand_rise_tolerance,
        )

    def advance_step(self, now: float) -> bool:
        """Advance the step grid if a regular evaluation is due, and return whether one was due."""
        elapsed = now - self._last_step
        if elapsed < self.step_s:
            return False
        # An evaluation at most one and a half monitoring intervals, and less than one step, after
        # the start of its step keeps the grid. A later one restarts the grid at now, so each step
        # starts at most one and a half intervals before its evaluation.
        late = elapsed - self.step_s
        on_grid = late <= 1.5 * self.monitor_interval_s and late < self.step_s
        self._last_step = self._last_step + self.step_s if on_grid else now
        return True

    @property
    def step_at(self) -> float:
        """Start of the current step, where the timers of a regular evaluation begin."""
        return self._last_step

    def membership_changed(self) -> None:
        """Reset the pending proposal and role switch state after the fleet membership changes."""
        self.reactive.reset(self)
        self.scheduler.roles.membership_changed()

    def _clamp_prefill_target(self, want: int) -> int:
        return max(
            self.scheduler.min_prefill,
            min(want, len(self.monitor.instances) - self.scheduler.min_decode),
        )

    def saw_arrival(
        self, input_len: int, *, wanted_len: int | None = None, at: float | None = None
    ) -> ArrivalObservation:
        """Record the prompt length and requested output of an arriving request."""
        return self.demand.saw_arrival(input_len, wanted_len=wanted_len, at=at)

    def saw_completion(
        self, input_len: int, wanted_len: int, observed_len: int, *, at: float | None = None
    ) -> None:
        """Record the output length of a finished request."""
        self.demand.saw_completion(input_len, wanted_len, observed_len, at=at)

    def note_prefill_risk(self, request: Request, *, at: float | None = None) -> bool:
        """Arm an urgent evaluation when a request is projected to miss the TTFT target."""
        seen = self._clock() if at is None else at
        projection = self.scorer.project_prefill(seen, request)
        if projection is None or not projection.breached:
            return False
        if self._prefill_urgency is None:
            self._prefill_urgency = PrefillUrgency(
                signaled_at=seen,
                initial_projected_ttft_s=projection.projected_ttft_s,
            )
        else:
            self._prefill_urgency.initial_projected_ttft_s = max(
                self._prefill_urgency.initial_projected_ttft_s,
                projection.projected_ttft_s,
            )
            self._prefill_urgency.signals += 1
        return True

    def consume_prefill_risk(self, now: float) -> PrefillRecovery | None:
        """Clear the pending TTFT risk and return a recovery when the breach still stands."""
        urgency = self._prefill_urgency
        if urgency is None:
            return None
        self._prefill_urgency = None
        projection = self.scorer.project_prefill(now)
        if projection is None or not projection.breached:
            return None
        return PrefillRecovery(
            signaled_at=urgency.signaled_at,
            initial_projected_ttft_s=urgency.initial_projected_ttft_s,
            signals=urgency.signals,
            projection=projection,
        )

    def clear_prefill_risk(self) -> None:
        """Drop the pending TTFT risk."""
        self._prefill_urgency = None

    @property
    def prefill_risk_pending(self) -> bool:
        """Whether a TTFT risk waits for an evaluation."""
        return self._prefill_urgency is not None

    def _rearm_prefill_risk(self, now: float) -> bool:
        projection = self.scorer.project_prefill(now)
        if projection is None or not projection.breached:
            return False
        self._prefill_urgency = PrefillUrgency(
            signaled_at=now,
            initial_projected_ttft_s=projection.projected_ttft_s,
        )
        return True

    def note_slot_refusal(self, *, at: float | None = None) -> bool:
        """Arm an early decode evaluation after a slot wait refusal."""
        if self.decode_recovery_enabled and not self.scheduler.roles.decode_move_waits():
            if self._decode_urgency is None:
                self._decode_urgency = DecodeUrgency(
                    signaled_at=self._clock() if at is None else at
                )
            else:
                self._decode_urgency.signals += 1
        return self.decode_risk_pending

    def consume_decode_risk(self) -> DecodeRecovery | None:
        """Clear the pending slot refusal signal and return a recovery when a refusal is recent."""
        urgency = self._decode_urgency
        if urgency is None or not self.decode_risk_pending:
            return None
        self._decode_urgency = None
        if self.scheduler.roles.decode_move_waits():
            return None
        now = self._clock()
        refused_at = self.scheduler.slot_refusals.latest_at()
        if refused_at is None or refused_at < now - self.step_s:
            return None
        self._decode_evaluated_at = now
        return DecodeRecovery(signaled_at=urgency.signaled_at, signals=urgency.signals)

    def clear_decode_risk(self) -> None:
        """Drop the pending slot refusal signal."""
        self._decode_urgency = None

    @property
    def decode_risk_pending(self) -> bool:
        """Whether a slot refusal signal waits for an evaluation."""
        return self._decode_urgency is not None and (
            self._decode_evaluated_at is None
            or self._clock() - self._decode_evaluated_at >= self.step_s
        )

    def sample(self) -> None:
        """Record the decode load resident on the fleet."""
        self.demand.sample()

    @property
    def last_demand(self) -> Demand:
        """Demand from the latest full-window estimate."""
        return self.demand.last_demand

    @last_demand.setter
    def last_demand(self, value: Demand) -> None:
        self.demand.last_demand = value

    def _demand(
        self,
        now: float,
        horizon_s: float | None = None,
        *,
        estimates: OutputEstimates | None = None,
        correction: float | None = None,
    ) -> tuple[float, float]:
        return self.demand.estimate(
            now,
            window_s=self.window_s,
            step_s=self.step_s,
            horizon_s=horizon_s,
            estimates=estimates,
            correction=correction,
        )

    def step(self, *, urgent: bool = False, scheduled: bool | None = None) -> Instance | None:
        """Run one role evaluation and return the engine that moved."""
        advances_cadence = not urgent if scheduled is None else scheduled
        recovery = (
            self.consume_prefill_risk(self._clock())
            if urgent or self._prefill_urgency is not None
            else None
        )
        decode_recovery = (
            self.consume_decode_risk() if recovery is None and not advances_cadence else None
        )
        moved = self.reactive.step(
            self,
            prefill_recovery=recovery,
            decode_recovery=decode_recovery,
            advance_cadence=advances_cadence,
        )
        if advances_cadence and moved is not None and moved.role is Role.DECODE:
            # The cooldown counts from this step, so a late pass cannot shift the next steps.
            self.scheduler.roles.start_decode_cooldown(self.step_at)
        if recovery is not None and moved is not None and moved.role is Role.PREFILL:
            self._rearm_prefill_risk(self._clock())
        return moved

    def within_floors(self, prefill: int) -> bool:
        """Whether a prefill engine count keeps both role minimums."""
        return (
            self.scheduler.min_prefill
            <= prefill
            <= (len(self.monitor.instances) - self.scheduler.min_decode)
        )

    def restore_floor(self) -> int:
        """Move a decode engine to prefill when prefill is below its minimum."""
        live = self.scheduler.live_instances(switching=True)
        target = self._clamp_prefill_target(
            min(
                self.scheduler.min_prefill,
                max(0, len(live) - self.scheduler.min_decode),
            ),
        )
        prefill = [inst for inst in live if inst.role is Role.PREFILL]
        moved = 0
        decode = self.scheduler.live_instances(Role.DECODE)
        pool = [inst for inst in decode if inst.iid not in self.scheduler.pinned]
        if len(prefill) < target and len(decode) > self.scheduler.min_decode and pool:
            mover = min(pool, key=lambda inst: len(inst.prefill) + len(inst.decode))
            moved_engine = self.scheduler.roles.flip(
                Role.PREFILL,
                "floor_recovery",
                candidate=mover,
                bypass_cooldown=True,
                bypass_dwell=True,
            )
            moved = int(moved_engine is not None)
        self.scheduler.refresh_floor_state()
        if moved:
            log.warning(
                "CONTROL moved one engine to prefill to restore min_prefill: %d live prefill",
                self.scheduler.prefill_live(),
            )
        return moved
