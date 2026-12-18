"""Router of one fleet: engine state, admission, serving and the state document."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import Counter
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import httpx
from fastapi.responses import JSONResponse, StreamingResponse
from prometheus_client import Histogram

from ...backends import load as load_backend
from ...config import EngineSpec, FleetConfig
from ...contracts import STATE, versioned
from ...engines.attestation import attested_contract, attested_launch
from ...engines.builds import EngineBuilds
from ...engines.client import EngineClient, client_options
from ...engines.fence import StaleLeaseEpoch
from ...engines.role_switch import ROLE_SWITCH_TIMEOUT_S
from ...engines.trust import EngineTrust
from ...engines.wire import Dial, LocalFailure, dial_tcp, local_failure
from ...observability.journal import RunJournal
from ...observability.metrics.families import slo_histogram, slo_label
from ...observability.metrics.traffic import AdoptedCounts
from ...profiling.calibration import CalibrationCheck
from ...profiling.store import ProfileStore
from ...runtime.fencing import write_transport
from ...runtime.lifecycle.identity import exclude_refused, live_process_start
from ...runtime.lifecycle.manager import LifecycleManager
from ...runtime.monitoring import MonitoringLedger
from ...runtime.release import PeerRelease
from ...runtime.residency import ResidencySubscriptions
from ...runtime.standby import lease_refused, lease_role
from ...runtime.standby import ready as router_ready
from ...runtime.transfer_refresh import TransferRefresh
from ...scheduling.controller import ReactiveController
from ...scheduling.health import DriftTracker
from ...scheduling.monitor import InstanceMonitor
from ...scheduling.scheduler.placement import GlobalScheduler
from ...types import Instance, Phase, Role, RoleModel
from ..admission import AdmissionQueue, PlacementRefused, QueueExpired, QueueFull
from ..completion import output_cap
from ..dispatch import Dispatcher, placement_hold
from ..execution import price_waiting, request_error, serve_request, single_leg
from ..handoff import snapshot as handoff_snapshot
from ..lifecycle import QUEUE_STAGES, RequestLifecycle
from ..outcomes import (
    INFLIGHT_LIMIT_MESSAGE,
    OUTCOME_REASONS,
    RequestExpired,
    RouterHeld,
    error_response,
    failure_reason,
)
from ..records import deadline_response, not_ready_response, overloaded_response, refuse_request
from ..retry import RetryBudget
from ..saturation import (
    SIZING_MIN_SAMPLES,
    SIZING_WINDOW_S,
    RecentDelays,
    saturation_threshold,
)
from ..seats import InputLengths, slot_wait_s
from ..seats import snapshot as seats_snapshot
from .membership import Membership
from .sizing import RequestSizer
from .verification import SuspectVerifier

if TYPE_CHECKING:
    from ...runtime.lease import RouterLease
    from ...runtime.state import HandoffWriter

log = logging.getLogger("narwhal.router")
LOCAL_SWITCH_RETRY_S = (1.0, 2.0, 4.0, 8.0, 15.0)


class NarwhalRouter:
    """Router of one fleet, with its scheduler, engine client, counters and control state."""

    def __init__(
        self,
        cfg: FleetConfig,
        journal: RunJournal,
        transport: httpx.AsyncBaseTransport | None = None,
        *,
        dial: Dial = dial_tcp,
        clock: Callable[[], float] = time.monotonic,
        max_concurrent: int | None = None,
    ) -> None:
        self.cfg = cfg
        cfg.serving.validate()
        self.journal = journal
        if max_concurrent is not None and max_concurrent > cfg.max_connections:
            raise ValueError(
                f"max_concurrent {max_concurrent} exceeds max_connections "
                f"{cfg.max_connections}: admission would outrun the dispatch pool"
            )
        self.standby = False
        self.standby_peer: str | None = None
        self.stopping = False
        self.primary_seen = False
        self.taking_over = False
        self.takeover_gap_s: float | None = None
        self.lease: RouterLease | None = None
        self.lease_epoch = 0
        self.lease_holder = ""
        self.lease_lost = False
        self.on_lease_lost: Callable[[], None] | None = None
        self.unfenced: set[str] = set()
        self.exit_status = 0
        self.handoff_writer: HandoffWriter | None = None
        self._failover_blocked = ""
        self._lifecycle_blocked = ""
        self.first_token_calibration = CalibrationCheck("uncalibrated")
        self.checked_engines: tuple[str, ...] = ()
        self.checked_exact = True
        self.roles_restored = False
        # Router started without a handoff and has not yet moved engines to the opening split.
        self.opening_due = False
        self._clock = clock
        self.profiles = ProfileStore(cfg.profiles_path)
        self.membership = Membership.initial(cfg.engines)
        self.residency = ResidencySubscriptions(self.membership.specs)
        self.monitor = InstanceMonitor(
            clock=clock,
            profiles=self.profiles,
            decode_correction_min=cfg.reactive_decode_correction_min,
            decode_correction_max=cfg.reactive_decode_correction_max,
            decode_correction_alpha=cfg.reactive_decode_correction_alpha,
            decode_correction_min_samples=cfg.reactive_decode_correction_min_samples,
            prefill_correction_min=cfg.reactive_prefill_correction_min,
            prefill_correction_max=cfg.reactive_prefill_correction_max,
            prefill_correction_alpha=cfg.reactive_prefill_correction_alpha,
            prefill_correction_min_samples=cfg.reactive_prefill_correction_min_samples,
        )
        for spec in self.membership:
            self.monitor.add(Instance(iid=spec.iid, url=spec.url, role=spec.role))
        self.shared_members = self._shared_members()
        shared_groups = {
            iid: group for group, members in self.shared_members.items() for iid in members
        }
        if shared_groups:
            self.profiles.bind_role_mix(
                shared_groups,
                lambda group: (
                    sum(
                        self.monitor.instances[iid].role is Role.PREFILL
                        for iid in self.shared_members.get(group, ())
                    ),
                    sum(
                        self.monitor.instances[iid].role is Role.DECODE
                        for iid in self.shared_members.get(group, ())
                    ),
                ),
                lambda iid: self.monitor.instances[iid].role,
            )
        self.scheduler = GlobalScheduler(
            self.monitor,
            self.profiles,
            cfg.slo,
            cfg.thresholds,
            clock=clock,
            eject_after=cfg.eject_after,
            flip_history=cfg.flip_history,
            pinned=frozenset(spec.iid for spec in self.membership if spec.pin),
            min_prefill=cfg.min_prefill,
            min_decode=cfg.min_decode,
            advisory=cfg.advisory,
            on_floor_event=self.journal.write,
            on_control_event=self.journal.write,
            on_availability_event=self.journal.write,
            outcome_bucket_s=cfg.monitor_interval_s,
            outcome_retained_s=4 * cfg.reactive_window_s,
            prefill_on_decode=cfg.serving.prefill_on_decode,
            health=DriftTracker(
                clock=clock,
                window_s=cfg.health_window_s,
                band=cfg.health_drift_band,
                min_samples=cfg.health_min_samples,
                probation_windows=cfg.health_probation_windows,
                evict_windows=cfg.health_evict_windows,
                recovery_windows=cfg.health_recovery_windows,
                penalty_s=cfg.health_probation_penalty_s,
                relative_band=cfg.health_relative_band,
            ),
        )
        self.sizer = RequestSizer(self)
        self.scheduler.recheck_cache_evidence = self.sizer.recheck_cache_evidence
        self.lifecycle = LifecycleManager(self)
        if cfg.engine_restart_policy == "whole_wave":
            self.scheduler.on_eject = lambda iid: self.lifecycle.require_restart_wave(
                f"engine {iid} was excluded"
            )
        self.first_output_waits: dict[asyncio.Timeout, tuple[str, str]] = {}
        self.lifecycle_transport = transport
        self.residency_client = httpx.AsyncClient(timeout=cfg.health_timeout_s, transport=transport)
        self.backend = load_backend(cfg.backend)
        self.trust = EngineTrust(
            attested=cfg.engine_contract is not None,
            configured=(spec.url for spec in self.membership),
        )
        self.attested_specs: dict[str, EngineSpec] = {}
        self.builds = EngineBuilds.of_fleet(cfg.engine_contract)
        self.process_client: httpx.AsyncClient | None = None
        self.engine_key = cfg.resolve_engine_key()
        self.engines = EngineClient(
            **client_options(cfg),
            transport=transport,
            dial=dial,
            trust=self.trust,
            on_refused=lambda url: exclude_refused(self, url),
            process_start=lambda url: live_process_start(self, url),
        )
        self.verifier = SuspectVerifier(self)
        self.peer_release = PeerRelease(self._clock, self.backend.fabric)
        self.transfer_refresh = TransferRefresh()
        self.role_switch = self.backend.role_switcher(cfg.connector)
        self.role_switches: set[asyncio.Task[None]] = set()
        model = self.role_switch.model
        self.scheduler.availability.roles_bound = model is not RoleModel.ROUTER
        self.scheduler.pinned = self._pinned()
        if model is RoleModel.ENGINE:
            self.scheduler.switch_requires_idle = self.role_switch.requires_idle
            self.scheduler.on_flip = self._begin_switch
            self.scheduler.stale_handoff = self.stale_handoff
        journal.extra = {
            "token_accounting": self._token_accounting(),
            "admission": self._admission_mode(),
        }
        self.served = 0
        self.slo_met = 0
        self.failed = 0
        self.refused = 0
        self.rejected = 0
        self.cancelled = 0
        self.invalid_requests = 0
        self.offered = 0
        self.ingress_inflight = 0
        self.ingress_high_water = 0
        self.loop_lag_s = 0.0
        self.sizing_delays = RecentDelays(SIZING_WINDOW_S, clock, min_samples=SIZING_MIN_SAMPLES)
        self.input_lengths = InputLengths(cfg.reactive_window_s, clock)
        self.sequence_limits: dict[str, int] = {}
        self.monitor.sequence_limit = lambda iid: self.sequence_limits.get(iid, 0)
        self.kv_leases: dict[str, int] = {}
        self.launches: dict[str, dict[str, Any]] = {}
        self.unsized_offered = 0
        self.expired = 0
        self.outcome_reasons: dict[str, Counter[str]] = {
            terminal: Counter() for terminal in OUTCOME_REASONS
        }
        self.adopted = AdoptedCounts(exported=OUTCOME_REASONS)
        self.standby_refusals: Counter[str] = Counter()
        self.attempt_failures: Counter[tuple[str, str]] = Counter()
        self.served_after_retry = 0
        self.prefill_attempts = 0
        self.decode_attempts = 0
        self.retry_attempts = 0
        self.decode_tokens_observed = 0
        self.output_tokens = 0
        self.upstream_seconds = {"prefill": 0.0, "decode": 0.0}
        self.histograms: list[Histogram] = []
        self.ttft = self._histogram(
            "narwhal_ttft_seconds", "Router arrival to prefill completion", cfg.slo.ttft_s
        )
        self.tpot = self._histogram(
            "narwhal_tpot_seconds",
            "Mean seconds per output token after prefill completion",
            cfg.slo.tpot_s,
        )
        self.controller = ReactiveController(
            self.monitor,
            self.scheduler,
            clock=clock,
            window_s=cfg.reactive_window_s,
            confirmations=cfg.reactive_confirmations,
            utilization=cfg.reactive_utilization,
            min_arrivals=cfg.reactive_min_arrivals,
            demand_floor=cfg.reactive_demand_floor,
            movement_margin=cfg.reactive_movement_margin,
            step_s=cfg.reactive_step_s,
            monitor_interval_s=cfg.monitor_interval_s,
            evidence_span_s=cfg.reactive_evidence_span_s,
            evidence_max_span_s=cfg.reactive_evidence_max_span_s,
            evidence_min_arrivals=cfg.reactive_evidence_min_arrivals,
            demand_rise_tolerance=cfg.reactive_demand_rise_tolerance,
            decode_recovery=cfg.reactive_decode_recovery,
        )
        self.scheduler.switch_hold_s = 3 * cfg.reactive_step_s
        self.scheduler.output_estimator = self.controller.demand.output_estimator
        self.scheduler.slot_wait = lambda request, ready_s: slot_wait_s(self, request, ready_s)
        self.scheduler.ttft_margin = cfg.admission_margin
        self.max_concurrent = max_concurrent if max_concurrent is not None else cfg.max_connections
        self.inflight = 0
        self.admission_queue = AdmissionQueue[bool](
            cfg.serving.queue_capacity, cfg.serving.queue_timeout_s, clock=clock
        )
        self.control_wakeup = asyncio.Event()
        self.dispatcher = Dispatcher(self)
        self.monitor.on_capacity_change = self.dispatcher.notify
        self.retry_budget = RetryBudget(cfg.serving.retry_budget, cfg.serving.retry_replenish)
        wait_scale = cfg.serving.queue_timeout_s or cfg.slo.ttft_s
        waits = slo_histogram(
            "narwhal_queue_wait_seconds",
            "Wait per original request at each stage it reached: admission, prefill or decode seat",
            wait_scale,
            ("stage",),
        )
        self.histograms.append(waits)
        self.queue_wait = {
            stage: waits.labels(stage, slo_label(wait_scale)) for stage in QUEUE_STAGES
        }
        self._seat_since: dict[str, float] = {}
        self.seat = self._histogram(
            "narwhal_seat_seconds", "How long an admission seat was held", cfg.slo.ttft_s
        )
        self.monitoring = MonitoringLedger(
            clock, on_event=self.journal.write, on_degraded=self.wake_waiters
        )

    def _histogram(self, name: str, help_text: str, slo_s: float) -> Histogram:
        family = slo_histogram(name, help_text, slo_s)
        self.histograms.append(family)
        return family.labels(slo_label(slo_s))

    def _shared_members(self) -> dict[str, list[str]]:
        members: dict[str, list[str]] = {}
        for spec in self.membership:
            if spec.shared_device is not None:
                members.setdefault(spec.shared_device.group, []).append(spec.iid)
        return members

    def _pinned(self) -> frozenset[str]:
        if self.role_switch.model is RoleModel.FIXED:
            return frozenset(self.membership.ids)
        return frozenset(spec.iid for spec in self.membership if spec.pin)

    def apply_membership(self, membership: Membership) -> None:
        """Install the next membership generation after a join or a leave."""
        current = self.membership
        if membership.generation <= current.generation:
            raise ValueError(
                f"membership generation {membership.generation} does not follow "
                f"{current.generation}"
            )
        removed = [spec for spec in current if spec.iid not in membership]
        added = [spec for spec in membership if spec.iid not in current]
        changed = sorted(
            spec.iid
            for spec in membership
            if spec.iid in current and current.spec(spec.iid) != spec
        )
        if changed:
            raise ValueError(f"member spec changed in place: {', '.join(changed)}")
        shared = sorted(spec.iid for spec in (*removed, *added) if spec.shared_device is not None)
        if shared:
            raise ValueError(f"shared-device membership cannot change: {', '.join(shared)}")
        self._install(membership, removed, added)
        for spec in added:
            self.scheduler.roles.joined(spec.iid)

    def adopt_membership(self, membership: Membership) -> None:
        """Install a membership saved by another router."""
        current = self.membership
        if membership.generation < current.generation:
            raise ValueError(
                f"saved membership generation {membership.generation} precedes this router's "
                f"generation {current.generation}"
            )
        removed = [
            spec
            for spec in current
            if spec.iid not in membership or membership.spec(spec.iid) != spec
        ]
        added = [
            spec for spec in membership if spec.iid not in current or current.spec(spec.iid) != spec
        ]
        shared = sorted({spec.iid for spec in (*removed, *added) if spec.shared_device is not None})
        if shared:
            raise ValueError(f"shared-device membership differs: {', '.join(shared)}")
        if not removed and not added and membership.generation == current.generation:
            return
        self._install(membership, removed, added)

    def _install(
        self, membership: Membership, removed: list[EngineSpec], added: list[EngineSpec]
    ) -> None:
        self.membership = membership
        for spec in removed:
            self._forget_engine(spec)
        for spec in added:
            self.monitor.add(Instance(iid=spec.iid, url=spec.url, role=spec.role))
            self.trust.configure(spec.url)
            self.verifier.verified_at.pop(spec.iid, None)
        ordered = [(iid, self.monitor.instances[iid]) for iid in membership.ids]
        self.monitor.instances.clear()
        self.monitor.instances.update(ordered)
        self.residency.sync(membership.specs)
        self.shared_members = self._shared_members()
        self.scheduler.pinned = self._pinned()
        self.scheduler.builds = self.builds.placement(membership.ids)
        self.scheduler.refresh_floor_state()
        self.controller.membership_changed()
        self.monitor.on_capacity_change()
        self.wake_waiters()

    def _forget_engine(self, spec: EngineSpec) -> None:
        iid = spec.iid
        self.monitor.remove(iid)
        self.scheduler.forget(iid)
        self.verifier.forget(iid)
        self.sizer.backoff.pop(iid, None)
        self.peer_release.forget(iid)
        self.lifecycle.forget(iid)
        self.builds.forget(iid)
        for table in (self.sequence_limits, self.kv_leases, self.launches):
            table.pop(iid, None)
        self.role_switch.forget(spec.url)
        self.engines.kv.forget(spec.url)
        self.trust.forget(spec.url)
        if self.transfer_refresh.held == iid:
            self.transfer_refresh.held = None

    @property
    def failover_blocked(self) -> str:
        """Reason the router cannot take or keep control, or an empty string."""
        return self._failover_blocked

    @failover_blocked.setter
    def failover_blocked(self, reason: str) -> None:
        self._failover_blocked = reason
        if reason:
            self.wake_waiters()

    @property
    def lifecycle_blocked(self) -> str:
        """Reason a whole-wave action holds the fleet, or an empty string."""
        return self._lifecycle_blocked

    @lifecycle_blocked.setter
    def lifecycle_blocked(self, reason: str) -> None:
        self._lifecycle_blocked = reason
        if reason:
            self.wake_waiters()

    def wake_waiters(self) -> None:
        """Wake every queued request so that it sees a new hold."""
        self.admission_queue.wake_all()
        self.dispatcher.wake_all()

    def _holds(self) -> dict[str, list[dict[str, Any]]]:
        holds = self.scheduler.holds_snapshot()
        for row in holds["inference"]:
            row["recorded_producers"] = sorted(
                peer for peer in self.verifier.sources.get(row["iid"], {""}) if peer
            )
        return holds

    @property
    def monitoring_degraded(self) -> str:
        """Error class and stage that degraded monitoring, or an empty string."""
        return self.monitoring.degraded

    def profile_set_diff(self) -> tuple[list[str], list[str]]:
        """Engines without a stored profile and stored engines outside the membership."""
        return self.profiles.engine_set_diff(self.membership.ids)

    def _admission_mode(self) -> dict[str, Any]:
        return {"mode": self.cfg.admission, "margin": self.cfg.admission_margin}

    def free_role_donors(self) -> None:
        """Cancel requests on unresponsive engines."""
        lost = self.scheduler.availability.lost
        residents = {
            rid
            for role in Role
            for donor in self.scheduler.roles.busy_donors(role)
            for rid in (*donor.prefill, *donor.decode)
        }
        for timer, (engine, rid) in list(self.first_output_waits.items()):
            if engine in lost and rid in residents:
                del self.first_output_waits[timer]
                if not timer.expired():
                    timer.reschedule(asyncio.get_running_loop().time())

    def _begin_switch(self, inst: Instance, role: Role) -> None:
        self.scheduler.availability.switching.add(inst.iid)
        task = asyncio.get_running_loop().create_task(self._apply_switch(inst.iid, role))
        self.role_switches.add(task)
        task.add_done_callback(self.role_switches.discard)

    async def _apply_switch(self, iid: str, role: Role) -> None:
        availability = self.scheduler.availability
        instance = self.monitor.instances.get(iid)
        error = await self._engine_side(iid, role, refresh=False, wait_releases=True)
        tries = 0
        waiting = None
        try:
            while isinstance(error, LocalFailure):
                wait = LOCAL_SWITCH_RETRY_S[min(tries, len(LOCAL_SWITCH_RETRY_S) - 1)]
                tries += 1
                log.warning(
                    "role switch of %s to %s could not run: %s; trying again in %gs",
                    iid,
                    role.value,
                    error,
                    wait,
                )
                waiting = availability.wait_for_switch(iid, role, error)
                availability.switching.add(iid)
                self.scheduler.refresh_floor_state()
                try:
                    await asyncio.sleep(wait)
                finally:
                    availability.switching.discard(iid)
                if stopped := self._switch_stopped(iid, instance, role):
                    log.warning("role switch of %s to %s stopped: %s", iid, role.value, stopped)
                    return
                error = await self._engine_side(iid, role, refresh=False, wait_releases=True)
        finally:
            if waiting is not None and availability.switch_waits.get(iid) is waiting:
                del availability.switch_waits[iid]
                self.scheduler.refresh_floor_state()
        if error is not None:
            log.warning("role switch of %s to %s failed: %s", iid, role.value, error)
            if not self.lease_lost:
                self.scheduler.eject(iid, "role_switch")

    def _switch_stopped(self, iid: str, instance: Instance | None, role: Role) -> str:
        """Reason to stop retrying a pending role switch, or an empty string."""
        availability = self.scheduler.availability
        current = self.monitor.instances.get(iid)
        if self.lease_lost:
            return "the router lost its lease"
        if iid not in self.membership or current is None:
            return "the engine left the fleet"
        if current is not instance:
            return "the engine left the fleet and joined again"
        if current.role is not role:
            return f"the router now holds the engine in the {current.role.value} role"
        if iid in availability.draining:
            return "the engine is draining"
        if iid in availability.ejected:
            return "the engine was ejected"
        return ""

    async def switch_role(self, iid: str, role: Role) -> str | None:
        """Switch an engine to a role and return the error, or None on success."""
        return await self._engine_side(iid, role, refresh=False)

    async def switch_spec_role(self, spec: EngineSpec, role: Role) -> str | None:
        """Switch the engine of a joining spec to a role and return the error, if any."""
        return await self._engine_side(
            spec.iid, role, refresh=False, url=spec.url, attestation_url=spec.attestation_url
        )

    async def resume_role(self, iid: str) -> str | None:
        """Set an engine to the role held for it by the router and return the error, if any."""
        instance = self.monitor.instances.get(iid)
        if instance is None:
            return "engine left the fleet"
        return await self.switch_role(iid, instance.role)

    async def refresh_transfer_state(self, iid: str, *, wait_releases: bool = False) -> str | None:
        """Refresh the transfer state of an engine and return the error, if any."""
        instance = self.monitor.instances.get(iid)
        if instance is None:
            return "engine left the fleet"
        return await self._engine_side(
            iid, instance.role, refresh=True, wait_releases=wait_releases
        )

    async def _engine_side(
        self,
        iid: str,
        role: Role,
        *,
        refresh: bool,
        wait_releases: bool = False,
        url: str | None = None,
        attestation_url: str | None = None,
    ) -> str | None:
        switcher = self.role_switch
        if not switcher.engine_held:
            return None
        if url is None:
            instance = self.monitor.instances.get(iid)
            if instance is None:
                return "engine left the fleet"
            url = instance.url
            if iid in self.membership:
                attestation_url = self.membership.spec(iid).attestation_url
        self.scheduler.availability.switching.add(iid)
        try:
            async with httpx.AsyncClient(
                timeout=ROLE_SWITCH_TIMEOUT_S,
                headers=self.engines._auth(None, url),
                transport=write_transport(self, url, attestation_url) or self.lifecycle_transport,
                event_hooks={"request": [self.engines.request_hook(url)]},
            ) as client:
                launch = self.launches.get(iid)
                if refresh:
                    await switcher.refresh(client, url, role, launch, wait_releases=wait_releases)
                else:
                    await switcher.switch(client, url, role, launch, wait_releases=wait_releases)
        except StaleLeaseEpoch as exc:
            lease_refused(self, exc)
            return str(exc)
        except (httpx.HTTPError, OSError, ValueError) as exc:
            if local_failure(exc):
                return LocalFailure(f"{type(exc).__name__}: {exc}")
            if isinstance(exc, OSError):
                raise
            return f"{type(exc).__name__}: {exc}"
        finally:
            self.scheduler.availability.switching.discard(iid)
            self.scheduler.refresh_floor_state()
        return None

    def stale_handoff(self, producer: str, consumer: str) -> bool:
        """Whether the handoff path from a producer to a consumer is stale."""
        instances = self.monitor.instances
        if producer not in instances or consumer not in instances:
            return False
        return self.role_switch.stale_handoff(instances[producer].url, instances[consumer].url)

    def note_handoff(self, producer: str, consumer: str) -> None:
        """Record a handoff from a producer to a consumer."""
        instances = self.monitor.instances
        if producer in instances and consumer in instances:
            self.role_switch.record_handoff(instances[producer].url, instances[consumer].url)

    def attested(self, iid: str, payload: Any, *, candidate: bool = False) -> None:
        """Store the launch settings, sequence limit and KV lease of an attested engine."""
        if iid not in self.membership and not candidate:
            return
        identity = self.backend.identity
        self.launches[iid] = attested_launch(payload)
        for values, value in (
            (self.sequence_limits, identity.sequence_limit(payload)),
            (self.kv_leases, identity.kv_lease(payload)),
        ):
            if value is None:
                values.pop(iid, None)
            else:
                values[iid] = value

    def record_build(self, iid: str, payload: Any) -> None:
        """Record the build that an engine attests in a verified attestation payload."""
        if self.builds.record(iid, attested_contract(payload)) and iid in self.membership:
            self.sync_builds()

    def sync_builds(self) -> None:
        """Give the scheduler the build of each member while two builds are accepted."""
        self.scheduler.builds = self.builds.placement(self.membership.ids)
        self.scheduler.refresh_floor_state()
        self.monitor.on_capacity_change()

    def _token_accounting(self) -> str:
        dialect = self.engines.dialect
        if dialect.token_ids:
            return "token_ids"
        return "reported" if dialect.reports_output_tokens else "unavailable"

    async def serve(
        self,
        endpoint: str,
        body: dict[str, Any],
        headers: dict[str, str],
        *,
        arrived: float | None = None,
        lifecycle: RequestLifecycle | None = None,
    ) -> StreamingResponse | JSONResponse:
        """Admit one completion request, serve it and return its response."""
        state = lifecycle or RequestLifecycle.offered(self, headers, arrived=arrived)
        rid, arrived = state.rid, state.arrived
        req = state.request
        req.input_len = state.input_estimate = self.sizer.estimate_length(body)
        req.wanted_len = output_cap(body)
        state.sized = True
        state.resolve_demand()
        invalid = request_error(self, body)
        if invalid is not None:
            error = json.loads(bytes(invalid.body))["error"]
            state.finish(
                "invalid",
                error="unsupported request",
                status=invalid.status_code,
                error_type=error["type"],
                error_code=error.get("code"),
            )
            invalid.headers["x-request-id"] = rid
            return invalid
        req.single_leg = single_leg(self, body)
        state.demand_observation = self.controller.saw_arrival(
            req.input_len, wanted_len=req.wanted_len, at=arrived
        )

        def reserve() -> bool | None:
            if self.inflight >= self.max_concurrent:
                return None
            state.admit()
            return True

        def check() -> float | None:
            hold = placement_hold(self, Phase.PREFILL)
            if hold:
                raise RouterHeld(hold)
            return price_waiting(state)

        state.phase = "queue"
        try:
            self.monitor.waiting[rid] = req
            if self.controller.note_prefill_risk(req, at=self._clock()):
                self.control_wakeup.set()
            began = self._clock()
            try:
                await state.wait(
                    lambda: self.admission_queue.acquire(
                        reserve,
                        deadline=state.deadline,
                        wait_s=state.queue_budget_s,
                        check=check,
                    )
                )
            finally:
                self.monitor.waiting.pop(rid, None)
                state.waited("admission", self._clock() - began)
            state.phase = "admission"
            response = await serve_request(state, endpoint, body, headers)
        except QueueFull:
            response = overloaded_response(state, INFLIGHT_LIMIT_MESSAGE, reason="inflight_limit")
        except PlacementRefused as exc:
            response = refuse_request(state, exc)
        except RouterHeld as exc:
            response = not_ready_response(self, state, reason=str(exc))
        except (QueueExpired, RequestExpired) as exc:
            if failure_reason(exc, deadline_passed=self._clock() >= state.deadline) == "deadline":
                response = deadline_response(state)
            else:
                state.finish(
                    "expired",
                    error="queue deadline expired",
                    status=504,
                    reason="queue_timeout",
                    error_type="queue_expired",
                )
                response = error_response(504, "queue_expired", "queue deadline expired")
        except asyncio.CancelledError:
            state.finish("cancelled")
            raise
        except BaseException:
            state.finish("failed", error="request execution failed", status=500, reason="internal")
            raise
        response.headers["x-request-id"] = rid
        return response

    def _release_seat(self, rid: str) -> None:
        admitted_at = self._seat_since.pop(rid, None)
        if admitted_at is not None:
            self.inflight -= 1
            self.seat.observe(self._clock() - admitted_at)
            self.admission_queue.notify()

    def state(self) -> dict[str, Any]:
        """Versioned state document served by /narwhal/state."""
        out = {
            "journal_run": self.journal.run,
            "served": self.served,
            "slo_met": self.slo_met,
            "offered": self.offered,
            "unsized_offered": self.unsized_offered,
            "expired": self.expired,
            "failed": self.failed,
            "cancelled": self.cancelled,
            "invalid_requests": self.invalid_requests,
            "controller": "reactive",
            "token_accounting": self._token_accounting(),
            "control": self.scheduler.roles.control_snapshot(),
            "monitoring": self.monitoring.snapshot(),
            "ha": {
                "ready": router_ready(self),
                "role": lease_role(self),
                "standby": self.standby,
                "epoch": self.lease_epoch,
                "holder": self.lease_holder,
                "blocked": self.failover_blocked,
            },
            "lifecycle": self.lifecycle.view(),
            "membership": {
                "generation": self.membership.generation,
                "joins": dict(self.lifecycle.membership_counts.joins),
                "leaves": dict(self.lifecycle.membership_counts.leaves),
                "builds": {iid: self.builds.build(iid) for iid in self.membership.ids},
            },
            "admission": {
                "inflight": self.inflight,
                "queued": len(self.admission_queue),
                "queue_capacity": self.cfg.serving.queue_capacity,
                "queue_high_water": self.admission_queue.high_water,
                "waiting_prefill": len(self.dispatcher.queues[Phase.PREFILL]),
                "waiting_decode": len(self.dispatcher.queues[Phase.DECODE]),
                "limit": self.max_concurrent,
                "loop_lag_s": self.loop_lag_s,
                "sizing_delay_s": self.sizing_delays.median(),
                "media_length_estimates": self.sizer.media_estimates,
                "saturation_threshold_s": saturation_threshold(self),
                "rejected": self.rejected,
                "refused": self.refused,
                "standby_refusals": {
                    reason: self.standby_refusals[reason]
                    for reason in (*OUTCOME_REASONS["rejected"], *sorted(self.standby_refusals))
                },
                "engine_auth": self.cfg.engine_auth_mode(),
                **self._admission_mode(),
            },
            "outcome_reasons": {
                terminal: {
                    reason: counts[reason]
                    for reason in (*OUTCOME_REASONS[terminal], *sorted(counts))
                }
                for terminal, counts in self.outcome_reasons.items()
            },
            "seats": seats_snapshot(self),
            "handoff": handoff_snapshot(self),
            "serving": {
                "http_retained": self.ingress_inflight,
                "http_retained_limit": self.max_concurrent + self.cfg.serving.queue_capacity,
                "http_retained_high_water": self.ingress_high_water,
                "prefill_attempts": self.prefill_attempts,
                "decode_attempts": self.decode_attempts,
                "retry_attempts": self.retry_attempts,
                "retry_credits": self.retry_budget.available,
                "retry_credits_spent": self.retry_budget.spent,
                "retry_denied": self.retry_budget.denied,
                "served_after_retry": self.served_after_retry,
                "attempt_failures": [
                    {"phase": phase, "reason": reason, "count": count}
                    for (phase, reason), count in sorted(self.attempt_failures.items())
                ],
                "decode_tokens_observed": self.decode_tokens_observed,
                "output_tokens": self.output_tokens,
                "upstream_seconds": self.upstream_seconds.copy(),
            },
            "http_pools": {
                "data_connections": self.cfg.max_connections,
                "control_connections": self.engines.control_connections,
                "pool_timeout_s": self.cfg.pool_timeout_s,
            },
            "pools": {
                "prefill": sorted(i.iid for i in self.monitor.pool(Role.PREFILL)),
                "decode": sorted(i.iid for i in self.monitor.pool(Role.DECODE)),
            },
            "load": {
                "prefill": round(self.scheduler.pool_load(Role.PREFILL), 4),
                "decode": round(self.scheduler.pool_load(Role.DECODE), 4),
            },
            "thresholds": {
                "expand": self.cfg.thresholds.expand,
                "shrink": self.cfg.thresholds.shrink,
                "cooldown_s": self.cfg.thresholds.cooldown_s,
                "sustained_intervals": self.cfg.thresholds.sustained_intervals,
                "dwell_s": self.cfg.thresholds.dwell_s,
                "panic_ratio": self.cfg.thresholds.panic_ratio,
            },
            "slo": {
                "ttft_s": self.cfg.slo.ttft_s,
                "tpot_s": self.cfg.slo.tpot_s,
                "origin": self.cfg.slo.origin,
            },
            "first_token_timeout_s": self.cfg.first_token_timeout_s,
            "first_token_calibration": self.first_token_calibration.at_starts(
                self.lifecycle.process_starts
            ).view(),
            "resident": {
                iid: {"prefill": len(i.prefill), "decode": len(i.decode)}
                for iid, i in self.monitor.instances.items()
            },
            "pinned": sorted(self.scheduler.pinned),
            "min_prefill": self.scheduler.min_prefill,
            "min_decode": self.scheduler.min_decode,
            "below_floor": self.scheduler.floor_snapshot(),
            "ejected": sorted(self.scheduler.ejected),
            "peer_release": self.peer_release.snapshot(),
            "draining": sorted(self.scheduler.draining),
            "quarantined": self.scheduler.quarantine_list(),
            "holds": self._holds(),
            "breaker": {
                **self.scheduler.breaker_snapshot(),
                "probes": self.verifier.probe_counts(),
            },
            "residency": self.residency.snapshot(),
            "probation": sorted(
                self.scheduler.health.probation_set() if self.scheduler.health else []
            ),
            "health": (self.scheduler.health.window_stats() if self.scheduler.health else {}),
            "unserved": self.scheduler.unserved,
            "panic_bypasses": self.scheduler.roles.panic_bypasses,
            "attainment": self.scheduler.outcome_summary(),
            "demand_history": self.controller.demand.history_summary(),
            "demand_evidence": self.controller.safety.consolidation_evidence_snapshot(),
            "flips_refused": [
                {"at": at, "to": to, "why": why}
                for at, to, why in self.scheduler.roles.flips_refused[-20:]
            ],
            "flips": [
                {
                    "at": f.at,
                    "iid": f.iid,
                    "to": f.to.value,
                    "by": f.by,
                    "prefill_inflight": f.prefill_inflight,
                    "decode_inflight": f.decode_inflight,
                    "drained_s": f.drained_s,
                }
                for f in self.scheduler.roles.flips
            ],
            "decode_floor": self.scheduler.roles.decode_floor_snapshot(),
        }
        return versioned(STATE, out)
