"""The kubectl cluster client, the stub cluster and the readiness gate."""

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from narwhal.deployment import kubernetes_gate
from narwhal.deployment.kubernetes import cluster as cluster_client
from narwhal.deployment.kubernetes import jobs as kubernetes_jobs
from narwhal.deployment.kubernetes import objects
from narwhal.deployment.kubernetes import placement as kubernetes_placement
from narwhal.deployment.kubernetes.target import deployment as kubernetes_target
from narwhal.deployment.kubernetes.target import engines, gate_runs
from narwhal.deployment.spec.fleet_resource import identity as fleet_resource
from narwhal.runtime import kubernetes_api
from tests.deployment.kubernetes_cluster import (
    CONFIG_MAP,
    JOB,
    NAMESPACE,
    POD,
    Rig,
    emitted,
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
        with self.assertRaises(kubernetes_api.Unavailable):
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
        risks = kubernetes_placement.node_loss_risks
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
        self.assertEqual(kubernetes_placement.node_loss_note(two), "")

    def test_the_node_loss_note_names_a_role_that_starts_on_one_node(self):
        two = {"engine-1": "a", "engine-2": "a", "engine-3": "b", "engine-4": "b"}
        self.assertEqual(
            kubernetes_placement.placement_roles(two),
            {
                "engine-1": "prefill",
                "engine-2": "decode",
                "engine-3": "prefill",
                "engine-4": "decode",
            },
        )
        self.assertEqual(kubernetes_placement.role_loss_risks(two), [])
        self.assertEqual(kubernetes_placement.node_loss_note(two), "")
        first = {
            "engine-1": "prefill",
            "engine-2": "decode",
            "engine-3": "decode",
            "engine-4": "decode",
        }
        self.assertEqual(
            kubernetes_placement.role_loss_risks(two, first),
            ["losing node a (engine-1, engine-2) leaves no engine that starts as prefill"],
        )
        note = kubernetes_placement.node_loss_note(two, first)
        self.assertIn("a node loss can leave a role empty", note)
        self.assertIn("engine monitoring moves an engine into that role", note)
        self.assertNotIn("can stop serving", note)
        three = {"engine-1": "a", "engine-2": "b", "engine-3": "c"}
        self.assertEqual(
            kubernetes_placement.role_loss_risks(three),
            ["losing node a (engine-1) leaves no engine that starts as prefill"],
        )
        self.assertEqual(
            kubernetes_placement.role_loss_risks({"engine-1": "a", "engine-2": "b"}), []
        )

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

        def nodes(found: dict) -> kubernetes_placement.EngineNodes:
            def get(name: str) -> dict | None:
                reads.append(name)
                return found.get(name)

            roles = {"engine-1": "prefill", "engine-2": "decode"}
            return kubernetes_placement.EngineNodes.read(get, env, roles)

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
                    "schedulingGates": [{"name": engines.PLACEMENT_GATE}],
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
        self.assertEqual(kubernetes_jobs.gate_files(log), {"a.json": b"{}", "dir/b": b"x"})
        with self.assertRaisesRegex(ValueError, "truncated"):
            kubernetes_jobs.gate_files(log.rsplit("narwhal-manifest", 1)[0])
        dropped = "\n".join(line for line in log.splitlines() if " dir/b " not in line)
        with self.assertRaisesRegex(ValueError, "missing"):
            kubernetes_jobs.gate_files(dropped)
        calibration = json.dumps([{"ttft_s": 0.1 * n} for n in range(20_000)]).encode()
        log = emitted({"host/first-token-calibration.json": calibration})
        self.assertLess(len(log), len(calibration) / 4)
        self.assertTrue(log.startswith(kubernetes_gate.FILE_GZ))
        self.assertEqual(
            kubernetes_jobs.gate_files(log), {"host/first-token-calibration.json": calibration}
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
            self.assertEqual(kubernetes_jobs.gate_files(result.stdout), {"out.txt": b"hello"})
            self.assertNotIn("report", result.stdout)
            self.assertIn("exited with status 1", result.stderr)

    def test_every_job_keeps_its_output_and_status_on_the_state_volume(self):
        with tempfile.TemporaryDirectory() as folder:
            keep = Path(folder) / "jobs" / "one"
            missing = subprocess.run(
                ["sh", "-c", gate_runs._KEEP, "sh", "true"],
                env={**os.environ, gate_runs.KEEP_ENV: str(keep)},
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
                ["sh", "-c", gate_runs._KEEP, "sh", *inner],
                env={**os.environ, gate_runs.KEEP_ENV: str(keep)},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 3)
            self.assertEqual((keep / "status").read_text(), "3\n")
            log = (keep / "output.log").read_text()
            self.assertIn("said", log)
            self.assertEqual(kubernetes_jobs.gate_files(log), {"a.txt": b"kept"})
            self.assertEqual(kubernetes_jobs.gate_files(result.stdout), {"a.txt": b"kept"})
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
        refused = kubernetes_jobs.refused_check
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
        never = kubernetes_jobs.never_runs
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
