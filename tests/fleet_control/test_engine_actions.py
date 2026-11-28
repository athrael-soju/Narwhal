"""Engine actions through hooks and the router lifecycle API, with state before and after."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import AsyncMock, patch

import httpx

from narwhal.fleet_control.app import create_app
from narwhal.fleet_control.config import (
    DEFAULT_ROUTER_TIMEOUT_S,
    DEFAULT_ROUTER_URL,
    ConfigError,
    ControlConfig,
    Hook,
    RouterEndpoint,
    load_config,
)
from narwhal.fleet_control.engines import (
    MEMBERSHIP_PATH,
    STATE_PATH,
    EngineActions,
    baseline_engines,
    engine_routes,
    engine_slice,
)
from narwhal.fleet_control.overlays import Overlays, overlay_routes
from narwhal.fleet_control.service import ActionError, ControlService
from narwhal.runtime.lifecycle import leave as leave_module
from narwhal.runtime.lifecycle.records import ValidationOutcome
from narwhal.serving import app as serving_app
from narwhal.types import Request
from tests.fixtures import fleet

ROOT = Path(__file__).resolve().parents[2]
FLEET = ROOT / "tests/data/fleet.json"
TOKEN = "fake-control-token-" + "0" * 24
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
ROUTER = "http://router.invalid:8000"

# Each hook marks or clears `<STOPPED>/<engine>` and prints what it received.
HOOK_SCRIPT = """
import os, pathlib
engine = os.environ["NARWHAL_CONTROL_ENGINE"]
action = os.environ["NARWHAL_CONTROL_ACTION"]
marker = pathlib.Path(os.environ["STOPPED"], engine)
if action in ("stop", "pause"):
    marker.touch()
else:
    marker.unlink(missing_ok=True)
url, session = os.environ["NARWHAL_CONTROL_ENGINE_URL"], os.environ["NARWHAL_CONTROL_SESSION"]
print(action, engine, url, session)
print("token visible:", "NARWHAL_CONTROL_TOKEN" in os.environ)
"""


def hook(name: str, script: str = HOOK_SCRIPT, timeout_s: float = 30.0) -> Hook:
    return Hook(name, (sys.executable, "-c", script), timeout_s)


class FakeRouter:
    """Serve `narwhal.state` and the lifecycle routes for the baseline engines.

    An engine whose marker file exists under `stopped` is reported ejected, as the router
    would after the hook stopped its process.
    """

    def __init__(self, stopped: Path) -> None:
        engines = json.loads(FLEET.read_text())["engines"]
        self.roles = {engine["iid"]: engine["role"] for engine in engines}
        self.stopped = stopped
        self.records = dict.fromkeys(self.roles, "active")
        self.requests: list[tuple[str, str, Any]] = []
        self.refuse: tuple[int, str] | None = None
        self.down = False
        self.state_down = False
        self.state_body: Any = None
        self.events: list[dict[str, Any]] = []
        self.quarantined: set[str] = set()

    def handle(self, request: httpx.Request) -> httpx.Response:
        body: Any = json.loads(request.content) if request.content else None
        self.requests.append((request.method, request.url.path, body))
        if self.down or (self.state_down and request.url.path == "/narwhal/state"):
            raise httpx.ConnectError("connection refused", request=request)
        if request.method == "GET" and request.url.path == "/narwhal/state":
            return httpx.Response(
                200, json=self.state() if self.state_body is None else self.state_body
            )
        if request.method == "GET" and request.url.path == "/narwhal/lifecycle":
            document = self.lifecycle()
            document["router"] = {**document["router"], "fleet_sha256": self.loaded()}
            return httpx.Response(200, json=document)
        if request.method == "POST" and request.url.path.startswith("/narwhal/lifecycle/"):
            if self.refuse is not None:
                status, error = self.refuse
                return httpx.Response(status, json=self.lifecycle(error))
            (iid,) = body["engines"]
            if request.url.path.endswith("/drain"):
                self.records[iid] = "drained"
            else:
                self.records[iid] = "active"
            return httpx.Response(200, json=self.lifecycle())
        return httpx.Response(404, json={"detail": "Not Found"})

    def loaded(self) -> str:
        """The SHA-256 of the fleet file a router_restart hook named in `router-fleet` under
        `stopped`, or of the baseline file before any restart."""
        named = self.stopped / "router-fleet"
        fleet = Path(named.read_text()) if named.exists() else FLEET
        return hashlib.sha256(fleet.read_bytes()).hexdigest()

    def out(self, iid: str) -> bool:
        return self.records[iid] != "active" or (self.stopped / iid).exists()

    def lifecycle(self, error: str = "") -> dict[str, Any]:
        return {
            "schema": "narwhal.lifecycle",
            "schema_version": 1,
            **self.view(),
            "error": error,
        }

    def view(self) -> dict[str, Any]:
        return {
            "engine_restart_policy": "individual",
            "process_starts": dict.fromkeys(self.roles, 100.0),
            "router": {"controls_fleet": True, "ready": True},
            "wave": {"id": "", "active": False, "ready_to_stop": False},
            "engines": {
                iid: {
                    "state": state,
                    "draining": state != "active",
                    "accepts_new": not self.out(iid),
                    "ready_to_stop": state == "drained",
                    "resident": {"prefill": 0, "decode": 0},
                    "deadline_at": None,
                    "restart_required": False,
                    "wave_id": "",
                    "old_process_start": 100.0 if state != "active" else None,
                    "new_process_start": None,
                    "checks": [],
                    "error": "",
                }
                for iid, state in self.records.items()
            },
            "events": list(self.events),
        }

    def state(self) -> dict[str, Any]:
        return {
            "schema": "narwhal.state",
            "schema_version": 1,
            "pools": {
                role: sorted(iid for iid, owner in self.roles.items() if owner == role)
                for role in ("prefill", "decode")
            },
            "resident": {iid: {"prefill": 0, "decode": 0} for iid in self.roles},
            "ejected": sorted(iid for iid in self.roles if (self.stopped / iid).exists()),
            "draining": sorted(iid for iid, state in self.records.items() if state != "active"),
            "quarantined": sorted(self.quarantined),
            "probation": [],
            "pinned": [],
            "breaker": {
                "failures": {iid: {"connection": 0} for iid in self.roles},
                "verifying": [],
            },
            "lifecycle": self.view(),
        }


class EngineCase(unittest.IsolatedAsyncioTestCase):
    """Serve the control app with the engine routes, a fake router and scripted hooks."""

    hooks: ClassVar[dict[str, Hook]] = {
        name: hook(name)
        for name in ("engine_pause", "engine_resume", "engine_stop", "engine_start")
    }
    router_timeout_s = 5.0
    router_class: ClassVar[type[FakeRouter]] = FakeRouter

    async def asyncSetUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.runs = Path(folder.name) / "runs"
        self.stopped = stopped = Path(folder.name) / "stopped"
        stopped.mkdir()
        self.router = self.router_class(stopped)
        config = ControlConfig(
            FLEET,
            dict(self.hooks),
            runs_dir=self.runs,
            router=RouterEndpoint(ROUTER, self.router_timeout_s),
        )
        env = {"PATH": "/usr/bin:/bin", "NARWHAL_CONTROL_TOKEN": TOKEN, "STOPPED": str(stopped)}
        self.service = ControlService(config, env=env, now=lambda: NOW)
        transport = httpx.MockTransport(self.router.handle)
        self.actions = actions = EngineActions(self.service, transport, 0.02)
        overlays = Overlays(self.service, engines=actions, transport=transport)
        app = create_app(
            self.service, TOKEN, routers=[engine_routes(actions), overlay_routes(overlays)]
        )
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://control",
            headers={"authorization": f"Bearer {TOKEN}"},
        )
        self.addAsyncCleanup(self.client.aclose)

    async def start_session(self) -> str:
        response = await self.client.post("/api/session")
        self.assertEqual(response.status_code, 201, response.text)
        return str(response.json()["session"])

    def record(self) -> dict[str, Any]:
        (directory,) = (self.runs / "sessions").iterdir()
        return dict(json.loads((directory / "run.json").read_text()))

    def last_action(self) -> dict[str, Any]:
        return dict(self.record()["actions"][-1])


class HookActionTests(EngineCase):
    async def test_each_hook_action_runs_its_hook_for_the_named_engine(self) -> None:
        session = await self.start_session()
        for action in ("pause", "resume", "stop", "start"):
            with self.subTest(action=action):
                response = await self.client.post(f"/api/engines/e1/{action}")
                self.assertEqual(response.status_code, 200, response.text)
                entry = self.last_action()
                self.assertEqual(response.json(), entry)
                self.assertEqual(entry["action"], f"engine.{action}")
                self.assertEqual(entry["params"], {"engine": "e1"})
                self.assertEqual(entry["outcome"], "ok")
                result = entry["result"]
                self.assertEqual(result["engine"], "e1")
                self.assertEqual(result["hook"]["hook"], f"engine_{action}")
                self.assertEqual(result["hook"]["exit_code"], 0)
                self.assertIn(
                    f"{action} e1 http://engine-1.invalid:8000 {session}", result["hook"]["tail"]
                )
                self.assertIn("token visible: False", result["hook"]["tail"])
        actions = self.record()["actions"]
        self.assertEqual(
            [entry["result"]["hook"]["log"] for entry in actions[1:]],
            [
                "hooks/001-engine_pause.log",
                "hooks/002-engine_resume.log",
                "hooks/003-engine_stop.log",
                "hooks/004-engine_start.log",
            ],
        )

    async def test_stop_and_start_record_the_engine_state_before_and_after(self) -> None:
        await self.start_session()
        response = await self.client.post("/api/engines/e1/stop")
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()["result"]
        before, after = result["before"], result["after"]
        self.assertEqual(before["role"], "prefill")
        self.assertTrue(before["known"])
        self.assertFalse(before["ejected"])
        self.assertTrue(before["lifecycle"]["accepts_new"])
        self.assertTrue(after["ejected"])
        self.assertFalse(after["lifecycle"]["accepts_new"])
        self.assertEqual(after["router"], {"controls_fleet": True, "ready": True})
        self.assertEqual(after["process_start"], 100.0)
        self.assertEqual(after["breaker"], {"connection": 0})
        response = await self.client.post("/api/engines/e1/start")
        result = response.json()["result"]
        self.assertTrue(result["before"]["ejected"])
        self.assertFalse(result["after"]["ejected"])
        self.assertTrue(result["service"]["in_service"])
        # Each action reads the router's membership before the engine's state.
        self.assertEqual(
            [path for method, path, _ in self.router.requests],
            ["/narwhal/engines", *["/narwhal/state"] * 2, "/narwhal/engines"]
            + ["/narwhal/state"] * 3,
        )


class RestoreEngineTests(EngineCase):
    async def test_restore_undoes_each_engine_change_and_nothing_else(self) -> None:
        await self.start_session()
        for path in ("/api/engines/e1/stop", "/api/engines/e2/pause", "/api/engines/e3/drain"):
            response = await self.client.post(path)
            self.assertEqual(response.status_code, 200, response.text)
        changes = (await self.client.get("/api/session")).json()["changes"]
        self.assertEqual(
            changes,
            {
                "configuration": False,
                "engines": {"e1": ["stopped"], "e2": ["paused"], "e3": ["drained"]},
            },
        )
        response = await self.client.post("/api/config/restore")
        self.assertEqual(response.status_code, 200, response.text)
        steps = response.json()["result"]["steps"]
        self.assertEqual(
            [(step["engine"], step["action"]) for step in steps],
            [("e1", "start"), ("e2", "resume"), ("e3", "readmit")],
        )
        record = (await self.client.get("/api/session")).json()
        self.assertEqual(record["changes"], {"configuration": False, "engines": {}})
        self.assertEqual(
            [entry["action"] for entry in record["actions"][-4:]],
            ["engine.start", "engine.resume", "engine.readmit", "config.restore"],
        )
        self.assertFalse(self.router.out("e1") or self.router.out("e2") or self.router.out("e3"))
        self.assertNotIn("/ready", [path for _, path, _ in self.router.requests])

    async def test_restore_undoes_a_pause_and_a_drain_on_one_engine(self) -> None:
        await self.start_session()
        for path in ("/api/engines/e3/drain", "/api/engines/e3/pause"):
            response = await self.client.post(path)
            self.assertEqual(response.status_code, 200, response.text)
        changes = (await self.client.get("/api/session")).json()["changes"]
        self.assertEqual(changes["engines"], {"e3": ["paused", "drained"]})
        response = await self.client.post("/api/config/restore")
        self.assertEqual(response.status_code, 200, response.text)
        steps = response.json()["result"]["steps"]
        self.assertEqual(
            [(step["engine"], step["action"]) for step in steps],
            [("e3", "resume"), ("e3", "readmit")],
        )
        self.assertFalse(self.router.out("e3"))
        record = (await self.client.get("/api/session")).json()
        self.assertEqual(record["changes"]["engines"], {})

    async def test_restore_clears_a_drain_the_router_already_ended(self) -> None:
        await self.start_session()
        response = await self.client.post("/api/engines/e3/drain")
        self.assertEqual(response.status_code, 200, response.text)
        self.router.records["e3"] = "active"
        response = await self.client.post("/api/config/restore")
        self.assertEqual(response.status_code, 200, response.text)
        (step,) = response.json()["result"]["steps"]
        self.assertEqual((step["engine"], step["action"], step["seq"]), ("e3", "readmit", None))
        record = (await self.client.get("/api/session")).json()
        self.assertEqual(record["changes"]["engines"], {})

    async def test_restore_fails_when_it_cannot_read_a_drained_engine(self) -> None:
        await self.start_session()
        response = await self.client.post("/api/engines/e3/drain")
        self.assertEqual(response.status_code, 200, response.text)
        self.router.state_down = True
        response = await self.client.post("/api/config/restore")
        self.assertEqual(response.status_code, 502, response.text)
        self.assertIn("readmit e3 failed: router state unavailable", response.text)
        self.router.state_down = False
        record = (await self.client.get("/api/session")).json()
        self.assertEqual(record["changes"]["engines"], {"e3": ["drained"]})


# This start hook exits 0 and leaves the engine stopped, as when the process fails to come up.
SILENT_START = "print('started')"


class ReturnToServiceTests(EngineCase):
    hooks: ClassVar[dict[str, Hook]] = {
        **EngineCase.hooks,
        "engine_start": hook("engine_start", SILENT_START),
    }
    router_timeout_s = 0.3

    async def stop_e1(self) -> None:
        await self.start_session()
        response = await self.client.post("/api/engines/e1/stop")
        self.assertEqual(response.status_code, 200, response.text)

    async def test_start_fails_when_the_engine_does_not_return(self) -> None:
        await self.stop_e1()
        response = await self.client.post("/api/engines/e1/start")
        self.assertEqual(response.status_code, 504, response.text)
        self.assertEqual(
            response.json()["detail"],
            "e1 did not return to service within 0.3s: the router still ejects e1",
        )
        entry = self.last_action()
        self.assertEqual((entry["action"], entry["outcome"]), ("engine.start", "failed"))
        self.assertEqual(entry["result"]["hook"]["exit_code"], 0)
        self.assertFalse(entry["result"]["service"]["in_service"])
        self.assertGreaterEqual(entry["result"]["service"]["waited_s"], 0.3)
        self.assertTrue(entry["result"]["after"]["ejected"])

    async def test_start_reports_a_profile_mismatch_at_once(self) -> None:
        await self.stop_e1()
        error = "profile generation differs from the live engine; reprofile before admission"
        self.router.events = [
            {"action": "profile_recovery_blocked", "at": 1.0, "iid": "e1", "error": "old"}
        ]
        task = asyncio.create_task(self.client.post("/api/engines/e1/start"))
        await asyncio.sleep(0.05)
        self.router.events.append(
            {"action": "profile_recovery_blocked", "at": 2.0, "iid": "e1", "error": error}
        )
        response = await task
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(
            response.json()["detail"],
            f"e1 needs fresh profiles before the router readmits it: {error}",
        )

    async def test_start_reports_a_blocked_readmission(self) -> None:
        await self.stop_e1()
        self.router.records["e1"] = "blocked"
        response = await self.client.post("/api/engines/e1/start")
        self.assertEqual(response.status_code, 502, response.text)
        self.assertIn("the router blocked readmission of e1", response.json()["detail"])

    async def test_start_waits_until_the_router_readmits_the_engine(self) -> None:
        await self.stop_e1()

        async def recover() -> None:
            await asyncio.sleep(0.1)
            (self.stopped / "e1").unlink()

        task = asyncio.create_task(recover())
        response = await self.client.post("/api/engines/e1/start")
        await task
        self.assertEqual(response.status_code, 200, response.text)
        service = response.json()["result"]["service"]
        self.assertTrue(service["in_service"])
        self.assertGreater(service["waited_s"], 0)


class ResumeTests(EngineCase):
    router_timeout_s = 0.3

    async def pause_e1(self) -> None:
        await self.start_session()
        response = await self.client.post("/api/engines/e1/pause")
        self.assertEqual(response.status_code, 200, response.text)
        self.router.quarantined.add("e1")

    async def test_resume_waits_until_the_router_ends_the_quarantine(self) -> None:
        await self.pause_e1()

        async def recover() -> None:
            await asyncio.sleep(0.1)
            self.router.quarantined.clear()

        task = asyncio.create_task(recover())
        response = await self.client.post("/api/engines/e1/resume")
        await task
        self.assertEqual(response.status_code, 200, response.text)
        service = response.json()["result"]["service"]
        self.assertTrue(service["in_service"])
        self.assertGreater(service["waited_s"], 0)

    async def test_resume_fails_while_the_router_quarantines_the_engine(self) -> None:
        await self.pause_e1()
        response = await self.client.post("/api/engines/e1/resume")
        self.assertEqual(response.status_code, 504, response.text)
        self.assertEqual(
            response.json()["detail"],
            "e1 did not return to service within 0.3s: the router still quarantines e1",
        )


class LifecycleActionTests(EngineCase):
    async def test_drain_and_readmit_call_the_router_lifecycle_api(self) -> None:
        await self.start_session()
        response = await self.client.post("/api/engines/e3/drain", json={"deadline_s": 120})
        self.assertEqual(response.status_code, 200, response.text)
        entry = response.json()
        self.assertEqual(entry["action"], "engine.drain")
        self.assertEqual(entry["params"], {"engine": "e3", "deadline_s": 120})
        result = entry["result"]
        self.assertEqual(
            result["router"],
            {
                "path": "/narwhal/lifecycle/drain",
                "body": {"engines": ["e3"], "deadline_s": 120},
                "status": 200,
                "error": "",
            },
        )
        self.assertEqual(result["before"]["role"], "decode")
        self.assertEqual(result["before"]["lifecycle"]["state"], "active")
        self.assertFalse(result["before"]["draining"])
        self.assertEqual(result["after"]["lifecycle"]["state"], "drained")
        self.assertTrue(result["after"]["draining"])
        self.assertTrue(result["after"]["lifecycle"]["ready_to_stop"])

        response = await self.client.post("/api/engines/e3/readmit")
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()["result"]
        self.assertEqual(result["router"]["body"], {"engines": ["e3"]})
        self.assertEqual(result["before"]["lifecycle"]["state"], "drained")
        self.assertEqual(result["after"]["lifecycle"]["state"], "active")
        self.assertEqual(
            [(method, path) for method, path, _ in self.router.requests],
            [
                ("GET", "/narwhal/engines"),
                ("GET", "/narwhal/state"),
                ("POST", "/narwhal/lifecycle/drain"),
                ("GET", "/narwhal/state"),
                ("GET", "/narwhal/engines"),
                ("GET", "/narwhal/state"),
                ("POST", "/narwhal/lifecycle/readmit"),
                ("GET", "/narwhal/state"),
            ],
        )
        self.assertEqual(
            [(entry["action"], entry["outcome"]) for entry in self.record()["actions"]],
            [("session.start", "ok"), ("engine.drain", "ok"), ("engine.readmit", "ok")],
        )

    async def test_drain_uses_the_router_default_deadline_unless_one_is_given(self) -> None:
        await self.start_session()
        await self.client.post("/api/engines/e0/drain")
        self.assertEqual(self.router.requests[2][2], {"engines": ["e0"]})

    async def test_a_router_refusal_is_a_failed_action_with_its_state(self) -> None:
        await self.start_session()
        self.router.refuse = (409, "readmission validation failed")
        response = await self.client.post("/api/engines/e0/readmit")
        self.assertEqual(response.status_code, 502)
        self.assertEqual(
            response.json()["detail"],
            "router refused readmit with HTTP 409: readmission validation failed",
        )
        entry = self.last_action()
        self.assertEqual(response.json()["action"], entry)
        self.assertEqual((entry["action"], entry["outcome"]), ("engine.readmit", "failed"))
        self.assertEqual(entry["result"]["router"]["status"], 409)
        self.assertEqual(entry["result"]["router"]["error"], "readmission validation failed")
        self.assertEqual(entry["result"]["before"]["lifecycle"]["state"], "active")
        self.assertEqual(entry["result"]["after"]["lifecycle"]["state"], "active")

    async def test_an_unreachable_router_is_a_failed_action(self) -> None:
        await self.start_session()
        self.router.down = True
        response = await self.client.post("/api/engines/e0/drain")
        self.assertEqual(response.status_code, 502)
        # The engine lookup reads the router's membership first.
        self.assertIn("router /narwhal/engines failed: ConnectError", response.text)
        self.assertEqual(self.last_action()["outcome"], "failed")

    async def test_an_invalid_deadline_or_parameter_is_refused(self) -> None:
        await self.start_session()
        for path, body in (
            ("/api/engines/e0/drain", {"deadline_s": 0}),
            ("/api/engines/e0/drain", {"deadline_s": "soon"}),
            ("/api/engines/e0/readmit", {"deadline_s": 30}),
            ("/api/engines/e0/stop", {"force": True}),
        ):
            with self.subTest(path=path, body=body):
                response = await self.client.post(path, json=body)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(self.last_action()["outcome"], "refused")
        response = await self.client.post("/api/engines/e0/drain", content=b"[1]")
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.router.requests, [])


class RefusalTests(EngineCase):
    async def test_engine_actions_need_a_session(self) -> None:
        response = await self.client.post("/api/engines/e0/stop")
        self.assertEqual(response.status_code, 409)
        self.assertIn("no session is active", response.json()["detail"])
        (line,) = (self.runs / "actions.jsonl").read_text().splitlines()
        entry = json.loads(line)
        self.assertEqual(
            (entry["action"], entry["outcome"], entry["session"]), ("engine.stop", "refused", None)
        )
        self.assertEqual(self.router.requests, [])

    async def test_an_engine_outside_the_baseline_is_refused(self) -> None:
        await self.start_session()
        for action in ("stop", "drain"):
            with self.subTest(action=action):
                response = await self.client.post(f"/api/engines/e99/{action}")
                self.assertEqual(response.status_code, 404)
                self.assertEqual(
                    response.json()["detail"],
                    "engine 'e99' is not in the baseline fleet configuration",
                )
                entry = self.last_action()
                self.assertEqual(
                    (entry["action"], entry["outcome"], entry["params"]),
                    (f"engine.{action}", "refused", {"engine": "e99"}),
                )
        # A router without the membership route leaves the baseline as the engine list.
        self.assertEqual({path for _, path, _ in self.router.requests}, {"/narwhal/engines"})

    async def test_an_unknown_action_has_no_route(self) -> None:
        await self.start_session()
        response = await self.client.post("/api/engines/e0/reboot")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(len(self.record()["actions"]), 1)

    async def test_engine_routes_require_the_token(self) -> None:
        for method, path in (("POST", "/api/engines/e0/stop"), ("GET", "/api/engines")):
            with self.subTest(path=path):
                request = self.client.build_request(method, path)
                del request.headers["authorization"]
                response = await self.client.send(request)
                self.assertEqual(response.status_code, 401)
        self.assertFalse(self.runs.exists())


class FleetStateTests(EngineCase):
    async def test_the_engines_route_returns_each_baseline_engine_state(self) -> None:
        await self.start_session()
        await self.client.post("/api/engines/e2/drain")
        response = await self.client.get("/api/engines")
        self.assertEqual(response.status_code, 200, response.text)
        engines = response.json()["engines"]
        self.assertEqual(sorted(engines), sorted(self.router.roles))
        self.assertEqual(engines["e2"]["lifecycle"]["state"], "drained")
        self.assertEqual(engines["e0"]["lifecycle"]["state"], "active")
        self.router.down = True
        response = await self.client.get("/api/engines")
        self.assertEqual(response.status_code, 502)
        self.assertIn("router state unavailable", response.json()["detail"])

    async def test_outside_a_session_the_engines_come_from_the_configured_fleet(self) -> None:
        response = await self.client.get("/api/engines")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(sorted(response.json()["engines"]), sorted(self.router.roles))
        self.assertEqual(
            self.router.requests,
            [("GET", "/narwhal/engines", None), ("GET", "/narwhal/state", None)],
        )
        self.assertFalse((self.runs / "actions.jsonl").exists())

    async def test_outside_a_session_an_unreadable_fleet_file_is_reported(self) -> None:
        broken = self.runs.parent / "broken.json"
        broken.write_text("{")
        self.service.config = dataclasses.replace(self.service.config, fleet=broken)
        response = await self.client.get("/api/engines")
        self.assertEqual(response.status_code, 500)
        self.assertIn("baseline fleet configuration is unreadable", response.json()["detail"])

    async def test_an_unreadable_state_is_recorded_and_the_hook_still_runs(self) -> None:
        await self.start_session()
        self.router.state_down = True
        response = await self.client.post("/api/engines/e0/stop")
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()["result"]
        self.assertEqual(result["hook"]["exit_code"], 0)
        self.assertIn("router state unavailable", result["before"]["error"])
        self.assertIn("router state unavailable", result["after"]["error"])

    async def test_a_malformed_state_document_is_recorded_as_unavailable(self) -> None:
        await self.start_session()
        bodies: tuple[object, ...] = ([], {"pools": {}}, {"schema": "narwhal.state"})
        for body in bodies:
            with self.subTest(body=body):
                self.router.state_body = body
                response = await self.client.post("/api/engines/e0/drain")
                self.assertEqual(response.status_code, 200, response.text)
                before = response.json()["result"]["before"]
                self.assertEqual(set(before), {"error"})
                self.assertIn("router state unavailable", before["error"])
                await self.client.post("/api/engines/e0/readmit")


class FailingHookTests(EngineCase):
    hooks: ClassVar[dict[str, Hook]] = {
        "engine_stop": hook("engine_stop", "print('container missing'); raise SystemExit(4)"),
        "engine_start": Hook("engine_start", ("/nonexistent/engine-control",), 5.0),
        "engine_pause": hook("engine_pause", "import time; time.sleep(60)", timeout_s=0.5),
    }

    async def test_a_failing_hook_is_a_failed_action_with_its_output(self) -> None:
        await self.start_session()
        response = await self.client.post("/api/engines/e0/stop")
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["detail"], "engine_stop hook exited 4")
        entry = self.last_action()
        self.assertEqual((entry["action"], entry["outcome"]), ("engine.stop", "failed"))
        self.assertEqual(entry["result"]["hook"]["exit_code"], 4)
        self.assertIn("container missing", entry["result"]["hook"]["tail"])
        self.assertTrue(entry["result"]["before"]["known"])
        self.assertFalse(entry["result"]["after"]["ejected"])

    async def test_a_hook_that_cannot_start_or_times_out_fails(self) -> None:
        await self.start_session()
        response = await self.client.post("/api/engines/e0/start")
        self.assertEqual(response.status_code, 502)
        self.assertIn("engine_start hook could not start", response.json()["detail"])
        self.assertIn("after", self.last_action()["result"])
        response = await self.client.post("/api/engines/e0/pause")
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["detail"], "engine_pause hook timed out after 0.5s")
        self.assertTrue(self.last_action()["result"]["hook"]["timed_out"])

    async def test_an_unconfigured_hook_is_refused(self) -> None:
        await self.start_session()
        response = await self.client.post("/api/engines/e0/resume")
        self.assertEqual(response.status_code, 501)
        self.assertEqual(response.json()["detail"], "no 'engine_resume' hook is configured")
        self.assertEqual(self.last_action()["outcome"], "refused")
        self.assertEqual(self.router.requests, [])


class NarwhalRouterTests(unittest.IsolatedAsyncioTestCase):
    """Drain and readmit through the real router routes, reading the real state document."""

    async def asyncSetUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        cfg = fleet(root, engines=("e0", "e1", "e3"))
        cfg.state_path = root / "handoff.json"
        router_app = serving_app.create_app(cfg)
        self.addAsyncCleanup(router_app.state.router.engines.aclose)
        config = ControlConfig(
            FLEET,
            {"restore": hook("restore", "print('restored')")},
            runs_dir=root / "runs",
            router=RouterEndpoint(ROUTER, 5.0),
        )
        self.service = ControlService(config, env={"PATH": "/usr/bin:/bin"}, now=lambda: NOW)
        self.actions = EngineActions(self.service, httpx.ASGITransport(app=router_app))
        await self.service.start_session()

    async def test_drain_and_readmit_record_the_router_lifecycle_state(self) -> None:
        with patch.object(
            serving_app,
            "capture_process_identities",
            new=AsyncMock(return_value=({"e0": 100}, {})),
        ):
            drained = await self.actions.act("e0", "drain", {"deadline_s": 60})
        assert drained.result is not None
        before, after = drained.result["before"], drained.result["after"]
        self.assertEqual((before["known"], before["role"]), (True, "prefill"))
        self.assertEqual(before["lifecycle"]["state"], "active")
        self.assertFalse(before["draining"])
        self.assertEqual(after["lifecycle"]["state"], "drained")
        self.assertEqual(after["lifecycle"]["old_process_start"], 100)
        self.assertTrue(after["draining"])
        self.assertFalse(after["lifecycle"]["accepts_new"])
        self.assertEqual(after["resident"], {"prefill": 0, "decode": 0})
        self.assertIn("connection", after["breaker"])
        with patch.object(
            serving_app,
            "validate_readmission",
            new=AsyncMock(return_value=ValidationOutcome(starts={"e0": 101})),
        ):
            readmitted = await self.actions.act("e0", "readmit", {})
        assert readmitted.result is not None
        self.assertEqual(readmitted.result["router"]["status"], 200)
        self.assertEqual(readmitted.result["after"]["lifecycle"]["state"], "active")
        self.assertEqual(readmitted.result["after"]["lifecycle"]["new_process_start"], 101)
        self.assertEqual(readmitted.result["after"]["process_start"], 101)
        self.assertTrue(readmitted.result["after"]["lifecycle"]["accepts_new"])

    async def test_a_baseline_engine_outside_the_router_membership_is_refused(self) -> None:
        assert self.service.session is not None
        state = await self.actions.fleet_state(list(baseline_engines(self.service.session)))
        self.assertEqual(state["e2"]["known"], False)
        self.assertIsNone(state["e2"]["lifecycle"])
        self.assertEqual(state["e3"]["role"], "decode")
        with self.assertRaises(ActionError) as caught:
            await self.actions.act("e2", "drain", {})
        self.assertEqual(caught.exception.status, 404)
        self.assertEqual(str(caught.exception), "engine 'e2' is not in the router's membership")

    async def test_join_and_leave_relay_the_real_router_refusals(self) -> None:
        entry = {"iid": "e9", "url": "http://engine-9.invalid:8000", "color": 1}
        with self.assertRaises(ActionError) as caught:
            await self.actions.join(entry)
        self.assertEqual(caught.exception.status, 422)
        self.assertIn("unknown engine key 'color'", str(caught.exception))
        # The engine's process identity is unreadable, so the router keeps it out of placement.
        with self.assertRaises(ActionError) as caught:
            await self.actions.leave("e3", {"deadline_s": 1})
        self.assertEqual(caught.exception.status, 503)
        self.assertIn("router refused leave of e3 with HTTP 503: ", str(caught.exception))
        assert caught.exception.result is not None
        self.assertTrue(caught.exception.result["router"]["error"])


class Balancer(httpx.AsyncBaseTransport):
    """Route the first `standby_answers` requests to a standby router, the rest to the active one.

    This is one `router.url` that answers as a standby until it controls the fleet, as a router
    does while it takes over.
    """

    def __init__(
        self,
        standby: Any,
        active: Any,
        standby_answers: int,
        standby_after: tuple[str, str] | None = None,
    ) -> None:
        self.standby = httpx.ASGITransport(app=standby)
        self.active = httpx.ASGITransport(app=active)
        self.left = standby_answers
        # Once the active router answers this method and path, the standby answers the rest.
        self.standby_after = standby_after
        self.calls: list[tuple[str, str, str]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        name, target = ("standby", self.standby) if self.left > 0 else ("active", self.active)
        self.left -= 1
        if self.standby_after == (request.method, request.url.path):
            self.left = 10_000
        self.calls.append((name, request.method, request.url.path))
        return await target.handle_async_request(request)


class StandbyRouterTests(unittest.IsolatedAsyncioTestCase):
    """Reads that reach a standby repeat until the active router answers, within the timeout."""

    async def asyncSetUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.routers = []
        for name in ("active", "standby"):
            cfg = fleet(self.root / name, engines=("e0", "e1", "e3"))
            cfg.state_path = self.root / name / "handoff.json"
            app = serving_app.create_app(cfg)
            self.addAsyncCleanup(app.state.router.engines.aclose)
            self.routers.append(app)
        self.active, self.standby = self.routers
        self.standby.state.router.standby = True
        # The active router serves generation 1 without e3; the standby still holds the fleet
        # file's generation 0.
        router = self.active.state.router
        router.apply_membership(router.membership.left("e3"))

    async def actions(
        self,
        standby_answers: int,
        timeout_s: float = 5.0,
        standby_after: tuple[str, str] | None = None,
    ) -> EngineActions:
        config = ControlConfig(
            FLEET,
            {"restore": hook("restore", "print('restored')")},
            runs_dir=self.root / "runs",
            router=RouterEndpoint(ROUTER, timeout_s),
        )
        service = ControlService(config, env={"PATH": "/usr/bin:/bin"}, now=lambda: NOW)
        self.balancer = Balancer(self.standby, self.active, standby_answers, standby_after)
        actions = EngineActions(service, self.balancer, read_retry_s=0.01)
        await service.start_session()
        return actions

    async def test_a_membership_read_repeats_until_the_active_router_answers(self) -> None:
        actions = await self.actions(standby_answers=3)
        async with actions._client() as client:
            current = await actions.membership(client)
        assert current is not None
        self.assertEqual((current["generation"], sorted(current["engines"])), (1, ["e0", "e1"]))
        self.assertEqual([name for name, _, _ in self.balancer.calls], ["standby"] * 3 + ["active"])

    async def test_an_action_after_a_standby_answer_acts_on_the_active_router(self) -> None:
        actions = await self.actions(standby_answers=2)
        with patch.object(
            serving_app,
            "capture_process_identities",
            new=AsyncMock(return_value=({"e0": 100}, {})),
        ):
            drained = await actions.act("e0", "drain", {"deadline_s": 60})
        assert drained.result is not None
        self.assertEqual(drained.result["after"]["lifecycle"]["state"], "drained")
        self.assertNotIn("error", drained.result["before"])
        self.assertEqual(self.active.state.router.lifecycle.records["e0"].state, "drained")

    async def test_an_action_fails_with_the_standby_reason_once_the_timeout_passes(self) -> None:
        actions = await self.actions(standby_answers=10_000, timeout_s=0.2)
        with self.assertRaises(ActionError) as caught:
            await actions.act("e0", "drain", {})
        self.assertEqual(caught.exception.status, 502)
        self.assertEqual(
            str(caught.exception),
            "router /narwhal/engines answered HTTP 503: "
            "this router does not control the fleet (shadowing)",
        )
        self.assertEqual(
            {(method, path) for _, method, path in self.balancer.calls},
            {("GET", "/narwhal/engines")},
        )
        self.assertGreater(len(self.balancer.calls), 1)
        self.assertEqual(self.standby.state.router.lifecycle.records, {})

    async def test_the_console_engine_list_reads_within_one_deadline(self) -> None:
        actions = await self.actions(standby_answers=10_000, timeout_s=1.0)
        app = create_app(actions.service, TOKEN, routers=[engine_routes(actions)])
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://control",
            headers={"authorization": f"Bearer {TOKEN}"},
        ) as client:
            started = time.monotonic()
            response = await client.get("/api/engines")
            elapsed = time.monotonic() - started
        self.assertEqual(response.status_code, 502, response.text)
        self.assertIn("(shadowing)", response.text)
        # The membership read and the state read share one second, not one second each.
        self.assertLess(elapsed, 1.5)
        paths = {path for _, _, path in self.balancer.calls}
        self.assertEqual(paths, {"/narwhal/engines", "/narwhal/state"})

    async def test_a_removal_wait_ends_within_its_limit_when_a_standby_answers(self) -> None:
        router = self.active.state.router
        router.apply_membership(
            router.membership.joined(self.standby.state.router.membership.spec("e3"))
        )
        router.monitor.dispatched("e3", Request("resident", 64))
        actions = await self.actions(
            standby_answers=0, timeout_s=1.0, standby_after=("DELETE", "/narwhal/engines/e3")
        )
        capture = AsyncMock(
            side_effect=lambda cfg, engines, **kwargs: (dict.fromkeys(engines, 100.0), {})
        )
        with patch.object(leave_module, "capture_process_identities", capture):
            started = time.monotonic()
            with self.assertRaises(ActionError) as caught:
                await actions.leave("e3", {"deadline_s": 0.1})
            elapsed = time.monotonic() - started
        self.assertEqual(caught.exception.status, 504)
        self.assertIn("did not remove e3 within 1.1s", str(caught.exception))
        # Each poll's reads end with the 1.1 s limit; reads with their own timeout would not.
        self.assertLess(elapsed, 1.6)
        after = self.balancer.calls.index(("active", "DELETE", "/narwhal/engines/e3"))
        self.assertEqual({name for name, _, _ in self.balancer.calls[after + 1 :]}, {"standby"})

    async def test_a_state_read_names_the_standby_reason(self) -> None:
        actions = await self.actions(standby_answers=10_000, timeout_s=0.1)
        async with actions._client() as client:
            state = await actions.engine_state(client, "e0")
        self.assertEqual(
            state,
            {
                "error": "router state unavailable: HTTP 503: "
                "this router does not control the fleet (shadowing)"
            },
        )
        with self.assertRaises(ActionError) as caught:
            await actions.fleet_state(["e0"])
        self.assertIn("(shadowing)", str(caught.exception))


ROUTER_A = "http://router-a.invalid:8000"
ROUTER_B = "http://router-b.invalid:8000"


class Pair(httpx.AsyncBaseTransport):
    """Serve two real routers at their own addresses, and move control between them.

    `takeover_after`, a method and path, hands control from router A to router B once router
    A has answered that request, as a takeover between two of the service's requests does.
    """

    def __init__(self, a: Any, b: Any, takeover_after: tuple[str, str] | None = None) -> None:
        self.apps = {"router-a.invalid": a, "router-b.invalid": b}
        self.transports = {host: httpx.ASGITransport(app=app) for host, app in self.apps.items()}
        self.takeover_after = takeover_after
        self.calls: list[tuple[str, str, str]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        self.calls.append((host.removesuffix(".invalid"), request.method, request.url.path))
        response = await self.transports[host].handle_async_request(request)
        if host == "router-a.invalid" and self.takeover_after == (
            request.method,
            request.url.path,
        ):
            self.takeover_after = None
            self.apps["router-a.invalid"].state.router.standby = True
            self.apps["router-b.invalid"].state.router.standby = False
        return response

    def actions(self, method: str) -> list[str]:
        """Return the router of each `method` request, in order."""
        return [name for name, each, _ in self.calls if each == method]


class RouterPairTests(unittest.IsolatedAsyncioTestCase):
    """`router.urls` names both routers of a pair; each call goes to the one in control."""

    async def asyncSetUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.apps = []
        for name in ("a", "b"):
            cfg = fleet(self.root / name, engines=("e0", "e1", "e3"))
            cfg.state_path = self.root / name / "handoff.json"
            app = serving_app.create_app(cfg)
            self.addAsyncCleanup(app.state.router.engines.aclose)
            self.apps.append(app)
        self.a, self.b = (app.state.router for app in self.apps)

    async def actions(self, transport: Pair, timeout_s: float = 5.0) -> EngineActions:
        config = ControlConfig(
            FLEET,
            {"restore": hook("restore", "print('restored')")},
            runs_dir=self.root / "runs",
            router=RouterEndpoint(timeout_s=timeout_s, urls=(ROUTER_A, ROUTER_B)),
        )
        service = ControlService(config, env={"PATH": "/usr/bin:/bin"}, now=lambda: NOW)
        actions = EngineActions(service, transport, read_retry_s=0.01)
        await service.start_session()
        return actions

    def drain(self) -> Any:
        return patch.object(
            serving_app,
            "capture_process_identities",
            new=AsyncMock(return_value=({"e0": 100}, {})),
        )

    async def test_an_action_reaches_the_router_that_controls_the_fleet(self) -> None:
        # Router A, listed first, is the standby.
        self.a.standby = True
        pair = Pair(*self.apps)
        actions = await self.actions(pair)
        with self.drain():
            drained = await actions.act("e0", "drain", {"deadline_s": 60})
        assert drained.result is not None
        self.assertEqual(drained.result["router"]["status"], 200)
        self.assertEqual(drained.result["after"]["lifecycle"]["state"], "drained")
        self.assertEqual(self.b.lifecycle.records["e0"].state, "drained")
        self.assertEqual(self.a.lifecycle.records, {})
        self.assertEqual(pair.actions("POST"), ["router-b"])

    async def test_a_takeover_before_the_action_moves_it_to_the_new_controller(self) -> None:
        self.b.standby = True
        # Router A answers the state read before the drain, then router B takes over.
        pair = Pair(*self.apps, takeover_after=("GET", STATE_PATH))
        actions = await self.actions(pair)
        with self.drain():
            drained = await actions.act("e0", "drain", {"deadline_s": 60})
        assert drained.result is not None
        self.assertEqual(drained.result["before"]["router"]["controls_fleet"], True)
        self.assertEqual(drained.result["after"]["lifecycle"]["state"], "drained")
        # The drain landed once, on router B.
        self.assertEqual(pair.actions("POST"), ["router-b"])
        self.assertEqual(self.b.lifecycle.records["e0"].state, "drained")
        self.assertEqual(self.a.lifecycle.records, {})
        reads = [(name, path) for name, method, path in pair.calls if method == "GET"]
        self.assertEqual(reads[:2], [("router-a", MEMBERSHIP_PATH), ("router-a", STATE_PATH)])
        self.assertIn(("router-b", STATE_PATH), reads[2:])

    async def test_a_leave_goes_to_one_router_and_its_wait_follows_a_takeover(self) -> None:
        self.b.standby = True
        pair = Pair(*self.apps, takeover_after=("DELETE", "/narwhal/engines/e3"))
        actions = await self.actions(pair, timeout_s=0.5)
        capture = AsyncMock(
            side_effect=lambda cfg, engines, **kwargs: (dict.fromkeys(engines, 100.0), {})
        )
        with (
            patch.object(leave_module, "capture_process_identities", capture),
            self.assertRaises(ActionError),
        ):
            await actions.leave("e3", {"deadline_s": 0.1})
        self.assertEqual(pair.actions("DELETE"), ["router-a"])
        after = pair.calls.index(("router-a", "DELETE", "/narwhal/engines/e3"))
        polled = {name for name, _, _ in pair.calls[after + 1 :]}
        # The removal wait reads from router B once router A answers as a standby.
        self.assertIn("router-b", polled)

    async def test_an_action_without_a_controller_is_sent_to_no_router(self) -> None:
        self.a.standby = self.b.standby = True
        pair = Pair(*self.apps)
        config = ControlConfig(
            FLEET,
            {},
            runs_dir=self.root / "runs",
            router=RouterEndpoint(timeout_s=0.2, urls=(ROUTER_A, ROUTER_B)),
        )
        service = ControlService(config, env={"PATH": "/usr/bin:/bin"}, now=lambda: NOW)
        await service.start_session()
        actions = EngineActions(service, pair, read_retry_s=0.01)
        with self.assertRaises(ActionError) as caught:
            await actions.act("e0", "drain", {})
        self.assertIn("(shadowing)", str(caught.exception))
        self.assertEqual(pair.actions("POST"), [])
        self.assertEqual({name for name, _, _ in pair.calls}, {"router-a", "router-b"})


class RouterConfigTests(unittest.TestCase):
    def load(self, document: dict[str, Any]) -> ControlConfig:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "fleet-control.local.json"
            base = {"fleet": str(FLEET), "hooks": {"restore": {"argv": ["x"]}}}
            path.write_text(json.dumps({**base, **document}))
            return load_config(path, {})

    def test_the_router_defaults_to_loopback(self) -> None:
        self.assertEqual(
            self.load({}).router, RouterEndpoint(DEFAULT_ROUTER_URL, DEFAULT_ROUTER_TIMEOUT_S)
        )
        self.assertEqual(DEFAULT_ROUTER_URL, "http://127.0.0.1:8000")

    def test_the_router_endpoint_is_configurable(self) -> None:
        config = self.load({"router": {"url": "http://127.0.0.1:18000/", "timeout_s": 30}})
        self.assertEqual(config.router, RouterEndpoint("http://127.0.0.1:18000", 30.0))

    def test_an_invalid_router_endpoint_is_reported(self) -> None:
        router = {"url": "ftp://router", "timeout_s": -1, "token": "x"}
        with self.assertRaises(ConfigError) as caught:
            self.load({"router": router})
        message = str(caught.exception)
        for problem in (
            "unknown key router.token",
            "router.url must be an http or https URL",
            "router.timeout_s must be a positive number",
        ):
            self.assertIn(problem, message)
        invalid: tuple[object, ...] = ("http://router", [], {"url": "http://[bad"})
        for router_value in invalid:
            with self.subTest(router=router_value), self.assertRaises(ConfigError):
                self.load({"router": router_value})

    def test_a_single_router_url_serves_control_and_load(self) -> None:
        config = self.load({"router": {"url": "http://127.0.0.1:18000/"}})
        self.assertEqual(config.router.routers, ("http://127.0.0.1:18000",))
        self.assertEqual(config.router.load_target, "http://127.0.0.1:18000")
        config = self.load({"router": {"urls": ["http://127.0.0.1:18000/"]}})
        self.assertEqual(config.router.routers, ("http://127.0.0.1:18000",))
        self.assertEqual(config.router.load_target, "http://127.0.0.1:18000")

    def test_a_router_pair_lists_each_router_and_keeps_its_journals(self) -> None:
        journals = ["/srv/a/journal.jsonl", "/srv/b/journal.jsonl"]
        router = {
            "urls": ["http://router-a.invalid:8000", "http://router-b.invalid:8000/"],
            "load_url": "http://balancer.invalid:8080/",
            "journals": journals,
        }
        config = self.load({"router": router})
        self.assertEqual(
            config.router.routers, ("http://router-a.invalid:8000", "http://router-b.invalid:8000")
        )
        self.assertEqual(config.router.load_target, "http://balancer.invalid:8080")
        self.assertEqual(config.router.journal_paths, tuple(Path(path) for path in journals))

    def test_an_invalid_router_list_is_reported(self) -> None:
        cases: tuple[tuple[dict[str, Any], str], ...] = (
            ({"urls": []}, "router.urls must list"),
            ({"urls": ["http://a:8000", "http://a:8000/"]}, "router.urls must list"),
            ({"urls": ["ftp://a"]}, "router.urls must list"),
            ({"urls": "http://a:8000"}, "router.urls must list"),
            ({"url": "http://a:8000", "urls": ["http://b:8000"]}, "not both"),
            ({"load_url": "ftp://lb"}, "router.load_url must be an http or https URL"),
        )
        for router, problem in cases:
            with self.subTest(router=router), self.assertRaises(ConfigError) as caught:
                self.load({"router": router})
            self.assertIn(problem, str(caught.exception))

    def test_the_example_names_every_engine_hook(self) -> None:
        config = load_config(ROOT / "config/fleet-control.example.json", {})
        for name in ("engine_pause", "engine_resume"):
            self.assertIn(name, config.hooks)
        # The reference hook no longer stops or starts an engine; narwhal deploy run does.
        for name in ("engine_stop", "engine_start"):
            self.assertNotIn(name, config.hooks)
        self.assertEqual(config.router.url, DEFAULT_ROUTER_URL)


class EngineSliceTests(unittest.TestCase):
    def state(self, events: list[dict[str, Any]]) -> dict[str, Any]:
        record = {"state": "active", "error": ""}
        return {
            "pools": {"prefill": ["p0"], "decode": ["d0"]},
            "resident": {"p0": {"prefill": 0, "decode": 0}, "d0": {"prefill": 0, "decode": 0}},
            "ejected": ["d0"],
            "lifecycle": {
                "engines": {"p0": record, "d0": record},
                "router": {"controls_fleet": True, "ready": True},
                "wave": {"id": "", "active": False, "ready_to_stop": False},
                "events": events,
            },
        }

    def test_the_slice_carries_the_engines_latest_lifecycle_event(self) -> None:
        blocked = {
            "event": "engine_lifecycle",
            "action": "profile_recovery_blocked",
            "at": 20.0,
            "iid": "d0",
            "error": "profile generation differs from the live engine; reprofile before admission",
        }
        events = [
            {"event": "engine_lifecycle", "action": "drain_started", "at": 10.0, "iid": "d0"},
            blocked,
            {"event": "engine_lifecycle", "action": "drain_started", "at": 30.0, "iid": "p0"},
            {"event": "engine_lifecycle", "action": "restart_required", "at": 40.0},
        ]
        slice_ = engine_slice(self.state(events), "d0")
        self.assertTrue(slice_["ejected"])
        self.assertEqual(
            slice_["event"],
            {"action": "profile_recovery_blocked", "at": 20.0, "error": blocked["error"]},
        )
        self.assertEqual(
            engine_slice(self.state(events), "p0")["event"],
            {"action": "drain_started", "at": 30.0, "error": None},
        )
        self.assertIsNone(engine_slice(self.state([]), "d0")["event"])


if __name__ == "__main__":
    unittest.main()
