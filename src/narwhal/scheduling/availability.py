"""Engine failure streaks, ejections, placement holds and readmission."""

from __future__ import annotations

import logging
import math
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..types import (
    FAILURE_CLASSES,
    LEG_CLASSES,
    LEG_CONNECTION,
    LEG_INFERENCE_STATUS,
    LEG_KV_HANDOFF,
    LEG_OVERLOAD,
    LEG_STREAM,
    LEG_TIMEOUT,
    LIVENESS,
    Instance,
    Role,
)
from .monitor import InstanceMonitor

log = logging.getLogger("narwhal.scheduler")


_VERDICT_BY_CLASS = {
    LEG_CONNECTION: "eject",
    LEG_TIMEOUT: "verify_health",
    LEG_OVERLOAD: "verify_health",
    LEG_INFERENCE_STATUS: "verify_inference",
    LEG_KV_HANDOFF: "verify_inference",
    LEG_STREAM: "verify_inference",
}

_EVIDENCE_CLASSES: dict[str, tuple[str, ...]] = {
    "transport": (LEG_CONNECTION, LEG_INFERENCE_STATUS),
    "health": (LEG_CONNECTION, LEG_TIMEOUT, LEG_OVERLOAD, LIVENESS),
    "prefill": (LEG_CONNECTION, LEG_INFERENCE_STATUS, LEG_KV_HANDOFF),
    "decode": (LEG_CONNECTION, LEG_INFERENCE_STATUS, LEG_STREAM),
    "verification": (LEG_CONNECTION, LEG_INFERENCE_STATUS, LEG_KV_HANDOFF, LEG_STREAM),
}
_RECOVERY_EVIDENCE = ("health", "verification")

EJECTION_CAUSES = (
    LEG_CONNECTION,
    LIVENESS,
    "health_probe",
    "inference_probe",
    "drift",
    "process_identity",
    "profile_generation",
    "role_switch",
)
LOST_CAUSES = frozenset({LEG_CONNECTION, LIVENESS, "health_probe", "inference_probe"})
READMISSION_EVIDENCE = (*_RECOVERY_EVIDENCE, "lifecycle")

HOLD_TIMED = "timed"
HOLD_INFERENCE = "inference"
HOLD_KINDS = (HOLD_TIMED, HOLD_INFERENCE)
HOLD_ROLE_SWITCH = "role_switch"


@dataclass
class SwitchWait:
    """Role switch that waits until the router has the resources to send it."""

    role: Role
    since: float
    error: str


def hold_kind(until: float) -> str:
    """Kind of a hold: timed, or lasting until inference verification."""
    return HOLD_INFERENCE if math.isinf(until) else HOLD_TIMED


class EngineAvailability:
    """Record of the engines excluded from placement and of the failures that excluded them."""

    def __init__(
        self,
        monitor: InstanceMonitor,
        clock: Callable[[], float],
        *,
        eject_after: int,
        on_change: Callable[[], None],
        on_eject: Callable[[str], None],
        pinned: frozenset[str] = frozenset(),
        on_event: Callable[[dict], None] | None = None,
    ) -> None:
        self.monitor = monitor
        self.pinned = pinned
        # Build of each engine while the router accepts two engine builds, else None.
        self.builds: dict[str, str] | None = None
        self._clock = clock
        self.eject_after = eject_after
        self.refresh_floor_state = on_change
        self.on_eject = on_eject
        self.ejected: dict[str, float] = {}
        self._lost: set[str] = set()
        self.draining: set[str] = set()
        self.switching: set[str] = set()
        self.switch_waits: dict[str, SwitchWait] = {}
        self.unattested: set[str] = set()
        self.roles_bound = False
        self.failures: dict[str, Counter[str]] = {klass: Counter() for klass in LEG_CLASSES}
        self.liveness_misses: dict[str, int] = {}
        self._last_sweep = 0.0
        self.quarantined: dict[str, float] = {}
        self.verifying: set[tuple[str, str]] = set()
        self.inference_suspects: set[str] = set()
        self.on_event = on_event
        self.hold_since: dict[str, float] = {}
        self.ejections: Counter[tuple[str, str]] = Counter()
        self.hold_starts: Counter[tuple[str, str]] = Counter()
        self.hold_ends: Counter[tuple[str, str, str]] = Counter()
        self.readmissions: Counter[tuple[str, str]] = Counter()

    def _event(self, event: str, **fields: Any) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event({"event": event, "at": self._clock(), **fields})
        except Exception:
            log.exception("availability journal event write failed")

    def _start_hold(self, iid: str, until: float, now: float) -> None:
        kind = hold_kind(until)
        self.hold_since[iid] = now
        self.hold_starts[(iid, kind)] += 1
        self._event(
            "engine_hold_started",
            iid=iid,
            kind=kind,
            duration_s=None if kind == HOLD_INFERENCE else until - now,
        )

    def _end_hold(self, iid: str, cause: str) -> bool:
        until = self.quarantined.pop(iid, None)
        if until is None:
            return False
        kind = hold_kind(until)
        since = self.hold_since.pop(iid, None)
        self.hold_ends[(iid, kind, cause)] += 1
        self._event(
            "engine_hold_ended",
            iid=iid,
            kind=kind,
            cause=cause,
            held_s=None if since is None else max(0.0, self._clock() - since),
        )
        return True

    def release_hold(self, iid: str, cause: str) -> bool:
        """End the hold on an engine."""
        released = self._end_hold(iid, cause)
        if released:
            self.refresh_floor_state()
        return released

    def forget(self, iid: str) -> None:
        """Drop all availability state of an engine that left the fleet."""
        self.ejected.pop(iid, None)
        self.draining.discard(iid)
        self.switching.discard(iid)
        self.switch_waits.pop(iid, None)
        self.unattested.discard(iid)
        for counter in self.failures.values():
            counter.pop(iid, None)
        self.liveness_misses.pop(iid, None)
        self.quarantined.pop(iid, None)
        self.hold_since.pop(iid, None)
        self.verifying.difference_update([key for key in self.verifying if key[0] == iid])
        self.inference_suspects.discard(iid)
        for counts in (self.ejections, self.hold_starts, self.hold_ends, self.readmissions):
            for key in [key for key in counts if key[0] == iid]:
                del counts[key]
        self.refresh_floor_state()

    def record_failure(self, iid: str, klass: str = LEG_CONNECTION) -> str | None:
        """Count a failed leg against an engine and return the verdict at the failure limit."""
        if klass not in _VERDICT_BY_CLASS:
            raise ValueError(f"unknown breaker class {klass!r}")
        if iid not in self.monitor.instances:
            return None
        counter = self.failures[klass]
        counter[iid] += 1
        if iid in self.ejected or counter[iid] < self.eject_after:
            return None
        verdict = _VERDICT_BY_CLASS[klass]
        if verdict == "eject":
            return "eject" if self.eject(iid, klass) else None
        return verdict

    def quarantine(self, iid: str, seconds: float) -> bool:
        """Hold an engine out of placement for a time, or until inference verification."""
        if seconds <= 0 or iid in self.ejected:
            return False
        inst = self.monitor.instances.get(iid)
        if inst is None:
            return False
        now = self._clock()
        self._sweep_quarantine(now)
        if not self.role_covered_without(iid):
            return False
        previous = self.quarantined.get(iid)
        until = max(previous or 0.0, now + seconds)
        if previous is not None and hold_kind(previous) != hold_kind(until):
            self._end_hold(iid, "superseded")
            previous = None
        self.quarantined[iid] = until
        if previous is None:
            self._start_hold(iid, until, now)
        if math.isinf(seconds):
            log.info("quarantined %s until inference verification", iid)
        else:
            log.info("quarantined %s for %.1fs after an engine fault", iid, seconds)
        self.refresh_floor_state()
        return True

    def _sweep_quarantine(self, now: float) -> None:
        for iid in [k for k, until in self.quarantined.items() if until <= now]:
            self._end_hold(iid, "expired")

    def quarantine_list(self) -> list[str]:
        """Engines on hold."""
        self._sweep_quarantine(self._clock())
        return sorted(self.quarantined)

    def live_instances(
        self,
        role: Role | None = None,
        *,
        exclude: set[str] | frozenset[str] = frozenset(),
        switching: bool = False,
    ) -> list[Instance]:
        """Engines available for placement."""
        now = self._clock()
        self._sweep_quarantine(now)
        return [
            inst
            for inst in self.monitor.instances.values()
            if (role is None or inst.role is role)
            and inst.iid not in exclude
            and inst.iid not in self.ejected
            and inst.iid not in self.draining
            and (
                inst.iid not in self.switching
                or (switching and not inst.prefill and not inst.decode)
            )
            and inst.iid not in self.unattested
            and inst.iid not in self.quarantined
        ]

    @property
    def lost(self) -> set[str]:
        """Unresponsive engines."""
        return self._lost & self.ejected.keys()

    def eject(self, iid: str, cause: str) -> bool:
        """Eject an engine from placement."""
        if iid in self.ejected or iid not in self.monitor.instances:
            return False
        self.ejected[iid] = self._clock()
        self.unattested.discard(iid)
        self.ejections[(iid, cause)] += 1
        if cause in LOST_CAUSES:
            self._lost.add(iid)
        else:
            self._lost.discard(iid)
        self._event("engine_ejected", iid=iid, cause=cause)
        if self.on_eject is not None:
            self.on_eject(iid)
        self._end_hold(iid, "ejected")
        self._release_uncovered_holds()
        self.refresh_floor_state()
        return True

    def hold_unattested(self, iid: str) -> bool:
        """Exclude an engine from placement until it attests again."""
        if iid not in self.monitor.instances or iid in self.ejected or iid in self.unattested:
            return False
        self.unattested.add(iid)
        self._end_hold(iid, "unattested")
        self._release_uncovered_holds()
        self.refresh_floor_state()
        return True

    def attested_again(self, iid: str) -> None:
        """Return an attested engine to placement."""
        if iid in self.unattested:
            self.unattested.discard(iid)
            self.refresh_floor_state()

    def wait_for_switch(self, iid: str, role: Role, error: str) -> SwitchWait:
        """Record a role switch of an engine that waits for the router's own resources."""
        wait = self.switch_waits.get(iid)
        since = wait.since if wait is not None and wait.role is role else self._clock()
        self.switch_waits[iid] = SwitchWait(role, since, error)
        return self.switch_waits[iid]

    def drain(self, iid: str) -> None:
        """Exclude an engine from new placements while it drains."""
        if iid not in self.monitor.instances:
            raise KeyError(iid)
        self.draining.add(iid)
        self.unattested.discard(iid)
        self._end_hold(iid, "drained")
        self._release_uncovered_holds()
        self.refresh_floor_state()

    def _release_uncovered_holds(self) -> None:
        for iid in list(self.quarantined):
            if iid in self.quarantined and not self.role_covered_without(iid):
                self._end_hold(iid, "uncovered")
                log.warning("released hold on %s: no other live engine places its roles", iid)

    def finish_drain(self, iid: str) -> None:
        """End the drain of an engine and readmit it."""
        if iid not in self.monitor.instances:
            raise KeyError(iid)
        self.draining.discard(iid)
        self.record_answer(iid, "verification", via="lifecycle")

    def role_pool(self, role: Role, instances: list[Instance]) -> list[Instance]:
        """Engines that can take a role: its own, or any unpinned engine before roles are bound."""
        matching = [i for i in instances if i.role is role]
        if matching or self.roles_bound:
            return matching
        return [i for i in instances if i.iid not in self.pinned]

    def role_covered_without(self, iid: str) -> bool:
        """Whether other live engines can serve the roles of an engine."""
        inst = self.monitor.instances.get(iid)
        if inst is None:
            return True
        others = self.live_instances(exclude={iid})
        builds = self.builds
        if builds is not None:
            # Placement takes prefill engines only from a build with a live decode engine.
            decoding = {builds.get(other.iid) for other in others if other.role is Role.DECODE}
            served = [other for other in others if builds.get(other.iid) in decoding]
            return bool(self.role_pool(Role.PREFILL, served))
        return all(
            self.role_pool(role, others)
            for role in Role
            if inst.role is role or iid not in self.pinned
        )

    def record_answer(self, iid: str, evidence: str, *, via: str | None = None) -> None:
        """Clear the failure streaks that an answer disproves, and readmit a recovered engine."""
        try:
            classes = _EVIDENCE_CLASSES[evidence]
        except KeyError:
            raise ValueError(f"unknown breaker evidence {evidence!r}") from None
        if iid not in self.monitor.instances:
            return
        for klass in classes:
            if klass == LIVENESS:
                self.liveness_misses.pop(iid, None)
            else:
                self.failures[klass].pop(iid, None)
        if evidence in _RECOVERY_EVIDENCE:
            if evidence == "verification":
                self.inference_suspects.discard(iid)
            if iid not in self.inference_suspects:
                label = via or evidence
                if self.ejected.pop(iid, None) is not None:
                    self.readmissions[(iid, label)] += 1
                    self._event("engine_readmitted", iid=iid, evidence=label)
                self._end_hold(iid, label)
        self.refresh_floor_state()

    def breaker_snapshot(self) -> dict[str, Any]:
        """Failure streaks and counts of ejections, holds and readmissions."""
        streaks = {
            iid: {
                klass: (
                    self.liveness_misses.get(iid, 0)
                    if klass == LIVENESS
                    else self.failures[klass].get(iid, 0)
                )
                for klass in FAILURE_CLASSES
            }
            for iid in sorted(self.monitor.instances)
        }
        return {
            "failures": streaks,
            "verifying": [{"iid": iid, "kind": kind} for iid, kind in sorted(self.verifying)],
            "ejections": [
                {"iid": iid, "cause": cause, "count": count}
                for (iid, cause), count in sorted(self.ejections.items())
            ],
            "hold_starts": [
                {"iid": iid, "kind": kind, "count": count}
                for (iid, kind), count in sorted(self.hold_starts.items())
            ],
            "hold_ends": [
                {"iid": iid, "kind": kind, "cause": cause, "count": count}
                for (iid, kind, cause), count in sorted(self.hold_ends.items())
            ],
            "readmissions": [
                {"iid": iid, "evidence": evidence, "count": count}
                for (iid, evidence), count in sorted(self.readmissions.items())
            ],
        }

    def holds_snapshot(self) -> dict[str, list[dict[str, Any]]]:
        """Engines on hold by kind, with the time held and the time remaining."""
        now = self._clock()
        self._sweep_quarantine(now)
        out: dict[str, list[dict[str, Any]]] = {kind: [] for kind in HOLD_KINDS}
        for iid, until in sorted(self.quarantined.items()):
            since = self.hold_since.get(iid)
            row: dict[str, Any] = {
                "iid": iid,
                "held_s": None if since is None else max(0.0, now - since),
            }
            if hold_kind(until) == HOLD_TIMED:
                row["remaining_s"] = max(0.0, until - now)
            out[hold_kind(until)].append(row)
        out[HOLD_ROLE_SWITCH] = [
            {
                "iid": iid,
                "role": wait.role.value,
                "held_s": max(0.0, now - wait.since),
                "error": wait.error,
            }
            for iid, wait in sorted(self.switch_waits.items())
        ]
        return out

    def sweep_due(self, after_s: float) -> bool:
        """Whether the liveness sweep interval has passed since the last sweep."""
        now = self._clock()
        if now - self._last_sweep < after_s:
            return False
        self._last_sweep = now
        return True

    def probe_due(self, after_s: float) -> list[str]:
        """Ejected engines due for a readmission probe."""
        now = self._clock()
        due = [
            iid
            for iid, at in self.ejected.items()
            if iid not in self.draining and now - at >= after_s
        ]
        for iid in due:
            self.ejected[iid] = now
        return due
