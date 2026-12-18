"""Request placement and the scheduler state shared with role control."""

from __future__ import annotations

import logging
import math
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable
from typing import Any

from ...profiling.store import ProfileStore
from ...types import LEG_CONNECTION, Instance, Phase, Request, Role
from .. import costs
from ..availability import EngineAvailability
from ..control import SLO, PrefillFloor, Thresholds
from ..costs import Cost
from ..health import DriftTracker
from ..monitor import InstanceMonitor
from ..outcomes import OutcomeWindow
from ..prefill import appended_prefill_seconds, prefill_seconds, resident_prefill_seconds
from .occupancy import SlotRefusals, SlotWaitHeadroom
from .roles import RoleChanges

log = logging.getLogger("narwhal.scheduler")

# Share of the TTFT target by which a lender's projected first token must beat the prefill
# engines', so that prediction noise alone does not move a prompt onto a decode engine.
LEND_MARGIN = 0.05
# Share of a waiting decode leg's time left that lent prefill and the handoff may fill. The
# lent prefill is priced from the curve of an idle engine, but a lender runs it in batches
# with its decode streams, so it can take longer than priced.
LENT_SLACK_SHARE = 0.8


class GlobalScheduler:
    """Scheduler that places each request on the cheapest engine for its phase."""

    def __init__(
        self,
        monitor: InstanceMonitor,
        profiles: ProfileStore,
        slo: SLO,
        thresholds: Thresholds | None = None,
        clock: Callable[[], float] = time.monotonic,
        eject_after: int = 3,
        flip_history: int = 1000,
        health: DriftTracker | None = None,
        pinned: frozenset[str] = frozenset(),
        min_prefill: int = 1,
        min_decode: int = 1,
        advisory: bool = False,
        on_floor_event: Callable[[dict], None] | None = None,
        on_control_event: Callable[[dict], None] | None = None,
        on_availability_event: Callable[[dict], None] | None = None,
        outcome_bucket_s: float = 1.0,
        outcome_retained_s: float = 480.0,
        prefill_on_decode: bool = False,
    ) -> None:
        self.monitor = monitor
        self.profiles = profiles
        self.slo = slo
        self.th = thresholds or Thresholds()
        self._clock = clock
        self.health = health
        self.min_prefill = max(1, min_prefill)
        self.min_decode = max(1, min_decode)
        self.advisory = advisory
        self.prefill_on_decode = prefill_on_decode
        self.output_estimator: Callable[[], Callable[[Request], int]] = lambda: lambda r: 0
        self.slot_wait: Callable[[Request, float], float] | None = None
        self.ttft_margin = 0.0
        self.on_floor_event = on_floor_event
        self.on_control_event = on_control_event
        self.on_eject: Callable[[str], None] | None = None
        self.switch_requires_idle = False
        self.on_flip: Callable[[Instance, Role], None] | None = None
        self.switch_holds: dict[str, float] = {}
        self.switch_hold_s = 15.0
        self.stale_handoff: Callable[[str, str], bool] | None = None
        self.recheck_cache_evidence: Callable[[Request, float], None] | None = None
        self.roles = RoleChanges(self, flip_history)
        self.unserved = 0
        self.outcomes = OutcomeWindow(clock, outcome_bucket_s, outcome_retained_s)
        self.slot_headroom = SlotWaitHeadroom(clock)
        self.slot_refusals = SlotRefusals(clock)
        self.availability = EngineAvailability(
            monitor,
            clock,
            eject_after=eject_after,
            on_change=self.refresh_floor_state,
            on_eject=self._notify_eject,
            pinned=pinned,
            on_event=on_availability_event,
        )
        self.prefill_floor = PrefillFloor(
            clock,
            self.prefill_live,
            self.quarantine_list,
            self.ejected,
            self.min_prefill,
            on_floor_event,
        )

    def forget(self, iid: str) -> None:
        """Drop all scheduling state of an engine that left the fleet."""
        self.switch_holds.pop(iid, None)
        self.roles.forget(iid)
        if self.health is not None:
            self.health.evicted(iid)
        self.availability.forget(iid)

    def _notify_eject(self, iid: str) -> None:
        if self.on_eject is not None:
            self.on_eject(iid)

    @property
    def pinned(self) -> frozenset[str]:
        """Engines whose role is fixed."""
        return self.availability.pinned

    @pinned.setter
    def pinned(self, pinned: frozenset[str]) -> None:
        self.availability.pinned = pinned

    @property
    def builds(self) -> dict[str, str] | None:
        """Build of each engine while the router accepts two engine builds, else None."""
        return self.availability.builds

    @builds.setter
    def builds(self, builds: dict[str, str] | None) -> None:
        self.availability.builds = builds

    def other_builds(self, iid: str | None) -> set[str]:
        """Engines of a build other than an engine's, while two builds are accepted."""
        builds = self.builds
        if builds is None or iid is None:
            return set()
        own = builds.get(iid)
        return {other for other in self.monitor.instances if builds.get(other) != own}

    def decodable(self, pool: list[Instance]) -> list[Instance]:
        """Engines of a pool whose build has a live decode engine, while two builds are accepted."""
        builds = self.builds
        if builds is None:
            return pool
        found = {builds.get(inst.iid) for inst in self.live_instances(Role.DECODE)}
        return [inst for inst in pool if builds.get(inst.iid) in found]

    @property
    def ejected(self) -> dict[str, float]:
        """Ejected engines, each with the time of its ejection or last probe."""
        return self.availability.ejected

    @property
    def draining(self) -> set[str]:
        """Engines that are draining."""
        return self.availability.draining

    @property
    def quarantined(self) -> dict[str, float]:
        """Engines on hold, each with the time its hold ends."""
        return self.availability.quarantined

    @property
    def liveness_misses(self) -> dict[str, int]:
        """Consecutive missed liveness checks of each engine."""
        return self.availability.liveness_misses

    @property
    def verifying(self) -> set[tuple[str, str]]:
        """Engines with a verification in progress, each with its kind."""
        return self.availability.verifying

    @property
    def inference_suspects(self) -> set[str]:
        """Engines that need inference verification before readmission."""
        return self.availability.inference_suspects

    def record_failure(self, iid: str, klass: str = LEG_CONNECTION) -> str | None:
        """Count a failed leg against an engine and return the verdict at the failure limit."""
        return self.availability.record_failure(iid, klass)

    def quarantine(self, iid: str, seconds: float) -> bool:
        """Hold an engine out of placement for a time, or until inference verification."""
        return self.availability.quarantine(iid, seconds)

    def quarantine_list(self) -> list[str]:
        """Engines on hold."""
        return self.availability.quarantine_list()

    def eject(self, iid: str, cause: str) -> bool:
        """Eject an engine from placement."""
        return self.availability.eject(iid, cause)

    def release_hold(self, iid: str, cause: str) -> bool:
        """End the hold on an engine."""
        return self.availability.release_hold(iid, cause)

    def holds_snapshot(self) -> dict[str, list[dict[str, Any]]]:
        """Engines on hold by kind, with the time held and the time remaining."""
        return self.availability.holds_snapshot()

    def drain(self, iid: str) -> None:
        """Exclude an engine from new placements while it drains."""
        self.availability.drain(iid)

    def finish_drain(self, iid: str) -> None:
        """End the drain of an engine and readmit it."""
        self.availability.finish_drain(iid)

    def record_answer(self, iid: str, evidence: str, *, via: str | None = None) -> None:
        """Clear the failure streaks that an answer disproves, and readmit a recovered engine."""
        self.availability.record_answer(iid, evidence, via=via)

    def breaker_snapshot(self) -> dict[str, Any]:
        """Failure streaks and counts of ejections, holds and readmissions."""
        return self.availability.breaker_snapshot()

    def sweep_due(self, after_s: float) -> bool:
        """Whether the liveness sweep interval has passed since the last sweep."""
        return self.availability.sweep_due(after_s)

    def probe_due(self, after_s: float) -> list[str]:
        """Ejected engines due for a readmission probe."""
        return self.availability.probe_due(after_s)

    def live_instances(
        self,
        role: Role | None = None,
        *,
        exclude: set[str] | frozenset[str] = frozenset(),
        switching: bool = False,
    ) -> list[Instance]:
        """Engines available for placement."""
        return self.availability.live_instances(role, exclude=exclude, switching=switching)

    def role_pool(self, role: Role, instances: list[Instance]) -> list[Instance]:
        """Engines that can take a role: its own, or any unpinned engine before roles are bound."""
        return self.availability.role_pool(role, instances)

    def role_covered_without(self, iid: str) -> bool:
        """Whether other live engines can serve the roles of an engine."""
        return self.availability.role_covered_without(iid)

    def cost(
        self,
        request: Request,
        inst: Instance,
        *,
        warm: bool = True,
        probation: Collection[str] | None = None,
    ) -> Cost:
        """Placement cost of a request on an engine for its phase."""
        return costs.cost(
            request,
            inst,
            monitor=self.monitor,
            profiles=self.profiles,
            slo=self.slo,
            health=self.health,
            warm=warm,
            probation=probation,
        )

    def decode_price(
        self,
        request: Request,
        iid: str,
        requests: int,
        tokens: int,
        *,
        probation: Collection[str] | None = None,
    ) -> float:
        """Decode placement price of a request on an engine that holds a given decode load."""
        return costs.decode_price(
            request,
            iid,
            requests,
            tokens,
            monitor=self.monitor,
            profiles=self.profiles,
            slo=self.slo,
            health=self.health,
            probation=probation,
        )

    def decode_share(
        self, request: Request, inst: Instance, *, probation: Collection[str] | None = None
    ) -> float:
        """Fraction of an engine's TPOT headroom held once it takes a decode request."""
        return costs.decode_share(
            request,
            inst,
            monitor=self.monitor,
            profiles=self.profiles,
            slo=self.slo,
            health=self.health,
            probation=probation,
        )

    def meets_slo(self, request: Request, cost: Cost, *, ttft_margin: float = 0.0) -> bool:
        """Whether the placement price fits the budget of its phase."""
        return costs.meets_slo(request, cost, slo=self.slo, ttft_margin=ttft_margin)

    def handoff_s(self) -> float:
        """Mean decode handoff delay in the last interval."""
        return self.monitor.mean_handoff_delay(inst.iid for inst in self.monitor.pool(Role.DECODE))

    def prefill_load(self, inst: Instance) -> float:
        """Prefill load of an engine as a fraction of the TTFT target."""
        return costs.prefill_load(inst, monitor=self.monitor, profiles=self.profiles, slo=self.slo)

    def decode_load(self, inst: Instance) -> float:
        """Decode load of an engine as a fraction of the TPOT target."""
        return costs.decode_load(inst, monitor=self.monitor, profiles=self.profiles, slo=self.slo)

    @property
    def outcome_bucket_s(self) -> float:
        """Bucket width of the outcome history in seconds."""
        return self.outcomes.bucket_s

    @property
    def outcome_retained_s(self) -> float:
        """Retention period of the outcome history in seconds."""
        return self.outcomes.retained_s

    def note_outcome(self, ttft_ok: bool, tpot_ok: bool, *, at: float | None = None) -> None:
        """Record whether one finished request met its TTFT and TPOT targets."""
        self.outcomes.note_outcome(ttft_ok, tpot_ok, at=at)

    def outcome_counts(self, since_s: float) -> tuple[int, int, int]:
        """TTFT passes, TPOT passes and total outcomes since a time."""
        return self.outcomes.outcome_counts(since_s)

    def outcome_summary(self) -> dict[str, int | float]:
        """Size and coverage of the retained outcome history."""
        return self.outcomes.outcome_summary()

    def refresh_floor_state(self) -> None:
        """Update the prefill floor tracker with the current live prefill count."""
        self.prefill_floor.minimum = self.min_prefill
        self.prefill_floor.on_event = self.on_floor_event
        self.prefill_floor.refresh()

    def floor_snapshot(self) -> dict:
        """Breach state and totals of the prefill floor."""
        return self.prefill_floor.snapshot()

    def prefill_live(self) -> int:
        """Number of live prefill engines."""
        return len(self.live_instances(Role.PREFILL))

    def decode_live(self) -> int:
        """Number of live decode engines."""
        return len(self.live_instances(Role.DECODE))

    def _prefill_candidates(self) -> list[Instance]:
        live = self.live_instances()
        return [i for i in live if i.role is Role.PREFILL] or live

    def prefill_admission_price(
        self, request: Request, inst: Instance, borrowed: Collection[str] | None = None
    ) -> float:
        """Prefill admission price on an engine, infinite on a busy decode engine unable to lend."""
        if (
            not self.live_instances(Role.PREFILL)
            and inst.role is Role.DECODE
            and inst.decode
            and not (inst.iid in borrowed if borrowed is not None else self.borrows(request, inst))
        ):
            return float("inf")
        lends = self.prefill_on_decode and inst.role is Role.DECODE
        return self.cost(request, inst, warm=not lends)[1]

    def role_placeable(self, role: Role) -> bool:
        """Whether a live engine can take work for a role."""
        return bool(self.role_pool(role, self.live_instances()))

    def prefill_ready_s(self, request: Request, inst: Instance) -> float:
        """Seconds until an engine would finish the prefill of a request."""
        profile = self.profiles.get(inst.iid)
        if profile is None:
            return 0.0
        return appended_prefill_seconds(profile, inst, request) * self.monitor.prefill_correction(
            inst.iid
        )

    def cheapest_own_prefill(self, request: Request) -> float | None:
        """Shortest prefill time of a request alone on a prefill engine."""
        floors = [
            prefill_seconds(profile, request) * self.monitor.prefill_correction(inst.iid)
            for inst in self._prefill_candidates()
            if (profile := self.profiles.get(inst.iid)) is not None
        ]
        return min(floors) if floors else None

    def fleet_may_prefill_within(
        self, request: Request, budget_s: float, unknown_caches: Collection[str] = ()
    ) -> bool:
        """Whether any engine in the fleet can prefill a request within a budget."""
        for iid, inst in self.monitor.instances.items():
            if iid in self.pinned and inst.role is not Role.PREFILL:
                continue
            profiles = self.profiles.profiles_for_engine(iid)
            correction = self.monitor.prefill_correction(iid)
            if not profiles or any(
                prefill_seconds(profile, request) * correction <= budget_s
                or (iid in unknown_caches and profile.cached_ttft_a is not None)
                for profile in profiles
            ):
                return True
        return False

    def pool_load(self, role: Role) -> float:
        """Mean load of the live engines in a role, including lenders for the prefill role."""
        doing = [
            instance
            for instance in self.live_instances()
            if instance.role is role or (role is Role.PREFILL and instance.prefill)
        ]
        phase_load = self.prefill_load if role is Role.PREFILL else self.decode_load
        engines = (
            sum(
                not (
                    instance.role is Role.DECODE
                    and all(leg.borrowed for leg in instance.prefill.values())
                )
                for instance in doing
            )
            if role is Role.PREFILL
            else len(doing)
        )
        load = math.fsum(phase_load(instance) for instance in doing)
        return load / (engines or len(doing)) if doing else 0.0

    def decode_exclusion(self, request: Request, exclude: Collection[str] = ()) -> set[str]:
        """Decode engines to exclude: other builds, plus prefill, stale, or stalled peers."""
        if request.phase is not Phase.DECODE:
            return set()
        producer = request.prefill_instance
        builds = self.builds
        if builds is not None:
            other = self.other_builds(producer)
            exclude = {*exclude, *other}
        pool = self.role_pool(Role.DECODE, self.live_instances(exclude=set(exclude)))
        excluded = {producer} if producer is not None and len(pool) > 1 else set()
        excluded &= {inst.iid for inst in pool}
        excluded |= self.stale_decode_engines(request, exclude)
        stalled = {inst.iid for inst in pool if self.monitor.decode_stalled(inst.iid)}
        if any(inst.iid not in excluded | stalled for inst in pool):
            excluded |= stalled
        return excluded if builds is None else excluded | other

    def stale_decode_engines(self, request: Request, exclude: Collection[str] = ()) -> set[str]:
        """Engines with a stale path from a request's prefill engine, while a fresh one remains."""
        stale, producer = self.stale_handoff, request.prefill_instance
        if stale is None or producer is None or request.phase is not Phase.DECODE:
            return set()
        exclude = {*exclude, *self.other_builds(producer)}
        pool = self.role_pool(Role.DECODE, self.live_instances(exclude=exclude))
        held = {inst.iid for inst in pool if stale(producer, inst.iid)}
        return held if any(inst.iid not in held | {producer} for inst in pool) else set()

    def has_fresh_consumer(self, producer: str, decodes: list[Instance]) -> bool:
        """Whether another decode engine has a fresh handoff from a prefill engine."""
        stale = self.stale_handoff
        if stale is None:
            return True
        return any(d.iid != producer and not stale(producer, d.iid) for d in decodes)

    def _fresh_producers(self, candidates: list[Instance]) -> list[Instance]:
        if self.stale_handoff is None:
            return candidates
        decodes = self.role_pool(Role.DECODE, self.live_instances())
        fresh = [
            inst
            for inst in candidates
            if self.has_fresh_consumer(
                inst.iid, [d for d in decodes if d.iid not in self.other_builds(inst.iid)]
            )
        ]
        return fresh or candidates

    def borrows(self, request: Request, inst: Instance) -> bool:
        """Whether a request may prefill on a decode engine."""
        return self.lender(request)(inst)

    def lender(self, request: Request) -> Callable[[Instance], bool]:
        """Predicate for the decode engines that can lend prefill to a request."""
        if not self.prefill_on_decode or self._decode_seats_full():
            return lambda inst: False
        unusable = self.held_for_switch() | self.pinned
        if self.health is not None:
            unusable |= self.health.probation_set()
        decode_pool = {inst.iid for inst in self.role_pool(Role.DECODE, self.live_instances())}
        estimate = self.output_estimator()
        handoff = self.handoff_s()
        builds = self.builds
        if builds is not None:
            per_build = Counter(builds.get(iid) for iid in decode_pool)

        def borrows(inst: Instance) -> bool:
            pool = len(decode_pool) if builds is None else per_build[builds.get(inst.iid)]
            return (
                inst.role is Role.DECODE
                and inst.iid not in unusable
                and pool > (inst.iid in decode_pool)
                and not self.monitor.decode_stalled(inst.iid)
                and self._legs_keep_deadlines(request, inst, handoff)
                and costs.decode_engine_prefill(
                    request,
                    inst,
                    monitor=self.monitor,
                    profiles=self.profiles,
                    slo=self.slo,
                    expected_output=estimate,
                )
            )

        return borrows

    def _legs_keep_deadlines(self, request: Request, inst: Instance, handoff_s: float) -> bool:
        """Whether waiting decode legs on `inst` stay within `LENT_SLACK_SHARE` of their slack."""
        slack = self.monitor.first_token_slack(inst.iid)
        if slack == float("inf"):
            return True
        lent = self.monitor.lent_prefill_s(inst.iid, request)
        return lent + handoff_s <= LENT_SLACK_SHARE * slack

    def _decode_seats_full(self) -> bool:
        """Whether a decode leg waits for a seat, so that decode engines have no time to lend."""
        return bool(self.monitor.seat_waiting()) or any(
            r.phase is Phase.DECODE for r in self.monitor.waiting.values()
        )

    def prefill_pool(
        self, request: Request, instances: list[Instance]
    ) -> tuple[list[Instance], set[str]]:
        """Prefill candidates for a request, and the decode engines among them that lend."""
        pool = self.role_pool(Role.PREFILL, instances)
        if self.builds is not None:
            pool = self.decodable(pool)
        if not self.prefill_on_decode:
            return pool, set()
        own = [inst for inst in pool if inst.role is Role.PREFILL]
        borrows = self.lender(request)
        borrowed = [inst for inst in instances if borrows(inst)]
        if not own and not borrowed:
            return pool, set()
        return own + borrowed, {inst.iid for inst in borrowed}

    def lent_waits(self) -> dict[str, float]:
        """Seconds until each live decode engine finishes the prefill it runs for others."""
        if not self.prefill_on_decode:
            return {}
        return {
            inst.iid: self.monitor.lent_prefill_s(inst.iid)
            for inst in self.live_instances(Role.DECODE)
        }

    def decode_wait_s(self, iid: str, waits: dict[str, float] | None = None) -> float:
        """Shortest wait of a decode leg behind lent prefill on an engine other than a producer."""
        waits = self.lent_waits() if waits is None else waits
        return min((wait for other, wait in waits.items() if other != iid), default=0.0)

    def first_token_s(
        self,
        request: Request,
        inst: Instance,
        prefill_s: float,
        waits: dict[str, float] | None = None,
    ) -> float:
        """Projected time to first token for `request` when prefill on `inst` takes `prefill_s`."""
        waited = 0.0 if request.arrived_at is None else max(0.0, self._clock() - request.arrived_at)
        if request.single_leg:
            return waited + prefill_s
        decode = self.decode_wait_s(inst.iid, waits)
        return waited + max(prefill_s, decode) + self.handoff_s()

    def lending_pays(
        self,
        request: Request,
        inst: Instance,
        price_s: float,
        own_first_s: float,
        waits: dict[str, float] | None = None,
    ) -> bool:
        """Whether lending on `inst` advances first token more than it delays resident decode."""
        profile = self.profiles.get(inst.iid)
        if profile is None or profile.decode_prefill_slowdown is None:
            return False
        resident = resident_prefill_seconds(profile, inst, warm=False)
        added = max(0.0, price_s - resident * self.monitor.prefill_correction(inst.iid))
        awaiting = self.monitor.awaiting_first_token(inst.iid)
        decoding = len(inst.decode) - awaiting
        delay = added * (profile.decode_prefill_slowdown * decoding + awaiting)
        gain = own_first_s - self.first_token_s(request, inst, price_s, waits)
        return gain > delay + LEND_MARGIN * self.slo.ttft_s

    def prefill_tier(
        self,
        request: Request,
        candidates: list[Instance],
        prices: dict[str, Cost],
        borrowed: Collection[str],
        waits: dict[str, float] | None = None,
    ) -> list[Instance]:
        """Prefill engines plus eligible lenders that beat them without a decode-slot wait."""
        own = [inst for inst in candidates if inst.iid not in borrowed]
        lent = [inst for inst in candidates if inst.iid in borrowed]
        if not lent or not own:
            return own or lent
        waits = self.lent_waits() if waits is None else waits
        first = min(self.first_token_s(request, i, prices[i.iid][1], waits) for i in own)
        return own + [
            inst
            for inst in lent
            if self.lending_pays(request, inst, prices[inst.iid][1], first, waits)
            and (
                request.single_leg
                or self.slot_wait is None
                or self.slot_wait(request, prices[inst.iid][1]) <= 0
            )
        ]

    def earliest_prefill(
        self,
        request: Request,
        tier: list[Instance],
        prices: dict[str, Cost],
        borrowed: Collection[str],
        waits: dict[str, float] | None = None,
    ) -> tuple[Instance | None, bool]:
        """Prefill engine from `tier` for `request`, plus whether any engine's price meets SLO."""
        waits = self.lent_waits() if waits is None else waits
        served = any(self.meets_slo(request, prices[i.iid]) for i in tier)
        first = {i.iid: self.first_token_s(request, i, prices[i.iid][1], waits) for i in tier}
        eligible = [
            i
            for i in tier
            if self.meets_slo(request, (0.0, first[i.iid]), ttft_margin=self.ttft_margin)
        ]
        if eligible and any(i.iid in borrowed for i in tier):
            return min(eligible, key=lambda i: (first[i.iid], i.iid in borrowed, i.iid)), served
        if eligible:
            return min(eligible, key=lambda i: (prices[i.iid], i.iid)), served
        own = [i for i in tier if i.iid not in borrowed]
        if not own:
            return None, served
        return min(own, key=lambda i: (prices[i.iid], i.iid)), served

    def schedule(self, request: Request, exclude: set[str] | None = None) -> Instance:
        """Choose the engine for a request in its phase."""
        chosen = self.place(request, exclude)
        if chosen is None:
            raise RuntimeError("no schedulable instances")
        return chosen

    def place(
        self,
        request: Request,
        exclude: set[str] | None = None,
        seated: Collection[str] | None = None,
    ) -> Instance | None:
        """Choose an engine for `request` in its phase, or None when it must wait for a seat."""
        exclude = set(exclude or ())
        exclude |= self.decode_exclusion(request, exclude)
        instances = self.live_instances(exclude=exclude)
        if not instances:
            raise RuntimeError("no schedulable instances")

        probation = self.health.probation_set() if self.health is not None else None
        borrowed: set[str] = set()
        if request.phase is Phase.PREFILL:
            request.cache_placement = None
            self.recheck_evidence(request, 0.0)
            candidates, borrowed = self.prefill_pool(request, instances)
        else:
            candidates = self.role_pool(Role.DECODE, instances)
        if not candidates:
            raise RuntimeError("no schedulable instances for the pinned roles")
        held = self.held_for_switch()
        if held and any(inst.iid not in held for inst in candidates):
            candidates = [inst for inst in candidates if inst.iid not in held]
        if request.phase is Phase.PREFILL:
            candidates = self._fresh_producers(candidates)
        prices = {
            i.iid: self.cost(request, i, warm=i.iid not in borrowed, probation=probation)
            for i in candidates
        }

        if request.phase is Phase.PREFILL:
            placed = self.prefill_choice(request, candidates, prices, borrowed, seated)
            if placed is None:
                return None
            chosen, served = placed
        else:
            chosen, served = self._cheapest(request, candidates, prices, borrowed, probation)
        if request.phase is Phase.PREFILL:
            request.borrowed = chosen.iid in borrowed
        if not served:
            self.unserved += 1
        if request.phase is Phase.PREFILL and request.cached_tokens:
            request.cache_placement = self._cache_placement(
                request, chosen, candidates, prices, probation, borrowed
            )
        return chosen

    def hold_for_switch(self, iid: str) -> None:
        """Hold an engine out of new placements until its role switch."""
        self.switch_holds = {iid: self._clock()}

    def renew_draining_holds(self) -> None:
        """Extend the switch hold of each held engine that still has work."""
        now = self._clock()
        for iid in self.held_for_switch():
            inst = self.monitor.instances.get(iid)
            if inst is not None and (inst.prefill or inst.decode):
                self.switch_holds[iid] = now

    def held_for_switch(self) -> set[str]:
        """Engines held out of new placements for a role switch."""
        now = self._clock()
        self.switch_holds = {
            iid: at for iid, at in self.switch_holds.items() if now - at <= self.switch_hold_s
        }
        return set(self.switch_holds)

    def recheck_evidence(self, request: Request, fresh_s: float) -> None:
        """Refresh the cache evidence of a prefill request."""
        if (
            request.phase is Phase.PREFILL
            and request.cached_tokens
            and self.recheck_cache_evidence is not None
        ):
            self.recheck_cache_evidence(request, fresh_s)

    def _cheapest(
        self,
        request: Request,
        candidates: list[Instance],
        prices: dict[str, Cost],
        borrowed: Collection[str] = frozenset(),
        probation: Collection[str] | None = None,
    ) -> tuple[Instance, bool]:
        if request.phase is Phase.PREFILL:
            placed = self.prefill_choice(request, candidates, prices, borrowed)
            if placed is None:
                raise RuntimeError("no schedulable instances")
            return placed
        eligible = [i for i in candidates if self.meets_slo(request, prices[i.iid])]
        if eligible:
            if probation is None and self.health is not None:
                probation = self.health.probation_set()
            shares = {i.iid: self.decode_share(request, i, probation=probation) for i in eligible}
            return min(
                eligible, key=lambda i: (prices[i.iid][0], shares[i.iid], prices[i.iid], i.iid)
            ), True
        return min(candidates, key=lambda i: (prices[i.iid], i.iid)), False

    def prefill_choice(
        self,
        request: Request,
        candidates: list[Instance],
        prices: dict[str, Cost],
        borrowed: Collection[str],
        seated: Collection[str] | None = None,
    ) -> tuple[Instance, bool] | None:
        """Prefill engine with a seat for a request, chosen from the tier of all candidates."""
        waits = self.lent_waits()
        tier = self.prefill_tier(request, candidates, prices, borrowed, waits)
        if seated is not None:
            tier = [inst for inst in tier if inst.iid in seated]
        if not tier:
            return None
        chosen, served = self.earliest_prefill(request, tier, prices, borrowed, waits)
        if chosen is not None:
            return chosen, served
        if any(inst.iid not in borrowed for inst in candidates):
            return None
        return min(tier, key=lambda i: (prices[i.iid], i.iid)), served

    def _cache_placement(
        self,
        request: Request,
        chosen: Instance,
        candidates: list[Instance],
        prices: dict[str, Cost],
        probation: Collection[str] | None,
        borrowed: Collection[str],
    ) -> dict[str, Any] | None:
        """Record of a cache-aware placement and its cold alternative."""
        profile = self.profiles.get(chosen.iid)
        if profile is None:
            return None
        correction = self.monitor.prefill_correction(chosen.iid)
        return {
            "placed_iid": chosen.iid,
            "placed_cached_tokens": request.cached_tokens.get(chosen.iid, 0),
            "evidence_sequence": request.cache_sequences.get(chosen.iid),
            "predicted_prefill_s": prefill_seconds(profile, request) * correction,
            "cold_prefill_s": profile.prefill_time(request.input_len) * correction,
            "prefill_correction": correction,
            "cold_choice_iid": self._cold_choice(request, candidates, prices, probation, borrowed),
        }

    def _cold_choice(
        self,
        request: Request,
        candidates: list[Instance],
        prices: dict[str, Cost],
        probation: Collection[str] | None,
        borrowed: Collection[str],
    ) -> str:
        """Engine that the request would get without cache evidence."""
        cold = self._cold_prices(request, candidates, prices, probation)
        return self._cheapest(request, candidates, cold, borrowed)[0].iid

    def _cold_prices(
        self,
        request: Request,
        candidates: list[Instance],
        prices: dict[str, Cost],
        probation: Collection[str] | None,
    ) -> dict[str, Cost]:
        return {
            i.iid: (
                self.cost(request, i, warm=False, probation=probation)
                if _cached_on(i.iid, request, i.prefill.values())
                else prices[i.iid]
            )
            for i in candidates
        }

    def health_pass(self) -> None:
        """Feed decode drift to the health tracker and eject the engines that reach eviction."""
        if self.health is None:
            return
        for inst in self.monitor.instances.values():
            if inst.iid in self.ejected:
                continue
            if inst.role is Role.PREFILL and not inst.decode:
                self.health.end_probation(inst.iid)
            if not self.monitor.decode_profile_eligible(inst.iid):
                self.health.pause_for_prefill(inst.iid)
                continue
            observed = self.monitor.current_token_interval(inst.iid) or self.monitor.stalled_gap(
                inst.iid
            )
            profile = self.profiles.get(inst.iid)
            if profile is None:
                continue
            requests, tokens = self.monitor.decoding(inst.iid)
            expected = profile.token_interval(tokens, requests)
            if observed > 0.0 and expected > 0.0:
                self.health.note(inst.iid, observed / expected)
        for verdict, iid in self.health.tick(self.ejected):
            if verdict == "evict" and self.role_covered_without(iid) and self.eject(iid, "drift"):
                self.health.evicted(iid)
                log.warning(
                    "ejected %s after sustained drift",
                    iid,
                )
            elif verdict == "evict":
                log.warning(
                    "health: %s drifts past the band but alone serves its role; "
                    "probation stands, eviction refused",
                    iid,
                )


def _cached_on(iid: str, request: Request, residents: Iterable[Request]) -> bool:
    return request.cached_tokens.get(iid, 0) > 0 or any(
        r.cached_tokens.get(iid, 0) > 0 for r in residents
    )
