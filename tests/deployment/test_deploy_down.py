"""What `narwhal deploy down` and `status` find and stop, and what a rerun takes over."""

import contextlib
import dataclasses
import hashlib
import io
import json
import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

from narwhal.deployment.pipeline import run_record
from narwhal.deployment.spec import hosts
from narwhal.deployment.ssh import listen_ports
from narwhal.deployment.ssh.target import deployment as deploy
from narwhal.deployment.ssh.target import teardown
from tests.deployment import deploy_hosts, fleet_files
from tests.deployment.deploy_hosts import (
    DeployCase,
)


class DeployTests(DeployCase):
    def docker_shows(self) -> Any:
        real = listen_ports.inspect_host

        def token(launch: str) -> str:
            return hashlib.sha256(launch.encode()).hexdigest()[:32]

        def inspect(ssh: Any, host: Any, ports: Any, own: Any, asks: Any = None) -> Any:
            run_id = run_record.read(self.run)["run_id"]
            fleet = self.fleet
            held: dict[str, dict[str, str]] = {}
            for unit, (cid, _, _) in fleet.units.items():
                where, name = unit.split(":", 1)
                if where == host.id and unit not in fleet.units_exited:
                    process = name.removeprefix(f"narwhal-{run_id}-")
                    held[process] = {"ID": cid, "Names": name, "Labels": f"io.narwhal.run={run_id}"}
            if "load-balancer" in fleet.containers and fleet.balancer_of[0] == host.id:
                held["load-balancer"] = {
                    "ID": fleet.containers["load-balancer"][0] * 2,
                    "Names": f"narwhal-{run_id}-load-balancer",
                    "Labels": f"io.narwhal.run={run_id}",
                }
            files = fleet.host_files.setdefault(host.id, {})
            for role in (r for r in host.roles if r.startswith("engine-")):
                launches = [
                    launch for launch in [*fleet.used, *fleet.strays] if f"/{role}/" in launch
                ]
                files[f"launch.{role}"] = "".join(
                    json.dumps({"label": token(launch)}) + "\n" for launch in launches
                ).encode()
                running = [
                    (launch, cid)
                    for launch, cid in [*fleet.used.items(), *fleet.strays.items()]
                    if f"/{role}/" in launch
                    and (
                        cid in fleet.strays.values() or fleet.containers.get(role, ("",))[0] == cid
                    )
                ]
                for launch, cid in running:
                    held[role] = {
                        "ID": cid * 2,
                        "Names": f"narwhal-{role}-{cid[:12]}",
                        "Labels": f"io.narwhal.launch={token(launch)}",
                    }
            listening, cgroups = [], []
            stack: list[dict[str, str]] = []
            if fleet.monitoring_up and fleet.monitoring_of[0] == host.id:
                directory = (
                    f"/home/deploy/Narwhal-deploy/{fleet.monitoring_of[1]}/runs/observability"
                )
                monitoring = [port for port in ports if port.process == "monitoring"]
                for (cid, service), port in zip(deploy_hosts._STACK, monitoring, strict=True):
                    stack.append(
                        {
                            "ID": cid,
                            "Names": f"narwhal-{service}-1",
                            "Labels": f"com.docker.compose.project.working_dir={directory}",
                            "Ports": f"127.0.0.1:{port.number}->{port.number}/tcp",
                        }
                    )
                    users = 'users:(("docker-proxy",pid=77,fd=4))'
                    listening.append(f"LISTEN 0 4096 127.0.0.1:{port.number} 0.0.0.0:* {users}\n")
            for pid, port in enumerate(ports, start=4000):
                if port.process in held:
                    users = f'users:(("narwhal",pid={pid},fd=3))'
                    listening.append(f"LISTEN 0 4096 0.0.0.0:{port.number} 0.0.0.0:* {users}\n")
                    cgroups.append(
                        f"{pid} 0::/system.slice/docker-{held[port.process]['ID']}.scope \n"
                    )
            fleet.listening[host.id] = "".join(listening)
            fleet.running[host.id] = [*held.values(), *stack]
            files["cgroups"] = "".join(cgroups).encode()
            checked = real(ssh, host, ports, own, asks)
            for role in getattr(asks, "launches", ()):
                self.assertIn(
                    f"/stages/engine-prepare/{role}/attempt-*/launch/docker-owner.json",
                    fleet.host_scripts[host.id],
                )
            return checked

        return patch.object(listen_ports, "inspect_host", inspect)

    def rerun_past_what_it_left(self) -> None:
        with self.docker_shows():
            code, result = self.deploy("plan")
            self.assertEqual(code, 0, result)
            code, result = self.deploy("run")
        self.assertEqual((code, result["status"]), (0, "success"), result)

    def fail_once(self, stage: str, operation: str, error: BaseException) -> Any:
        real = deploy_hosts._SSH.run
        pending = [error]

        def run(ssh: Any, host: Any, at: str, called: str, *args: Any, **kwargs: Any) -> Any:
            if pending and (at, called) == (stage, operation):
                raise pending.pop()
            return real(ssh, host, at, called, *args, **kwargs)

        return patch.object(deploy_hosts._SSH, "run", run)

    def test_a_rerun_takes_the_router_whose_start_failed_its_gate_for_its_own(self):
        self.fleet.overhead_problem = "median router overhead 0.2000s exceeds 0.05s"
        code, result = self.deploy("run")
        self.assertEqual((code, result["data"]["failed_stage"]), (1, "router-start[node-1]"))
        self.fleet.overhead_problem = None
        self.rerun_past_what_it_left()

    def test_a_rerun_takes_the_witness_whose_lease_read_failed_for_its_own(self):
        self.fleet.witness_unreachable = {"node-2"}
        code, result = self.deploy("run")
        self.assertEqual((code, result["data"]["failed_stage"]), (1, "witness-start"), result)
        self.fleet.witness_unreachable = set()
        self.rerun_past_what_it_left()

    def test_a_rerun_takes_the_load_balancer_whose_check_failed_for_its_own(self):
        failure = hosts.RemoteError("node-1", "load-balancer", "check the router", "log", ": 503")
        with self.fail_once("load-balancer", "check the router", failure):
            code, result = self.deploy("run")
        self.assertEqual((code, result["data"]["failed_stage"]), (4, "load-balancer"), result)
        self.assertIn("load-balancer", self.fleet.containers)
        self.rerun_past_what_it_left()

    def rerun_past_an_interrupted_engine_start(self, point: str) -> None:
        self.fleet.interrupt_start["engine-1"] = point
        code, result = self.deploy("run", "--concurrency", "1")
        self.assertEqual(code, 130, result)
        self.assertTrue(self.fleet.strays or self.fleet.used)
        self.rerun_past_what_it_left()

    def test_a_rerun_takes_the_engine_an_unrecorded_start_created_for_its_own(self):
        self.rerun_past_an_interrupted_engine_start("created")

    def test_a_rerun_takes_the_engine_an_interrupted_start_left_for_its_own(self):
        self.rerun_past_an_interrupted_engine_start("recorded")

    def test_a_rerun_takes_the_sidecar_an_interrupted_start_left_for_its_own(self):
        real = deploy_hosts._Units.start

        def start(units: Any, spec: Any, **kwargs: Any) -> Any:
            started = real(units, spec, **kwargs)
            if spec.name == "sidecar-1" and not self.fleet.calls["interrupted sidecar"]:
                self.fleet.calls["interrupted sidecar"] += 1
                raise KeyboardInterrupt
            return started

        with patch.object(deploy_hosts._Units, "start", start):
            code, result = self.deploy("run")
        self.assertEqual(code, 130, result)
        self.assertTrue(any(unit.endswith("-sidecar-1") for unit in self.fleet.units))
        self.rerun_past_what_it_left()

    def test_a_rerun_takes_the_monitoring_stack_an_interrupted_start_left_for_its_own(self):
        self.fleet.interrupt_at = "read the monitoring containers"
        code, result = self.deploy("run")
        self.assertEqual(code, 130, result)
        self.assertTrue(self.fleet.monitoring_up)
        self.rerun_past_what_it_left()

    def test_a_rerun_takes_the_router_an_interrupted_start_left_for_its_own(self):
        self.fleet.interrupt_at = "ask which router controls the fleet"
        code, result = self.deploy("run")
        self.assertEqual(code, 130, result)
        self.assertTrue(any(unit.endswith("-router") for unit in self.fleet.units))
        self.rerun_past_what_it_left()

    def test_down_stops_what_the_run_started(self):
        self.deploy("run")
        code, result = self.deploy("down")
        self.assertEqual(code, 0)
        names = {(p["name"], p["stopped"]) for p in result["data"]["processes"]}
        self.assertEqual(
            names,
            {
                ("monitoring", True),
                ("load-balancer", True),
                ("witness", True),
                ("router", True),
                ("sidecar-1", True),
                ("sidecar-2", True),
                ("engine-1", True),
                ("engine-2", True),
            },
        )
        self.assertEqual(self.fleet.units, {})
        self.assertEqual(set(self.fleet.containers), set())
        self.assertFalse(self.fleet.monitoring_up)

    def test_down_removes_the_runs_exited_engine_containers(self):
        self.deploy("run")
        recorded, _ = self.fleet.containers.pop("engine-2")
        self.fleet.exited = {recorded: "engine-2", "e" * 64: "engine-2"}
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        engine = next(p for p in result["data"]["processes"] if p["name"] == "engine-2")
        self.assertFalse(engine["stopped"])
        self.assertEqual(engine["removed_exited"], ["e" * 64])
        self.assertEqual(self.fleet.exited, {})
        self.assertIn(recorded, self.fleet.removed)

    def test_down_removes_every_monitoring_container_when_one_has_exited(self):
        self.deploy("run")
        self.fleet.monitoring_exited = {"g1"}
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        [monitoring] = [p for p in result["data"]["processes"] if p["name"] == "monitoring"]
        self.assertTrue(monitoring["stopped"])
        self.assertEqual(monitoring["removed"], ["grafana", "prometheus", "renderer"])
        self.assertFalse(self.fleet.monitoring_up)

    def down_after_an_interrupted_start(self, point: str) -> dict:
        self.fleet.interrupt_start["engine-1"] = point
        code, result = self.deploy("run", "--concurrency", "1")
        self.assertEqual(code, 130, result)
        [left] = [*self.fleet.used.values(), *self.fleet.strays.values()]
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertIn(left, self.fleet.removed)
        self.assertNotIn("engine-1", self.fleet.containers)
        self.assertEqual(self.fleet.strays, {})
        [engine] = [p for p in result["data"]["processes"] if p["name"] == "engine-1"]
        return {**engine, "left": left}

    def test_down_stops_the_running_container_of_a_start_it_never_recorded(self):
        engine = self.down_after_an_interrupted_start("recorded")
        self.assertEqual(engine["removed_unrecorded"], [engine["left"]])
        self.assertTrue(engine["stopped"])

    def test_down_removes_a_container_an_interrupted_start_created(self):
        engine = self.down_after_an_interrupted_start("created")
        self.assertEqual(engine["removed_exited"], [engine["left"]])
        self.assertFalse(engine["stopped"])

    def test_down_finds_the_runs_containers_by_their_launch_label_on_the_host(self):
        root = Path(tempfile.mkdtemp())
        state = root / "docker"
        state.mkdir()
        stub = root / "bin/docker"
        stub.parent.mkdir()
        stub.write_text(
            "#!/bin/sh\n"
            f"cd {shlex.quote(str(state))}\n"
            'case "$1" in\n'
            'ps) label=${5#label=io.narwhal.launch=}; grep -l "^$label " * 2> /dev/null;;\n'
            'inspect) test -f "$4" && cut -d" " -f2 "$4";;\n'
            'rm) rm "$3";;\n'
            "esac\n"
        )
        stub.chmod(0o755)
        run_id = "r" * 8
        unrecorded, exited, other = "a" * 64, "b" * 64, "c" * 64
        (state / unrecorded).write_text("1" * 32 + " true\n")
        (state / exited).write_text("1" * 32 + " false\n")
        (state / other).write_text("2" * 32 + " true\n")
        stage = root / f"remote/runs/deploy/{run_id}/stages/engine-prepare/engine-1"
        for attempt, files in (
            (1, {"container.id": exited + "\n"}),
            (2, {"docker-owner.json": json.dumps({"label": "1" * 32})}),
        ):
            launch = stage / f"attempt-{attempt}/launch"
            launch.mkdir(parents=True)
            for name, data in files.items():
                (launch / name).write_text(data)

        class Shell:
            def run(self, host, stage, operation, script):
                env = {"PATH": f"{stub.parent}:/usr/bin:/bin"}
                done = subprocess.run(
                    ["sh", "-c", script], env=env, capture_output=True, text=True, check=True
                )
                return done.stdout

        left = teardown.Teardown._remove_launched(
            Shell(), None, str(root / "remote"), {"run_id": run_id}, "engine-1"
        )
        self.assertEqual(sorted(left), [(False, exited), (True, unrecorded)])
        self.assertEqual(sorted(path.name for path in state.iterdir()), [other])

    def process(self, result: dict, name: str, host: str = "node-1") -> dict:
        [process] = [
            p for p in result["data"]["processes"] if (p["name"], p["host"]) == (name, host)
        ]
        return process

    def test_down_removes_the_container_a_later_start_left_unrecorded(self):
        for name in ("router", "witness", "sidecar-1"):
            with self.subTest(name=name):
                self.deploy("run")
                unit = next(
                    unit
                    for unit in self.fleet.units
                    if unit.startswith("node-1:") and unit.endswith(f"-{name}")
                )
                _, invocation, restarts = self.fleet.units[unit]
                self.fleet.units[unit] = ("a-later-start", invocation, restarts)
                code, result = self.deploy("down")
                self.assertEqual(code, 0, result)
                process = self.process(result, name)
                self.assertTrue(process["stopped"])
                self.assertEqual(process["removed_unrecorded"], ["a-later-start"])
                self.assertEqual(self.fleet.units, {})

    def test_down_removes_the_router_an_interrupted_first_start_left(self):
        self.fleet.interrupt_at = "ask which router controls the fleet"
        code, result = self.deploy("run")
        self.assertEqual(code, 130, result)
        self.assertEqual(
            run_record.read(self.run)["stages"]["router-start[node-1]"]["processes"], []
        )
        [router] = [unit for unit in self.fleet.units if unit.endswith("-router")]
        container = self.fleet.units[router][0]
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertEqual(
            self.process(result, "router"),
            {
                "name": "router",
                "host": "node-1",
                "stopped": True,
                "removed_unrecorded": [container],
            },
        )
        self.assertEqual(self.fleet.units, {})

    def test_down_says_which_containers_no_record_named(self):
        self.fleet.interrupt_at = "ask which router controls the fleet"
        self.deploy("run")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = fleet_files.main(["deploy", "down", "--run", str(self.run)])
        self.assertEqual(code, 0)
        self.assertIn(
            "router on node-1: stopped; removed 1 running container of a start the run never "
            "recorded",
            out.getvalue().splitlines(),
        )

    def test_status_lists_each_container_the_run_never_recorded(self):
        self.fleet.interrupt_at = "ask which router controls the fleet"
        self.deploy("run")
        run_id = run_record.read(self.run)["run_id"]
        _, result = self.deploy("status")
        self.assertEqual(
            result["data"]["unrecorded"],
            [
                {
                    "host": "node-1",
                    "name": "router",
                    "container": f"narwhal-{run_id}-router",
                    "running": True,
                }
            ],
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            fleet_files.main(["deploy", "status", "--run", str(self.run)])
        self.assertIn(
            f"narwhal-{run_id}-router on node-1, the router: running, from a start the run never "
            "recorded; the next narwhal deploy run or down removes it",
            out.getvalue().splitlines(),
        )
        self.assertTrue(any(unit.endswith("-router") for unit in self.fleet.units))

    def test_status_lists_the_engine_container_of_a_start_the_run_never_recorded(self):
        self.fleet.interrupt_start["engine-1"] = "recorded"
        code, result = self.deploy("run", "--concurrency", "1")
        self.assertEqual(code, 130, result)
        [left] = self.fleet.used.values()
        code, result = self.deploy("status")
        self.assertEqual(
            result["data"]["unrecorded"],
            [{"host": "node-1", "name": "engine-1", "container": left[:12], "running": True}],
        )
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        code, result = self.deploy("status")
        self.assertEqual((code, result["data"]["unrecorded"]), (0, []), result)

    def test_down_removes_the_router_whose_start_failed_its_gate(self):
        self.fleet.overhead_problem = "median router overhead 0.2000s exceeds 0.05s"
        code, result = self.deploy("run")
        self.assertEqual(
            (code, result["data"]["failed_stage"]), (1, "router-start[node-1]"), result
        )
        self.assertTrue(any(unit.endswith("-router") for unit in self.fleet.units))
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertTrue(self.process(result, "router")["stopped"])
        self.assertEqual(self.fleet.units, {})

    def test_down_removes_an_exited_container_the_run_never_recorded(self):
        self.fleet.interrupt_at = "ask which router controls the fleet"
        self.deploy("run")
        [router] = [unit for unit in self.fleet.units if unit.endswith("-router")]
        self.fleet.units_exited = {router}
        container = self.fleet.units[router][0]
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertEqual(
            self.process(result, "router"),
            {"name": "router", "host": "node-1", "stopped": False, "removed_exited": [container]},
        )
        self.assertEqual(self.fleet.units, {})

    def test_down_removes_the_load_balancer_an_interrupted_start_left(self):
        self.fleet.interrupt_at = f"wait for {self.env['NARWHAL_LOAD_BALANCER_URL']}/ready"
        code, result = self.deploy("run")
        self.assertEqual(code, 130, result)
        self.assertIn(
            f"--label io.narwhal.run={run_record.read(self.run)['run_id']} ",
            self.fleet.steps["start HAProxy"].command,
        )
        container, _ = self.fleet.containers["load-balancer"]
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        balancer = self.process(result, "load-balancer")
        self.assertTrue(balancer["stopped"])
        self.assertEqual(balancer["removed_unrecorded"], [container])
        self.assertNotIn("load-balancer", self.fleet.containers)

    def test_down_removes_the_load_balancer_that_restarted(self):
        self.deploy("run")
        container, _ = self.fleet.containers["load-balancer"]
        self.fleet.containers["load-balancer"] = (container, "2026-01-01T01:00:00Z")
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertTrue(self.process(result, "load-balancer")["stopped"])
        self.assertNotIn("load-balancer", self.fleet.containers)
        self.assertIn(container, self.fleet.removed)

    def test_down_removes_the_load_balancer_that_exited(self):
        self.deploy("run")
        container, _ = self.fleet.containers.pop("load-balancer")
        self.fleet.exited[container] = "load-balancer"
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertFalse(self.process(result, "load-balancer")["stopped"])
        self.assertNotIn(container, self.fleet.exited)

    def test_down_removes_the_monitoring_stack_an_interrupted_start_left(self):
        self.fleet.interrupt_at = "read the monitoring containers"
        code, result = self.deploy("run")
        self.assertEqual(code, 130, result)
        self.assertTrue(self.fleet.monitoring_up)
        self.assertEqual(run_record.read(self.run)["stages"]["monitoring"]["products"], {})
        self.fleet.monitoring_exited = {"g1"}
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertEqual(
            self.process(result, "monitoring"),
            {
                "name": "monitoring",
                "host": "node-1",
                "stopped": True,
                "removed_unrecorded": ["p1", "r1"],
                "removed_exited": ["g1"],
            },
        )
        self.assertFalse(self.fleet.monitoring_up)

    def test_down_leaves_a_monitoring_stack_started_by_hand_before_the_run_reached_it(self):
        code, result = self.deploy("run", "--until", "load-balancer")
        self.assertEqual(code, 0, result)
        self.fleet.monitoring_up = True
        self.fleet.monitoring_of = ("node-1", run_record.read(self.run)["run_id"])
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertTrue(self.fleet.monitoring_up)
        self.assertNotIn("monitoring", {p["name"] for p in result["data"]["processes"]})

    def test_down_leaves_another_runs_containers_on_the_same_host(self):
        self.deploy("run")
        other = "f" * 32
        theirs = {
            f"node-1:narwhal-{other}-router": ("their-router", "start", 0),
            f"node-1:narwhal-{other}-sidecar-1": ("their-sidecar", "start", 0),
        }
        self.fleet.units.update(theirs)
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.fleet.units, theirs)
        self.fleet.containers["load-balancer"] = ("their-haproxy", "start")
        self.fleet.balancer_of = ("node-1", other)
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        for process in result["data"]["processes"]:
            self.assertEqual(set(process), {"name", "host", "stopped"}, process)
            self.assertFalse(process["stopped"], process)
        self.assertEqual(self.fleet.units, theirs)
        self.assertIn("load-balancer", self.fleet.containers)

    def test_down_leaves_the_monitoring_stack_of_another_runs_deployment_directory(self):
        self.fleet.interrupt_at = "read the monitoring containers"
        self.deploy("run")
        self.fleet.monitoring_of = ("node-1", "f" * 32)
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertTrue(self.fleet.monitoring_up)
        self.assertNotIn("monitoring", {p["name"] for p in result["data"]["processes"]})

    def test_the_search_matches_only_this_runs_containers(self):
        run_id, other = "1" * 32, "2" * 32
        home = "/home/deploy/Narwhal-deploy"
        listed = "\n".join(
            [
                f"run narwhal-{run_id}-router running c1",
                f"run narwhal-{run_id}-sidecar-2 exited c2",
                f"run narwhal-{run_id}-load-balancer restarting c3",
                f"run narwhal-{other}-router running c4",
                "run web running c5",
                f"run narwhal-{run_id}- running c6",
                f"stack prometheus running c7 {home}/{run_id}/runs/observability",
                f"stack grafana exited c8 {home}/{run_id}/runs/observability/",
                f"stack prometheus running c9 {home}/{other}/runs/observability",
                "stack web running c10 /srv/site",
                "stack running c11",
            ]
        )
        scripts = []

        class Shell:
            def run(self, host, stage, operation, script):
                scripts.append(script)
                return listed if "working_dir" in script else listed.split("\nstack")[0]

        deployment = deploy.Deployment.__new__(deploy.Deployment)
        host = hosts.Host("node-1", "NARWHAL_NODE_1_SSH", None, ("router",))
        found = teardown.Teardown(deployment).unrecorded(Shell(), host, run_id, stack=True)
        self.assertEqual(
            found,
            [
                ("run", "router", True, "c1"),
                ("run", "sidecar-2", False, "c2"),
                ("run", "load-balancer", True, "c3"),
                ("stack", "prometheus", True, "c7"),
                ("stack", "grafana", False, "c8"),
            ],
        )
        self.assertEqual(
            teardown.Teardown(deployment).unrecorded(Shell(), host, run_id, stack=False),
            [found[0], found[1], found[2]],
        )
        self.assertIn(f"--filter label=io.narwhal.run={run_id} ", scripts[0])
        self.assertIn("--filter label=com.docker.compose.project.working_dir ", scripts[0])
        self.assertNotIn("compose", scripts[1])

    def test_down_stops_what_a_renamed_host_holds(self):
        self.deploy("run")
        hosts = deploy.discovery.derive_hosts

        def renamed(env):
            return [
                dataclasses.replace(host, id="worker-b") if host.id == "node-2" else host
                for host in hosts(env)
            ]

        with patch.object(deploy.discovery, "derive_hosts", renamed):
            code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.fleet.units, {})
        self.assertEqual(self.fleet.containers, {})
        self.assertFalse(self.fleet.monitoring_up)
        there = {p["name"]: p for p in result["data"]["processes"]}
        self.assertTrue(all(process["stopped"] for process in there.values()), there)
        self.assertEqual({p["host"] for p in there.values()} - {"node-1", "worker-b"}, set())
        self.assertFalse(any("host_left" in p for p in result["data"]["processes"]))

    def test_down_reports_a_replaced_container_under_its_hosts_new_name(self):
        self.deploy("run")
        standby = next(
            unit
            for unit in self.fleet.units
            if unit.startswith("node-2:") and unit.endswith("-router")
        )
        del self.fleet.units[standby]
        self.fleet.units[standby.replace("node-2:", "worker-b:")] = ("a-later-start", "start", 0)
        hosts = deploy.discovery.derive_hosts

        def renamed(env):
            return [
                dataclasses.replace(host, id="worker-b") if host.id == "node-2" else host
                for host in hosts(env)
            ]

        with patch.object(deploy.discovery, "derive_hosts", renamed):
            code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertEqual(
            self.process(result, "router", "worker-b"),
            {
                "name": "router",
                "host": "worker-b",
                "stopped": True,
                "removed_unrecorded": ["a-later-start"],
            },
        )
        self.assertFalse(any("host_left" in p for p in result["data"]["processes"]))
        self.assertFalse(any(unit.endswith("-router") for unit in self.fleet.units))

    def test_down_names_a_process_whose_host_left_the_fleet_and_stops_the_rest(self):
        self.deploy("run")
        standby = next(
            unit
            for unit in self.fleet.units
            if unit.startswith("node-2:") and unit.endswith("-router")
        )
        del self.fleet.units[standby]
        hosts = deploy.discovery.derive_hosts
        with patch.object(
            deploy.discovery,
            "derive_hosts",
            lambda env: [host for host in hosts(env) if host.id != "node-2"],
        ):
            code, result = self.deploy("down")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                again = fleet_files.main(["deploy", "down", "--run", str(self.run)])
        self.assertEqual((code, again), (0, 0), result)
        self.assertEqual(
            self.process(result, "router", "node-2"),
            {"name": "router", "host": "node-2", "stopped": False, "host_left": True},
        )
        self.assertTrue(self.process(result, "router")["stopped"])
        self.assertTrue(self.process(result, "witness")["stopped"])
        self.assertIn(
            "router on node-2: not found on the fleet's hosts; the fleet file no longer names "
            "node-2",
            out.getvalue().splitlines(),
        )
