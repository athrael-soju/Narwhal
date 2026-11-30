"""`narwhal fleet` on SSH hosts, against fake routers of a pair.

The tests cover each verb by run directory and by `--router`, the lease holder a verb reaches, a
takeover between a read and an action, the action log and the exit codes, and the SSH forwards that
reach the fleet file's routers.
"""

from __future__ import annotations

import contextlib
import copy
import functools
import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import yaml

from narwhal.deployment import run_record
from narwhal.deployment.hosts import write_private
from narwhal.deployment.role_env import write_environment
from narwhal.dev import cli
from narwhal.fleet import cli as fleet_cli
from narwhal.fleet import record
from narwhal.fleet.routers import RouterClient
from narwhal.serving import app as serving_app
from tests.fixtures import fleet as fixture_fleet
from tests.fleet.fakes import ROUTER_A, ROUTER_B, TOKEN, Fleet, ForwardingSSH, Pair, entry

ROOT = Path(__file__).resolve().parents[2]
# The command's own way to the fleet file's routers, which FleetCommandTest replaces.
FORWARDED = fleet_cli.forwarded


def ssh_run(
    directory: Path,
    routers: list[str],
    engines: list[dict[str, Any]],
    discovered: dict[str, str] | None = None,
) -> None:
    """Return a private SSH run directory whose router-start and fleet-limits stages passed.

    With `discovered`, the run directory also holds its discover stage, whose `deployment.env` holds
    those variables.
    """
    directory.mkdir(mode=0o700)
    stages: dict[str, Any] = {}

    def stage(name: str, instance: str, files: dict[str, Any]) -> None:
        folder = f"stages/{name}/{instance + '/' if instance else ''}attempt-1"
        (directory / folder).mkdir(parents=True)
        for file, document in files.items():
            (directory / folder / file).write_text(json.dumps(document))
        stages[run_record.key(name, instance)] = {
            "stage": name,
            "scope": "host" if instance else "fleet",
            "instance": instance,
            "status": run_record.PASSED,
            "attempt": 1,
            "directory": folder,
            "definition": "sha256:" + "0" * 64,
            "input_digests": {},
            "outputs": [],
            "live_outputs": [],
            "products": {},
            "processes": [],
            "command": None,
            "started_at": 1.0,
            "ended_at": 2.0,
            "failure": None,
            "invalidation": None,
            "reused": None,
            "jobs": [],
            "job_uids": {},
            "stale_jobs": [],
            "reasons": ["no attempt yet"],
            "observed_at": {},
        }

    stage("fleet-limits", "", {"fleet.json": {"model": "m", "engines": engines}})
    if discovered is not None:
        stage("discover", "", {})
        config = directory / "stages/discover/attempt-1/config"
        config.mkdir()
        write_environment(config / "deployment.env", discovered)
    for number, url in enumerate(routers, 1):
        stage("router-start", f"router-{number}", {"router.json": {"url": url}})
    run_record.write(
        directory,
        {
            "run_id": "0123456789abcdef" * 2,
            "target": "ssh",
            "narwhal_version": "0.13.0",
            "revision": "test",
            "graph_sha256": "sha256:" + "0" * 64,
            "created_at": 1.0,
            "updated_at": 2.0,
            "lock": None,
            "stale_locks": [],
            "inputs": {},
            "until": None,
            "stages": stages,
        },
    )


def fleet_file(directory: Path) -> Path:
    """Return the example SSH fleet file with the fake routers' URLs.

    Its secrets file has mode 0600 and holds the control token.
    """
    document = yaml.safe_load((ROOT / "config/fleet.example.yaml").read_text())
    ssh = document["spec"]["ssh"]
    secrets = directory / "fleet-secrets.yaml"
    write_private(secrets, f'routerToken: "{TOKEN}"\n'.encode())
    ssh["secretsFile"] = str(secrets)
    ssh["router"]["url"] = ROUTER_A
    ssh["standby"]["url"] = ROUTER_B
    path = directory / "fleet.yaml"
    path.write_text(yaml.safe_dump(document))
    return path


class FleetCommandTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.engines = [entry("e0", "prefill"), entry("e1"), entry("e2")]
        self.fleet = Fleet(self.engines)
        self.pair = Pair(self.fleet)
        self.run_dir = self.root / "run"
        ssh_run(self.run_dir, [ROUTER_A, ROUTER_B], self.engines)
        transport = httpx.MockTransport(self.pair.handle)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(
            patch.object(
                fleet_cli,
                "RouterClient",
                functools.partial(RouterClient, transport=transport, retry_s=0.01),
            )
        )
        # The fake routers answer through the transport above, so the forwards that would
        # reach them hold no socket; `self.reached` lists each fleet reached over SSH.
        self.reached: list[Path] = []

        @contextlib.contextmanager
        def forwarded(env: dict[str, str], logs: Path):
            self.reached.append(logs)
            yield fleet_cli.Reach({}, [])

        stack.enter_context(patch.object(fleet_cli, "forwarded", forwarded))
        self.fleet_file = fleet_file(self.root)
        # The token comes from the fleet file's secrets file. The environment holds none.
        stack.enter_context(patch.dict(os.environ, {"NARWHAL_ROUTER_TOKEN": ""}))
        stack.enter_context(patch("narwhal.fleet.actions.POLL_SECONDS", 0.01))

    def with_fleet(self, argv: tuple[str, ...]) -> list[str]:
        """`argv` with `--fleet` beside `--run`, as an operator gives both."""
        if "--run" in argv and "--fleet" not in argv:
            return [*argv, "--fleet", str(self.fleet_file)]
        return list(argv)

    def fleet_command(self, *argv: str) -> tuple[int, dict[str, Any], str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["fleet", *self.with_fleet(argv), "--format", "json"])
        result = json.loads(out.getvalue())
        self.assertEqual(result["exit_code"], code)
        return code, result, err.getvalue()

    def text(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["fleet", *self.with_fleet(argv)])
        return code, out.getvalue(), err.getvalue()

    def _bare(self, *argv: str) -> tuple[int, dict[str, Any], str]:
        """Run `argv` as given, without the `--fleet` that `fleet_command` adds."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["fleet", *argv, "--format", "json"])
        return code, json.loads(out.getvalue()), err.getvalue()

    def logged(self) -> list[dict[str, Any]]:
        path = record.path(self.run_dir)
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]


class StatusTests(FleetCommandTest):
    def test_status_names_the_lease_holder_each_routers_readiness_and_the_membership(self):
        code, result, _ = self.fleet_command("status", "--run", str(self.run_dir))
        self.assertEqual((code, result["status"]), (0, "success"))
        data = result["data"]
        self.assertEqual(data["router"], ROUTER_B)
        self.assertEqual(data["lease"], {"router": ROUTER_B, "epoch": 7, "holder": ROUTER_B})
        self.assertEqual(
            [(r["url"], r["ready"], r["reason"]) for r in data["routers"]],
            [(ROUTER_A, False, "shadowing"), (ROUTER_B, True, None)],
        )
        self.assertEqual(
            [(row["engine"], row["role"], row["state"]) for row in data["membership"]["engines"]],
            [("e0", "prefill", "active"), ("e1", "decode", "active"), ("e2", "decode", "active")],
        )
        self.assertEqual(data["differences"], [])
        self.assertEqual((data["target"], data["run"]), ("ssh", str(self.run_dir.resolve())))
        # A status changes nothing, so it goes in no action log.
        self.assertEqual(self.logged(), [])
        self.assertEqual(self.pair.posts(), [])

    def test_status_lists_every_engine_that_differs_from_the_fleet_file(self):
        self.fleet.states["e0"] = "drained"
        self.fleet.ejected.add("e1")
        del self.fleet.members["e2"]
        del self.fleet.states["e2"]
        self.fleet.members["e9"] = entry("e9")
        self.fleet.states["e9"] = "active"
        code, result, _ = self.fleet_command("status", "--run", str(self.run_dir))
        self.assertEqual((code, result["status"]), (3, "degraded"))
        self.assertEqual(
            [(row["engine"], row["difference"]) for row in result["data"]["differences"]],
            [
                ("e0", "drained"),
                ("e1", "ejected"),
                ("e2", "not_a_member"),
                ("e9", "not_in_fleet_file"),
            ],
        )
        self.assertEqual(result["errors"][0]["code"], "fleet_differs")
        code, out, _ = self.text("status", "--run", str(self.run_dir))
        self.assertEqual(code, 3)
        self.assertIn("Router http://router-b.invalid:8000: holds the lease, ready", out)
        self.assertIn("  e2: not a member", out)

    def test_status_is_degraded_while_an_active_engine_is_quarantined(self):
        # Active, out of placement and quarantined, before the router's probe ejects it.
        self.fleet.quarantined.add("e1")
        code, result, _ = self.fleet_command("status", "--run", str(self.run_dir))
        self.assertEqual((code, result["status"]), (3, "degraded"))
        self.assertEqual(
            [(row["engine"], row["difference"]) for row in result["data"]["differences"]],
            [("e1", "quarantined")],
        )
        code, out, _ = self.text("status", "--run", str(self.run_dir))
        self.assertEqual(code, 3)
        self.assertIn("  e1: decode, active, out of placement, quarantined", out)
        self.assertIn("Differs from the fleet file:\n  e1: quarantined", out)

    def test_status_names_the_relaunch_an_engine_whose_kv_transfers_fail_needs(self):
        self.fleet.states["e1"] = "blocked"
        self.fleet.ejected.add("e1")
        self.fleet.errors["e1"] = "fabric e1->e0: EngineError: decode leg failed (502)"
        self.fleet.relaunch.add("e1")
        code, result, _ = self.fleet_command("status", "--run", str(self.run_dir))
        self.assertEqual((code, result["status"]), (3, "degraded"))
        [row] = result["data"]["differences"]
        self.assertEqual(
            (row["engine"], row["difference"], row["relaunch"]), ("e1", "blocked", True)
        )
        code, out, _ = self.text("status", "--run", str(self.run_dir))
        self.assertEqual(code, 3)
        self.assertIn(
            "    e1 needs a relaunch: its peers' KV transfers to its process fail, as after a long "
            "freeze. Stop its container on its host, then run narwhal deploy run --run "
            f"{self.run_dir.resolve()}.",
            out,
        )
        # A blocked engine that a new process would not help names no relaunch.
        self.fleet.relaunch.clear()
        code, out, _ = self.text("status", "--run", str(self.run_dir))
        self.assertNotIn("relaunch", out)

    def test_router_urls_take_the_place_of_the_fleet_files_routers(self):
        # A tunnel's address in place of the router the fleet file names.
        del self.fleet.members["e2"]
        del self.fleet.states["e2"]
        tunnel = "http://127.0.0.1:18000"
        moved = self.pair.routers.pop(ROUTER_B)
        moved.url = tunnel
        self.pair.routers[tunnel] = moved
        argv = ("status", "--run", str(self.run_dir), "--router", tunnel)
        code, result, _ = self.fleet_command(*argv)
        self.assertEqual(code, 3)
        self.assertEqual(result["data"]["router"], tunnel)
        self.assertEqual(
            result["data"]["differences"], [{"engine": "e2", "difference": "not_a_member"}]
        )
        # A fleet started by hand has no run, so status compares nothing.
        code, result, _ = self.fleet_command("status", "--router", tunnel)
        self.assertEqual((code, result["data"]["differences"]), (0, None))
        self.assertEqual({base for base, _, _ in self.pair.calls}, {tunnel})

    def test_a_lease_holder_that_is_not_ready_is_degraded_and_says_why(self):
        router = self.pair.routers[ROUTER_B]
        handle = router.handle

        def not_ready(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/ready":
                body = {
                    "status": "not_ready",
                    "control_ready": True,
                    "reason": "no available engines",
                }
                return httpx.Response(503, json=body)
            return handle(request)

        with patch.object(router, "handle", not_ready):
            code, result, _ = self.fleet_command("status", "--run", str(self.run_dir))
        self.assertEqual((code, result["status"]), (3, "degraded"))
        self.assertEqual(result["data"]["differences"], [])
        self.assertIn("is not ready: no available engines", result["errors"][0]["message"])

    def test_a_pair_whose_other_router_cannot_take_over_is_degraded_and_names_it(self):
        # Status reports the pair degraded when a router has lost its lease, answers /ready with
        # 503, and no router is left to take over.
        router = self.pair.routers[ROUTER_A]
        handle = router.handle
        answers = {
            "lease renewal failed": (503, {"control_ready": False}),
            "no fresh handoff": (503, {"control_ready": False}),
            "no answer": None,
        }
        for reason, answer in answers.items():

            def fenced(request: httpx.Request, answer=answer, reason=reason) -> httpx.Response:
                if request.url.path == "/ready":
                    if answer is None:
                        raise httpx.ConnectError("refused", request=request)
                    status, body = answer
                    return httpx.Response(status, json={**body, "reason": reason})
                return handle(request)

            with self.subTest(reason), patch.object(router, "handle", fenced):
                code, result, err = self.fleet_command("status", "--run", str(self.run_dir))
                self.assertEqual((code, result["status"]), (3, "degraded"))
                self.assertEqual(result["data"]["differences"], [])
                message = result["errors"][0]["message"]
                self.assertIn("no router stands by to take over", message)
                self.assertIn(f"{ROUTER_A} is {reason}", message)
                self.assertIn(message, err)

    def test_status_needs_no_control_token(self):
        code, _, _ = self.fleet_command("status", "--router", ROUTER_A, "--router", ROUTER_B)
        self.assertEqual(code, 0)

    def test_no_router_that_controls_the_fleet_is_an_error_that_names_the_reason(self):
        for router in self.pair.routers.values():
            router.controls = False
        code, result, _ = self.fleet_command(
            "status", "--run", str(self.run_dir), "--timeout", "0.2"
        )
        self.assertEqual((code, result["status"]), (4, "error"))
        self.assertEqual(result["errors"][0]["code"], "no_controller")
        self.assertIn("(shadowing)", result["errors"][0]["message"])
        self.assertEqual([r["ready"] for r in result["data"]["routers"]], [False, False])


class DrainTests(FleetCommandTest):
    def test_a_drain_reaches_only_the_lease_holder_and_is_logged(self):
        code, result, _ = self.fleet_command(
            "drain", "e1", "--run", str(self.run_dir), "--deadline", "60"
        )
        self.assertEqual((code, result["status"]), (0, "success"))
        self.assertEqual(self.pair.posts(), [(ROUTER_B, "/narwhal/lifecycle/drain")])
        [change] = result["data"]["changes"]
        # A drain for maintenance asks for no restart, so readmit alone brings the engine back.
        self.assertEqual(change["body"], {"engines": ["e1"], "restart": False, "deadline_s": 60.0})
        self.assertEqual((change["router"], change["status"]), (ROUTER_B, 200))
        self.assertEqual(change["before"]["state"], "active")
        self.assertEqual(self.fleet.states["e1"], "drained")
        # The result document is the action log's line, private in a private directory.
        [logged] = self.logged()
        self.assertEqual(logged, result["data"])
        path = record.path(self.run_dir)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertIn("finished_at", logged)

    def test_a_takeover_between_the_read_and_the_drain_is_refused_and_sent_nowhere_else(self):
        self.pair.routers[ROUTER_A].controls = True
        self.pair.routers[ROUTER_B].controls = False
        reads: list[int] = []

        def takeover(request: httpx.Request, count: int) -> bool:
            # Router A answers the state read just before the drain, then router B takes over.
            if request.url.path == "/narwhal/state" and request.url.host == "router-a.invalid":
                reads.append(count)
                return len(reads) == 2
            return False

        self.pair.takeover = takeover
        code, result, err = self.fleet_command("drain", "e1", "--run", str(self.run_dir))
        self.assertEqual((code, result["status"]), (1, "failed_gate"))
        self.assertEqual(result["errors"][0]["code"], "router_refused")
        # The drain went to router A, which lost the lease, and to no other router.
        self.assertEqual(self.pair.posts(), [(ROUTER_A, "/narwhal/lifecycle/drain")])
        [change] = result["data"]["changes"]
        self.assertEqual((change["outcome"], change["status"]), ("refused", 503))
        self.assertIn("no longer controls the fleet", change["error"])
        self.assertIn("sent to no other router", err)
        self.assertEqual(self.fleet.states["e1"], "active")
        # The engine's state after the refusal comes from the new lease holder.
        self.assertEqual(change["after"]["state"], "active")
        self.assertEqual(len(self.logged()), 1)

    def test_a_drain_of_several_engines_stops_at_the_first_refusal(self):
        self.fleet.refusals[("/narwhal/lifecycle/drain", "e1")] = (409, "one engine must stay")
        code, result, _ = self.fleet_command("drain", "e0", "e1", "e2", "--run", str(self.run_dir))
        self.assertEqual(code, 1)
        self.assertEqual(
            [(c["engine"], c["outcome"]) for c in result["data"]["changes"]],
            [("e0", "ok"), ("e1", "refused"), ("e2", "not_sent")],
        )
        self.assertEqual(result["data"]["changes"][1]["error"], "one engine must stay")
        self.assertEqual(len(self.pair.posts()), 2)

    def test_a_name_the_fleet_does_not_hold_is_refused_with_the_engine_ids_it_does(self):
        # An engine pod's role name is no engine ID.
        for verb in ("drain", "readmit"):
            with self.subTest(verb):
                code, result, err = self.fleet_command(verb, "engine-2", "--run", str(self.run_dir))
                self.assertEqual((code, result["status"]), (1, "failed_gate"))
                [change] = result["data"]["changes"]
                self.assertEqual(
                    change["error"], "unknown engine engine-2; the fleet's engines are e0, e1, e2"
                )
                self.assertIn("the fleet's engines are e0, e1, e2", err)

    def test_wait_follows_the_drain_until_the_engine_is_drained(self):
        self.fleet.drain_reads = 3
        code, result, _ = self.fleet_command("drain", "e1", "--run", str(self.run_dir), "--wait")
        self.assertEqual(code, 0)
        [change] = result["data"]["changes"]
        self.assertEqual(change["waited"]["state"], "drained")
        self.assertEqual(change["after"]["state"], "drained")

    def test_a_drain_never_drained_fails_and_one_past_its_deadline_is_degraded(self):
        self.fleet.drain_reads = 10**6
        code, result, _ = self.fleet_command(
            "drain", "e1", "--run", str(self.run_dir), "--wait", "--timeout", "0.3"
        )
        self.assertEqual((code, result["status"]), (4, "error"))
        self.assertIn("was draining after 0.3 s", result["data"]["changes"][0]["error"])
        self.fleet.drain_reads = 0
        self.fleet.drain_to = "deadline_exceeded"
        code, result, _ = self.fleet_command("drain", "e2", "--run", str(self.run_dir), "--wait")
        self.assertEqual((code, result["status"]), (3, "degraded"))
        self.assertIn("passed its drain deadline", result["data"]["changes"][0]["error"])

    def test_an_action_needs_the_control_token(self):
        # A fleet started by hand has no fleet file, so the token comes from the environment.
        code, result, _ = self.fleet_command("drain", "e1", "--router", ROUTER_B)
        self.assertEqual((code, result["status"]), (2, "invalid_input"))
        self.assertIn("NARWHAL_ROUTER_TOKEN", result["errors"][0]["message"])
        self.assertEqual(self.pair.posts(), [])

    def test_an_action_on_a_run_another_runner_holds_is_refused(self):
        with run_record.locked(self.run_dir):
            code, result, _ = self.fleet_command("drain", "e1", "--run", str(self.run_dir))
        self.assertEqual((code, result["status"]), (4, "error"))
        self.assertEqual(self.pair.posts(), [])
        self.assertEqual(self.logged(), [])

    def test_a_drain_by_router_url_logs_nothing(self):
        with patch.dict(os.environ, {"NARWHAL_ROUTER_TOKEN": TOKEN}):
            code, result, _ = self.fleet_command(
                "drain", "e1", "--router", ROUTER_A, "--router", ROUTER_B
            )
        self.assertEqual(code, 0)
        self.assertIsNone(result["data"]["run"])
        self.assertFalse(record.path(self.run_dir).exists())


class ReadmitTests(FleetCommandTest):
    def test_readmit_returns_a_drained_engine(self):
        self.fleet.states["e1"] = "drained"
        code, out, _ = self.text("readmit", "e1", "--run", str(self.run_dir))
        self.assertEqual(code, 0)
        self.assertEqual(self.fleet.states["e1"], "active")
        self.assertIn(f"readmit e1 at {ROUTER_B}: ok", out)

    def test_a_refused_readmission_names_the_routers_reason_and_stops(self):
        self.fleet.states["e0"] = self.fleet.states["e1"] = "drained"
        self.fleet.refusals[("/narwhal/lifecycle/readmit", "e0")] = (
            409,
            "engine e0 requires a process start newer than its drain record",
        )
        code, result, _ = self.fleet_command("readmit", "e0", "e1", "--run", str(self.run_dir))
        self.assertEqual((code, result["status"]), (1, "failed_gate"))
        self.assertEqual(
            [(c["engine"], c["outcome"]) for c in result["data"]["changes"]],
            [("e0", "refused"), ("e1", "not_sent")],
        )
        self.assertIn("requires a process start", result["errors"][0]["message"])
        self.assertEqual(self.fleet.states["e1"], "drained")


class ResetTests(FleetCommandTest):
    def test_reset_readmits_held_engines_rejoins_missing_ones_and_keeps_extra_members(self):
        self.fleet.states["e0"] = "drained"
        self.fleet.states["e1"] = "blocked"
        self.fleet.ejected.add("e1")
        del self.fleet.members["e2"]
        del self.fleet.states["e2"]
        self.fleet.members["e9"] = entry("e9")
        self.fleet.states["e9"] = "active"
        code, result, _ = self.fleet_command("reset", "--run", str(self.run_dir))
        self.assertEqual((code, result["status"]), (0, "success"), result)
        changes = [(c["action"], c["engine"], c["outcome"]) for c in result["data"]["changes"]]
        self.assertEqual(
            changes,
            [
                ("readmit", "e0", "ok"),
                ("readmit", "e1", "ok"),
                ("none", "e9", "ok"),
                ("join", "e2", "ok"),
            ],
        )
        join = result["data"]["changes"][3]
        self.assertEqual(join["body"], self.engines[2])
        self.assertEqual(self.fleet.members["e2"], self.engines[2])
        self.assertIn("e9", self.fleet.members)
        self.assertEqual(result["data"]["differences"], [])
        self.assertEqual(
            self.pair.posts(),
            [
                (ROUTER_B, "/narwhal/lifecycle/readmit"),
                (ROUTER_B, "/narwhal/lifecycle/readmit"),
                (ROUTER_B, "/narwhal/engines"),
            ],
        )
        self.assertEqual(len(self.logged()), 1)

    def test_reset_leaves_a_draining_or_ejected_engine_to_the_router_and_is_degraded(self):
        self.fleet.drain_reads = 10**6
        self.fleet.states["e0"] = "draining"
        self.fleet.ejected.add("e1")
        code, result, _ = self.fleet_command("reset", "--run", str(self.run_dir))
        self.assertEqual((code, result["status"]), (3, "degraded"))
        self.assertEqual(self.pair.posts(), [])
        reasons = {c["engine"]: c["reason"] for c in result["data"]["changes"]}
        self.assertIn("draining", reasons["e0"])
        self.assertIn("router's own recovery", reasons["e1"])
        self.assertEqual(
            [(row["engine"], row["difference"]) for row in result["data"]["differences"]],
            [("e0", "draining"), ("e1", "ejected")],
        )

    def test_a_refused_join_is_reported_and_reset_carries_on(self):
        self.fleet.states["e0"] = "drained"
        del self.fleet.members["e2"]
        del self.fleet.states["e2"]
        self.fleet.refusals[("/narwhal/engines", "e2")] = (409, "generation: no completion")
        code, result, _ = self.fleet_command("reset", "--run", str(self.run_dir))
        self.assertEqual(code, 1)
        outcomes = {c["engine"]: c["outcome"] for c in result["data"]["changes"]}
        self.assertEqual(outcomes, {"e0": "ok", "e2": "refused"})
        self.assertIn("failed checks: generation: no completion", result["errors"][0]["message"])

    def test_an_endpoint_that_does_not_resolve_is_never_sent(self):
        engines = copy.deepcopy(self.engines)
        engines[2]["url"] = "${NARWHAL_E2_URL}"
        limits = self.run_dir / "stages/fleet-limits/attempt-1/fleet.json"
        limits.write_text(json.dumps({"engines": engines}))
        del self.fleet.members["e2"]
        del self.fleet.states["e2"]
        argv = ("reset", "--run", str(self.run_dir))
        code, result, _ = self.fleet_command(*argv)
        self.assertEqual(code, 1)
        self.assertIn("does not resolve", result["data"]["changes"][-1]["error"])
        self.assertEqual(self.pair.posts(), [])
        with patch.dict(os.environ, {"NARWHAL_E2_URL": "http://e2.invalid:8001"}):
            code, result, _ = self.fleet_command(*argv)
        self.assertEqual(code, 0)
        self.assertEqual(self.fleet.members["e2"]["url"], "http://e2.invalid:8001")

    def test_reset_rejoins_an_engine_whose_url_discovery_derived(self):
        # Discovery writes each engine's endpoints as references into the fleet file. It writes
        # their values into deployment.env. Neither the shell nor the fleet file holds the values.
        references = [
            {
                **engine,
                "url": f"${{NARWHAL_NODE_{n}_URL}}",
                "attestation_url": f"${{NARWHAL_NODE_{n}_ATTESTATION_URL}}",
            }
            for n, engine in enumerate(self.engines, 1)
        ]
        discovered = {
            **{f"NARWHAL_NODE_{n}_URL": e["url"] for n, e in enumerate(self.engines, 1)},
            **{
                f"NARWHAL_NODE_{n}_ATTESTATION_URL": e["attestation_url"]
                for n, e in enumerate(self.engines, 1)
            },
        }
        run_dir = self.root / "discovered-run"
        ssh_run(run_dir, [ROUTER_A, ROUTER_B], references, discovered)
        del self.fleet.members["e2"]
        del self.fleet.states["e2"]
        self.assertFalse(any(name.startswith("NARWHAL_NODE_") for name in os.environ))
        code, result, _ = self.fleet_command("reset", "--run", str(run_dir))
        self.assertEqual((code, result["status"]), (0, "success"), result)
        join = result["data"]["changes"][-1]
        self.assertEqual((join["action"], join["engine"], join["outcome"]), ("join", "e2", "ok"))
        self.assertEqual(self.fleet.members["e2"], self.engines[2])
        self.assertEqual(result["data"]["differences"], [])


class DefaultTests(FleetCommandTest):
    def test_the_fleet_file_and_run_directory_default_to_those_narwhal_deploy_keeps(self):
        import argparse
        import shutil

        from narwhal.deployment import cli as deploy_cli

        work = self.root / "workstation"
        work.mkdir()
        shutil.copy(self.fleet_file, work / "narwhal-fleet.yaml")
        previous = Path.cwd()
        os.chdir(work)
        self.addCleanup(os.chdir, previous)
        run = deploy_cli._default_run(
            argparse.Namespace(fleet=Path("narwhal-fleet.yaml"), target="ssh")
        )
        # Without the run directory, status still reads the default fleet file.
        code, result, _ = self._bare("status")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.logged(), [])
        shutil.copytree(self.run_dir, run)
        code, result, _ = self._bare("drain", "e1")
        self.assertEqual((code, result["status"]), (0, "success"), result)
        self.run_dir = work / run
        self.assertEqual([entry["action"] for entry in self.logged()], ["drain"])


class OptionTests(FleetCommandTest):
    def test_options_that_do_not_go_together_are_refused(self):
        run = str(self.run_dir)
        for argv, message in (
            (("status",), "name the fleet with --fleet"),
            (("status", "--run", run, "--router", ROUTER_A), "--run goes with --fleet"),
            (("reset", "--fleet", str(self.fleet_file)), "reset needs --run"),
            (("status", "--router", ROUTER_A, "--namespace", "fleet"), "--namespace names"),
            (("drain", "e1", "--target", "kubernetes", "--router", ROUTER_A), "on Kubernetes"),
            (("drain", "e1", "--target", "kubernetes", "--wait"), "--wait follows a drain"),
            (("status", "--target", "kubernetes"), "name the fleet with --fleet, --namespace"),
        ):
            code, result, _ = self._bare(*argv)
            self.assertEqual(code, 2, argv)
            self.assertIn(message, result["errors"][0]["message"], argv)
        self.assertEqual(self.pair.calls, [])

    def test_a_run_of_another_target_is_refused(self):
        found = run_record.read(self.run_dir)
        found["target"] = "kubernetes"
        run_record.write(self.run_dir, found)
        code, result, _ = self.fleet_command("status", "--run", str(self.run_dir))
        self.assertEqual(code, 2)
        self.assertIn("give --target kubernetes", result["errors"][0]["message"])

    def test_a_run_directory_other_users_may_enter_is_refused(self):
        self.run_dir.chmod(0o750)
        code, result, _ = self.fleet_command("drain", "e1", "--run", str(self.run_dir))
        self.assertEqual(code, 2)
        self.assertIn("chmod 700", result["errors"][0]["message"])
        self.assertEqual(self.pair.calls, [])

    def test_an_action_log_another_user_may_read_is_refused(self):
        (self.run_dir / "fleet").mkdir(mode=0o700)
        record.path(self.run_dir).write_text("")
        record.path(self.run_dir).chmod(0o644)
        with self.assertRaisesRegex(ValueError, "chmod 600"):
            record.append(self.run_dir, {"action": "drain"})


class ForwardTests(FleetCommandTest):
    """How routers are reached: SSH forwards for the fleet file, a direct URL for `--router`."""

    def setUp(self) -> None:
        super().setUp()
        self.ssh = ForwardingSSH(self.pair.handle, self.root)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        # The test uses the real forwards and the real client. Only httpx stands between the command
        # and the sockets.
        stack.enter_context(patch.object(fleet_cli, "forwarded", FORWARDED))
        stack.enter_context(
            patch.object(fleet_cli, "RouterClient", functools.partial(RouterClient, retry_s=0.01))
        )
        stack.enter_context(patch("narwhal.deployment.hosts.SSH", self.ssh))
        # Any connection to a router's own address fails the test.
        self.tcp = stack.enter_context(
            patch("httpcore._backends.auto.AutoBackend.connect_tcp", new_callable=AsyncMock)
        )
        self.tcp.side_effect = AssertionError("a router's address was connected to")

    def test_status_reaches_both_routers_through_forwards_to_their_hosts(self):
        code, result, _ = self.fleet_command("status", "--run", str(self.run_dir))
        self.assertEqual((code, result["status"]), (0, "success"), result)
        self.assertEqual(
            self.ssh.forwards,
            [
                ("host-a", "fleet", {"router": ("router-a.invalid", 8000)}),
                ("host-b", "fleet", {"standby-router": ("router-b.invalid", 8000)}),
            ],
        )
        # Each router is still named by its URL, in the requests and in the result.
        self.assertEqual({base for base, _, _ in self.pair.calls}, {ROUTER_A, ROUTER_B})
        self.assertEqual(result["data"]["router"], ROUTER_B)
        self.assertEqual(
            [(r["url"], r["ready"]) for r in result["data"]["routers"]],
            [(ROUTER_A, False), (ROUTER_B, True)],
        )
        self.tcp.assert_not_awaited()
        # The SSH log goes beside the run's other live checks.
        self.assertEqual(self.ssh.logs, [self.run_dir.resolve() / "live" / "fleet"])

    def test_a_drain_goes_through_the_forward_to_the_lease_holders_host(self):
        code, result, _ = self.fleet_command("drain", "e1", "--run", str(self.run_dir))
        self.assertEqual((code, result["status"]), (0, "success"), result)
        self.assertEqual(self.pair.posts(), [(ROUTER_B, "/narwhal/lifecycle/drain")])
        self.assertEqual(self.fleet.states["e1"], "drained")
        self.assertEqual([host for host, _, _ in self.ssh.forwards], ["host-a", "host-b"])
        self.tcp.assert_not_awaited()

    def test_status_without_a_run_directory_still_goes_over_ssh(self):
        code, result, _ = self.fleet_command("status", "--fleet", str(self.fleet_file))
        self.assertEqual((code, result["status"]), (0, "success"), result)
        self.assertEqual([host for host, _, _ in self.ssh.forwards], ["host-a", "host-b"])
        [logs] = self.ssh.logs
        self.assertRegex(str(logs), r"^runs/access-[0-9a-f]{32}$")
        self.tcp.assert_not_awaited()

    def test_a_router_url_is_called_directly_with_no_forward(self):
        direct = httpx.MockTransport(self.pair.handle)
        with patch.object(
            fleet_cli, "RouterClient", functools.partial(RouterClient, transport=direct)
        ):
            code, result, _ = self.fleet_command(
                "status", "--fleet", str(self.fleet_file), "--router", ROUTER_B
            )
        self.assertEqual((code, result["status"]), (0, "success"), result)
        self.assertEqual({base for base, _, _ in self.pair.calls}, {ROUTER_B})
        self.assertEqual((self.ssh.forwards, self.ssh.logs), ([], []))

    def test_a_forward_that_ssh_cannot_open_names_the_ssh_cause_and_its_log(self):
        self.ssh.refuse = ("host-a",)
        for verb in (("status",), ("drain", "e1")):
            code, result, err = self.fleet_command(*verb, "--run", str(self.run_dir))
            self.assertEqual((code, result["status"]), (4, "error"), result)
            [error] = result["errors"]
            self.assertEqual(error["code"], "operation_failed")
            self.assertEqual(
                error["message"],
                "cannot reach the router on host-a over SSH: ssh: connect to host 192.0.2.10 "
                f"port 22: Connection refused; ssh exited 255; inspect {self.root / 'host-a.log'}",
            )
            self.assertIn(error["message"], err)
            self.assertNotIn("Timeout", err)
        self.assertEqual((self.pair.calls, self.logged()), ([], []))

    def test_a_forward_whose_ssh_ended_explains_routers_that_do_not_answer(self):
        self.ssh.ended = ("host-a", "host-b")
        code, result, _ = self.fleet_command("status", "--run", str(self.run_dir))
        self.assertEqual((code, result["status"]), (4, "error"), result)
        self.assertIn(
            "cannot reach the router on host-a over SSH: Connection to 192.0.2.10 closed by "
            "remote host.; ssh exited 255; inspect ",
            result["errors"][0]["message"],
        )
        self.tcp.assert_not_awaited()

    def test_one_router_gets_one_forward(self):
        document = yaml.safe_load(self.fleet_file.read_text())
        ssh = document["spec"]["ssh"]
        for section in ("standby", "loadBalancer", "lease"):
            del ssh[section]
        # The third host ran only HAProxy and the witness.
        ssh["hosts"] = ssh["hosts"][:2]
        self.fleet_file.write_text(yaml.safe_dump(document))
        self.pair.routers[ROUTER_A].controls = True
        code, result, _ = self.fleet_command("status", "--fleet", str(self.fleet_file))
        self.assertEqual(code, 0, result)
        self.assertEqual(
            self.ssh.forwards, [("host-a", "fleet", {"router": ("router-a.invalid", 8000)})]
        )
        self.assertEqual({base for base, _, _ in self.pair.calls}, {ROUTER_A})


class ClientSocketTests(unittest.TestCase):
    def test_a_socket_for_a_url_the_client_does_not_hold_is_refused(self):
        with self.assertRaisesRegex(ValueError, "reaches no router of the client"):
            RouterClient([ROUTER_A], timeout_s=1, sockets={ROUTER_B: "/nowhere.sock"})


class RealRouterTests(unittest.IsolatedAsyncioTestCase):
    """The requests `narwhal fleet` sends, against the router's own lifecycle API."""

    async def test_a_drain_and_a_readmit_reach_the_real_router_that_controls_the_fleet(self):
        from narwhal.fleet import actions

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        apps = {}
        for name in ("a", "b"):
            cfg = fixture_fleet(Path(folder.name) / name, engines=("e0", "e1", "e3"))
            cfg.state_path = Path(folder.name) / name / "handoff.json"
            app = serving_app.create_app(cfg, control_token=TOKEN)
            self.addAsyncCleanup(app.state.router.engines.aclose)
            apps[name] = app
        apps["a"].state.router.standby = True
        transports = {
            f"router-{name}.invalid": httpx.ASGITransport(app=app) for name, app in apps.items()
        }
        posts: list[str] = []

        class Hosts(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                if request.method == "POST":
                    posts.append(request.url.host)
                return await transports[request.url.host].handle_async_request(request)

        capture = AsyncMock(return_value=({"e0": 100}, {}))
        with patch.object(serving_app, "capture_process_identities", capture):
            async with RouterClient(
                [ROUTER_A, ROUTER_B],
                timeout_s=5,
                transport=Hosts(),
                headers={"Authorization": f"Bearer {TOKEN}"},
                retry_s=0.01,
            ) as client:
                drained = await actions.perform(
                    "drain", client, engines=["e0"], deadline_s=60, timeout_s=5, env={}
                )
                found = await actions.perform("status", client, timeout_s=5, env={})
        self.assertEqual(drained["outcome"], "ok", drained)
        self.assertEqual(drained["router"], ROUTER_B)
        self.assertEqual(posts, ["router-b.invalid"])
        held = apps["b"].state.router.lifecycle.records["e0"]
        self.assertEqual(held.state, "drained")
        # Readmission takes the same process back once its checks pass, with no restart.
        self.assertFalse(held.restart_required)
        self.assertEqual(drained["changes"][0]["after"]["state"], "drained")
        rows = {row["engine"]: row for row in found["membership"]["engines"]}
        self.assertEqual(rows["e0"]["state"], "drained")
        self.assertFalse(rows["e0"]["accepts_new"])
        self.assertEqual(
            [(r["url"], r["control_ready"]) for r in found["routers"]],
            [(ROUTER_A, False), (ROUTER_B, True)],
        )
