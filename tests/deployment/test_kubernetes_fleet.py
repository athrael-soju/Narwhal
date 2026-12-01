"""Tests of `narwhal fleet --target kubernetes`.

They cover the workstation's request annotation, the controller's router-check Job that runs it
against fake routers, its answer in `status.fleetRequests`, the controller's action log, and the
rate limit.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import stat
import threading
import time
import uuid
from typing import Any
from unittest.mock import patch

import httpx
import httpx2

from narwhal.deployment import (
    fleet_resource,
    kubernetes_cli,
    kubernetes_controller,
    kubernetes_fleet,
    kubernetes_target,
    runner,
)
from narwhal.deployment.fleet_resource import CLI_MANAGER
from narwhal.deployment.host_http import fleet as host_fleet
from narwhal.dev import cli
from narwhal.fleet import record
from narwhal.fleet import routers as fleet_routers
from narwhal.runtime.kubernetes_api import ApiClient, Connection, WatchEvent
from tests.deployment.kubernetes_cluster import (
    CONTROL_SECRET,
    NAMESPACE,
    NODE,
    SERVER,
    Exit,
    StoreTransport,
    _rbac,
)
from tests.deployment.test_kubernetes_cli import ApiWorkstation
from tests.deployment.test_kubernetes_controller import ControllerTest
from tests.fleet.fakes import Fleet, Pair, entry

DOMAIN = f"narwhal-router.{NAMESPACE}.svc.cluster.local"


class FleetRequestTest(ControllerTest):
    """A fleet the rig's Helm release owns, a controller that runs its requests, and fake routers.

    The router-check Job's command reaches the fake routers.
    """

    def setUp(self) -> None:
        super().setUp()
        self.acting = self.ready()
        deployment = kubernetes_target.KubernetesDeployment(
            self.directory(), kubernetes_target.settings_env(self.fleet(), self.rig.settings)
        )
        self.urls = deployment.router_urls()
        self.engines = [entry("n1", "prefill"), entry("n2")]
        # The routers load the fleet file fleet-limits wrote.
        limits = deployment.recorded("fleet-limits") / "fleet.json"
        limits.write_text(json.dumps({"model": "served-model", "engines": self.engines}))
        self.fleet_state = Fleet(self.engines)
        self.pair = Pair(
            self.fleet_state, urls=self.urls, holder=self.urls[1], token=CONTROL_SECRET
        )
        self.commands: list[str] = []
        self.gate_outcome = self.rig.gate_outcome
        self.rig.gate_outcome = self.router_check  # type: ignore[method-assign]
        self.ws_requests: list[tuple[str, str, str]] = []
        self.ws = ApiWorkstation(
            ApiClient(
                Connection(SERVER, NAMESPACE),
                field_manager=CLI_MANAGER,
                transport=StoreTransport(self._workstation),
                sleep=lambda seconds: None,
            )
        )
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(kubernetes_cli, "connect", lambda env, logs: self.ws))
        stack.enter_context(patch.object(kubernetes_cli, "_sleep", self.wait))
        stack.enter_context(patch.object(kubernetes_cli, "_clock", self.store.clock))
        # The namespace comes from --namespace; the environment names none.
        stack.enter_context(patch.dict(os.environ, {}, clear=True))
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)

    def _workstation(self, request: httpx2.Request) -> httpx2.Response:
        self.ws_requests.append(_rbac(request))
        return self.rig._handle(request)

    def wait(self, seconds: float) -> None:
        """Each wait of the workstation lets the controller take its requests."""
        self.store.clock.advance(seconds)
        with contextlib.suppress(Exception):
            self.acting.elect()
            self.acting.pump()
            self.acting.fleet_once()
        self.store.settle()

    def router_check(self, entry: dict[str, Any]) -> Any:
        """Return the outcome of a router-check Job against the fake routers.

        A fleet request's Job runs `host_http fleet` with the control token the Job holds. The rig
        runs every other router-check.
        """
        script = entry["command"][-1]
        if "host_http fleet" not in script:
            return self.gate_outcome(entry)
        self.commands.append(script)
        if "host_http control" in script and not any(
            router.controls for router in self.pair.routers.values()
        ):
            # The Job's wait for the router that controls the fleet ends without one.
            return Exit(1, "narwhal-host: no router controls the fleet at the pair\n")
        tokens = shlex.split(script.splitlines()[-1])
        request = json.loads(tokens[tokens.index("--request") + 1])
        bases = tokens[tokens.index("--request") + 2 :]
        token = (entry["env"].get("NARWHAL_ROUTER_TOKEN") or {}).get("valueFrom", {})
        held = CONTROL_SECRET if token.get("secretKeyRef") == self.rig.control_secret else ""
        out = io.StringIO()
        transport = httpx.MockTransport(self.pair.handle)

        router_client = fleet_routers.RouterClient

        def client(urls: Any, **options: Any) -> fleet_routers.RouterClient:
            return router_client(urls, transport=transport, retry_s=0.01, **options)

        with (
            patch.object(fleet_routers, "RouterClient", client),
            patch.dict(os.environ, {"NARWHAL_ROUTER_TOKEN": held}),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            try:
                code = host_fleet(request, bases)
            except ValueError as error:
                return Exit(1, f"narwhal-host: {error}\n")
        return Exit(code, out.getvalue())

    def fleet_command(self, *argv: str) -> tuple[int, dict[str, Any], str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(
                [
                    "fleet",
                    *argv,
                    "--target",
                    "kubernetes",
                    "--namespace",
                    NAMESPACE,
                    "--format",
                    "json",
                ]
            )
        result = json.loads(out.getvalue())
        self.assertEqual(result["exit_code"], code)
        return code, result, err.getvalue()

    def answers(self) -> list[dict[str, Any]]:
        return list(self.status().get("fleetRequests") or [])

    def controller_log(self) -> list[dict[str, Any]]:
        path = record.path(self.directory())
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def request(self, verb: str, engines: list[str] = (), nonce: str | None = None) -> str:  # type: ignore[assignment]
        nonce = nonce or uuid.uuid4().hex
        value = kubernetes_fleet.Request(nonce, verb, tuple(engines)).value()
        self.annotate({kubernetes_fleet.FLEET_REQUEST: value})
        return nonce


class WorkstationTests(FleetRequestTest):
    def test_a_drain_runs_in_a_router_check_job_and_is_answered_in_the_status(self):
        code, result, _ = self.fleet_command("drain", "n2", "--deadline", "60")
        self.assertEqual((code, result["status"]), (0, "success"), result)
        data = result["data"]
        self.assertEqual(data["target"], "kubernetes")
        self.assertEqual(data["namespace"], NAMESPACE)
        self.assertEqual(data["router"], self.urls[1])
        [change] = data["changes"]
        self.assertEqual(change["body"], {"engines": ["n2"], "restart": False, "deadline_s": 60.0})
        self.assertEqual(self.fleet_state.states["n2"], "drained")
        self.assertEqual(self.pair.posts(), [(self.urls[1], "/narwhal/lifecycle/drain")])
        # The Job first waits for the one router that controls the fleet.
        [script] = self.commands
        self.assertIn("host_http control", script)
        # The answer carries the result by the request's nonce.
        [answer] = self.answers()
        self.assertEqual(answer["nonce"], data["nonce"])
        self.assertEqual((answer["verb"], answer["outcome"]), ("drain", "ok"))
        self.assertEqual(json.loads(answer["result"])["changes"][0]["engine"], "n2")
        # The controller logs the action in the fleet's run directory, privately.
        [logged] = self.controller_log()
        self.assertEqual((logged["action"], logged["nonce"]), ("drain", data["nonce"]))
        mode = stat.S_IMODE(record.path(self.directory()).stat().st_mode)
        self.assertEqual(mode, 0o600)
        # The Job is gone once read; its log stays in the run directory.
        self.assertFalse(
            [
                j
                for j in self.rig.live_jobs()
                if j["metadata"]["labels"].get(fleet_resource.GATE_LABEL) == "router-check"
            ]
        )
        self.assertTrue(list((self.directory() / "fleet" / "logs").glob("router-check-*.log")))

    def test_the_workstation_only_annotates_a_fleet_another_manager_owns(self):
        code, _, _ = self.fleet_command("readmit", "n2")
        self.assertEqual(code, 1)
        writes = [r for r in self.ws_requests if r[0] in ("create", "apply", "patch", "delete")]
        self.assertEqual(set(writes), {("patch", fleet_resource.GROUP, "narwhalfleets")})
        # The fleet's spec stays Helm's.
        managers = {
            m["manager"]
            for m in self.fleet()["metadata"]["managedFields"]
            if m.get("fieldsV1", {}).get("f:spec")
        }
        self.assertEqual(managers, {"helm"})

    def test_status_and_reset_carry_the_fleet_file_the_routers_run(self):
        self.fleet_state.states["n1"] = "drained"
        code, result, _ = self.fleet_command("status")
        self.assertEqual((code, result["status"]), (3, "degraded"))
        self.assertEqual(
            result["data"]["differences"],
            [{"engine": "n1", "difference": "drained", "error": None}],
        )
        # A status needs no lease-holder wait, and changes nothing the log records.
        self.assertNotIn("host_http control", self.commands[-1])
        self.assertEqual(self.controller_log(), [])
        self.store.clock.advance(kubernetes_fleet.REQUEST_INTERVAL_SECONDS)
        code, result, _ = self.fleet_command("reset")
        self.assertEqual((code, result["status"]), (0, "success"), result)
        self.assertEqual(self.fleet_state.states["n1"], "active")
        self.assertEqual([entry["action"] for entry in self.controller_log()], ["reset"])

    def test_a_run_directory_takes_the_workstations_own_action_log(self):
        run = self.root / "workstation-run"
        run.mkdir(mode=0o700)
        live = self.fleet()["metadata"]
        kubernetes_target._private(
            run / kubernetes_cli.FLEET_FILE,
            {"namespace": NAMESPACE, "name": live["name"], "uid": live["uid"], "context": ""},
        )
        code, result, _ = self.fleet_command("drain", "n2", "--run", str(run))
        self.assertEqual(code, 0)
        [logged] = [json.loads(line) for line in record.path(run).read_text().splitlines()]
        self.assertEqual(logged["nonce"], result["data"]["nonce"])
        # A run directory of another fleet is refused.
        found = json.loads((run / kubernetes_cli.FLEET_FILE).read_text())
        found["uid"] = "00000000-0000-4000-8000-000000000000"
        (run / kubernetes_cli.FLEET_FILE).write_text(json.dumps(found))
        code, result, _ = self.fleet_command("drain", "n2", "--run", str(run))
        self.assertEqual(code, 2)
        self.assertIn("start a new run directory", result["errors"][0]["message"])

    def test_a_request_the_controller_cannot_run_is_an_error_with_its_reason(self):
        code, result, _ = self.fleet_command("drain", "n9")
        self.assertEqual(code, 1)
        self.assertIn("unknown engine n9", result["errors"][0]["message"])
        for router in self.pair.routers.values():
            router.controls = False
        self.store.clock.advance(kubernetes_fleet.REQUEST_INTERVAL_SECONDS)
        code, result, _ = self.fleet_command("drain", "n2")
        self.assertEqual((code, result["status"]), (4, "error"))
        self.assertIn("the controller ran no request", result["errors"][0]["message"])
        self.assertIn("no router controls the fleet", self.answers()[-1]["error"])
        self.assertIn("no router controls the fleet", result["errors"][0]["message"])

    def test_the_workstation_asks_again_once_another_request_replaces_its_own(self):
        # Another workstation sets the annotation before the controller takes this one's request.
        pump = self.acting.pump
        replaced: list[str] = []

        def replacing_pump() -> None:
            if not replaced:
                replaced.append(self.request("status"))
            pump()

        started = self.store.clock()
        with patch.object(self.acting, "pump", replacing_pump):
            code, result, _ = self.fleet_command("status")
        self.assertEqual(code, 0, result)
        self.assertLess(self.store.clock() - started, 2 * kubernetes_cli.REPLACED_SECONDS)
        nonces = [a["nonce"] for a in self.answers()]
        self.assertEqual(nonces, [replaced[0], result["data"]["nonce"]])

    def test_no_answer_within_the_timeout_is_a_follow_timeout(self):
        with patch.object(self.acting, "fleet_once", lambda: 0):
            code, result, _ = self.fleet_command("status", "--timeout", "30")
        self.assertEqual((code, result["status"]), (4, "error"))
        self.assertEqual(result["errors"][0]["code"], "follow_timeout")


class ControllerTests(FleetRequestTest):
    def test_one_request_per_fleet_is_taken_each_interval(self):
        first = self.request("status")
        self.acting.pump()
        self.assertEqual(self.acting.fleet_once(), 1)
        second = self.request("status")
        self.acting.pump()
        self.acting.fleet_once()
        self.assertEqual([a["nonce"] for a in self.answers()], [first])
        self.store.clock.advance(kubernetes_fleet.REQUEST_INTERVAL_SECONDS)
        self.acting.fleet_once()
        self.assertEqual([a["nonce"] for a in self.answers()], [first, second])

    def test_a_request_while_another_runs_is_answered_running(self):
        running = uuid.uuid4().hex
        self.acting._fleet_running = running
        nonce = self.request("status")
        self.acting.pump()
        [answer] = self.answers()
        self.assertEqual(
            answer, {"nonce": nonce, "verb": "status", "error": kubernetes_fleet.RUNNING}
        )
        self.assertEqual(self.commands, [])

    def test_a_status_write_and_a_running_answer_take_the_locks_in_one_order(self):
        # The informer's handler answers a request that arrives while another runs, under the
        # informer's lock. A pass's status write holds the status lock meanwhile. Both finish.
        controller = self.acting
        controller._fleet_running = uuid.uuid4().hex
        nonce = self.request("status")
        fleet = self.fleet()
        status_lock = controller._status_lock
        worker = threading.current_thread()
        waiting = threading.Event()

        class Watched:
            """The status lock, which lets the handler queue on it while the worker holds it."""

            def __enter__(self) -> None:
                if threading.current_thread() is not worker:
                    waiting.set()
                    status_lock.acquire()
                    return
                status_lock.acquire()
                handler = threading.Thread(
                    target=controller.informer._apply,
                    args=(WatchEvent("MODIFIED", fleet),),
                    daemon=True,
                )
                handler.start()
                waiting.wait(5)
                time.sleep(0.1)

            def __exit__(self, *exc: object) -> None:
                status_lock.release()

        def publish() -> None:
            nonlocal worker
            worker = threading.current_thread()
            controller._publish(fleet, kubernetes_controller._Outcome())

        controller._status_lock = Watched()  # type: ignore[assignment]
        thread = threading.Thread(target=publish, daemon=True)
        thread.start()
        thread.join(5)
        self.assertFalse(thread.is_alive(), "the status write waits on the informer")
        deadline = time.monotonic() + 5
        while nonce not in [a["nonce"] for a in self.answers()] and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIn(
            {"nonce": nonce, "verb": "status", "error": kubernetes_fleet.RUNNING}, self.answers()
        )

    def test_the_workstation_asks_again_after_a_running_answer(self):
        calls = []
        take = kubernetes_controller.Controller._take_fleet_request

        def busy_once(controller: Any, key: str, fleet: dict, *, deleted: bool) -> None:
            calls.append(key)
            if len(calls) == 1:
                controller._fleet_running = uuid.uuid4().hex
                try:
                    take(controller, key, fleet, deleted=deleted)
                finally:
                    controller._fleet_running = None
                return
            take(controller, key, fleet, deleted=deleted)

        with patch.object(kubernetes_controller.Controller, "_take_fleet_request", busy_once):
            code, result, _ = self.fleet_command("status")
        self.assertEqual(code, 0)
        nonces = [a["nonce"] for a in self.answers()]
        self.assertEqual(len(set(nonces)), 2)
        self.assertEqual(self.answers()[0]["error"], kubernetes_fleet.RUNNING)
        self.assertEqual(nonces[-1], result["data"]["nonce"])

    def test_an_invalid_request_is_answered_with_why_and_runs_nothing(self):
        nonce = uuid.uuid4().hex
        self.annotate(
            {
                kubernetes_fleet.FLEET_REQUEST: json.dumps(
                    {"nonce": nonce, "verb": "pause", "engines": ["n1"]}
                )
            }
        )
        self.acting.pump()
        self.acting.fleet_once()
        [answer] = self.answers()
        self.assertEqual(answer["nonce"], nonce)
        self.assertNotIn("verb", answer)
        self.assertIn("verb must be one of status, drain, readmit, reset", answer["error"])
        # One without a nonce gets no answer.
        self.store.clock.advance(kubernetes_fleet.REQUEST_INTERVAL_SECONDS)
        self.annotate({kubernetes_fleet.FLEET_REQUEST: "not json"})
        self.acting.pump()
        self.acting.fleet_once()
        self.assertEqual(len(self.answers()), 1)
        self.assertEqual(self.commands, [])

    def test_a_request_whose_job_is_interrupted_is_answered_with_why(self):
        # The router-check Job ends unread, as when its pod is gone or the API stays down past its
        # limit. The request is answered. It does not stay in flight until the workstation's
        # timeout.
        for verb, engines, error in (
            ("drain", ["n1"], runner.Interrupted("Job x finished and no pod of it is left")),
            ("status", [], runner.Cancelled("fleet was cancelled")),
        ):
            with self.subTest(verb=verb):
                self.store.clock.advance(kubernetes_fleet.REQUEST_INTERVAL_SECONDS)
                nonce = uuid.uuid4().hex
                body = {"nonce": nonce, "verb": verb, **({"engines": engines} if engines else {})}
                self.annotate({kubernetes_fleet.FLEET_REQUEST: json.dumps(body)})
                self.acting.pump()

                def interrupted(*args: Any, error: Exception = error) -> Any:
                    raise error

                with patch.object(
                    kubernetes_target.KubernetesDeployment, "fleet_request", interrupted
                ):
                    self.acting.fleet_once()
                [answer] = [a for a in self.answers() if a["nonce"] == nonce]
                self.assertEqual(answer["verb"], verb)
                self.assertIn("router-check Job was interrupted", answer["error"])
                self.assertIn(str(error), answer["error"])
                self.assertEqual("whether the router ran" in answer["error"], verb == "drain")

    def test_a_request_a_restarted_controller_finds_in_flight_is_answered_with_why(self):
        # The controller before this one took the request, named it in the status and ended.
        for verb, engines in (("drain", ["n1"]), ("status", [])):
            with self.subTest(verb=verb):
                self.store.clock.advance(kubernetes_fleet.REQUEST_INTERVAL_SECONDS)
                nonce = uuid.uuid4().hex
                self.acting._fleet_answer(self.fleet(), {"nonce": nonce, "verb": verb})
                restarted = kubernetes_controller.Controller(
                    self.acting.client,
                    writer=self.acting.writer,
                    settings=self.acting.settings,
                    lease=self.acting.lease,
                    state=self.acting.state,
                    clock=self.store.clock,
                    monotonic=self.store.clock,
                )
                self.request(verb, engines, nonce=nonce)
                self.work(restarted)
                restarted.fleet_once()
                [answer] = [a for a in self.answers() if a["nonce"] == nonce]
                self.assertEqual(answer["verb"], verb)
                self.assertIn("the controller restarted while the request ran", answer["error"])
                self.assertEqual("whether the router ran" in answer["error"], verb == "drain")
                self.assertEqual(self.commands, [])

    def test_a_request_on_a_fleet_with_a_lost_node_is_answered(self):
        # A node loss stalls the controller's passes. A fleet request must not wait on the lost node
        # either. The passes that follow keep both the loss and the answer.
        node = self.store.get(NODE, None, "gpu-b")
        node["status"]["conditions"] = [{"type": "Ready", "status": "Unknown"}]
        self.store.put(node)
        self.age_links()
        self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
        self.assertTrue(self.acting.informer.resync())
        self.work(self.acting)
        started = self.store.clock()
        code, result, _ = self.fleet_command("drain", "n2", "--deadline", "60")
        self.assertEqual((code, result["status"]), (0, "success"), result)
        self.assertLess(self.store.clock() - started, kubernetes_target.CONTROL_SECONDS)
        self.assertEqual(self.fleet_state.states["n2"], "drained")
        [answer] = self.answers()
        self.assertEqual((answer["verb"], answer["outcome"]), ("drain", "ok"))
        self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
        self.assertTrue(self.acting.informer.resync())
        self.work(self.acting)
        self.assertEqual(self.condition(fleet_resource.READY)["reason"], "EngineNodeNotReady")
        self.assertEqual(self.answers(), [answer])

    def test_only_the_lease_holder_runs_requests(self):
        other = self.controller("controller-b")
        self.request("status")
        other.pump()
        self.assertEqual(other.fleet_once(), 0)
        self.assertEqual(self.commands, [])

    def test_the_status_keeps_the_latest_answers_and_a_pass_keeps_them(self):
        for _ in range(kubernetes_fleet.KEPT_ANSWERS + 2):
            self.request("status")
            self.acting.pump()
            self.acting.fleet_once()
            self.store.clock.advance(kubernetes_fleet.REQUEST_INTERVAL_SECONDS)
        kept = self.answers()
        self.assertEqual(len(kept), kubernetes_fleet.KEPT_ANSWERS)
        self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
        self.acting.informer.resync()
        self.work(self.acting)
        self.assertEqual(self.answers(), kept)

    def test_a_result_too_large_for_the_status_names_the_action_log(self):
        request = kubernetes_fleet.Request(uuid.uuid4().hex, "status")
        found = kubernetes_fleet.answer(
            request, {"outcome": "ok", "pad": "x" * 40000}, "router-check-0"
        )
        self.assertNotIn("result", found)
        self.assertIn("action log", found["error"])

    def test_request_values_are_checked(self):
        nonce = uuid.uuid4().hex
        for value, message in (
            ({"nonce": nonce, "verb": "drain"}, "drain names at least one engine"),
            ({"nonce": nonce, "verb": "status", "engines": ["n1"]}, "status names no engine"),
            ({"nonce": nonce, "verb": "readmit", "engines": ["n1", "n1"]}, "each engine once"),
            ({"nonce": nonce, "verb": "drain", "engines": ["a b"]}, "engine IDs"),
            ({"nonce": nonce, "verb": "readmit", "engines": ["n1"], "deadlineS": 5}, "drain only"),
            ({"nonce": nonce, "verb": "drain", "engines": ["n1"], "deadlineS": -1}, "positive"),
            ({"nonce": "x", "verb": "status"}, "nonce"),
            ({"nonce": nonce, "verb": "status", "extra": 1}, "holds only"),
        ):
            with self.assertRaisesRegex(ValueError, message):
                kubernetes_fleet.Request.parse(json.dumps(value))
