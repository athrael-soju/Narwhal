"""Check monitoring failure isolation, admission fencing and health recovery."""

import asyncio
import json
import tempfile
import time
import unittest
from contextlib import ExitStack, suppress
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from narwhal.runtime import monitoring
from narwhal.runtime.lifecycle.records import ValidationOutcome
from narwhal.runtime.monitoring import MonitoringLedger, monitor_once, readmit, sweep_liveness
from narwhal.serving.app import create_app
from tests.fixtures import bind_identity_profiles, fleet


async def answering(_router, engines):
    """Report every engine's attestation sidecar as answering."""
    return engines


class MonitoringLedgerTests(unittest.TestCase):
    """Track failed monitoring passes and failures in each stage."""

    def test_multiple_failed_stages_count_one_pass_and_clean_pass_recovers(self):
        """At the failure limit, the degraded status reports the first failed stage."""
        events = []
        ledger = MonitoringLedger(clock=lambda: 10, on_event=events.append)
        with self.assertLogs("narwhal.monitoring_loop", level="ERROR"):
            ledger.fail("controller", ValueError("sensitive-detail"))
            ledger.fail("health", OSError("storage"))
        ledger.finish_pass(2)
        self.assertEqual(ledger.core_failures, 1)
        self.assertEqual(ledger.degraded, "")
        with self.assertLogs("narwhal.monitoring_loop", level="ERROR"):
            ledger.fail("handoff", OSError("storage"))
        ledger.finish_pass(2)
        self.assertEqual(ledger.degraded, "ValueError:controller")
        self.assertNotIn("sensitive-detail", json.dumps(events))
        self.assertNotIn("sensitive-detail", json.dumps(ledger.snapshot()))
        ledger.ok("controller")
        ledger.finish_pass(2)
        self.assertEqual(ledger.degraded, "")
        self.assertEqual(ledger.core_failures, 2)
        self.assertEqual(events[-1]["event"], "monitoring_recovered")

    def test_event_writer_failure_leaves_failure_accounting_available(self):
        """A journal write failure leaves admission blocked by the monitoring error."""

        def broken(row):
            raise OSError("journal unavailable")

        ledger = MonitoringLedger(on_event=broken)
        with self.assertLogs("narwhal.monitoring_loop", level="ERROR"):
            ledger.fail("handoff", OSError("disk"))
            ledger.finish_pass(1)
        self.assertEqual(ledger.degraded, "OSError:handoff")

    def test_stage_records_its_outcome_and_lets_cancellation_through(self):
        """A failed stage logs its traceback. A cancelled stage records nothing."""
        ledger = MonitoringLedger()
        with (
            self.assertLogs("narwhal.monitoring_loop", level="ERROR") as logs,
            ledger.stage("health"),
        ):
            raise ValueError("probe")
        self.assertIsNotNone(logs.records[0].exc_info)
        self.assertEqual(ledger.stages["health"].consecutive, 1)
        with ledger.stage("health"):
            pass
        self.assertEqual(ledger.stages["health"].consecutive, 0)
        self.assertEqual(ledger.stages["health"].failures, 1)
        with self.assertRaises(asyncio.CancelledError), ledger.stage("residency"):
            raise asyncio.CancelledError
        self.assertEqual(ledger.stages["residency"].failures, 0)

    def test_event_loop_lag_tracks_current_and_process_high_water(self):
        ledger = MonitoringLedger()
        ledger.observe_event_loop_lag(0.03)
        ledger.observe_event_loop_lag(0.01)
        snapshot = ledger.snapshot()
        self.assertEqual(snapshot["event_loop_lag_s"], 0.01)
        self.assertEqual(snapshot["event_loop_lag_high_water_s"], 0.03)
        ledger.observe_event_loop_lag(-1.0)
        self.assertEqual(ledger.snapshot()["event_loop_lag_s"], 0.0)

    def test_event_loop_busy_reports_the_latest_observation(self):
        ledger = MonitoringLedger()
        self.assertEqual(ledger.snapshot()["event_loop_busy_s"], 0.0)
        ledger.observe_event_loop_busy(1.25)
        self.assertEqual(ledger.snapshot()["event_loop_busy_s"], 1.25)


class MonitoringPassTests(unittest.IsolatedAsyncioTestCase):
    """Real controller passes use mocked health probes and local handoff storage."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        cfg = fleet(root)
        cfg.engine_contract = None
        cfg.state_path = root / "handoff.json"
        cfg.monitor_failure_limit = 1
        cfg.liveness_every = 0
        self.router = create_app(cfg).state.router
        bind_identity_profiles(self.router)
        self.addAsyncCleanup(self.router.engines.aclose)

    async def test_controller_failure_preserves_cleanup_and_handoff_stages(self):
        """Later monitoring stages still execute after controller sampling fails."""
        with (
            patch.object(self.router.controller, "sample", side_effect=ValueError("sample")),
            patch.object(
                self.router.scheduler.roles,
                "settle_drains",
                wraps=self.router.scheduler.roles.settle_drains,
            ) as drains,
            self.assertLogs("narwhal.monitoring_loop", level="ERROR"),
        ):
            await monitor_once(self.router)
        self.assertEqual(drains.call_count, 1)
        self.assertTrue(self.router.cfg.state_path.is_file())
        self.assertTrue(self.router.monitoring_degraded)
        await monitor_once(self.router)
        self.assertFalse(self.router.monitoring_degraded)

    async def test_prefill_risk_wakes_control_before_the_periodic_pass(self):
        """One event runs urgent control between full monitoring passes."""
        self.router.cfg.monitor_interval_s = 10.0
        called = asyncio.Event()

        async def urgent(_router):
            called.set()

        with (
            patch.object(monitoring, "urgent_control_once", side_effect=urgent) as urgent_once,
            patch.object(monitoring, "monitor_once", new=AsyncMock()) as periodic,
        ):
            task = asyncio.create_task(monitoring.monitor_loop(self.router))
            await asyncio.sleep(0)
            self.router.control_wakeup.set()
            await asyncio.wait_for(called.wait(), timeout=1.0)
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        urgent_once.assert_awaited_once_with(self.router)
        periodic.assert_not_awaited()

    async def test_a_pending_refusal_wakes_control_only_with_decode_recovery(self):
        """Decode load alone arms nothing. A monitoring pass wakes control for a refusal."""
        expand = self.router.scheduler.th.expand
        # The opening move to decode waits out the cooldown, and no early evaluation arms.
        self.router.scheduler.th.cooldown_s = 0.0
        with patch.object(self.router.scheduler, "pool_load", return_value=expand):
            for enabled in (False, True):
                with self.subTest(decode_recovery=enabled):
                    self.router.controller.decode_recovery_enabled = enabled
                    self.router.control_wakeup.clear()
                    await monitor_once(self.router)
                    self.assertFalse(self.router.controller.decode_risk_pending)
                    self.assertFalse(self.router.control_wakeup.is_set())
                    self.router.controller.note_slot_refusal()
                    await monitor_once(self.router)
                    self.assertEqual(self.router.controller.decode_risk_pending, enabled)
                    self.assertEqual(self.router.control_wakeup.is_set(), enabled)

    async def test_periodic_monitor_records_event_loop_deadline_lag(self):
        self.router.cfg.monitor_interval_s = 0.01
        called = asyncio.Event()

        async def periodic(_router, *, urgent=False):
            called.set()

        with (
            patch.object(monitoring, "monitor_once", side_effect=periodic),
            patch.object(
                self.router.monitoring,
                "observe_event_loop_lag",
                wraps=self.router.monitoring.observe_event_loop_lag,
            ) as observe,
        ):
            task = asyncio.create_task(monitoring.monitor_loop(self.router))
            await asyncio.wait_for(called.wait(), timeout=1.0)
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        observe.assert_called()
        self.assertGreaterEqual(observe.call_args.args[0], 0.0)

    async def _busy_after_wake(self, woke):
        """Wake the monitoring loop once and return the busy seconds it then reports."""
        woke.clear()
        self.router.control_wakeup.set()
        await asyncio.wait_for(woke.wait(), timeout=5.0)
        return self.router.monitoring.event_loop_busy_s

    async def _woken_monitor_loop(self, **kwargs):
        """Start a monitoring loop that wakes only when the test sets the control wakeup."""
        self.router.cfg.monitor_interval_s = 3600.0
        woke = asyncio.Event()

        async def urgent(_router):
            woke.set()

        self.enterContext(patch.object(monitoring, "urgent_control_once", side_effect=urgent))
        task = asyncio.create_task(monitoring.monitor_loop(self.router, **kwargs))

        async def stop():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

        self.addAsyncCleanup(stop)
        return woke

    async def test_event_loop_busy_reports_cpu_seconds_since_the_loop_started(self):
        """Each wake publishes the CPU source's advance since the monitoring loop began."""
        cpu = [40.0]
        woke = await self._woken_monitor_loop(cpu_time=lambda: cpu[0])
        self.assertEqual(await self._busy_after_wake(woke), 0.0)
        cpu[0] = 40.25
        self.assertEqual(await self._busy_after_wake(woke), 0.25)
        self.assertEqual(await self._busy_after_wake(woke), 0.25)
        cpu[0] = 42.0
        self.assertEqual(await self._busy_after_wake(woke), 2.0)

    async def test_event_loop_busy_rises_with_loop_cpu_and_holds_while_idle(self):
        """Loop-thread CPU raises the counter. Sleeping and worker threads leave it flat."""

        def spin(seconds):
            start = time.thread_time()
            while time.thread_time() - start < seconds:
                pass

        # The loop wakes only when the test asks, so each window holds one wake of overhead.
        woke = await self._woken_monitor_loop()
        b0 = await self._busy_after_wake(woke)
        spin(0.2)
        b1 = await self._busy_after_wake(woke)
        self.assertGreaterEqual(b1 - b0, 0.2)
        await asyncio.sleep(0.3)
        b2 = await self._busy_after_wake(woke)
        self.assertLess(b2 - b1, 0.02)
        await asyncio.to_thread(spin, 0.3)
        b3 = await self._busy_after_wake(woke)
        self.assertLess(b3 - b2, 0.02)

    async def test_urgent_control_preserves_demand_sampling_cadence(self):
        """Scheduled monitoring passes retain ownership of demand sampling."""
        with (
            patch.object(self.router.controller, "sample") as sample,
            patch.object(self.router.controller, "step", return_value=None) as step,
        ):
            self.assertIsNone(monitoring.run_controller(self.router, urgent=True, scheduled=False))
        sample.assert_not_called()
        step.assert_called_once_with(urgent=True, scheduled=False)

    async def test_control_pool_exhaustion_preserves_liveness_miss_count(self):
        """Pool exhaustion leaves the engine's liveness miss count unchanged."""
        self.router.scheduler.liveness_misses["e0"] = 1
        with patch.object(self.router.engines, "healthy", AsyncMock(return_value=None)):
            self.assertEqual(await sweep_liveness(self.router), [])
        self.assertEqual(self.router.scheduler.liveness_misses["e0"], 1)
        with patch.object(self.router.engines, "healthy", AsyncMock(return_value=True)):
            self.assertEqual(await sweep_liveness(self.router), [])
        self.assertEqual(self.router.scheduler.liveness_misses.get("e0", 0), 0)

    async def test_health_readmission_requires_positive_evidence(self):
        """Only an explicit healthy answer releases an ejected engine."""
        self.router.scheduler.ejected["e0"] = self.router._clock() - 100
        with patch.object(self.router.engines, "healthy", AsyncMock(return_value=None)):
            self.assertEqual(await readmit(self.router, 1), [])
        self.assertIn("e0", self.router.scheduler.ejected)
        with patch.object(self.router.engines, "healthy", AsyncMock(return_value=True)) as healthy:
            self.assertEqual(await readmit(self.router, 1), [])
            healthy.assert_not_awaited()
            self.assertEqual(await readmit(self.router, 0), ["e0"])
        self.assertNotIn("e0", self.router.scheduler.ejected)

    async def test_each_guarded_stage_records_failure_and_allows_the_pass_to_finish(self):
        """Monitoring recovers on the first clean pass after a stage failure."""
        for stage, owner, name in (
            ("health", self.router.scheduler, "health_pass"),
            ("drains", self.router.scheduler.roles, "settle_drains"),
            ("rollover", self.router.monitor, "roll_interval"),
            ("readmission", monitoring, "readmit"),
            ("transfer_refresh", monitoring, "refresh_consumers"),
            ("liveness", monitoring, "sweep_liveness"),
            ("telemetry", self.router.scheduler, "pool_load"),
            ("handoff", monitoring.handoff_state, "write"),
        ):
            self.router.cfg.liveness_every = 1
            with (
                self.subTest(stage=stage),
                patch.object(owner, name, side_effect=RuntimeError("injected failure")),
                patch.object(self.router.scheduler, "sweep_due", return_value=True),
                patch.object(self.router.engines, "healthy", new=AsyncMock(return_value=True)),
                patch.object(self.router.dispatcher, "notify") as notify,
                self.assertLogs("narwhal.monitoring_loop", level="ERROR"),
            ):
                await monitor_once(self.router)
            self.assertGreaterEqual(self.router.monitoring.stages[stage].failures, 1)
            self.assertTrue(self.router.monitoring.degraded)
            notify.assert_called_once()
            self.router.cfg.liveness_every = 0
            await monitor_once(self.router)
            self.assertEqual(self.router.monitoring.degraded, "")

    async def test_liveness_ejects_after_consecutive_failures_and_skips_held_engines(self):
        """A health miss reaches ejection at the configured count and clears that counter."""
        self.router.cfg.liveness_misses = 2
        self.router.scheduler.drain("e3")
        with patch.object(
            self.router.engines, "healthy", new=AsyncMock(return_value=False)
        ) as healthy:
            self.assertEqual(await sweep_liveness(self.router), [])
            self.assertEqual(await sweep_liveness(self.router), ["e0"])
            self.assertEqual(await sweep_liveness(self.router), [])
        self.assertEqual(healthy.await_count, 2)
        self.assertNotIn("e0", self.router.scheduler.liveness_misses)
        self.assertIn("e0", self.router.scheduler.ejected)

    async def test_automatic_contract_recovery_requires_passing_complete_evidence(self):
        """The engine stays blocked if validation fails, raises or loses fleet control."""
        self.router.cfg.engine_contract = fleet(
            self.router.cfg.profiles_path.parent
        ).engine_contract
        for outcome, fenced in (
            (ValidationOutcome(failures={"e0": ["failed"]}), False),
            (ValueError("validator failed"), False),
            (ValidationOutcome(starts={"e0": 101}), True),
        ):
            self.router.lifecycle.records.clear()
            self.router.scheduler.draining.clear()
            self.router.scheduler.ejected["e0"] = self.router._clock() - 100
            control = [True]

            async def validate(*_args, outcome=outcome, fenced=fenced, control=control, **_kwargs):
                # A fenced case loses the lease while validation runs.
                control[0] = not fenced
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome

            with self.subTest(outcome=outcome, fenced=fenced), ExitStack() as stack:
                stack.enter_context(
                    patch.object(self.router.engines, "healthy", new=AsyncMock(return_value=True))
                )
                stack.enter_context(patch.object(monitoring, "attested", new=answering))
                stack.enter_context(
                    patch.object(
                        monitoring,
                        "controls_fleet",
                        side_effect=lambda _r, control=control: control[0],
                    )
                )
                stack.enter_context(patch.object(monitoring, "validate_readmission", new=validate))
                stack.enter_context(self.assertLogs("narwhal.monitoring_loop", level="WARNING"))
                self.assertEqual(await readmit(self.router, 0), [])
            self.assertEqual(self.router.lifecycle.records["e0"].state, "blocked")
            self.assertIn("e0", self.router.scheduler.ejected)

    async def test_a_router_that_does_not_control_the_fleet_runs_no_monitoring_pass(self):
        """A primary whose lease lapsed waits like a standby, before its fence."""
        self.router.cfg.monitor_interval_s = 0.01
        lease = self.enterContext(patch.object(self.router, "lease", create=True))
        lease.valid.return_value = False
        with (
            patch.object(monitoring, "monitor_once", new=AsyncMock()) as periodic,
            patch.object(monitoring, "urgent_control_once", new=AsyncMock()) as urgent,
        ):
            task = asyncio.create_task(monitoring.monitor_loop(self.router))
            self.router.control_wakeup.set()
            await asyncio.sleep(0.1)
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self.assertFalse(self.router.standby)
        periodic.assert_not_awaited()
        urgent.assert_not_awaited()

    async def test_a_router_that_loses_control_during_the_health_probes_acts_on_no_engine(self):
        """Neither recovery nor liveness ejects, releases or validates an engine after a fence."""
        self.router.cfg.engine_contract = fleet(
            self.router.cfg.profiles_path.parent
        ).engine_contract
        self.router.cfg.liveness_misses = 1
        self.router.scheduler.eject("e0", "liveness")
        lease = self.enterContext(patch.object(self.router, "lease", create=True))
        lease.valid.return_value = True

        async def fence(_url):
            lease.valid.return_value = False
            return False

        validate = AsyncMock(return_value=ValidationOutcome(starts={"e0": 101}))
        with (
            patch.object(self.router.engines, "healthy", new=AsyncMock(side_effect=fence)),
            patch.object(monitoring, "validate_readmission", new=validate),
        ):
            self.assertEqual(await sweep_liveness(self.router), [])
        self.assertNotIn("e3", self.router.scheduler.ejected)
        lease.valid.return_value = True

        async def healthy(_url):
            lease.valid.return_value = False
            return True

        with (
            patch.object(self.router.engines, "healthy", new=AsyncMock(side_effect=healthy)),
            patch.object(monitoring, "attested", new=answering),
            patch.object(monitoring, "validate_readmission", new=validate),
        ):
            self.assertEqual(await readmit(self.router, 0), [])
        validate.assert_not_awaited()
        self.assertNotIn("e0", self.router.lifecycle.records)
        self.assertIn("e0", self.router.scheduler.ejected)

    async def test_a_failed_automatic_recovery_is_tried_again_with_backoff_until_it_passes(self):
        # Two engines that come back with their node fail one fabric check 8 s after the node
        # returns. They are retried with backoff and are not held out until an operator resets them.
        self.router.cfg.engine_contract = fleet(
            self.router.cfg.profiles_path.parent
        ).engine_contract
        now = [1000.0]
        self.router._clock = lambda: now[0]
        self.router.scheduler.eject("e0", "liveness")
        failed = ValidationOutcome(
            failures={"e0": ["fabric e0->e3: EngineError: decode leg failed (504)"]}
        )
        validate = AsyncMock(side_effect=[failed, failed, ValidationOutcome(starts={"e0": 101})])
        healthy = AsyncMock(return_value=True)
        with (
            patch.object(self.router.engines, "healthy", new=healthy),
            patch.object(monitoring, "attested", new=answering),
            patch.object(monitoring, "validate_readmission", new=validate),
            self.assertLogs("narwhal.monitoring_loop", level="INFO") as logged,
        ):
            self.assertEqual(await readmit(self.router, 0), [])
            self.assertEqual(self.router.lifecycle.records["e0"].state, "blocked")
            # What the router's Lease tells the fleet controller.
            self.assertEqual(
                self.router.lifecycle.held_out(),
                {"e0": "blocked: fabric e0->e3: EngineError: decode leg failed (504)"},
            )
            # 5 s after the failure, then 10 s after the first retry.
            for step, tries in ((4.9, 1), (0.1, 2), (9.9, 2), (0.1, 3)):
                now[0] += step
                back = await readmit(self.router, 0)
                self.assertEqual(validate.await_count, tries, step)
        self.assertEqual(back, ["e0"])
        self.assertEqual(self.router.lifecycle.records["e0"].state, "active")
        self.assertNotIn("e0", self.router.scheduler.draining)
        self.assertEqual(self.router.lifecycle.retries, {})
        self.assertEqual(self.router.lifecycle.held_out(), {})
        held = [r.getMessage() for r in logged.records if r.getMessage().startswith("held")]
        self.assertEqual(len(held), 2, held)
        self.assertIn("decode leg failed (504); trying again in 5s", held[0])
        self.assertIn("trying again in 10s", held[1])

    async def test_an_engine_that_fails_only_its_kv_transfers_is_marked_for_a_relaunch(self):
        # A decode engine frozen for 65 s comes back healthy and attested under its own process. It
        # fails only the fabric pairs, since its peer has invalidated its transfer agent.
        self.router.cfg.engine_contract = fleet(
            self.router.cfg.profiles_path.parent
        ).engine_contract
        now = [1000.0]
        self.router._clock = lambda: now[0]
        self.router.scheduler.eject("e0", "liveness")
        fabric = ValidationOutcome(checks={"e0": ["health", "process identity"]})
        fabric.fail_fabric("e0", "fabric e0->e3: EngineError: decode leg failed (502)")
        other = ValidationOutcome()
        other.fail("e0", "attestation unreadable: HTTPStatusError")
        validate = AsyncMock(
            side_effect=[fabric, other, fabric, ValidationOutcome(starts={"e0": 1})]
        )
        lifecycle = self.router.lifecycle
        with (
            patch.object(self.router.engines, "healthy", new=AsyncMock(return_value=True)),
            patch.object(monitoring, "attested", new=answering),
            patch.object(monitoring, "validate_readmission", new=validate),
            self.assertLogs("narwhal.monitoring_loop", level="INFO"),
        ):
            marks = []
            while validate.await_count < 4:
                before = validate.await_count
                await readmit(self.router, 0)
                if validate.await_count > before:
                    marks.append(lifecycle.view()["engines"]["e0"]["relaunch"])
                now[0] += 1.0
        self.assertEqual(marks, [True, False, True, False])
        self.assertEqual(lifecycle.records["e0"].state, "active")
        self.assertEqual(lifecycle.relaunch, set())

    async def test_retries_wait_up_to_a_minute_and_stop_with_an_operator_drain(self):
        self.router.cfg.engine_contract = fleet(
            self.router.cfg.profiles_path.parent
        ).engine_contract
        now = [1000.0]
        self.router._clock = lambda: now[0]
        self.router.scheduler.eject("e0", "liveness")
        failed = ValidationOutcome(failures={"e0": ["fabric check failed"]})
        validate = AsyncMock(return_value=failed)
        times = []
        with (
            patch.object(self.router.engines, "healthy", new=AsyncMock(return_value=True)),
            patch.object(monitoring, "attested", new=answering),
            patch.object(monitoring, "validate_readmission", new=validate),
            self.assertLogs("narwhal.monitoring_loop", level="WARNING"),
        ):
            await readmit(self.router, 0)
            while validate.await_count < 8:
                now[0] += 1.0
                before = validate.await_count
                await readmit(self.router, 0)
                if validate.await_count > before:
                    times.append(now[0] - 1000.0)
        gaps = [later - earlier for earlier, later in zip([0.0, *times], times, strict=False)]
        self.assertEqual(gaps, [5.0, 10.0, 20.0, 40.0, 60.0, 60.0, 60.0])
        # An operator's drain takes the engine from automatic recovery.
        self.router.lifecycle.records.pop("e0")
        self.router.scheduler.draining.discard("e0")
        self.router.lifecycle.begin(["e0"], wave=False, deadline_s=60, restart=False)
        self.assertEqual(self.router.lifecycle.retries, {})
        self.assertEqual(self.router.lifecycle.due_retries(), [])

    async def test_full_outage_recovery_waits_for_every_peer_and_readmits_atomically(self):
        """Recovery from a total outage waits for every engine to pass health and wave checks."""
        self.router.cfg.engine_contract = fleet(
            self.router.cfg.profiles_path.parent
        ).engine_contract
        for iid in ("e0", "e3"):
            self.router.scheduler.eject(iid, "liveness")
        with (
            patch.object(self.router.engines, "healthy", new=AsyncMock(side_effect=[True, False])),
            patch.object(monitoring, "attested", new=answering),
        ):
            self.assertEqual(await readmit(self.router, 0), [])
        self.assertFalse(self.router.lifecycle.records)
        with (
            patch.object(self.router.engines, "healthy", new=AsyncMock(return_value=True)),
            patch.object(monitoring, "attested", new=answering),
            patch.object(
                monitoring,
                "validate_readmission",
                new=AsyncMock(return_value=ValidationOutcome(starts={"e0": 101, "e3": 102})),
            ) as validate,
        ):
            self.assertEqual(await readmit(self.router, 0), ["e0", "e3"])
        self.assertTrue(validate.call_args.kwargs["wave"])
        self.assertEqual(self.router.lifecycle.wave_id, "")
        self.assertEqual(self.router.scheduler.draining, set())

    def _sidecars(self, status):
        """Serve attestation from each engine's sidecar URL with a per-engine status or outage."""
        urls = {spec.attestation_url: spec.iid for spec in self.router.cfg.engines}

        def respond(request):
            iid = urls[str(request.url)]
            if status.get(iid) is None:
                raise httpx.ConnectError("sidecar down", request=request)
            return httpx.Response(status[iid], json={})

        self.router.cfg.engine_contract = fleet(
            self.router.cfg.profiles_path.parent
        ).engine_contract
        self.router.lifecycle_transport = httpx.MockTransport(respond)

    async def test_contract_recovery_waits_for_the_attestation_sidecar(self):
        """An engine whose sidecar is unreachable stays ejected and validates once it responds."""
        status = {"e0": None, "e3": 200}
        self._sidecars(status)
        self.router.scheduler.eject("e0", "liveness")
        with (
            patch.object(self.router.engines, "healthy", new=AsyncMock(return_value=True)),
            patch.object(
                monitoring,
                "validate_readmission",
                new=AsyncMock(return_value=ValidationOutcome(starts={"e0": 101})),
            ) as validate,
        ):
            self.assertEqual(await readmit(self.router, 0), [])
            validate.assert_not_awaited()
            self.assertNotIn("e0", self.router.lifecycle.records)
            self.assertIn("e0", self.router.scheduler.ejected)
            status["e0"] = 200
            self.assertEqual(await readmit(self.router, 0), ["e0"])
        validate.assert_awaited_once()
        self.assertEqual(self.router.lifecycle.records["e0"].state, "active")

    async def test_contract_recovery_validates_a_sidecar_that_responds_with_an_error(self):
        """A sidecar status error reaches validation, which blocks with the named failure."""
        self._sidecars({"e0": 503, "e3": 200})
        self.router.scheduler.eject("e0", "liveness")
        failed = ValidationOutcome(failures={"e0": ["attestation unreadable: HTTPStatusError"]})
        with (
            patch.object(self.router.engines, "healthy", new=AsyncMock(return_value=True)),
            patch.object(
                monitoring, "validate_readmission", new=AsyncMock(return_value=failed)
            ) as validate,
            self.assertLogs("narwhal.monitoring_loop", level="WARNING"),
        ):
            self.assertEqual(await readmit(self.router, 0), [])
        validate.assert_awaited_once()
        record = self.router.lifecycle.records["e0"]
        self.assertEqual(record.state, "blocked")
        self.assertIn("HTTPStatusError", record.error)

    async def test_full_outage_recovery_waits_for_every_attestation_sidecar(self):
        """Whole-wave recovery starts only after every sidecar responds."""
        status = {"e0": 200, "e3": None}
        self._sidecars(status)
        for iid in ("e0", "e3"):
            self.router.scheduler.eject(iid, "liveness")
        with (
            patch.object(self.router.engines, "healthy", new=AsyncMock(return_value=True)),
            patch.object(
                monitoring,
                "validate_readmission",
                new=AsyncMock(return_value=ValidationOutcome(starts={"e0": 101, "e3": 102})),
            ) as validate,
        ):
            self.assertEqual(await readmit(self.router, 0), [])
            validate.assert_not_awaited()
            self.assertFalse(self.router.lifecycle.records)
            status["e3"] = 200
            self.assertEqual(await readmit(self.router, 0), ["e0", "e3"])
        self.assertTrue(validate.call_args.kwargs["wave"])

    async def test_whole_wave_policy_converts_automatic_recovery_to_operator_hold(self):
        """Whole-wave policy holds every engine before any automatic health readmission."""
        self.router.cfg.engine_restart_policy = "whole_wave"
        self.router.scheduler.eject("e0", "liveness")
        with patch.object(self.router.engines, "healthy", new=AsyncMock()) as healthy:
            self.assertEqual(await readmit(self.router, 0), [])
        healthy.assert_not_awaited()
        self.assertEqual(self.router.scheduler.draining, {"e0", "e3"})
        self.assertTrue(self.router.lifecycle_blocked)

    async def test_residency_refreshes_on_its_own_interval(self):
        """Monitoring passes leave residency to its own loop at the monitor interval."""
        self.router.cfg.monitor_interval_s = 0.02
        refreshed = []

        async def refresh(client):
            refreshed.append(self.router._clock())

        with patch.object(self.router.residency, "refresh", new=refresh):
            await monitor_once(self.router)
            self.assertEqual(refreshed, [])
            follow = asyncio.create_task(monitoring.residency_loop(self.router))
            await asyncio.sleep(0.15)
            follow.cancel()
            with suppress(asyncio.CancelledError):
                await follow
        self.assertGreaterEqual(len(refreshed), 3)
        self.assertLessEqual(len(refreshed), 8)
