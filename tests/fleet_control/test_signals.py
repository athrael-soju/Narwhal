"""Fleet signals for the console status strip and the service's Prometheus metrics."""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
import unittest
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from narwhal.fleet_control.app import create_app
from narwhal.fleet_control.config import (
    ConfigError,
    ControlConfig,
    Hook,
    RouterEndpoint,
    load_config,
    scrape_token,
)
from narwhal.fleet_control.engines import EngineActions, engine_routes
from narwhal.fleet_control.jobs import Job
from narwhal.fleet_control.service import ControlService
from narwhal.fleet_control.signals import FleetSignals, alerts_query, metrics, signal_routes

ROOT = Path(__file__).resolve().parents[2]
FLEET = ROOT / "tests/data/fleet.json"
TOKEN = "fake-control-token-" + "0" * 24
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
ROUTER = "http://router.invalid:8000"
PROMETHEUS = "http://prometheus.invalid:9090"
STAMP = "2026-01-02T03:04:05+00:00"
STAMP_MS = 1767323045000


class Waiting:
    """A load-job runner whose jobs run until stopped."""

    def validate(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        return params

    async def run(self, job: Job) -> Mapping[str, Any]:
        await asyncio.Event().wait()
        return {}


def selects(query: str, labels: Mapping[str, str]) -> bool:
    """Whether the label matchers of the selector `query` select a series with `labels`."""
    selector = query[query.index("{") + 1 : query.rindex("}")]
    for name, op, value in re.findall(r'(\w+)(=~|!~|!=|=)"([^"]*)"', selector):
        found = labels.get(name, "")
        matched = re.fullmatch(value, found) is not None if "~" in op else found == value
        if matched != (op in ("=", "=~")):
            return False
    return True


class FakeBackends:
    """Answer the router's readiness route and Prometheus's instant query route."""

    def __init__(self) -> None:
        self.ready = 200
        self.alerts: Any = {"status": "success", "data": {"resultType": "vector", "result": []}}
        self.queries: list[str] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "router.invalid" and request.url.path == "/ready":
            reason = "ready" if self.ready == 200 else "draining"
            return httpx.Response(self.ready, json={"reason": reason})
        if request.url.host == "prometheus.invalid" and request.url.path == "/api/v1/query":
            self.queries.append(request.url.params["query"])
            if isinstance(self.alerts, int):
                return httpx.Response(self.alerts, text="unavailable")
            answer = json.loads(json.dumps(self.alerts))
            # Prometheus answers with the series the query's matchers select.
            if "result" in answer.get("data", {}):
                answer["data"]["result"] = [
                    item
                    for item in answer["data"]["result"]
                    if selects(request.url.params["query"], item["metric"])
                ]
            return httpx.Response(200, json=answer)
        return httpx.Response(404)


class SignalCase(unittest.IsolatedAsyncioTestCase):
    prometheus: str | None = None

    async def asyncSetUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        config = ControlConfig(
            FLEET,
            {"restore": Hook("restore", ("true",))},
            runs_dir=Path(folder.name) / "runs",
            router=RouterEndpoint(ROUTER, 5.0),
            prometheus_url=self.prometheus,
        )
        self.service = ControlService(
            config, runner=Waiting(), env={"PATH": "/usr/bin:/bin"}, now=lambda: NOW
        )
        self.backends = FakeBackends()
        signals = FleetSignals(self.service, transport=httpx.MockTransport(self.backends.handle))
        app = create_app(self.service, TOKEN, routers=[signal_routes(signals)])
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://c")
        self.addAsyncCleanup(self.client.aclose)
        self.auth = {"authorization": f"Bearer {TOKEN}"}

    async def fleet(self) -> dict[str, Any]:
        response = await self.client.get("/api/fleet", headers=self.auth)
        self.assertEqual(response.status_code, 200)
        body: dict[str, Any] = response.json()
        return body


class FleetSignalTests(SignalCase):
    async def test_the_router_readiness_is_reported_without_prometheus(self) -> None:
        self.assertEqual(
            await self.fleet(),
            {
                "router": {"path": "/ready", "ready": True, "status_code": 200, "reason": "ready"},
                "alerts": None,
            },
        )
        self.backends.ready = 503
        router = (await self.fleet())["router"]
        self.assertFalse(router["ready"])
        self.assertEqual((router["status_code"], router["reason"]), (503, "draining"))

    async def test_both_routes_require_the_token(self) -> None:
        for path in ("/api/fleet", "/metrics"):
            with self.subTest(path=path):
                self.assertEqual((await self.client.get(path)).status_code, 401)


class PairReadinessTests(unittest.IsolatedAsyncioTestCase):
    """With `router.urls`, the fleet is ready when one router of the pair is ready."""

    def answer(self, request: httpx.Request) -> httpx.Response:
        status, body = self.ready[request.url.host]
        return httpx.Response(status, json=body)

    async def readiness(self) -> dict[str, Any]:
        with tempfile.TemporaryDirectory() as folder:
            config = ControlConfig(
                FLEET,
                {},
                runs_dir=Path(folder) / "runs",
                router=RouterEndpoint(urls=("http://a.invalid:8000", "http://b.invalid:8000")),
            )
            service = ControlService(config, env={}, now=lambda: NOW)
            signals = FleetSignals(service, transport=httpx.MockTransport(self.answer))
            return await signals.router()

    async def test_the_ready_router_answers_for_the_pair(self) -> None:
        self.ready = {
            "a.invalid": (503, {"reason": "shadowing", "control_ready": False}),
            "b.invalid": (200, {"reason": "", "status": "ready", "control_ready": True}),
        }
        router = await self.readiness()
        self.assertEqual((router["ready"], router["status_code"]), (True, 200))

    async def test_the_controlling_router_gives_the_reason_when_none_is_ready(self) -> None:
        self.ready = {
            "a.invalid": (503, {"reason": "shadowing", "control_ready": False}),
            "b.invalid": (503, {"reason": "no available engines", "control_ready": True}),
        }
        router = await self.readiness()
        self.assertFalse(router["ready"])
        self.assertEqual(router["reason"], "no available engines")


class ScrapeTokenTests(SignalCase):
    """Prometheus scrapes with a token derived from the control token, which reads `/metrics`
    and changes nothing."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.engines = EngineActions(self.service, transport=httpx.MockTransport(self.unexpected))
        signals = FleetSignals(self.service, transport=httpx.MockTransport(self.backends.handle))
        app = create_app(
            self.service, TOKEN, routers=[signal_routes(signals), engine_routes(self.engines)]
        )
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://c")
        self.addAsyncCleanup(self.client.aclose)
        self.scrape = {"authorization": f"Bearer {scrape_token(TOKEN)}"}

    def unexpected(self, request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"a refused request reached {request.url}")

    async def test_the_scrape_token_reads_metrics_and_nothing_else(self) -> None:
        self.assertEqual((await self.client.get("/metrics", headers=self.scrape)).status_code, 200)
        refused = [
            ("POST", "/api/engines/join", {"iid": "e9", "url": "http://attacker.invalid:8000"}),
            ("POST", "/api/engines/e0/join", None),
            ("POST", "/api/engines/e0/leave", {}),
            ("POST", "/api/engines/e0/drain", {}),
            ("POST", "/api/engines/e0/readmit", {}),
            ("GET", "/api/engines", None),
            ("GET", "/api/fleet", None),
            ("POST", "/metrics", None),
        ]
        for method, path, body in refused:
            with self.subTest(method=method, path=path):
                response = await self.client.request(method, path, json=body, headers=self.scrape)
                self.assertEqual(response.status_code, 401, response.text)
        self.assertIsNone(self.service.session)

    async def test_the_control_token_still_reads_metrics(self) -> None:
        self.assertEqual((await self.client.get("/metrics", headers=self.auth)).status_code, 200)


class AlertSignalTests(SignalCase):
    prometheus = PROMETHEUS

    async def test_firing_alerts_are_listed_with_their_distinguishing_labels(self) -> None:
        self.backends.alerts["data"]["result"] = [
            {
                "metric": {
                    "__name__": "ALERTS",
                    "alertname": "NarwhalUnservedRising",
                    "alertstate": "firing",
                    "fleet": "default",
                    "severity": "warn",
                },
                "value": [1767323045, "1"],
            },
            {
                "metric": {
                    "__name__": "ALERTS",
                    "alertname": "NarwhalEngineDown",
                    "alertstate": "firing",
                    "fleet": "default",
                    "iid": "e1",
                    "instance": "10.0.0.1:8001",
                    "job": "engines",
                    "severity": "page",
                },
                "value": [1767323045, "1"],
            },
        ]
        alerts = (await self.fleet())["alerts"]
        self.assertEqual(self.backends.queries, [alerts_query("default")])
        self.assertEqual(
            alerts,
            {
                "firing": [
                    {"alertname": "NarwhalEngineDown", "labels": {"iid": "e1", "severity": "page"}},
                    {"alertname": "NarwhalUnservedRising", "labels": {"severity": "warn"}},
                ],
                "error": None,
            },
        )

    async def test_the_watchdog_and_other_fleets_alerts_are_left_out(self) -> None:
        def alert(name: str, severity: str, fleet: str) -> dict[str, Any]:
            labels = {"alertname": name, "alertstate": "firing", "severity": severity}
            return {"metric": {"__name__": "ALERTS", **labels, "fleet": fleet}, "value": [0, "1"]}

        # NarwhalWatchdog always fires, so a healthy fleet has no alert to show.
        self.backends.alerts["data"]["result"] = [
            alert("NarwhalWatchdog", "watchdog", "default"),
            alert("NarwhalEngineDown", "page", "other"),
            alert("NarwhalWatchdog", "watchdog", "other"),
        ]
        self.assertEqual((await self.fleet())["alerts"], {"firing": [], "error": None})
        self.backends.alerts["data"]["result"].append(alert("NarwhalErrorBurst", "warn", "default"))
        firing = (await self.fleet())["alerts"]["firing"]
        self.assertEqual(
            firing, [{"alertname": "NarwhalErrorBurst", "labels": {"severity": "warn"}}]
        )

    async def test_an_unavailable_prometheus_is_reported_and_not_counted(self) -> None:
        for answer in (503, {"status": "success"}):
            with self.subTest(answer=answer):
                self.backends.alerts = answer
                alerts = (await self.fleet())["alerts"]
                self.assertIsNone(alerts["firing"])
                self.assertTrue(alerts["error"])


class MetricsTests(SignalCase):
    async def scrape(self) -> str:
        response = await self.client.get("/metrics", headers=self.auth)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["content-type"].startswith("text/plain; version=0.0.4"))
        return response.text

    async def test_without_a_session_only_the_session_gauge_has_a_sample(self) -> None:
        samples = [line for line in (await self.scrape()).splitlines() if line[:1] != "#"]
        self.assertEqual(samples, ["narwhal_control_session_active 0"])

    async def test_attempted_actions_become_annotation_samples(self) -> None:
        await self.service.start_session()
        session = self.service.session
        assert session is not None
        record = self.service.store.record
        record(session, "engine.drain", {"engine": "e1", "deadline_s": 30}, STAMP, STAMP, "ok")
        record(session, "engine.stop", {"engine": "e2"}, STAMP, STAMP, "refused")
        overlay = {"overlay": {"serving": {}, "slo": {}}}
        record(session, "config.overlay", overlay, STAMP, STAMP, "failed")
        record(session, "job.complete", {"job": "job-001"}, STAMP, STAMP, "ok")
        record(session, "engine.pause", {"engine": 'e"1\\'}, STAMP, STAMP, "ok")
        lines = (await self.scrape()).splitlines()
        actions = [line for line in lines if line.startswith("narwhal_control_action_started_ms")]
        self.assertIn("narwhal_control_session_active 1", lines)
        self.assertEqual(
            actions,
            [
                f'narwhal_control_action_started_ms{{session="{session.id}",seq="2",'
                f'action="engine.drain",target="e1",outcome="ok",title="drain e1"}} {STAMP_MS}',
                f'narwhal_control_action_started_ms{{session="{session.id}",seq="4",'
                f'action="config.overlay",target="serving,slo",outcome="failed",'
                f'title="overlay serving,slo"}} {STAMP_MS}',
                f'narwhal_control_action_started_ms{{session="{session.id}",seq="6",'
                f'action="engine.pause",target="e\\"1\\\\",outcome="ok",'
                f'title="pause e\\"1\\\\"}} {STAMP_MS}',
            ],
        )

    async def test_a_restore_is_one_sample_that_lists_its_steps(self) -> None:
        await self.start_session_with_steps()
        session = self.service.session
        assert session is not None
        lines = (await self.scrape()).splitlines()
        actions = [line for line in lines if line.startswith("narwhal_control_action_started_ms")]
        self.assertEqual(
            actions,
            [
                f'narwhal_control_action_started_ms{{session="{session.id}",seq="2",'
                f'action="engine.join",target="e4",outcome="ok",title="join e4"}} {STAMP_MS}',
                f'narwhal_control_action_started_ms{{session="{session.id}",seq="6",'
                f'action="config.restore",target="",outcome="ok",'
                f'title="restore: start e3, join e3, leave e4"}} {STAMP_MS}',
            ],
        )

    async def test_the_steps_of_a_running_restore_get_no_sample(self) -> None:
        await self.service.start_session()
        session = self.service.session
        assert session is not None
        record = self.service.store.record
        record(session, "engine.leave", {"engine": "e3"}, STAMP, STAMP, "ok")
        self.service._exclusive, self.service._exclusive_since = "config.restore", STAMP
        record(session, "engine.start", {"engine": "e3"}, STAMP, STAMP, "ok")
        try:
            lines = (await self.scrape()).splitlines()
        finally:
            self.service._exclusive = self.service._exclusive_since = None
        actions = [line for line in lines if line.startswith("narwhal_control_action_started_ms")]
        self.assertEqual(actions, [])
        self.assertIn('title="start e3"', await self.scrape())

    async def start_session_with_steps(self) -> None:
        """Record a join, then a restore whose steps start and join e3 and remove e4."""
        await self.service.start_session()
        session = self.service.session
        assert session is not None
        record = self.service.store.record
        record(session, "engine.join", {"engine": "e4", "spec": {"iid": "e4"}}, STAMP, STAMP, "ok")
        record(session, "engine.start", {"engine": "e3"}, STAMP, STAMP, "ok")
        record(session, "engine.join", {"engine": "e3", "spec": {}}, STAMP, STAMP, "ok")
        record(session, "engine.leave", {"engine": "e4"}, STAMP, STAMP, "ok")
        steps = [
            {"engine": "e1", "action": "readmit", "seq": None},
            {"engine": "e3", "action": "start", "seq": 3},
            {"engine": "e3", "action": "join", "seq": 4},
            {"engine": "e4", "action": "leave", "seq": 5},
        ]
        record(session, "config.restore", {}, STAMP, STAMP, "ok", result={"steps": steps})

    async def test_a_running_load_job_is_a_region_sample(self) -> None:
        await self.service.start_session()
        await self.service.start_job({"workload": "short", "duration_s": 60})
        self.assertIn(
            'narwhal_control_load_job_running{job="job-001",workload="short"} 1',
            (await self.scrape()).splitlines(),
        )
        await self.service.stop_job()
        self.assertNotIn("narwhal_control_load_job_running{", await self.scrape())
        self.assertEqual(metrics(self.service).count("# TYPE"), 6)

    async def test_a_new_session_does_not_report_the_previous_sessions_job(self) -> None:
        await self.service.start_session()
        await self.service.start_job({"workload": "short", "duration_s": 60})
        await self.service.end_session()
        self.assertEqual(self.service.status()["job"]["state"], "stopped")
        await self.service.start_session()
        self.assertIsNone(self.service.status()["job"])


class PrometheusConfigTests(unittest.TestCase):
    def load(self, extra: dict[str, Any]) -> ControlConfig:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "control.json"
            raw = {"fleet": str(FLEET), "hooks": {"restore": {"argv": ["true"]}}, **extra}
            path.write_text(json.dumps(raw))
            return load_config(path, {})

    def test_prometheus_is_optional(self) -> None:
        self.assertIsNone(self.load({}).prometheus_url)
        url = self.load({"prometheus_url": "http://127.0.0.1:9090/"}).prometheus_url
        self.assertEqual(url, "http://127.0.0.1:9090")

    def test_an_invalid_prometheus_url_is_reported(self) -> None:
        for value in ("127.0.0.1:9090", 9090, "ftp://host"):
            with self.subTest(value=value), self.assertRaisesRegex(ConfigError, "prometheus_url"):
                self.load({"prometheus_url": value})
