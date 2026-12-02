import base64
import contextlib
import copy
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

import narwhal
from narwhal.deployment import cli as deploy_cli
from narwhal.deployment import fabric, fleet_resource, kubernetes_gate, reuse
from narwhal.deployment.fleet_resource import VolumePolicy
from narwhal.deployment.hosts import Host
from narwhal.deployment.kubernetes import cluster as cluster_client
from narwhal.deployment.kubernetes import inputs as k8s_inputs
from narwhal.deployment.kubernetes import objects
from narwhal.deployment.kubernetes import target as kubernetes_target
from narwhal.deployment.kubernetes.graph import KUBERNETES_GRAPH
from narwhal.deployment.launch_engine import kubernetes as launch_kubernetes
from narwhal.deployment.launch_engine.accelerators import HCA_COUNTERS_MISSING
from narwhal.deployment.launch_engine.plan import model_facts
from narwhal.deployment.runner import Stop
from narwhal.deployment.ssh import commands as ssh_commands
from narwhal.runtime.control_token import ROUTER_TOKEN_ENV
from tests.deployment import fleet_files
from tests.deployment import kubernetes_cluster as cluster_kinds
from tests.deployment.kubernetes_cluster import (
    CONFIG_MAP,
    CONTROL_SECRET,
    DEPLOYMENT,
    GPU,
    JOB,
    NAMESPACE,
    NARWHAL_IMAGE,
    NODES,
    POD,
    SECRET,
    SECRET_KEY,
    SECRET_NAME,
    SERVICE,
    STATEFUL_SET,
    TREE,
    Evict,
    Exit,
    Reject,
    Rig,
    Run,
    Wait,
    emitted,
    instance_of,
    unpack,
)
from tests.deployment.test_kubernetes_objects import policy_refusals, unpacked

# The rig replaces the records that discover writes, so a test calls the method itself.
WRITE_RECORDS = kubernetes_target.KubernetesDeployment._write_records

ENGINES = tuple(NODES)
EDGES = ("gpu-a-to-gpu-b", "gpu-b-to-gpu-a")
JOBS = [
    "key-check",
    *("discovery", "fabric-probe") * 2,
    *("prepare",) * 2,
    *("engine-check",) * 2,
    *("pod-evidence",) * 2,
    *("pod-evidence",) * 2,
    *("sidecar-verify",) * 2,
    "finalize-fleet",
    "profile",
    "calibrate",
    "state",
    "preflight",
    "router-check",
]
CALL = re.compile(r'exec python -m narwhal\.deployment\.host_http (\S+) "\$base" ?(.*)')
ROUTER_URLS = [f"http://router-{n}.routers.{NAMESPACE}.svc.cluster.local:8000" for n in (0, 1)]


def call(entry: dict) -> tuple[str, str]:
    found = CALL.search(entry["command"][-1])
    assert found is not None, entry["command"]
    return found[1], found[2]


@contextlib.contextmanager
def _router(code: int, *, after: float = 0.0):
    import http.server
    import threading
    import time

    serving = time.monotonic() + after

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if time.monotonic() < serving:
                self.close_connection = True
                return
            self.send_response(code if self.path == "/narwhal/targets" else 404)
            self.send_header("content-length", "0")
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


DERIVED = (JOB, CONFIG_MAP, SERVICE, STATEFUL_SET, DEPLOYMENT)


def every_stage() -> set[str]:
    keys = {"access", "discover", "install", "cache-groups", "fabric-budget[engine-1]"}
    keys |= {"finalize-fleet", "profile", "calibrate", "fleet-limits", "preflight"}
    keys |= {"router-start"} | {f"fabric-edge[{edge}]" for edge in EDGES}
    for stage in (
        "engine-prepare",
        "engine-start",
        "engine-check",
        "cache-capture",
        "attest-capture",
        "sidecar-start",
        "sidecar-verify",
    ):
        keys |= {f"{stage}[{engine}]" for engine in ENGINES}
    return keys


class Crash(BaseException):
    """The controller's process ends: what a lost Lease's `os._exit` leaves behind."""


class KubernetesTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.rig = Rig(self.root)
        self.run = self.root / "run"
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(self.rig.patched())
        stack.enter_context(patch.dict(os.environ, self.rig.env, clear=True))
        stack.enter_context(patch.dict(deploy_cli.CLUSTER_COMMANDS, deploy_cli.STAGE_COMMANDS))
        stack.enter_context(patch.dict(ssh_commands.TARGETS, kubernetes=kubernetes_target))

    def deploy(self, action: str, *args: str) -> tuple[int, dict]:
        out = io.StringIO()
        argv = ["deploy", action, "--run", str(self.run), "--target", "kubernetes", *args]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = fleet_files.controller_main([*argv, "--format", "json"])
        return code, json.loads(out.getvalue())

    def record(self) -> dict:
        return json.loads((self.run / "run.json").read_text())

    def entries(self, kind: str) -> list[dict]:
        return [job["entry"] for job in self.rig.jobs.values() if job["entry"]["kind"] == kind]

    def derived(self) -> list[dict]:
        owner = objects.Owner.of(self.rig.fleet)
        found = [obj for kind in DERIVED for obj in self.rig.store.live(kind, NAMESPACE)]
        return [obj for obj in found if objects.controlled(owner, obj)]

    def deployment(self) -> kubernetes_target.KubernetesDeployment:
        deployment = kubernetes_target.KubernetesDeployment(self.run, self.rig.env)
        deployment.announce = lambda line: None
        return deployment

    def crash_when(self, kind: str) -> None:
        saved = {}

        def crash() -> None:
            running = [
                job
                for job in self.rig.live_jobs()
                if job["metadata"]["labels"][fleet_resource.GATE_LABEL] == kind
                and (job.get("status") or {}).get("active")
            ]
            if running and not saved:
                saved["record"] = (self.run / "run.json").read_bytes()
                raise Crash

        self.rig.on_tick = crash
        self.addCleanup(self._restore, saved)
        self._saved = saved

    def _restore(self, saved: dict) -> None:
        self.rig.on_tick = None

    def crashed(self) -> None:
        with self.assertRaises(Crash):
            self.deploy("run")
        self.left_behind(self._saved["record"])
        self.rig.on_tick = None

    def left_behind(self, data: bytes) -> None:
        record = json.loads(data)
        ended = subprocess.Popen([sys.executable, "-c", "pass"])
        ended.wait()
        record["lock"]["owner"]["pid"] = ended.pid
        (self.run / "run.json").write_text(json.dumps(record))


class KubernetesDeployTests(KubernetesTest):
    def test_reused_evidence_goes_to_the_attempts_work_directory_on_the_state_volume(self):
        attempt = self.run / "stages/calibrate/attempt-2"
        context = SimpleNamespace(
            stage="calibrate", directory=attempt, run_directory=self.run, run_id="r" * 32
        )
        files = [
            reuse.Evidence("host/first-token-calibration.json", b"{}", 0o600),
            reuse.Evidence("logs/calibrate.log", b"log", 0o600),
        ]
        deployment = self.deployment()
        with self.assertRaisesRegex(ValueError, "only the fleet controller"):
            deployment.place_reused(context, files)  # type: ignore[arg-type]
        state = self.rig.root / "state"
        deployment.state_root = state
        deployment.place_reused(context, files)  # type: ignore[arg-type]
        work = state / "deploy" / ("r" * 32) / "stages/calibrate/attempt-2"
        self.assertEqual(sorted(p.name for p in work.iterdir()), ["first-token-calibration.json"])
        self.assertEqual(stat.S_IMODE(work.stat().st_mode), 0o700)
        with self.assertRaises(FileExistsError):
            deployment.place_reused(context, files)  # type: ignore[arg-type]

    def test_every_workload_a_run_applies_passes_the_charts_admission_policy(self):
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        workloads = self.rig.workloads
        gates = {
            w["spec"]["template"]["metadata"]["labels"].get(fleet_resource.GATE_LABEL)
            for w in workloads
            if w["kind"] == "Job"
        }
        self.assertEqual(gates, set(JOBS))
        names = {(w["kind"], w["metadata"]["name"]) for w in workloads if w["kind"] != "Job"}
        expected = {("StatefulSet", "engine"), ("StatefulSet", "router"), ("Deployment", "haproxy")}
        self.assertEqual(names, expected)
        for workload in workloads:
            with self.subTest(f"{workload['kind']} {workload['metadata']['name']}"):
                self.assertEqual(policy_refusals(workload), [])

    def test_run_reaches_the_router_pair_and_a_rerun_starts_no_job(self):
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(set(result["data"]["ran"]), every_stage())
        self.assertEqual(self.rig.kinds, JOBS)
        record = self.record()
        self.assertEqual(record["target"], "kubernetes")
        discovery = self.entries("discovery")
        self.assertEqual({entry["node"] for entry in discovery}, set(NODES.values()))
        for entry in discovery:
            self.assertEqual(entry["image"], self.rig.env["NARWHAL_ENGINE_IMAGE"])
            self.assertEqual(entry["resources"], {"gpu.example.com/gpu": "2"})
            self.assertEqual(
                entry["modelVolume"],
                {"persistentVolumeClaim": {"claimName": "model", "readOnly": True}},
            )
        timeline = self.rig.timeline
        self.assertLess(
            timeline.index(("Job", "prepare")), timeline.index(("StatefulSet", "engine"))
        )
        self.assertGreater(
            timeline.index(("StatefulSet", "router")), timeline.index(("Job", "preflight"))
        )
        self.assertIn(("Deployment", "haproxy"), timeline)
        router = next(obj for obj in self.derived() if obj["metadata"]["name"] == "router")
        command = router["spec"]["template"]["spec"]["containers"][0]["command"]
        fleet = command[command.index("--fleet") + 1].removeprefix("/narwhal-state/")
        self.assertRegex(fleet, r"^deploy/[^/]+/.+/fleet\.json$")
        limits = json.loads(
            (
                self.run
                / Path(fleet).parent.relative_to(f"deploy/{record['run_id']}")
                / "fleet.json"
            ).read_text()
        )
        self.assertEqual(limits["recovery"]["state_path"], "/narwhal-router/router-state.json")
        self.assertTrue(limits["profiles"]["path"].startswith("/narwhal-state/deploy/"))
        check = self.run / record["stages"]["engine-check[engine-1]"]["directory"]
        self.assertTrue((check / "checked.json").is_file())
        self.assertTrue(any((check / "logs").glob("engine-check-*.log")))
        pod = self.rig.pods["engine-1"]
        checked = (check / "checked.json").read_text()
        self.assertEqual(
            pod["metadata"]["annotations"][launch_kubernetes.CHECKED_ANNOTATION], checked
        )
        self.assertTrue(all(entry["serviceAccount"] for entry in self.entries("sidecar-verify")))
        for job in self.rig.jobs.values():
            entry = job["entry"]
            if entry["kind"] == "key-check":
                self.assertEqual(entry["keep"], f"deploy/key-check/{entry['name']}")
                continue
            self.assertEqual(entry["command"][:2], ["sh", "-c"])
            self.assertRegex(
                entry["keep"], rf"^deploy/{record['run_id']}/stages/.+/jobs/{entry['name']}$"
            )
        self.assertEqual(self.rig.config_maps, {})
        self.assertEqual(self.rig.live_jobs(), [])
        self.rig.settle()
        self.assertEqual(self.rig.store.live(POD, NAMESPACE), list(self.rig.pods.values()))

        created = len(self.rig.created)
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["data"]["ran"], [])
        self.assertEqual([entry["kind"] for entry in self.rig.created[created:]], ["key-check"])

    def test_every_object_names_the_fleet_as_its_controller(self):
        self.assertEqual(self.deploy("run")[0], 0)
        owner = objects.Owner.of(self.rig.fleet)
        for kind in DERIVED:
            for obj in self.rig.store.live(kind, NAMESPACE):
                if kind == CONFIG_MAP and obj["metadata"]["name"] == "kube-root-ca.crt":
                    continue
                with self.subTest(kind=kind.kind, name=obj["metadata"]["name"]):
                    self.assertTrue(objects.controlled(owner, obj))
        for job in self.rig.jobs.values():
            self.assertTrue(objects.controlled(owner, job["job"]))
        self.rig.store.delete(
            fleet_store_kind(self.rig), NAMESPACE, "fleet", propagation_policy="Background"
        )
        self.rig.settle()
        self.assertEqual(self.derived(), [])
        self.assertEqual(self.rig.pods, {})

    def test_no_derived_object_carries_the_fleets_tracking_metadata(self):
        tracked = copy.deepcopy(self.rig.fleet)
        keys = {
            "app.kubernetes.io/instance": "fleet",
            "app.kubernetes.io/managed-by": "Helm",
            "helm.sh/chart": "narwhal-0.13.0",
            "argocd.argoproj.io/instance": "fleet",
            "kustomize.toolkit.fluxcd.io/name": "fleet",
            "helm.toolkit.fluxcd.io/name": "fleet",
        }
        tracked["metadata"]["labels"] = dict(keys)
        tracked["metadata"]["annotations"] = {
            "meta.helm.sh/release-name": "narwhal",
            "argocd.argoproj.io/sync-options": "SkipDryRunOnMissingResource=true",
        }
        self.rig.store.put(tracked)
        self.assertEqual(self.deploy("run")[0], 0)
        found = [*self.derived(), *(job["job"] for job in self.rig.jobs.values())]
        found += self.rig.store.live(POD, NAMESPACE)
        for obj in found:
            for _, block in objects._metadata_blocks(obj):
                for field in ("labels", "annotations"):
                    for name, value in (block.get(field) or {}).items():
                        with self.subTest(obj=obj["metadata"]["name"], key=name):
                            self.assertFalse(objects.denied(name, value))

    def test_a_replaced_engine_pod_is_checked_again_and_readmitted(self):
        self.assertEqual(self.deploy("run")[0], 0)
        before = len(self.rig.jobs)
        old = self.rig.pods["engine-2"]
        self.rig.pods["engine-2"] = {**old, "metadata": {**old["metadata"], "uid": "new-uid"}}
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        ran = set(result["data"]["ran"])
        self.assertEqual(
            ran,
            {
                "engine-start[engine-2]",
                "engine-check[engine-2]",
                "cache-capture[engine-2]",
                "attest-capture[engine-2]",
                "sidecar-start[engine-2]",
                "sidecar-verify[engine-2]",
                "finalize-fleet",
                "preflight",
                "router-start",
            },
        )
        checks = [
            job["entry"]
            for job in list(self.rig.jobs.values())[before:]
            if job["entry"]["kind"] == "router-check"
        ]
        self.assertEqual(
            [call(entry) for entry in checks], [("readmit", "120 n2"), ("responses", "")]
        )
        for entry in checks:
            script = entry["command"][-1]
            self.assertIn(
                f"host_http control {kubernetes_target.CONTROL_SECONDS} {' '.join(ROUTER_URLS)})",
                script,
            )
            self.assertNotIn("haproxy", script)

    def _router_check(self, bases: list[str]) -> list[str]:
        deployment = self.deployment()
        sent = []
        result = kubernetes_target.GateResult("check", self.root / "log", "", {}, {})
        with (
            patch.object(deployment, "gate", lambda context, gate: sent.append(gate) or result),
            patch.object(deployment, "router_urls", lambda: bases),
        ):
            context = SimpleNamespace(stage="router-start", directory=self.root / "attempt")
            deployment._host_http(context, "readmit", "readmit", "120", "n2")  # type: ignore[arg-type]
        [gate] = sent
        return list(gate.command)

    def _run_check(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        tools = self.root / "bin"
        tools.mkdir(exist_ok=True)
        python = tools / "python"
        python.write_text(
            "#!/bin/sh\n"
            f'if [ "$3" = control ]; then exec {shlex.quote(sys.executable)} "$@"; fi\n'
            'echo "called $3 $4 $5 $6"\n'
        )
        python.chmod(stat.S_IRWXU)
        env = {"PATH": f"{tools}:/usr/bin:/bin", "PYTHONPATH": os.pathsep.join(sys.path)}
        return subprocess.run(
            command, env=env, capture_output=True, text=True, check=False, timeout=60
        )

    def test_a_router_check_waits_for_the_router_that_claims_a_fresh_lease(self):
        with (
            _router(503) as standby,
            _router(200, after=2.0) as primary,
        ):
            ran = self._run_check(self._router_check([primary, standby]))
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertEqual(ran.stdout, f"called readmit {primary} 120 n2\n")

    def test_a_router_check_refuses_two_routers_that_control_the_fleet(self):
        with _router(200) as first, _router(200) as second:
            ran = self._run_check(self._router_check([first, second]))
        self.assertEqual(ran.returncode, 1)
        self.assertNotIn("called", ran.stdout)
        self.assertIn(f"narwhal-host: {first} and {second} all answer", ran.stderr)

    def test_a_router_check_names_what_each_router_answered_when_none_controls(self):
        with _router(503) as standby, patch.object(kubernetes_target, "CONTROL_SECONDS", 1):
            ran = self._run_check(self._router_check([standby, "http://127.0.0.1:9"]))
        self.assertEqual(ran.returncode, 1)
        self.assertIn("narwhal-host: no router controls the fleet", ran.stderr)
        self.assertIn(f"{standby} answered HTTP 503", ran.stderr)
        self.assertIn("http://127.0.0.1:9 answered nothing", ran.stderr)

    def test_each_engine_pod_is_pinned_to_the_node_discovery_measured(self):
        self.rig.misplace = {"engine-2": "gpu-c"}
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        [engines] = [obj for obj in self.derived() if obj["metadata"]["name"] == "engine"]
        template = engines["spec"]["template"]["spec"]
        self.assertEqual(template["schedulingGates"], [{"name": kubernetes_target.PLACEMENT_GATE}])
        for role, node in NODES.items():
            pod = self.rig.pods[role]
            self.assertEqual(pod["spec"]["nodeName"], node)
            self.assertNotIn("schedulingGates", pod["spec"])
            terms = pod["spec"]["affinity"]["nodeAffinity"][
                "requiredDuringSchedulingIgnoredDuringExecution"
            ]["nodeSelectorTerms"]
            self.assertEqual(terms[0]["matchFields"][0]["values"], [node])
            annotations = pod["metadata"]["annotations"]
            self.assertEqual(annotations[kubernetes_target.ATTESTATION_PORT], "8200")
        deleted = [d for d in self.rig.store.deletes if d.kind == "Pod"]
        self.assertEqual([(d.name, d.propagation) for d in deleted], [("engine-2", "Background")])

    def test_a_group_member_that_resolved_another_layout_than_its_representative_fails(self):
        self.rig.layouts["engine-2"] = "NHD"
        code, result = self.deploy("run")
        self.assertEqual(code, 1, result)
        [error] = result["errors"]
        self.assertEqual(error["stage"], "attest-capture[engine-2]")
        self.assertIn("Resolved layout NHD differs from the representative's HND", error["message"])

    def test_handoffs_are_measured_by_a_job_on_the_engines_node(self):
        engines = {
            role: fabric.Engine(
                role,
                Host(node, "", None, (role,)),
                fabric.Endpoint(
                    Host(node, "", None, (role,)), f"10.0.0.{role[-1]}", "f0", "ucx_tcp", None
                ),
                "f0",
                1,
                Path("launch.json"),
                {f"NARWHAL_NODE_{role[-1]}_URL": f"http://{role}.engines:8100"},
                {},
                False,
                True,
            )
            for role, node in NODES.items()
        }
        peers = {"engine-1": "engine-2", "engine-2": "engine-1"}
        target = kubernetes_target
        with (
            patch.object(target, "cache_capture", lambda backend: None),
            patch.object(target, "transfer_measurement", lambda backend: object()),
            patch.object(target.cache_groups, "cache_capture", lambda backend: None),
            patch.object(target.cache_groups, "transfer_measurement", lambda backend: object()),
            patch.object(target.fabric, "measure_handoffs", lambda *a: (engines, peers, 4096)),
        ):
            code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        ran = set(result["data"]["ran"])
        self.assertTrue({f"transfer-measure[{role}]" for role in NODES} <= ran)
        self.assertFalse(any(key.startswith("cache-capture") for key in ran))
        measured = self.entries("transfer-measure")
        self.assertEqual({entry["node"] for entry in measured}, set(NODES.values()))
        for entry in measured:
            self.assertTrue(entry["hostNetwork"])
            self.assertIn("cd /tmp/narwhal-in", entry["command"][-1])
            files = unpack(self.rig.inputs[entry["name"]])
            role = next(role for role, node in NODES.items() if node == entry["node"])
            self.assertIn(f"runs/deployment/.env.{role}", files)
            self.assertIn(f"config/engine-launch.{role}.json", files)
            role_file = files[f"runs/deployment/.env.{role}"]
            self.assertNotIn(SECRET.encode(), role_file)
            self.assertIn(b'NARWHAL_ENGINE_API_KEY="${NARWHAL_ENGINE_KEY:?', role_file)
        self.assertEqual(self.rig.kinds.count("transfer-measure"), 2)
        [profile] = self.entries("profile")
        self.assertIn("--no-router", profile["command"][-1])
        transfer = self.run / self.record()["stages"]["transfer-measure[engine-1]"]["directory"]
        self.assertTrue((transfer / "transfer" / "transfer.json").is_file())

    def test_a_sample_runs_its_server_job_then_its_client_job(self):
        self.assertEqual(self.deploy("run")[0], 0)
        hosts = {role: Host(node, "", None, (role,)) for role, node in NODES.items()}
        endpoints = {
            role: fabric.Endpoint(hosts[role], f"10.0.0.{role[-1]}", "f0", "ucx_tcp", None)
            for role in NODES
        }
        engines = {
            role: fabric.Engine(
                role, hosts[role], endpoints[role], "f0", 2, Path("l"), {}, {}, True, False
            )
            for role in NODES
        }
        plan = fabric.Fabric(engines, (), None, 5201, "/tmp", {}, {})  # type: ignore[arg-type]
        sample = fabric.Sample(
            endpoints["engine-1"], endpoints["engine-2"], ("engine-1",), ("engine-2",)
        )
        deployment = self.deployment()
        context = kubernetes_target._LiveContext(self.run)
        shell = kubernetes_target.JobShell(deployment, context)  # type: ignore[arg-type]
        before = len(self.rig.jobs)
        self.rig.hold = {"fabric-server"}
        report = shell.sample(plan, "gpu-a-to-gpu-b", sample)
        self.assertEqual(report, b'{"end": {}}\n')
        entries = [job["entry"] for job in list(self.rig.jobs.values())[before:]]
        kinds = [(entry["kind"], entry["node"]) for entry in entries]
        self.assertEqual(
            kinds,
            [
                ("fabric-probe", "gpu-a"),
                ("fabric-probe", "gpu-b"),
                ("fabric-server", "gpu-b"),
                ("fabric-client", "gpu-a"),
            ],
        )
        self.assertIn("iperf3 --server --one-off --bind 10.0.0.2", entries[2]["command"][-1])
        self.assertIn("iperf3 --client 10.0.0.2 --bind 10.0.0.1", entries[3]["command"][-1])
        self.assertEqual(self.rig.calls["client while its server runs"], 1)

    def test_a_changed_route_measures_its_edge_again(self):
        self.assertEqual(self.deploy("run")[0], 0)
        self.rig.routes["gpu-a-to-gpu-b"] = "route-2"
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(
            set(result["data"]["ran"]),
            {
                "fabric-edge[gpu-a-to-gpu-b]",
                "calibrate",
                "fleet-limits",
                "preflight",
                "router-start",
            },
        )

    def test_plan_starts_no_job_and_says_it_did_not_observe_the_links(self):
        code, result = self.deploy("plan")
        self.assertEqual(code, 0, result)
        self.assertEqual((self.rig.jobs, self.derived()), ({}, []))
        self.assertTrue(all(row["runs"] for row in result["data"]["stages"]))
        self.assertEqual(self.deploy("run")[0], 0)
        jobs = len(self.rig.jobs)
        self.rig.routes["gpu-a-to-gpu-b"] = "route-2"
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = fleet_files.controller_main(
                ["deploy", "plan", "--run", str(self.run), "--target", "kubernetes"]
            )
        self.assertEqual(code, 0)
        self.assertEqual(len(self.rig.jobs), jobs)
        self.assertEqual(self.rig.calls["observe[gpu-a-to-gpu-b]"], 0)
        lines = out.getvalue().splitlines()
        for edge in EDGES:
            self.assertIn(
                f"fabric-edge[{edge}]: skipped unless run finds a change; "
                f"link[{edge}] not observed",
                lines,
            )
        self.assertIn("router-start: skipped; its recorded result holds", lines)
        code, result = self.deploy("plan")
        rows = {row["stage"]: row for row in result["data"]["stages"]}
        self.assertEqual(
            rows["fabric-edge[gpu-a-to-gpu-b]"]["unobserved"], ["link[gpu-a-to-gpu-b]"]
        )
        self.assertNotIn("unobserved", rows["router-start"])
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertIn("fabric-edge[gpu-a-to-gpu-b]", result["data"]["ran"])

    def test_a_pin_whose_reply_was_lost_reads_the_pod_and_finishes(self):
        self.rig.store.fail("patch", POD, name="engine-2", code=503, commit=True)
        code, result = self.deploy("run", "--until", "engine-start")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.rig.store.faults, [])
        pod = self.rig.pods["engine-2"]
        self.assertEqual(pod["spec"]["nodeName"], NODES["engine-2"])
        self.assertNotIn("schedulingGates", pod["spec"])
        self.assertEqual([d for d in self.rig.store.deletes if d.kind == "Pod"], [])

    def test_a_lost_ungate_reply_is_read_back_and_the_patch_made_again(self):
        def lose_ungate() -> None:
            pod = self.rig.store._objects[POD].get((NAMESPACE, "engine-1"))
            pinned = pod is not None and (pod["spec"].get("affinity") or {}).get("nodeAffinity")
            if pinned and not self.rig.calls["lost"]:
                self.rig.calls["lost"] += 1
                self.rig.store.fail("patch", POD, name="engine-1", code=503)

        self.rig.store.validators.setdefault(POD, []).append(lambda new, old: lose_ungate())
        code, result = self.deploy("run", "--until", "engine-start")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.rig.calls["lost"], 1)
        self.assertEqual(self.rig.pods["engine-1"]["spec"]["nodeName"], NODES["engine-1"])

    def test_a_gate_another_controller_added_ahead_of_the_placement_gate_stays(self):
        self.rig.gate_ahead = {"engine-1"}
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        self.assertEqual(result["data"]["failed_stage"], "engine-start[engine-1]")
        self.assertEqual(
            self.rig.pods["engine-1"]["spec"]["schedulingGates"],
            [{"name": "example.com/other"}, {"name": kubernetes_target.PLACEMENT_GATE}],
        )
        pod = copy.deepcopy(self.rig.pods["engine-1"])
        pod["spec"]["schedulingGates"].pop(0)
        self.rig.pods["engine-1"] = pod
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.rig.pods["engine-1"]["spec"]["nodeName"], NODES["engine-1"])

    def test_access_names_a_node_without_its_resources_and_a_fleet_made_again(self):
        node = self.rig.store.get(kubernetes_node_kind(), None, "gpu-b")
        node["status"]["allocatable"] = {"gpu.example.com/gpu": "0"}
        self.rig.store.put(node)
        code, result = self.deploy("run")
        self.assertEqual(code, 1, result)
        [error] = result["errors"]
        self.assertEqual(error["stage"], "access")
        self.assertIn("node gpu-b of engine-2 offers no gpu.example.com/gpu", error["message"])
        self.assertIn("offers no rdma.example.com/hca", error["message"])
        self.assertEqual(self.rig.kinds, ["key-check"])
        fleet = copy.deepcopy(self.rig.fleet)
        fleet["metadata"]["uid"] = "11111111-2222-4333-8444-555555555555"
        self.rig.store.put(fleet)
        code, result = self.deploy("run")
        self.assertIn("the fleet was deleted and made again", result["errors"][0]["message"])

    def test_status_and_down_refuse_a_run_directory_other_users_may_write(self):
        self.assertEqual(self.deploy("run")[0], 0)
        deletes = len(self.rig.store.deletes)
        self.run.chmod(0o770)
        for action in ("status", "down"):
            code, result = self.deploy(action)
            self.assertEqual(code, 2, result)
            self.assertIn("lets other users in", result["errors"][0]["message"])
        self.assertEqual(len(self.rig.store.deletes), deletes)
        self.run.chmod(0o700)
        record = self.run / "run.json"
        moved = self.run / "elsewhere.json"
        record.rename(moved)
        record.symlink_to(moved)
        code, result = self.deploy("status")
        self.assertEqual(code, 2, result)
        self.assertIn("must be a regular file", result["errors"][0]["message"])
        record.unlink()
        moved.rename(record)
        self.run.chmod(0o750)
        for action in ("status", "down"):
            out = io.StringIO()
            argv = ["deploy", action, "--run", str(self.run), "--target", "ssh"]
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = fleet_files.controller_main([*argv, "--format", "json"])
            result = json.loads(out.getvalue())
            self.assertEqual(code, 2, result)
            self.assertIn("lets other users in", result["errors"][0]["message"])

    def test_a_rejected_gate_names_its_recovery_and_the_next_run_resumes_there(self):
        self.rig.fail_kind = "engine-check"
        code, result = self.deploy("run")
        self.assertEqual(code, 1, result)
        self.assertEqual(result["status"], "failed_gate")
        [error] = result["errors"]
        self.assertEqual(error["stage"], "engine-check[engine-1]")
        self.assertIn("the check rejected the engine", error["message"])
        self.assertTrue(
            error["context"]["recovery"].endswith("deploy/Kubernetes/#checking-the-engine-pods")
        )
        [failed] = [job for job in self.rig.live_jobs() if job["status"].get("failed")]
        self.rig.fail_kind = None
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertNotIn("discover", result["data"]["ran"])
        self.assertIn("engine-check[engine-1]", result["data"]["ran"])
        name = failed["metadata"]["name"]
        self.assertIn(("Job", name, "Background"), deletions(self.rig))
        self.assertEqual(self.record()["stages"]["engine-check[engine-1]"]["stale_jobs"], [])

    def test_a_gate_that_failed_in_a_tool_names_the_tools_error_line(self):
        missing = "/narwhal-state/deploy/run/stages/calibrate/attempt-1/x.json"
        self.rig.outcomes["state"] = Exit(
            1,
            f"cp: cannot stat '{missing}': No such file or directory\n"
            "curl: (7) Failed to connect: NARWHAL_ENGINE_API_KEY=key-from-the-secret\n"
            "narwhal-file-gz state/fleet.json H4sI\n"
            'narwhal-manifest {"state/fleet.json": {}}\n'
            "narwhal-gate: sh exited with status 1\n",
        )
        code, result = self.deploy("run")
        self.assertEqual(code, 1, result)
        [error] = result["errors"]
        self.assertIn(
            "Failed to connect: NARWHAL_ENGINE_API_KEY=[REDACTED] (sh exited with status 1)",
            error["message"],
        )
        code, result = self.deploy("status")
        self.assertNotIn("key-from-the-secret", json.dumps(result))
        self.assertIn("NARWHAL_ENGINE_API_KEY=[REDACTED]", json.dumps(result))

    def test_a_truncated_job_log_fails_its_stage(self):
        self.rig.truncate_kind = "prepare"
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        self.assertIn("truncated", result["errors"][0]["message"])

    def test_status_reports_a_replaced_pod_and_down_removes_the_workloads(self):
        self.assertEqual(self.deploy("run")[0], 0)
        code, result = self.deploy("status")
        self.assertEqual(code, 0, result)
        del self.rig.pods["router-1"]
        code, result = self.deploy("status")
        self.assertEqual(code, 3, result)
        states = {check["key"]: check["state"] for check in result["data"]["live"]}
        self.assertNotEqual(states["router_identity"], "holds")
        self.rig.store.create(
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": "chart-owned", "namespace": NAMESPACE},
            }
        )
        before = len(self.rig.store.deletes)
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        stopped = {process["name"]: process["stopped"] for process in result["data"]["processes"]}
        self.assertEqual(stopped["router-0"], True)
        self.assertEqual(stopped["router-1"], False)
        self.assertTrue(stopped["engine-1"])
        self.rig.settle()
        self.assertEqual(self.derived(), [])
        self.assertEqual(sorted(self.rig.pods), [])
        self.assertIsNotNone(self.rig.store.get(CONFIG_MAP, NAMESPACE, "chart-owned"))
        stopping = deletions(self.rig)[before:]
        order = [(kind, name) for kind, name, _ in stopping]
        self.assertEqual(order[:2], [("StatefulSet", "router"), ("Service", "routers")])
        self.assertEqual(order[2][0], "ConfigMap")
        self.assertTrue(order[2][1].startswith(objects.ROUTER_FLEET_MAP))
        self.assertEqual(order[3], ("Deployment", "haproxy"))
        self.assertLess(
            order.index(("Deployment", "haproxy")), order.index(("StatefulSet", "engine"))
        )
        self.assertTrue(all(policy == "Background" for _, _, policy in stopping))

    def test_a_run_after_down_applies_and_starts_the_workloads_again(self):
        self.assertEqual(self.deploy("run")[0], 0)
        self.assertEqual(self.deploy("down")[0], 0)
        self.rig.settle()
        record = self.record()
        for stage in kubernetes_target.STOP_INVALIDATES:
            entries = [e for e in record["stages"].values() if e["stage"] == stage]
            self.assertTrue(entries, stage)
            self.assertEqual({e["status"] for e in entries}, {"invalidated"}, stage)
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertIn("install", result["data"]["ran"])
        self.assertIn("router-start", result["data"]["ran"])
        names = {(o["kind"], o["metadata"]["name"]) for o in self.derived()}
        self.assertLessEqual(
            {("StatefulSet", "engine"), ("StatefulSet", "router"), ("Deployment", "haproxy")},
            names,
        )

    def test_down_returns_only_once_the_stopped_pods_are_gone(self):
        self.assertEqual(self.deploy("run")[0], 0)
        self.rig.store.patch(
            POD, NAMESPACE, "engine-1", {"metadata": {"finalizers": ["example.com/kubelet"]}}
        )
        waits = []

        def kubelet() -> None:
            names = {item["metadata"]["name"] for item in self.rig.store.live(POD, NAMESPACE)}
            if "engine-1" in names:
                waits.append(1)
                if len(waits) == 3:
                    self.rig.store.patch(
                        POD, NAMESPACE, "engine-1", {"metadata": {"finalizers": None}}
                    )

        self.rig.on_tick = kubelet
        code, result = self.deploy("down")
        self.assertEqual(code, 0, result)
        self.assertEqual(len(waits), 3)
        names = {item["metadata"]["name"] for item in self.rig.store.live(POD, NAMESPACE)}
        self.assertNotIn("engine-1", names)

    def test_down_changes_nothing_for_another_fleet(self):
        self.assertEqual(self.deploy("run")[0], 0)
        deletes = len(self.rig.store.deletes)
        other = {kubernetes_target.FLEET_UID: "11111111-2222-4333-8444-555555555555"}
        with patch.dict(os.environ, other):
            code, result = self.deploy("down")
        self.assertEqual(code, 2, result)
        self.assertIn("load the environment the run used", result["errors"][0]["message"])
        record = self.record()
        record["target"] = "ssh"
        (self.run / "run.json").write_text(json.dumps(record))
        code, result = self.deploy("down")
        self.assertEqual(code, 2, result)
        self.assertIn("holds a ssh run", result["errors"][0]["message"])
        self.assertEqual(len(self.rig.store.deletes), deletes)
        self.assertIn("router-0", self.rig.pods)

    def test_plan_names_every_missing_input_before_the_cluster(self):
        env = {
            name: value
            for name, value in self.rig.env.items()
            if name not in ("NARWHAL_KUBERNETES_NAMESPACE", "NARWHAL_NODE_2_KUBERNETES_NODE")
        }
        with patch.dict(os.environ, env, clear=True):
            code, result = self.deploy("plan")
        self.assertEqual(code, 2, result)
        messages = [error["message"] for error in result["errors"]]
        self.assertTrue(any("NARWHAL_KUBERNETES_NAMESPACE" in m for m in messages), messages)
        self.assertTrue(any("KUBERNETES_NODE" in m for m in messages), messages)
        self.assertEqual(self.rig.requests, [])


def lagging(rig: Rig, kind: str, name: str) -> bool:
    workload = rig.store._objects[{"StatefulSet": STATEFUL_SET, "Deployment": DEPLOYMENT}[kind]]
    found = workload.get((NAMESPACE, name))
    if found is None:
        return False
    seen = (found.get("status") or {}).get("observedGeneration", 0)
    return found["metadata"]["generation"] > seen


class RolloutTests(KubernetesTest):
    def setUp(self):
        super().setUp()
        self.mark = 0

    def rerun(self, env: Mapping[str, str]) -> tuple[int, dict]:
        self.rig.store.clock.advance(60)
        self.mark = len(self.rig.created)
        with patch.dict(os.environ, env):
            return self.deploy("run")

    def checked(self) -> bool:
        return any(entry["kind"] == "router-check" for entry in self.rig.created[self.mark :])

    def release_when_seen(self, kind: str, name: str) -> list[bool]:
        self.rig.store.held.add((kind, name))
        released: list[bool] = []

        def release() -> None:
            if (kind, name) in self.rig.store.held and lagging(self.rig, kind, name):
                self.rig.store.held.discard((kind, name))
                released.append(self.checked())

        self.rig.on_tick = release
        self.addCleanup(setattr, self.rig, "on_tick", None)
        return released

    def routers(self) -> dict[str, str]:
        return {name: self.rig.pods[name]["metadata"]["uid"] for name in kubernetes_target.ROUTERS}

    def test_router_start_passes_on_the_router_pods_of_a_new_fleet_file(self):
        self.assertEqual(self.deploy("run")[0], 0)
        old = self.routers()
        released = self.release_when_seen("StatefulSet", objects.ROUTER_SET)
        code, result = self.rerun({"NARWHAL_TTFT_S": "5"})
        self.assertEqual(code, 0, result)
        self.assertIn("router-start", result["data"]["ran"])
        self.assertEqual(released, [False])
        self.rig.settle()
        new = self.routers()
        self.assertFalse(set(old.values()) & set(new.values()))
        recorded = self.record()["stages"]["router-start"]["products"]["router_identity"]
        self.assertEqual({name: value["pod_uid"] for name, value in recorded.items()}, new)
        router = self.rig.store.get(STATEFUL_SET, NAMESPACE, objects.ROUTER_SET)
        revision = router["status"]["updateRevision"]
        self.assertEqual(router["status"]["currentRevision"], revision)
        for name in kubernetes_target.ROUTERS:
            labels = self.rig.pods[name]["metadata"]["labels"]
            self.assertEqual(labels["controller-revision-hash"], revision)

    def test_router_start_waits_for_haproxy_to_roll_out(self):
        released = self.release_when_seen("Deployment", objects.HAPROXY)
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(released, [False])

    def test_router_start_waits_for_a_router_of_the_new_pods_to_hold_the_lease(self):
        self.assertEqual(self.deploy("run")[0], 0)
        stale = self.rig.holder
        self.rig.elect = False
        elected: list[bool] = []

        def elect() -> None:
            pods = [self.rig.pods.get(name) for name in kubernetes_target.ROUTERS]
            rolled = all(
                pod is not None
                and pod["metadata"]["uid"] != stale[1]
                and kubernetes_target.pod_ready(pod)
                for pod in pods
            )
            if rolled and not self.rig.elect:
                self.rig.elect = True
                elected.append(self.checked())

        self.rig.on_tick = elect
        self.addCleanup(setattr, self.rig, "on_tick", None)
        code, result = self.rerun({"NARWHAL_TTFT_S": "5"})
        self.assertEqual(code, 0, result)
        self.assertEqual(elected, [False])
        self.assertNotEqual(self.rig.holder, stale)

    def test_router_start_fails_while_no_new_router_takes_the_lease(self):
        self.assertEqual(self.deploy("run")[0], 0)
        self.rig.elect = False
        code, result = self.rerun({"NARWHAL_TTFT_S": "5"})
        self.assertEqual(code, 4, result)
        self.assertEqual(result["data"]["failed_stage"], "router-start")
        message = result["errors"][0]["message"]
        self.assertIn("did not roll out", message)
        self.assertIn("took the Lease before pod router-0's router started", message)

    def test_router_start_fails_on_a_haproxy_rollout_past_its_deadline(self):
        self.rig.store.held.add(("Deployment", objects.HAPROXY))

        def stall() -> None:
            haproxy = self.rig.store._objects[DEPLOYMENT].get((NAMESPACE, objects.HAPROXY))
            if haproxy is not None and not haproxy.get("status"):
                stuck = {
                    "type": "Progressing",
                    "status": "False",
                    "reason": kubernetes_target.STUCK,
                    "message": 'ReplicaSet "haproxy-1" has timed out progressing.',
                }
                self.rig.store.put({**haproxy, "status": {"conditions": [stuck]}})

        self.rig.on_tick = stall
        self.addCleanup(setattr, self.rig, "on_tick", None)
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        self.assertEqual(result["data"]["failed_stage"], "router-start")
        self.assertIn("has timed out progressing", result["errors"][0]["message"])

    def test_engine_start_reads_the_revision_of_the_template_install_applied(self):
        self.assertEqual(self.deploy("run")[0], 0)
        old = {role: self.rig.pods[role]["metadata"]["uid"] for role in ENGINES}
        self.rig.store.create(
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": "engine-key-v2", "namespace": NAMESPACE},
                "data": {"api-key": base64.b64encode(b"second-" + b"s" * 40).decode()},
            }
        )
        self.rig.secret = {"name": "engine-key-v2", "key": "api-key"}
        released = self.release_when_seen("StatefulSet", "engine")
        code, result = self.rerun({"NARWHAL_KUBERNETES_API_KEY_SECRET": "engine-key-v2/api-key"})
        self.assertEqual(code, 0, result)
        self.assertEqual(len(released), 1)
        self.rig.settle()
        engines = self.rig.store.get(STATEFUL_SET, NAMESPACE, "engine")
        for role in ENGINES:
            pod = self.rig.pods[role]
            self.assertNotEqual(pod["metadata"]["uid"], old[role])
            self.assertEqual(
                pod["metadata"]["labels"]["controller-revision-hash"],
                engines["status"]["updateRevision"],
            )


class RolloutRuleTests(unittest.TestCase):
    def statefulset(self, *, generation=2, seen=2, current="r2", update="r2") -> dict:
        status = {"observedGeneration": seen, "currentRevision": current, "updateRevision": update}
        return {"metadata": {"name": "router", "generation": generation}, "status": status}

    def pod(self, revision="r2", *, ready=True, deleting=False) -> dict:
        metadata: dict = {"labels": {"controller-revision-hash": revision}}
        if deleting:
            metadata["deletionTimestamp"] = "2026-11-29T10:00:00Z"
        condition = {"type": "Ready", "status": "True" if ready else "False"}
        return {"metadata": metadata, "status": {"conditions": [condition]}}

    def test_a_statefulset_has_rolled_out_once_every_pod_is_ready_at_its_update_revision(self):
        rolled = kubernetes_target.statefulset_rolled
        pods = {"router-0": self.pod(), "router-1": self.pod()}
        self.assertEqual(rolled(self.statefulset(), pods), "")
        cases = {
            "it does not exist": (None, pods),
            "has not seen generation 3": (self.statefulset(generation=3), pods),
            "rolling its pods to revision r2": (self.statefulset(current="r1"), pods),
            "pod router-1 does not exist": (self.statefulset(), {**pods, "router-1": None}),
            "pod router-1 runs revision r1": (
                self.statefulset(),
                {**pods, "router-1": self.pod("r1")},
            ),
            "pod router-1 is terminating": (
                self.statefulset(),
                {**pods, "router-1": self.pod(deleting=True)},
            ),
            "pod router-1 is not Ready": (
                self.statefulset(),
                {**pods, "router-1": self.pod(ready=False)},
            ),
        }
        for why, (statefulset, found) in cases.items():
            with self.subTest(why):
                self.assertIn(why, rolled(statefulset, found))

    def test_a_deployment_has_rolled_out_once_no_old_or_unavailable_replica_is_left(self):
        def deployment(seen=2, replicas=2, updated=2, available=2, wanted=2):
            status = {
                "observedGeneration": seen,
                "replicas": replicas,
                "updatedReplicas": updated,
                "availableReplicas": available,
            }
            return {
                "metadata": {"name": "haproxy", "generation": 2},
                "spec": {"replicas": wanted},
                "status": status,
            }

        rolled = kubernetes_target.deployment_rolled
        self.assertEqual(rolled(deployment()), "")
        cases = {
            "has not seen generation 2": deployment(seen=1),
            "1 of 2 pods run its current template": deployment(updated=1, replicas=3),
            "1 old pods are still running": deployment(replicas=3),
            "1 of 2 updated pods are available": deployment(available=1),
        }
        for why, found in cases.items():
            with self.subTest(why):
                self.assertIn(why, rolled(found))

    def test_the_lease_holder_must_have_taken_the_lease_in_a_current_router_container(self):
        routers = {"router-0": {"started_at": "2026-11-29T10:00:05Z"}, "router-1": {}}

        def lease(holder, acquired="2026-11-29T10:00:06.250000Z"):
            return {"spec": {"holderIdentity": holder, "acquireTime": acquired}}

        holder = kubernetes_target.lease_holder
        self.assertEqual(holder(lease("router-0:4f2a"), routers), "")
        self.assertEqual(holder(lease("router-0:4f2a", "2026-11-29T10:00:05.500000Z"), routers), "")
        cases = {
            "does not exist": None,
            "names no holder": lease(""),
            "is no router pod": lease("router-2:4f2a"),
            "before pod router-0's router started": lease(
                "router-0:4f2a", "2026-11-29T10:00:04.999999Z"
            ),
            "before pod router-1's router started": lease("router-1:77c1"),
        }
        for why, found in cases.items():
            with self.subTest(why):
                self.assertIn(why, holder(found, routers))

    def test_a_router_id_with_a_colon_names_its_router(self):
        routers = {"router-0:8000": {"started_at": "2026-11-29T10:00:05Z"}}
        lease = {
            "spec": {
                "holderIdentity": "router-0:8000:4f2a",
                "acquireTime": "2026-11-29T10:00:06Z",
            }
        }
        self.assertEqual(kubernetes_target.lease_holder(lease, routers), "")


class PodProbeTests(unittest.TestCase):
    def test_the_pod_probe_reports_the_ssh_probe_s_model_facts_and_variables(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        model_dir = Path(folder.name)
        (model_dir / "config.json").write_text(
            '{"torch_dtype": "bfloat16", "max_position_embeddings": 32768.0, "vision_config": {}}'
        )
        inputs = {
            "model_dir": str(model_dir),
            "packages": "vllm",
            "environment_prefixes": ["VLLM_"],
            "managed_environment": ["VLLM_MANAGED"],
            "job_environment": ["VLLM_JOB"],
        }
        environment = {
            "VLLM_ROCM_USE_AITER": "1",
            "VLLM_API_KEY": "private",
            "VLLM_SKIP_COMPAT_CHECK": "1",
            "VLLM_MANAGED": "1",
            "VLLM_JOB": "1",
            "PATH": "/bin",
        }
        topology = Path("/sys/class/kfd/kfd/topology/nodes")
        files = {
            topology / "0/properties": "drm_render_minor 128\nlocation_id 2048\n",
            Path("/sys/module/amdgpu/version"): "6.0.0\n",
        }
        read_text = Path.read_text

        def run(args, **kwargs):
            if args != ["rocminfo"]:
                self.fail(f"unexpected command: {args}")
            output = "Agent 1\nDevice Type: GPU\nMarketing Name: test GPU\nBDFID: 2048\n"
            return subprocess.CompletedProcess(args, 0, output, "")

        output = io.StringIO()
        with (
            patch("sys.stdin", io.StringIO(json.dumps(inputs))),
            patch("subprocess.run", side_effect=run),
            patch.dict(os.environ, environment, clear=True),
            patch("importlib.metadata.distributions", return_value=[]),
            patch.object(Path, "exists", lambda path: str(path).startswith("/dev/")),
            patch.object(Path, "read_text", lambda path: files.get(path) or read_text(path)),
            patch.object(Path, "glob", lambda path, pattern: [topology / "0"]),
            contextlib.redirect_stdout(output),
        ):
            exec(compile(kubernetes_target.POD_PROBE, "pod probe", "exec"), {})
        found = json.loads(output.getvalue())
        facts = model_facts(str(model_dir))
        self.assertEqual({key: found[key] for key in facts}, facts)
        self.assertEqual(found["max_model_len"], 32768)
        self.assertTrue(found["multimodal"])
        self.assertEqual(found["image_environment"], {"VLLM_ROCM_USE_AITER": "1"})


class NodeLossTests(KubernetesTest):
    def set_ready(self, name: str, status: str) -> None:
        node = copy.deepcopy(self.rig.store.get(kubernetes_node_kind(), None, name))
        node["status"]["conditions"] = [
            {"type": "Ready", "status": status, "lastTransitionTime": "2026-11-28T20:28:33Z"}
        ]
        self.rig.store.put(node)

    def test_a_route_to_a_lost_node_is_held_without_a_job_and_observed_once_it_returns(self):
        self.assertEqual(self.deploy("run")[0], 0)
        seen = {edge: self.rig.calls[f"observe[{edge}]"] for edge in EDGES}
        jobs = len(self.rig.created)
        self.set_ready("gpu-b", "Unknown")
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["data"]["ran"], [])
        made = self.rig.created[jobs:]
        self.assertEqual([e for e in made if e.get("node") or e["kind"] == "fabric-probe"], [])
        self.assertEqual({edge: self.rig.calls[f"observe[{edge}]"] for edge in EDGES}, seen)
        for edge in EDGES:
            entry = self.record()["stages"][f"fabric-edge[{edge}]"]
            self.assertNotIn("link", entry["observed_at"])
        self.set_ready("gpu-b", "True")
        self.assertEqual(self.deploy("run")[0], 0)
        for edge in EDGES:
            self.assertEqual(self.rig.calls[f"observe[{edge}]"], seen[edge] + 1)

    def test_a_gate_pinned_to_a_lost_node_ends_at_once_and_its_job_goes(self):
        self.assertEqual(self.deploy("run")[0], 0)
        self.set_ready("gpu-b", "Unknown")
        deployment = self.deployment()
        context = kubernetes_target._LiveContext(self.run)
        gate = kubernetes_target.Gate(
            "fabric-probe", "gpu-b-probe", ["sh", "-c", "true"], node="gpu-b", plain=True
        )
        start = self.rig.store.clock()
        with self.assertRaisesRegex(kubernetes_target.NodeLost, "node gpu-b is Ready Unknown"):
            deployment.gate(context, gate)
        self.assertLess(
            self.rig.store.clock() - start, kubernetes_target.JOB_SECONDS["fabric-probe"]
        )
        self.rig.settle()
        [made] = [entry for entry in self.rig.created if entry.get("node") == "gpu-b"][-1:]
        self.assertIsNone(self.rig.store._objects[JOB].get((NAMESPACE, made["name"])))
        self.assertTrue(issubclass(kubernetes_target.NodeLost, kubernetes_target.Interrupted))

    def test_a_live_check_in_a_later_pass_replaces_the_log_its_job_name_left(self):
        self.assertEqual(self.deploy("run")[0], 0)
        gate = kubernetes_target.Gate(
            "fabric-probe", "gpu-b-probe", ["sh", "-c", "true"], node="gpu-b", plain=True
        )
        first = self.deployment().gate(kubernetes_target._LiveContext(self.run), gate)
        self.rig.listening["gpu-b"] = (8001,)
        again = self.deployment().gate(kubernetes_target._LiveContext(self.run), gate)
        self.assertEqual(again.name, first.name)
        self.assertEqual(again.log, first.log)
        self.assertEqual(again.log.read_text(), again.output)
        self.assertNotEqual(again.output, first.output)
        self.assertEqual(oct(again.log.stat().st_mode & 0o777), "0o600")
        self.assertEqual([p.name for p in again.log.parent.glob(".*")], [])

    def test_a_gate_whose_pod_a_lost_node_keeps_runs_again_at_each_pass(self):
        lost: dict[str, str] = {}

        def lose_the_node() -> None:
            for job in self.rig.live_jobs():
                spec = job["spec"]["template"]["spec"]
                if job["metadata"]["name"].startswith("prepare-") and spec["nodeName"] != "gpu-b":
                    self.rig.released.add(job["metadata"]["name"])
            for pod in self.rig.store.live(POD, NAMESPACE):
                job = (pod["metadata"].get("labels") or {}).get("job-name", "")
                running = (pod.get("status") or {}).get("phase") == "Running"
                if job.startswith("prepare-") and pod["spec"]["nodeName"] == "gpu-b" and running:
                    lost.setdefault("pod", pod["metadata"]["name"])
                    self.set_ready("gpu-b", "Unknown")
                    self.rig.hold = set()

        self.rig.hold = {"prepare"}
        self.rig.on_tick = lose_the_node
        self.deploy("run", "--until", "engine-prepare")
        self.rig.on_tick = None
        stage = "engine-prepare[engine-2]"
        self.assertEqual(self.record()["stages"][stage]["status"], "interrupted")
        left = self.rig.store.get(POD, NAMESPACE, lost["pod"])
        self.assertIsNotNone(left["metadata"].get("deletionTimestamp"))
        start = self.rig.store.clock()
        code, result = self.deploy("run", "--until", "engine-prepare")
        self.assertEqual(code, 4, result)
        entry = self.record()["stages"][stage]
        self.assertEqual(entry["status"], "interrupted", entry)
        self.assertIn("node gpu-b is Ready Unknown", entry["failure"]["message"])
        self.assertLess(self.rig.store.clock() - start, kubernetes_target.GONE_SECONDS)
        self.set_ready("gpu-b", "True")
        code, result = self.deploy("run", "--until", "engine-prepare")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.record()["stages"][stage]["status"], "passed")

    def test_an_engine_whose_node_is_deleted_has_the_next_pass_run_access_again(self):
        self.assertEqual(self.deploy("run")[0], 0)
        self.rig.store.remove(kubernetes_node_kind(), None, "gpu-b")
        self.rig.store.remove(POD, NAMESPACE, "engine-2")
        self.rig.settle()
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        entry = self.record()["stages"]["engine-start[engine-2]"]
        self.assertEqual(entry["status"], "interrupted")
        self.assertIn(
            "engine-2 cannot start: node gpu-b is gone from the cluster; the next pass runs "
            "access again, which fails until spec.engines.nodes names only nodes the cluster has",
            entry["failure"]["message"],
        )
        stale = json.loads((self.run / kubernetes_target.STALE_INVENTORY_FILE).read_text())
        self.assertEqual(stale, {"access": "stages/access/attempt-1", "gone": ["gpu-b"]})
        code, result = self.deploy("run")
        self.assertNotEqual(code, 0, result)
        access = self.record()["stages"]["access"]
        self.assertEqual((access["status"], access["attempt"]), ("failed", 2))
        self.assertIn("gpu-b", access["failure"]["message"])

    def old_engine_pod(self) -> dict:
        return self.rig.store.put(
            {
                "apiVersion": "v1",
                "kind": "Pod",
                "metadata": {
                    "name": "engine-2",
                    "namespace": NAMESPACE,
                    "labels": objects.labels(objects.ENGINE),
                    "deletionTimestamp": "2026-11-28T20:28:33Z",
                },
                "spec": {
                    "nodeName": "gpu-b",
                    "containers": [
                        {"name": "engine", "resources": {"limits": {GPU: "2"}}},
                    ],
                },
                "status": {"phase": "Running"},
            }
        )

    def test_a_job_refused_while_the_fleets_old_pod_holds_the_node_runs_again(self):
        old = self.old_engine_pod()
        ticks: list[float] = []

        def end_the_old_pod() -> None:
            ticks.append(self.rig.store.clock())
            if len(ticks) == 5:
                self.rig.store.remove(POD, NAMESPACE, old["metadata"]["name"])

        self.rig.on_tick = end_the_old_pod
        code, result = self.deploy("run", "--until", "discover")
        self.rig.on_tick = None
        self.assertEqual(code, 4, result)
        entry = self.record()["stages"]["discover"]
        self.assertEqual(entry["status"], "interrupted", entry)
        self.assertIn(f"refused the pod: OutOf{GPU}", entry["failure"]["message"])
        self.assertIn(
            "the fleet's pods engine-2 being deleted on node gpu-b held its resources",
            entry["failure"]["message"],
        )
        self.assertGreaterEqual(len(ticks), 5)
        code, result = self.deploy("run", "--until", "discover")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.record()["stages"]["discover"]["status"], "passed")

    def test_a_job_refused_by_an_old_pod_that_went_before_the_gate_looked_runs_again(self):
        old = self.old_engine_pod()
        self.rig.hold = {"discovery"}
        ticks: list[float] = []

        def end_the_old_pod_then_release() -> None:
            ticks.append(self.rig.store.clock())
            if len(ticks) == 1:
                self.rig.store.remove(POD, NAMESPACE, old["metadata"]["name"])
            if len(ticks) == 3:
                self.rig.hold = set()

        self.rig.on_tick = end_the_old_pod_then_release
        code, result = self.deploy("run", "--until", "discover")
        self.rig.on_tick = None
        self.assertEqual(code, 4, result)
        entry = self.record()["stages"]["discover"]
        self.assertEqual(entry["status"], "interrupted", entry)
        self.assertIn("They are gone", entry["failure"]["message"])

    def test_a_job_refused_while_the_fleets_old_pod_holds_the_node_waits_within_the_limit(self):
        self.old_engine_pod()
        fleet = copy.deepcopy(self.rig.fleet)
        fleet["spec"]["timeouts"] = {"stages": {"discover": 300}}
        self.rig.fleet = self.rig.store.put(fleet)
        self.rig.env = kubernetes_target.settings_env(self.rig.fleet, self.rig.settings)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, self.rig.env, clear=True))
        start = self.rig.store.clock()
        code, result = self.deploy("run", "--until", "discover")
        self.assertEqual(code, 4, result)
        entry = self.record()["stages"]["discover"]
        self.assertEqual(entry["status"], "timeout", entry)
        self.assertLess(self.rig.store.clock() - start, 300 + 60)

    def test_an_engine_whose_node_is_lost_retries_and_starts_once_the_node_returns(self):
        self.assertEqual(self.deploy("run")[0], 0)
        self.set_ready("gpu-b", "Unknown")
        self.rig.store.remove(POD, NAMESPACE, "engine-2")
        self.rig.settle()
        start = self.rig.store.clock()
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        entry = self.record()["stages"]["engine-start[engine-2]"]
        self.assertEqual(entry["status"], "interrupted")
        self.assertIn("node gpu-b is Ready Unknown", entry["failure"]["message"])
        self.assertLess(self.rig.store.clock() - start, kubernetes_target.START_SECONDS)
        self.set_ready("gpu-b", "True")
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.record()["stages"]["engine-start[engine-2]"]["status"], "passed")


class AdoptionTests(KubernetesTest):
    def test_a_job_made_under_the_name_after_a_lost_create_is_not_adopted(self):
        deployment = self.deployment()
        cluster = self.rig.cluster(self.rig.env, self.root / "logs")
        gate = objects.GateJob(
            name="probe",
            kind="fabric-probe",
            command=["ip"],
            deadline_seconds=1,
            keep="deploy/x/jobs/probe",
            node="gpu-a",
        )
        job = kubernetes_target.stamp(objects.job(deployment.fleet(), gate), None)
        self.rig.store.fail("create", JOB, name="probe", code=503)
        copies: list[dict] = []
        read = cluster.get

        def get(kind, name):
            found = read(kind, name)
            if kind.kind == "Job" and found is None and not copies:
                copies.append(cluster.create(kind, copy.deepcopy(job)))
            return found

        with patch.object(cluster, "get", get):
            self.assertFalse(deployment.create_job(cluster, job))
        [copied] = copies
        live = self.rig.store.get(JOB, NAMESPACE, "probe")
        self.assertNotEqual(live["metadata"]["uid"], copied["metadata"]["uid"])
        self.assertEqual(deployment.replaced("probe", live), "")
        self.assertNotEqual(deployment.replaced("probe", copied), "")

    def test_a_restart_mid_job_adopts_the_running_job_and_does_not_stall(self):
        self.rig.hold = {"profile"}
        self.crash_when("profile")
        self.crashed()
        entry = self.record()["stages"]["profile"]
        self.assertEqual(entry["status"], "running")
        [name] = entry["jobs"]
        self.assertIsNotNone(self.rig.store.get(JOB, NAMESPACE, name))
        self.rig.hold = set()
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        entry = self.record()["stages"]["profile"]
        self.assertEqual((entry["status"], entry["attempt"], entry["jobs"]), ("passed", 1, [name]))
        self.assertEqual(entry["reasons"], ["no attempt yet"])
        self.assertEqual(self.rig.kinds.count("profile"), 1)
        self.assertNotIn("discover", result["data"]["ran"])
        directory = self.run / entry["directory"]
        self.assertTrue((directory / "host" / "profiles.json").is_file())
        self.assertIsNone(self.rig.store._objects[JOB].get((NAMESPACE, name)))

    def test_an_interrupted_attempt_whose_jobs_are_gone_runs_again_and_removes_them(self):
        self.rig.hold = {"profile"}
        self.crash_when("profile")
        self.crashed()
        [name] = self.record()["stages"]["profile"]["jobs"]
        self.rig.store.delete(JOB, NAMESPACE, name, propagation_policy="Background")
        self.rig.settle()
        self.rig.hold = set()
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        entry = self.record()["stages"]["profile"]
        self.assertEqual(entry["attempt"], 2)
        self.assertEqual(entry["stale_jobs"], [])
        self.assertEqual(self.rig.kinds.count("profile"), 2)
        self.assertIsNone(self.rig.store._objects[CONFIG_MAP].get((NAMESPACE, name)))

    def test_a_job_whose_pod_was_deleted_runs_a_new_attempt_instead_of_resuming(self):
        self.rig.hold = {"profile"}
        lost: dict[str, str] = {}

        def delete_pod() -> None:
            for job in active(self.rig, "profile"):
                if lost:
                    return
                name = job["metadata"]["name"]
                lost["job"] = name
                for pod in self.rig.store.live(POD, NAMESPACE):
                    if (pod["metadata"].get("labels") or {}).get(
                        kubernetes_target.JOB_NAME_LABEL
                    ) == name:
                        self.rig.store.remove(POD, NAMESPACE, pod["metadata"]["name"])
                failed = copy.deepcopy(job)
                failed["status"] = {
                    "failed": 1,
                    "conditions": [
                        {"type": "Failed", "status": "True", "reason": "BackoffLimitExceeded"}
                    ],
                }
                self.rig.store.put(failed)

        self.rig.on_tick = delete_pod
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        entry = self.record()["stages"]["profile"]
        self.assertEqual((entry["status"], entry["attempt"]), ("interrupted", 1))
        self.assertIn("no pod of it is left to read", entry["failure"]["message"])
        self.assertIsNotNone(self.rig.store.get(JOB, NAMESPACE, lost["job"]))
        self.rig.on_tick = None
        self.rig.hold = set()
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        entry = self.record()["stages"]["profile"]
        self.assertEqual((entry["status"], entry["attempt"]), ("passed", 2))
        self.assertEqual(entry["stale_jobs"], [])
        self.assertNotIn(lost["job"], entry["jobs"])
        self.assertIsNone(self.rig.store._objects[JOB].get((NAMESPACE, lost["job"])))
        self.assertEqual(self.rig.kinds.count("profile"), 2)

    def test_a_gate_clears_its_own_outputs_before_its_tool_refuses_them(self):
        self.assertEqual(self.deploy("run")[0], 0)
        outputs = {
            "profile": ("profiles.json", "profiles.samples.json"),
            "calibrate": ("first-token-calibration.json",),
            "preflight": ("preflight-evidence.json",),
        }
        for kind, names in outputs.items():
            [entry] = self.entries(kind)
            script = " ".join(entry["command"])
            work = entry["keep"].rpartition("/jobs/")[0]
            line = "rm -f -- " + " ".join(f"/narwhal-state/{work}/{name}" for name in names)
            tool = "narwhal-profile" if kind == "profile" else "narwhal-check"
            with self.subTest(kind):
                self.assertIn(line, script)
                self.assertLess(script.index(line), script.index(tool))
        for job in self.rig.jobs.values():
            script = " ".join(job["entry"]["command"])
            for path in re.findall(r"--[a-z-]+-out (/narwhal-state/\S+)", script):
                with self.subTest(job["entry"]["kind"], path=path):
                    self.assertRegex(script, r"rm -f -- [^\n]*" + re.escape(path))

    def test_the_clearing_line_removes_only_the_named_outputs(self):
        work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work)
        for name in ("profiles.json", "profiles.samples.json", "fleet.json"):
            (work / name).write_text("{}")
        line = kubernetes_target._fresh(str(work), "profiles.json", "profiles.samples.json")
        subprocess.run(["sh", "-c", line], check=True)
        self.assertEqual(sorted(path.name for path in work.iterdir()), ["fleet.json"])
        subprocess.run(["sh", "-c", line], check=True)

    def test_every_multi_job_action_replays_safely(self):
        self.rig.hold = {"fabric-probe"}
        self.crash_when("fabric-probe")
        self.crashed()
        names = self.record()["stages"]["discover"]["jobs"]
        self.assertEqual(len(names), 4)
        self.rig.hold = set()
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.rig.kinds[:5], ["key-check", *["discovery", "fabric-probe"] * 2])
        self.assertEqual(self.rig.kinds.count("discovery"), 2)
        self.assertEqual(self.record()["stages"]["discover"]["jobs"], names)
        old = self.rig.pods["engine-2"]
        self.rig.pods["engine-2"] = {**old, "metadata": {**old["metadata"], "uid": "new-uid"}}

        def made() -> list[dict]:
            return [entry for entry in self.rig.created if entry["kind"] == "router-check"]

        checks = len(made())
        self.rig.hold = {"router-check"}
        saved: dict[str, bytes] = {}

        def second_check() -> None:
            started = len(made()) - checks
            if started == 1:
                self.rig.released.add(made()[-1]["name"])
            elif started == 2 and not saved:
                saved["record"] = (self.run / "run.json").read_bytes()
                raise Crash

        self.rig.on_tick = second_check
        with self.assertRaises(Crash):
            self.deploy("run")
        self.left_behind(saved["record"])
        self.rig.on_tick = None
        self.rig.hold = set()
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        replayed = made()[checks:]
        actions = [call(e)[0] for e in replayed]
        self.assertEqual(actions, ["readmit", "responses", "responses"])
        self.assertEqual(replayed[0]["name"], replayed[2]["name"])
        self.assertIn("--completion", call(replayed[2])[1])
        self.assertEqual(self.rig.live_jobs(), [])

    def test_a_signal_leaves_the_running_job_alone(self):
        self.rig.hold = {"profile"}

        def interrupt() -> None:
            if any(
                job["metadata"]["labels"][fleet_resource.GATE_LABEL] == "profile"
                for job in self.rig.live_jobs()
            ):
                raise KeyboardInterrupt

        self.rig.on_tick = interrupt
        code, result = self.deploy("run")
        self.assertEqual(code, 130, result)
        entry = self.record()["stages"]["profile"]
        self.assertEqual(entry["status"], "cancelled")
        [name] = entry["jobs"]
        self.assertIsNotNone(self.rig.store.get(JOB, NAMESPACE, name))
        self.assertNotIn(("Job", name), [(kind, job) for kind, job, _ in deletions(self.rig)])

    def test_a_cancelled_stage_deletes_its_jobs_and_the_pass_stops(self):
        self.rig.hold = {"profile"}
        deployment = self.deployment()
        runner = deployment.runner()
        stop = Stop()

        def cancel() -> None:
            if any(
                job["metadata"]["labels"][fleet_resource.GATE_LABEL] == "profile"
                for job in self.rig.live_jobs()
            ):
                stop.cancel("profile")

        self.rig.on_tick = cancel
        result = runner.run(k8s_inputs.inputs(self.rig.env), stop=stop)
        self.assertTrue(result.stopped)
        entry = self.record()["stages"]["profile"]
        self.assertEqual(entry["status"], "cancelled")
        [name] = entry["jobs"]
        self.assertIn(("Job", name, "Background"), deletions(self.rig))
        self.rig.settle()
        self.assertEqual(self.rig.live_jobs(), [])

    def test_a_cancelled_stage_ends_only_once_its_jobs_pods_are_gone(self):
        self.rig.hold = {"profile"}
        deployment = self.deployment()
        runner = deployment.runner()
        stop = Stop()
        held: dict[str, str] = {}
        waits = []

        def pods(job: str) -> list[dict]:
            return [
                pod
                for pod in self.rig.store.live(POD, NAMESPACE)
                if pod["metadata"]["labels"].get(kubernetes_target.JOB_NAME_LABEL) == job
            ]

        def cancel() -> None:
            if not held:
                for job in active(self.rig, "profile"):
                    for pod in pods(job["metadata"]["name"]):
                        held[job["metadata"]["name"]] = pod["metadata"]["name"]
                        self.rig.store.patch(
                            POD,
                            NAMESPACE,
                            pod["metadata"]["name"],
                            {"metadata": {"finalizers": ["example.com/kubelet"]}},
                        )
                if held:
                    stop.cancel("profile")
                return
            [(job, pod)] = held.items()
            jobs = {item["metadata"]["name"] for item in self.rig.store.live(JOB, NAMESPACE)}
            if job not in jobs and pods(job):
                waits.append(1)
                if len(waits) == 3:
                    self.rig.store.patch(POD, NAMESPACE, pod, {"metadata": {"finalizers": None}})

        self.rig.on_tick = cancel
        result = runner.run(k8s_inputs.inputs(self.rig.env), stop=stop)
        self.assertTrue(result.stopped)
        self.assertEqual(self.record()["stages"]["profile"]["status"], "cancelled")
        [job] = held
        self.assertEqual(len(waits), 3)
        self.assertEqual(pods(job), [])

    def test_a_gate_job_swapped_under_its_name_fails_the_stage_and_is_not_read(self):
        self.rig.hold = {"profile"}
        swapped: dict[str, dict] = {}

        def replace() -> None:
            if not swapped and (running := active(self.rig, "profile")):
                name = running[0]["metadata"]["name"]
                swapped["job"] = swap(self.rig, name)
                self.rig.hold = set()

        self.rig.on_tick = replace
        code, result = self.deploy("run")
        self.rig.on_tick = None
        self.assertEqual(code, 4, result)
        self.assertEqual(result["data"]["failed_stage"], "profile")
        forged = swapped["job"]
        name = forged["metadata"]["name"]
        message = result["errors"][0]["message"]
        self.assertIn(f"Job {name} was replaced", message)
        self.assertIn(forged["metadata"]["uid"], message)
        entry = self.record()["stages"]["profile"]
        self.assertNotEqual(entry["job_uids"][name], forged["metadata"]["uid"])
        directory = self.run / entry["directory"]
        self.assertFalse((directory / "host" / "profiles.json").exists())
        self.assertIsNotNone(self.rig.store.get(JOB, NAMESPACE, name))
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.record()["stages"]["profile"]["attempt"], 2)
        self.assertIsNone(self.rig.store._objects[JOB].get((NAMESPACE, name)))

    def test_a_gate_job_swapped_while_no_runner_ran_is_not_adopted(self):
        self.rig.hold = {"profile"}
        self.crash_when("profile")
        self.crashed()
        entry = self.record()["stages"]["profile"]
        [name] = entry["jobs"]
        created = self.rig.store.get(JOB, NAMESPACE, name)["metadata"]["uid"]
        self.assertEqual(entry["job_uids"], {name: created})
        forged = swap(self.rig, name)
        self.rig.hold = set()
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        self.assertEqual(result["data"]["failed_stage"], "profile")
        message = result["errors"][0]["message"]
        self.assertIn(f"Job {name} was replaced", message)
        self.assertIn(forged["metadata"]["uid"], message)
        self.assertEqual(
            self.rig.store.get(JOB, NAMESPACE, name)["metadata"]["uid"], forged["metadata"]["uid"]
        )
        self.assertFalse((self.run / entry["directory"] / "host" / "profiles.json").exists())

    def test_a_gate_reads_only_the_pods_its_job_controller_labelled(self):
        deployment = self.deployment()
        job = {"metadata": {"name": "gate-x", "uid": "uid-x"}}
        owned = {"uid": "uid-x", "controller": True, "kind": "Job"}
        pods = [
            {
                "metadata": {
                    "name": "labelled",
                    "creationTimestamp": "1",
                    "labels": {kubernetes_target.CONTROLLER_UID_LABEL: "uid-x"},
                    "ownerReferences": [owned],
                }
            },
            {
                "metadata": {
                    "name": "named",
                    "creationTimestamp": "2",
                    "labels": {
                        kubernetes_target.JOB_NAME_LABEL: "gate-x",
                        kubernetes_target.CONTROLLER_UID_LABEL: "uid-y",
                    },
                    "ownerReferences": [{**owned, "uid": "uid-y"}],
                }
            },
            {
                "metadata": {
                    "name": "unowned",
                    "creationTimestamp": "3",
                    "labels": {kubernetes_target.CONTROLLER_UID_LABEL: "uid-x"},
                    "ownerReferences": [{**owned, "controller": False}],
                }
            },
        ]
        selectors = []

        class Pods:
            def list(self, kind, labels=None):
                selectors.append(dict(labels or {}))
                return [
                    pod
                    for pod in pods
                    if all(pod["metadata"]["labels"].get(k) == v for k, v in labels.items())
                ]

        found = deployment.job_pods(cast(cluster_client.Cluster, Pods()), job)
        self.assertEqual([pod["metadata"]["name"] for pod in found], ["labelled"])
        self.assertEqual(selectors, [{kubernetes_target.CONTROLLER_UID_LABEL: "uid-x"}])

    def test_a_job_of_the_name_another_owner_controls_is_refused(self):
        uid = self.rig.env[kubernetes_target.FLEET_UID]
        name = objects.job_name("discovery", uid, "discover", "", 1, 0)
        self.rig.store.create(
            {
                "apiVersion": "batch/v1",
                "kind": "Job",
                "metadata": {"name": name, "namespace": NAMESPACE},
                "spec": {
                    "template": {
                        "spec": {
                            "restartPolicy": "Never",
                            "containers": [{"name": "gate", "image": "busybox"}],
                        }
                    }
                },
            }
        )
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        self.assertEqual(result["data"]["failed_stage"], "discover")
        self.assertIn("another owner controls it", result["errors"][0]["message"])
        deployment = self.deployment()
        with self.assertRaisesRegex(ValueError, "another owner controls it"):
            deployment.adopt({"stage": "discover", "instance": "", "jobs": [name]})


def swap(rig: Rig, name: str) -> dict:
    live = rig.store.get(JOB, NAMESPACE, name)
    forged = copy.deepcopy(live)
    forged.pop("status", None)
    for field in ("uid", "resourceVersion", "creationTimestamp", "managedFields", "generation"):
        forged["metadata"].pop(field, None)
    forged["spec"].pop("selector", None)
    labels = forged["spec"]["template"]["metadata"]["labels"]
    for label in list(labels):
        if "controller-uid" in label:
            del labels[label]
    for pod in rig.store.live(POD, NAMESPACE):
        if (pod["metadata"].get("labels") or {}).get(kubernetes_target.JOB_NAME_LABEL) == name:
            rig.store.remove(POD, NAMESPACE, pod["metadata"]["name"])
    rig.store.remove(JOB, NAMESPACE, name)
    made = rig.store.create(forged)
    assert made["metadata"]["uid"] != live["metadata"]["uid"]
    return made


def active(rig: Rig, kind: str) -> list[dict]:
    return [
        job
        for job in rig.live_jobs()
        if job["metadata"]["labels"][fleet_resource.GATE_LABEL] == kind
        and (job.get("status") or {}).get("active")
    ]


class ReviewTests(KubernetesTest):
    def test_a_new_run_directory_replaces_another_runs_job_of_its_name(self):
        self.rig.hold = {"discovery"}
        self.crash_when("discovery")
        self.crashed()
        first = self.record()["run_id"]
        [held, *_] = self.record()["stages"]["discover"]["jobs"]
        earlier = self.rig.store.get(JOB, NAMESPACE, held)["metadata"]["uid"]
        self.rig.hold = set()
        self.run = self.root / "run-b"
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        second = self.record()["run_id"]
        made = [entry for entry in self.rig.created if entry["name"] == held]
        self.assertEqual(len(made), 2)
        self.assertIn(f"deploy/{first}/", made[0]["keep"])
        self.assertIn(f"deploy/{second}/", made[1]["keep"])
        self.assertIn((held, earlier), self.rig.preconditions)
        job = self.rig.jobs[held]["job"]
        self.assertIn(kubernetes_target.SPEC_ANNOTATION, job["metadata"]["annotations"])

    def test_every_delete_names_the_uid_it_read(self):
        self.assertEqual(self.deploy("run")[0], 0)
        self.assertTrue(self.rig.preconditions)
        self.assertTrue(all(uid for _, uid in self.rig.preconditions))

    def test_a_brief_api_outage_mid_stage_is_waited_out(self):
        self.rig.hold = {"profile"}
        outage = {}

        def go_down() -> None:
            if not outage and active(self.rig, "profile"):
                outage["at"] = self.rig.store.clock()
                self.rig.outage_until = outage["at"] + 30
                self.rig.hold = set()

        self.rig.on_tick = go_down
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertGreater(self.rig.calls["refused in the outage"], 0)
        self.assertGreaterEqual(self.rig.store.clock(), outage["at"] + 30)
        self.assertEqual(self.rig.kinds.count("profile"), 1)

    def test_an_unreadable_log_interrupts_the_attempt_and_the_next_pass_adopts_the_job(self):
        self.rig.hold = {"profile"}

        def refuse_logs() -> None:
            if active(self.rig, "profile") and not self.rig.calls["logs refused"]:
                self.rig.calls["logs refused"] += 1
                self.rig.hold = set()
                self.rig.store.fail(
                    "logs", POD, code=403, message="forbidden", times=kubernetes_target.LOG_TRIES
                )

        self.rig.on_tick = refuse_logs
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        entry = self.record()["stages"]["profile"]
        self.assertEqual(entry["status"], "interrupted")
        self.assertIn("its log could not be read", entry["failure"]["message"])
        [name] = entry["jobs"]
        self.assertIsNotNone(self.rig.store.get(JOB, NAMESPACE, name))
        self.rig.on_tick = None
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        entry = self.record()["stages"]["profile"]
        self.assertEqual((entry["status"], entry["attempt"]), ("passed", 1))
        self.assertEqual(self.rig.kinds.count("profile"), 1)

    def test_a_router_pod_that_waits_for_a_node_a_while_still_starts(self):
        label = {"example.com/router": "yes"}
        self.rig.router_selector = label
        waited = {}

        def add_node() -> None:
            pending = self.rig.pods.get("router-0")
            if pending is None:
                return
            waited.setdefault("since", self.rig.store.clock())
            if self.rig.store.clock() - waited["since"] > 60 and "done" not in waited:
                waited["done"] = True
                node = copy.deepcopy(self.rig.store.get(kubernetes_node_kind(), None, "cpu-a"))
                node["metadata"]["labels"].update(label)
                self.rig.store.put(node)

        self.rig.on_tick = add_node
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertTrue(waited.get("done"))

    def test_a_router_pod_no_node_takes_for_minutes_fails_router_start(self):
        self.rig.router_selector = {"example.com/router": "yes"}
        self.assertEqual(self.deploy("run", "--until", "preflight")[0], 0)
        start = self.rig.store.clock()
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        self.assertEqual(result["data"]["failed_stage"], "router-start")
        self.assertIn("no node can schedule the pod", result["errors"][0]["message"])
        self.assertGreater(
            self.rig.store.clock() - start, kubernetes_target.ROUTER_UNSCHEDULABLE_SECONDS
        )

    def test_a_key_edited_in_place_reruns_the_engines_and_the_routers(self):
        self.assertEqual(self.deploy("run")[0], 0)
        kept = json.loads((self.run / kubernetes_target.CREDENTIAL_FILE).read_text())
        self.assertEqual(set(kept), {"salt", "hmac", "control_hmac"})
        self.rig.set_key("rotated-in-place-" + "r" * 30)
        code, result = self.deploy("plan")
        self.assertNotIn(
            "engine-prepare[engine-1]", [r["stage"] for r in result["data"]["stages"] if r["runs"]]
        )
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        ran = set(result["data"]["ran"])
        self.assertTrue({f"engine-prepare[{role}]" for role in ENGINES} <= ran)
        self.assertIn("router-start", ran)
        self.assertFalse({"access", "discover"} & ran)
        now = json.loads((self.run / kubernetes_target.CREDENTIAL_FILE).read_text())
        self.assertEqual(now["salt"], kept["salt"])
        self.assertNotEqual(now["hmac"], kept["hmac"])
        stored = (self.run / kubernetes_target.CREDENTIAL_FILE).read_text()
        for key in (SECRET, "rotated-in-place-" + "r" * 30):
            self.assertNotIn(key, stored)
            self.assertNotIn(hashlib.sha256(key.encode()).hexdigest(), stored)
        self.assertEqual(stat.S_IMODE((self.run / "credential.json").stat().st_mode), 0o600)
        code, result = self.deploy("run")
        self.assertEqual(result["data"]["ran"], [])

    def test_a_resumed_sample_whose_server_window_passed_is_interrupted(self):
        self.assertEqual(self.deploy("run")[0], 0)
        hosts = {role: Host(node, "", None, (role,)) for role, node in NODES.items()}
        endpoints = {
            role: fabric.Endpoint(hosts[role], f"10.0.0.{role[-1]}", "f0", "ucx_tcp", None)
            for role in NODES
        }
        engines = {
            role: fabric.Engine(
                role, hosts[role], endpoints[role], "f0", 2, Path("l"), {}, {}, True, False
            )
            for role in NODES
        }
        plan = fabric.Fabric(engines, (), None, 5201, "/tmp", {}, {})  # type: ignore[arg-type]
        sample = fabric.Sample(
            endpoints["engine-1"], endpoints["engine-2"], ("engine-1",), ("engine-2",)
        )
        context = kubernetes_target._LiveContext(self.run)
        first = self.deployment()
        kubernetes_target.JobShell(first, context).sample(plan, "e", sample)  # type: ignore[arg-type]
        server, client = [e["name"] for e in self.rig.created if e["kind"].startswith("fabric-")][
            -2:
        ]
        if self.rig.store._objects[JOB].get((NAMESPACE, client)) is not None:
            self.rig.store.remove(JOB, NAMESPACE, client)
        self.rig.store.put(self.finished(server))
        context.resumed = True  # type: ignore[attr-defined]
        shutil.rmtree(context.directory)
        again = self.deployment()
        with self.assertRaisesRegex(kubernetes_target.Interrupted, "window passed"):
            kubernetes_target.JobShell(again, context).sample(plan, "e", sample)  # type: ignore[arg-type]
        self.rig.settle()
        self.assertIsNone(self.rig.store._objects[JOB].get((NAMESPACE, server)))

    def finished(self, name: str) -> dict:
        job = copy.deepcopy(self.rig.store.get(JOB, NAMESPACE, name))
        job["status"] = {
            "succeeded": 1,
            "conditions": [{"type": "Complete", "status": "True"}],
        }
        return job

    def test_a_pod_waiting_on_its_claim_or_a_passing_runtime_error_is_not_failed(self):
        unbound = {
            "status": {
                "conditions": [
                    {
                        "type": "PodScheduled",
                        "status": "False",
                        "reason": "Unschedulable",
                        "message": "0/3 nodes are available: pod has unbound immediate "
                        "PersistentVolumeClaims.",
                    }
                ]
            }
        }
        self.assertIsNone(kubernetes_target.never_runs(unbound, scheduled=True))
        created = {
            "status": {
                "containerStatuses": [
                    {"name": "gate", "state": {"waiting": {"reason": "CreateContainerError"}}}
                ]
            }
        }
        self.assertIsNone(kubernetes_target.never_runs(created, scheduled=False))


class ApiFailureTests(KubernetesTest):
    def assert_met(self) -> None:
        self.assertEqual(self.rig.store.faults, [])

    def test_a_job_create_whose_reply_was_lost_is_read_back_not_made_twice(self):
        self.rig.store.fail("create", JOB, code=503, commit=True)
        self.rig.store.fail("create", JOB, code=503, commit=False)
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assert_met()
        self.assertEqual(self.rig.kinds, JOBS)
        self.assertEqual(len(self.rig.created), len(JOBS))

    def test_an_apply_or_delete_whose_reply_was_lost_is_made_again(self):
        self.rig.store.fail("apply", CONFIG_MAP, code=503, commit=True)
        self.rig.store.fail("apply", STATEFUL_SET, code=504)
        self.rig.store.fail("delete", JOB, code=503, commit=False)
        self.rig.store.fail("delete", CONFIG_MAP, code=500, commit=True)
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assert_met()
        self.assertEqual(self.rig.live_jobs(), [])
        self.assertEqual(self.rig.config_maps, {})

    def test_a_list_whose_resource_version_expired_is_read_again(self):
        self.rig.store.fail("list", POD, code=410, times=2)
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assert_met()

    def test_a_job_whose_name_is_taken_but_missing_fails_its_stage(self):
        uid = self.rig.env[kubernetes_target.FLEET_UID]
        name = objects.job_name("discovery", uid, "discover", "", 1, 0)
        self.rig.store.fail("create", JOB, name=name, code=409, message="already exists")
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        self.assert_met()
        self.assertEqual(result["data"]["failed_stage"], "discover")

    def test_a_job_being_deleted_under_its_name_is_waited_out(self):
        uid = self.rig.env[kubernetes_target.FLEET_UID]
        name = objects.job_name("discovery", uid, "discover", "", 1, 0)
        deployment = self.deployment()
        gate = objects.GateJob(
            name=name,
            kind="discovery",
            command=["true"],
            deadline_seconds=60,
            keep="deploy/earlier/jobs/x",
            node="gpu-a",
        )
        job = kubernetes_target.stamp(objects.job(deployment.fleet(), gate), None)
        job["metadata"]["finalizers"] = ["example.com/hold"]
        self.rig.store.create(job)
        self.rig.store.delete(JOB, NAMESPACE, name, propagation_policy="Background")

        waits = []

        def release() -> None:
            waits.append(1)
            held = self.rig.store._objects[JOB].get((NAMESPACE, name))
            if held is not None and len(waits) == 3:
                self.rig.store.remove(JOB, NAMESPACE, name)

        self.rig.on_tick = release
        code, result = self.deploy("run", "--until", "discover")
        self.assertEqual(code, 0, result)
        self.assertGreaterEqual(len(waits), 3)
        earlier, made = [e for e in self.rig.created if e["name"] == name]
        self.assertEqual(earlier["command"][-1], "true")
        self.assertNotEqual(made["command"][-1], "true")

    def test_progress_is_each_wait_and_each_answer_and_no_unanswered_request(self):
        deployment = self.deployment()
        marks: list[str] = []
        deployment.progress = lambda: marks.append("progress")
        deployment.sleep = lambda seconds: marks.append("sleep")
        cluster = deployment.cluster()
        cluster.get(JOB, "absent")
        self.assertEqual(marks, ["progress"])
        self.rig.store.fail("get", JOB, code=403)
        with self.assertRaises(kubernetes_target.ClusterError):
            cluster.get(JOB, "absent")
        self.assertEqual(marks, ["progress"] * 2)
        self.rig.outage_until = self.rig.store.clock() + 3600
        with self.assertRaises(kubernetes_target.ClusterError):
            cluster.get(JOB, "absent")
        self.assertEqual(marks, ["progress"] * 2)
        deployment.pause(1.0)
        self.assertEqual(marks, ["progress"] * 3 + ["sleep"])


class FailFastTests(KubernetesTest):
    def assert_failed_fast(self, stage: str, cause: str, result: dict) -> None:
        self.assertEqual(result["data"]["failed_stage"], stage, result)
        self.assertIn(cause, result["errors"][0]["message"])

    def test_a_job_whose_container_configuration_cannot_be_built_fails_at_once(self):
        self.rig.outcomes["discovery"] = Wait("CreateContainerConfigError", 'secret "x" not found')
        start = self.rig.store.clock()
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        self.assert_failed_fast("discover", "CreateContainerConfigError", result)
        self.assertLess(self.rig.store.clock() - start, 60)
        self.rig.settle()
        [name] = re.findall(r"Job (discovery-[0-9a-f]+)", result["errors"][0]["message"])
        live = [job["metadata"]["name"] for job in self.rig.live_jobs()]
        self.assertNotIn(name, live)
        self.assertEqual(len(live), 3)

    def test_a_pinned_job_the_kubelet_refuses_fails_with_the_reason(self):
        self.rig.outcomes["discovery"] = Reject(
            "OutOfgpu.example.com/gpu", "Node didn't have enough resource"
        )
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        self.assert_failed_fast("discover", "refused the pod: OutOfgpu.example.com/gpu", result)

    def test_a_job_pod_the_node_evicts_is_replaced_and_the_stage_passes(self):
        self.rig.evictions["profile"] = Evict()
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertNotIn("profile", self.rig.evictions)
        self.assertEqual(self.record()["stages"]["profile"]["attempt"], 1)

    def test_a_job_that_fails_because_its_node_shut_down_is_run_again_at_the_next_pass(self):
        self.rig.outcomes["profile"] = Reject(
            "NodeShutdown", "Pod was rejected as the node is shutting down."
        )
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        entry = self.record()["stages"]["profile"]
        self.assertEqual(entry["status"], "interrupted")
        self.assertIn("the cluster ended pod", entry["failure"]["message"])
        self.assertIn("NodeShutdown", entry["failure"]["message"])
        del self.rig.outcomes["profile"]
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)

    def test_an_engine_pod_the_node_evicts_at_start_is_replaced_and_pinned(self):
        self.assertEqual(self.deploy("run", "--until", "install")[0], 0)
        self.rig.evictions["engine-2"] = Evict()
        code, result = self.deploy("run", "--until", "engine-start")
        self.assertEqual(code, 0, result)
        pod = self.rig.store.get(POD, NAMESPACE, "engine-2")
        self.assertEqual(pod["status"]["phase"], "Running")
        self.assertEqual(pod["spec"]["nodeName"], "gpu-b")

    def test_an_engine_pod_no_node_can_schedule_fails_its_start(self):
        node = self.rig.store.get(kubernetes_node_kind(), None, "gpu-b")
        self.assertEqual(self.deploy("run", "--until", "install")[0], 0)
        node["spec"] = {"unschedulable": True}
        self.rig.store.put(node)
        start = self.rig.store.clock()
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        self.assert_failed_fast("engine-start[engine-2]", "no node can schedule the pod", result)
        self.assertLess(self.rig.store.clock() - start, 60)

    def test_an_engine_container_whose_configuration_cannot_be_built_fails_its_start(self):
        self.rig.pod_outcomes["engine-1"] = Wait("CreateContainerConfigError", "no Secret")
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        self.assert_failed_fast("engine-start[engine-1]", "CreateContainerConfigError", result)

    def test_a_router_pod_no_node_can_schedule_fails_router_start(self):
        self.rig.pod_outcomes["router-0"] = Reject("OutOfcpu", "Node didn't have enough cpu")
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        self.assert_failed_fast("router-start", "refused the pod: OutOfcpu", result)


class CredentialTests(KubernetesTest):
    def test_no_object_log_or_run_file_holds_the_key(self):
        self.assertEqual(self.deploy("run")[0], 0)
        secret = SECRET.encode()
        for path in self.run.rglob("*"):
            if path.is_file():
                with self.subTest(path=str(path.relative_to(self.run))):
                    self.assertNotIn(secret, path.read_bytes())
        for kind in DERIVED:
            for obj in self.rig.store.live(kind, NAMESPACE):
                self.assertNotIn(SECRET, json.dumps(obj))
        for job in self.rig.jobs.values():
            for data in self.rig.files(job["entry"]).values():
                self.assertNotIn(secret, data, job["entry"]["name"])
            self.assertNotIn(SECRET, json.dumps(job["job"]))
        for logs in self.rig.store._logs.values():
            self.assertNotIn(SECRET, logs)

    def test_only_the_jobs_that_call_engines_hold_the_key(self):
        self.assertEqual(self.deploy("run")[0], 0)
        keyed = {
            entry["kind"]
            for job in self.rig.jobs.values()
            for entry in (job["entry"],)
            if "NARWHAL_ENGINE_KEY" in entry["env"]
        }
        self.assertEqual(
            keyed,
            {
                "key-check",
                "engine-check",
                "pod-evidence",
                "sidecar-verify",
                "finalize-fleet",
                "profile",
                "calibrate",
                "preflight",
            },
        )
        for job in self.rig.jobs.values():
            for item in job["entry"]["env"].values():
                self.assertNotIn("value", item if "valueFrom" in item else {})
        for entry in self.entries("prepare"):
            role = unpack(self.rig.inputs[entry["name"]])[".env"]
            self.assertIn(b"NARWHAL_KUBERNETES_API_KEY_SECRET=engine-key-v1/api-key", role)
            self.assertNotIn(b"NARWHAL_ENGINE_API_KEY", role)
            self.assertNotIn(b"NARWHAL_ENGINE_KEY", role)

    def test_every_job_mounts_only_the_state_directories_its_command_names(self):
        self.assertEqual(self.deploy("run")[0], 0)
        outside = set()
        for name, job in self.rig.jobs.items():
            spec = job["job"]["spec"]["template"]["spec"]
            [container] = spec["containers"]
            if job["entry"]["kind"] != "discovery" and not job["entry"]["kind"].startswith(
                "fabric"
            ):
                self.assertEqual(container["image"], NARWHAL_IMAGE, name)
            mounts = {
                m["mountPath"]: m for m in container["volumeMounts"] if m["name"] == "narwhal-state"
            }
            keep = mounts.pop("/narwhal-keep")["subPath"]
            work = keep.rpartition("/jobs/")[0]
            named = set(
                re.findall(r"/narwhal-state/[A-Za-z0-9._/-]+", " ".join(container["command"]))
            )
            with self.subTest(name, kind=job["entry"]["kind"]):
                for path, mount in mounts.items():
                    self.assertEqual(path, f"/narwhal-state/{mount['subPath']}")
                    self.assertRegex(mount["subPath"], r"^deploy/[^/]")
                    if not mount.get("readOnly") and mount["subPath"] != work:
                        outside.add(job["entry"]["kind"])
                for path in named:
                    self.assertTrue(
                        any(path == m or path.startswith(m + "/") for m in mounts), path
                    )
        self.assertEqual(outside, set())
        for kind in ("engine-check", "pod-evidence", "sidecar-verify"):
            for entry in self.entries(kind):
                [job] = [j for j in self.rig.jobs.values() if j["entry"] is entry]
                [container] = job["job"]["spec"]["template"]["spec"]["containers"]
                mounts = [m for m in container["volumeMounts"] if m["name"] == "narwhal-state"]
                self.assertEqual([m["mountPath"] for m in mounts], ["/narwhal-keep"], kind)
        [router] = [w for w in self.rig.workloads if w["metadata"]["name"] == "router"]
        spec = router["spec"]["template"]["spec"]
        self.assertEqual([v for v in spec["volumes"] if "persistentVolumeClaim" in v], [])
        [container] = spec["containers"]
        self.assertEqual([m for m in container["volumeMounts"] if m["name"] == "narwhal-state"], [])
        [files] = [m for m in container["volumeMounts"] if m["name"] == objects.ROUTER_FLEET_VOLUME]
        fleet = container["command"][container["command"].index("--fleet") + 1]
        self.assertEqual(files["mountPath"], fleet.rpartition("/")[0])
        self.assertIs(files["readOnly"], True)
        [packed] = [v for v in spec["volumes"] if v["name"] == objects.ROUTER_PACKED_VOLUME]
        held = [
            self.rig.store.get(CONFIG_MAP, NAMESPACE, source["configMap"]["name"])
            for source in packed["projected"]["sources"]
        ]
        limits = self.run / self.record()["stages"]["fleet-limits"]["directory"]
        self.assertEqual(
            unpacked(held),
            {name: (limits / name).read_bytes() for name in kubernetes_target.ROUTER_FILES},
        )
        self.assertEqual(container["image"], NARWHAL_IMAGE)

    def test_no_fleet_chooses_the_image_that_runs_narwhal_code(self):
        other = "registry.example/narwhal@sha256:" + "9" * 64
        fleet = copy.deepcopy(self.rig.fleet)
        fleet["spec"]["images"]["narwhal"] = other
        fleet["spec"]["engines"]["launch"] = [
            *fleet["spec"]["engines"].get("launch", []),
            {"name": kubernetes_target.SIDECAR_IMAGE_ENV, "value": other},
        ]
        with self.assertRaisesRegex(ValueError, kubernetes_target.SIDECAR_IMAGE_ENV):
            kubernetes_target.settings_env(fleet, self.rig.settings)
        del fleet["spec"]["engines"]["launch"][-1]
        env = kubernetes_target.settings_env(fleet, self.rig.settings)
        self.assertEqual(env[kubernetes_target.SIDECAR_IMAGE_ENV], NARWHAL_IMAGE)

    def test_a_weak_key_in_the_named_secret_is_refused_before_any_stage(self):
        self.rig.set_key("short-key")
        code, result = self.deploy("run")
        self.assertEqual(code, 2, result)
        message = json.dumps(result)
        self.assertIn(
            f"the key {SECRET_KEY} of the Secret {SECRET_NAME} holds fewer than 32 random bytes",
            message,
        )
        self.assertNotIn("short-key", message)
        self.assertEqual(self.rig.kinds, ["key-check"])
        self.rig.set_key("ab" * 32)
        self.assertEqual(self.deploy("run")[0], 0)

    def test_the_key_check_reports_a_weak_key_by_the_rule_plan_applies_on_ssh_hosts(self):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        (folder / "salt").write_text("00" * 32)
        script = kubernetes_target._KEY_HMAC.replace(
            "/tmp/narwhal-in/salt", str(folder / "salt")
        ).replace("/tmp/narwhal-key.json", str(folder / "key.json"))
        source = str(Path(narwhal.__file__).resolve().parents[1])
        for key, weak in (("ab" * 32, False), ("x" * 43, False), ("ab" * 31, True), ("", True)):
            with self.subTest(key=key):
                subprocess.run(
                    [sys.executable, "-c", script],
                    env={"PYTHONPATH": source, launch_kubernetes.API_KEY_ENV: key},
                    check=True,
                )
                reported = json.loads((folder / "key.json").read_text())
                self.assertIs(reported[kubernetes_target.ENGINE_KEY_WEAK], weak)
                self.assertNotIn(key or "-", json.dumps(reported))

    def test_an_environment_that_holds_the_key_is_refused(self):
        with patch.dict(os.environ, {"NARWHAL_ENGINE_KEY": SECRET}):
            code, result = self.deploy("plan")
        self.assertEqual(code, 2, result)
        self.assertTrue(
            any("holds the engine API key" in e["message"] for e in result["errors"]), result
        )

    def test_a_new_secret_reruns_the_engines_and_the_routers(self):
        self.assertEqual(self.deploy("run")[0], 0)
        self.rig.store.create(
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": "engine-key-v2", "namespace": NAMESPACE},
                "data": {"api-key": base64.b64encode(b"second-" + b"s" * 40).decode()},
            }
        )
        rotated = {"NARWHAL_KUBERNETES_API_KEY_SECRET": "engine-key-v2/api-key"}
        self.rig.secret = {"name": "engine-key-v2", "key": "api-key"}
        with patch.dict(os.environ, rotated):
            code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        ran = set(result["data"]["ran"])
        self.assertTrue({f"engine-prepare[{role}]" for role in ENGINES} <= ran)
        self.assertIn("router-start", ran)
        self.assertFalse({"access", "discover"} & ran)
        [router] = [obj for obj in self.derived() if obj["metadata"]["name"] == "router"]
        env = router["spec"]["template"]["spec"]["containers"][0]["env"]
        [key] = [item for item in env if item["name"] == "NARWHAL_ENGINE_KEY"]
        self.assertEqual(key["valueFrom"]["secretKeyRef"]["name"], "engine-key-v2")


class ControlTokenTests(KubernetesTest):
    def test_no_object_log_or_run_file_holds_the_token(self):
        self.assertEqual(self.deploy("run")[0], 0)
        token = CONTROL_SECRET.encode()
        for path in self.run.rglob("*"):
            if path.is_file():
                with self.subTest(path=str(path.relative_to(self.run))):
                    self.assertNotIn(token, path.read_bytes())
                    self.assertNotIn(hashlib.sha256(token).hexdigest().encode(), path.read_bytes())
        for kind in DERIVED:
            for obj in self.rig.store.live(kind, NAMESPACE):
                self.assertNotIn(CONTROL_SECRET, json.dumps(obj))
        for job in self.rig.jobs.values():
            for data in self.rig.files(job["entry"]).values():
                self.assertNotIn(token, data, job["entry"]["name"])
            self.assertNotIn(CONTROL_SECRET, json.dumps(job["job"]))
        for logs in self.rig.store._logs.values():
            self.assertNotIn(CONTROL_SECRET, logs)

    def test_the_routers_and_the_router_checks_read_the_token_from_its_secret(self):
        self.assertEqual(self.deploy("run")[0], 0)
        held = {
            job["entry"]["kind"]
            for job in self.rig.jobs.values()
            if ROUTER_TOKEN_ENV in job["entry"]["env"]
        }
        self.assertEqual(held, {"key-check", "router-check"})
        [router] = [obj for obj in self.derived() if obj["metadata"]["name"] == "router"]
        env = router["spec"]["template"]["spec"]["containers"][0]["env"]
        [token] = [item for item in env if item["name"] == ROUTER_TOKEN_ENV]
        self.assertEqual(token["valueFrom"]["secretKeyRef"], self.rig.control_secret)

    def test_a_token_edited_in_place_restarts_only_the_routers(self):
        self.assertEqual(self.deploy("run")[0], 0)
        kept = json.loads((self.run / kubernetes_target.CREDENTIAL_FILE).read_text())
        self.rig.set_key("d4" * 32, self.rig.control_secret)
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(set(result["data"]["ran"]), {"router-start"})
        now = json.loads((self.run / kubernetes_target.CREDENTIAL_FILE).read_text())
        self.assertEqual((now["salt"], now["hmac"]), (kept["salt"], kept["hmac"]))
        self.assertNotEqual(now["control_hmac"], kept["control_hmac"])
        self.assertEqual(self.deploy("run")[1]["data"]["ran"], [])

    def test_a_new_secret_restarts_only_the_routers(self):
        self.assertEqual(self.deploy("run")[0], 0)
        self.rig.store.create(
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": "router-token-v2", "namespace": NAMESPACE},
                "data": {"token": base64.b64encode(b"e5" * 32).decode()},
            }
        )
        self.rig.control_secret = {"name": "router-token-v2", "key": "token"}
        rotated = {fleet_resource.CONTROL_TOKEN_SECRET_ENV: "router-token-v2/token"}
        with patch.dict(os.environ, rotated):
            code, plan = self.deploy("plan")
            self.assertEqual(code, 0, plan)
            self.assertEqual(
                {row["stage"] for row in plan["data"]["stages"] if row["runs"]}, {"router-start"}
            )
            code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(set(result["data"]["ran"]), {"router-start"})
        [router] = [obj for obj in self.derived() if obj["metadata"]["name"] == "router"]
        env = router["spec"]["template"]["spec"]["containers"][0]["env"]
        [token] = [item for item in env if item["name"] == ROUTER_TOKEN_ENV]
        self.assertEqual(token["valueFrom"]["secretKeyRef"]["name"], "router-token-v2")

    def test_a_new_haproxy_image_restarts_only_the_routers(self):
        self.assertEqual(self.deploy("run")[0], 0)
        engines = {
            obj["metadata"]["name"]: obj["metadata"]["uid"]
            for obj in self.derived()
            if obj["kind"] == "StatefulSet" and obj["metadata"]["name"] != "router"
        }
        image = "registry.example/haproxy@sha256:" + "d" * 64
        with patch.dict(os.environ, {fleet_resource.HAPROXY_IMAGE_ENV: image}):
            code, plan = self.deploy("plan")
            self.assertEqual(code, 0, plan)
            self.assertEqual(
                {row["stage"] for row in plan["data"]["stages"] if row["runs"]}, {"router-start"}
            )
            code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(set(result["data"]["ran"]), {"router-start"})
        live = {obj["metadata"]["name"]: obj for obj in self.derived()}
        self.assertEqual({name: live[name]["metadata"]["uid"] for name in engines}, engines)
        images = {
            container["image"]
            for obj in live.values()
            if obj["kind"] == "Deployment"
            for container in obj["spec"]["template"]["spec"]["containers"]
        }
        self.assertIn(image, images)

    def test_a_fleet_without_the_token_secret_or_an_environment_holding_it_is_refused(self):
        for change, message in (
            ({fleet_resource.CONTROL_TOKEN_SECRET_ENV: ""}, "spec.controlTokenSecret"),
            ({ROUTER_TOKEN_ENV: CONTROL_SECRET}, "holds the router control token"),
        ):
            with self.subTest(message), patch.dict(os.environ, change):
                code, result = self.deploy("plan")
            self.assertEqual(code, 2, result)
            self.assertTrue(any(message in e["message"] for e in result["errors"]), result)


class TransportTests(unittest.TestCase):
    def env(self, nodes: tuple[str, ...], **values: str) -> dict[str, str]:
        found = {f"NARWHAL_NODE_{n}_KUBERNETES_NODE": node for n, node in enumerate(nodes, 1)}
        return {**found, **values}

    def problems(self, env: dict[str, str]) -> list[str]:
        env = kubernetes_target.target_env(env)
        return kubernetes_target.transport_problems(env, kubernetes_target.engine_nodes(env))

    def test_engines_on_one_node_take_ucx_tcp_and_need_no_rdma_resource(self):
        env = kubernetes_target.target_env(self.env(("gpu-a", "gpu-a")))
        self.assertNotIn("NARWHAL_TRANSFER_TRANSPORT", env)
        self.assertEqual(self.problems(self.env(("gpu-a", "gpu-a"))), [])

    def test_the_fleet_names_the_transport_or_discover_derives_it(self):
        several = self.env(("gpu-a", "gpu-b"))
        self.assertNotIn("NARWHAL_TRANSFER_TRANSPORT", kubernetes_target.target_env(several))
        self.assertEqual(self.problems(several), [])
        named = {**several, "NARWHAL_TRANSFER_TRANSPORT": "ucx_rdma"}
        self.assertEqual(
            self.problems(named),
            [f"set {kubernetes_target.RDMA_RESOURCE}; the ucx_rdma engine pods request its HCA"],
        )
        rdma = {kubernetes_target.RDMA_RESOURCE: "rdma.example.com/hca"}
        self.assertEqual(self.problems({**named, **rdma}), [])

    def test_every_engine_takes_one_transport_the_pods_can_run(self):
        mixed = self.env(
            ("gpu-a", "gpu-a"),
            NARWHAL_NODE_1_TRANSFER_TRANSPORT="ucx_rdma",
            NARWHAL_KUBERNETES_RDMA_RESOURCE="rdma.example.com/hca",
        )
        self.assertEqual(
            self.problems(mixed),
            [
                "give every engine one NARWHAL_TRANSFER_TRANSPORT: the engine pods share one "
                "pod template"
            ],
        )
        unknown = self.env(("gpu-a", "gpu-a"), NARWHAL_TRANSFER_TRANSPORT="ucx_ib")
        self.assertIn(
            "engine-1: NARWHAL_TRANSFER_TRANSPORT is ucx_ib, not ucx_rdma or ucx_tcp",
            self.problems(unknown),
        )

    def test_a_ucx_tcp_fabric_sample_opens_no_rdma_device(self):
        target = objects.Fleet(
            owner=objects.Owner("fleet", "0" * 8, "ns"),
            narwhal_image="registry.example/narwhal@sha256:" + "a" * 64,
            state_claim="narwhal-state",
            fabric_image="registry.example/perftest@sha256:" + "c" * 64,
        )
        sample = objects.GateJob(
            name="fabric-client-1",
            kind="fabric-client",
            command=["true"],
            deadline_seconds=60,
            keep="deploy/run/jobs/fabric-client",
            node="node-a",
            host_network=True,
            tcp=True,
        )
        container = objects.job(target, sample)["spec"]["template"]["spec"]["containers"][0]
        self.assertNotIn("resources", container)
        self.assertEqual(container["securityContext"]["capabilities"], {"drop": ["ALL"]})
        with self.assertRaisesRegex(ValueError, "only a fabric sample runs over TCP"):
            objects.GateJob(
                name="preflight-1",
                kind="preflight",
                command=["true"],
                deadline_seconds=60,
                keep="deploy/run/jobs/preflight",
                tcp=True,
            )


class InputTests(KubernetesTest):
    def test_each_input_edit_reruns_the_stages_its_fact_names(self):
        self.assertEqual(self.deploy("run")[0], 0)
        with patch.dict(os.environ, {"NARWHAL_TTFT_S": "5"}):
            code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(set(result["data"]["ran"]), {"fleet-limits", "preflight", "router-start"})
        self.assertEqual(
            [rerun.stage for rerun in KUBERNETES_GRAPH.reruns("slo")],
            ["fleet-limits", "preflight", "router-start"],
        )

    def test_each_variable_takes_the_fact_the_fleet_gives_it(self):
        found = k8s_inputs.inputs(self.rig.env)
        self.assertEqual(
            set(found), {n for n, f in KUBERNETES_GRAPH.facts.items() if f.kind == "input"}
        )
        for name, value in self.rig.env.items():
            fact = k8s_inputs.fact_of(name)
            if fact is None or name == kubernetes_target.FLEET_UID:
                continue
            with self.subTest(name):
                changed = k8s_inputs.inputs({**self.rig.env, name: value})
                self.assertEqual(changed[fact].digest, found[fact].digest)
                moved = {
                    other
                    for other, digest in k8s_inputs.inputs(
                        {**self.rig.env, name: edit(name, value)}, policy=WIDE
                    ).items()
                    if digest.digest != found[other].digest
                }
                self.assertEqual(moved, {fact})
        self.assertEqual(k8s_inputs.fact_of("NARWHAL_KUBERNETES_API_KEY_SECRET"), "credential")
        self.assertEqual(
            k8s_inputs.fact_of(fleet_resource.CONTROL_TOKEN_SECRET_ENV),
            "control_credential",
        )
        self.assertEqual(k8s_inputs.fact_of("NARWHAL_KUBERNETES_FLEET_UID"), "cluster")
        self.assertEqual(k8s_inputs.fact_of("NARWHAL_KUBECTL"), "cluster")
        self.assertEqual(k8s_inputs.fact_of("NARWHAL_KUBERNETES_ROUTERS"), "router")
        self.assertEqual(k8s_inputs.fact_of("NARWHAL_ROUTER_URL"), "router")
        self.assertEqual(k8s_inputs.fact_of("NARWHAL_RDMA_GID_INDEX"), "fabric_test")
        self.assertIsNone(k8s_inputs.fact_of("NARWHAL_STAGE_PROFILE_TIMEOUT_SECONDS"))

    def test_the_admins_volume_policy_refuses_a_model_volume_it_does_not_allow(self):
        host = {
            **self.rig.env,
            "NARWHAL_KUBERNETES_MODEL_VOLUME": json.dumps(
                {"hostPath": {"path": "/srv/models", "type": "Directory"}}
            ),
        }
        with self.assertRaises(kubernetes_target.InputError) as raised:
            k8s_inputs.inputs(host)
        self.assertTrue(any("modelVolumeSources" in p for p in raised.exception.problems))
        allowed = VolumePolicy(sources=("hostPath",), host_path_prefixes=("/srv/models",))
        k8s_inputs.inputs(host, policy=allowed)
        with self.assertRaises(kubernetes_target.InputError):
            k8s_inputs.inputs(
                {**host, "NARWHAL_KUBERNETES_MODEL_VOLUME": '{"hostPath": {"path": "/etc"}}'},
                policy=allowed,
            )


WIDE = VolumePolicy(sources=("persistentVolumeClaim", "hostPath"), host_path_prefixes=("/srv",))


def edit(name: str, value: str) -> str:
    if value.startswith("{"):
        if name == "NARWHAL_KUBERNETES_MODEL_VOLUME":
            return json.dumps({"hostPath": {"path": "/srv/models", "type": "Directory"}})
        return json.dumps({**json.loads(value), "edited": True})
    if "@sha256:" in value:
        return value.rsplit(":", 1)[0] + ":" + "9" * 64
    if re.fullmatch(r"[0-9a-f]{64}", value):
        return "9" * 64
    if name.endswith("TRANSFER_TRANSPORT"):
        return "ucx_rdma" if value == "ucx_tcp" else "ucx_tcp"
    if name in (kubernetes_target.RUN_AS_USER, kubernetes_target.RUN_AS_GROUP):
        return str(int(value) + 1000)
    if re.fullmatch(r"[0-9]+-[0-9]+", value):
        low, high = value.split("-")
        return f"{low}-{int(high) + 1}"
    if re.fullmatch(r"[0-9]+(,[0-9]+)*", value):
        *rest, last = value.split(",")
        return ",".join([*rest, str(int(last) + 1)])
    if value.replace(".", "", 1).isdigit():
        return str(float(value) + 1)
    if "/" in value and name.endswith("_SECRET"):
        return "other-secret/other-key"
    return value + "x" if not value.startswith("http") else value.replace(":8", ":9")


OWN_PORTS = {
    "engine": 8101,
    "attestation": 8201,
    "sideChannel": 5601,
    "ucxTcpPortRange": "20100-20199",
}


class ColocatedTests(KubernetesTest):
    def setUp(self):
        super().setUp()
        self.node = NODES["engine-1"]
        self.colocate(OWN_PORTS)

    def colocate(self, ports: dict | None) -> None:
        fleet = copy.deepcopy(self.rig.fleet)
        nodes = fleet["spec"]["engines"]["nodes"]
        nodes[1]["node"] = self.node
        nodes[1].pop("ports", None)
        if ports is not None:
            nodes[1]["ports"] = ports
        fleet["spec"]["engines"]["launch"] = [
            {"name": f"NARWHAL_NODE_{n}_GPU_IDS", "value": str(n - 1)} for n in (1, 2)
        ]
        self.rig.fleet = self.rig.store.put(fleet)
        self.rig.env = kubernetes_target.settings_env(self.rig.fleet, self.rig.settings)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, self.rig.env, clear=True))

    def test_two_engines_on_one_node_build_without_a_port_or_gpu_conflict(self):
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(
            set(result["data"]["ran"]),
            {key for key in every_stage() if not key.startswith("fabric-edge[")},
        )
        [discovery] = self.entries("discovery")
        self.assertEqual(discovery["node"], self.node)
        self.assertEqual(discovery["resources"], {"gpu.example.com/gpu": "2"})
        probes = self.entries("fabric-probe")
        self.assertEqual([entry["node"] for entry in probes], [self.node] * 2)
        record = self.record()
        for role in ENGINES:
            inspected = self.run / record["stages"]["discover"]["directory"] / "inspection"
            self.assertTrue((inspected / role / "observed.json").is_file(), role)
        for role in ENGINES:
            self.assertEqual(self.rig.pods[role]["spec"]["nodeName"], self.node)
        urls = {self.rig.env[f"NARWHAL_NODE_{n}_URL"] for n in (1, 2)}
        sidecars = {self.rig.env[f"NARWHAL_NODE_{n}_ATTESTATION_URL"] for n in (1, 2)}
        self.assertEqual(len(urls | sidecars), 4)
        for workload in self.rig.workloads:
            with self.subTest(f"{workload['kind']} {workload['metadata']['name']}"):
                self.assertEqual(policy_refusals(workload), [])

    def test_engines_that_share_a_node_and_a_port_are_refused_before_any_job(self):
        self.colocate({"engine": 8101, "attestation": 8201, "sideChannel": 5601})
        code, result = self.deploy("run")
        self.assertEqual(code, 2, result)
        [error] = result["errors"]
        self.assertIn(
            f"engine-2 and engine-1 run on node {self.node}, and engine-2's UCX TCP port range "
            "overlaps engine-1's UCX TCP port range",
            error["message"],
        )
        self.assertEqual(self.rig.jobs, {})
        for ports, overlap in (
            (None, "engine-2's engine port overlaps engine-1's engine port"),
            ({**OWN_PORTS, "sideChannel": 8100}, "side channel port overlaps engine-1's engine"),
            ({**OWN_PORTS, "ucxTcpPortRange": "20050-20149"}, "UCX TCP port range overlaps"),
        ):
            with self.subTest(ports=ports):
                self.colocate(ports)
                with self.assertRaisesRegex(kubernetes_target.InputError, overlap):
                    k8s_inputs.inputs(self.rig.env)

    def test_a_port_in_the_engines_own_ucx_port_range_is_refused(self):
        for ports, what in (
            ({**OWN_PORTS, "ucxTcpPortRange": "8000-8200"}, "engine port 8101"),
            ({**OWN_PORTS, "sideChannel": 20150}, "side channel port 20150"),
            ({"ucxTcpPortRange": "8000-8099"}, "engine port 8000"),
        ):
            with self.subTest(ports=ports):
                self.colocate(ports)
                fleet = copy.deepcopy(self.rig.fleet)
                fleet["spec"]["engines"]["nodes"][1]["node"] = NODES["engine-2"]
                if "engine" not in ports:
                    fleet["spec"]["engines"]["ports"]["engine"] = 8000
                env = kubernetes_target.settings_env(fleet, self.rig.settings)
                with self.assertRaisesRegex(
                    kubernetes_target.InputError,
                    f"engine-2: its {what} lies in its UCX TCP port range",
                ):
                    k8s_inputs.inputs(env)

    def test_a_port_the_fabric_jobs_listen_on_is_refused(self):
        self.colocate({**OWN_PORTS, "engine": 5201})
        with self.assertRaisesRegex(
            kubernetes_target.InputError, "engine port holds NARWHAL_FABRIC_TEST_PORT 5201"
        ):
            k8s_inputs.inputs(self.rig.env)


class DerivedTopologyTests(KubernetesTest):
    def without_nodes(self, launch: list[dict] | None = None, **engines: object) -> None:
        fleet = copy.deepcopy(self.rig.fleet)
        fleet["spec"]["engines"].pop("nodes")
        fleet["spec"]["engines"].pop("ports", None)
        fleet["spec"]["engines"]["fabricInterface"] = "fabric0"
        fleet["spec"]["engines"].update(engines)
        if launch is not None:
            fleet["spec"]["engines"]["launch"] = launch
        self.rig.fleet = self.rig.store.put(fleet)
        self.rig.env = kubernetes_target.settings_env(self.rig.fleet, self.rig.settings)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, self.rig.env, clear=True))

    def topology(self) -> dict:
        return self.record()["stages"]["discover"]["products"]["topology"]

    def test_three_gpu_nodes_run_one_engine_each_with_every_gpu(self):
        self.without_nodes()
        code, result = self.deploy("run", "--until", "discover")
        self.assertEqual(code, 0, result)
        engines = self.topology()["engines"]
        self.assertEqual([e["machine"] for e in engines], ["gpu-a", "gpu-b", "gpu-c"])
        self.assertEqual([e["gpu_ids"] for e in engines], ["0,1"] * 3)
        self.assertEqual([e["engine_port"] for e in engines], ["8001", "8002", "8003"])
        derived = self.topology()["derived"]
        self.assertIn("NARWHAL_NODE_3_KUBERNETES_NODE", derived)
        self.assertIn("NARWHAL_NODE_3_URL", derived)
        self.assertNotIn("NARWHAL_TRANSFER_TRANSPORT", derived)
        self.assertNotIn("NARWHAL_NODE_1_FABRIC_INTERFACE", derived)
        self.assertEqual(self.deployment().engines(), ["engine-1", "engine-2", "engine-3"])
        self.assertEqual(self.deployment().node("engine-3"), "gpu-c")
        [probe, *_] = self.entries("fabric-probe")
        self.assertIn("narwhal-hca-port", probe["command"][-1])

    def test_the_derived_engines_give_the_sidecar_targets_and_the_plans_nodes(self):
        self.without_nodes()
        code, result = self.deploy("run", "--until", "discover")
        self.assertEqual(code, 0, result)
        deployment = self.deployment()
        self.assertEqual(
            kubernetes_target.recorded_engine_nodes(deployment.directory),
            {"engine-1": "gpu-a", "engine-2": "gpu-b", "engine-3": "gpu-c"},
        )
        recorded = kubernetes_target.recorded_topology(deployment.directory)
        self.assertEqual(recorded["NARWHAL_NODE_3_GPU_IDS"], "0,1")
        addresses = [
            f"engine-{n}.{fleet_resource.ENGINE_SERVICE}.{NAMESPACE}.svc:{9000 + n}"
            for n in (1, 2, 3)
        ]
        self.assertEqual(deployment.publish_sidecar_targets(), addresses)
        live = self.rig.store.get(CONFIG_MAP, NAMESPACE, objects.SIDECAR_TARGETS)
        self.assertEqual(
            json.loads(live["data"][objects.SIDECAR_TARGETS_KEY]), [{"targets": addresses}]
        )
        self.assertEqual(kubernetes_target.recorded_engine_nodes(self.root / "none"), {})
        self.assertEqual(kubernetes_target.recorded_topology(self.root / "none"), {})

    def test_one_gpu_node_runs_two_engines_each_with_half_its_gpus(self):
        for name in ("gpu-b", "gpu-c"):
            cordoned = copy.deepcopy(self.rig.store.get(cluster_kinds.NODE, None, name))
            cordoned["spec"] = {"unschedulable": True}
            self.rig.store.put(cordoned)
        self.without_nodes()
        code, result = self.deploy("run", "--until", "discover")
        self.assertEqual(code, 0, result)
        engines = self.topology()["engines"]
        self.assertEqual(
            [(e["machine"], e["gpu_ids"]) for e in engines], [("gpu-a", "0"), ("gpu-a", "1")]
        )
        self.assertEqual([e["engine_port"] for e in engines], ["8001", "8002"])

    def test_named_nodes_place_the_engines(self):
        code, result = self.deploy("run", "--until", "discover")
        self.assertEqual(code, 0, result)
        engines = self.topology()["engines"]
        self.assertEqual([e["machine"] for e in engines], list(NODES.values()))
        self.assertNotIn("NARWHAL_NODE_1_KUBERNETES_NODE", self.topology()["derived"])

    def label(self, name: str, **labels: str) -> None:
        found = copy.deepcopy(self.rig.store.get(cluster_kinds.NODE, None, name))
        found["metadata"].setdefault("labels", {}).update(labels)
        self.rig.store.put(found)

    def test_a_node_count_takes_the_first_gpu_nodes_by_name(self):
        self.without_nodes(nodeCount=2)
        code, result = self.deploy("run", "--until", "discover")
        self.assertEqual(code, 0, result)
        engines = self.topology()["engines"]
        self.assertEqual([e["machine"] for e in engines], ["gpu-a", "gpu-b"] * 2)
        inventory = json.loads(self.record_file("access", "access.json"))["inventory"]
        self.assertEqual([entry["node"] for entry in inventory], ["gpu-a", "gpu-b"])

    def test_one_node_runs_two_engines(self):
        self.without_nodes(nodeCount=1)
        code, result = self.deploy("run", "--until", "discover")
        self.assertEqual(code, 0, result)
        engines = self.topology()["engines"]
        self.assertEqual(
            [(e["machine"], e["gpu_ids"]) for e in engines], [("gpu-a", "0"), ("gpu-a", "1")]
        )

    def test_a_node_that_left_the_cluster_is_left_out_once_discover_runs_again(self):
        self.without_nodes()
        code, result = self.deploy("run", "--until", "discover")
        self.assertEqual(code, 0, result)
        self.rig.store.remove(cluster_kinds.NODE, None, "gpu-c")
        jobs = len(self.rig.jobs)
        with patch.object(kubernetes_target.provenance, "source_digest", return_value="9" * 64):
            code, result = self.deploy("run", "--until", "discover")
            self.assertNotEqual(code, 0, result)
            message = json.dumps(result)
            self.assertIn("discover cannot run: node gpu-c is gone from the cluster", message)
            self.assertIn("takes the Ready GPU nodes the cluster has now", message)
            self.assertEqual(len(self.rig.jobs), jobs)
            self.assertEqual(self.record()["stages"]["discover"]["status"], "interrupted")
            stale = json.loads((self.run / kubernetes_target.STALE_INVENTORY_FILE).read_text())
            self.assertEqual(stale, {"access": "stages/access/attempt-1", "gone": ["gpu-c"]})
            code, result = self.deploy("run", "--until", "discover")
            self.assertEqual(code, 0, result)
            self.assertEqual(self.record()["stages"]["access"]["attempt"], 2)
            inventory = json.loads(self.record_file("access", "access.json"))["inventory"]
            self.assertEqual([entry["node"] for entry in inventory], ["gpu-a", "gpu-b"])
            self.assertEqual(
                sorted({e["machine"] for e in self.topology()["engines"]}), ["gpu-a", "gpu-b"]
            )
            code, result = self.deploy("run", "--until", "discover")
            self.assertEqual(code, 0, result)
            self.assertEqual(result["data"]["ran"], [])
            self.assertEqual(self.record()["stages"]["access"]["attempt"], 2)

    def test_an_engine_whose_node_is_deleted_is_laid_out_again_on_the_nodes_left(self):
        self.without_nodes()
        code, result = self.deploy("run", "--until", "engine-start")
        self.assertEqual(code, 0, result)
        self.rig.store.remove(cluster_kinds.NODE, None, "gpu-c")
        self.rig.store.remove(POD, NAMESPACE, "engine-3")
        self.rig.settle()
        code, result = self.deploy("run", "--until", "engine-start")
        self.assertEqual(code, 4, result)
        self.assertIn(
            "takes the Ready GPU nodes the cluster has now",
            self.record()["stages"]["engine-start[engine-3]"]["failure"]["message"],
        )
        code, result = self.deploy("run", "--until", "engine-start")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.record()["stages"]["access"]["attempt"], 2)
        machines = sorted({e["machine"] for e in self.topology()["engines"]})
        self.assertEqual(machines, ["gpu-a", "gpu-b"])

    def taint(self, name: str, **taint: str) -> None:
        found = copy.deepcopy(self.rig.store.get(cluster_kinds.NODE, None, name))
        found.setdefault("spec", {})["taints"] = [taint]
        self.rig.store.put(found)

    def test_a_tainted_gpu_node_runs_no_engine_of_a_fleet_that_names_no_nodes(self):
        self.taint("gpu-c", key="dedicated", value="training", effect="NoSchedule")
        self.without_nodes()
        code, result = self.deploy("run", "--until", "discover")
        self.assertEqual(code, 0, result)
        inventory = json.loads(self.record_file("access", "access.json"))["inventory"]
        self.assertEqual([entry["node"] for entry in inventory], ["gpu-a", "gpu-b"])
        self.assertEqual(
            sorted({job["entry"].get("node") for job in self.rig.jobs.values()} - {None}),
            ["gpu-a", "gpu-b"],
        )

    def test_a_gpu_node_with_a_taint_the_fleet_tolerates_runs_engines(self):
        self.taint("gpu-c", key="dedicated", value="training", effect="NoSchedule")
        tolerations = [
            {"key": "dedicated", "operator": "Equal", "value": "training", "effect": "NoSchedule"}
        ]
        self.without_nodes(tolerations=tolerations)
        code, result = self.deploy("run", "--until", "engine-start")
        self.assertEqual(code, 0, result)
        inventory = json.loads(self.record_file("access", "access.json"))["inventory"]
        self.assertEqual([entry["node"] for entry in inventory], ["gpu-a", "gpu-b", "gpu-c"])
        pinned = [job["job"] for job in self.rig.jobs.values() if job["entry"].get("node")]
        self.assertIn("gpu-c", {job["entry"].get("node") for job in self.rig.jobs.values()})
        for job in pinned:
            self.assertEqual(job["spec"]["template"]["spec"]["tolerations"], tolerations)
        engines = self.rig.store.get(STATEFUL_SET, NAMESPACE, "engine")
        self.assertEqual(engines["spec"]["template"]["spec"]["tolerations"], tolerations)

    def test_a_named_node_with_a_taint_the_fleet_tolerates_passes_access(self):
        self.taint("gpu-b", key="dedicated", value="training", effect="NoSchedule")
        tolerated = copy.deepcopy(self.rig.fleet)
        tolerated["spec"]["engines"]["tolerations"] = [{"key": "dedicated", "operator": "Exists"}]
        self.rig.fleet = self.rig.store.put(tolerated)
        self.rig.env = kubernetes_target.settings_env(self.rig.fleet, self.rig.settings)
        with patch.dict(os.environ, self.rig.env, clear=True):
            code, result = self.deploy("run", "--until", "access")
        self.assertEqual(code, 0, result)

    def test_gpus_per_engine_runs_as_many_engines_as_each_nodes_gpus_hold(self):
        self.without_nodes(gpusPerEngine=1)
        code, result = self.deploy("run", "--until", "discover")
        self.assertEqual(code, 0, result)
        engines = self.topology()["engines"]
        self.assertEqual(
            [(e["machine"], e["gpu_ids"]) for e in engines],
            [(node, gpu) for gpu in ("0", "1") for node in ("gpu-a", "gpu-b", "gpu-c")],
        )

    def test_engines_without_nodes_that_share_ports_fail_discover_naming_engines_ports(self):
        self.without_nodes(gpusPerEngine=1, ports={"engine": 8000})
        code, result = self.deploy("run", "--until", "discover")
        self.assertNotEqual(code, 0, result)
        message = json.dumps(result)
        self.assertIn(
            "engine-4's engine port overlaps engine-1's engine port; leave engines.ports out of "
            "the fleet, and each engine takes its own ports",
            message,
        )
        self.assertNotIn("engines.nodes[]", message)

    def test_gpus_per_engine_sets_the_gpus_of_each_named_engine(self):
        fleet = copy.deepcopy(self.rig.fleet)
        fleet["spec"]["engines"]["gpusPerEngine"] = 1
        self.rig.fleet = self.rig.store.put(fleet)
        self.rig.env = kubernetes_target.settings_env(self.rig.fleet, self.rig.settings)
        with patch.dict(os.environ, self.rig.env, clear=True):
            code, result = self.deploy("run", "--until", "engine-start")
        self.assertEqual(code, 0, result)
        self.assertEqual({e["gpu_ids"] for e in self.topology()["engines"]}, {"0"})
        engines = self.rig.store.get(STATEFUL_SET, NAMESPACE, "engine")
        limits = [
            container["resources"]["limits"][GPU]
            for container in engines["spec"]["template"]["spec"]["containers"]
            if GPU in (container.get("resources") or {}).get("limits", {})
        ]
        self.assertEqual(limits, ["1"])

    def test_gpus_per_engine_that_does_not_divide_a_nodes_gpus_fails_discover(self):
        self.without_nodes(gpusPerEngine=3)
        code, result = self.deploy("run", "--until", "discover")
        self.assertNotEqual(code, 0, result)
        self.assertIn("spec.engines.gpusPerEngine 3: node gpu-a has 2 GPUs", json.dumps(result))

    def test_a_named_node_with_a_taint_fails_access_and_names_it(self):
        self.taint("gpu-b", key="dedicated", value="training", effect="NoSchedule")
        code, result = self.deploy("run", "--until", "discover")
        self.assertEqual(code, 1, result)
        self.assertEqual(self.record()["stages"]["access"]["status"], "failed")
        self.assertIn(
            "node gpu-b of engine-2 carries the taint dedicated=training:NoSchedule, which the "
            "engine pods do not tolerate: remove the taint, or place engine-2 on another node",
            result["errors"][0]["message"],
        )
        self.assertEqual(self.entries("discovery"), [])

    def test_a_condition_taint_on_a_named_node_is_left_to_the_stages_that_wait_for_it(self):
        self.taint("gpu-b", key="node.kubernetes.io/unreachable", effect="NoSchedule")
        code, result = self.deploy("run", "--until", "access")
        self.assertEqual(code, 0, result)

    def test_a_node_selector_takes_the_gpu_nodes_with_its_labels(self):
        for name in ("gpu-b", "gpu-c", "cpu-a"):
            self.label(name, pool="serving")
        self.without_nodes(nodeSelector={"pool": "serving"})
        code, result = self.deploy("run", "--until", "discover")
        self.assertEqual(code, 0, result)
        self.assertEqual(
            sorted({e["machine"] for e in self.topology()["engines"]}), ["gpu-b", "gpu-c"]
        )

    def test_a_node_count_beyond_the_matching_nodes_fails_access(self):
        self.label("gpu-c", pool="serving")
        self.without_nodes(nodeCount=2, nodeSelector={"pool": "serving"})
        code, result = self.deploy("run", "--until", "discover")
        self.assertNotEqual(code, 0)
        self.assertIn(
            "spec.engines.nodeCount is 2, but the cluster has only 1 Ready, schedulable node "
            f"that offers {GPU} and matches spec.engines.nodeSelector: gpu-c",
            json.dumps(result),
        )

    def without_gpu_resource(self) -> None:
        self.without_nodes()
        fleet = copy.deepcopy(self.rig.fleet)
        fleet["spec"]["engines"]["resources"].pop("gpu")
        self.rig.fleet = self.rig.store.put(fleet)
        self.rig.env = kubernetes_target.settings_env(self.rig.fleet, self.rig.settings)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, self.rig.env, clear=True))

    def test_a_fleet_without_a_gpu_resource_takes_the_one_the_nodes_offer(self):
        self.without_gpu_resource()
        code, result = self.deploy("run", "--until", "discover")
        self.assertEqual(code, 0, result)
        access = json.loads(self.record_file("access", "access.json"))
        self.assertEqual(access["gpu_resource"], GPU)
        derived = self.record_file("discover", f"config/{kubernetes_target.TOPOLOGY_ENV}")
        self.assertIn(f"{kubernetes_target.GPU_RESOURCE}={GPU}", derived)

    def test_the_engines_request_the_gpu_resource_access_found(self):
        self.without_gpu_resource()
        code, result = self.deploy("run", "--until", "install")
        self.assertEqual(code, 0, result)
        for entry in self.entries("prepare"):
            role = unpack(self.rig.inputs[entry["name"]])[".env"]
            self.assertIn(f"export {kubernetes_target.GPU_RESOURCE}={GPU}\n".encode(), role)

    def test_nodes_that_offer_two_gpu_resources_need_the_fleet_to_name_one(self):
        found = copy.deepcopy(self.rig.store.get(cluster_kinds.NODE, None, "gpu-c"))
        allocatable = found["status"]["allocatable"]
        allocatable["accelerator.example.com/gpu"] = allocatable.pop(GPU)
        self.rig.store.put(found)
        self.without_gpu_resource()
        code, result = self.deploy("run", "--until", "discover")
        self.assertNotEqual(code, 0)
        self.assertIn(
            f"the nodes offer the GPU resources accelerator.example.com/gpu, {GPU}; set "
            "spec.engines.resources.gpu",
            json.dumps(result),
        )

    def test_a_node_selector_no_gpu_node_matches_fails_access(self):
        self.without_nodes(nodeSelector={"pool": "none"})
        code, result = self.deploy("run", "--until", "discover")
        self.assertNotEqual(code, 0)
        self.assertIn(
            "the cluster has no Ready, schedulable node with a GPU resource that matches "
            "spec.engines.nodeSelector",
            json.dumps(result),
        )

    def record_file(self, stage: str, name: str) -> str:
        entry = self.record()["stages"][stage]
        return (self.run / entry["directory"] / name).read_text()

    def trees(self, by_node: dict[str, str]) -> None:
        outputs = self.rig.outputs

        def found(entry):
            files = outputs(entry)
            if entry["kind"] == "discovery" and entry.get("node") in by_node:
                checkpoint = json.loads(files["checkpoint.json"])
                checkpoint["model_tree_sha256"] = by_node[entry["node"]]
                files["checkpoint.json"] = json.dumps(checkpoint).encode()
            return files

        patched = patch.object(self.rig, "outputs", found)
        patched.start()
        self.addCleanup(patched.stop)

    def test_the_first_discover_pins_the_tree_a_fleet_leaves_out(self):
        self.without_nodes(nodeCount=2)
        fleet = copy.deepcopy(self.rig.fleet)
        fleet["spec"]["engines"]["model"].pop("treeSha256")
        self.rig.fleet = self.rig.store.put(fleet)
        self.rig.env = kubernetes_target.settings_env(self.rig.fleet, self.rig.settings)
        self.assertNotIn("NARWHAL_MODEL_TREE_SHA256", self.rig.env)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, self.rig.env, clear=True))
        code, result = self.deploy("run", "--until", "discover")
        self.assertEqual(code, 0, result)
        pin = json.loads((self.run / kubernetes_target.TREE_PIN_FILE).read_text())
        self.assertEqual(pin["tree_sha256"], TREE)
        derived = self.topology()["derived"]
        for n in range(1, 5):
            self.assertEqual(derived[f"NARWHAL_NODE_{n}_MODEL_TREE_SHA256"], TREE)
        self.assertEqual(self.deployment().pinned_tree(), TREE)
        self.trees({"gpu-b": "1" * 64})
        with patch.object(kubernetes_target.provenance, "source_digest", return_value="9" * 64):
            code, result = self.deploy("run", "--until", "discover")
        self.assertNotEqual(code, 0)
        self.assertIn(
            f"checkpoint tree digest {'1' * 64} differs from {TREE}, the tree the first "
            "discover pinned",
            json.dumps(result),
        )

    def test_discover_announces_each_skipped_same_host_hca_check(self):
        skipped = ["engine-1 on gpu-a: same-host HCA check skipped"]
        said: list[str] = []
        deployment = kubernetes_target.KubernetesDeployment(self.run, self.rig.env)
        deployment.announce = said.append
        with (
            patch.object(kubernetes_target.discovery, "check_hca_counters", return_value=skipped),
            patch.object(
                kubernetes_target.discovery, "build_records", side_effect=RuntimeError("stop")
            ),
            self.assertRaisesRegex(RuntimeError, "stop"),
        ):
            WRITE_RECORDS(deployment, SimpleNamespace(directory=self.root), {})
        self.assertEqual(said, ["discover: " + skipped[0]])

    def test_discover_pins_no_tree_the_nodes_disagree_on(self):
        self.without_nodes(nodeCount=2)
        fleet = copy.deepcopy(self.rig.fleet)
        fleet["spec"]["engines"]["model"].pop("treeSha256")
        self.rig.fleet = self.rig.store.put(fleet)
        self.rig.env = kubernetes_target.settings_env(self.rig.fleet, self.rig.settings)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, self.rig.env, clear=True))
        self.trees({"gpu-b": "1" * 64})
        code, result = self.deploy("run", "--until", "discover")
        self.assertNotEqual(code, 0)
        self.assertIn("the engine nodes hold different checkpoint trees", json.dumps(result))
        self.assertFalse((self.run / kubernetes_target.TREE_PIN_FILE).exists())

    def test_a_discover_that_fails_after_inspecting_the_tree_pins_none(self):
        self.without_nodes(nodeCount=2)
        fleet = copy.deepcopy(self.rig.fleet)
        fleet["spec"]["engines"]["model"].pop("treeSha256")
        self.rig.fleet = self.rig.store.put(fleet)
        self.rig.env = kubernetes_target.settings_env(self.rig.fleet, self.rig.settings)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, self.rig.env, clear=True))
        self.rig.listening["gpu-b"] = tuple(range(8000, 8010))
        code, result = self.deploy("run", "--until", "discover")
        self.assertNotEqual(code, 0)
        self.assertIn("already in use on node gpu-b", json.dumps(result))
        self.assertFalse((self.run / kubernetes_target.TREE_PIN_FILE).exists())
        self.rig.listening.clear()
        self.trees({"gpu-a": "1" * 64, "gpu-b": "1" * 64})
        code, result = self.deploy("run", "--until", "discover")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.deployment().pinned_tree(), "1" * 64)


class StageTimeoutTests(KubernetesTest):
    def limit(self, **stages: int) -> None:
        fleet = copy.deepcopy(self.rig.fleet)
        fleet["spec"]["timeouts"] = {"stages": stages}
        self.rig.fleet = self.rig.store.put(fleet)
        self.rig.env = kubernetes_target.settings_env(self.rig.fleet, self.rig.settings)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, self.rig.env, clear=True))

    def test_a_stage_past_its_limit_ends_as_a_timeout(self):
        self.limit(profile=30)
        self.rig.hold = {"profile"}
        start = self.rig.store.clock()
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        self.assertEqual(result["errors"][0]["code"], "stage_timeout")
        self.assertEqual(self.record()["stages"]["profile"]["status"], "timeout")
        self.assertIn("profile exhausted 30s", result["errors"][0]["message"])
        self.assertLess(self.rig.store.clock() - start, kubernetes_target.JOB_SECONDS["profile"])
        [profile] = self.entries("profile")
        self.assertEqual(profile["deadlineSeconds"], 30)

    def test_a_limit_above_a_jobs_own_lets_the_job_run_that_long(self):
        self.limit(profile=18000)
        self.assertEqual(self.deploy("run")[0], 0)
        [profile] = self.entries("profile")
        self.assertEqual(profile["deadlineSeconds"], 18000)
        [preflight] = self.entries("preflight")
        self.assertEqual(preflight["deadlineSeconds"], kubernetes_target.JOB_SECONDS["preflight"])

    def test_an_engine_start_past_its_limit_ends_as_a_timeout(self):
        self.limit(**{"engine-start": 60})
        self.rig.pod_outcomes["engine-1"] = Run(ready=False)
        start = self.rig.store.clock()
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        self.assertEqual(self.record()["stages"]["engine-start[engine-1]"]["status"], "timeout")
        self.assertLess(self.rig.store.clock() - start, kubernetes_target.START_SECONDS)


class ReleaseTests(KubernetesTest):
    def test_a_new_release_stops_the_engines_before_discovery_and_serves_again(self):
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        before = {role: self.rig.pods[role]["metadata"]["uid"] for role in ENGINES}
        deletes = len(self.rig.store.deletes)
        with patch.object(kubernetes_target.provenance, "source_digest", return_value="9" * 64):
            code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(set(result["data"]["ran"]), every_stage() - {"access"})
        self.assertIn(
            ("StatefulSet", "engine", "Background"),
            [(d.kind, d.name, d.propagation) for d in self.rig.store.deletes[deletes:]],
        )
        after = {role: self.rig.pods[role]["metadata"]["uid"] for role in ENGINES}
        self.assertFalse(set(before.values()) & set(after.values()))
        self.assertTrue(all(_ready(self.rig.pods[role]) for role in ENGINES))

    def test_without_the_stop_the_kubelet_refuses_discovery(self):
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        with (
            patch.object(kubernetes_target.KubernetesDeployment, "stop_engines"),
            patch.object(kubernetes_target.provenance, "source_digest", return_value="9" * 64),
        ):
            code, result = self.deploy("run")
        self.assertNotEqual(code, 0)
        self.assertIn("OutOfgpu.example.com/gpu", json.dumps(result))


class DiscoveryFailureTests(KubernetesTest):
    def upgrade(self, then: Callable[[], object] = lambda: None) -> tuple[int, dict]:
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.served = {role: self.rig.pods[role]["metadata"]["uid"] for role in ENGINES}
        then()
        with patch.object(kubernetes_target.provenance, "source_digest", return_value="9" * 64):
            return self.deploy("run")

    def pull_fails(self) -> None:
        self.rig.outcomes["discovery"] = Wait("ImagePullBackOff", "Back-off pulling image")

    def serving(self) -> bool:
        return all(
            role in self.rig.pods
            and self.rig.pods[role]["metadata"]["uid"] == self.served[role]
            and _ready(self.rig.pods[role])
            for role in ENGINES
        )

    def discovery_jobs(self) -> list[str]:
        return [name for name in self.rig.jobs if name.startswith("discovery-")]

    def test_jobs_that_cannot_be_built_leave_the_engines_serving(self):
        build = objects.job

        def refused(fleet, job):
            if job.kind == "discovery":
                raise ValueError("the discovery Job cannot be built")
            return build(fleet, job)

        patched = patch.object(objects, "job", refused)
        self.addCleanup(patched.stop)
        code, result = self.upgrade(patched.start)
        self.assertEqual(code, 4, result)
        self.assertIn("the discovery Job cannot be built", result["errors"][0]["message"])
        self.assertNotIn(kubernetes_target.ENGINES_STOPPED, result["errors"][0]["message"])
        self.assertNotIn("StatefulSet", {d.kind for d in self.rig.store.deletes})
        self.assertTrue(self.serving())

    def test_a_job_whose_image_did_not_pull_in_time_runs_again(self):
        def pulled() -> None:
            if any(
                d.kind == "Job" and d.name.startswith("discovery-") for d in self.rig.store.deletes
            ):
                self.rig.outcomes.pop("discovery", None)

        def then() -> None:
            self.pull_fails()
            self.rig.on_tick = pulled

        code, result = self.upgrade(then)
        self.assertEqual(code, 0, result)
        tried = self.discovery_jobs()[2:]
        self.assertEqual(len(tried), 4)
        live = {job["metadata"]["name"] for job in self.rig.live_jobs()}
        self.assertFalse(set(tried[:2]) & live)

    def test_a_cause_that_lasts_stops_after_its_tries_and_says_the_fleet_is_down(self):
        code, result = self.upgrade(self.pull_fails)
        self.assertEqual(code, 4, result)
        message = result["errors"][0]["message"]
        self.assertIn("did not finish within its time limit", message)
        self.assertTrue(message.endswith(kubernetes_target.ENGINES_STOPPED), message)
        self.assertEqual(len(self.discovery_jobs()), 2 + 2 * kubernetes_target.DISCOVERY_TRIES)
        self.assertFalse(self.serving())

    def test_the_stage_time_limit_bounds_the_tries(self):
        limit = kubernetes_target.JOB_SECONDS["discovery"]
        with patch.dict(os.environ, {"NARWHAL_STAGE_DISCOVER_TIMEOUT_SECONDS": str(limit)}):
            code, result = self.upgrade(self.pull_fails)
        self.assertEqual(code, 4, result)
        self.assertEqual(len(self.discovery_jobs()), 2 + 2)

    def test_a_rejection_is_not_tried_again(self):
        code, result = self.upgrade(lambda: setattr(self.rig, "fail_kind", "discovery"))
        self.assertEqual(code, 1, result)
        self.assertEqual(len(self.discovery_jobs()), 2 + 2)
        self.assertIn(kubernetes_target.ENGINES_STOPPED, result["errors"][0]["message"])

    def test_a_first_discovery_that_fails_stopped_no_engines(self):
        self.rig.fail_kind = "discovery"
        code, result = self.deploy("run")
        self.assertEqual(code, 1, result)
        self.assertNotIn(kubernetes_target.ENGINES_STOPPED, result["errors"][0]["message"])

    def set_ready(self, name: str, status: str) -> None:
        node = copy.deepcopy(self.rig.store.get(cluster_kinds.NODE, None, name))
        node["status"]["conditions"] = [
            {"type": "Ready", "status": status, "lastTransitionTime": "2026-11-28T20:28:33Z"}
        ]
        self.rig.store.put(node)

    def stopped_markers(self) -> list[Path]:
        return sorted(self.run.glob(f"stages/discover/*/{kubernetes_target.ENGINES_STOPPED_FILE}"))

    def test_a_node_that_is_not_ready_stops_no_engine(self):
        code, result = self.upgrade(lambda: self.set_ready("gpu-b", "Unknown"))
        self.assertNotEqual(code, 0, result)
        message = json.dumps(result)
        self.assertIn(
            "discover cannot run: node gpu-b is Ready Unknown since 2026-11-28T20:28:33Z", message
        )
        self.assertIn("delete its Node object once you know the node is off", message)
        self.assertIn("take its engines out of spec.engines.nodes", message)
        self.assertEqual(self.record()["stages"]["discover"]["status"], "interrupted")
        self.assertNotIn("StatefulSet", {d.kind for d in self.rig.store.deletes})
        self.assertEqual(len(self.discovery_jobs()), 2)
        self.assertEqual(self.stopped_markers(), [])
        self.assertTrue(self.serving())
        self.assertIsNone(kubernetes_target.engines_stopped_at(self.run))
        self.set_ready("gpu-b", "True")
        with patch.object(kubernetes_target.provenance, "source_digest", return_value="9" * 64):
            code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertIn("StatefulSet", {d.kind for d in self.rig.store.deletes})
        self.assertEqual(len(self.stopped_markers()), 1)
        self.assertIsNotNone(kubernetes_target.engines_stopped_at(self.run))

    def test_a_lost_node_that_still_holds_an_engine_pod_holds_discover(self):
        self.assertEqual(self.deploy("run")[0], 0)
        deployment = self.deployment()
        cluster = deployment.cluster()
        deployment._nodes_hold(cluster, ["gpu-a"])
        self.set_ready("gpu-b", "Unknown")
        with self.assertRaisesRegex(
            kubernetes_target.NodeLost,
            "discover cannot run: node gpu-b is Ready Unknown since 2026-11-28T20:28:33Z and "
            "holds the engine pod engine-2. .* delete its Node object once you know the node "
            "is off, and take its engines out of spec.engines.nodes",
        ):
            deployment._nodes_hold(cluster, ["gpu-a"])
        self.rig.store.remove(cluster_kinds.NODE, None, "gpu-b")
        deployment._nodes_hold(cluster, ["gpu-a"])

    def test_a_named_node_that_is_gone_fails_access_and_stops_no_engine(self):
        code, result = self.upgrade(
            lambda: self.rig.store.remove(cluster_kinds.NODE, None, "gpu-b")
        )
        self.assertNotEqual(code, 0, result)
        message = json.dumps(result)
        self.assertIn("discover cannot run: node gpu-b is gone from the cluster", message)
        self.assertIn("fails until spec.engines.nodes names only nodes the cluster has", message)
        self.assertNotIn("StatefulSet", {d.kind for d in self.rig.store.deletes})
        self.assertEqual(self.stopped_markers(), [])
        with patch.object(kubernetes_target.provenance, "source_digest", return_value="9" * 64):
            code, result = self.deploy("run")
        self.assertEqual(code, 1, result)
        self.assertEqual(self.record()["stages"]["access"]["status"], "failed")
        self.assertIn(
            "the cluster has no node gpu-b for engine-2: take engine-2 out of "
            "spec.engines.nodes, or bring the node back",
            result["errors"][0]["message"],
        )
        self.assertNotIn("StatefulSet", {d.kind for d in self.rig.store.deletes})

    def test_engine_pods_that_outlast_the_wait_still_say_the_fleet_is_down(self):
        stop = kubernetes_target.KubernetesDeployment.stop_engines

        def lose_a_node_then_stop(deployment, cluster, stopped=None):
            self.set_ready("gpu-b", "Unknown")
            return stop(deployment, cluster, stopped)

        patched = patch.object(
            kubernetes_target.KubernetesDeployment, "stop_engines", lose_a_node_then_stop
        )
        self.addCleanup(patched.stop)
        code, result = self.upgrade(patched.start)
        self.assertNotEqual(code, 0, result)
        message = result["errors"][0]["message"]
        self.assertIn("the engine pods was not deleted within", message)
        self.assertTrue(message.endswith(kubernetes_target.ENGINES_STOPPED), message)
        self.assertEqual(len(self.stopped_markers()), 1)
        self.assertFalse(self.serving())


class ForeignWorkloadTests(KubernetesTest):
    def test_gpus_another_workload_holds_fail_discovery(self):
        self.rig.store.put(
            {
                "apiVersion": "v1",
                "kind": "Pod",
                "metadata": {"name": "engine-0", "namespace": "other-fleet"},
                "spec": {
                    "nodeName": NODES["engine-1"],
                    "containers": [
                        {"name": "engine", "resources": {"limits": {"gpu.example.com/gpu": "1"}}}
                    ],
                },
                "status": {"phase": "Running"},
            }
        )
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        self.assertEqual(result["data"]["failed_stage"], "discover")
        self.assertIn(
            "node has fewer gpu.example.com/gpu free than it offers, so another workload holds "
            "some, such as another fleet's engines. Run one fleet on each GPU node",
            result["errors"][0]["message"],
        )

    def test_a_port_another_workload_listens_on_fails_discovery(self):
        self.rig.listening = {NODES["engine-2"]: (22, 8100, 20050)}
        code, result = self.deploy("run")
        self.assertEqual(code, 1, result)
        self.assertEqual(result["data"]["failed_stage"], "discover")
        self.assertIn(
            f"engine-2: its engine port 8100; its UCX TCP port range 20050 already in use on "
            f"node {NODES['engine-2']}",
            result["errors"][0]["message"],
        )

    def test_a_probe_that_reports_no_ports_fails_discovery(self):
        log = self.rig.log

        def unread(entry):
            return log(entry).replace(kubernetes_target.LISTENING_DONE + "\n", "")

        with patch.object(self.rig, "log", unread):
            code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        self.assertIn("did not report the node's listening ports", result["errors"][0]["message"])

    def test_the_probe_reads_the_listening_sockets_of_its_node(self):
        script = kubernetes_target.LISTENING_SCRIPT.replace("/proc/net/tcp6", "tcp6").replace(
            "/proc/net/tcp", "tcp"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            header = "  sl  local_address rem_address   st\n"
            (root / "tcp").write_text(
                header
                + "   0: 00000000:1FA4 00000000:0000 0A 0\n"
                + "   1: 0100007F:1FA5 0100007F:9C40 01 0\n"
            )
            (root / "tcp6").write_text(
                header + "   0: " + "0" * 32 + ":4E34 " + "0" * 32 + ":0000 0A 0\n"
            )
            out = subprocess.run(
                ["sh", "-c", "set -eu\n" + script],
                cwd=root,
                capture_output=True,
                text=True,
                check=True,
            ).stdout
        self.assertEqual(
            out.splitlines(),
            [
                f"{kubernetes_target.LISTENING} 1FA4",
                f"{kubernetes_target.LISTENING} 4E34",
                kubernetes_target.LISTENING_DONE,
            ],
        )


def _ready(pod: dict) -> bool:
    return any(
        c.get("type") == "Ready" and c.get("status") == "True"
        for c in (pod.get("status") or {}).get("conditions") or []
    )


class RbacTests(KubernetesTest):
    def test_a_run_and_its_down_use_only_the_verbs_the_rules_grant(self):
        self.rig.misplace = {"engine-2": "gpu-c"}
        self.assertEqual(self.deploy("run")[0], 0)
        old = self.rig.pods["engine-2"]
        self.rig.pods["engine-2"] = {**old, "metadata": {**old["metadata"], "uid": "new-uid"}}
        self.assertEqual(self.deploy("run")[0], 0)
        self.assertEqual(self.deploy("status")[0], 0)
        self.assertEqual(self.deploy("down")[0], 0)
        granted = {
            (verb, group, resource)
            for rule in (*kubernetes_target.RULES, *kubernetes_target.CLUSTER_RULES)
            for verb in rule["verbs"]
            for group in rule["apiGroups"]
            for resource in rule["resources"]
        }
        used = set()
        for verb, group, resource in self.rig.requests:
            for needed in cluster_client.VERBS[verb]:
                used.add((needed, group, resource))
        self.assertLessEqual(used, granted)
        resources = {resource for _, _, resource in self.rig.requests}
        self.assertNotIn("secrets", resources)
        self.assertFalse({"roles", "rolebindings", "pods/exec"} & resources)
        self.assertEqual(granted - used, set())


MODEL_TOKEN = "hf_model_token_value_for_the_job_only"


class ModelFetchTests(KubernetesTest):
    def setUp(self):
        super().setUp()
        self.rig.store.create(
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": "model-token", "namespace": NAMESPACE},
                "data": {"token": base64.b64encode(MODEL_TOKEN.encode()).decode()},
            }
        )
        self.fetch({"source": "hf://example/tiny", "revision": "a" * 40})

    def fetch(self, fields: dict) -> None:
        fleet = copy.deepcopy(self.rig.store.get(kubernetes_target.FLEET, NAMESPACE, "fleet"))
        fleet["spec"]["engines"]["model"]["fetch"] = {
            **fields,
            "tokenSecret": {"name": "model-token", "key": "token"},
        }
        self.rig.fleet = self.rig.store.put(fleet)
        self.rig.env = kubernetes_target.settings_env(self.rig.fleet, self.rig.settings)
        patcher = patch.dict(os.environ, self.rig.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def ran(self) -> list[str]:
        return [key for key, entry in self.record()["stages"].items() if entry["attempt"]]

    def test_the_model_job_writes_the_volume_with_the_token_from_its_secret(self):
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        [entry] = self.entries("model-fetch")
        self.assertEqual(
            entry["env"][kubernetes_target.model_fetch.JOB_TOKEN]["valueFrom"],
            {"secretKeyRef": {"name": "model-token", "key": "token"}},
        )
        others = [
            job["entry"]["name"]
            for job in self.rig.jobs.values()
            if job["entry"]["kind"] != "model-fetch"
            and kubernetes_target.model_fetch.JOB_TOKEN in job["entry"]["env"]
        ]
        self.assertEqual(others, [])
        [job] = [
            w
            for w in self.rig.workloads
            if w["kind"] == "Job"
            and w["spec"]["template"]["metadata"]["labels"][fleet_resource.GATE_LABEL]
            == "model-fetch"
        ]
        self.assertEqual(policy_refusals(job), [])
        [container] = job["spec"]["template"]["spec"]["containers"]
        [mount] = [m for m in container["volumeMounts"] if m["name"] == objects.MODEL_VOLUME]
        self.assertNotIn("readOnly", mount)
        request = json.loads(self.rig.files(entry)["model.json"])
        self.assertEqual(request["source"]["location"], "example/tiny")
        for path in self.run.rglob("*"):
            if path.is_file():
                self.assertNotIn(MODEL_TOKEN.encode(), path.read_bytes(), path)
        for logs in self.rig.store._logs.values():
            self.assertNotIn(MODEL_TOKEN, logs)
        for kind in DERIVED:
            for obj in self.rig.store.live(kind, NAMESPACE):
                self.assertNotIn(MODEL_TOKEN, json.dumps(obj))

    def test_the_stage_holds_until_a_fetch_field_changes(self):
        self.assertEqual(self.deploy("run")[0], 0)
        count = len(self.entries("model-fetch"))
        self.assertEqual(self.deploy("run")[0], 0)
        self.assertEqual(len(self.entries("model-fetch")), count)
        self.fetch({"source": "hf://example/tiny", "revision": "b" * 40})
        self.assertEqual(self.deploy("run")[0], 0)
        self.assertEqual(len(self.entries("model-fetch")), count + 1)
        self.assertEqual(self.record()["stages"]["discover"]["attempt"], 2)

    def test_a_path_source_is_refused_on_a_cluster(self):
        with self.assertRaisesRegex(Exception, "hf:// or s3://"):
            k8s_inputs.inputs(
                {
                    **{
                        k: v
                        for k, v in self.rig.env.items()
                        if k != "NARWHAL_MODEL_SOURCE_REVISION"
                    },
                    "NARWHAL_MODEL_SOURCE": "/srv/tiny",
                }
            )


class KubectlClusterTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.calls = self.root / "calls"
        self.kubectl = self.root / "kubectl"
        self.answer("")

    def answer(self, stdout: str, stderr: str = "", status: int = 0) -> None:
        script = (
            "#!/bin/sh\n"
            f'printf "%s\\n" "$*" >> {self.calls}\n'
            f"cat > /dev/null\nprintf %s {json.dumps(stdout)}\n"
            f"printf %s {json.dumps(stderr)} >&2\nexit {status}\n"
        )
        self.kubectl.write_text(script)
        self.kubectl.chmod(stat.S_IRWXU)

    def cluster(self) -> cluster_client.KubectlCluster:
        env = {
            cluster_client.NAMESPACE: NAMESPACE,
            cluster_client.KUBECTL: str(self.kubectl),
            cluster_client.CONTEXT: "admin@cluster",
        }
        return cluster_client.KubectlCluster(env, self.root / "logs")

    def last(self) -> str:
        return self.calls.read_text().splitlines()[-1]

    def test_each_verb_runs_kubectl_in_the_namespace_and_context(self):
        cluster = self.cluster()
        self.assertIsNone(cluster.get(JOB, "gate"))
        self.assertEqual(
            self.last(),
            "get --context admin@cluster --namespace fleet jobs.batch gate --ignore-not-found "
            "--output json",
        )
        self.answer(json.dumps({"items": [{"metadata": {"name": "a"}}]}))
        [item] = cluster.list(POD, {"app": "x"})
        self.assertEqual((item["kind"], item["apiVersion"]), ("Pod", "v1"))
        self.assertIn("--selector app=x", self.last())
        self.answer("{}")
        cluster.apply(CONFIG_MAP, {"kind": "ConfigMap"})
        self.assertIn("apply", self.last())
        self.assertIn(
            "--server-side --force-conflicts --field-manager=narwhal-controller", self.last()
        )
        self.answer("job.batch/gate deleted")
        self.assertTrue(cluster.delete(JOB, "gate"))
        self.assertIn("--cascade=background", self.last())
        self.answer("{}")
        self.assertTrue(cluster.delete(kubernetes_target.JOB, "gate", uid="u-1"))
        self.assertIn("delete --context admin@cluster --namespace fleet --raw", self.last())
        self.assertIn("/apis/batch/v1/namespaces/fleet/jobs/gate -f -", self.last())
        self.answer("", 'Error from server (NotFound): jobs.batch "gate" not found', 1)
        self.assertFalse(cluster.delete(kubernetes_target.JOB, "gate", uid="u-1"))

    def test_kubectl_failures_become_the_apis_errors(self):
        cluster = self.cluster()
        self.answer("", 'Error from server (AlreadyExists): jobs.batch "gate" already exists', 1)
        with self.assertRaises(kubernetes_target.Conflict):
            cluster.create(JOB, {"kind": "Job"})
        self.answer("", "Unable to connect to the server: i/o timeout", 1)
        with self.assertRaises(kubernetes_target.OutcomeUnknown):
            cluster.create(JOB, {"kind": "Job"})
        with self.assertRaises(kubernetes_target.Unavailable):
            cluster.get(JOB, "gate")
        self.answer("", "error: You must be logged in", 1)
        with self.assertRaisesRegex(kubernetes_target.ClusterError, "logged in"):
            cluster.get(JOB, "gate")


class StubClusterTests(unittest.TestCase):
    def setUp(self):
        self.rig = Rig(Path(tempfile.mkdtemp()))
        self.cluster = self.rig.cluster(self.rig.env, self.rig.root / "logs")

    def test_a_router_check_fails_while_no_router_runs(self):
        deployment = kubernetes_target.KubernetesDeployment(self.rig.root / "run", self.rig.env)
        fleet = deployment.fleet()
        gate = objects.GateJob(
            name="check",
            kind="router-check",
            command=["true"],
            deadline_seconds=1,
            keep="deploy/run/jobs/check",
        )
        self.cluster.create(JOB, objects.job(fleet, gate))
        self.rig.settle()
        job = self.rig.store.get(JOB, NAMESPACE, "check")
        self.assertEqual(job["status"]["conditions"][0]["type"], "Failed")

    def test_a_fleet_survives_a_node_loss_with_two_engines_off_every_node(self):
        risks = kubernetes_target.node_loss_risks
        self.assertEqual(
            risks({"engine-1": "a", "engine-2": "b"}),
            [
                "losing node a (engine-1) leaves 1 engine",
                "losing node b (engine-2) leaves 1 engine",
            ],
        )
        self.assertEqual(risks({"engine-1": "a", "engine-2": "b", "engine-3": "c"}), [])
        two = {"engine-1": "a", "engine-2": "a", "engine-3": "b", "engine-4": "b"}
        self.assertEqual(risks(two), [])
        lopsided = {"engine-1": "a", "engine-2": "a", "engine-3": "b"}
        self.assertEqual(risks(lopsided), ["losing node a (engine-1, engine-2) leaves 1 engine"])
        self.assertEqual(
            risks({"engine-1": "a", "engine-2": "a"}),
            ["losing node a (engine-1, engine-2) leaves 0 engines"],
        )
        self.assertEqual(kubernetes_target.node_loss_note(two), "")

    def test_the_node_loss_note_names_a_role_that_starts_on_one_node(self):
        two = {"engine-1": "a", "engine-2": "a", "engine-3": "b", "engine-4": "b"}
        self.assertEqual(
            kubernetes_target.placement_roles(two),
            {
                "engine-1": "prefill",
                "engine-2": "decode",
                "engine-3": "prefill",
                "engine-4": "decode",
            },
        )
        self.assertEqual(kubernetes_target.role_loss_risks(two), [])
        self.assertEqual(kubernetes_target.node_loss_note(two), "")
        first = {
            "engine-1": "prefill",
            "engine-2": "decode",
            "engine-3": "decode",
            "engine-4": "decode",
        }
        self.assertEqual(
            kubernetes_target.role_loss_risks(two, first),
            ["losing node a (engine-1, engine-2) leaves no engine that starts as prefill"],
        )
        note = kubernetes_target.node_loss_note(two, first)
        self.assertIn("a node loss can leave a role empty", note)
        self.assertIn("engine monitoring moves an engine into that role", note)
        self.assertNotIn("can stop serving", note)
        three = {"engine-1": "a", "engine-2": "b", "engine-3": "c"}
        self.assertEqual(
            kubernetes_target.role_loss_risks(three),
            ["losing node a (engine-1) leaves no engine that starts as prefill"],
        )
        self.assertEqual(kubernetes_target.role_loss_risks({"engine-1": "a", "engine-2": "b"}), [])

    def test_the_engine_nodes_condition_names_a_lost_node_and_what_it_held(self):
        ready = {"status": {"conditions": [{"type": "Ready", "status": "True"}]}}
        lost = {
            "status": {
                "conditions": [
                    {
                        "type": "Ready",
                        "status": "Unknown",
                        "lastTransitionTime": "2026-11-27T11:00:00Z",
                    }
                ]
            }
        }
        env = {"NARWHAL_NODE_1_KUBERNETES_NODE": "a", "NARWHAL_NODE_2_KUBERNETES_NODE": "b"}
        reads: list[str] = []

        def nodes(found: dict) -> kubernetes_target.EngineNodes:
            def get(name: str) -> dict | None:
                reads.append(name)
                return found.get(name)

            roles = {"engine-1": "prefill", "engine-2": "decode"}
            return kubernetes_target.EngineNodes.read(get, env, roles)

        status, reason, message = nodes({"a": ready, "b": ready}).condition()
        self.assertEqual((status, reason), (True, "NodesReady"))
        self.assertIn("a node loss can stop serving", message)
        self.assertEqual(reads, ["a", "b"])
        down = nodes({"a": ready, "b": lost})
        status, reason, message = down.condition()
        self.assertEqual((status, reason), (False, "NodeNotReady"))
        self.assertIn(
            "node b is Ready Unknown since 2026-11-27T11:00:00Z, with engine-2 (decode)", message
        )
        self.assertIn("1 of 2 engines are on Ready nodes", message)
        self.assertIn("decode 0 of 1, prefill 1 of 1", message)
        self.assertEqual(
            down.rows(),
            [{"iid": "n1", "node": "a", "ready": True}, {"iid": "n2", "node": "b", "ready": False}],
        )
        status, _, message = nodes({"a": ready}).condition()
        self.assertFalse(status)
        self.assertIn("node b is gone from the cluster", message)
        self.assertIn(
            "node a reports no Ready condition", nodes({"a": {}, "b": ready}).condition()[2]
        )

    def test_haproxy_runs_a_pod_per_engine_node_unless_the_fleet_sets_a_count(self):
        def replicas(haproxy: dict, **nodes: str) -> int:
            env = {**self.rig.env, fleet_resource.HAPROXY_ENV: json.dumps(haproxy), **nodes}
            deployment = kubernetes_target.KubernetesDeployment(self.rig.root / "run", env)
            return deployment.fleet().haproxy_replicas

        self.assertEqual(replicas({}), 2)
        self.assertEqual(replicas({"clusterDomain": "cluster.local"}), 2)
        self.assertEqual(replicas({"replicas": 3}), 3)
        self.assertEqual(replicas({"replicas": 1}), 1)
        one = {"NARWHAL_NODE_2_KUBERNETES_NODE": self.rig.env["NARWHAL_NODE_1_KUBERNETES_NODE"]}
        self.assertEqual(replicas({}, **one), 1)

    def test_only_a_gated_pod_takes_node_affinity(self):
        self.rig.store.create(
            {
                "apiVersion": "v1",
                "kind": "Pod",
                "metadata": {"name": "engine-1", "namespace": NAMESPACE},
                "spec": {
                    "schedulingGates": [{"name": kubernetes_target.PLACEMENT_GATE}],
                    "containers": [{"name": "engine", "image": "x"}],
                },
            }
        )
        affinity = {"nodeAffinity": {"x": 1}}
        self.cluster.patch(
            POD, "engine-1", [{"op": "add", "path": "/spec/affinity", "value": affinity}]
        )
        self.cluster.patch(POD, "engine-1", [{"op": "remove", "path": "/spec/schedulingGates/0"}])
        with self.assertRaises(kubernetes_target.ClusterError):
            self.cluster.patch(
                POD, "engine-1", [{"op": "replace", "path": "/spec/affinity", "value": {}}]
            )


class GateTests(unittest.TestCase):
    def test_a_gate_returns_its_files_and_the_runner_checks_them(self):
        log = "noise\n" + emitted({"a.json": b"{}", "dir/b": b"x"})
        self.assertEqual(kubernetes_target.gate_files(log), {"a.json": b"{}", "dir/b": b"x"})
        with self.assertRaisesRegex(ValueError, "truncated"):
            kubernetes_target.gate_files(log.rsplit("narwhal-manifest", 1)[0])
        dropped = "\n".join(line for line in log.splitlines() if " dir/b " not in line)
        with self.assertRaisesRegex(ValueError, "missing"):
            kubernetes_target.gate_files(dropped)
        calibration = json.dumps([{"ttft_s": 0.1 * n} for n in range(20_000)]).encode()
        log = emitted({"host/first-token-calibration.json": calibration})
        self.assertLess(len(log), len(calibration) / 4)
        self.assertTrue(log.startswith(kubernetes_gate.FILE_GZ))
        self.assertEqual(
            kubernetes_target.gate_files(log), {"host/first-token-calibration.json": calibration}
        )

    def test_the_same_inputs_pack_to_the_same_bytes_at_any_time(self):
        files = {"config/a.txt": b"hello", "b.txt": b"x"}
        with patch("time.time", return_value=1_000_000_000.0):
            first = kubernetes_gate.pack(files)
        with patch("time.time", return_value=2_000_000_000.0):
            second = kubernetes_gate.pack(files)
        self.assertEqual(first, second)

    def test_the_job_wrapper_unpacks_inputs_and_returns_evidence_of_a_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            archive = root / "inputs.tar.gz"
            archive.write_bytes(kubernetes_gate.pack({"config/a.txt": b"hello"}))
            into = root / "in"
            script = f"cp {into}/config/a.txt {root}/out.txt; echo report; exit 1"
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "narwhal.deployment.kubernetes_gate",
                    "run",
                    "--inputs",
                    str(archive),
                    "--into",
                    str(into),
                    "--return",
                    f"out.txt={root}/out.txt",
                    "--",
                    "sh",
                    "-c",
                    script,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 1)
            self.assertEqual(kubernetes_target.gate_files(result.stdout), {"out.txt": b"hello"})
            self.assertNotIn("report", result.stdout)
            self.assertIn("exited with status 1", result.stderr)

    def test_every_job_keeps_its_output_and_status_on_the_state_volume(self):
        with tempfile.TemporaryDirectory() as folder:
            keep = Path(folder) / "jobs" / "one"
            missing = subprocess.run(
                ["sh", "-c", kubernetes_target._KEEP, "sh", "true"],
                env={**os.environ, kubernetes_target.KEEP_ENV: str(keep)},
                check=False,
            )
            self.assertEqual(missing.returncode, 4)
            keep.mkdir(parents=True)
            archive = Path(folder) / "inputs.tar.gz"
            archive.write_bytes(kubernetes_gate.pack({"a.txt": b"kept"}))
            inner = [
                sys.executable,
                "-m",
                "narwhal.deployment.kubernetes_gate",
                "run",
                "--inputs",
                str(archive),
                "--into",
                f"{folder}/in",
                "--return",
                f"a.txt={folder}/in/a.txt",
                "--",
                "sh",
                "-c",
                "echo said; exit 3",
            ]
            result = subprocess.run(
                ["sh", "-c", kubernetes_target._KEEP, "sh", *inner],
                env={**os.environ, kubernetes_target.KEEP_ENV: str(keep)},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 3)
            self.assertEqual((keep / "status").read_text(), "3\n")
            log = (keep / "output.log").read_text()
            self.assertIn("said", log)
            self.assertEqual(kubernetes_target.gate_files(log), {"a.txt": b"kept"})
            self.assertEqual(kubernetes_target.gate_files(result.stdout), {"a.txt": b"kept"})
            self.assertEqual((keep / "files" / "a.txt").read_bytes(), b"kept")

    def test_unsafe_inputs_are_refused(self):
        import io as _io
        import tarfile

        with tempfile.TemporaryDirectory() as folder:
            buffer = _io.BytesIO()
            with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
                info = tarfile.TarInfo("../escape")
                info.size = 1
                tar.addfile(info, _io.BytesIO(b"x"))
            archive = Path(folder) / "inputs.tar.gz"
            archive.write_bytes(buffer.getvalue())
            with self.assertRaisesRegex(ValueError, "unsafe"):
                kubernetes_gate.unpack(archive, Path(folder) / "in")

    def test_a_refused_runtime_check_ends_engine_start_with_its_reason(self):
        refused = kubernetes_target.refused_check
        message = "the RDMA device plugin allocated HCA mlx5_4 to this container"
        checking = {"name": "runtime-check", "state": {"running": {}}}
        self.assertIsNone(refused({"status": {"initContainerStatuses": [checking]}}))
        passed = {"name": "runtime-check", "state": {"terminated": {"exitCode": 0}}}
        self.assertIsNone(refused({"status": {"initContainerStatuses": [passed]}}))
        looping = {
            "name": "runtime-check",
            "state": {"waiting": {"reason": "CrashLoopBackOff"}},
            "lastState": {"terminated": {"exitCode": 1, "message": f"narwhal: {message}\n"}},
        }
        self.assertEqual(
            refused({"status": {"initContainerStatuses": [looping]}}),
            f"the engine pod's runtime check refused: narwhal: {message}",
        )
        silent = {"name": "runtime-check", "state": {"terminated": {"exitCode": 3}}}
        self.assertIn("exit 3", refused({"status": {"initContainerStatuses": [silent]}}) or "")
        other = {"name": "checkpoint", "state": {"terminated": {"exitCode": 1}}}
        self.assertIsNone(refused({"status": {"initContainerStatuses": [other]}}))

    def test_a_pod_that_can_never_run_says_why(self):
        never = kubernetes_target.never_runs
        self.assertIsNone(never({"status": {"phase": "Running"}}, scheduled=True))
        refused = {
            "spec": {"nodeName": "gpu-a"},
            "status": {"phase": "Failed", "reason": "OutOfcpu"},
        }
        self.assertIn("kubelet on gpu-a refused the pod: OutOfcpu", never(refused, scheduled=False))
        waiting = {
            "status": {
                "containerStatuses": [
                    {"name": "gate", "state": {"waiting": {"reason": "CreateContainerConfigError"}}}
                ]
            }
        }
        self.assertIn("CreateContainerConfigError", never(waiting, scheduled=False))
        pulling = {
            "status": {"containerStatuses": [{"state": {"waiting": {"reason": "ErrImagePull"}}}]}
        }
        self.assertIsNone(never(pulling, scheduled=False))
        pending = {
            "status": {
                "conditions": [
                    {"type": "PodScheduled", "status": "False", "reason": "Unschedulable"}
                ]
            }
        }
        self.assertIsNone(never(pending, scheduled=False))
        self.assertIn("no node can schedule", never(pending, scheduled=True))
        gated = {
            "status": {
                "conditions": [
                    {"type": "PodScheduled", "status": "False", "reason": "SchedulingGated"}
                ]
            }
        }
        self.assertIsNone(never(gated, scheduled=True))


def run_script(script: str, roots: Mapping[str, Path], tools: Path) -> subprocess.CompletedProcess:
    for prefix, root in sorted(roots.items(), key=lambda item: -len(item[0])):
        script = script.replace(prefix, str(root))
    env = {"PATH": os.pathsep.join((str(tools), "/usr/local/bin", "/usr/bin", "/bin"))}
    return subprocess.run(
        ["sh", "-c", script], env=env, capture_output=True, text=True, check=False
    )


def tool(directory: Path, name: str, body: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(f"#!/bin/sh\n{body}")
    path.chmod(0o755)


class WalkthroughTests(KubernetesTest):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.deploy("run")[0], 0)
        self.scratch = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.scratch)
        self.addCleanup(subprocess.run, ["chmod", "-R", "u+rwX", str(self.scratch)], check=False)
        self.state = self.scratch / "state"
        self.inputs = self.scratch / "in"

    def script(self, entry: dict) -> str:
        return entry["command"][-1]

    def test_engine_check_checks_the_records_the_sidecar_serves_in_a_copy_of_the_launch(self):
        [entry] = [e for e in self.entries("engine-check") if instance_of(e) == "engine-1"]
        script = self.script(entry)
        self.assertNotIn("/narwhal-state", script)
        self.inputs = self.scratch / "narwhal-in"
        self.inputs.mkdir()
        (self.inputs / "launch.json").write_text('{"plan": 1}\n')
        tools = self.scratch / "bin"
        log = self.scratch / "calls"
        tool(tools, "python", f'echo "python $*" >> {log}\nmkdir -p "$7"\n')
        tool(
            tools, "narwhal-engine", f'echo "engine $*" >> {log}\necho "{{}}" > "$3/checked.json"\n'
        )
        result = run_script(script, {"/tmp": self.scratch}, tools)
        self.assertEqual(result.returncode, 0, result.stderr)
        fetch, check = log.read_text().splitlines()
        copy = f"{self.scratch}/narwhal-pod"
        self.assertTrue(fetch.startswith("python -m narwhal.deployment.attestation_contract.cli"))
        self.assertIn(f"fetch --run {self.inputs} --into {copy}", fetch)
        self.assertEqual(
            check, f"engine check --run {self.scratch}/narwhal-check --pod-evidence {copy}"
        )
        self.assertFalse((self.inputs / "checked.json").exists())
        self.assertTrue((self.scratch / "narwhal-check" / "checked.json").exists())

    def test_the_controller_gives_each_engine_pod_its_check_only_while_it_runs(self):
        for role in ENGINES:
            pod = self.rig.store.get(POD, NAMESPACE, role)
            checked = self.run / self.record()["stages"][f"engine-check[{role}]"]["directory"]
            self.assertEqual(
                pod["metadata"]["annotations"][launch_kubernetes.CHECKED_ANNOTATION],
                (checked / "checked.json").read_text(),
            )
        patched: list = []

        class Cluster:
            def __init__(self, uid: str, annotations: dict | None) -> None:
                self.pod = {"metadata": {"uid": uid, "annotations": annotations}}

            def get(self, kind, name):
                return self.pod

            def patch(self, kind, name, operations):
                patched.append(operations)

        give = kubernetes_target.KubernetesDeployment._give_check
        give(None, Cluster("u1", None), "engine-1", "u1", "{}")
        give(None, Cluster("u1", {"a": "b"}), "engine-1", "u1", "{}")
        self.assertEqual(patched[0][0], {"op": "test", "path": "/metadata/uid", "value": "u1"})
        self.assertEqual(
            patched[0][1],
            {
                "op": "add",
                "path": "/metadata/annotations",
                "value": {launch_kubernetes.CHECKED_ANNOTATION: "{}"},
            },
        )
        pointer = launch_kubernetes.CHECKED_ANNOTATION.replace("/", "~1")
        self.assertEqual(patched[1][1]["path"], f"/metadata/annotations/{pointer}")
        give(
            None,
            Cluster("u1", {launch_kubernetes.CHECKED_ANNOTATION: "{}"}),
            "engine-1",
            "u1",
            "{}",
        )
        self.assertEqual(len(patched), 2)
        with self.assertRaisesRegex(kubernetes_target.GateFailed, "no longer the checked pod"):
            give(None, Cluster("u2", None), "engine-1", "u1", "{}")

    def test_fleet_limits_changes_the_mode_of_its_own_files_alone(self):
        [entry] = [e for e in self.entries("state") if "/fleet-limits/" in e["keep"]]
        script = self.script(entry)
        work = Path(re.search(r"^mkdir -p (\S+)$", script, re.M)[1])
        local = self.state / work.relative_to("/narwhal-state")
        # The kubelet makes jobs/ in the work directory, as root, for each Job's keep mount;
        # a mode change of it fails there.
        (local / "jobs" / entry["name"]).mkdir(parents=True)
        (local / "jobs").chmod(0o755)
        self.inputs.mkdir()
        for name, data in self.rig.files(entry).items():
            (self.inputs / name).write_bytes(data)
            (self.inputs / name).chmod(0o600)
        limits = self.run / self.record()["stages"]["fleet-limits"]["directory"]
        sources = re.findall(r"^cp (/narwhal-state/\S+) \S+/(\S+)$", script, re.M)
        self.assertEqual(
            sorted(name for _, name in sources), sorted(kubernetes_target.LIMITS_FILES[1:])
        )
        for source, name in sources:
            copy = self.state / Path(source).relative_to("/narwhal-state")
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes((limits / name).read_bytes())
        result = run_script(
            script, {"/narwhal-state": self.state, "/tmp/narwhal-in": self.inputs}, self.scratch
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((local / "jobs").stat().st_mode & 0o7777, 0o755)
        source, name = sources[0]
        (self.state / Path(source).relative_to("/narwhal-state")).write_text("{}")
        result = run_script(
            script, {"/narwhal-state": self.state, "/tmp/narwhal-in": self.inputs}, self.scratch
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(name, result.stdout + result.stderr)
        for name in self.rig.files(entry):
            self.assertEqual((local / name).stat().st_mode & 0o777, 0o644, name)

    def test_every_narwhal_image_gate_runs_as_the_controllers_user_and_group(self):
        groups = {}
        for name, job in self.rig.jobs.items():
            spec = job["job"]["spec"]["template"]["spec"]
            groups[name] = (job["entry"], spec.get("securityContext") or {}, spec)
        user, group = launch_kubernetes.run_as(self.rig.env)
        sidecar = launch_kubernetes.sidecar_user(self.rig.env)
        self.assertNotIn(sidecar, (user, launch_kubernetes.DEFAULT_RUN_AS))
        narwhal = set()
        for name, (entry, context, spec) in groups.items():
            image = spec["containers"][0]["image"]
            with self.subTest(name):
                self.assertNotIn("supplementalGroups", context)
                if image == self.rig.env[kubernetes_target.SIDECAR_IMAGE_ENV]:
                    narwhal.add(entry["kind"])
                    self.assertEqual(
                        (context.get("runAsUser"), context.get("runAsGroup")), (user, group)
                    )
                else:
                    self.assertNotIn("runAsUser", context)
                    self.assertFalse(
                        any(
                            "/engines/" in m.get("subPath", "")
                            for m in spec["containers"][0]["volumeMounts"]
                            if m["mountPath"] != "/narwhal-keep"
                        )
                    )
        self.assertTrue({"sidecar-verify", "state", "engine-check"} <= narwhal, narwhal)
        for entry, *_ in groups.values():
            if entry["kind"] == "sidecar-verify":
                self.assertIn("--into /tmp/narwhal-checks", self.script(entry))

    def test_a_fabric_job_measures_only_the_hca_its_engines_send_kv_through(self):
        hosts = {role: Host(node, "", None, (role,)) for role, node in NODES.items()}
        endpoints = {
            role: fabric.Endpoint(
                hosts[role],
                f"10.0.0.{role[-1]}",
                "f0",
                "ucx_rdma",
                fabric.Rdma(f"hca-{role[-1]}", 1, 3, "v2"),
            )
            for role in NODES
        }
        engines = {
            role: fabric.Engine(
                role,
                hosts[role],
                endpoints[role],
                f"hca-{role[-1]}:1",
                2,
                Path("l"),
                {},
                {},
                True,
                False,
            )
            for role in NODES
        }
        plan = fabric.Fabric(engines, (), None, 5201, "/tmp", {}, {})  # type: ignore[arg-type]
        sample = fabric.Sample(
            endpoints["engine-1"], endpoints["engine-2"], ("engine-1",), ("engine-2",)
        )
        shell = kubernetes_target.JobShell(
            self.deployment(),
            kubernetes_target._LiveContext(self.run),  # type: ignore[arg-type]
        )
        before = len(self.rig.jobs)
        self.rig.hold = {"fabric-server"}
        shell.sample(plan, "gpu-a-to-gpu-b", sample)
        entries = [job["entry"] for job in list(self.rig.jobs.values())[before:]]
        scripts = {e["kind"]: self.script(e) for e in entries if e["kind"] != "fabric-probe"}
        tools = self.scratch / "bin"
        tool(tools, "timeout", "exit 0\n")
        for kind, own, other in (
            ("fabric-server", "hca-2", "hca-1"),
            ("fabric-client", "hca-1", "hca-2"),
        ):
            for held in (own, other):
                with self.subTest(kind, held=held):
                    root = self.scratch / kind / held
                    (root / "dev").mkdir(parents=True)
                    (root / "dev" / "uverbs0").touch()
                    verbs = root / "sys" / "uverbs0"
                    verbs.mkdir(parents=True)
                    (verbs / "ibdev").write_text(f"{held}\n")
                    check = scripts[kind].split("status=0")[0].split("timeout -k")[0]
                    result = run_script(
                        check,
                        {
                            "/dev/infiniband": root / "dev",
                            "/sys/class/infiniband_verbs": root / "sys",
                        },
                        tools,
                    )
                    if held == own:
                        self.assertEqual(result.returncode, 0, result.stderr)
                    else:
                        self.assertEqual(result.returncode, 1)
                        self.assertIn(
                            f"allocated HCA {held} to this Job, and engine-{own[-1]} send KV "
                            f"through {own}",
                            result.stderr,
                        )


class FailureReportTests(unittest.TestCase):
    def test_a_failed_gate_names_its_own_failure_not_the_wrappers_exit(self):
        report = (
            "hca\n"
            "  FAIL  n1 HCA mlx5_0:1 counters are unreadable\n"
            "  ok    n2 sends KV through HCA mlx5_1:1\n"
            "  FAIL  n2 HCA mlx5_1:1 counters are unreadable\n"
            "narwhal-gate: sh exited with status 1\n"
        )
        self.assertEqual(
            kubernetes_target.failure_cause(report),
            "n1 HCA mlx5_0:1 counters are unreadable; n2 HCA mlx5_1:1 counters are unreadable",
        )
        named = (
            "narwhal-host: the ib_write_bw server exited\nnarwhal-gate: sh exited with status 1\n"
        )
        self.assertEqual(kubernetes_target.failure_cause(named), "the ib_write_bw server exited")
        self.assertEqual(
            kubernetes_target.failure_cause("noise\nnarwhal-gate: sh exited with status 4\n"),
            "sh exited with status 4",
        )
        self.assertIsNone(kubernetes_target.failure_cause("noise\n"))

    def test_a_tool_that_failed_is_named_by_its_last_error_line_bounded(self):
        output = (
            "copying the calibration\n"
            "cp: cannot stat '/narwhal-state/deploy/r/x.json': No such file or directory\n"
            "narwhal-file-gz state/fleet.json H4sI\n"
            'narwhal-manifest {"state/fleet.json": {}}\n'
            "narwhal-gate: sh exited with status 1\n"
        )
        self.assertEqual(
            kubernetes_target.failure_cause(output),
            "cp: cannot stat '/narwhal-state/deploy/r/x.json': No such file or directory "
            "(sh exited with status 1)",
        )
        long = "tar: error: " + "x" * 1000 + "\nnarwhal-gate: sh exited with status 2\n"
        cause = kubernetes_target.failure_cause(long)
        assert cause is not None
        self.assertTrue(cause.endswith("... (sh exited with status 2)"), cause)
        self.assertLessEqual(len(cause), kubernetes_target.TOOL_LINE_CHARS + 30)
        secret = "wget: unable to fetch https://user:hunter2@host/x?token=abc\n"
        cause = kubernetes_target.failure_cause(secret + "narwhal-gate: sh exited with status 1")
        assert cause is not None
        self.assertNotIn("hunter2", cause)
        self.assertNotIn("abc", cause)

    def test_a_tool_line_redacts_values_assigned_to_credential_names(self):
        for assignment in (
            "SECRET_KEY=v-1",
            "PGPASSWORD=v-1",
            "HF_KEY=v-1",
            "accessToken=v-1",
            "clientSecret=v-1",
            "DB_PASSWORD=pa'ss\"v-1",
            "DB_PASSWORD='v'-1",
        ):
            with self.subTest(assignment=assignment):
                cause = kubernetes_target.failure_cause(
                    f"Error: {assignment} rejected\nnarwhal-gate: sh exited with status 1\n"
                )
                assert cause is not None
                self.assertNotIn("v-1", cause)
                self.assertNotIn("-1", cause)
                self.assertIn("[REDACTED] rejected", cause)

    def test_a_failed_profile_names_its_fit_error_not_the_wrappers_exit(self):
        output = (
            "narwhal-profile: profile fleet /narwhal-state/fleet.json: n2: prefill median fit "
            "error 13.7%, worst point 61.1%\n"
            "    prefill  12300 tok ->    63.1 ms median\n"
            "narwhal-file host/fleet.json e30K\n"
            'narwhal-manifest {"host/fleet.json": {}}\n'
            "narwhal-gate: sh exited with status 1\n"
        )
        self.assertEqual(
            kubernetes_target.failure_cause(output),
            "profile fleet /narwhal-state/fleet.json: n2: prefill median fit error 13.7%, "
            "worst point 61.1%",
        )

    def test_a_gate_that_died_with_a_traceback_names_its_exception(self):
        output = (
            "Traceback (most recent call last):\n"
            '  File "<string>", line 6, in <module>\n'
            "PermissionError: [Errno 13] Permission denied: '/narwhal-state/engines/x'\n"
            "narwhal-manifest {}\n"
            "narwhal-gate: sh exited with status 1\n"
        )
        self.assertEqual(
            kubernetes_target.failure_cause(output),
            "PermissionError: [Errno 13] Permission denied: '/narwhal-state/engines/x'",
        )

    def test_unreadable_gate_json_names_the_gates_last_lines(self):
        output = "sh: 2: ip: not found\nnarwhal-interfaces \nnarwhal-port-in-use 0035\n"
        result = kubernetes_target.GateResult("probe-1", Path("/tmp/log"), output, {}, {})
        with self.assertRaises(kubernetes_target.GateFailed) as raised:
            kubernetes_target.gate_json(result, "", "interface list", "node-a")
        message = str(raised.exception)
        self.assertIn("node-a: Job probe-1 exited 4: its interface list is no JSON", message)
        self.assertIn("last lines: sh: 2: ip: not found | narwhal-interfaces", message)
        self.assertNotIn("narwhal-gate", message)
        with self.assertRaisesRegex(kubernetes_target.GateOutputError, "last lines: oops"):
            kubernetes_target.gate_files("oops\nnarwhal-manifest {not json\n")

    def test_a_failure_names_the_fleet_fields_not_the_ssh_variables(self):
        error = ValueError(
            "Set NARWHAL_RDMA_GID_INDEX or NARWHAL_NODE_2_RDMA_GID_INDEX to the GID index "
            "engine-2 uses on mlx5_0:1"
        )
        kubernetes_target.name_fields(error)
        self.assertEqual(
            str(error),
            "Set spec.engines.nodes[1].rdma.gidIndex to the GID index engine-2 uses on mlx5_0:1",
        )
        error = ValueError(
            "engine-1: set NARWHAL_TRANSFER_DEVICES or NARWHAL_NODE_1_TRANSFER_DEVICES to the "
            "RDMA device paths; NARWHAL_ENGINE_PORT, NARWHAL_NODE_1_KUBERNETES_NODE and "
            "NARWHAL_KUBERNETES_SIDECAR_USER"
        )
        kubernetes_target.name_fields(error)
        self.assertEqual(
            str(error),
            "engine-1: set the spec.engines.launch entry NARWHAL_TRANSFER_DEVICES or "
            "NARWHAL_NODE_1_TRANSFER_DEVICES to the RDMA device paths; spec.engines.ports.engine, "
            "spec.engines.nodes[0].node and NARWHAL_KUBERNETES_SIDECAR_USER",
        )


class GraphTests(unittest.TestCase):
    def test_every_stage_is_named_as_its_ssh_counterpart(self):
        from narwhal.deployment.deploy_graph import DEPLOY_GRAPH

        self.assertEqual(set(KUBERNETES_GRAPH.stages) - set(DEPLOY_GRAPH.stages), {"install"})

    def test_a_replaced_engine_pod_reruns_its_check_but_not_the_fabric(self):
        reruns = [rerun.stage for rerun in KUBERNETES_GRAPH.reruns("engine_identity")]
        self.assertIn("engine-check", reruns)
        self.assertNotIn("fabric-edge", reruns)
        self.assertNotIn("profile", reruns)

    def test_the_engine_check_follows_the_pod_start(self):
        order = KUBERNETES_GRAPH.order()
        self.assertLess(order.index("engine-start"), order.index("engine-check"))
        self.assertLess(order.index("engine-check"), order.index("attest-capture"))

    def test_the_measuring_engines_handoffs_size_their_groups(self):
        stages = KUBERNETES_GRAPH.stages
        self.assertEqual(stages["transfer-measure"].capability, "transfer_measurement")
        self.assertIn("transfer-measure", stages["cache-groups"].after)

    def test_a_new_secret_reruns_every_engines_launch_and_the_routers(self):
        reruns = [rerun.stage for rerun in KUBERNETES_GRAPH.reruns("credential")]
        self.assertEqual(reruns, ["engine-prepare", "router-start"])


def deletions(rig: Rig) -> list[tuple[str, str, str | None]]:
    return [(d.kind, d.name, d.propagation) for d in rig.store.deletes]


def fleet_store_kind(rig: Rig):
    return rig.store.kind_of(rig.fleet)


def kubernetes_node_kind():
    from tests.deployment.kubernetes_cluster import NODE

    return NODE


class InterfaceProbeTests(unittest.TestCase):
    IMAGE = "registry.example/fabric@sha256:" + "a" * 64

    def run_probe(
        self,
        tools: Mapping[str, str | None],
        hca_ports: tuple[str, ...] = (),
        counters: Mapping[str, str | None] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run the interface probe with only `tools` on the PATH, on a sysfs of `counters`.

        A None counter is a port without counter files.
        """
        with tempfile.TemporaryDirectory() as folder:
            bin_dir = Path(folder) / "bin"
            bin_dir.mkdir()
            sysfs = Path(folder) / "infiniband"
            sysfs.mkdir()
            for entry, reading in (counters or {}).items():
                device, _, port = entry.partition(":")
                counter = sysfs / device / "ports" / port / "counters" / "port_xmit_data"
                if reading is None:
                    counter.parent.parent.mkdir(parents=True)
                    continue
                counter.parent.mkdir(parents=True)
                counter.write_text(f"{reading}\n")
            for name, body in tools.items():
                path = bin_dir / name
                if body is None:
                    found = shutil.which(name)
                    assert found is not None
                    path.symlink_to(found)
                else:
                    path.write_text("#!/bin/sh\n" + body)
                    path.chmod(stat.S_IRWXU)
            script = kubernetes_target.interface_script(self.IMAGE, hca_ports)
            self.assertIn(f"{fabric.INFINIBAND}/", script)
            script = script.replace(f"{fabric.INFINIBAND}/", f"{sysfs}/")
            return subprocess.run(
                ["/bin/sh", "-c", "set -eu\n" + script],
                env={"PATH": str(bin_dir)},
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )

    def test_a_fabric_image_without_ip_fails_naming_the_tool_and_the_image(self):
        ran = self.run_probe({"tr": None, "cat": None})
        self.assertEqual(ran.returncode, 1)
        self.assertNotIn("narwhal-interfaces", ran.stdout)
        self.assertEqual(
            kubernetes_target.failure_cause(ran.stderr),
            f"the narwhal-host image {self.IMAGE} has no ip; build it with the iproute2 package",
        )

    def test_a_failed_ip_stops_the_probe_before_it_prints(self):
        ran = self.run_probe({"tr": None, "cat": None, "ip": "echo broken >&2; exit 2\n"})
        self.assertNotEqual(ran.returncode, 0)
        self.assertNotIn("narwhal-interfaces", ran.stdout)

    def test_the_probe_prints_the_addresses_on_one_line(self):
        ran = self.run_probe(
            {"tr": None, "cat": None, "ip": 'printf \'[{"ifname":\\n"fabric0"}]\\n\'\n'}
        )
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertIn('narwhal-interfaces [{"ifname":"fabric0"}]\n', ran.stdout)
        self.assertTrue(ran.stdout.endswith(f"{kubernetes_target.LISTENING_DONE}\n"))

    def test_the_probe_reads_each_hca_counter_or_says_why_it_cannot(self):
        ports = ("narwhal-test-hca0:1", "narwhal-test-hca:1")
        self.assertIn(
            "/sys/class/infiniband/narwhal-test-hca/ports/1/counters/port_xmit_data",
            kubernetes_target.interface_script(self.IMAGE, ports),
        )
        ran = self.run_probe(
            {"tr": None, "cat": None, "ip": "echo '[]'\n"},
            ports,
            counters={"narwhal-test-hca0:1": "123"},
        )
        self.assertEqual(ran.returncode, 0, ran.stderr)
        found = kubernetes_target.hca_readings(ran.stdout)
        self.assertEqual(list(found), list(ports))
        self.assertIsNone(found["narwhal-test-hca0:1"])
        self.assertIn(
            "/narwhal-test-hca/ports/1/counters/port_xmit_data", found["narwhal-test-hca:1"] or ""
        )
        self.assertEqual(
            kubernetes_target.hca_readings("narwhal-hca mlx5_0:1 123\n"), {"mlx5_0:1": None}
        )

    def test_the_probe_reports_a_port_without_counter_files_as_missing(self):
        # A node in a network namespace other than its kernel's initial one lists the port without
        # counters. A counter that reads as no number stays an error.
        ports = ("narwhal-test-hca0:1", "narwhal-test-hca1:1")
        ran = self.run_probe(
            {"tr": None, "cat": None, "ip": "echo '[]'\n"},
            ports,
            counters={"narwhal-test-hca0:1": None, "narwhal-test-hca1:1": "none"},
        )
        self.assertEqual(ran.returncode, 0, ran.stderr)
        found = kubernetes_target.hca_readings(ran.stdout)
        self.assertEqual(found["narwhal-test-hca0:1"], HCA_COUNTERS_MISSING)
        self.assertEqual(found["narwhal-test-hca1:1"], "none")


if __name__ == "__main__":
    unittest.main()
