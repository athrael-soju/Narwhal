import contextlib
import copy
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from narwhal.deployment import kubernetes_controller
from narwhal.deployment.kubernetes import cluster as cluster_client
from narwhal.deployment.kubernetes import jobs as kubernetes_jobs
from narwhal.deployment.kubernetes import objects
from narwhal.deployment.kubernetes import placement as kubernetes_placement
from narwhal.deployment.kubernetes.controller import controller as fleet_controller
from narwhal.deployment.kubernetes.controller import log, passes, reconcile
from narwhal.deployment.kubernetes.controller import publish as controller_publish
from narwhal.deployment.kubernetes.controller import settings as controller_settings
from narwhal.deployment.kubernetes.controller.controller import Controller
from narwhal.deployment.kubernetes.controller.settings import Settings
from narwhal.deployment.kubernetes.target import deployment
from narwhal.deployment.kubernetes.target import deployment as kubernetes_target
from narwhal.deployment.spec import fleet_env
from narwhal.deployment.spec.fleet_resource import identity as fleet_resource
from narwhal.observability.metrics.deployment import read_status, render_deployment
from narwhal.runtime import kubernetes_lease
from tests.deployment.controllers import JOBS, ControllerTest
from tests.deployment.kubernetes_cluster import (
    CONFIG_MAP,
    CRD,
    LEASE,
    NAMESPACE,
    NODE,
    POD,
)
from tools.maintenance import chart_live

EDGES = ("gpu-a-to-gpu-b", "gpu-b-to-gpu-a")


class ReconcileTests(ControllerTest):
    def test_a_fleet_reaches_ready_and_serving_and_a_resync_changes_nothing(self):
        controller = self.ready()
        status = self.status()
        self.assertEqual(self.rig.kinds, JOBS)
        self.assertTrue(status["serving"])
        self.assertEqual(status["engines"], "2/2")
        self.assertEqual(status["stage"], "router-start")
        self.assertEqual(status["observedGeneration"], self.fleet()["metadata"]["generation"])
        for kind in (fleet_resource.RECONCILING, fleet_resource.STALLED, fleet_resource.STOPPED):
            self.assertEqual(self.condition(kind)["status"], "False", kind)
        profile = self.condition(fleet_resource.stage_condition("profile"))
        self.assertEqual((profile["status"], profile["reason"]), ("True", "Passed"))
        self.assertEqual(profile["message"], "ran because: no attempt yet")
        self.assertEqual(status["stages"]["engine-start"]["passed"], 2)
        self.assertEqual(status["stages"]["engine-start"]["total"], 2)
        self.assertIn("lastPassedTime", status["stages"]["router-start"])
        self.assertEqual(oct(self.directory().stat().st_mode & 0o777), "0o700")
        created = len(self.rig.created)
        since = len(self.rig.requests)
        self.store.clock.advance(fleet_controller.RESYNC_SECONDS)
        self.assertTrue(controller.informer.resync())
        self.assertEqual(self.work(controller), 1)
        self.assertEqual(self.rig.created[created:], [])
        self.assertEqual([w for w in self.writes(since) if w[2] != "leases"], [])

    def test_each_pass_lists_the_engines_sidecars_for_the_charts_prometheus(self):
        controller = self.ready()
        [found] = [
            obj
            for obj in self.derived()
            if obj["kind"] == "ConfigMap" and obj["metadata"]["name"] == objects.SIDECAR_TARGETS
        ]
        [listed] = json.loads(found["data"][objects.SIDECAR_TARGETS_KEY])
        self.assertEqual(len(listed["targets"]), 2)
        self.assertEqual(found["metadata"]["labels"][objects.COMPONENT_LABEL], objects.ENGINE)
        for n, address in enumerate(listed["targets"], start=1):
            host, port = address.rsplit(":", 1)
            self.assertEqual(host, f"engine-{n}.{fleet_resource.ENGINE_SERVICE}.{NAMESPACE}.svc")
            pod = self.store.get(POD, NAMESPACE, f"engine-{n}")
            self.assertEqual(pod["metadata"]["annotations"][fleet_resource.ATTESTATION_PORT], port)
        since = len(self.rig.requests)
        self.store.clock.advance(fleet_controller.RESYNC_SECONDS)
        self.assertTrue(controller.informer.resync())
        self.work(controller)
        self.assertEqual([w for w in self.writes(since) if w[2] == "configmaps"], [])

    def test_each_pass_gives_the_routers_the_deployment_status_they_export(self):
        controller = self.ready()
        [found] = [
            obj
            for obj in self.derived()
            if obj["kind"] == "ConfigMap" and obj["metadata"]["name"] == objects.DEPLOYMENT_STATUS
        ]
        text = found["data"][objects.DEPLOYMENT_STATUS_KEY]
        document = json.loads(text)
        [router] = [
            obj
            for obj in self.derived()
            if obj["kind"] == "StatefulSet" and obj["metadata"]["name"] == objects.ROUTER_SET
        ]
        [container] = router["spec"]["template"]["spec"]["containers"]
        path = container["command"][container["command"].index("--deployment-status") + 1]
        mounted = self.root / Path(path).name
        mounted.write_text(text)
        series = "\n".join(render_deployment(read_status(mounted)))
        self.assertEqual((document["target"], document["fleet"]), ("kubernetes", "narwhal"))
        self.assertEqual(document["run_id"], self.record()["run_id"])
        self.assertIsNotNone(document["last_passed_at"])
        for stage in ("discover", "fabric-edge", "router-start"):
            self.assertRegex(
                series, rf'narwhal_deployment_stage_state{{stage="{stage}",.*state="passed"}} 1'
            )
        for edge in ("gpu-a-to-gpu-b", "gpu-b-to-gpu-a"):
            self.assertIn(f'narwhal_fabric_edge_measured_gbps{{edge="{edge}"}} 100', series)
            self.assertIn(f'narwhal_fabric_edge_budget_gbps{{edge="{edge}"}} 12.5', series)
        for iid in ("n1", "n2"):
            self.assertIn(
                f'narwhal_engine_attestation_generation_info{{iid="{iid}",generation="binding"}}',
                series,
            )
        self.assertIn("narwhal_deployment_last_passed_timestamp_seconds", series)
        since = len(self.rig.requests)
        self.store.clock.advance(fleet_controller.RESYNC_SECONDS)
        self.assertTrue(controller.informer.resync())
        self.work(controller)
        self.assertEqual([w for w in self.writes(since) if w[2] == "configmaps"], [])
        self.rig.fail_kind = "preflight"
        self.edit({"slo": {"ttftS": "5"}})
        self.work(controller)
        live = self.store.get(CONFIG_MAP, NAMESPACE, objects.DEPLOYMENT_STATUS)
        states = {
            s["stage"]: s["state"]
            for s in json.loads(live["data"][objects.DEPLOYMENT_STATUS_KEY])["stages"]
        }
        self.assertEqual(states["preflight"], "failed")
        self.assertEqual(
            json.loads(live["data"][objects.DEPLOYMENT_STATUS_KEY])["last_passed_at"],
            document["last_passed_at"],
        )

    def test_a_lost_engine_node_shows_in_the_status_and_in_what_the_routers_export(self):
        controller = self.ready()
        held = self.condition(fleet_resource.ENGINE_NODES_READY)
        self.assertEqual((held["status"], held["reason"]), ("True", "NodesReady"), held)
        self.assertIn("a node loss can stop serving", held["message"])
        node = self.store.get(NODE, None, "gpu-b")
        since = "2026-11-27T11:00:00Z"
        node["status"]["conditions"] = [
            {"type": "Ready", "status": "Unknown", "lastTransitionTime": since}
        ]
        self.store.put(node)
        self.store.clock.advance(fleet_controller.RESYNC_SECONDS)
        self.assertTrue(controller.informer.resync())
        self.work(controller)
        lost = self.condition(fleet_resource.ENGINE_NODES_READY)
        self.assertEqual((lost["status"], lost["reason"]), ("False", "NodeNotReady"), lost)
        self.assertIn(f"node gpu-b is Ready Unknown since {since}, with engine-2", lost["message"])
        self.assertIn("1 of 2 engines are on Ready nodes", lost["message"])
        live = self.store.get(CONFIG_MAP, NAMESPACE, objects.DEPLOYMENT_STATUS)
        document = json.loads(live["data"][objects.DEPLOYMENT_STATUS_KEY])
        self.assertEqual(
            document["engine_nodes"],
            [
                {"iid": "n1", "node": "gpu-a", "ready": True},
                {"iid": "n2", "node": "gpu-b", "ready": False},
            ],
        )
        mounted = self.root / objects.DEPLOYMENT_STATUS_KEY
        mounted.write_text(live["data"][objects.DEPLOYMENT_STATUS_KEY])
        series = render_deployment(read_status(mounted))
        self.assertIn('narwhal_deployment_engine_node_ready{iid="n2",node="gpu-b"} 0', series)
        self.assertIn('narwhal_deployment_engine_node_ready{iid="n1",node="gpu-a"} 1', series)
        node = self.store.get(NODE, None, "gpu-b")
        node["status"]["conditions"] = [{"type": "Ready", "status": "True"}]
        self.store.put(node)
        self.store.clock.advance(fleet_controller.RESYNC_SECONDS)
        self.assertTrue(controller.informer.resync())
        self.work(controller)
        self.assertEqual(self.condition(fleet_resource.ENGINE_NODES_READY)["status"], "True")
        live = self.store.get(CONFIG_MAP, NAMESPACE, objects.DEPLOYMENT_STATUS)
        rows = json.loads(live["data"][objects.DEPLOYMENT_STATUS_KEY])["engine_nodes"]
        self.assertTrue(all(row["ready"] for row in rows), rows)

    def test_a_node_loss_keeps_the_controller_reconciling_and_ready_honest(self):
        controller = self.ready()
        observed = {edge: self.rig.calls[f"observe[{edge}]"] for edge in EDGES}
        node = self.store.get(NODE, None, "gpu-b")
        node["status"]["conditions"] = [
            {"type": "Ready", "status": "Unknown", "lastTransitionTime": "2026-11-28T20:28:33Z"}
        ]
        self.store.put(node)
        created = len(self.rig.created)
        self.age_links()
        self.store.clock.advance(fleet_controller.RESYNC_SECONDS)
        started = self.store.clock()
        self.assertTrue(controller.informer.resync())
        self.assertEqual(self.work(controller), 1)
        self.assertLess(self.store.clock() - started, kubernetes_jobs.JOB_SECONDS["fabric-probe"])
        self.assertEqual([e for e in self.rig.created[created:] if e.get("node") == "gpu-b"], [])
        self.assertEqual({edge: self.rig.calls[f"observe[{edge}]"] for edge in EDGES}, observed)
        status = self.status()
        ready = self.condition(fleet_resource.READY)
        reconciling = self.condition(fleet_resource.RECONCILING)
        self.assertEqual((ready["status"], ready["reason"]), ("False", "EngineNodeNotReady"))
        self.assertIn("node gpu-b is Ready Unknown", ready["message"])
        self.assertEqual(
            (reconciling["status"], reconciling["reason"]), ("True", "EngineNodeNotReady")
        )
        self.assertEqual(self.condition(fleet_resource.STALLED)["status"], "False")
        self.assertTrue(status["serving"])
        self.assertEqual(status["engines"], "1/2")
        self.store.clock.advance(fleet_controller.RESYNC_SECONDS)
        self.assertTrue(controller.informer.resync())
        self.assertEqual(self.work(controller), 1)
        self.assertEqual(self.condition(fleet_resource.READY)["reason"], "EngineNodeNotReady")
        for edge in EDGES:
            self.assertNotIn("link", self.record()["stages"][f"fabric-edge[{edge}]"]["observed_at"])
        node = self.store.get(NODE, None, "gpu-b")
        node["status"]["conditions"] = [{"type": "Ready", "status": "True"}]
        self.store.put(node)
        self.store.clock.advance(fleet_controller.RESYNC_SECONDS)
        self.assertTrue(controller.informer.resync())
        self.work(controller)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True", self.status())
        self.assertEqual(self.status()["engines"], "2/2")
        for edge in EDGES:
            self.assertEqual(self.rig.calls[f"observe[{edge}]"], observed[edge] + 1)

    def engine_pods(self) -> list[str]:
        return sorted(
            pod["metadata"]["name"]
            for pod in self.store.live(POD, NAMESPACE)
            if pod["metadata"]["name"].startswith("engine-")
            and not pod["metadata"].get("deletionTimestamp")
        )

    def test_a_new_release_while_a_node_is_lost_keeps_the_engines_serving(self):
        controller = self.ready()
        self.set_ready("gpu-b", "Unknown")
        self.resync(controller)
        with patch.object(kubernetes_target.provenance, "source_digest", return_value="9" * 64):
            for _ in range(2):
                self.resync(controller)
                self.assertEqual(self.engine_pods(), ["engine-1", "engine-2"])
                self.assertEqual(self.record()["stages"]["discover"]["status"], "interrupted")
                reconciling = self.condition(fleet_resource.RECONCILING)
                self.assertEqual(
                    (reconciling["status"], reconciling["reason"]), ("True", "Retrying")
                )
                self.assertIn(
                    "discover cannot run: node gpu-b is Ready Unknown", reconciling["message"]
                )
                self.assertEqual(self.condition(fleet_resource.STALLED)["status"], "False")
                status = self.status()
                self.assertTrue(status["serving"])
                self.assertEqual(status["engines"], "1/2")
            self.set_ready("gpu-b", "True")
            self.resync(controller)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True", self.status())
        self.assertEqual(self.status()["engines"], "2/2")
        self.assertTrue(self.status()["serving"])

    def test_a_deleted_node_of_a_fleet_that_names_it_stalls_at_access_with_the_engines_up(self):
        controller = self.ready()
        self.store.remove(NODE, None, "gpu-b")
        self.resync(controller)
        with patch.object(kubernetes_target.provenance, "source_digest", return_value="9" * 64):
            self.resync(controller)
            self.assertEqual(self.record()["stages"]["discover"]["status"], "interrupted")
            self.assertIn(
                "discover cannot run: node gpu-b is gone from the cluster",
                self.condition(fleet_resource.RECONCILING)["message"],
            )
            self.resync(controller)
        stalled = self.condition(fleet_resource.STALLED)
        self.assertEqual((stalled["status"], stalled["reason"]), ("True", "StageFailed"))
        self.assertIn(
            "the cluster has no node gpu-b for engine-2: take engine-2 out of "
            "spec.engines.nodes, or bring the node back",
            stalled["message"],
        )
        self.assertEqual(self.record()["stages"]["access"]["attempt"], 2)
        self.assertIn("engine-1", self.engine_pods())
        self.assertTrue(self.status()["serving"])

    def test_the_status_says_nothing_serves_from_discover_s_stop_until_the_routers_start(self):
        controller = self.ready()
        seen: list[tuple[str, bool, str, tuple[str, ...]]] = []
        publish = controller_publish.Publisher._publish_now

        def published(inner, *args, **kwargs):
            publish(inner, *args, **kwargs)
            status = self.status()
            row = (status["stage"], status["serving"], status["engines"], tuple(self.engine_pods()))
            if not seen or seen[-1] != row:
                seen.append(row)

        with (
            patch.object(controller_publish.Publisher, "_publish_now", published),
            patch.object(kubernetes_target.provenance, "source_digest", return_value="9" * 64),
        ):
            self.resync(controller)
        stages = [row[0] for row in seen]
        stopped = next(at for at, row in enumerate(seen) if not row[3])
        self.assertEqual(seen[stopped][0], "discover")
        self.assertTrue(all(row[1] for row in seen[:stopped]), seen)
        self.assertEqual([row for row in seen[stopped:-1] if row[1]], [], seen)
        self.assertEqual(seen[stopped][2], "0/2")
        before_check = [row for row in seen[stopped:] if row[0] in ("discover", "engine-start")]
        self.assertEqual({row[2] for row in before_check}, {"0/2"}, seen)
        self.assertIn("router-start", stages)
        self.assertEqual(seen[-1], ("router-start", True, "2/2", ("engine-1", "engine-2")))

    def hold(self, engines: dict[str, str], epoch_offset: int = 0) -> None:
        lease = copy.deepcopy(self.store.get(LEASE, NAMESPACE, objects.ROUTER_LEASE))
        annotations = lease["metadata"].setdefault("annotations", {})
        epoch = lease["spec"]["leaseTransitions"] + epoch_offset
        annotations[kubernetes_lease.HELD] = json.dumps({"epoch": epoch, "engines": engines})
        if not engines:
            del annotations[kubernetes_lease.HELD]
        self.store.put(lease)

    def resync(self, controller: Controller) -> None:
        self.store.clock.advance(fleet_controller.RESYNC_SECONDS)
        self.assertTrue(controller.informer.resync())
        self.work(controller)

    def set_ready(self, name: str, status: str) -> None:
        node = self.store.get(NODE, None, name)
        node["status"]["conditions"] = [
            {"type": "Ready", "status": status, "lastTransitionTime": "2026-11-28T20:28:33Z"}
        ]
        self.store.put(node)

    def logged(self, controller: Controller) -> list[str]:
        with self.assertLogs("narwhal.kubernetes_controller", "INFO") as logged:
            self.resync(controller)
        return [record.getMessage() for record in logged.records]

    def test_a_node_loss_and_its_return_are_logged_and_quiet_passes_are_counted(self):
        controller = self.ready()
        self.set_ready("gpu-b", "Unknown")
        self.age_links()
        lines = self.logged(controller)
        self.assertTrue(
            any(
                line.startswith("engine node gpu-b is Ready Unknown since 2026-11-28T20:28:33Z")
                and line.endswith("engine-2 serve nothing until it returns")
                for line in lines
            ),
            lines,
        )
        self.assertTrue(any(line.startswith("pass of generation 1 from ") for line in lines))
        for edge in EDGES:
            self.assertIn(
                f"link[{edge}] held, not observed: node gpu-b is Ready Unknown since "
                "2026-11-28T20:28:33Z; the first pass after the node returns observes it",
                lines,
            )
        with self.assertNoLogs("narwhal.kubernetes_controller", "INFO"):
            self.resync(controller)
            self.resync(controller)
        self.store.clock.advance(fleet_controller.HEARTBEAT_SECONDS)
        [heartbeat] = self.logged(controller)
        self.assertTrue(heartbeat.startswith("3 passes of generation 1 since the last line"))
        self.assertIn("held, not observed: node gpu-b", heartbeat)
        self.set_ready("gpu-b", "True")
        lines = self.logged(controller)
        self.assertIn("engine node gpu-b is Ready again", lines)
        self.assertTrue(any(line.endswith(": passed") for line in lines), lines)
        self.assertFalse(any("held, not observed" in line for line in lines), lines)

    def test_a_retried_failure_is_logged_when_it_changes_not_on_every_pass(self):
        controller = self.ready()
        with (
            patch.object(controller.reconciler, "_reconcile", side_effect=OSError("disk gone")),
            self.assertLogs("narwhal.kubernetes_controller", "INFO") as logged,
        ):
            self.resync(controller)
        [error] = [r for r in logged.records if r.levelname == "ERROR"]
        self.assertIn("failed; trying again", error.getMessage())
        self.assertIsNotNone(error.exc_info)
        self.assertTrue(
            any(r.getMessage().endswith("retrying: OSError: disk gone") for r in logged.records)
        )
        with (
            patch.object(controller.reconciler, "_reconcile", side_effect=OSError("disk gone")),
            self.assertNoLogs("narwhal.kubernetes_controller", "INFO"),
        ):
            self.resync(controller)

    def test_engines_the_routers_hold_out_leave_the_fleet_not_ready_and_uncounted(self):
        controller = self.ready()
        why = "blocked: fabric n2->n1: EngineError: decode leg failed (504)"
        self.hold({"n2": why})
        self.resync(controller)
        ready = self.condition(fleet_resource.READY)
        self.assertEqual((ready["status"], ready["reason"]), ("False", "EnginesHeld"))
        self.assertIn(f"the routers hold n2 out of placement: n2 {why}", ready["message"])
        self.assertEqual(self.status()["engines"], "1/2")
        self.assertTrue(self.status()["serving"])
        self.assertEqual(self.condition(fleet_resource.RECONCILING)["status"], "False")
        self.assertEqual(self.condition(fleet_resource.STALLED)["status"], "False")
        self.hold({"n2": why}, epoch_offset=-1)
        self.resync(controller)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True")
        self.hold({"n2": why})
        self.resync(controller)
        self.assertEqual(self.condition(fleet_resource.READY)["reason"], "EnginesHeld")
        self.hold({})
        self.resync(controller)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True", self.status())
        self.assertEqual(self.status()["engines"], "2/2")

    def test_a_failed_stage_stalls_the_fleet_until_an_edit_or_a_new_request(self):
        self.rig.fail_kind = "preflight"
        controller = self.leader()
        with self.assertLogs(log.log, "WARNING") as logged:
            self.work(controller)
        self.assertTrue(
            any("stalled: preflight failed" in line for line in logged.output), logged.output
        )
        stalled = self.condition(fleet_resource.STALLED)
        self.assertEqual((stalled["status"], stalled["reason"]), ("True", "StageFailed"))
        self.assertIn("preflight failed", stalled["message"])
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "False")
        self.assertEqual(self.condition(fleet_resource.RECONCILING)["status"], "False")
        preflight = self.condition(fleet_resource.stage_condition("preflight"))
        self.assertEqual((preflight["status"], preflight["reason"]), ("False", "Failed"))
        self.assertIn("the check rejected the engine", preflight["message"])
        self.assertEqual(self.status()["stage"], "preflight")
        self.store.clock.advance(fleet_controller.RESYNC_SECONDS)
        self.assertTrue(controller.informer.resync())
        jobs = len(self.rig.kinds)
        self.assertEqual(self.work(controller), 1)
        self.assertEqual(self.rig.kinds[jobs:], [])
        self.annotate({fleet_resource.REQUESTED_AT: "2026-11-28T10:00:00Z"})
        self.work(controller)
        self.assertEqual(self.rig.kinds.count("preflight"), 2)
        self.assertEqual(self.condition(fleet_resource.STALLED)["status"], "True")
        self.rig.fail_kind = None
        self.edit({"slo": {"ttftS": "5"}})
        self.work(controller)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True", self.status())
        self.assertEqual(self.condition(fleet_resource.STALLED)["status"], "False")
        self.assertFalse((self.directory() / reconcile.STALL_FILE).exists())

    def test_a_run_up_to_an_earlier_stage_names_that_stage_not_one_an_earlier_pass_failed(self):
        self.rig.fail_kind = "preflight"
        controller = self.leader()
        self.work(controller)
        self.rig.fail_kind = None
        self.edit({"until": "fleet-limits"})
        self.work(controller)
        ready = self.condition(fleet_resource.READY)
        self.assertEqual((ready["status"], ready["reason"]), ("True", "Passed"))
        self.assertEqual(
            ready["message"],
            "every stage up to fleet-limits passed; spec.until stops the run there, before "
            f"{deployment.LAST_STAGE}",
        )
        self.assertEqual(self.status()["stage"], "fleet-limits")
        preflight = self.condition(fleet_resource.stage_condition("preflight"))
        self.assertEqual(preflight["status"], "False")
        self.assertTrue(
            preflight["message"].endswith("from an earlier pass; spec.until stops at fleet-limits"),
            preflight["message"],
        )

    def test_a_failed_discover_after_a_new_release_says_the_fleet_is_down(self):
        controller = self.ready()
        self.rig.fail_kind = "discovery"
        with patch.object(kubernetes_target.provenance, "source_digest", return_value="9" * 64):
            self.store.clock.advance(fleet_controller.RESYNC_SECONDS)
            self.assertTrue(controller.informer.resync())
            self.work(controller)
            for _ in range(2):
                stalled = self.condition(fleet_resource.STALLED)
                self.assertEqual((stalled["status"], stalled["reason"]), ("True", "StageFailed"))
                self.assertIn("discover failed", stalled["message"])
                self.assertTrue(
                    stalled["message"].endswith(kubernetes_placement.ENGINES_STOPPED),
                    stalled["message"],
                )
                ready = self.condition(fleet_resource.READY)
                self.assertEqual(
                    (ready["status"], ready["reason"]),
                    ("False", fleet_controller.ENGINES_STOPPED),
                )
                self.assertFalse(self.status()["serving"])
                self.store.clock.advance(fleet_controller.RESYNC_SECONDS)
                self.assertTrue(controller.informer.resync())
                self.work(controller)
            self.rig.fail_kind = "preflight"
            self.edit({"slo": {"ttftS": "5"}})
            self.work(controller)
        ready = self.condition(fleet_resource.READY)
        self.assertEqual((ready["status"], ready["reason"]), ("False", "Stalled"))

    def test_a_status_write_queues_no_reconcile_and_status_is_written_only_on_change(self):
        controller = self.leader()
        self.assertEqual(self.work(controller), 1)
        self.assertEqual(self.rig.kinds, JOBS)
        since = len(self.rig.requests)
        controller.pump()
        self.assertFalse(controller.work_once())
        self.assertEqual(self.writes(since), [])

    def test_a_status_write_whose_reply_is_lost_is_written_again(self):
        controller = self.ready()
        crd = self.store.get(CRD, None, fleet_resource.CRD_NAME)
        crd["spec"]["versions"][0]["additionalPrinterColumns"] = []
        self.store.put(crd)
        self.store.fail("patch", self.fleet_kind, name=fleet_resource.NAME, code=504)
        self.store.clock.advance(fleet_controller.RESYNC_SECONDS)
        controller.informer.resync()
        self.work(controller)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True")
        self.store.clock.advance(fleet_controller.RESYNC_SECONDS)
        controller.informer.resync()
        self.work(controller)
        self.assertEqual(self.condition(fleet_resource.STALLED)["reason"], "SchemaStale")

    def test_a_status_write_never_lands_on_a_fleet_made_again_under_the_name(self):
        controller = self.ready()
        old = controller.informer.get(f"{NAMESPACE}/{fleet_resource.NAME}")
        self.store.delete(self.fleet_kind, NAMESPACE, fleet_resource.NAME)
        fresh = copy.deepcopy(self.rig.fleet)
        for field in ("uid", "resourceVersion", "creationTimestamp", "generation", "managedFields"):
            fresh["metadata"].pop(field, None)
        fresh.pop("status", None)
        made = self.store.create(fresh, field_manager="helm")
        controller.publisher.publish(old, passes.Outcome(stalled=("StageFailed", "old")))
        self.assertEqual(self.fleet()["metadata"]["uid"], made["metadata"]["uid"])
        self.assertNotIn("status", self.fleet())

    def test_old_run_directories_are_pruned_to_retain_runs_and_named_in_status(self):
        parent = self.state / "runs" / NAMESPACE
        parent.mkdir(parents=True, mode=0o700)
        old = [f"0000000{n}-0000-4000-8000-000000000000" for n in range(4)]
        for age, uid in enumerate(old):
            (parent / uid).mkdir(mode=0o700)
            os.utime(parent / uid, (1000 + age, 1000 + age))
        (parent / "not-a-run").mkdir()
        self.edit({"retainRuns": 2})
        self.ready()
        self.assertEqual(self.status()["previousRuns"], [old[3]])
        kept = sorted(path.name for path in parent.iterdir())
        self.assertEqual(kept, sorted([old[3], self.fleet()["metadata"]["uid"], "not-a-run"]))

    def test_the_controller_uses_only_the_verbs_the_charts_rules_grant(self):
        controller = self.ready()
        self.edit({"stopped": True})
        self.work(controller)
        self.edit({"stopped": False})
        self.work(controller)
        granted = {
            (verb, group, resource)
            for group, resource, verb, _ in (
                *chart_live.CONTROLLER_RULES,
                *chart_live.cluster_rules(NAMESPACE),
            )
        }
        used = set()
        for verb, group, resource in self.rig.requests:
            if (verb, group, resource) == ("patch", "coordination.k8s.io", "leases"):
                verbs: tuple[str, ...] = ("update",)
            else:
                verbs = cluster_client.VERBS[verb]
            used |= {(needed, group, resource) for needed in verbs}
        self.assertLessEqual(used, granted)
        resources = {resource for _, _, resource in self.rig.requests}
        self.assertNotIn("secrets", resources)
        self.assertFalse({"roles", "rolebindings", "pods/exec"} & resources)


IMAGE = "registry.example/narwhal@sha256:" + "a" * 64


class SettingsTests(unittest.TestCase):
    def test_settings_need_the_charts_names_and_lists(self):
        good = {
            "stateClaim": "narwhal-state",
            "engineServiceAccount": "narwhal-engine",
            "admissionPolicy": "example-narwhal",
            "runtimeClassNames": ["nvidia"],
            "image": IMAGE,
        }
        settings = Settings.of(good)
        self.assertEqual(settings.runtime_classes, ("nvidia",))
        self.assertEqual(settings.policy.sources, ("persistentVolumeClaim",))
        for field, value in (
            ("admissionPolicy", None),
            ("stateClaim", "Not A Name"),
            ("runtimeClassNames", "nvidia"),
            ("modelHostPathPrefixes", [1]),
            ("image", "registry.example/narwhal:latest"),
            ("image", None),
            ("runAsUser", "10001"),
        ):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                Settings.of({k: v for k, v in {**good, field: value}.items() if v is not None})

    def test_the_state_volumes_export_bars_a_model_volume_from_it(self):
        good = {
            "stateClaim": "narwhal-state",
            "engineServiceAccount": "narwhal-engine",
            "admissionPolicy": "example-narwhal",
            "image": IMAGE,
            "modelVolumeSources": ["nfs"],
            "modelNfsServers": ["nfs.example.com"],
            "modelNfsPathPrefixes": ["/exports"],
        }
        with self.assertRaisesRegex(ValueError, "modelNfsPathPrefixes"):
            Settings.of({**good, "modelNfsPathPrefixes": [1]})
        with tempfile.TemporaryDirectory() as folder:
            mountinfo = Path(folder) / "mountinfo"
            mountinfo.write_text(
                "1201 1180 0:60 / /narwhal-state rw - nfs4 nfs.example.com:/exports/state rw\n"
            )
            exports = controller_settings.read_state_exports(
                Path("/narwhal-state"), mountinfo=mountinfo
            )
            self.assertEqual(exports, (("nfs.example.com", "/exports/state"),))
            missing = Path(folder) / "missing"
            self.assertEqual(controller_settings.read_state_exports(Path("/x"), missing), ())
        settings = Settings.of(good).backed_by(exports)
        self.assertEqual(settings.policy.state_exports, exports)
        source = {"nfs": {"server": "nfs.example.com", "path": "/exports/state/runs"}}
        fleet = {"spec": {"engines": {"modelVolume": source}}}
        with self.assertRaisesRegex(ValueError, "the export behind the state volume"):
            fleet_env.check_model_volume(fleet, settings.policy)
        with self.assertRaisesRegex(ValueError, "the export behind the state volume"):
            fleet_env.check_model_volume(fleet, fleet_env.VolumePolicy.from_values(settings.values))
        source["nfs"]["path"] = "/exports/models"
        fleet_env.check_model_volume(fleet, settings.policy)

    def test_the_settings_file_is_read_as_one_object(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "controller.json"
            path.write_text("[]")
            with self.assertRaisesRegex(ValueError, "one JSON object"):
                Settings.load(path)
            path.write_text(
                json.dumps(
                    {
                        "stateClaim": "s",
                        "engineServiceAccount": "e",
                        "admissionPolicy": "p",
                        "image": IMAGE,
                    }
                )
            )
            self.assertEqual(Settings.load(path).admission_policy, "p")

    def test_the_process_needs_its_pod_name(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "controller.json"
            path.write_text(
                json.dumps(
                    {
                        "stateClaim": "s",
                        "engineServiceAccount": "e",
                        "admissionPolicy": "p",
                        "image": IMAGE,
                    }
                )
            )
            with (
                patch.dict(os.environ, {}, clear=True),
                self.assertRaises(SystemExit),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                kubernetes_controller.main(["--settings", str(path)])


if __name__ == "__main__":
    unittest.main()
