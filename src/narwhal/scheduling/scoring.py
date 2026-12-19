"""Scores of engine splits and projections of prefill TTFT."""

from __future__ import annotations

import math
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace

from ..profiling.model import Profile
from ..types import Instance, Phase, Request, Role
from .demand import Demand, DemandModel, OutputEstimates, rounded
from .prefill import prefill_terms, queue_seconds, resident_prefill_seconds
from .scheduler.occupancy import decode_occupancy, decode_span

CACHE_RECHECK_S = 0.25


def queue_prefill(
    rows: Iterable[Request],
    profiles: Mapping[str, Profile],
    loads: dict[str, float],
    constants: dict[str, float],
    prompts: dict[str, int],
    corrections: Mapping[str, float] | None = None,
) -> list[tuple[float, float]]:
    """Queue waiting prefills in turn on the engine where each would finish first.

    `loads` holds the predicted prefill seconds of each engine, `constants` the largest prompt
    constant in that load and `prompts` the prompts in it; all three are updated. `corrections`
    holds the prefill correction of each engine. Returns the predicted completion of each row
    and the seconds it adds to its engine.
    """
    queued: list[tuple[float, float]] = []
    for row in rows:
        choices = []
        for iid, profile in profiles.items():
            batched, constant = prefill_terms(profile, row)
            if prompts.get(iid, 0) > 0:
                batched += queue_seconds(profile, row)
            correction = 1.0 if corrections is None else corrections.get(iid, 1.0)
            batched, constant = batched * correction, constant * correction
            choices.append((loads[iid] + batched + constant, iid, batched, constant))
        completion, iid, batched, constant = min(choices)
        added = batched + max(0.0, constant - constants[iid])
        constants[iid] = max(constants[iid], constant)
        loads[iid] += added
        prompts[iid] = prompts.get(iid, 0) + 1
        queued.append((completion, added))
    return queued


@dataclass(frozen=True)
class SplitScore:
    """Projected SLO ratios of one split of engines between prefill and decode."""

    prefill: int
    decode: int
    ttft_ratio: float
    tpot_ratio: float
    objective: float
    decode_queue_ratio: float = 0.0
    decode_tokens_per_engine: float = 0.0
    decode_slo_capacity_tokens: float | None = None
    decode_kv_capacity_tokens: float | None = None
    decode_request_limit: int | None = None
    decode_requests_per_engine: float = 0.0
    pending_decode_requests: int = 0
    pending_decode_tokens: float = 0.0
    decode_profile_covered: bool = True
    decode_correction: float = 1.0


@dataclass(frozen=True)
class PrefillProjection:
    """Projected TTFT of a waiting request on the live prefill pool."""

    rid: str
    at: float
    projected_ttft_s: float
    ttft_slo_s: float
    resident_prefill_s: float
    queued_prefill_s: float
    waiting_prefill: int

    @property
    def ratio(self) -> float:
        """Projected TTFT as a fraction of the TTFT target."""
        return self.projected_ttft_s / self.ttft_slo_s

    @property
    def breached(self) -> bool:
        """Whether the projected TTFT exceeds the target."""
        return self.projected_ttft_s > self.ttft_slo_s

    def details(self) -> dict[str, object]:
        """Projection fields for a controller decision record."""
        return {
            "trigger_rid": self.rid,
            "projected_ttft_s": rounded(self.projected_ttft_s),
            "ttft_slo_s": rounded(self.ttft_slo_s),
            "trigger_projected_ttft_ratio": rounded(self.ratio),
            "resident_prefill_s": rounded(self.resident_prefill_s),
            "queued_prefill_s": rounded(self.queued_prefill_s),
            "waiting_prefill": self.waiting_prefill,
        }


@dataclass(frozen=True)
class SplitSnapshot:
    """Fleet state and demand captured for scoring splits in one evaluation."""

    at: float
    demand: Demand
    current_prefill: int
    current_decode: int
    profiles: tuple[Profile, ...]
    profiles_complete: bool
    ttft_slo: float
    tpot_slo: float
    utilization: float
    prefill_pressure: float
    decode_pressure: float
    resident_prefill_s: float
    resident_decode_tokens: float
    resident_decode_requests: int
    pending_decode_tokens: float
    pending_decode_requests: int
    pending_decode_shapes: tuple[tuple[int, int], ...]
    decode_correction: float
    resident_profile_covered: bool
    queued_prefill_s: float = 0.0
    active_decode_instances: int = 0
    profile_options: tuple[tuple[int, tuple[Profile, ...]], ...] = ()
    demand_options: tuple[tuple[int, Demand], ...] = ()
    offered_outputs: tuple[int, ...] = ()
    decode_wait_ratios: tuple[tuple[int, float], ...] = ()

    @property
    def prefill_recovery_ratio(self) -> float:
        """Prefill pressure that counts queued prefill work against the TTFT target."""
        if self.queued_prefill_s <= 0 or self.current_prefill <= 0:
            return self.prefill_pressure
        return max(
            self.prefill_pressure,
            self.resident_prefill_s / (self.current_prefill * self.ttft_slo),
        )

    def score(
        self, prefill: int, demand: Demand | None = None, *, include_resident: bool = True
    ) -> SplitScore:
        """Score of the split with a given number of prefill engines."""
        decode = self.current_prefill + self.current_decode - prefill
        priced = next(
            (row for candidate_prefill, row in self.demand_options if candidate_prefill == prefill),
            None,
        )
        if demand is None:
            demand = priced or self.demand
        elif priced is not None and prefill != self.current_prefill:
            demand = replace(
                demand,
                prefill_engines=priced.prefill_engines,
                decode_engines=max(priced.decode_engines, demand.decode_engines),
                complete=priced.complete and demand.complete,
            )
        if prefill <= 0 or decode <= 0:
            return SplitScore(prefill, decode, float("inf"), float("inf"), float("inf"))
        ttft_ratio = demand.prefill_engines / (prefill * self.utilization)
        if include_resident:
            ttft_ratio = max(
                ttft_ratio,
                self.prefill_pressure * self.current_prefill / prefill,
                self.resident_prefill_s / (prefill * self.ttft_slo),
            )
        tpot_ratio = demand.decode_engines / (decode * self.utilization)
        resident_engines = max(decode, self.active_decode_instances or self.current_decode)
        tokens = self.resident_decode_tokens / resident_engines
        requests = self.resident_decode_requests / resident_engines
        active_requests = 1.0 if 0 < requests < 1 else requests
        active_tokens = tokens / requests if 0 < requests < 1 else tokens
        profiles = next(
            (
                rows
                for candidate_prefill, rows in self.profile_options
                if candidate_prefill == prefill
            ),
            self.profiles,
        )
        correction = self.decode_correction
        pending_covered = bool(profiles)
        if include_resident:
            for input_len, output_len in self.pending_decode_shapes:
                context = input_len + output_len / 2.0
                if not all(
                    p.decode_rps(
                        self.tpot_slo,
                        context,
                        output_len,
                        correction=correction,
                    )
                    and p.covers_decode(1, context)
                    for p in profiles
                ):
                    pending_covered = False
        capacity = (
            math.fsum(p.max_tokens(self.tpot_slo / correction, active_requests) for p in profiles)
            / len(profiles)
            if profiles
            else None
        )
        kv = [p.kv_capacity_tokens for p in profiles]
        kv_capacity = (
            float(min(value for value in kv if value is not None))
            if kv and all(value is not None for value in kv)
            else None
        )
        request_limit = (
            min(p.decode_request_limit(tokens / requests) for p in profiles)
            if requests > 0 and profiles
            else None
        )
        covered = not include_resident or (
            bool(profiles)
            and pending_covered
            and all(
                profile.covers_output(length)
                for profile in profiles
                for length in self.offered_outputs
            )
            and all(p.covers_decode(active_requests, active_tokens) for p in profiles)
        )
        if include_resident and prefill > self.current_prefill:
            covered = covered and self.resident_profile_covered
        if not covered:
            tpot_ratio = float("inf")
        decode_queue_ratio = (
            next((ratio for engines, ratio in self.decode_wait_ratios if engines == decode), 0.0)
            if include_resident
            else 0.0
        )
        if include_resident:
            tpot_ratio = max(
                tpot_ratio,
                self.decode_pressure * self.current_decode / decode,
            )
            if profiles:
                interval = (
                    math.fsum(
                        p.token_interval(math.ceil(active_tokens), active_requests)
                        for p in profiles
                    )
                    / len(profiles)
                    * correction
                )
                floor = (
                    math.fsum(p.token_interval(0) for p in profiles) / len(profiles) * correction
                )
                modeled = (
                    interval / self.tpot_slo
                    if floor >= self.tpot_slo
                    else max(0.0, interval - floor) / (self.tpot_slo - floor)
                )
                tpot_ratio = max(tpot_ratio, modeled)
        return SplitScore(
            prefill=prefill,
            decode=decode,
            ttft_ratio=ttft_ratio,
            tpot_ratio=tpot_ratio,
            objective=max(ttft_ratio, tpot_ratio, decode_queue_ratio),
            decode_queue_ratio=decode_queue_ratio,
            decode_tokens_per_engine=tokens,
            decode_slo_capacity_tokens=(
                capacity if capacity is not None and math.isfinite(capacity) else None
            ),
            decode_kv_capacity_tokens=kv_capacity,
            decode_request_limit=request_limit,
            decode_requests_per_engine=requests,
            pending_decode_requests=self.pending_decode_requests,
            pending_decode_tokens=self.pending_decode_tokens,
            decode_profile_covered=covered,
            decode_correction=correction,
        )


class SplitScorer:
    """Builder of split snapshots and prefill projections from live fleet state."""

    def __init__(self, demand: DemandModel) -> None:
        self.demand = demand
        self.monitor = demand.monitor
        self.scheduler = demand.scheduler

    def recheck(self, waiting: Iterable[Request]) -> None:
        """Refresh the cache evidence of waiting requests."""
        for row in waiting:
            self.scheduler.recheck_evidence(row, CACHE_RECHECK_S)

    def decode_wait_ratios(
        self, decodes: Iterable[int], refused_s: float = 0.0, refused_span_s: float = 0.0
    ) -> tuple[tuple[int, float], ...]:
        """Projected decode slot wait over its budget, for each decode engine count."""
        current = len(self.monitor.pool(Role.DECODE))
        handoff = self.scheduler.handoff_s() * current / self.scheduler.slo.ttft_s
        queued = [r for inst in self.monitor.instances.values() for r in inst.prefill.values()]
        estimate = self.demand.output_estimator()
        occupancy = decode_occupancy(
            self.scheduler,
            round(sum(r.input_len for r in queued) / len(queued)) if queued else 0,
            expected_output=estimate,
        )
        refused = (
            self.scheduler.slot_refusals.busiest(refused_s, max(refused_s, refused_span_s))
            if refused_s > 0
            else []
        )
        last = max((first for first, _, _ in occupancy.queued), default=0.0) if occupancy else 0.0
        rows = []
        for decode in decodes:
            ratio = handoff / decode if decode > 0 else 0.0
            if occupancy is not None:
                started, joined = occupancy.schedule(
                    occupancy.slots * decode // len(occupancy.engines),
                    tuple(decode_span(r, last, occupancy.step, estimate) for r in refused),
                )
                ratio = max(
                    [
                        ratio,
                        *((start - last) / self.scheduler.slo.ttft_s for start, _, _ in joined),
                        *(
                            (start - ready) / (deadline - ready)
                            for (ready, _, _), (start, _, _), deadline in zip(
                                occupancy.queued, started, occupancy.deadlines, strict=True
                            )
                            if start > ready and deadline > ready
                        ),
                    ]
                )
            rows.append((decode, ratio))
        return tuple(rows)

    def project_prefill(
        self,
        now: float,
        request: Request | None = None,
        *,
        additional_prefill: tuple[Instance, ...] = (),
    ) -> PrefillProjection | None:
        """Projected TTFT of one waiting request, or of the worst one, on the prefill pool."""
        pool = [*self.scheduler.live_instances(Role.PREFILL), *additional_prefill]
        if not pool:
            return None
        profiles: dict[str, Profile] = {}
        for inst in pool:
            profile = self.scheduler.profiles.get(inst.iid)
            if profile is None:
                return None
            profiles[inst.iid] = profile

        waiting = [row for row in self.monitor.waiting.values() if row.phase is Phase.PREFILL]
        if request is not None:
            queued = self.monitor.waiting.get(request.rid)
            if queued is None or queued.phase is not Phase.PREFILL:
                waiting.append(request)
        self.recheck(waiting)
        if not waiting:
            return None
        waiting.sort(key=lambda row: row.arrived_at if row.arrived_at is not None else now)

        health = self.scheduler.health
        probation = health.probation_set() if health is not None else set()
        loads: dict[str, float] = {}
        constants: dict[str, float] = {}
        prompts: dict[str, int] = {}
        resident_prefill = 0.0
        corrections = {inst.iid: self.monitor.prefill_correction(inst.iid) for inst in pool}
        for inst in pool:
            profile = profiles[inst.iid]
            correction = corrections[inst.iid]
            resident = resident_prefill_seconds(profile, inst) * correction
            penalty = health.penalty_s if health is not None and inst.iid in probation else 0.0
            loads[inst.iid] = resident + penalty
            prompts[inst.iid] = len(inst.prefill)
            constants[inst.iid] = correction * max(
                (prefill_terms(profile, r)[1] for r in inst.prefill.values()), default=0.0
            )
            resident_prefill += resident

        focus = request.rid if request is not None else None
        projected: list[tuple[float, Request]] = []
        queued_prefill = 0.0
        for row, (completion, added) in zip(
            waiting,
            queue_prefill(waiting, profiles, loads, constants, prompts, corrections),
            strict=True,
        ):
            queued_prefill += added
            elapsed = max(0.0, now - (row.arrived_at if row.arrived_at is not None else now))
            projected.append((elapsed + completion, row))

        if focus is not None:
            selected = next((entry for entry in projected if entry[1].rid == focus), None)
            if selected is None:
                return None
        else:
            selected = max(projected, key=lambda entry: (entry[0], entry[1].rid))
        ttft_s, row = selected
        return PrefillProjection(
            rid=row.rid,
            at=now,
            projected_ttft_s=ttft_s,
            ttft_slo_s=self.scheduler.slo.ttft_s,
            resident_prefill_s=resident_prefill,
            queued_prefill_s=queued_prefill,
            waiting_prefill=len(waiting),
        )

    def capture(
        self,
        now: float,
        demand: Demand,
        *,
        utilization: float,
        observed_load: tuple[float, float],
        estimates: OutputEstimates | None = None,
        correction: float | None = None,
        window_s: float | None = None,
        step_s: float | None = None,
        resident_s: float | None = None,
        prefills: Collection[int] | None = None,
        refused_span_s: float = 0.0,
    ) -> SplitSnapshot:
        """Snapshot of fleet state and demand for scoring splits."""
        instances = tuple(self.scheduler.live_instances())
        profiles = tuple(
            profile
            for inst in instances
            if (profile := self.scheduler.profiles.get(inst.iid)) is not None
        )
        prefill_profiles = {
            inst.iid: profile
            for inst in instances
            if inst.role is Role.PREFILL
            and (profile := self.scheduler.profiles.get(inst.iid)) is not None
        }
        waiting = tuple(self.monitor.waiting.values())
        resident_prefill = 0.0
        resident_covered = True
        seat_waiting = self.monitor.seat_waiting()
        seated_requests, seated_tokens = 0, 0
        constants: dict[str, float] = {}
        loads: dict[str, float] = {}
        prompts: dict[str, int] = {}
        health = self.scheduler.health
        probation = health.probation_set() if health is not None else set()
        for inst in instances:
            profile = self.scheduler.profiles.get(inst.iid)
            running = self.monitor.running_prefill_seconds(inst.iid, seat_waiting)
            resident_prefill += running
            penalty = health.penalty_s if health is not None and inst.iid in probation else 0.0
            loads[inst.iid] = running + penalty
            prompts[inst.iid] = sum(1 for r in inst.prefill.values() if r.rid not in seat_waiting)
            if profile is not None:
                constants[inst.iid] = self.monitor.prefill_correction(inst.iid) * max(
                    (
                        prefill_terms(profile, r)[1]
                        for r in inst.prefill.values()
                        if r.rid not in seat_waiting
                    ),
                    default=0.0,
                )
            if inst.decode:
                seated = self.monitor.seat_legs(inst.iid)[0]
                tokens = sum(leg.length for leg in seated)
                seated_requests += len(seated)
                seated_tokens += tokens
                resident_covered = (
                    resident_covered
                    and profile is not None
                    and profile.covers_decode(len(seated), tokens)
                )
        queued_prefill = 0.0
        if prefill_profiles:
            arrivals = sorted(
                (r for r in waiting if r.phase is Phase.PREFILL),
                key=lambda r: r.arrived_at if r.arrived_at is not None else now,
            )
            corrections = {iid: self.monitor.prefill_correction(iid) for iid in prefill_profiles}
            queue = queue_prefill(
                arrivals, prefill_profiles, loads, constants, prompts, corrections
            )
            queued_prefill = math.fsum(added for _, added in queue)
            resident_prefill += queued_prefill
        pending = [r for inst in instances for r in inst.prefill.values()] + list(waiting)
        estimates = self.demand._output_estimates() if estimates is None else estimates
        pending_shapes = tuple(
            (r.input_len, self.demand._expected_output(r.input_len, r.wanted_len, estimates))
            for r in pending
        )
        current_prefill = sum(inst.role is Role.PREFILL for inst in instances)
        profile_options_list: list[tuple[int, tuple[Profile, ...]]] = []
        prefill_iids: dict[int, set[str]] = {}
        for prefill in range(1, len(instances)):
            if prefills is not None and prefill not in prefills:
                continue
            roles = {inst.iid: inst.role for inst in instances}
            rows: tuple[Profile, ...]
            if abs(prefill - current_prefill) > 1:
                rows = ()
            else:
                if prefill != current_prefill:
                    target = Role.PREFILL if prefill > current_prefill else Role.DECODE
                    donor, _ = self.scheduler.roles.planned_donor(target)
                    if donor is not None:
                        roles[donor.iid] = target
                rows = self.scheduler.profiles.profiles_for_split(
                    roles, prefill, len(instances) - prefill, roles
                )
            profile_options_list.append((prefill, rows))
            prefill_iids[prefill] = {iid for iid, role in roles.items() if role is Role.PREFILL}
        profile_options = tuple(profile_options_list)
        demand_options = (
            tuple(
                (
                    prefill,
                    self.demand.price_profiles(
                        now,
                        window_s=window_s,
                        step_s=step_s,
                        profiles=rows,
                        estimates=estimates,
                        correction=correction,
                        prefill_iids=prefill_iids[prefill],
                        resident_s=resident_s,
                    ),
                )
                for prefill, rows in profile_options
            )
            if window_s is not None and step_s is not None
            else ()
        )
        return SplitSnapshot(
            at=now,
            demand=demand,
            current_prefill=sum(inst.role is Role.PREFILL for inst in instances),
            current_decode=sum(inst.role is Role.DECODE for inst in instances),
            profiles=profiles,
            profiles_complete=len(profiles) == len(instances),
            ttft_slo=self.scheduler.slo.ttft_s,
            tpot_slo=self.scheduler.slo.tpot_s,
            utilization=utilization,
            prefill_pressure=observed_load[0],
            decode_pressure=observed_load[1],
            resident_prefill_s=resident_prefill,
            resident_decode_tokens=seated_tokens,
            resident_decode_requests=seated_requests,
            decode_wait_ratios=self.decode_wait_ratios(
                (len(instances) - prefill for prefill, _ in profile_options),
                refused_s=step_s or 0.0,
                refused_span_s=refused_span_s,
            ),
            pending_decode_tokens=math.fsum(
                input_len + output / 2.0 for input_len, output in pending_shapes
            ),
            pending_decode_requests=len(pending),
            pending_decode_shapes=pending_shapes,
            decode_correction=(
                self.demand._decode_correction() if correction is None else correction
            ),
            resident_profile_covered=resident_covered,
            queued_prefill_s=queued_prefill,
            active_decode_instances=sum(bool(inst.decode) for inst in instances),
            profile_options=profile_options,
            demand_options=demand_options,
            offered_outputs=tuple(
                (
                    row.value[1]
                    if row.overflow
                    else self.demand._expected_output(row.value[0], row.value[1], estimates)
                )
                for row in self.demand.expected_decode.rows(
                    now - (window_s if window_s is not None else 0.0)
                )
                if row.value[1] > 0
            ),
        )


def decision_details(
    current: SplitScore,
    candidate: SplitScore,
    demand: Demand,
) -> dict[str, object]:
    """Decision record fields for a move from the current split to a candidate."""
    return {
        "current_prefill": current.prefill,
        "current_decode": current.decode,
        "decision_basis": "demand_projection"
        if demand.complete
        else (
            "prefill_pressure_recovery"
            if candidate.prefill > current.prefill
            else "decode_pressure_recovery"
        ),
        "prefill_work": rounded(demand.prefill_engines),
        "decode_work": rounded(demand.decode_engines),
        "projected_ttft_ratio": rounded(candidate.ttft_ratio),
        "projected_tpot_ratio": rounded(candidate.tpot_ratio),
        "projected_decode_wait_ratio": rounded(candidate.decode_queue_ratio),
        "objective": rounded(candidate.objective),
        "objective_delta": rounded(current.objective - candidate.objective),
        "decode_tokens_per_engine": rounded(candidate.decode_tokens_per_engine, 3),
        "decode_slo_capacity_tokens": (
            round(candidate.decode_slo_capacity_tokens, 3)
            if candidate.decode_slo_capacity_tokens is not None
            else None
        ),
        "decode_kv_capacity_tokens": candidate.decode_kv_capacity_tokens,
        "decode_request_limit": candidate.decode_request_limit,
        "decode_requests_per_engine": rounded(
            candidate.decode_requests_per_engine,
            3,
        ),
        "pending_decode_requests": candidate.pending_decode_requests,
        "pending_decode_tokens": rounded(candidate.pending_decode_tokens, 3),
        "decode_profile_covered": candidate.decode_profile_covered,
        "decode_correction": rounded(candidate.decode_correction),
        "arrivals": demand.arrivals,
        "output_observations": demand.output_observations,
        "demand_complete": demand.complete,
        "arrivals_beyond_profile": demand.arrivals_beyond_profile,
        "unsized_offers": demand.unsized_offers,
    }
