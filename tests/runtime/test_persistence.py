"""Check handoff restoration and journal persistence under storage failures."""

import asyncio
import copy
import json
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from narwhal.observability.journal import RunJournal
from narwhal.observability.metrics.render import render
from narwhal.runtime import state
from narwhal.runtime.lifecycle.records import LifecycleError
from narwhal.serving.app import create_app
from narwhal.types import Role
from tests.fixtures import fleet


class HandoffTests(unittest.IsolatedAsyncioTestCase):
    """Real routers restore local handoffs with synthetic engine identities."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.cfg = fleet(self.root)
        self.cfg.engines[0] = replace(self.cfg.engines[0], pin=True)
        self.router = create_app(self.cfg).state.router
        self.addAsyncCleanup(self.router.engines.aclose)
        self.router.lifecycle.process_starts = {"e0": 100, "e3": 100}
        self.doc = state.snapshot(self.router)
        self.path = self.root / "handoff.json"

    def test_atomic_round_trip_and_failed_replace_cleanup(self):
        """Failed replacement preserves the previous handoff and removes its temporary file."""
        state.write(self.path, self.doc)
        self.assertEqual(state.load(self.path), self.doc)
        before = self.path.read_bytes()
        with (
            patch("narwhal.runtime.state.os.replace", side_effect=OSError("disk")),
            self.assertRaisesRegex(OSError, "disk"),
        ):
            state.write(self.path, {**self.doc, "run": "next"})
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.root.glob(".*.tmp")), [])

    async def test_a_slow_disk_never_stalls_the_event_loop_or_reorders_handoffs(self):
        # A new primary writes its handoff, with an fsync, several times a second. The write must
        # not saturate the event loop, which would answer 429 "router saturated: loop lag 1.49s".
        written = []
        real = state.write

        def slow(path, doc):
            time.sleep(0.5)
            real(path, doc)
            written.append(doc["run"])

        ticks = 0

        async def ticking():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        ticker = asyncio.create_task(ticking())
        with patch.object(state, "write", side_effect=slow):
            await state.publish(self.router)
        ticker.cancel()
        self.assertGreater(ticks, 20)
        self.assertEqual(state.load(self.router.cfg.state_path)["run"], self.doc["run"])
        # A write the event loop took earlier never replaces a later one.
        handoffs = state.writer(self.router)
        early, late = handoffs.take(), handoffs.take()
        handoffs.write(late, {**self.doc, "run": "late"})
        handoffs.write(early, {**self.doc, "run": "early"})
        self.assertEqual(state.load(self.router.cfg.state_path)["run"], "late")
        self.assertEqual(written, [self.doc["run"]])

    def test_missing_and_torn_files_return_an_absent_handoff(self):
        """Read recovery treats missing, truncated and invalid-UTF8 files as absent."""
        self.assertIsNone(state.load(self.path))
        for content in (b"{", b"\xff"):
            self.path.write_bytes(content)
            self.assertIsNone(state.load(self.path))

    def test_restore_preserves_pins_counters_and_ejection(self):
        """Configured pins survive restoration while cumulative counters and holds transfer."""
        doc = copy.deepcopy(self.doc)
        doc["roles"] = {"e0": "decode", "e3": "prefill", "stale": "invalid"}
        doc["counters"] = {
            "offered": 30,
            "unsized_offered": 2,
            "served": 8,
            "slo_met": 7,
            "expired": 3,
            "invalid_requests": 1,
            "failed": 2,
            "unserved": 3,
            "refused": 4,
            "rejected": 5,
            "cancelled": 6,
        }
        doc["ejected"] = ["e3"]
        doc["inference_sources"] = {"e3": ["e0"]}
        report = state.apply(self.router, doc)
        self.assertTrue(report.applied)
        self.assertEqual(self.router.monitor.instances["e0"].role, Role.PREFILL)
        self.assertEqual(self.router.monitor.instances["e3"].role, Role.PREFILL)
        self.assertEqual(
            (
                self.router.offered,
                self.router.unsized_offered,
                self.router.served,
                self.router.slo_met,
                self.router.expired,
                self.router.invalid_requests,
                self.router.failed,
                self.router.refused,
                self.router.rejected,
                self.router.cancelled,
            ),
            (30, 2, 8, 7, 3, 1, 2, 4, 5, 6),
        )
        self.assertIn("e3", self.router.scheduler.ejected)
        self.assertEqual(self.router.verifier.sources["e3"], {"e0"})

    def test_restore_keeps_reason_counts_summing_to_their_totals(self):
        """Saved reasons transfer, and counts a handoff leaves unexplained stay unclassified."""
        self.router.outcome_reasons["failed"]["engine_error"] = 2
        self.router.outcome_reasons["refused"]["prompt"] = 1
        self.router.failed, self.router.refused = 2, 1
        doc = state.snapshot(self.router)
        doc["counters"]["rejected"] = 3
        replacement = create_app(self.cfg).state.router
        self.addAsyncCleanup(replacement.engines.aclose)
        self.assertTrue(state.apply(replacement, doc).applied)
        self.assertEqual(replacement.outcome_reasons["failed"], {"engine_error": 2})
        self.assertEqual(replacement.outcome_reasons["refused"], {"prompt": 1})
        self.assertEqual(replacement.outcome_reasons["rejected"], {"unclassified": 3})
        self.assertEqual(replacement.outcome_reasons["expired"], {})
        metrics = replacement.state()["outcome_reasons"]["rejected"]
        self.assertEqual((metrics["unclassified"], metrics["not_ready"]), (3, 0))

    def test_metrics_count_this_process_across_a_takeover(self):
        """/metrics leaves out adopted totals, so a counter neither jumps nor falls at takeover."""
        source = create_app(self.cfg).state.router
        self.addAsyncCleanup(source.engines.aclose)
        source.lifecycle.process_starts = {"e0": 100, "e3": 100}
        source.offered, source.served, source.failed, source.rejected = 201_439, 201_000, 39, 400
        source.outcome_reasons["failed"]["no_engine"] = 39
        source.outcome_reasons["rejected"]["inflight_limit"] = 400
        source.scheduler.unserved = 12
        doc = state.snapshot(source)
        # Expiries the handoff gives no reason for, and a reason this release does not export.
        doc["counters"]["expired"] = 4
        doc["counters"]["failed"] = 40
        doc["outcome_reasons"]["failed"]["retired_reason"] = 1
        doc["demand_risk"] = {
            "kind": "first_token_timeout",
            "age_s": 1.0,
            "events": {"first_token_timeout": 2},
        }
        # The standby answered three requests with a not-ready refusal before it took over.
        self.router.offered = self.router.rejected = 3
        self.router.outcome_reasons["rejected"]["not_ready"] = 3

        def metrics() -> str:
            router = self.router
            return render(router.state(), router.ttft, router.tpot, adopted=router.adopted)

        def sample(name: str) -> float:
            lines = metrics().splitlines()
            return sum(float(line.rsplit(" ", 1)[1]) for line in lines if line.startswith(name))

        self.assertTrue(state.apply(self.router, doc).applied)
        self.assertEqual((self.router.offered, self.router.state()["offered"]), (201_439, 201_439))
        self.assertEqual(self.router.outcome_reasons["expired"], {"unclassified": 4})
        self.assertEqual(sample("narwhal_offered_total"), 3)
        self.assertEqual(sample('narwhal_rejected_total{reason="not_ready"}'), 3)
        self.assertEqual(sample('narwhal_rejected_total{reason="inflight_limit"}'), 0)
        self.assertEqual(sample("narwhal_failed_total"), 0)
        self.assertEqual(sample("narwhal_unserved_total"), 0)
        self.assertEqual(sample("narwhal_expired_total"), 0)
        # This process has counted no unclassified expiry or retired failure of its own.
        self.assertNotIn('reason="unclassified"', metrics())
        self.assertNotIn('reason="retired_reason"', metrics())
        # The adopted risk events stay out until this process records one.
        self.assertNotIn("narwhal_demand_evidence_risk_events_total", metrics())
        self.router.controller.safety.note_risk_event("first_token_timeout")
        self.assertEqual(
            sample('narwhal_demand_evidence_risk_events_total{kind="first_token_timeout"}'), 1
        )
        self.router.offered += 2
        self.router.served += 2
        self.assertEqual((sample("narwhal_offered_total"), sample("narwhal_served_total")), (5, 2))
        # The next handoff still carries the deployment totals.
        self.assertEqual(state.snapshot(self.router)["counters"]["offered"], 201_441)

    def test_a_restored_suspect_stays_live_while_it_alone_serves_its_role(self):
        for pinned, ejected in ((True, False), (False, True)):
            with self.subTest(pinned=pinned):
                root = self.root / f"pinned-{pinned}"
                root.mkdir()
                cfg = fleet(root)
                cfg.engines = [replace(spec, pin=pinned) for spec in cfg.engines]
                source, target = (create_app(cfg).state.router for _ in range(2))
                for router in (source, target):
                    self.addAsyncCleanup(router.engines.aclose)
                    router.lifecycle.process_starts = {"e0": 100, "e3": 100}
                source.scheduler.inference_suspects.add("e3")
                source.verifier.sources["e3"] = {"e0"}
                doc = state.snapshot(source)
                self.assertEqual(doc["ejected"], [])
                self.assertTrue(state.apply(target, doc).applied)
                self.assertIn("e3", target.scheduler.inference_suspects)
                self.assertEqual("e3" in target.scheduler.ejected, ejected)

    def test_restore_rejects_fleet_policy_and_identity_gaps(self):
        """An incompatible handoff leaves the replacement router's counters untouched."""
        for kind in ("absent", "fleet", "policy", "identity"):
            doc = copy.deepcopy(self.doc)
            doc["counters"]["served"] = 99
            if kind == "absent":
                doc = None
            elif kind == "fleet":
                doc["engines"] = ["e0"]
                doc["lifecycle"]["process_starts"] = {"e0": 100}
            elif kind == "policy":
                doc["lifecycle"]["engine_restart_policy"] = "whole_wave"
            else:
                doc["lifecycle"]["process_starts"] = {}
            with self.subTest(kind=kind):
                self.assertFalse(state.apply(self.router, doc).applied)
                self.assertEqual(self.router.served, 0)

    def test_handoff_validation_rejects_malformed_identity_and_risk(self):
        """Invalid handoff fields raise ValueError."""
        for section, field, value in (
            (None, "epoch", True),
            (None, "holder", 1),
            ("lifecycle", "records", [None]),
            ("lifecycle", "wave_id", 1),
            ("lifecycle", "process_starts", {"e0": float("nan")}),
            (None, "inference_sources", {"e0": ["stale"]}),
            (None, "demand_risk", {"kind": "failure", "age_s": -1, "events": {}}),
            (None, "demand_risk", {"kind": "failure", "age_s": 0, "events": {"failure": True}}),
        ):
            doc = copy.deepcopy(self.doc)
            (doc if section is None else doc[section])[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                state.validate(doc)

    def test_drain_rejects_unknown_incomplete_wave_and_invalid_deadlines(self):
        """Lifecycle actions validate their engine set before creating holds."""
        for engines, wave, deadline in (
            (["stale"], False, 1),
            ([], False, 1),
            (["e0"], True, 1),
            (["e0"], False, 0),
            (["e0"], False, float("nan")),
        ):
            with self.subTest(engines=engines, wave=wave, deadline=deadline):
                with self.assertRaises(LifecycleError):
                    self.router.lifecycle.begin(engines, wave=wave, deadline_s=deadline)
                self.assertEqual(self.router.lifecycle.records, {})

    def test_blocked_identity_capture_can_retry_the_same_drain(self):
        """Recording a process identity lets an idle engine finish draining."""
        lifecycle = self.router.lifecycle
        self.assertTrue(lifecycle.begin(["e3"], wave=False, deadline_s=10))
        lifecycle.record_old_identity("e3", None, "identity unavailable")
        self.assertEqual(lifecycle.records["e3"].state, "blocked")
        self.assertFalse(lifecycle.begin(["e3"], wave=False, deadline_s=10))
        lifecycle.record_old_identity("e3", 100)
        self.assertEqual(lifecycle.records["e3"].state, "drained")


class JournalTests(unittest.TestCase):
    """RunJournal appends versioned request records."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_appended_sessions_keep_distinct_run_ids_and_contracts(self):
        """Each writer stamps provenance and tags its own request rows."""
        path = self.root / "journal.jsonl"
        for run in ("first", "second"):
            journal = RunJournal(path, run=run)
            journal.write({"rid": "before-open"})
            journal.open()
            journal.write({"rid": run})
            journal.close()
            journal.close()
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        self.assertEqual(len(rows), 4)
        self.assertEqual([rows[1]["run"], rows[3]["run"]], ["first", "second"])
        self.assertEqual(rows[1]["schema"], "narwhal.journal")
