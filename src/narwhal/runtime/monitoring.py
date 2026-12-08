"""Monitoring loop of the router: role control, health, readmission, liveness and handoff."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

from ..types import Instance, Role
from . import state as handoff_state
from .lifecycle.identity import allow_profile_recovery, check_process_identities
from .lifecycle.leave import complete_leaves
from .lifecycle.readmission import validate_readmission
from .lifecycle.records import ValidationOutcome
from .release import release_peers
from .standby import controls_fleet
from .transfer_refresh import refresh_consumers

if TYPE_CHECKING:
    from ..serving.router.routing import NarwhalRouter

log = logging.getLogger("narwhal.monitoring_loop")
IDENTITY_EVERY = 10

MONITOR_STAGES = (
    "controller",
    "health",
    "drains",
    "rollover",
    "readmission",
    "transfer_refresh",
    "liveness",
    "residency",
    "handoff",
    "telemetry",
)


@dataclass
class MonitoringStage:
    """Failure counts of one monitoring stage."""

    failures: int = 0
    consecutive: int = 0
    last_class: str | None = None
    last_at: float | None = None


class MonitoringLedger:
    """Failure record of the monitoring stages and the degraded state of the loop."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        on_event: Callable[[dict], None] | None = None,
        on_degraded: Callable[[], None] | None = None,
    ) -> None:
        self._clock = clock
        self._on_event = on_event
        self._on_degraded = on_degraded
        self.stages = {name: MonitoringStage() for name in MONITOR_STAGES}
        self.core_consecutive = 0
        self.core_failures = 0
        self.degraded = ""
        self._streak_first: tuple[str, str] | None = None
        self._pass_failures: list[tuple[str, str]] = []
        self.event_loop_lag_s = 0.0
        self.event_loop_lag_high_water_s = 0.0
        self.event_loop_busy_s = 0.0

    def observe_event_loop_lag(self, lag_s: float) -> None:
        """Record how late a monitoring pass started."""
        self.event_loop_lag_s = max(0.0, lag_s)
        self.event_loop_lag_high_water_s = max(
            self.event_loop_lag_high_water_s, self.event_loop_lag_s
        )

    def observe_event_loop_busy(self, busy_s: float) -> None:
        """Record the CPU time used by the event loop thread."""
        self.event_loop_busy_s = busy_s

    def _event(self, row: dict[str, Any]) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event(row)
        except Exception:
            log.exception("monitoring journal event write failed")

    def ok(self, stage: str) -> None:
        """Clear the consecutive failures of a stage."""
        self.stages[stage].consecutive = 0

    def fail(self, stage: str, exc: BaseException) -> None:
        """Record a failure of a stage and journal it."""
        record = self.stages[stage]
        klass = type(exc).__name__
        record.failures += 1
        record.consecutive += 1
        record.last_class = klass
        record.last_at = self._clock()
        self._pass_failures.append((stage, klass))
        log.exception("monitoring pass: %s stage failed (%s)", stage, klass)
        self._event(
            {
                "event": "monitoring_stage_failure",
                "at": record.last_at,
                "stage": stage,
                "class": klass,
                "consecutive": record.consecutive,
            }
        )

    @contextlib.contextmanager
    def stage(self, name: str) -> Iterator[None]:
        """Run a stage and record whether it passed or failed."""
        try:
            yield
        except Exception as exc:
            self.fail(name, exc)
        else:
            self.ok(name)

    def finish_pass(self, limit: int) -> None:
        """Close a monitoring pass and mark monitoring degraded after a run of failed passes."""
        failed = self._pass_failures
        self._pass_failures = []
        if not failed:
            self.core_consecutive = 0
            self._streak_first = None
            if self.degraded:
                self.degraded = ""
                self._event({"event": "monitoring_recovered", "at": self._clock()})
            return
        if self._streak_first is None:
            self._streak_first = failed[0]
        self.core_consecutive += 1
        self.core_failures += 1
        if not self.degraded and self.core_consecutive >= limit:
            stage, klass = self._streak_first
            self.degraded = f"{klass}:{stage}"
            self._event(
                {
                    "event": "monitoring_degraded",
                    "at": self._clock(),
                    "stage": stage,
                    "class": klass,
                    "core_consecutive": self.core_consecutive,
                }
            )
            if self._on_degraded is not None:
                self._on_degraded()

    def snapshot(self) -> dict[str, Any]:
        """Monitoring health, event loop load and failure counts of each stage."""
        return {
            "degraded": bool(self.degraded),
            "reason": self.degraded or None,
            "core_consecutive": self.core_consecutive,
            "core_failures": self.core_failures,
            "event_loop_lag_s": self.event_loop_lag_s,
            "event_loop_lag_high_water_s": self.event_loop_lag_high_water_s,
            "event_loop_busy_s": self.event_loop_busy_s,
            "stages": {
                name: {
                    "failures": record.failures,
                    "consecutive": record.consecutive,
                    "last_class": record.last_class,
                    "last_at": record.last_at,
                }
                for name, record in self.stages.items()
            },
        }


async def readmit(router: NarwhalRouter, after_s: float) -> list[str]:
    """Probe the engines due for readmission, validate the healthy ones and return those back."""
    if not controls_fleet(router):
        return []
    if router.cfg.engine_restart_policy == "whole_wave" and router.scheduler.ejected:
        async with router.lifecycle.lock:
            if controls_fleet(router):
                router.lifecycle.require_restart_wave("an engine was excluded")
        return []
    for iid in sorted(router.scheduler.inference_suspects):
        if iid in router.scheduler.ejected or iid in router.scheduler.draining:
            continue
        key = (iid, "verify_inference")
        if key not in router.scheduler.verifying and (
            router._clock() - router.verifier.verified_at.get(iid, 0.0) >= after_s
        ):
            router.scheduler.verifying.add(key)
            router.verifier.start(iid, "verify_inference")
    due = router.scheduler.probe_due(after_s)
    if router.cfg.engine_contract is not None:
        due += [iid for iid in router.lifecycle.due_retries() if iid not in due]
    if not due:
        return []
    recovery_wave = router.cfg.engine_contract is not None and not router.scheduler.live_instances()
    if recovery_wave:
        due = router.scheduler.probe_due(0.0)
        due += [iid for iid in router.membership.ids if router.lifecycle.recovery_held(iid)]
        if set(due) != set(router.membership.ids):
            return []
    router.lifecycle.retry_started(due)
    answers = await asyncio.gather(
        *(router.engines.healthy(router.monitor.instances[iid].url) for iid in due),
        return_exceptions=True,
    )
    healthy = [iid for iid, ok in zip(due, answers, strict=True) if ok is True]
    if router.cfg.engine_contract is not None:
        healthy = await attested(router, healthy)
    back: list[str] = []
    if recovery_wave:
        # A retry leaves out the engines that failed, so one broken engine cannot block the rest.
        passed = [iid for iid in healthy if iid not in router.lifecycle.failed_wave]
        fewest = min(2, len(router.membership))
        healthy = next(
            (
                group
                for group in (passed, healthy)
                if len(group) >= fewest and cover_roles(router, group)
            ),
            [],
        )
        if not healthy:
            return []
    groups = [healthy] if recovery_wave else [[iid] for iid in healthy]
    for engines in groups:
        iid = engines[0]
        if not controls_fleet(router):
            break
        if not set(engines).issubset(router.membership.ids):
            continue
        if router.cfg.engine_contract is None:
            if iid in router.scheduler.inference_suspects:
                await router.verifier.verify_inference(iid, router.monitor.instances[iid].url)
                if iid not in router.scheduler.ejected:
                    back.append(iid)
                continue
            if not await allow_profile_recovery(router, iid):
                continue
            router.scheduler.record_answer(iid, "health")
            back.append(iid)
            log.info("readmitted %s: /health answered", iid)
            continue
        async with router.lifecycle.lock:
            if not controls_fleet(router):
                break
            if not router.lifecycle.start_recovery_validation(engines, wave=recovery_wave):
                continue
            try:
                outcome = await validate_readmission(
                    router,
                    engines,
                    wave=recovery_wave,
                    transport=router.lifecycle_transport,
                )
            except Exception as exc:
                log.exception("automatic readmission validation failed for %s", iid)
                outcome = ValidationOutcome()
                outcome.fail(iid, f"validation raised {type(exc).__name__}: {exc}")
            if not controls_fleet(router):
                outcome.fail(iid, "router control was fenced during validation")
            if outcome.passed and set(engines).issubset(outcome.starts):
                router.lifecycle.readmitted(engines, outcome)
                back.extend(engines)
                log.info("readmitted %s: recovery validation passed", ", ".join(engines))
            else:
                router.lifecycle.validation_failed(outcome)
                wait = min(router.lifecycle.retry_later(iid) for iid in engines)
                log.warning(
                    "held %s out: recovery validation failed: %s; trying again in %.0fs",
                    ", ".join(engines),
                    "; ".join(reason for iid in engines for reason in outcome.failures.get(iid, []))
                    or "no reason",
                    wait,
                )
    return back


def cover_roles(router: NarwhalRouter, engines: list[str]) -> bool:
    """Whether the recovering engines can serve both roles, after a role change if necessary."""
    scheduler = router.scheduler
    if not scheduler.availability.roles_bound or len(engines) < 2:
        return True
    instances = [router.monitor.instances[iid] for iid in engines]
    missing = {Role.PREFILL, Role.DECODE} - {inst.role for inst in instances}
    return not missing or scheduler.roles.reassign(missing.pop(), instances)


async def attested(router: NarwhalRouter, engines: list[str]) -> list[str]:
    """Engines whose attestation sidecar answers."""
    urls = {spec.iid: spec.attestation_url for spec in router.membership}
    async with httpx.AsyncClient(
        timeout=router.cfg.health_timeout_s, transport=router.lifecycle_transport
    ) as client:

        async def answers(iid: str) -> bool:
            if not urls.get(iid):
                return True
            try:
                await client.get(urls[iid])
            except httpx.HTTPError:
                return False
            return True

        results = await asyncio.gather(*(answers(iid) for iid in engines))
    return [iid for iid, ok in zip(engines, results, strict=True) if ok]


async def sweep_liveness(router: NarwhalRouter, *, eject: bool = True) -> list[str]:
    """Probe every engine in service and return those ejected for silence or a changed process."""
    misses = router.scheduler.liveness_misses
    live = [
        iid
        for iid in router.membership.ids
        if iid not in router.scheduler.ejected and iid not in router.scheduler.draining
    ]
    if not live:
        return []
    answers = await asyncio.gather(
        *(router.engines.healthy(router.monitor.instances[iid].url) for iid in live),
        return_exceptions=True,
    )
    gone: list[str] = []
    for iid, ok in zip(live, answers, strict=True):
        if not controls_fleet(router):
            return gone
        if (
            iid in router.scheduler.ejected
            or iid in router.scheduler.draining
            or iid not in router.membership
        ):
            continue
        if ok is True:
            if iid in router.scheduler.quarantined and not await allow_profile_recovery(
                router, iid
            ):
                continue
            router.scheduler.record_answer(iid, "health")
            continue
        if ok is None:
            log.info("liveness %s: probe waited out the control pool; sweep skipped", iid)
            continue
        if not eject:
            continue
        misses[iid] = misses.get(iid, 0) + 1
        if misses[iid] < router.cfg.liveness_misses:
            log.info(
                "liveness %s: /health silent (%d of %d)",
                iid,
                misses[iid],
                router.cfg.liveness_misses,
            )
            continue
        if router.scheduler.eject(iid, "liveness"):
            misses.pop(iid, None)
            gone.append(iid)
            log.warning(
                "ejected %s: /health silent on %d consecutive sweeps, no traffic needed",
                iid,
                router.cfg.liveness_misses,
            )
    gone.extend(
        await check_process_identities(
            router, [iid for iid, ok in zip(live, answers, strict=True) if ok is True]
        )
    )
    return list(dict.fromkeys(gone))


def run_controller(
    router: NarwhalRouter,
    *,
    urgent: bool = False,
    scheduled: bool = True,
) -> Instance | None:
    """Run one role control step and return the engine that changed role."""
    router.free_role_donors()
    below_floor = router.scheduler.roles.below_decode_floor()
    out: Instance | None = None
    if below_floor:
        out = router.scheduler.roles.restore_decode_floor()
    if out is not None:
        router.controller.safety.note_risk_event("p_to_d_recovery")
    if scheduled:
        router.controller.sample()
    if not below_floor:
        out = router.controller.step(urgent=urgent, scheduled=scheduled)
    return out


def rearm_urgent_control(router: NarwhalRouter) -> None:
    """Wake the monitoring loop for a pending risk that the role controller can evaluate."""
    pending = router.controller.prefill_risk_pending or router.controller.decode_risk_pending
    if pending and not router.scheduler.roles.below_decode_floor():
        router.control_wakeup.set()


async def urgent_control_once(router: NarwhalRouter) -> Instance | None:
    """Run a role control step between monitoring passes and publish a role change."""
    flipped: Instance | None = None
    with router.monitoring.stage("controller"):
        flipped = run_controller(router, urgent=True, scheduled=False)
    if flipped is not None:
        with router.monitoring.stage("handoff"):
            await handoff_state.publish(router)
    rearm_urgent_control(router)
    router.dispatcher.notify()
    router.admission_queue.notify()
    return flipped


async def monitor_once(router: NarwhalRouter, *, urgent: bool = False) -> Instance | None:
    """Run one monitoring pass over every stage and return the engine that changed role."""
    interval = router.cfg.monitor_interval_s
    flipped: Instance | None = None

    with router.monitoring.stage("controller"):
        flipped = run_controller(router, urgent=urgent)
    for stage, body in (
        ("health", router.scheduler.health_pass),
        ("drains", router.scheduler.roles.settle_drains),
        ("rollover", router.monitor.roll_interval),
    ):
        with router.monitoring.stage(stage):
            body()
    with router.monitoring.stage("readmission"):
        await readmit(router, interval * router.cfg.readmit_every)
        if controls_fleet(router):
            release_peers(router)
        if not router.lifecycle.lock.locked() and controls_fleet(router):
            complete_leaves(router)
    with router.monitoring.stage("transfer_refresh"):
        if controls_fleet(router):
            refresh_consumers(router)
    every = router.cfg.liveness_every
    if not every and router.cfg.engine_contract is not None:
        every = IDENTITY_EVERY
    if every and router.scheduler.sweep_due(interval * every):
        with router.monitoring.stage("liveness"):
            await sweep_liveness(router, eject=bool(router.cfg.liveness_every))
    with router.monitoring.stage("telemetry"):
        router.scheduler.refresh_floor_state()
        lp = router.scheduler.pool_load(Role.PREFILL)
        ld = router.scheduler.pool_load(Role.DECODE)
        n_prefill = len(router.monitor.pool(Role.PREFILL))
        n_decode = len(router.monitor.pool(Role.DECODE))
        log.info(
            "loop | Lp=%.3f Ld=%.3f | %dP%dD | unserved=%d",
            lp,
            ld,
            n_prefill,
            n_decode,
            router.scheduler.unserved,
        )
    with router.monitoring.stage("handoff"):
        await handoff_state.publish(router)
    router.monitoring.finish_pass(router.cfg.monitor_failure_limit)
    rearm_urgent_control(router)
    router.dispatcher.notify()
    router.admission_queue.notify()
    return flipped


async def residency_loop(router: NarwhalRouter) -> None:
    """Refresh the cache residency views every monitoring interval on the primary."""
    interval = router.cfg.monitor_interval_s
    while True:
        await asyncio.sleep(interval)
        if router.standby:
            continue
        with router.monitoring.stage("residency"):
            await router.residency.refresh(router.residency_client)


async def monitor_loop(
    router: NarwhalRouter, *, cpu_time: Callable[[], float] = time.thread_time
) -> None:
    """Run a monitoring pass every interval and a role control step on each wakeup."""
    loop = asyncio.get_running_loop()
    interval = router.cfg.monitor_interval_s
    next_pass = loop.time() + interval
    busy_from = cpu_time()
    while True:
        timeout = max(0.0, next_pass - loop.time())
        try:
            await asyncio.wait_for(router.control_wakeup.wait(), timeout=timeout)
            woke = True
        except TimeoutError:
            woke = False
        if woke:
            router.control_wakeup.clear()
        router.monitoring.observe_event_loop_busy(cpu_time() - busy_from)
        due = loop.time() >= next_pass
        if due:
            router.monitoring.observe_event_loop_lag(loop.time() - next_pass)
            while next_pass <= loop.time():
                next_pass += interval
        if not controls_fleet(router) or router.lifecycle_blocked:
            router.controller.reactive.interrupt()
            continue
        if due:
            await monitor_once(router, urgent=woke)
        elif woke:
            await urgent_control_once(router)
