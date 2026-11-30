"""Hold engines out of placement across drains, restarts and readmission."""

from __future__ import annotations

import asyncio
import math
import time
import uuid
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from ...contracts import LIFECYCLE, versioned
from .records import DrainRecord, LifecycleError, MembershipCounts, ValidationOutcome

if TYPE_CHECKING:
    from ...serving.router.routing import NarwhalRouter


# The waits before each automatic recovery of an engine that failed its recovery validation,
# counted from its first failure. The last wait repeats while the engine stays held.
RECOVERY_RETRY_S = (5.0, 10.0, 20.0, 40.0, 60.0)
# The longest reason `held_out` gives for one engine.
HELD_REASON_MAX = 300


@dataclass
class RecoveryRetry:
    """When an engine held out by a failed automatic recovery is validated again."""

    attempts: int
    due_at: float


class LifecycleManager:
    """Hold engines out of placement across external restart operations."""

    def __init__(self, router: NarwhalRouter) -> None:
        self.router = router
        self.records: dict[str, DrainRecord] = {}
        self.wave_id = ""
        self.events: list[dict[str, Any]] = []
        self.lock = asyncio.Lock()
        self._wave_stop_ready_emitted = False
        self.process_starts: dict[str, float] = {}
        self.identities_ready = router.cfg.engine_contract is None
        self.membership_counts = MembershipCounts()
        # Engines a failed automatic recovery holds out, by when the router tries again. A
        # takeover starts each engine's schedule from the first wait.
        self.retries: dict[str, RecoveryRetry] = {}
        # Blocked engines whose last validation, under the process the router had accepted,
        # failed only the KV transfers with their peers. A peer that dropped the engine's
        # transfer agent, as after a freeze longer than the transport's timeout, keeps failing
        # them until a new engine process registers a new agent. A takeover finds them again.
        self.relaunch: set[str] = set()

    def begin(
        self, engines: list[str], *, wave: bool, deadline_s: float, restart: bool = True
    ) -> bool:
        """Start a drain, retry identity capture, or extend holds to a whole wave.

        With `restart` false, the drain holds one running engine out of placement, and its
        readmission accepts the same process.
        """
        ids = list(dict.fromkeys(engines))
        if self.router.cfg.engine_restart_policy == "whole_wave" and not wave:
            raise LifecycleError("engine_restart_policy requires a whole-wave drain")
        configured = set(self.router.membership.ids)
        unknown = sorted(set(ids) - configured)
        if unknown:
            raise LifecycleError(f"unknown engine(s): {', '.join(unknown)}")
        if not math.isfinite(deadline_s) or deadline_s <= 0:
            raise LifecycleError("deadline_s must be positive")
        if wave:
            if set(ids) != configured:
                raise LifecycleError("a whole-wave drain must name every configured engine")
        elif len(ids) != 1:
            raise LifecycleError("a non-wave drain must name exactly one engine")
        if wave and not restart:
            raise LifecycleError("a whole-wave drain restarts its engines; restart must be true")

        held = {iid for iid, rec in self.records.items() if rec.state != "active"}
        if held:
            promote = wave and not self.wave_id and not self.router.scheduler.live_instances()
            if not promote:
                same_wave_shape = wave == bool(self.wave_id)
                missing_identity = any(self.records[iid].old_process_start is None for iid in held)
                if set(ids) == held and same_wave_shape and missing_identity:
                    return False
                raise LifecycleError(
                    f"lifecycle action already active for {', '.join(sorted(held))}"
                )
        if not wave and not self.router.scheduler.live_instances(exclude=set(ids)):
            raise LifecycleError("the last schedulable engine requires a whole-wave drain")

        now = time.time()
        wave_id = f"wave-{uuid.uuid4().hex[:12]}" if wave else ""
        for iid in ids:
            # A managed engine may have restarted while its peers failed; its
            # pre-restart identity stays.
            old_start = (
                self.records[iid].old_process_start
                if iid in held and self.records[iid].restart_required and restart
                else None
            )
            self.router.scheduler.drain(iid)
            self._end_leave(iid)
            # An operator's drain takes the engine from automatic recovery.
            self.retries.pop(iid, None)
            self.relaunch.discard(iid)
            self.records[iid] = DrainRecord(
                iid=iid,
                state="draining",
                requested_at=now,
                deadline_at=now + deadline_s,
                restart_required=restart,
                old_process_start=old_start,
                wave_id=wave_id,
            )
            self._emit("drain_started", iid=iid, wave_id=wave_id)
        if wave:
            self.wave_id = wave_id
            self.router.lifecycle_blocked = f"whole-wave drain {wave_id}"
            self._wave_stop_ready_emitted = False
            self._emit("wave_started", engines=sorted(ids), wave_id=wave_id)
        self.refresh()
        return True

    def _end_leave(self, iid: str) -> None:
        """End the engine's leave, if any, without removing it, and count the cancellation."""
        record = self.records.get(iid)
        if record is not None and record.leaving:
            record.leaving = False
            self.membership_counts.leaves["cancelled"] += 1

    def forget(self, iid: str) -> None:
        """Drop the record and process identity of an engine that left the fleet."""
        self.records.pop(iid, None)
        self.process_starts.pop(iid, None)
        self.retries.pop(iid, None)
        self.relaunch.discard(iid)

    def held_out(self) -> dict[str, str]:
        """Return each member engine the router keeps out of placement, with why.

        The engines are ejected or held by a drain, a restart or a recovery. The fleet controller
        reports them.
        """
        held = {}
        for iid in self.router.membership.ids:
            record = self.records.get(iid)
            if record is not None and record.state != "active":
                reason = record.state + (f": {record.error}" if record.error else "")
            elif iid in self.router.scheduler.ejected:
                reason = "ejected"
            else:
                continue
            held[iid] = reason[:HELD_REASON_MAX]
        return held

    def recovery_held(self, iid: str) -> bool:
        """Return whether a failed automatic recovery holds the ejected engine `iid` out.

        That holds when its record is blocked, outside a whole wave, with no restart asked for.
        """
        record = self.records.get(iid)
        return (
            record is not None
            and record.state == "blocked"
            and not record.restart_required
            and not record.wave_id
            and iid in self.router.scheduler.ejected
        )

    def retry_later(self, iid: str) -> float:
        """Schedule the next automatic recovery of `iid` unless it has one.

        The engine is held out by a failed recovery. Return the seconds until the recovery is due.
        """
        now = self.router._clock()
        retry = self.retries.setdefault(iid, RecoveryRetry(0, now + RECOVERY_RETRY_S[0]))
        return max(0.0, retry.due_at - now)

    def due_retries(self) -> list[str]:
        """Return the engines held out by a failed recovery whose next try is due.

        Each engine has its following try scheduled. An engine that is not held loses its schedule.
        """
        now = self.router._clock()
        for iid in list(self.retries):
            if not self.recovery_held(iid):
                del self.retries[iid]
        due = []
        for iid in sorted(self.records):
            if not self.recovery_held(iid):
                continue
            if iid not in self.retries:
                # Held by a recovery an earlier holder of the lease ran.
                self.retry_later(iid)
            retry = self.retries[iid]
            if retry.due_at > now:
                continue
            retry.attempts += 1
            retry.due_at = now + RECOVERY_RETRY_S[min(retry.attempts, len(RECOVERY_RETRY_S) - 1)]
            due.append(iid)
        return due

    def record_old_identity(self, iid: str, process_start: float | None, error: str = "") -> None:
        """Bind a drain to the process the supervisor is allowed to stop."""
        record = self.records[iid]
        if process_start is None:
            record.state = "blocked"
            record.error = error or "engine process identity could not be recorded"
            self._emit("drain_blocked", iid=iid, error=record.error, wave_id=record.wave_id)
            return
        record.old_process_start = process_start
        record.error = ""
        if record.state == "blocked":
            record.state = "draining"
        self._emit(
            "process_recorded",
            iid=iid,
            process_start=process_start,
            wave_id=record.wave_id,
        )
        self.refresh()

    def bind_drain_identities(
        self, capture: list[str], starts: dict[str, float], failures: dict[str, str]
    ) -> dict[str, str]:
        """Bind each captured drain identity and return the unresolved capture failures."""
        remaining = dict(failures)
        for iid in capture:
            start = starts.get(iid)
            # A stopped, ejected engine keeps the last process identity the router verified.
            if start is None and iid in self.router.scheduler.ejected:
                start = self.process_starts.get(iid)
                if start is not None:
                    remaining.pop(iid, None)
            self.record_old_identity(iid, start, remaining.get(iid, ""))
        return remaining

    def start_recovery_validation(self, engines: list[str], *, wave: bool = False) -> bool:
        """Hold ejected engines while the full recovery gate runs."""
        if self.router.cfg.engine_restart_policy == "whole_wave":
            self.require_restart_wave("engine recovery requires a managed whole-wave restart")
            return False
        # A failed automatic recovery holds no other engine, and an individual recovery tries
        # the engine it held again.
        held = {
            name
            for name, rec in self.records.items()
            if rec.state != "active"
            and not (
                rec.state == "blocked"
                and not rec.restart_required
                and not rec.wave_id
                and (name not in engines or not wave)
            )
        }
        configured = set(self.router.membership.ids)
        if wave and set(engines) != configured:
            raise LifecycleError("whole-wave recovery must name every configured engine")
        if not wave and len(engines) != 1:
            raise LifecycleError("individual recovery must name exactly one engine")
        if held or not set(engines).issubset(self.router.scheduler.ejected):
            return False
        now = time.time()
        wave_id = f"wave-{uuid.uuid4().hex[:12]}" if wave else ""
        for iid in engines:
            self.router.scheduler.drain(iid)
            self._end_leave(iid)
            self.records[iid] = DrainRecord(
                iid=iid,
                state="validating",
                requested_at=now,
                deadline_at=now,
                restart_required=False,
                wave_id=wave_id,
            )
            self._emit("recovery_validation_started", iid=iid, wave_id=wave_id)
        if wave:
            self.wave_id = wave_id
            self.router.lifecycle_blocked = f"whole-wave recovery {wave_id}"
            self._wave_stop_ready_emitted = False
        return True

    def require_restart_wave(self, reason: str, *, reset: bool = False) -> None:
        """Hold the fleet until an operator captures identities and restarts it."""
        if self.wave_id and not reset:
            return
        now = time.time()
        self.wave_id = f"wave-{uuid.uuid4().hex[:12]}"
        for iid in self.router.membership.ids:
            self.router.scheduler.drain(iid)
            self._end_leave(iid)
            self.records[iid] = DrainRecord(
                iid=iid,
                state="blocked",
                requested_at=now,
                deadline_at=now,
                wave_id=self.wave_id,
                error=reason,
            )
        self.router.lifecycle_blocked = f"whole-wave restart required: {reason}"
        self._wave_stop_ready_emitted = False
        self._emit("restart_required", wave_id=self.wave_id, reason=reason)

    def mark_validating(self, engines: list[str]) -> None:
        """Move drained engines into the pre-readmission validation phase."""
        self.refresh()
        for iid in engines:
            record = self.records.get(iid)
            if record is None or record.state not in {"drained", "blocked"}:
                state = record.state if record is not None else "active"
                raise LifecycleError(f"{iid} is {state}, expected drained")
            if record.restart_required and record.old_process_start is None:
                raise LifecycleError(f"{iid} has no recorded pre-restart process identity")
        for iid in engines:
            record = self.records[iid]
            record.state = "validating"
            # Readmitting a leaving engine cancels its leave.
            self._end_leave(iid)
            record.error = ""
            record.checks = []
            self.relaunch.discard(iid)
            self._emit("validation_started", iid=iid, wave_id=record.wave_id)

    def validation_failed(self, outcome: ValidationOutcome) -> None:
        """Keep every candidate held out when any validation gate fails."""
        for iid, record in self.records.items():
            if record.state != "validating":
                continue
            record.state = "blocked"
            record.checks = list(outcome.checks.get(iid, []))
            failures = outcome.failures.get(iid, [])
            record.error = "; ".join(failures) or "another engine in the wave failed validation"
            if not record.restart_required and outcome.fabric_only(iid):
                self.relaunch.add(iid)
            else:
                self.relaunch.discard(iid)
            self._emit(
                "validation_failed",
                iid=iid,
                error=record.error,
                wave_id=record.wave_id,
            )

    def readmitted(self, engines: list[str], outcome: ValidationOutcome) -> None:
        """Return a fully validated set to placement as one mutation."""
        # An engine that left the fleet during validation has nothing to return.
        engines = [iid for iid in engines if iid in self.records and iid in self.router.membership]
        for iid in engines:
            record = self.records[iid]
            record.state = "active"
            self.retries.pop(iid, None)
            self.relaunch.discard(iid)
            # Readmission returns a leaving engine to service and ends its leave.
            self._end_leave(iid)
            record.new_process_start = outcome.starts[iid]
            self.process_starts[iid] = outcome.starts[iid]
            record.checks = list(outcome.checks.get(iid, []))
            record.error = ""
        for iid in engines:
            self.router.scheduler.finish_drain(iid)
            self._emit(
                "readmitted",
                iid=iid,
                process_start=outcome.starts[iid],
                wave_id=self.records[iid].wave_id,
            )
        if self.wave_id and all(
            rec.state == "active" for rec in self.records.values() if rec.wave_id == self.wave_id
        ):
            completed = self.wave_id
            self.wave_id = ""
            self.router.lifecycle_blocked = ""
            self._emit("wave_readmitted", engines=sorted(engines), wave_id=completed)
            for record in self.records.values():
                if record.wave_id == completed:
                    record.wave_id = ""
        self.router.scheduler.refresh_floor_state()

    def refresh(self) -> None:
        """Set drain completion and deadline states from resident work."""
        now = time.time()
        for iid, record in self.records.items():
            if record.state not in {"draining", "deadline_exceeded"}:
                continue
            instance = self.router.monitor.instances[iid]
            resident = len(instance.prefill) + len(instance.decode)
            if resident == 0 and record.old_process_start is not None:
                record.state = "drained"
                self._emit("drain_complete", iid=iid, wave_id=record.wave_id)
            elif now > record.deadline_at and record.state != "deadline_exceeded":
                record.state = "deadline_exceeded"
                record.error = f"{resident} resident request(s) remain after the drain deadline"
                self._emit(
                    "drain_deadline_exceeded",
                    iid=iid,
                    resident=resident,
                    wave_id=record.wave_id,
                )

        if self.wave_id and not self._wave_stop_ready_emitted:
            members = [rec for rec in self.records.values() if rec.wave_id == self.wave_id]
            if members and all(rec.state == "drained" for rec in members):
                self._wave_stop_ready_emitted = True
                self._emit(
                    "wave_ready_to_stop",
                    engines=sorted(rec.iid for rec in members),
                    wave_id=self.wave_id,
                )

    def document(self, *, error: str = "") -> dict[str, Any]:
        """Return the versioned lifecycle document for operators."""
        return versioned(LIFECYCLE, {**self.view(), "error": error})

    def view(self) -> dict[str, Any]:
        """Return computed lifecycle state without its contract envelope."""
        from ..standby import controls_fleet, ready

        self.refresh()
        wave_members = [rec for rec in self.records.values() if rec.wave_id == self.wave_id]
        wave_ready = bool(wave_members) and all(rec.state == "drained" for rec in wave_members)
        eligible = {instance.iid for instance in self.router.scheduler.live_instances()}
        engines: dict[str, dict[str, Any]] = {}
        for iid, instance in sorted(self.router.monitor.instances.items()):
            record = self.records.get(iid)
            prefill = len(instance.prefill)
            decode = len(instance.decode)
            state = record.state if record is not None else "active"
            pending = self.router.monitor.pending_handoffs(iid)
            # A decode leg still pulling KV from the engine keeps it running.
            ready_to_stop = bool(
                record is not None
                and record.old_process_start is not None
                and state == "drained"
                and (not record.wave_id or wave_ready)
                and not pending
            )
            engines[iid] = {
                "state": state,
                "draining": iid in self.router.scheduler.draining,
                "accepts_new": iid in eligible,
                "ready_to_stop": ready_to_stop,
                "resident": {"prefill": prefill, "decode": decode},
                "pending_handoffs": pending,
                "deadline_at": record.deadline_at if record is not None else None,
                "restart_required": record.restart_required if record is not None else False,
                "leaving": record.leaving if record is not None else False,
                "wave_id": record.wave_id if record is not None else "",
                "old_process_start": record.old_process_start if record is not None else None,
                "new_process_start": record.new_process_start if record is not None else None,
                "checks": list(record.checks) if record is not None else [],
                "error": record.error if record is not None else "",
                "relaunch": (
                    iid in self.relaunch
                    and record is not None
                    and record.state == "blocked"
                    and not record.restart_required
                ),
            }
        return {
            "router": {
                "controls_fleet": controls_fleet(self.router),
                "ready": ready(self.router),
                "fleet_sha256": self.router.cfg.source_sha256,
            },
            "wave": {
                "id": self.wave_id,
                "active": bool(self.wave_id),
                "ready_to_stop": wave_ready,
            },
            "engines": engines,
            "events": list(self.events),
            "engine_restart_policy": self.router.cfg.engine_restart_policy,
            "process_starts": dict(self.process_starts),
        }

    def handoff(self) -> dict[str, Any]:
        """Return durable lifecycle state for resume and warm standby."""
        self.refresh()
        return {
            "wave_id": self.wave_id,
            # `leaving` is written only when set, so an older release reads other records.
            "records": [
                {key: value for key, value in asdict(record).items() if key != "leaving" or value}
                for _, record in sorted(self.records.items())
            ],
            "events": list(self.events),
            "engine_restart_policy": self.router.cfg.engine_restart_policy,
            "process_starts": dict(self.process_starts),
        }

    def restore(self, payload: Any) -> None:
        """Restore conservative hold-outs from a handoff document."""
        if not isinstance(payload, dict):
            raise LifecycleError("handoff lifecycle state must be an object")
        policy = payload.get("engine_restart_policy")
        if policy != self.router.cfg.engine_restart_policy:
            raise LifecycleError("handoff engine restart policy does not match this fleet")
        starts = payload.get("process_starts")
        if not isinstance(starts, dict) or any(
            iid not in self.router.membership
            or isinstance(start, bool)
            or not isinstance(start, int | float)
            or not math.isfinite(start)
            or start <= 0
            for iid, start in starts.items()
        ):
            raise LifecycleError(
                "handoff process_starts must map configured engines to positive times"
            )
        records = payload.get("records")
        if not isinstance(records, list):
            raise LifecycleError("handoff lifecycle records must be a list")
        restored: dict[str, DrainRecord] = {}
        configured = set(self.router.membership.ids)
        for raw in records:
            if not isinstance(raw, dict):
                raise LifecycleError("handoff lifecycle record must be an object")
            if raw.get("iid") not in configured:
                raise LifecycleError(f"handoff lifecycle names unknown engine {raw.get('iid')!r}")
            try:
                record = DrainRecord(**raw)
            except (TypeError, ValueError) as exc:
                raise LifecycleError(f"invalid lifecycle record: {exc}") from exc
            if record.state not in {
                "active",
                "draining",
                "drained",
                "deadline_exceeded",
                "validating",
                "blocked",
            }:
                raise LifecycleError(f"invalid lifecycle state {record.state!r}")
            for name in ("requested_at", "deadline_at"):
                value = getattr(record, name)
                if (
                    not isinstance(value, int | float)
                    or isinstance(value, bool)
                    or not math.isfinite(value)
                ):
                    raise LifecycleError(f"lifecycle {name} must be a number")
            for name in ("old_process_start", "new_process_start"):
                value = getattr(record, name)
                if value is not None and (
                    not isinstance(value, int | float)
                    or isinstance(value, bool)
                    or not math.isfinite(value)
                ):
                    raise LifecycleError(f"lifecycle {name} must be a number or null")
            if not isinstance(record.wave_id, str) or not isinstance(record.error, str):
                raise LifecycleError("lifecycle wave_id and error must be strings")
            if not isinstance(record.restart_required, bool):
                raise LifecycleError("lifecycle restart_required must be a boolean")
            if not isinstance(record.leaving, bool):
                raise LifecycleError("lifecycle leaving must be a boolean")
            if not isinstance(record.checks, list) or not all(
                isinstance(check, str) for check in record.checks
            ):
                raise LifecycleError("lifecycle checks must be a string list")
            if record.state == "validating":
                record.state = "blocked"
                record.error = "readmission validation was interrupted by router replacement"
            restored[record.iid] = record
        wave_id = payload.get("wave_id")
        if wave_id is not None and not isinstance(wave_id, str):
            raise LifecycleError("handoff lifecycle wave_id must be a string")
        restored_wave_id = wave_id or ""
        record_waves = {record.wave_id for record in restored.values() if record.wave_id}
        if restored_wave_id:
            members = {
                iid for iid, record in restored.items() if record.wave_id == restored_wave_id
            }
            if members != configured or record_waves != {restored_wave_id}:
                raise LifecycleError("whole-wave handoff must hold every configured engine")
        elif record_waves:
            raise LifecycleError("lifecycle record has a wave_id without an active wave")
        self.records = restored
        self.process_starts = dict(starts)
        self.identities_ready = self.router.cfg.engine_contract is None
        self.router.scheduler.draining.clear()
        for iid, record in restored.items():
            if record.state != "active":
                self.router.scheduler.drain(iid)
        self.wave_id = restored_wave_id
        self.router.lifecycle_blocked = f"whole-wave drain {self.wave_id}" if self.wave_id else ""
        events = payload.get("events")
        self.events = (
            [dict(event) for event in events[-200:] if isinstance(event, dict)]
            if isinstance(events, list)
            else []
        )
        self.refresh()

    def _emit(self, action: str, **fields: Any) -> None:
        event = {"event": "engine_lifecycle", "action": action, "at": time.time(), **fields}
        self.events.append(event)
        del self.events[:-200]
        self.router.journal.write(event)
