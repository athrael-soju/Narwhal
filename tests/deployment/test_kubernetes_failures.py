"""How a Kubernetes deployment reports node loss, API failures and stalled stages."""

import contextlib
import copy
import json
import os
import re
import subprocess
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

from narwhal.deployment.kubernetes import jobs as kubernetes_jobs
from narwhal.deployment.kubernetes import objects
from narwhal.deployment.kubernetes import placement as kubernetes_placement
from narwhal.deployment.kubernetes import rollout as kubernetes_rollout
from narwhal.deployment.kubernetes.target import contexts, engines, gate_runs
from narwhal.deployment.kubernetes.target import deployment as kubernetes_target
from narwhal.deployment.kubernetes.target import nodes as kubernetes_nodes
from narwhal.deployment.pipeline.runner.contract import Interrupted
from tests.deployment import kubernetes_cluster as cluster_kinds
from tests.deployment.kubernetes_cluster import (
    CONFIG_MAP,
    GPU,
    JOB,
    NAMESPACE,
    NODES,
    POD,
    STATEFUL_SET,
    Evict,
    Reject,
    Wait,
)
from tests.deployment.kubernetes_deploys import (
    EDGES,
    ENGINES,
    JOBS,
    KubernetesTest,
    _ready,
    kubernetes_node_kind,
)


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
        context = contexts.LiveContext(self.run)
        gate = kubernetes_jobs.Gate(
            "fabric-probe", "gpu-b-probe", ["sh", "-c", "true"], node="gpu-b", plain=True
        )
        start = self.rig.store.clock()
        with self.assertRaisesRegex(kubernetes_placement.NodeLost, "node gpu-b is Ready Unknown"):
            deployment.gates.gate(context, gate)
        self.assertLess(self.rig.store.clock() - start, kubernetes_jobs.JOB_SECONDS["fabric-probe"])
        self.rig.settle()
        [made] = [entry for entry in self.rig.created if entry.get("node") == "gpu-b"][-1:]
        self.assertIsNone(self.rig.store._objects[JOB].get((NAMESPACE, made["name"])))
        self.assertTrue(issubclass(kubernetes_placement.NodeLost, Interrupted))

    def test_a_live_check_in_a_later_pass_replaces_the_log_its_job_name_left(self):
        self.assertEqual(self.deploy("run")[0], 0)
        gate = kubernetes_jobs.Gate(
            "fabric-probe", "gpu-b-probe", ["sh", "-c", "true"], node="gpu-b", plain=True
        )
        first = self.deployment().gates.gate(contexts.LiveContext(self.run), gate)
        self.rig.listening["gpu-b"] = (8001,)
        again = self.deployment().gates.gate(contexts.LiveContext(self.run), gate)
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
        self.assertLess(self.rig.store.clock() - start, gate_runs.GONE_SECONDS)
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
        stale = json.loads((self.run / kubernetes_placement.STALE_INVENTORY_FILE).read_text())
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
        self.rig.env = kubernetes_rollout.settings_env(self.rig.fleet, self.rig.settings)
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
        self.assertLess(self.rig.store.clock() - start, engines.START_SECONDS)
        self.set_ready("gpu-b", "True")
        code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.record()["stages"]["engine-start[engine-2]"]["status"], "passed")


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
        job = kubernetes_jobs.stamp(objects.job(deployment.fleet(), gate), None)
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
        self.assertNotIn(kubernetes_placement.ENGINES_STOPPED, result["errors"][0]["message"])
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
        self.assertTrue(message.endswith(kubernetes_placement.ENGINES_STOPPED), message)
        self.assertEqual(len(self.discovery_jobs()), 2 + 2 * kubernetes_nodes.DISCOVERY_TRIES)
        self.assertFalse(self.serving())

    def test_the_stage_time_limit_bounds_the_tries(self):
        limit = kubernetes_jobs.JOB_SECONDS["discovery"]
        with patch.dict(os.environ, {"NARWHAL_STAGE_DISCOVER_TIMEOUT_SECONDS": str(limit)}):
            code, result = self.upgrade(self.pull_fails)
        self.assertEqual(code, 4, result)
        self.assertEqual(len(self.discovery_jobs()), 2 + 2)

    def test_a_rejection_is_not_tried_again(self):
        code, result = self.upgrade(lambda: setattr(self.rig, "fail_kind", "discovery"))
        self.assertEqual(code, 1, result)
        self.assertEqual(len(self.discovery_jobs()), 2 + 2)
        self.assertIn(kubernetes_placement.ENGINES_STOPPED, result["errors"][0]["message"])

    def test_a_first_discovery_that_fails_stopped_no_engines(self):
        self.rig.fail_kind = "discovery"
        code, result = self.deploy("run")
        self.assertEqual(code, 1, result)
        self.assertNotIn(kubernetes_placement.ENGINES_STOPPED, result["errors"][0]["message"])

    def set_ready(self, name: str, status: str) -> None:
        node = copy.deepcopy(self.rig.store.get(cluster_kinds.NODE, None, name))
        node["status"]["conditions"] = [
            {"type": "Ready", "status": status, "lastTransitionTime": "2026-11-28T20:28:33Z"}
        ]
        self.rig.store.put(node)

    def stopped_markers(self) -> list[Path]:
        return sorted(
            self.run.glob(f"stages/discover/*/{kubernetes_placement.ENGINES_STOPPED_FILE}")
        )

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
        self.assertIsNone(kubernetes_placement.engines_stopped_at(self.run))
        self.set_ready("gpu-b", "True")
        with patch.object(kubernetes_target.provenance, "source_digest", return_value="9" * 64):
            code, result = self.deploy("run")
        self.assertEqual(code, 0, result)
        self.assertIn("StatefulSet", {d.kind for d in self.rig.store.deletes})
        self.assertEqual(len(self.stopped_markers()), 1)
        self.assertIsNotNone(kubernetes_placement.engines_stopped_at(self.run))

    def test_a_lost_node_that_still_holds_an_engine_pod_holds_discover(self):
        self.assertEqual(self.deploy("run")[0], 0)
        deployment = self.deployment()
        cluster = deployment.cluster()
        deployment.nodes._nodes_hold(cluster, ["gpu-a"])
        self.set_ready("gpu-b", "Unknown")
        with self.assertRaisesRegex(
            kubernetes_placement.NodeLost,
            "discover cannot run: node gpu-b is Ready Unknown since 2026-11-28T20:28:33Z and "
            "holds the engine pod engine-2. .* delete its Node object once you know the node "
            "is off, and take its engines out of spec.engines.nodes",
        ):
            deployment.nodes._nodes_hold(cluster, ["gpu-a"])
        self.rig.store.remove(cluster_kinds.NODE, None, "gpu-b")
        deployment.nodes._nodes_hold(cluster, ["gpu-a"])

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
        stop = kubernetes_nodes.Nodes.stop_engines

        def lose_a_node_then_stop(nodes, cluster, stopped=None):
            self.set_ready("gpu-b", "Unknown")
            return stop(nodes, cluster, stopped)

        patched = patch.object(kubernetes_nodes.Nodes, "stop_engines", lose_a_node_then_stop)
        self.addCleanup(patched.stop)
        code, result = self.upgrade(patched.start)
        self.assertNotEqual(code, 0, result)
        message = result["errors"][0]["message"]
        self.assertIn("the engine pods was not deleted within", message)
        self.assertTrue(message.endswith(kubernetes_placement.ENGINES_STOPPED), message)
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
            return log(entry).replace(kubernetes_placement.LISTENING_DONE + "\n", "")

        with patch.object(self.rig, "log", unread):
            code, result = self.deploy("run")
        self.assertEqual(code, 4, result)
        self.assertIn("did not report the node's listening ports", result["errors"][0]["message"])

    def test_the_probe_reads_the_listening_sockets_of_its_node(self):
        script = kubernetes_placement.LISTENING_SCRIPT.replace("/proc/net/tcp6", "tcp6").replace(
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
                f"{kubernetes_placement.LISTENING} 1FA4",
                f"{kubernetes_placement.LISTENING} 4E34",
                kubernetes_placement.LISTENING_DONE,
            ],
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
            kubernetes_jobs.failure_cause(report),
            "n1 HCA mlx5_0:1 counters are unreadable; n2 HCA mlx5_1:1 counters are unreadable",
        )
        named = (
            "narwhal-host: the ib_write_bw server exited\nnarwhal-gate: sh exited with status 1\n"
        )
        self.assertEqual(kubernetes_jobs.failure_cause(named), "the ib_write_bw server exited")
        self.assertEqual(
            kubernetes_jobs.failure_cause("noise\nnarwhal-gate: sh exited with status 4\n"),
            "sh exited with status 4",
        )
        self.assertIsNone(kubernetes_jobs.failure_cause("noise\n"))

    def test_a_tool_that_failed_is_named_by_its_last_error_line_bounded(self):
        output = (
            "copying the calibration\n"
            "cp: cannot stat '/narwhal-state/deploy/r/x.json': No such file or directory\n"
            "narwhal-file-gz state/fleet.json H4sI\n"
            'narwhal-manifest {"state/fleet.json": {}}\n'
            "narwhal-gate: sh exited with status 1\n"
        )
        self.assertEqual(
            kubernetes_jobs.failure_cause(output),
            "cp: cannot stat '/narwhal-state/deploy/r/x.json': No such file or directory "
            "(sh exited with status 1)",
        )
        long = "tar: error: " + "x" * 1000 + "\nnarwhal-gate: sh exited with status 2\n"
        cause = kubernetes_jobs.failure_cause(long)
        assert cause is not None
        self.assertTrue(cause.endswith("... (sh exited with status 2)"), cause)
        self.assertLessEqual(len(cause), kubernetes_jobs.TOOL_LINE_CHARS + 30)
        secret = "wget: unable to fetch https://user:hunter2@host/x?token=abc\n"
        cause = kubernetes_jobs.failure_cause(secret + "narwhal-gate: sh exited with status 1")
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
                cause = kubernetes_jobs.failure_cause(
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
            kubernetes_jobs.failure_cause(output),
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
            kubernetes_jobs.failure_cause(output),
            "PermissionError: [Errno 13] Permission denied: '/narwhal-state/engines/x'",
        )

    def test_unreadable_gate_json_names_the_gates_last_lines(self):
        output = "sh: 2: ip: not found\nnarwhal-interfaces \nnarwhal-port-in-use 0035\n"
        result = kubernetes_jobs.GateResult("probe-1", Path("/tmp/log"), output, {}, {})
        with self.assertRaises(kubernetes_jobs.GateFailed) as raised:
            kubernetes_jobs.gate_json(result, "", "interface list", "node-a")
        message = str(raised.exception)
        self.assertIn("node-a: Job probe-1 exited 4: its interface list is no JSON", message)
        self.assertIn("last lines: sh: 2: ip: not found | narwhal-interfaces", message)
        self.assertNotIn("narwhal-gate", message)
        with self.assertRaisesRegex(kubernetes_jobs.GateOutputError, "last lines: oops"):
            kubernetes_jobs.gate_files("oops\nnarwhal-manifest {not json\n")

    def test_a_failure_names_the_fleet_fields_not_the_ssh_variables(self):
        error = ValueError(
            "Set NARWHAL_RDMA_GID_INDEX or NARWHAL_NODE_2_RDMA_GID_INDEX to the GID index "
            "engine-2 uses on mlx5_0:1"
        )
        kubernetes_jobs.name_fields(error)
        self.assertEqual(
            str(error),
            "Set spec.engines.nodes[1].rdma.gidIndex to the GID index engine-2 uses on mlx5_0:1",
        )
        error = ValueError(
            "engine-1: set NARWHAL_TRANSFER_DEVICES or NARWHAL_NODE_1_TRANSFER_DEVICES to the "
            "RDMA device paths; NARWHAL_ENGINE_PORT, NARWHAL_NODE_1_KUBERNETES_NODE and "
            "NARWHAL_KUBERNETES_SIDECAR_USER"
        )
        kubernetes_jobs.name_fields(error)
        self.assertEqual(
            str(error),
            "engine-1: set the spec.engines.launch entry NARWHAL_TRANSFER_DEVICES or "
            "NARWHAL_NODE_1_TRANSFER_DEVICES to the RDMA device paths; spec.engines.ports.engine, "
            "spec.engines.nodes[0].node and NARWHAL_KUBERNETES_SIDECAR_USER",
        )
