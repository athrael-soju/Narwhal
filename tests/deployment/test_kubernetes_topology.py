"""The topology, transports and model fetch a Kubernetes deployment derives."""

import base64
import contextlib
import copy
import io
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from narwhal.deployment.capacity import fabric
from narwhal.deployment.kubernetes import inputs as k8s_inputs
from narwhal.deployment.kubernetes import inputs as kubernetes_inputs
from narwhal.deployment.kubernetes import jobs as kubernetes_jobs
from narwhal.deployment.kubernetes import objects
from narwhal.deployment.kubernetes import placement as kubernetes_placement
from narwhal.deployment.kubernetes import rollout as kubernetes_rollout
from narwhal.deployment.kubernetes.graph import KUBERNETES_GRAPH
from narwhal.deployment.kubernetes.target import deployment as kubernetes_target
from narwhal.deployment.kubernetes.target import nodes as kubernetes_nodes
from narwhal.deployment.launch_engine.accelerators import HCA_COUNTERS_MISSING
from narwhal.deployment.launch_engine.plan import model_facts
from narwhal.deployment.spec.fleet_resource import identity as fleet_resource
from tests.deployment import kubernetes_cluster as cluster_kinds
from tests.deployment.fleet_objects import policy_refusals
from tests.deployment.kubernetes_cluster import (
    CONFIG_MAP,
    GPU,
    NAMESPACE,
    NODES,
    POD,
    STATEFUL_SET,
    TREE,
    unpack,
)
from tests.deployment.kubernetes_deploys import DERIVED, KubernetesTest

# The rig replaces the records that discover writes, so a test calls the method itself.
WRITE_RECORDS = kubernetes_nodes.Nodes._write_records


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
            exec(compile(kubernetes_jobs.POD_PROBE, "pod probe", "exec"), {})
        found = json.loads(output.getvalue())
        facts = model_facts(str(model_dir))
        self.assertEqual({key: found[key] for key in facts}, facts)
        self.assertEqual(found["max_model_len"], 32768)
        self.assertTrue(found["multimodal"])
        self.assertEqual(found["image_environment"], {"VLLM_ROCM_USE_AITER": "1"})


class TransportTests(unittest.TestCase):
    def env(self, nodes: tuple[str, ...], **values: str) -> dict[str, str]:
        found = {f"NARWHAL_NODE_{n}_KUBERNETES_NODE": node for n, node in enumerate(nodes, 1)}
        return {**found, **values}

    def problems(self, env: dict[str, str]) -> list[str]:
        env = kubernetes_target.target_env(env)
        return kubernetes_inputs.transport_problems(env, kubernetes_target.engine_nodes(env))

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
        self.rig.env = kubernetes_rollout.settings_env(self.rig.fleet, self.rig.settings)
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
            kubernetes_placement.recorded_engine_nodes(deployment.directory),
            {"engine-1": "gpu-a", "engine-2": "gpu-b", "engine-3": "gpu-c"},
        )
        recorded = kubernetes_placement.recorded_topology(deployment.directory)
        self.assertEqual(recorded["NARWHAL_NODE_3_GPU_IDS"], "0,1")
        addresses = [
            f"engine-{n}.{fleet_resource.ENGINE_SERVICE}.{NAMESPACE}.svc:{9000 + n}"
            for n in (1, 2, 3)
        ]
        self.assertEqual(deployment.routers.publish_sidecar_targets(), addresses)
        live = self.rig.store.get(CONFIG_MAP, NAMESPACE, objects.SIDECAR_TARGETS)
        self.assertEqual(
            json.loads(live["data"][objects.SIDECAR_TARGETS_KEY]), [{"targets": addresses}]
        )
        self.assertEqual(kubernetes_placement.recorded_engine_nodes(self.root / "none"), {})
        self.assertEqual(kubernetes_placement.recorded_topology(self.root / "none"), {})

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
            stale = json.loads((self.run / kubernetes_placement.STALE_INVENTORY_FILE).read_text())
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
        self.rig.env = kubernetes_rollout.settings_env(self.rig.fleet, self.rig.settings)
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
        self.rig.env = kubernetes_rollout.settings_env(self.rig.fleet, self.rig.settings)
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
        self.rig.env = kubernetes_rollout.settings_env(self.rig.fleet, self.rig.settings)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, self.rig.env, clear=True))

    def test_a_fleet_without_a_gpu_resource_takes_the_one_the_nodes_offer(self):
        self.without_gpu_resource()
        code, result = self.deploy("run", "--until", "discover")
        self.assertEqual(code, 0, result)
        access = json.loads(self.record_file("access", "access.json"))
        self.assertEqual(access["gpu_resource"], GPU)
        derived = self.record_file("discover", f"config/{kubernetes_placement.TOPOLOGY_ENV}")
        self.assertIn(f"{kubernetes_inputs.GPU_RESOURCE}={GPU}", derived)

    def test_the_engines_request_the_gpu_resource_access_found(self):
        self.without_gpu_resource()
        code, result = self.deploy("run", "--until", "install")
        self.assertEqual(code, 0, result)
        for entry in self.entries("prepare"):
            role = unpack(self.rig.inputs[entry["name"]])[".env"]
            self.assertIn(f"export {kubernetes_inputs.GPU_RESOURCE}={GPU}\n".encode(), role)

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
        self.rig.env = kubernetes_rollout.settings_env(self.rig.fleet, self.rig.settings)
        self.assertNotIn("NARWHAL_MODEL_TREE_SHA256", self.rig.env)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, self.rig.env, clear=True))
        code, result = self.deploy("run", "--until", "discover")
        self.assertEqual(code, 0, result)
        pin = json.loads((self.run / kubernetes_nodes.TREE_PIN_FILE).read_text())
        self.assertEqual(pin["tree_sha256"], TREE)
        derived = self.topology()["derived"]
        for n in range(1, 5):
            self.assertEqual(derived[f"NARWHAL_NODE_{n}_MODEL_TREE_SHA256"], TREE)
        self.assertEqual(self.deployment().nodes.pinned_tree(), TREE)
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
            WRITE_RECORDS(deployment.nodes, SimpleNamespace(directory=self.root), {})
        self.assertEqual(said, ["discover: " + skipped[0]])

    def test_discover_pins_no_tree_the_nodes_disagree_on(self):
        self.without_nodes(nodeCount=2)
        fleet = copy.deepcopy(self.rig.fleet)
        fleet["spec"]["engines"]["model"].pop("treeSha256")
        self.rig.fleet = self.rig.store.put(fleet)
        self.rig.env = kubernetes_rollout.settings_env(self.rig.fleet, self.rig.settings)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, self.rig.env, clear=True))
        self.trees({"gpu-b": "1" * 64})
        code, result = self.deploy("run", "--until", "discover")
        self.assertNotEqual(code, 0)
        self.assertIn("the engine nodes hold different checkpoint trees", json.dumps(result))
        self.assertFalse((self.run / kubernetes_nodes.TREE_PIN_FILE).exists())

    def test_a_discover_that_fails_after_inspecting_the_tree_pins_none(self):
        self.without_nodes(nodeCount=2)
        fleet = copy.deepcopy(self.rig.fleet)
        fleet["spec"]["engines"]["model"].pop("treeSha256")
        self.rig.fleet = self.rig.store.put(fleet)
        self.rig.env = kubernetes_rollout.settings_env(self.rig.fleet, self.rig.settings)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, self.rig.env, clear=True))
        self.rig.listening["gpu-b"] = tuple(range(8000, 8010))
        code, result = self.deploy("run", "--until", "discover")
        self.assertNotEqual(code, 0)
        self.assertIn("already in use on node gpu-b", json.dumps(result))
        self.assertFalse((self.run / kubernetes_nodes.TREE_PIN_FILE).exists())
        self.rig.listening.clear()
        self.trees({"gpu-a": "1" * 64, "gpu-b": "1" * 64})
        code, result = self.deploy("run", "--until", "discover")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.deployment().nodes.pinned_tree(), "1" * 64)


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
        self.rig.env = kubernetes_rollout.settings_env(self.rig.fleet, self.rig.settings)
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


class GraphTests(unittest.TestCase):
    def test_every_stage_is_named_as_its_ssh_counterpart(self):
        from narwhal.deployment.pipeline.deploy_graph import DEPLOY_GRAPH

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
            script = kubernetes_placement.interface_script(self.IMAGE, hca_ports)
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
            kubernetes_jobs.failure_cause(ran.stderr),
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
        self.assertTrue(ran.stdout.endswith(f"{kubernetes_placement.LISTENING_DONE}\n"))

    def test_the_probe_reads_each_hca_counter_or_says_why_it_cannot(self):
        ports = ("narwhal-test-hca0:1", "narwhal-test-hca:1")
        self.assertIn(
            "/sys/class/infiniband/narwhal-test-hca/ports/1/counters/port_xmit_data",
            kubernetes_placement.interface_script(self.IMAGE, ports),
        )
        ran = self.run_probe(
            {"tr": None, "cat": None, "ip": "echo '[]'\n"},
            ports,
            counters={"narwhal-test-hca0:1": "123"},
        )
        self.assertEqual(ran.returncode, 0, ran.stderr)
        found = kubernetes_placement.hca_readings(ran.stdout)
        self.assertEqual(list(found), list(ports))
        self.assertIsNone(found["narwhal-test-hca0:1"])
        self.assertIn(
            "/narwhal-test-hca/ports/1/counters/port_xmit_data", found["narwhal-test-hca:1"] or ""
        )
        self.assertEqual(
            kubernetes_placement.hca_readings("narwhal-hca mlx5_0:1 123\n"), {"mlx5_0:1": None}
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
        found = kubernetes_placement.hca_readings(ran.stdout)
        self.assertEqual(found["narwhal-test-hca0:1"], HCA_COUNTERS_MISSING)
        self.assertEqual(found["narwhal-test-hca1:1"], "none")
