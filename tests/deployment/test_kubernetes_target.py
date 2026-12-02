import contextlib
import copy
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
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from narwhal.deployment.capacity import cache_groups, fabric
from narwhal.deployment.kubernetes import inputs as k8s_inputs
from narwhal.deployment.kubernetes import inputs as kubernetes_inputs
from narwhal.deployment.kubernetes import jobs as kubernetes_jobs
from narwhal.deployment.kubernetes import objects
from narwhal.deployment.kubernetes import rollout as kubernetes_rollout
from narwhal.deployment.kubernetes.graph import KUBERNETES_GRAPH
from narwhal.deployment.kubernetes.target import contexts, job_shell, routers
from narwhal.deployment.kubernetes.target import deployment as kubernetes_target
from narwhal.deployment.kubernetes.target import engines as kubernetes_engines
from narwhal.deployment.kubernetes.target import nodes as kubernetes_nodes
from narwhal.deployment.launch_engine import kubernetes as launch_kubernetes
from narwhal.deployment.pipeline import target_stages
from narwhal.deployment.provision import reuse
from narwhal.deployment.spec import inputs
from narwhal.deployment.spec.fleet_env import VolumePolicy
from narwhal.deployment.spec.fleet_resource import identity as fleet_resource
from narwhal.deployment.spec.hosts import Host
from tests.deployment import fleet_files
from tests.deployment.fleet_objects import policy_refusals
from tests.deployment.kubernetes_cluster import (
    CONFIG_MAP,
    NAMESPACE,
    NODES,
    POD,
    SECRET,
    Exit,
    Rig,
    Run,
    instance_of,
    unpack,
)
from tests.deployment.kubernetes_deploys import (
    DERIVED,
    EDGES,
    ENGINES,
    JOBS,
    KubernetesTest,
    _ready,
    call,
    deletions,
    kubernetes_node_kind,
    tool,
)

ROUTER_URLS = [f"http://router-{n}.routers.{NAMESPACE}.svc.cluster.local:8000" for n in (0, 1)]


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
                f"host_http control {routers.CONTROL_SECONDS} {' '.join(ROUTER_URLS)})",
                script,
            )
            self.assertNotIn("haproxy", script)

    def _router_check(self, bases: list[str]) -> list[str]:
        deployment = self.deployment()
        sent = []
        result = kubernetes_jobs.GateResult("check", self.root / "log", "", {}, {})
        with (
            patch.object(
                deployment.gates, "gate", lambda context, gate: sent.append(gate) or result
            ),
            patch.object(deployment.routers, "router_urls", lambda: bases),
        ):
            context = SimpleNamespace(stage="router-start", directory=self.root / "attempt")
            deployment.routers._host_http(context, "readmit", "readmit", "120", "n2")  # type: ignore[arg-type]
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
        with _router(503) as standby, patch.object(routers, "CONTROL_SECONDS", 1):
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
        self.assertEqual(template["schedulingGates"], [{"name": kubernetes_engines.PLACEMENT_GATE}])
        for role, node in NODES.items():
            pod = self.rig.pods[role]
            self.assertEqual(pod["spec"]["nodeName"], node)
            self.assertNotIn("schedulingGates", pod["spec"])
            terms = pod["spec"]["affinity"]["nodeAffinity"][
                "requiredDuringSchedulingIgnoredDuringExecution"
            ]["nodeSelectorTerms"]
            self.assertEqual(terms[0]["matchFields"][0]["values"], [node])
            annotations = pod["metadata"]["annotations"]
            self.assertEqual(annotations[kubernetes_engines.ATTESTATION_PORT], "8200")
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
        with (
            patch.object(target_stages, "cache_capture", lambda backend: None),
            patch.object(target_stages, "transfer_measurement", lambda backend: object()),
            patch.object(cache_groups, "cache_capture", lambda backend: None),
            patch.object(cache_groups, "transfer_measurement", lambda backend: object()),
            patch.object(fabric, "measure_handoffs", lambda *a: (engines, peers, 4096)),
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
        context = contexts.LiveContext(self.run)
        shell = job_shell.JobShell(deployment, context)  # type: ignore[arg-type]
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
            [{"name": "example.com/other"}, {"name": kubernetes_engines.PLACEMENT_GATE}],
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
        with self.assertRaises(inputs.InputError) as raised:
            k8s_inputs.inputs(host)
        self.assertTrue(any("modelVolumeSources" in p for p in raised.exception.problems))
        allowed = VolumePolicy(sources=("hostPath",), host_path_prefixes=("/srv/models",))
        k8s_inputs.inputs(host, policy=allowed)
        with self.assertRaises(inputs.InputError):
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
    if name in (kubernetes_inputs.RUN_AS_USER, kubernetes_inputs.RUN_AS_GROUP):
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
        self.rig.env = kubernetes_rollout.settings_env(self.rig.fleet, self.rig.settings)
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
                with self.assertRaisesRegex(inputs.InputError, overlap):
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
                env = kubernetes_rollout.settings_env(fleet, self.rig.settings)
                with self.assertRaisesRegex(
                    inputs.InputError,
                    f"engine-2: its {what} lies in its UCX TCP port range",
                ):
                    k8s_inputs.inputs(env)

    def test_a_port_the_fabric_jobs_listen_on_is_refused(self):
        self.colocate({**OWN_PORTS, "engine": 5201})
        with self.assertRaisesRegex(
            inputs.InputError, "engine port holds NARWHAL_FABRIC_TEST_PORT 5201"
        ):
            k8s_inputs.inputs(self.rig.env)


class StageTimeoutTests(KubernetesTest):
    def limit(self, **stages: int) -> None:
        fleet = copy.deepcopy(self.rig.fleet)
        fleet["spec"]["timeouts"] = {"stages": stages}
        self.rig.fleet = self.rig.store.put(fleet)
        self.rig.env = kubernetes_rollout.settings_env(self.rig.fleet, self.rig.settings)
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
        self.assertLess(self.rig.store.clock() - start, kubernetes_jobs.JOB_SECONDS["profile"])
        [profile] = self.entries("profile")
        self.assertEqual(profile["deadlineSeconds"], 30)

    def test_a_limit_above_a_jobs_own_lets_the_job_run_that_long(self):
        self.limit(profile=18000)
        self.assertEqual(self.deploy("run")[0], 0)
        [profile] = self.entries("profile")
        self.assertEqual(profile["deadlineSeconds"], 18000)
        [preflight] = self.entries("preflight")
        self.assertEqual(preflight["deadlineSeconds"], kubernetes_jobs.JOB_SECONDS["preflight"])

    def test_an_engine_start_past_its_limit_ends_as_a_timeout(self):
        self.limit(**{"engine-start": 60})
        self.rig.pod_outcomes["engine-1"] = Run(ready=False)
        start = self.rig.store.clock()
        code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        self.assertEqual(self.record()["stages"]["engine-start[engine-1]"]["status"], "timeout")
        self.assertLess(self.rig.store.clock() - start, kubernetes_engines.START_SECONDS)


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
            patch.object(kubernetes_nodes.Nodes, "stop_engines"),
            patch.object(kubernetes_target.provenance, "source_digest", return_value="9" * 64),
        ):
            code, result = self.deploy("run")
        self.assertNotEqual(code, 0)
        self.assertIn("OutOfgpu.example.com/gpu", json.dumps(result))


def run_script(script: str, roots: Mapping[str, Path], tools: Path) -> subprocess.CompletedProcess:
    for prefix, root in sorted(roots.items(), key=lambda item: -len(item[0])):
        script = script.replace(prefix, str(root))
    env = {"PATH": os.pathsep.join((str(tools), "/usr/local/bin", "/usr/bin", "/bin"))}
    return subprocess.run(
        ["sh", "-c", script], env=env, capture_output=True, text=True, check=False
    )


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

        give = kubernetes_engines.Engines._give_check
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
        with self.assertRaisesRegex(kubernetes_jobs.GateFailed, "no longer the checked pod"):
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
            sorted(name for _, name in sources), sorted(target_stages.LIMITS_FILES[1:])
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
        shell = job_shell.JobShell(
            self.deployment(),
            contexts.LiveContext(self.run),  # type: ignore[arg-type]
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


def fleet_store_kind(rig: Rig):
    return rig.store.kind_of(rig.fleet)


if __name__ == "__main__":
    unittest.main()
