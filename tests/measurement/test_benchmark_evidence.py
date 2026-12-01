"""Integrate the evidence collector with a live local runner and fake telemetry."""

import hashlib
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from narwhal.deployment.reconcile import counter_deltas, metric_values, reconcile
from tools.measurement import benchmark_evidence, benchmark_runner
from tools.measurement.rows import client_row

CLIENT = """
import json, pathlib, sys, urllib.request
base, directory, mode, model = sys.argv[1:]
rows = []
if mode == 'warmup':
    urllib.request.urlopen(base + '/start/warmup').read()
    target = pathlib.Path(directory) / 'client'
    target.mkdir()
    (target / 'warmup.json').write_text(json.dumps(
        {'client_rid': 'warmup', 'sent': True, 'outcome': 'completed'}))
if mode == 'aiperf':
    urllib.request.urlopen(base + '/start/a').read()
    target = pathlib.Path(directory) / 'aiperf'
    target.mkdir()
    record = {'metadata': {'x_request_id': 'a', 'benchmark_phase': 'profiling',
                           'was_cancelled': False},
              'metrics': {'request_latency': {'value': 1.0, 'unit': 'ms'}}, 'error': None}
    (target / 'profile_export.jsonl').write_text(json.dumps(record) + '\\n')
    sys.exit()
for name in ('a', 'b') if mode == 'restart' else ('a',):
    if name == 'b':
        urllib.request.urlopen(base + '/restart').read()
    urllib.request.urlopen(base + '/start/' + name).read()
    rows.append({'client_rid': name, 'sent': True, 'outcome': 'completed'})
target = pathlib.Path(directory) / 'client'
target.mkdir(exist_ok=True)
(target / 'requests.jsonl').write_text(''.join(json.dumps(row) + '\\n' for row in rows))
(target / 'summary.json').write_text(json.dumps({'completed_rps_including_drain': 1.25}))
"""


class CounterDeltaTests(unittest.TestCase):
    def test_a_sample_across_a_router_restart_counts_for_neither_run(self):
        def sample(run, offered, after=None):
            return {
                "at": "t",
                "state": {"journal_run": run},
                "router_metrics": f"narwhal_offered_total {offered}\n",
                "journal_run_after": after or run,
            }

        deltas, diagnostics = counter_deltas(
            [
                sample("run-a", 0),
                sample("run-a", 1),
                sample("run-a", 0, "run-b"),
                sample("run-b", 0),
            ]
        )
        self.assertEqual(deltas["run-a"]["narwhal_offered_total"], 1)
        self.assertEqual(diagnostics, [])

    def test_event_loop_busy_counter_reports_a_float_delta(self):
        busy = "narwhal_event_loop_busy_seconds_total"
        self.assertEqual(metric_values(f"{busy} 1.5\n")[busy], 1.5)
        deltas, diagnostics = counter_deltas(
            [
                {"at": "t0", "state": {"journal_run": "run-a"}, "router_metrics": f"{busy} 1.5\n"},
                {"at": "t1", "state": {"journal_run": "run-a"}, "router_metrics": f"{busy} 4.25\n"},
            ]
        )
        self.assertEqual(deltas["run-a"][busy], 2.75)
        self.assertIsInstance(deltas["run-a"][busy], float)
        self.assertEqual(diagnostics, [])

    def test_a_counter_absent_from_every_sample_raises_no_diagnostic(self):
        deltas, diagnostics = counter_deltas(
            [
                {
                    "at": t,
                    "state": {"journal_run": "run-a"},
                    "router_metrics": f"narwhal_offered_total {n}\n",
                }
                for t, n in (("t0", 0), ("t1", 2))
            ]
        )
        self.assertNotIn("narwhal_event_loop_busy_seconds_total", deltas["run-a"])
        self.assertEqual(diagnostics, [])


# Every outcome counter a router exports, at 0.
ZERO = dict.fromkeys(
    (
        "narwhal_offered_total",
        "narwhal_served_total",
        "narwhal_failed_total",
        "narwhal_refused_total",
        "narwhal_rejected_total",
        "narwhal_expired_total",
        "narwhal_invalid_requests_total",
        "narwhal_cancelled_total",
    ),
    0,
)


class StandbyRefusalReconcileTests(unittest.TestCase):
    """A standby's refusal, retried on the primary, reconciles with its own counter."""

    def sample(self, run, at, counters):
        metrics = "".join(f"{name} {value}\n" for name, value in counters.items())
        return {
            "at": at,
            "monotonic": float(at),
            "state": {"journal_run": run},
            "router_metrics": metrics,
        }

    def reconcile(self, standby_counters):
        clients = [{"client_rid": rid, "sent": True, "outcome": "completed"} for rid in "ab"]
        journal = [
            {"run": "primary", "client_rid": "a", "terminal": "completed"},
            {"run": "primary", "client_rid": "b", "terminal": "completed"},
            # The load balancer tried the restarted standby first, then retried on the primary.
            {
                "run": "standby",
                "client_rid": "a",
                "terminal": "rejected",
                "reason": "not_ready",
                "standby_refusal": True,
            },
        ]
        zero = ZERO
        primary = {**ZERO, "narwhal_offered_total": 2, "narwhal_served_total": 2}
        samples = [
            self.sample("primary", 0, zero),
            self.sample("standby", 0, {**zero, "narwhal_standby_refusals_total": 0}),
            self.sample("primary", 1, primary),
            self.sample("standby", 1, standby_counters),
        ]
        return reconcile("p1", clients, journal, samples, 1.0)

    def test_a_standby_refusal_matches_its_counter_and_no_client_request(self):
        counted_apart = {**ZERO, "narwhal_standby_refusals_total": 1}
        result = self.reconcile(counted_apart)
        self.assertEqual(result["diagnostics"], [])
        self.assertEqual(result["journal"]["terminal"], 2)

    def test_a_refusal_counted_as_a_client_request_is_a_mismatch(self):
        counted = {
            **ZERO,
            "narwhal_offered_total": 1,
            "narwhal_rejected_total": 1,
            "narwhal_standby_refusals_total": 0,
        }
        kinds = {
            (item["kind"], item.get("metric")) for item in self.reconcile(counted)["diagnostics"]
        }
        self.assertIn(("counter_mismatch", "narwhal_offered_total"), kinds)
        self.assertIn(("counter_mismatch", "narwhal_standby_refusals_total"), kinds)


class ScrapeGapTests(unittest.TestCase):
    def test_a_gap_over_two_and_a_half_intervals_is_reported(self):
        samples = [
            {"at": f"t{at}", "monotonic": at, "state": {"journal_run": "run-a"}}
            for at in (0.0, 1.0, 3.5, 6.1)
        ]
        result = reconcile("p1", [], [], samples, 1.0)
        gaps = [
            (item["from"], item["to"])
            for item in result["diagnostics"]
            if item["kind"] == "scrape_interval_gap"
        ]
        self.assertEqual(gaps, [("t3.5", "t6.1")])


class ClientRowTests(unittest.TestCase):
    def record(self, error=None, *, phase="profiling", cancelled=False):
        return {
            "metadata": {
                "x_request_id": "rid-1",
                "benchmark_phase": phase,
                "was_cancelled": cancelled,
            },
            "metrics": {},
            "error": error,
        }

    def test_aiperf_records_map_to_client_rows(self):
        cases = [
            (self.record(), "completed", False),
            (self.record({"code": 429, "type": "Too Many Requests"}), "http_429", False),
            (self.record({"type": "ClientConnectorError"}), "ClientConnectorError", False),
            (self.record(cancelled=True), "cancelled", False),
            (self.record(phase="warmup"), "completed", True),
        ]
        for record, outcome, warmup in cases:
            self.assertEqual(
                client_row(record),
                {
                    "client_rid": "rid-1",
                    "sent": True,
                    "outcome": outcome,
                    "benchmark_warmup": warmup,
                },
            )

    def test_load_trial_rows_pass_through(self):
        row = {"client_rid": "a", "sent": False, "outcome": "client_schedule_miss"}
        self.assertIs(client_row(row), row)


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.journal = self.root / "journal.jsonl"
        self.journal.write_text("")
        (self.root / "fleet.json").write_text('{"fleet":"test"}')
        (self.root / "profiles.json").write_text('{"profiles":"test"}')
        self.run_id = "run-a"
        self.offered = 0
        self.served = 0
        self.flips = 0
        self.flip_history = []
        self.pools = {"prefill": ["e0"], "decode": ["e1"]}
        self.missing_journal = False
        self.fail_engine = False
        # Engine scrapes so far. Each sample ends with one, so the count marks finished samples.
        self.scrapes = 0
        self.scraped = threading.Condition()
        outer = self

        def sampled_after_change():
            # The sample in flight may have read the router before the change. The next one reads it
            # all after. Holding the reply gives every run its own samples.
            with outer.scraped:
                target = outer.scrapes + 2
                outer.scraped.wait_for(lambda: outer.scrapes >= target, timeout=30)

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                status = 200
                if self.path == "/ready":
                    body = {"status": "ready"}
                elif self.path == "/v1/models":
                    body = {"data": [{"id": "test-model"}]}
                elif self.path == "/narwhal/state":
                    body = {
                        "journal_run": outer.run_id,
                        "admission": {
                            "inflight": 0,
                            "queued": 0,
                            "waiting_prefill": 0,
                            "waiting_decode": 0,
                        },
                        "serving": {"http_retained": 0},
                        "resident": {"e0": {"prefill": 0, "decode": 0}},
                        "pools": outer.pools,
                        "flips": outer.flip_history,
                    }
                elif self.path == "/metrics":
                    body = (
                        "\n".join(
                            f"{name} {value}"
                            for name, value in {
                                "narwhal_offered_total": outer.offered,
                                "narwhal_served_total": outer.served,
                                "narwhal_failed_total": 0,
                                "narwhal_refused_total": 0,
                                "narwhal_rejected_total": 0,
                                "narwhal_expired_total": 0,
                                "narwhal_invalid_requests_total": 0,
                                "narwhal_cancelled_total": 0,
                                'narwhal_flips_total{to="prefill",by="reactive"}': outer.flips,
                            }.items()
                        )
                        + "\n"
                    )
                elif self.path == "/engine-metrics":
                    status = 503 if outer.fail_engine else 200
                    body = "engine_running_requests 0\n"
                    with outer.scraped:
                        outer.scrapes += 1
                        outer.scraped.notify_all()
                elif self.path == "/restart":
                    outer.run_id = "run-b"
                    outer.offered = 0
                    outer.flips = 0
                    outer.flip_history = []
                    sampled_after_change()
                    body = {"ok": True}
                elif self.path.startswith("/start/"):
                    name = self.path.rsplit("/", 1)[1]
                    outer.offered += 1
                    outer.served += 1
                    if name == "a":
                        outer.flips += 1
                        outer.pools = {"prefill": ["e1"], "decode": ["e0"]}
                        outer.flip_history = [
                            {"at": 1.0, "iid": "e1", "to": "prefill", "by": "reactive"}
                        ]
                    if not outer.missing_journal:
                        with outer.journal.open("a") as file:
                            file.write(
                                json.dumps(
                                    {
                                        "run": outer.run_id,
                                        "client_rid": name,
                                        "terminal": "completed",
                                    }
                                )
                                + "\n"
                            )
                    sampled_after_change()
                    body = {"ok": True}
                else:
                    status, body = 404, {"error": "unknown path"}
                data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.worker = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self.worker.start()
        self.addCleanup(self.worker.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def execute(self, mode="normal", *, external_client=False):
        client_dir = self.root / "external-client" if external_client else "{point_dir}"
        if external_client:
            client_dir.mkdir()
        client_records = (
            {"client_records": "{point_dir}/aiperf/profile_export.jsonl"}
            if mode == "aiperf"
            else {}
        )
        plan = {
            "schema": 1,
            "evidence": {
                "journal_path": str(self.journal),
                "fleet_path": str(self.root / "fleet.json"),
                "profiles_path": str(self.root / "profiles.json"),
                "sample_interval_s": 0.05,
                "engine_metrics_urls": {"e0": self.base + "/engine-metrics"},
                **(
                    {"client_records": str(client_dir / "client/requests.jsonl")}
                    if external_client
                    else client_records
                ),
                "identity": {
                    "narwhal_revision": "test-revision",
                    "model_id": "test-model",
                    "benchmark_client_version": "test-client",
                    "engine_image": "private.registry/engine:test",
                    "engine_version": "test",
                    "checkpoint_revision": "test-checkpoint",
                    "gpu_shape": "test-gpu",
                    "gpu_allocation": "2",
                    "initial_role_split": "1P/1D",
                },
            },
            "points": [
                {
                    "id": "point-a",
                    "workload": {"rate_rps": 1, "requests": 2 if mode == "restart" else 1},
                    "client_argv": [
                        sys.executable,
                        "-c",
                        CLIENT,
                        "{base}",
                        str(client_dir),
                        mode,
                        "{model}",
                    ],
                    "client_timeout_s": 5,
                    "drain_timeout_s": 2,
                }
            ],
        }
        plan_path = self.root / "plan.json"
        plan_path.write_text(json.dumps(plan))
        out = self.root / "run"
        # Stamp the samples exactly one interval apart, so a loaded host shows no scrape gap.
        interval = plan["evidence"]["sample_interval_s"]
        ticks = (n * interval for n in count())
        clock = SimpleNamespace(monotonic=lambda: next(ticks))
        with patch.object(benchmark_evidence, "time", clock):
            status = benchmark_runner.main(
                [
                    "--base",
                    self.base,
                    "--model",
                    "test-model",
                    "--plan",
                    str(plan_path),
                    "--out",
                    str(out),
                ]
            )
        return status, json.loads((out / "point-a/evidence.json").read_text()), out

    def test_role_change_and_counts_are_reconciled(self):
        status, evidence, out = self.execute()
        self.assertEqual(status, 0)
        self.assertEqual(evidence["diagnostics"], [])
        self.assertEqual(evidence["journal"]["outcomes"], {"completed": 1})
        self.assertEqual(evidence["counter_deltas_by_run"]["run-a"]["narwhal_offered_total"], 1)
        self.assertTrue(any("flip" in item for item in evidence["role_timeline"]))
        point = out / "point-a"
        records = point / "client/requests.jsonl"
        self.assertEqual(
            evidence["retained_client_files"],
            {"records": "client/requests.jsonl", "summary": "client/summary.json"},
        )
        self.assertEqual(
            evidence["file_digests"]["client_records"],
            hashlib.sha256(records.read_bytes()).hexdigest(),
        )
        self.assertFalse((point / "client-rows.json").exists())
        self.assertFalse((point / "client-records.snapshot.jsonl").exists())
        shareable = (out / "point-a/summary.shareable.json").read_text()
        self.assertNotIn(self.base, shareable)
        self.assertNotIn("private.registry", shareable)
        self.assertEqual(
            json.loads(shareable)["performance"]["completed_rps_including_drain"], 1.25
        )

    def test_two_runs_use_separate_counter_boundaries(self):
        status, evidence, _ = self.execute("restart")
        self.assertEqual(status, 0)
        self.assertEqual(evidence["diagnostics"], [])
        self.assertEqual(evidence["journal"]["runs"], ["run-a", "run-b"])
        self.assertEqual(evidence["counter_deltas_by_run"]["run-a"]["narwhal_offered_total"], 1)
        self.assertEqual(evidence["counter_deltas_by_run"]["run-b"]["narwhal_offered_total"], 1)
        self.assertEqual(evidence["counter_deltas_by_run"]["run-b"]["narwhal_served_total"], 1)

    def test_warmup_is_reconciled_but_excluded_from_measured_counts(self):
        status, evidence, _ = self.execute("warmup")
        self.assertEqual(status, 0)
        self.assertEqual(evidence["diagnostics"], [])
        self.assertEqual(evidence["client"]["sent"], 2)
        self.assertEqual(evidence["client"]["warmup_sent"], 1)
        self.assertEqual(evidence["client"]["measured_sent"], 1)
        self.assertEqual(evidence["journal"]["terminal"], 2)

    def test_external_client_files_are_snapshotted_and_bound_to_evidence(self):
        status, evidence, out = self.execute("warmup", external_client=True)
        self.assertEqual(status, 0)
        self.assertEqual(evidence["diagnostics"], [])
        self.assertEqual(evidence["client"]["warmup_sent"], 1)
        point = out / "point-a"
        for name, snapshot, source in (
            ("records", "client-records.snapshot.jsonl", "requests.jsonl"),
            ("warmup", "client-warmup.snapshot.json", "warmup.json"),
            ("summary", "client-summary.snapshot.json", "summary.json"),
        ):
            retained = point / snapshot
            self.assertEqual(evidence["retained_client_files"][name], snapshot)
            self.assertEqual(
                retained.read_bytes(), (self.root / "external-client/client" / source).read_bytes()
            )
            self.assertEqual(
                evidence["file_digests"][f"client_{name}"],
                hashlib.sha256(retained.read_bytes()).hexdigest(),
            )
            self.assertEqual(retained.stat().st_mode & 0o777, 0o600)
        self.assertFalse((point / "client-rows.json").exists())

    def test_aiperf_records_reconcile_with_the_journal(self):
        status, evidence, _ = self.execute("aiperf")
        self.assertEqual(status, 0)
        self.assertEqual(evidence["diagnostics"], [])
        self.assertEqual(evidence["client"]["outcomes"], {"completed": 1})
        self.assertEqual(evidence["journal"]["outcomes"], {"completed": 1})
        self.assertEqual(
            evidence["retained_client_files"], {"records": "aiperf/profile_export.jsonl"}
        )

    def test_discrepancy_and_scrape_gap_are_tied_to_point(self):
        self.missing_journal = True
        self.fail_engine = True
        _, evidence, _ = self.execute()
        kinds = {item["kind"] for item in evidence["diagnostics"]}
        self.assertIn("client_journal_count", kinds)
        self.assertIn("scrape_error", kinds)
        self.assertTrue(all(item.get("point") == "point-a" for item in evidence["diagnostics"]))
