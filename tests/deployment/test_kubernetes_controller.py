"""Tests of the fleet controller against the stub object store.

They cover its Lease, its status, edits during a pass, stop and delete, adoption after a restart,
and every write replayed after a lost reply.
"""

import base64
import contextlib
import copy
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import patch

from narwhal.deployment import (
    fleet_resource,
    kubernetes_controller,
    kubernetes_target,
    release_manifest,
    run_record,
)
from narwhal.deployment import kubernetes_objects as objects
from narwhal.deployment.kubernetes_controller import (
    VALIDATING_ADMISSION_POLICY,
    VALIDATING_ADMISSION_POLICY_BINDING,
    Controller,
    Settings,
)
from narwhal.observability.metrics.deployment import read_status, render_deployment
from narwhal.runtime import kubernetes_lease
from narwhal.runtime.kubernetes_api import ApiClient, Connection
from narwhal.runtime.kubernetes_lease import KubernetesLease
from narwhal.serving.control_token import ROUTER_TOKEN_ENV
from tests.deployment import chart_live, kubernetes_cluster, test_release_manifest
from tests.deployment.kubernetes_cluster import (
    CONFIG_MAP,
    CRD,
    DEPLOYMENT,
    JOB,
    LEASE,
    NAMESPACE,
    NARWHAL_IMAGE,
    NODE,
    PERSISTENT_VOLUME_CLAIM,
    POD,
    SECRET_KIND,
    SERVER,
    SERVICE,
    STATEFUL_SET,
    ApiError,
    Exit,
    Kind,
    Rig,
    entry_of,
)

POLICY = f"{NAMESPACE}-narwhal"
# Test Leases last an hour, so a pass on the rig's clock never outlasts one. The controller's own
# timings are client-go's.
TTL = 3600
DERIVED = (JOB, CONFIG_MAP, SERVICE, STATEFUL_SET, DEPLOYMENT)
WRITES = ("POST", "PUT", "PATCH", "DELETE")
# The gate Jobs one pass starts for the rig's fleet, in order.
JOBS = [
    "key-check",
    *("discovery", "fabric-probe") * 2,
    *("prepare",) * 2,
    *("engine-check",) * 2,
    # cache-capture and attest-capture, which read what the engine pods' sidecars serve.
    *("pod-evidence",) * 4,
    *("sidecar-verify",) * 2,
    "finalize-fleet",
    "profile",
    "calibrate",
    "state",
    "preflight",
    "router-check",
]


class Crash(BaseException):
    """The controller's process ends, as a lost Lease's `os._exit` or a killed pod leaves it."""


class Exited(Exception):
    """`os._exit`, as a test's controller calls it."""


# The fabric edges of the rig's two engine nodes.
EDGES = ("gpu-a-to-gpu-b", "gpu-b-to-gpu-a")


def store_kind(kind: kubernetes_target.Kind) -> Kind:
    return Kind(kind.group, kind.version, kind.kind, kind.plural, namespaced=kind.namespaced)


class ControllerTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.rig = Rig(self.root)
        self.store = self.rig.store
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(self.rig.patched())
        self.fleet_kind = self.store.kind_of(self.rig.fleet)
        self.store.define(store_kind(VALIDATING_ADMISSION_POLICY))
        self.store.define(store_kind(VALIDATING_ADMISSION_POLICY_BINDING))
        self.install_policy()
        self.settings = Settings.of({**self.rig.settings, "admissionPolicy": POLICY})
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.rig.state = self.state
        self.exits: list[tuple[str, int]] = []

    def install_policy(self, name: str = POLICY) -> None:
        for kind, spec in (
            (VALIDATING_ADMISSION_POLICY, {"failurePolicy": "Fail"}),
            (
                VALIDATING_ADMISSION_POLICY_BINDING,
                {"policyName": name, "validationActions": ["Deny"]},
            ),
        ):
            self.store.create(
                {
                    "apiVersion": kind.api_version,
                    "kind": kind.kind,
                    "metadata": {"name": name},
                    "spec": spec,
                },
                field_manager="helm",
            )

    # Controllers.

    def client(self) -> ApiClient:
        return ApiClient(
            Connection(SERVER, NAMESPACE),
            field_manager=objects.MANAGER,
            transport=self.rig.transport,
            sleep=lambda seconds: None,
        )

    def controller(self, holder: str = "controller-a", *, ttl: int = TTL) -> Controller:
        client = self.client()
        lease = KubernetesLease(
            client,
            fleet_resource.CONTROLLER_LEASE,
            holder,
            ttl,
            safety_margin_s=5,
            wall_clock=self.store.clock,
            monotonic_clock=self.store.clock,
        )

        def exit(code: int) -> None:
            self.exits.append((holder, code))
            raise Exited(holder)

        def fenced(timeout_s: float) -> ApiClient:
            return kubernetes_controller.fenced_client(
                Connection(SERVER, NAMESPACE),
                lease,
                timeout_s=timeout_s,
                lost=lambda: self.exits.append((holder, "write")),
                transport=self.rig.transport,
                sleep=lambda seconds: None,
            )

        return Controller(
            fenced(10.0),
            writer=fenced(kubernetes_controller.WRITE_TIMEOUT_SECONDS),
            settings=self.settings,
            lease=lease,
            state=self.state,
            clock=self.store.clock,
            monotonic=self.store.clock,
            exit=exit,
        )

    def leader(self, holder: str = "controller-a", *, ttl: int = TTL) -> Controller:
        """Return a controller that created the Lease and waited out a lease duration."""
        controller = self.controller(holder, ttl=ttl)
        self.assertFalse(controller.elect())
        # A created Lease may hide a holder this controller never saw, so it serves a lease
        # duration later, renewed meanwhile.
        for _ in range(2):
            self.store.clock.advance(ttl / 2)
            controller.elect()
        self.assertTrue(controller.elect())
        return controller

    def work(self, controller: Controller) -> int:
        """Renew, follow the watch and reconcile until the queue is empty.

        Return how many reconciles ran.
        """
        for count in range(20):
            controller.elect()
            controller.pump()
            controller.export_once()
            if not controller.work_once():
                return count
        raise AssertionError("the queue never emptied")

    # The cluster.

    def fleet(self) -> dict:
        return self.store.get(self.fleet_kind, NAMESPACE, fleet_resource.NAME)

    def status(self) -> dict:
        return self.fleet().get("status") or {}

    def condition(self, kind: str) -> dict:
        found = {c["type"]: c for c in self.status().get("conditions") or []}
        return found.get(kind) or {}

    def edit(self, spec: dict) -> None:
        """Change the fleet's spec as Helm would."""
        self.store.patch(
            self.fleet_kind,
            NAMESPACE,
            fleet_resource.NAME,
            {"spec": spec},
            patch_type="merge",
            field_manager="helm",
        )

    def annotate(self, annotations: dict) -> None:
        self.store.patch(
            self.fleet_kind,
            NAMESPACE,
            fleet_resource.NAME,
            {"metadata": {"annotations": annotations}},
            patch_type="merge",
            field_manager="kubectl",
        )

    def directory(self) -> Path:
        uid = self.fleet()["metadata"]["uid"]
        return self.state / "runs" / NAMESPACE / uid

    def record(self) -> dict:
        return json.loads((self.directory() / "run.json").read_text())

    def derived(self) -> list[dict]:
        owner = objects.Owner.of(self.rig.fleet)
        found = [obj for kind in DERIVED for obj in self.store.live(kind, NAMESPACE)]
        return [obj for obj in found if objects.controlled(owner, obj)]

    def writes(self, since: int = 0) -> list[tuple[str, str, str]]:
        return [
            r for r in self.rig.requests[since:] if r[0] in ("create", "apply", "patch", "delete")
        ]

    def ready(self, controller: Controller | None = None) -> Controller:
        controller = controller or self.leader()
        self.work(controller)
        self.assertEqual(self.condition(fleet_resource.READY).get("status"), "True", self.status())
        return controller

    def age_links(self) -> None:
        """Make the routes' last observations older than MAX_AGE, so the next pass checks them.

        The runner times observations by the wall clock, not the store's.
        """
        path = self.directory() / "run.json"
        record = json.loads(path.read_text())
        for entry in record["stages"].values():
            if entry["stage"] == "fabric-edge":
                entry["observed_at"].pop("link", None)
        path.write_text(json.dumps(record))

    def held(self, kind: str) -> bool:
        return any(
            job["metadata"]["labels"][fleet_resource.GATE_LABEL] == kind
            and (job.get("status") or {}).get("active")
            for job in self.rig.live_jobs()
        )

    def left_behind(self, data: bytes) -> None:
        """Write back the record a killed controller left, locked by an ended process."""
        record = json.loads(data)
        ended = subprocess.Popen([sys.executable, "-c", "pass"])
        ended.wait()
        record["lock"]["owner"]["pid"] = ended.pid
        (self.directory() / "run.json").write_text(json.dumps(record))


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
        # The message says why the stage ran.
        self.assertEqual(profile["message"], "ran because: no attempt yet")
        self.assertEqual(status["stages"]["engine-start"]["passed"], 2)
        self.assertEqual(status["stages"]["engine-start"]["total"], 2)
        self.assertIn("lastPassedTime", status["stages"]["router-start"])
        # The run directory is the fleet's, by uid, and private.
        self.assertEqual(oct(self.directory().stat().st_mode & 0o777), "0o700")
        # A resync runs a pass that starts no Job and writes nothing.
        created = len(self.rig.created)
        since = len(self.rig.requests)
        self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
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
        # Each engine's sidecar at the address its attestation URL names; its pod carries
        # the same port, which the PodMonitor scrapes it at.
        [listed] = json.loads(found["data"][objects.SIDECAR_TARGETS_KEY])
        self.assertEqual(len(listed["targets"]), 2)
        self.assertEqual(found["metadata"]["labels"][objects.COMPONENT_LABEL], objects.ENGINE)
        for n, address in enumerate(listed["targets"], start=1):
            host, port = address.rsplit(":", 1)
            self.assertEqual(host, f"engine-{n}.{fleet_resource.ENGINE_SERVICE}.{NAMESPACE}.svc")
            pod = self.store.get(POD, NAMESPACE, f"engine-{n}")
            self.assertEqual(pod["metadata"]["annotations"][fleet_resource.ATTESTATION_PORT], port)
        # A pass that changes nothing writes the list again no more than the status.
        since = len(self.rig.requests)
        self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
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
        # The routers mount the ConfigMap and read the document on every scrape.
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
        # A pass that changes nothing writes no new status.
        since = len(self.rig.requests)
        self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
        self.assertTrue(controller.informer.resync())
        self.work(controller)
        self.assertEqual([w for w in self.writes(since) if w[2] == "configmaps"], [])
        # A failed pass still gives the routers its stages, as an SSH run uploads its status.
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
        # Two engines on two nodes: either node's loss leaves one engine, which cannot serve.
        self.assertIn("a node loss can stop serving", held["message"])
        node = self.store.get(NODE, None, "gpu-b")
        since = "2026-11-27T11:00:00Z"
        node["status"]["conditions"] = [
            {"type": "Ready", "status": "Unknown", "lastTransitionTime": since}
        ]
        self.store.put(node)
        self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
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
        # The node comes back.
        node = self.store.get(NODE, None, "gpu-b")
        node["status"]["conditions"] = [{"type": "Ready", "status": "True"}]
        self.store.put(node)
        self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
        self.assertTrue(controller.informer.resync())
        self.work(controller)
        self.assertEqual(self.condition(fleet_resource.ENGINE_NODES_READY)["status"], "True")
        live = self.store.get(CONFIG_MAP, NAMESPACE, objects.DEPLOYMENT_STATUS)
        rows = json.loads(live["data"][objects.DEPLOYMENT_STATUS_KEY])["engine_nodes"]
        self.assertTrue(all(row["ready"] for row in rows), rows)

    def test_a_node_loss_keeps_the_controller_reconciling_and_ready_honest(self):
        # A node is lost after the link observation ages out. The next pass must start no fabric
        # probe Job pinned to the lost node. Such a Job stays Pending while the pass waits, logs
        # nothing, and leaves the fleet reporting Ready with every engine.
        controller = self.ready()
        observed = {edge: self.rig.calls[f"observe[{edge}]"] for edge in EDGES}
        node = self.store.get(NODE, None, "gpu-b")
        node["status"]["conditions"] = [
            {"type": "Ready", "status": "Unknown", "lastTransitionTime": "2026-11-28T20:28:33Z"}
        ]
        self.store.put(node)
        created = len(self.rig.created)
        self.age_links()
        self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
        started = self.store.clock()
        self.assertTrue(controller.informer.resync())
        self.assertEqual(self.work(controller), 1)
        # The pass did not wait on the lost node, and started no Job there.
        self.assertLess(self.store.clock() - started, kubernetes_target.JOB_SECONDS["fabric-probe"])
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
        # The routers still serve on the engine left; the count leaves out the lost one.
        self.assertTrue(status["serving"])
        self.assertEqual(status["engines"], "1/2")
        # Every resync runs a pass, which says the same until the node returns.
        self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
        self.assertTrue(controller.informer.resync())
        self.assertEqual(self.work(controller), 1)
        self.assertEqual(self.condition(fleet_resource.READY)["reason"], "EngineNodeNotReady")
        # A held route is not counted as observed, so the pass after the node returns
        # observes it, however young the last observation was.
        for edge in EDGES:
            self.assertNotIn("link", self.record()["stages"][f"fabric-edge[{edge}]"]["observed_at"])
        node = self.store.get(NODE, None, "gpu-b")
        node["status"]["conditions"] = [{"type": "Ready", "status": "True"}]
        self.store.put(node)
        self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
        self.assertTrue(controller.informer.resync())
        self.work(controller)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True", self.status())
        self.assertEqual(self.status()["engines"], "2/2")
        # The routes to the node that returned are observed again at once.
        for edge in EDGES:
            self.assertEqual(self.rig.calls[f"observe[{edge}]"], observed[edge] + 1)

    def engine_pods(self) -> list[str]:
        """Each engine pod that is not being deleted."""
        return sorted(
            pod["metadata"]["name"]
            for pod in self.store.live(POD, NAMESPACE)
            if pod["metadata"]["name"].startswith("engine-")
            and not pod["metadata"].get("deletionTimestamp")
        )

    def test_a_new_release_while_a_node_is_lost_keeps_the_engines_serving(self):
        # discover deletes the engine StatefulSet, then cannot finish while the node is lost. The
        # engines on the Ready node are gone and the fleet stalls. The status must not say it
        # serves.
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
            # The node returns: the next pass runs the new release through.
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
        # No engine was stopped for a discover that could not run.
        self.assertIn("engine-1", self.engine_pods())
        self.assertTrue(self.status()["serving"])

    def test_the_status_says_nothing_serves_from_discover_s_stop_until_the_routers_start(self):
        # A rerun must not keep the earlier pass's router-start and engine-check entries passed
        # while discover has deleted the engines. Otherwise the status says the fleet serves with
        # every engine.
        controller = self.ready()
        seen: list[tuple[str, bool, str, tuple[str, ...]]] = []
        publish = kubernetes_controller.Controller._publish_now

        def published(inner, *args, **kwargs):
            publish(inner, *args, **kwargs)
            status = self.status()
            row = (status["stage"], status["serving"], status["engines"], tuple(self.engine_pods()))
            if not seen or seen[-1] != row:
                seen.append(row)

        with (
            patch.object(kubernetes_controller.Controller, "_publish_now", published),
            patch.object(kubernetes_target.provenance, "source_digest", return_value="9" * 64),
        ):
            self.resync(controller)
        stages = [row[0] for row in seen]
        stopped = next(at for at, row in enumerate(seen) if not row[3])
        self.assertEqual(seen[stopped][0], "discover")
        # Before the stop the fleet serves; from it until router-start passes it does not.
        self.assertTrue(all(row[1] for row in seen[:stopped]), seen)
        self.assertEqual([row for row in seen[stopped:-1] if row[1]], [], seen)
        self.assertEqual(seen[stopped][2], "0/2")
        # The count follows the engines of this pass: none until engine-check passes them.
        before_check = [row for row in seen[stopped:] if row[0] in ("discover", "engine-start")]
        self.assertEqual({row[2] for row in before_check}, {"0/2"}, seen)
        self.assertIn("router-start", stages)
        self.assertEqual(seen[-1], ("router-start", True, "2/2", ("engine-1", "engine-2")))

    def hold(self, engines: dict[str, str], epoch_offset: int = 0) -> None:
        """Write the engines the routers' Lease holder keeps out, as its renewal writes them."""
        lease = copy.deepcopy(self.store.get(LEASE, NAMESPACE, objects.ROUTER_LEASE))
        annotations = lease["metadata"].setdefault("annotations", {})
        epoch = lease["spec"]["leaseTransitions"] + epoch_offset
        annotations[kubernetes_lease.HELD] = json.dumps({"epoch": epoch, "engines": engines})
        if not engines:
            del annotations[kubernetes_lease.HELD]
        self.store.put(lease)

    def resync(self, controller: Controller) -> None:
        self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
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
        # The controller must log while it loses a node, holds its routes and sees the node return.
        # It updates the fleet's conditions twice in that time.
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
        # A pass that finds the same says nothing, and a heartbeat counts such passes.
        with self.assertNoLogs("narwhal.kubernetes_controller", "INFO"):
            self.resync(controller)
            self.resync(controller)
        self.store.clock.advance(kubernetes_controller.HEARTBEAT_SECONDS)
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
            patch.object(controller, "_reconcile", side_effect=OSError("disk gone")),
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
            patch.object(controller, "_reconcile", side_effect=OSError("disk gone")),
            self.assertNoLogs("narwhal.kubernetes_controller", "INFO"),
        ):
            self.resync(controller)

    def test_engines_the_routers_hold_out_leave_the_fleet_not_ready_and_uncounted(self):
        # After a node returns, the routers may hold out two engines whose recovery failed. The
        # fleet must not report Ready with every engine.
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
        # A value the holder of another epoch wrote says nothing about this one.
        self.hold({"n2": why}, epoch_offset=-1)
        self.resync(controller)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True")
        self.hold({"n2": why})
        self.resync(controller)
        self.assertEqual(self.condition(fleet_resource.READY)["reason"], "EnginesHeld")
        # Once the routers readmit it, the fleet is Ready with every engine again.
        self.hold({})
        self.resync(controller)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True", self.status())
        self.assertEqual(self.status()["engines"], "2/2")

    def test_a_failed_stage_stalls_the_fleet_until_an_edit_or_a_new_request(self):
        self.rig.fail_kind = "preflight"
        controller = self.leader()
        with self.assertLogs(kubernetes_controller.log, "WARNING") as logged:
            self.work(controller)
        # The controller's log names the failure, as the fleet's status does.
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
        # A resync, or a restarted controller, runs nothing for the same generation.
        self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
        self.assertTrue(controller.informer.resync())
        jobs = len(self.rig.kinds)
        self.assertEqual(self.work(controller), 1)
        self.assertEqual(self.rig.kinds[jobs:], [])
        # A new requested-at value runs the failed stage again.
        self.annotate({fleet_resource.REQUESTED_AT: "2026-11-28T10:00:00Z"})
        self.work(controller)
        self.assertEqual(self.rig.kinds.count("preflight"), 2)
        self.assertEqual(self.condition(fleet_resource.STALLED)["status"], "True")
        # So does an edit, which here also fixes the cause.
        self.rig.fail_kind = None
        self.edit({"slo": {"ttftS": "5"}})
        self.work(controller)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True", self.status())
        self.assertEqual(self.condition(fleet_resource.STALLED)["status"], "False")
        self.assertFalse((self.directory() / kubernetes_controller.STALL_FILE).exists())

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
            f"{kubernetes_target.LAST_STAGE}",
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
        # A new release reruns discover, which stops the engines before its Jobs run.
        with patch.object(kubernetes_target.provenance, "source_digest", return_value="9" * 64):
            self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
            self.assertTrue(controller.informer.resync())
            self.work(controller)
            for _ in range(2):
                stalled = self.condition(fleet_resource.STALLED)
                self.assertEqual((stalled["status"], stalled["reason"]), ("True", "StageFailed"))
                self.assertIn("discover failed", stalled["message"])
                self.assertTrue(
                    stalled["message"].endswith(kubernetes_target.ENGINES_STOPPED),
                    stalled["message"],
                )
                ready = self.condition(fleet_resource.READY)
                self.assertEqual(
                    (ready["status"], ready["reason"]),
                    ("False", kubernetes_controller.ENGINES_STOPPED),
                )
                self.assertFalse(self.status()["serving"])
                # A resync reads the stall back and reports the engines stopped.
                self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
                self.assertTrue(controller.informer.resync())
                self.work(controller)
            # Another stage's failure keeps the stall's own reason.
            self.rig.fail_kind = "preflight"
            self.edit({"slo": {"ttftS": "5"}})
            self.work(controller)
        ready = self.condition(fleet_resource.READY)
        self.assertEqual((ready["status"], ready["reason"]), ("False", "Stalled"))

    def test_a_status_write_queues_no_reconcile_and_status_is_written_only_on_change(self):
        controller = self.leader()
        # The pass writes status as it goes; those writes come back as watch events, and none
        # queues another pass.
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
        # The write never lands, and its reply is lost.
        self.store.fail("patch", self.fleet_kind, name=fleet_resource.NAME, code=504)
        self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
        controller.informer.resync()
        self.work(controller)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True")
        self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
        controller.informer.resync()
        self.work(controller)
        self.assertEqual(self.condition(fleet_resource.STALLED)["reason"], "SchemaStale")

    def test_a_status_write_never_lands_on_a_fleet_made_again_under_the_name(self):
        controller = self.ready()
        old = controller.informer.get(f"{NAMESPACE}/{fleet_resource.NAME}")
        # The fleet is deleted and made again before the informer hears of either.
        self.store.delete(self.fleet_kind, NAMESPACE, fleet_resource.NAME)
        fresh = copy.deepcopy(self.rig.fleet)
        for field in ("uid", "resourceVersion", "creationTimestamp", "generation", "managedFields"):
            fresh["metadata"].pop(field, None)
        fresh.pop("status", None)
        made = self.store.create(fresh, field_manager="helm")
        controller._publish(old, kubernetes_controller._Outcome(stalled=("StageFailed", "old")))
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
                verbs: tuple[str, ...] = ("update",)  # the rig names a PUT patch
            else:
                verbs = kubernetes_target.VERBS[verb]
            used |= {(needed, group, resource) for needed in verbs}
        self.assertLessEqual(used, granted)
        resources = {resource for _, _, resource in self.rig.requests}
        self.assertNotIn("secrets", resources)
        self.assertFalse({"roles", "rolebindings", "pods/exec"} & resources)


class EditTests(ControllerTest):
    def test_an_edit_that_reruns_the_running_stage_cancels_it(self):
        controller = self.leader()
        self.rig.hold = {"profile"}
        profiles: list[str] = []

        def edit() -> None:
            running = [
                job["metadata"]["name"]
                for job in self.rig.live_jobs()
                if job["metadata"]["labels"][fleet_resource.GATE_LABEL] == "profile"
                and (job.get("status") or {}).get("active")
            ]
            for name in running:
                if name not in profiles:
                    profiles.append(name)
                    if len(profiles) == 1:
                        # The held Job never ends by itself: only a cancel ends its attempt.
                        self.edit({"profiling": {"warmupRequests": 9}})
                        controller.pump()
                    else:
                        self.rig.released.add(name)

        self.rig.on_tick = edit
        self.work(controller)
        self.rig.on_tick = None
        self.assertEqual(len(profiles), 2)
        entry = self.record()["stages"]["profile"]
        self.assertEqual((entry["status"], entry["attempt"]), ("passed", 2))
        deletes = [d for d in self.store.deletes if d.kind == "Job" and d.name == profiles[0]]
        self.assertTrue(deletes)
        self.assertTrue(all(d.propagation == "Background" for d in deletes))
        self.assertEqual(self.status()["observedGeneration"], 2)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True")

    def test_an_edit_that_does_not_rerun_the_running_stage_waits_for_its_instance(self):
        controller = self.leader()
        self.rig.hold = {"profile"}
        seen: dict[str, list[str]] = {}

        def edit() -> None:
            if self.held("profile") and not seen:
                seen["before"] = list(self.rig.kinds)
                self.edit({"slo": {"ttftS": "5"}})
                self.rig.hold = set()
                controller.pump()

        self.rig.on_tick = edit
        controller.elect()
        controller.pump()
        self.assertTrue(controller.work_once())
        self.rig.on_tick = None
        # The first pass let profile finish and stopped before calibrate.
        record = self.record()
        self.assertEqual(record["stages"]["profile"]["status"], "passed")
        self.assertNotIn("calibrate", record["stages"])
        self.assertEqual(self.condition(fleet_resource.RECONCILING)["status"], "True")
        self.work(controller)
        self.assertEqual(self.rig.kinds.count("profile"), 1)
        self.assertEqual(self.record()["stages"]["profile"]["attempt"], 1)
        self.assertEqual(self.status()["observedGeneration"], 2)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True")

    def test_an_edit_just_before_the_pass_starts_still_stops_it(self):
        controller = self.leader()
        checks = controller._blocked
        edited = []

        def blocked(fleet):
            # The edit lands, and the informer hears it, after the reconcile read the fleet.
            if not edited:
                edited.append(True)
                self.edit({"profiling": {"warmupRequests": 9}})
                controller.pump()
            return checks(fleet)

        with patch.object(controller, "_blocked", blocked):
            self.assertEqual(self.work(controller), 2)
        self.assertEqual(self.rig.kinds.count("profile"), 1)
        self.assertEqual(self.record()["stages"]["profile"]["attempt"], 1)
        self.assertEqual(self.status()["observedGeneration"], 2)

    def test_an_edit_whose_interrupt_fails_is_heard_again(self):
        controller = self.leader()
        self.rig.hold = {"profile"}
        profiles: list[str] = []
        interrupt = controller._interrupt
        failures = []

        def failing(running, fleet):
            if not failures:
                failures.append(True)
                raise RuntimeError("the interrupt failed")
            interrupt(running, fleet)

        def edit() -> None:
            for job in self.rig.live_jobs():
                name = job["metadata"]["name"]
                if job["metadata"]["labels"][fleet_resource.GATE_LABEL] != "profile":
                    continue
                if not (job.get("status") or {}).get("active") or name in profiles:
                    continue
                profiles.append(name)
                if len(profiles) == 1:
                    self.edit({"profiling": {"warmupRequests": 9}})
                    with (
                        patch.object(controller, "_interrupt", failing),
                        self.assertRaises(RuntimeError),
                    ):
                        controller.pump()
                    # The informer hears the same event again on its next watch.
                    controller.pump()
                else:
                    self.rig.released.add(name)

        self.rig.on_tick = edit
        self.work(controller)
        self.rig.on_tick = None
        self.assertEqual(len(profiles), 2)
        self.assertEqual(self.record()["stages"]["profile"]["attempt"], 2)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True")

    def test_a_relist_that_finds_the_fleet_made_again_ends_the_old_pass(self):
        controller = self.leader()
        self.rig.hold = {"profile"}
        old_uid = self.fleet()["metadata"]["uid"]
        old = self.directory()
        made: list[dict] = []

        def recreate() -> None:
            if self.held("profile") and not made:
                self.store.delete(
                    self.fleet_kind, NAMESPACE, fleet_resource.NAME, propagation_policy="Background"
                )
                fresh = copy.deepcopy(self.rig.fleet)
                for field in ("uid", "resourceVersion", "creationTimestamp", "generation"):
                    fresh["metadata"].pop(field, None)
                fresh["metadata"].pop("managedFields", None)
                fresh.pop("status", None)
                made.append(self.store.create(fresh, field_manager="helm"))
                # The watch expired, so the informer hears only what a list finds.
                self.store.compact()
                controller.pump()
                self.rig.hold = set()

        self.rig.on_tick = recreate
        controller.elect()
        controller.pump()
        self.assertTrue(controller.work_once())
        self.rig.on_tick = None
        self.assertEqual(
            json.loads((old / "run.json").read_text())["stages"]["profile"]["status"], "cancelled"
        )
        for state in (controller._written, controller._ready, controller._previous):
            self.assertNotIn(old_uid, state)
        self.rig.fleet = made[0]
        self.work(controller)
        self.assertNotEqual(self.directory(), old)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True", self.status())

    def made_again(self) -> tuple[Controller, str, dict, int]:
        """Make a ready fleet again with `spec.reuseFrom` naming it, and reconcile.

        Return the controller, the earlier fleet's uid and run record, and the Jobs made before.
        """
        controller = self.ready()
        old_uid = self.fleet()["metadata"]["uid"]
        old = json.loads((self.directory() / "run.json").read_text())
        self.store.delete(
            self.fleet_kind, NAMESPACE, fleet_resource.NAME, propagation_policy="Background"
        )
        fresh = copy.deepcopy(self.rig.fleet)
        for field in ("uid", "resourceVersion", "creationTimestamp", "generation"):
            fresh["metadata"].pop(field, None)
        fresh["metadata"].pop("managedFields", None)
        fresh.pop("status", None)
        fresh["spec"]["reuseFrom"] = old_uid
        self.rig.fleet = self.store.create(fresh, field_manager="helm")
        jobs = len(self.rig.kinds)
        self.work(controller)
        return controller, old_uid, old, jobs

    def reused_files(self) -> dict[str, bytes]:
        """Return the bytes of every file the reused profile and calibrate attempts hold."""
        found = {}
        for stage in ("profile", "calibrate"):
            attempt = self.directory() / self.record()["stages"][stage]["directory"]
            for path in sorted(attempt.rglob("*")):
                if path.is_file():
                    found[str(path.relative_to(self.directory()))] = path.read_bytes()
        return found

    def test_a_fleet_made_again_reuses_the_profiles_and_calibration_it_names(self):
        _, old_uid, old, jobs = self.made_again()
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True", self.status())
        ran = self.rig.kinds[jobs:]
        self.assertNotIn("profile", ran)
        self.assertNotIn("calibrate", ran)
        # Fabric qualification and the attestation prove the new fleet's engines again.
        self.assertIn("preflight", ran)
        record = self.record()
        for stage in ("profile", "calibrate"):
            self.assertEqual(record["stages"][stage]["reused"]["run_id"], old["run_id"])
            condition = self.condition(fleet_resource.stage_condition(stage))
            self.assertEqual((condition["status"], condition["reason"]), ("True", "Reused"))
            self.assertIn(f"evidence reused from run {old['run_id']}", condition["message"])
        self.assertEqual(
            self.condition(fleet_resource.stage_condition("preflight"))["reason"], "Passed"
        )
        self.assertIn(old_uid, self.status()["previousRuns"])
        self.assertIn("attest-capture", {e["stage"] for e in record["stages"].values()})
        self.assertIsNone(record["stages"]["attest-capture[engine-1]"]["reused"])

    def test_fleet_limits_copies_reused_evidence_from_the_new_runs_work_directories(self):
        _, _, old, jobs = self.made_again()
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True", self.status())
        self.assertIn("state", self.rig.kinds[jobs:])
        record = self.record()
        self.assertNotEqual(record["run_id"], old["run_id"])
        work = self.state / "deploy" / record["run_id"]
        for stage, names in (
            ("profile", ("profiles.json", "profiles.samples.json")),
            ("calibrate", ("first-token-calibration.json",)),
        ):
            attempt = record["stages"][stage]["directory"]
            for name in names:
                copied = self.directory() / attempt / "host" / name
                self.assertEqual((work / attempt / name).read_bytes(), copied.read_bytes())
        # The fleet file preflight checks and the routers load names this run's files only.
        limits = record["stages"]["fleet-limits"]["directory"]
        fleet = (self.directory() / limits / "fleet.json").read_text()
        self.assertNotIn(old["run_id"], fleet)
        self.assertIn(f"/deploy/{record['run_id']}/{limits}/profiles.json", fleet)

    def test_a_gate_that_failed_in_a_tool_names_its_error_in_the_stage_condition(self):
        missing = "/narwhal-state/deploy/run/stages/calibrate/attempt-1/first-token.json"
        self.rig.outcomes["state"] = Exit(
            1,
            f"cp: cannot stat '{missing}': No such file or directory\n"
            "narwhal-gate: sh exited with status 1\n",
        )
        self.work(self.leader())
        condition = self.condition(fleet_resource.stage_condition("fleet-limits"))
        self.assertEqual(condition["reason"], "Failed")
        self.assertIn(
            f"cp: cannot stat '{missing}': No such file or directory (sh exited with status 1)",
            condition["message"],
        )

    def test_reused_evidence_is_never_cleared_as_partial_output(self):
        controller, _, old, _ = self.made_again()
        copied = self.reused_files()
        self.assertTrue(copied)
        # A pass that runs preflight again, whose Job clears its own outputs first, leaves the
        # copies alone.
        self.edit({"slo": {"ttftS": "5"}})
        jobs = len(self.rig.kinds)
        self.work(controller)
        self.assertIn("preflight", self.rig.kinds[jobs:])
        self.assertEqual(self.reused_files(), copied)
        # A controller that ends while it copies leaves the attempt running, with no Job. The next
        # pass copies again into a new attempt and does not resume into that directory.
        record = run_record.read(self.directory())
        first = record["stages"]["profile"]["directory"]
        record["stages"]["profile"].update(
            status=run_record.RUNNING, ended_at=None, outputs=[], products={}, reused=None
        )
        run_record.write(self.directory(), record)
        self.edit({"slo": {"ttftS": "6"}})
        jobs = len(self.rig.kinds)
        self.work(controller)
        self.assertNotIn("profile", self.rig.kinds[jobs:])
        # fleet-limits ran again on the copy in the new attempt's own work directory.
        self.assertIn("state", self.rig.kinds[jobs:])
        entry = self.record()["stages"]["profile"]
        self.assertEqual((entry["status"], entry["attempt"]), (run_record.PASSED, 2))
        work = self.state / "deploy" / self.record()["run_id"] / entry["directory"]
        self.assertTrue((work / "profiles.json").is_file())
        self.assertEqual(entry["reused"]["run_id"], old["run_id"])
        kept = {name: data for name, data in copied.items() if name.startswith(first + "/")}
        self.assertTrue(kept)
        for name, data in kept.items():
            self.assertEqual((self.directory() / name).read_bytes(), data, name)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True", self.status())

    def test_a_reuse_source_is_kept_by_pruning(self):
        parent = self.state / "runs" / NAMESPACE
        parent.mkdir(parents=True, mode=0o700)
        old = [f"0000000{n}-0000-4000-8000-000000000000" for n in range(3)]
        for age, uid in enumerate(old):
            (parent / uid).mkdir(mode=0o700)
            os.utime(parent / uid, (1000 + age, 1000 + age))
        current = self.fleet()["metadata"]["uid"]
        kept = kubernetes_controller.prune_runs(self.state, NAMESPACE, current, 2, old[0])
        self.assertEqual(kept, [old[2]])
        self.assertEqual(sorted(path.name for path in parent.iterdir()), sorted([old[0], old[2]]))

    def test_pruning_a_run_directory_deletes_its_work_tree(self):
        self.ready()
        current = self.fleet()["metadata"]["uid"]
        run_id = self.record()["run_id"]
        text = (self.directory() / run_record.RECORD).read_text()
        parent = self.state / "runs" / NAMESPACE
        old = [f"0000000{n}-0000-4000-8000-000000000000" for n in range(3)]
        runs = [f"{n + 1:032x}" for n in range(3)]
        trees = self.state / "deploy"
        for age, (uid, run) in enumerate(zip(old, runs, strict=True)):
            (parent / uid).mkdir(mode=0o700)
            (parent / uid / run_record.RECORD).write_text(text.replace(run_id, run))
            os.utime(parent / uid, (1000 + age, 1000 + age))
            (trees / run / "stages" / "profile").mkdir(parents=True)
            (trees / run / "stages" / "profile" / "profiles.json").write_text("{}")
        # A run directory without a record names no work tree, so none goes with it.
        (parent / "00000009-0000-4000-8000-000000000000").mkdir(mode=0o700)
        os.utime(parent / "00000009-0000-4000-8000-000000000000", (900, 900))
        kept = kubernetes_controller.prune_runs(self.state, NAMESPACE, current, 2, old[0])
        self.assertEqual(kept, [old[2]])
        # The work trees of the fleet, of the run it reuses and of the run kept stay.
        self.assertEqual(
            sorted(path.name for path in trees.iterdir()), sorted([run_id, runs[0], runs[2]])
        )

    def test_an_expired_watch_lists_again_and_sees_the_edit(self):
        controller = self.ready()
        self.edit({"slo": {"ttftS": "5"}})
        self.store.compact()
        jobs = len(self.rig.kinds)
        with patch.object(
            controller.informer, "_relist", wraps=controller.informer._relist
        ) as relist:
            self.work(controller)
        self.assertTrue(relist.called)
        self.assertEqual(self.status()["observedGeneration"], 2)
        self.assertIn("preflight", self.rig.kinds[jobs:])
        self.assertNotIn("profile", self.rig.kinds[jobs:])
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True")


class GrafanaAdminTests(ControllerTest):
    """The Grafana admin Secret the chart's settings name.

    The Lease holder creates it whenever it is missing. Grafana's Deployment owns it, and the
    controller never replaces or reads it.
    """

    ADMIN: ClassVar[dict[str, str]] = {
        "secretName": "grafana-admin",
        "userKey": "user",
        "passwordKey": "password",
        "owner": "grafana",
    }

    def setUp(self):
        super().setUp()
        self.settings = Settings.of({**self.settings.values, "grafanaAdmin": dict(self.ADMIN)})

    def grafana(self) -> dict:
        return self.store.create(
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {
                    "name": "grafana",
                    "namespace": NAMESPACE,
                    "labels": {
                        "app.kubernetes.io/name": "narwhal",
                        "app.kubernetes.io/instance": "fleet",
                        "app.kubernetes.io/component": "grafana",
                        "app.kubernetes.io/managed-by": "Helm",
                    },
                },
                "spec": {
                    "selector": {"matchLabels": {"app.kubernetes.io/component": "grafana"}},
                    "template": {
                        "metadata": {"labels": {"app.kubernetes.io/component": "grafana"}},
                        "spec": {"containers": [{"name": "grafana", "image": "grafana"}]},
                    },
                },
            },
            field_manager="helm",
        )

    def secret(self) -> dict | None:
        try:
            return self.store.get(SECRET_KIND, NAMESPACE, "grafana-admin")
        except ApiError:
            return None

    def login(self) -> dict[str, str]:
        secret = self.secret()
        assert secret is not None
        if "stringData" in secret:
            return dict(secret["stringData"])
        return {k: base64.b64decode(v).decode() for k, v in secret["data"].items()}

    def test_the_holder_creates_the_login_once_owned_by_grafana(self):
        grafana = self.grafana()
        controller = self.leader()
        self.work(controller)
        secret = self.secret()
        assert secret is not None
        self.assertEqual(
            secret["metadata"]["ownerReferences"],
            [
                {
                    "apiVersion": "apps/v1",
                    "kind": "Deployment",
                    "name": "grafana",
                    "uid": grafana["metadata"]["uid"],
                }
            ],
        )
        self.assertEqual(
            secret["metadata"]["labels"],
            {
                "app.kubernetes.io/name": "narwhal",
                "app.kubernetes.io/instance": "fleet",
                "app.kubernetes.io/component": "grafana",
                "app.kubernetes.io/managed-by": objects.MANAGER,
            },
        )
        login = self.login()
        self.assertEqual(set(login), {"user", "password"})
        self.assertEqual(login["user"], "admin")
        self.assertGreaterEqual(len(login["password"]), 32)
        # Asked again, as a later holder would be, the controller leaves the login as it is.
        self.assertTrue(controller.make_grafana_admin())
        self.assertEqual(self.login(), login)

    def test_two_logins_differ(self):
        self.grafana()
        first = self.leader()
        self.assertTrue(first.make_grafana_admin())
        password = self.login()["password"]
        self.store.delete(SECRET_KIND, NAMESPACE, "grafana-admin")
        self.assertTrue(first.make_grafana_admin())
        self.assertNotEqual(self.login()["password"], password)

    def test_a_login_deleted_while_the_fleet_runs_is_made_again_within_a_minute(self):
        self.grafana()
        controller = self.leader()
        self.work(controller)
        password = self.login()["password"]
        self.store.delete(SECRET_KIND, NAMESPACE, "grafana-admin")
        controller.work_once()
        self.assertIsNone(self.secret())
        self.store.clock.advance(kubernetes_controller.GRAFANA_ADMIN_SECONDS)
        controller.work_once()
        self.assertNotEqual(self.login()["password"], password)
        # A Deployment made again takes its Secret with the old one, and owns the next login.
        self.store.delete(DEPLOYMENT, NAMESPACE, "grafana")
        self.store.settle()
        self.assertIsNone(self.secret())
        grafana = self.grafana()
        self.store.clock.advance(kubernetes_controller.GRAFANA_ADMIN_SECONDS)
        controller.work_once()
        secret = self.secret()
        assert secret is not None
        self.assertEqual(
            [r["uid"] for r in secret["metadata"]["ownerReferences"]], [grafana["metadata"]["uid"]]
        )

    def test_a_secret_someone_made_stays_as_it_is(self):
        self.grafana()
        self.store.create(
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": "grafana-admin", "namespace": NAMESPACE},
                "stringData": {"user": "site", "password": "kept"},
            }
        )
        self.assertTrue(self.leader().make_grafana_admin())
        self.assertEqual(self.login(), {"user": "site", "password": "kept"})

    def test_without_grafana_the_controller_waits_and_creates_nothing(self):
        controller = self.leader()
        self.work(controller)
        self.assertIsNone(self.secret())
        self.grafana()
        controller.work_once()
        self.assertEqual(self.login()["user"], "admin")

    def test_without_the_setting_the_controller_writes_no_secret(self):
        self.settings = Settings.of({**self.settings.values, "grafanaAdmin": None})
        self.grafana()
        self.work(self.leader())
        self.assertIsNone(self.secret())

    def test_the_setting_must_name_a_secret_two_keys_and_an_owner(self):
        cases = {
            "missing owner": {k: v for k, v in self.ADMIN.items() if k != "owner"},
            "same keys": {**self.ADMIN, "passwordKey": "user"},
            "bad name": {**self.ADMIN, "secretName": "Grafana Admin"},
            "bad key": {**self.ADMIN, "userKey": "a/b"},
            "extra": {**self.ADMIN, "namespace": "other"},
        }
        for name, admin in cases.items():
            with self.subTest(name), self.assertRaisesRegex(ValueError, "grafanaAdmin"):
                Settings.of({**self.settings.values, "grafanaAdmin": admin})


class StallTests(ControllerTest):
    def test_a_stale_crd_schema_stalls_the_fleet_before_anything_runs(self):
        crd = self.store.get(CRD, None, fleet_resource.CRD_NAME)
        crd["spec"]["versions"][0]["additionalPrinterColumns"] = []
        self.store.put(crd)
        self.work(self.leader())
        stalled = self.condition(fleet_resource.STALLED)
        self.assertEqual((stalled["status"], stalled["reason"]), ("True", "SchemaStale"))
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "False")
        self.assertEqual(self.rig.workloads, [])
        self.assertEqual(self.status()["observedGeneration"], 1)

    def test_a_missing_admission_policy_stalls_the_fleet_before_anything_runs(self):
        self.store.remove(store_kind(VALIDATING_ADMISSION_POLICY_BINDING), None, POLICY)
        self.work(self.leader())
        stalled = self.condition(fleet_resource.STALLED)
        self.assertEqual((stalled["status"], stalled["reason"]), ("True", "AdmissionPolicyMissing"))
        self.assertEqual(self.rig.workloads, [])

    def test_a_model_volume_the_admin_does_not_allow_is_refused(self):
        self.edit(
            {
                "engines": {
                    "modelVolume": {"persistentVolumeClaim": None, "hostPath": {"path": "/models"}}
                }
            }
        )
        since = len(self.rig.requests)
        self.work(self.leader())
        stalled = self.condition(fleet_resource.STALLED)
        self.assertEqual((stalled["status"], stalled["reason"]), ("True", "InputRefused"))
        self.assertIn(
            "engines.modelVolume.hostPath: the cluster admin allows only persistentVolumeClaim",
            stalled["message"],
        )
        self.assertEqual(self.rig.workloads, [])
        writes = {resource for _, _, resource in self.writes(since)}
        self.assertEqual(writes, {"leases", f"{fleet_resource.PLURAL}/status"})

    def test_a_control_token_in_the_engine_keys_secret_key_is_refused(self):
        token = self.fleet()["spec"]["controlTokenSecret"]
        self.edit({"engines": {"apiKeySecret": dict(token)}})
        self.work(self.leader())
        stalled = self.condition(fleet_resource.STALLED)
        self.assertEqual((stalled["status"], stalled["reason"]), ("True", "InputRefused"))
        self.assertIn("keep the control token in its own Secret", stalled["message"])
        self.assertEqual(self.rig.workloads, [])

    def test_a_new_control_token_secret_restarts_only_the_routers(self):
        controller = self.ready()
        before = {key: entry["directory"] for key, entry in self.record()["stages"].items()}
        self.store.create(
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": "router-token-v2", "namespace": NAMESPACE},
                "data": {"token": base64.b64encode(b"e5" * 32).decode()},
            }
        )
        self.rig.control_secret = {"name": "router-token-v2", "key": "token"}
        self.edit({"controlTokenSecret": {"name": "router-token-v2"}})
        self.ready(controller)
        after = {key: entry["directory"] for key, entry in self.record()["stages"].items()}
        self.assertEqual({key for key in after if after[key] != before.get(key)}, {"router-start"})
        [router] = [obj for obj in self.derived() if obj["metadata"]["name"] == "router"]
        env = router["spec"]["template"]["spec"]["containers"][0]["env"]
        [token] = [item for item in env if item["name"] == ROUTER_TOKEN_ENV]
        self.assertEqual(token["valueFrom"]["secretKeyRef"]["name"], "router-token-v2")

    def test_a_runtime_class_the_admin_does_not_list_is_refused(self):
        self.edit({"engines": {"resources": {"runtimeClassName": "unlisted"}}})
        self.work(self.leader())
        stalled = self.condition(fleet_resource.STALLED)
        self.assertEqual(stalled["reason"], "InputRefused")
        self.assertIn("runtimeClassName", stalled["message"])
        self.assertEqual(self.rig.workloads, [])

    def test_a_router_storage_change_stalls_instead_of_failing_each_apply(self):
        controller = self.ready()
        since = len(self.rig.requests)
        jobs = len(self.rig.kinds)
        self.edit({"routers": {"size": "2Gi"}})
        self.work(controller)
        stalled = self.condition(fleet_resource.STALLED)
        self.assertEqual((stalled["status"], stalled["reason"]), ("True", "RouterStorageImmutable"))
        self.assertIn("spec.routers.size is 2Gi", stalled["message"])
        self.assertIn("router-state-router-0", stalled["message"])
        self.assertEqual(self.rig.kinds[jobs:], [])
        self.assertNotIn(("apply", "apps", "statefulsets"), self.writes(since))
        # A resync checks again and still applies nothing.
        self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
        controller.informer.resync()
        self.work(controller)
        self.assertEqual(self.rig.kinds[jobs:], [])
        # Putting the block back is no change.
        self.edit({"routers": {"size": "1Gi"}})
        self.work(controller)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True", self.status())

    def test_a_stall_file_behind_a_link_is_not_read(self):
        controller = self.ready()
        forged = self.root / "forged.json"
        forged.write_text(json.dumps({"generation": 1, "requested_at": "", "message": "forged"}))
        (self.directory() / kubernetes_controller.STALL_FILE).symlink_to(forged)
        self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
        controller.informer.resync()
        self.work(controller)
        self.assertEqual(self.condition(fleet_resource.STALLED)["status"], "False")
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True")

    def test_a_run_directory_other_users_may_write_is_refused_before_its_files_are_read(self):
        directory = self.directory()
        directory.mkdir(parents=True, mode=0o700)
        stall = {"generation": 1, "requested_at": "", "message": "written by another user"}
        (directory / kubernetes_controller.STALL_FILE).write_text(json.dumps(stall))
        directory.chmod(0o777)
        self.work(self.leader())
        self.assertEqual(self.condition(fleet_resource.STALLED)["status"], "False")
        reconciling = self.condition(fleet_resource.RECONCILING)
        self.assertEqual(reconciling["reason"], "Retrying")
        self.assertIn("chmod 700", reconciling["message"])
        self.assertEqual(self.rig.workloads, [])

    def test_router_storage_compares_quantities_by_value(self):
        live = {
            "spec": {
                "volumeClaimTemplates": [
                    {
                        "metadata": {"name": objects.ROUTER_VOLUME},
                        "spec": {
                            "storageClassName": "local",
                            "resources": {"requests": {"storage": "1Gi"}},
                        },
                    }
                ]
            }
        }
        change = kubernetes_controller.router_storage_change
        self.assertIsNone(change(live, {"storageClassName": "local", "size": "1024Mi"}))
        self.assertIn("storageClassName", change(live, {"storageClassName": "fast", "size": "1Gi"}))
        self.assertIn("size", change(live, {"storageClassName": "local", "size": "1G"}))

    def test_router_storage_refuses_moving_between_a_claim_and_an_empty_dir(self):
        claimed = {
            "spec": {
                "volumeClaimTemplates": [
                    {
                        "metadata": {"name": objects.ROUTER_VOLUME},
                        "spec": {
                            "storageClassName": "nfs",
                            "resources": {"requests": {"storage": "1Gi"}},
                        },
                    }
                ]
            }
        }
        change = kubernetes_controller.router_storage_change
        # Dropping the storage class would apply a StatefulSet with no claim template.
        message = change(claimed, {"size": "1Gi"})
        self.assertIn("spec.routers.storageClassName is unset", message)
        self.assertIn("router-state-router-0, router-state-router-1", message)
        self.assertIn("storageClassName is unset", change(claimed, {}))
        unclaimed = {"spec": {"template": {}}}
        self.assertIsNone(change(unclaimed, {}))
        self.assertIsNone(change(unclaimed, {"size": "2Gi"}))
        message = change(unclaimed, {"storageClassName": "local", "size": "1Gi"})
        self.assertIn("storageClassName is local, and the router volumes are emptyDir", message)

    def test_a_fleet_without_the_routers_block_is_checked_against_the_router_claims(self):
        controller = self.ready()
        since = len(self.rig.requests)
        self.edit({"routers": None})
        self.work(controller)
        stalled = self.condition(fleet_resource.STALLED)
        self.assertEqual((stalled["status"], stalled["reason"]), ("True", "RouterStorageImmutable"))
        self.assertIn("storageClassName is unset", stalled["message"])
        self.assertNotIn(("apply", "apps", "statefulsets"), self.writes(since))


SECRET_POLICY = POLICY + kubernetes_controller.SECRET_POLICY_SUFFIX


class GeneratedSecretTests(ControllerTest):
    """A fleet that names no Secret runs with the Secrets the controller generates.

    The fleet owns them. The controller adopts no Secret of those names that it does not own.
    """

    def setUp(self):
        super().setUp()
        self.install_policy(SECRET_POLICY)
        self.edit({"controlTokenSecret": None, "engines": {"apiKeySecret": None}})
        self.rig.secret = dict(fleet_resource.ENGINE_KEY_SECRET)
        self.rig.control_secret = dict(fleet_resource.ROUTER_TOKEN_SECRET)

    def secret(self, name: str) -> dict | None:
        try:
            return self.store.get(SECRET_KIND, NAMESPACE, name)
        except ApiError:
            return None

    def plant(self, name: str, owners: list[dict] | None = None) -> None:
        metadata: dict = {"name": name, "namespace": NAMESPACE}
        if owners is not None:
            metadata["ownerReferences"] = owners
        self.store.create(
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": metadata,
                "type": "Opaque",
                "data": {"token": base64.b64encode(b"0" * 64).decode()},
            }
        )

    def test_the_fleet_runs_with_secrets_it_owns(self):
        since = len(self.rig.requests)
        controller = self.ready()
        owner = objects.Owner.of(self.fleet())
        values = {}
        for generated in fleet_resource.GENERATED_SECRETS:
            secret = self.secret(generated["name"])
            self.assertIsNotNone(secret, generated["name"])
            self.assertTrue(objects.controlled(owner, secret))
            self.assertEqual((secret["type"], secret["immutable"]), ("Opaque", True))
            value = base64.b64decode(secret["data"][generated["key"]]).decode()
            self.assertRegex(value, r"^[0-9a-f]{64}$")
            values[generated["name"]] = value
        self.assertNotEqual(*values.values())
        # The routers and the engines read them by reference.
        [router] = [obj for obj in self.derived() if obj["metadata"]["name"] == "router"]
        env = router["spec"]["template"]["spec"]["containers"][0]["env"]
        [token] = [item for item in env if item["name"] == ROUTER_TOKEN_ENV]
        self.assertEqual(
            token["valueFrom"]["secretKeyRef"], dict(fleet_resource.ROUTER_TOKEN_SECRET)
        )
        # It creates each once and reads the two names alone: no list, watch, update or
        # delete of any Secret.
        verbs = {(verb, resource) for verb, _, resource in self.rig.requests[since:]}
        self.assertEqual(
            {verb for verb, resource in verbs if resource == "secrets"}, {"get", "create"}
        )
        creates = [r for r in self.rig.requests[since:] if r[0] == "create" and r[2] == "secrets"]
        self.assertEqual(len(creates), 2)
        self.annotate({fleet_resource.REQUESTED_AT: "again"})
        since = len(self.rig.requests)
        self.ready(controller)
        self.assertFalse(
            [r for r in self.rig.requests[since:] if r[0] == "create" and r[2] == "secrets"]
        )
        for name, value in values.items():
            secret = self.secret(name)
            key = next(iter(secret["data"]))
            self.assertEqual(base64.b64decode(secret["data"][key]).decode(), value)

    def test_a_secret_the_fleet_does_not_own_stalls_it(self):
        name = fleet_resource.ROUTER_TOKEN_SECRET["name"]
        self.plant(name)
        controller = self.leader()
        self.work(controller)
        stalled = self.condition(fleet_resource.STALLED)
        self.assertEqual((stalled["status"], stalled["reason"]), ("True", "SecretNotOwned"))
        self.assertIn(f"the Secret {name} exists and the fleet does not own it", stalled["message"])
        self.assertIn("spec.controlTokenSecret", stalled["message"])
        self.assertEqual(self.rig.workloads, [])
        self.assertEqual(self.rig.jobs, {})
        # Deleting it lets the controller generate its own.
        self.store.remove(SECRET_KIND, NAMESPACE, name)
        self.annotate({fleet_resource.REQUESTED_AT: "again"})
        self.ready(controller)
        self.assertTrue(objects.controlled(objects.Owner.of(self.fleet()), self.secret(name)))

    def test_an_earlier_fleets_secret_holds_the_pass_until_it_is_collected(self):
        name = fleet_resource.ENGINE_KEY_SECRET["name"]
        earlier = {
            **objects.Owner.of(self.fleet()).reference(),
            "uid": "0" * 8 + "-0000-4000-8000-" + "0" * 12,
        }
        with patch.object(self.store, "_collect", lambda: None):
            self.plant(name, [earlier])
            controller = self.leader()
            controller.elect()
            controller.pump()
            controller.work_once()
        self.assertNotEqual(self.condition(fleet_resource.STALLED).get("status"), "True")
        reconciling = self.condition(fleet_resource.RECONCILING)
        self.assertEqual((reconciling["status"], reconciling["reason"]), ("True", "Retrying"))
        self.assertIn("belongs to an earlier NarwhalFleet", reconciling["message"])
        self.assertEqual(self.rig.jobs, {})
        # Once the garbage collector takes it, the fleet generates its own.
        self.store.clock.advance(60)
        self.ready(controller)
        self.assertTrue(objects.controlled(objects.Owner.of(self.fleet()), self.secret(name)))

    def test_nothing_is_generated_without_the_secret_policy(self):
        self.store.remove(store_kind(VALIDATING_ADMISSION_POLICY_BINDING), None, SECRET_POLICY)
        self.work(self.leader())
        stalled = self.condition(fleet_resource.STALLED)
        self.assertEqual((stalled["status"], stalled["reason"]), ("True", "AdmissionPolicyMissing"))
        self.assertIn(SECRET_POLICY, stalled["message"])
        for generated in fleet_resource.GENERATED_SECRETS:
            self.assertIsNone(self.secret(generated["name"]))

    def test_a_fleet_that_names_its_secrets_needs_no_secret_policy(self):
        self.store.remove(store_kind(VALIDATING_ADMISSION_POLICY_BINDING), None, SECRET_POLICY)
        self.rig.control_secret = {
            "name": kubernetes_cluster.CONTROL_SECRET_NAME,
            "key": kubernetes_cluster.CONTROL_SECRET_KEY,
        }
        self.rig.secret = {
            "name": kubernetes_cluster.SECRET_NAME,
            "key": kubernetes_cluster.SECRET_KEY,
        }
        self.edit(
            {
                "controlTokenSecret": dict(self.rig.control_secret),
                "engines": {"apiKeySecret": dict(self.rig.secret)},
            }
        )
        self.ready()
        for generated in fleet_resource.GENERATED_SECRETS:
            self.assertIsNone(self.secret(generated["name"]))


class PinnedTreeTests(ControllerTest):
    def test_status_reports_the_tree_and_the_engines_discover_pinned(self):
        self.edit(
            {
                "until": "discover",
                "engines": {
                    "nodes": None,
                    "ports": None,
                    "fabricInterface": "fabric0",
                    "nodeCount": 2,
                    "model": {"treeSha256": None},
                },
            }
        )
        self.ready()
        self.assertEqual(self.status()["model"], {"treeSha256": kubernetes_cluster.TREE})
        # Two nodes of two GPUs keep two engines through the loss of either: four engines.
        self.assertEqual(self.status()["engines"], "0/4")
        # A fleet that sets its tree reports none.
        self.edit({"engines": {"model": {"treeSha256": kubernetes_cluster.TREE}}})
        self.work(self.leader("controller-b"))
        self.assertNotIn("model", self.status())


class ReleaseImageTests(ControllerTest):
    """A fleet with spec.release runs the images of the release's manifest wherever it names none.

    The chart carries the manifest in releaseManifest.
    """

    HAPROXY = "registry.example/release-haproxy@sha256:" + "1" * 64
    HOST = "registry.example/release-host@sha256:" + "2" * 64
    ENGINE = "registry.example/release-engine@sha256:" + "3" * 64

    def manifest(self, **images: str) -> bytes:
        backend = kubernetes_target.engine_backend_name(self.rig.env)
        references = {
            # The controller's own image, copied to another registry at the same digest.
            "narwhal": "ghcr.io/athrael-soju/narwhal@"
            + kubernetes_target.image_digest(NARWHAL_IMAGE),
            "narwhal-host": self.HOST,
            **release_manifest.UPSTREAM,
            "haproxy": self.HAPROXY,
            **images,
        }
        document = test_release_manifest.document("1.2.3")
        document["images"] = {
            name: test_release_manifest.entry(reference) for name, reference in references.items()
        }
        document["engines"] = {backend: test_release_manifest.entry(self.ENGINE)}
        return test_release_manifest.encode(document)

    def pinned(self, data: bytes, settings: dict | None = None) -> dict:
        """Return the fleet's variables with spec.release pinning `data`, and no image."""
        fleet = copy.deepcopy(self.rig.fleet)
        fleet["spec"]["release"] = test_release_manifest.fleet(data)["spec"]["release"]
        fleet["spec"]["images"] = {}
        del fleet["spec"]["engines"]["image"]
        found = {**self.rig.settings, "releaseManifest": data.decode(), **(settings or {})}
        return kubernetes_target.settings_env(fleet, found)

    def test_every_pod_runs_an_image_of_the_pinned_release(self):
        data = self.manifest()
        self.settings = Settings.of(
            {**self.rig.settings, "admissionPolicy": POLICY, "releaseManifest": data.decode()}
        )
        release = test_release_manifest.fleet(data)["spec"]["release"]
        self.edit({"release": release, "images": None, "engines": {"image": None}})
        self.ready()
        templates = [
            (obj.get("spec") or {}).get("template", {}).get("spec") or {}
            for obj in self.rig.workloads
        ]
        templates += [pod.get("spec") or {} for pod in self.store.live(POD, NAMESPACE)]
        used = {
            container["image"]
            for spec in templates
            for key in ("initContainers", "containers")
            for container in spec.get(key) or []
        }
        # Every image comes from the manifest, the controller's own image included by digest.
        self.assertEqual(used, {NARWHAL_IMAGE, self.HAPROXY, self.HOST, self.ENGINE})

    def test_an_image_the_fleet_names_overrides_the_release(self):
        data = self.manifest()
        fleet = copy.deepcopy(self.rig.fleet)
        fleet["spec"]["release"] = test_release_manifest.fleet(data)["spec"]["release"]
        env = kubernetes_target.settings_env(
            fleet, {**self.rig.settings, "releaseManifest": data.decode()}
        )
        images = fleet["spec"]["images"]
        self.assertEqual(env[fleet_resource.HAPROXY_IMAGE_ENV], images["haproxy"])
        self.assertEqual(env[fleet_resource.FABRIC_IMAGE_ENV], images["host"])
        self.assertEqual(env["NARWHAL_ENGINE_IMAGE"], fleet["spec"]["engines"]["image"])
        env = self.pinned(data)
        self.assertEqual(env[fleet_resource.HAPROXY_IMAGE_ENV], self.HAPROXY)
        self.assertEqual(env[fleet_resource.FABRIC_IMAGE_ENV], self.HOST)
        self.assertEqual(env["NARWHAL_ENGINE_IMAGE"], self.ENGINE)

    def test_the_release_replaces_the_charts_images_for_those_the_fleet_names_none_of(self):
        chart = "registry.example/chart@sha256:" + "4" * 64
        env = self.pinned(
            self.manifest(),
            {"haproxyImage": chart, "hostImage": chart, "engineImages": {"vllm": chart}},
        )
        self.assertNotIn(chart, env.values())

    def test_a_release_the_chart_does_not_carry_is_refused(self):
        data = self.manifest()
        fleet = copy.deepcopy(self.rig.fleet)
        fleet["spec"]["release"] = test_release_manifest.fleet(data)["spec"]["release"]
        for settings, message in (
            ({}, "carries no release manifest; install it with --set-file releaseManifest="),
            (
                {"releaseManifest": self.manifest(haproxy=self.HOST).decode()},
                "the release manifest's SHA-256 is",
            ),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                kubernetes_target.settings_env(fleet, {**self.rig.settings, **settings})

    def test_a_chart_that_runs_another_releases_images_is_refused(self):
        other = "registry.example/other@sha256:" + "5" * 64
        for name, value in (
            ("narwhal", "images.narwhal"),
            ("prometheus", "monitoring.prometheus.image"),
            ("grafana", "monitoring.grafana.image"),
        ):
            data = self.manifest(**{name: other})
            with (
                self.subTest(image=name),
                self.assertRaisesRegex(
                    ValueError, f"names the {name} image sha256:5+, but the narwhal chart's {value}"
                ),
            ):
                self.pinned(
                    data,
                    {
                        "prometheusImage": release_manifest.UPSTREAM["prometheus"],
                        "grafanaImage": release_manifest.UPSTREAM["grafana"],
                    },
                )

    def test_a_malformed_release_manifest_refuses_only_the_fleets_that_pin_a_release(self):
        # A truncated file, or a manifest kept from a release with another schema, must not stop the
        # controller from starting. Otherwise no fleet reconciles.
        values = {**self.rig.settings, "admissionPolicy": POLICY, "releaseManifest": "{"}
        with self.assertLogs("narwhal.kubernetes_controller", "WARNING") as logged:
            self.settings = Settings.of(values)
        [line] = [record.getMessage() for record in logged.records]
        self.assertIn("releaseManifest: the release manifest is not", line)
        self.assertIn("a fleet that sets spec.release is refused", line)
        # A fleet that pins no release reconciles.
        controller = self.ready()
        # One that pins a release is refused, and says what the chart's manifest holds.
        release = test_release_manifest.fleet(self.manifest())["spec"]["release"]
        self.edit({"release": release})
        self.work(controller)
        stalled = self.condition(fleet_resource.STALLED)
        self.assertEqual((stalled["status"], stalled["reason"]), ("True", "InputRefused"), stalled)
        self.assertIn("spec.release: the release manifest's SHA-256 is", stalled["message"])
        # A setting of the wrong type is the chart's error and stops the controller.
        with self.assertRaisesRegex(ValueError, "releaseManifest must hold a release manifest"):
            Settings.of({**values, "releaseManifest": 3})

    def test_a_fleet_with_a_release_the_chart_does_not_carry_stalls(self):
        release = test_release_manifest.fleet(self.manifest())["spec"]["release"]
        self.edit({"release": release})
        self.work(self.leader())
        self.assertEqual(self.condition(fleet_resource.STALLED).get("reason"), "InputRefused")
        self.assertIn(
            "carries no release manifest", self.condition(fleet_resource.STALLED)["message"]
        )


class StopTests(ControllerTest):
    def router_claims(self) -> None:
        """Create the router-state claims the StatefulSet controller makes, which nothing owns."""
        for pod in objects.ROUTER_PODS:
            self.store.create(
                {
                    "apiVersion": "v1",
                    "kind": "PersistentVolumeClaim",
                    "metadata": {"name": f"{objects.ROUTER_VOLUME}-{pod}", "namespace": NAMESPACE},
                    "spec": {"accessModes": ["ReadWriteOnce"]},
                }
            )

    def claims(self) -> list[str]:
        return sorted(
            c["metadata"]["name"] for c in self.store.live(PERSISTENT_VOLUME_CLAIM, NAMESPACE)
        )

    def test_stopped_deletes_the_workloads_in_order_and_keeps_the_state(self):
        controller = self.ready()
        self.router_claims()
        since = len(self.store.deletes)
        self.edit({"stopped": True})
        self.work(controller)
        stopped = self.condition(fleet_resource.STOPPED)
        self.assertEqual((stopped["status"], stopped["reason"]), ("True", "Stopped"))
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "False")
        self.assertEqual(self.condition(fleet_resource.RECONCILING)["status"], "False")
        self.assertEqual(self.condition(fleet_resource.STALLED)["status"], "False")
        self.assertFalse(self.status()["serving"])
        self.assertEqual(self.status()["engines"], "0/2")
        self.rig.settle()
        self.assertEqual(self.derived(), [])
        deletes = self.store.deletes[since:]
        self.assertTrue(all(d.propagation == "Background" for d in deletes))
        order = [(d.kind, d.name) for d in deletes]
        self.assertLess(
            order.index(("StatefulSet", "router")), order.index(("Deployment", "haproxy"))
        )
        self.assertLess(
            order.index(("Deployment", "haproxy")), order.index(("StatefulSet", "engine"))
        )
        self.assertEqual(self.claims(), ["router-state-router-0", "router-state-router-1"])
        self.assertTrue((self.directory() / "run.json").is_file())
        # Clearing it starts the engines and routers again from the record.
        jobs = len(self.rig.kinds)
        self.edit({"stopped": False})
        self.work(controller)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True", self.status())
        self.assertEqual(self.condition(fleet_resource.STOPPED)["status"], "False")
        self.assertTrue(self.status()["serving"])
        self.assertNotIn("discovery", self.rig.kinds[jobs:])
        self.assertEqual(self.record()["stages"]["engine-start[engine-1]"]["attempt"], 2)

    def test_a_stopped_fleet_reads_stopped_and_names_the_stage_its_last_pass_reached(self):
        self.rig.fail_kind = "preflight"
        controller = self.leader()
        with self.assertLogs(kubernetes_controller.log, "WARNING"):
            self.work(controller)
        self.assertEqual(self.status()["stage"], "preflight")
        self.edit({"stopped": True})
        self.work(controller)
        # Stopping invalidates install and the starts; the Stage column says what happened.
        self.assertEqual(self.status()["stage"], kubernetes_controller.STOPPED_STAGE)
        stopped = self.condition(fleet_resource.STOPPED)
        self.assertEqual((stopped["status"], stopped["reason"]), ("True", "Stopped"))
        self.assertTrue(stopped["message"].endswith("; the last pass reached preflight"), stopped)

    def test_an_unstopped_fleet_does_not_serve_until_its_routers_start_again(self):
        controller = self.ready()
        self.edit({"stopped": True})
        self.work(controller)
        self.assertFalse(self.status()["serving"])
        record = self.record()
        for stage in kubernetes_target.STOP_INVALIDATES:
            statuses = {e["status"] for e in record["stages"].values() if e["stage"] == stage}
            self.assertEqual(statuses, {"invalidated"}, stage)
        self.rig.hold = {"engine-check"}
        seen: list[tuple[bool, set[str]]] = []

        def look() -> None:
            if self.held("engine-check") and not seen:
                routers = {
                    o["metadata"]["name"] for o in self.derived() if o["kind"] == "StatefulSet"
                }
                seen.append((self.status().get("serving"), routers))
                self.rig.released.update(j["metadata"]["name"] for j in self.rig.live_jobs())
                self.rig.hold = set()

        self.rig.on_tick = look
        self.edit({"stopped": False})
        self.work(controller)
        self.rig.on_tick = None
        [(serving, sets)] = seen
        self.assertNotIn("router", sets)
        self.assertFalse(serving)
        self.assertTrue(self.status()["serving"])

    def test_stopped_during_a_stage_cancels_it(self):
        controller = self.leader()
        self.rig.hold = {"profile"}
        stopped = []

        def stop() -> None:
            if self.held("profile") and not stopped:
                stopped.append(True)
                self.edit({"stopped": True})
                controller.pump()

        self.rig.on_tick = stop
        self.work(controller)
        self.rig.on_tick = None
        self.assertEqual(self.record()["stages"]["profile"]["status"], "cancelled")
        self.assertEqual(self.condition(fleet_resource.STOPPED)["status"], "True")
        self.rig.settle()
        self.assertEqual(self.derived(), [])

    def test_deleting_the_fleet_mid_stage_leaves_cleanup_to_the_garbage_collector(self):
        controller = self.leader()
        self.router_claims()
        self.rig.hold = {"profile"}
        deleted: list[int] = []
        directory = self.directory()

        def delete() -> None:
            if self.held("profile") and not deleted:
                deleted.append(len(self.rig.requests))
                self.store.delete(
                    self.fleet_kind, NAMESPACE, fleet_resource.NAME, propagation_policy="Background"
                )
                controller.pump()

        self.rig.on_tick = delete
        self.work(controller)
        self.rig.on_tick = None
        self.rig.settle()
        # No finalizer holds the fleet, and the garbage collector took every derived object.
        with self.assertRaises(ApiError) as missing:
            self.fleet()
        self.assertEqual(missing.exception.code, 404)
        owner = objects.Owner.of(self.rig.fleet)
        found = [obj for kind in (*DERIVED, POD) for obj in self.store.live(kind, NAMESPACE)]
        self.assertEqual([o for o in found if objects.controlled(owner, o)], [])
        self.assertEqual([o["metadata"]["name"] for o in self.store.live(POD, NAMESPACE)], [])
        # The controller wrote nothing to the fleet after it went, and kept its state.
        after = self.writes(deleted[0])
        self.assertNotIn(("patch", fleet_resource.GROUP, f"{fleet_resource.PLURAL}/status"), after)
        self.assertTrue((directory / "run.json").is_file())
        self.assertEqual(self.claims(), ["router-state-router-0", "router-state-router-1"])
        self.assertFalse(controller.work_once())


class LeaseTests(ControllerTest):
    def test_only_the_lease_holder_acts(self):
        leader = self.leader("controller-a")
        other = self.controller("controller-b")
        since = len(self.rig.requests)
        self.assertFalse(other.elect())
        other.pump()
        self.assertFalse(other.work_once())
        self.ready(leader)
        jobs = len(self.rig.kinds)
        since = len(self.rig.requests)
        self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
        other.informer.resync()
        other.pump()
        self.assertFalse(other.elect())
        self.assertFalse(other.work_once())
        self.assertEqual(self.writes(since), [])
        self.assertEqual(self.rig.kinds[jobs:], [])
        lease = self.store.get(LEASE, NAMESPACE, fleet_resource.CONTROLLER_LEASE)
        self.assertEqual(lease["spec"]["holderIdentity"], "controller-a")

    def test_a_holder_stops_acting_before_another_can_take_the_lease(self):
        # client-go's timings: a 15 s lease, renewed within 10 s.
        first = self.controller("controller-a", ttl=kubernetes_controller.LEASE_SECONDS)
        second = self.controller("controller-b", ttl=kubernetes_controller.LEASE_SECONDS)
        first.elect()
        for _ in range(8):
            self.store.clock.advance(kubernetes_controller.RETRY_SECONDS)
            first.elect()
        self.assertTrue(first.lease.valid())
        self.assertFalse(second.elect())
        # The first stops renewing: past its renew deadline it fences, while the second still
        # waits out the lease duration.
        self.store.clock.advance(kubernetes_controller.RENEW_DEADLINE_SECONDS)
        with self.assertRaises(Exited):
            first.fence()
        self.assertEqual(self.exits, [("controller-a", 1)])
        self.assertFalse(second.elect())
        self.store.clock.advance(
            kubernetes_controller.LEASE_SECONDS - kubernetes_controller.RENEW_DEADLINE_SECONDS
        )
        self.assertTrue(second.elect())
        self.assertFalse(first.work_once())

    def test_a_write_after_the_lease_is_lost_mid_pass_is_never_sent(self):
        controller = self.leader()
        self.rig.hold = {"profile"}
        lost: list[int] = []
        valid = patch.object(controller.lease, "valid", return_value=False)

        def lose() -> None:
            if self.held("profile") and not lost:
                lost.append(len(self.rig.requests))
                valid.start()
                self.addCleanup(valid.stop)
                self.rig.hold = set()

        self.rig.on_tick = lose
        controller.pump()
        with self.assertRaises(kubernetes_controller.LeaseLost):
            controller.work_once()
        self.rig.on_tick = None
        self.assertEqual(self.writes(lost[0]), [])
        self.assertIn(("controller-a", "write"), self.exits)

    def crash_at(self, controller: Controller, kind: str) -> bytes:
        """Run until a Job of `kind` runs, then end the controller as a killed pod ends."""
        saved: dict[str, bytes] = {}

        def crash() -> None:
            if self.held(kind) and not saved:
                saved["record"] = (self.directory() / "run.json").read_bytes()
                raise Crash

        self.rig.on_tick = crash
        with self.assertRaises(Crash):
            self.work(controller)
        self.rig.on_tick = None
        return saved["record"]

    def test_a_new_lease_holder_adopts_the_job_a_killed_controller_left_running(self):
        ttl = kubernetes_controller.LEASE_SECONDS
        first = self.leader("controller-a", ttl=ttl)
        self.rig.hold = {"profile"}
        saved = self.crash_at(first, "profile")
        self.left_behind(saved)
        [name] = self.record()["stages"]["profile"]["jobs"]
        self.assertIsNotNone(self.store.get(JOB, NAMESPACE, name))
        # The replacement pod waits for the dead holder's Lease to expire.
        second = self.controller("controller-b", ttl=ttl)
        self.assertFalse(second.elect())
        self.store.clock.advance(ttl)
        self.assertTrue(second.elect())
        self.rig.hold = set()
        self.work(second)
        entry = self.record()["stages"]["profile"]
        self.assertEqual((entry["status"], entry["attempt"], entry["jobs"]), ("passed", 1, [name]))
        self.assertEqual(self.rig.kinds.count("profile"), 1)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True")
        self.assertEqual(self.condition(fleet_resource.STALLED)["status"], "False")
        self.assertEqual(
            self.store.get(LEASE, NAMESPACE, fleet_resource.CONTROLLER_LEASE)["spec"][
                "holderIdentity"
            ],
            "controller-b",
        )

    def test_a_pass_that_waits_on_a_job_past_the_progress_bound_keeps_the_lease(self):
        ttl = kubernetes_controller.LEASE_SECONDS
        controller = self.leader("controller-a", ttl=ttl)
        self.rig.hold = {"profile"}
        started: list[float] = []

        def wait() -> None:
            # The renewal and fence threads, beside a pass that polls its Job.
            controller.renew()
            controller.fence()
            if self.held("profile"):
                started.append(started[0] if started else self.store.clock())
                if self.store.clock() - started[0] > 2 * kubernetes_controller.PROGRESS_SECONDS:
                    self.rig.hold = set()

        self.rig.on_tick = wait
        self.ready(controller)
        self.rig.on_tick = None
        self.assertEqual(self.exits, [])
        self.assertEqual(self.record()["stages"]["profile"]["status"], "passed")

    def test_a_pass_that_shows_no_progress_loses_the_lease_to_the_next_holder(self):
        ttl = kubernetes_controller.LEASE_SECONDS
        first = self.leader("controller-a", ttl=ttl)
        self.rig.hold = {"profile"}
        saved: dict[str, Any] = {}

        def wedge() -> None:
            # The pass hangs, as on a state volume that stopped answering, while the renewal
            # and fence threads go on every RETRY_SECONDS.
            if not self.held("profile") or saved:
                return
            saved["record"] = (self.directory() / "run.json").read_bytes()
            saved["since"] = self.store.clock()
            for _ in range(int(4 * kubernetes_controller.PROGRESS_SECONDS)):
                self.store.clock.advance(kubernetes_controller.RETRY_SECONDS)
                first.renew()
                try:
                    first.fence()
                except Exited:
                    saved["exited"] = self.store.clock()
                    raise Crash from None

        self.rig.on_tick = wedge
        # The process ends at once. Here the pass unwinds, and its writes meet the fence.
        with self.assertRaises((Crash, kubernetes_controller.LeaseLost)):
            self.work(first)
        self.rig.on_tick = None
        silent = saved["exited"] - saved["since"]
        self.assertGreater(silent, kubernetes_controller.PROGRESS_SECONDS)
        self.assertLessEqual(
            silent,
            kubernetes_controller.PROGRESS_SECONDS
            + kubernetes_controller.RENEW_DEADLINE_SECONDS
            + 2 * kubernetes_controller.RETRY_SECONDS,
        )
        self.assertEqual(self.exits[0], ("controller-a", 1))
        self.left_behind(saved["record"])
        [name] = self.record()["stages"]["profile"]["jobs"]
        second = self.controller("controller-b", ttl=ttl)
        self.assertFalse(second.elect())
        self.store.clock.advance(ttl)
        self.assertTrue(second.elect())
        self.rig.hold = set()
        self.ready(second)
        entry = self.record()["stages"]["profile"]
        self.assertEqual((entry["status"], entry["attempt"], entry["jobs"]), ("passed", 1, [name]))
        self.assertEqual(self.rig.kinds.count("profile"), 1)

    def test_a_restarted_controller_adopts_the_job_of_the_uid_its_record_names(self):
        # The uid survives the restart in the run record, so the new controller adopts the
        # Job the killed one created, and that Job alone.
        ttl = kubernetes_controller.LEASE_SECONDS
        first = self.leader("controller-a", ttl=ttl)
        self.rig.hold = {"profile"}
        saved = self.crash_at(first, "profile")
        self.left_behind(saved)
        entry = self.record()["stages"]["profile"]
        [name] = entry["jobs"]
        uid = self.store.get(JOB, NAMESPACE, name)["metadata"]["uid"]
        self.assertEqual(entry["job_uids"], {name: uid})
        second = self.controller("controller-b", ttl=ttl)
        second.elect()
        self.store.clock.advance(ttl)
        self.rig.hold = set()
        self.ready(second)
        entry = self.record()["stages"]["profile"]
        self.assertEqual((entry["status"], entry["attempt"]), ("passed", 1))
        self.assertEqual(entry["job_uids"], {name: uid})
        self.assertEqual(self.rig.kinds.count("profile"), 1)
        # The passed attempt deleted the Job it adopted, by that uid.
        self.assertIn((name, uid), self.rig.preconditions)

    def test_a_restarted_controller_adopts_every_job_of_a_multi_job_stage(self):
        ttl = kubernetes_controller.LEASE_SECONDS
        first = self.leader("controller-a", ttl=ttl)
        self.rig.hold = {"fabric-probe"}
        saved = self.crash_at(first, "fabric-probe")
        self.left_behind(saved)
        names = self.record()["stages"]["discover"]["jobs"]
        self.assertEqual(len(names), 4)
        second = self.controller("controller-b", ttl=ttl)
        second.elect()
        self.store.clock.advance(ttl)
        self.rig.hold = set()
        self.ready(second)
        self.assertEqual(self.rig.kinds.count("discovery"), 2)
        self.assertEqual(self.rig.kinds.count("fabric-probe"), 2)
        self.assertEqual(self.record()["stages"]["discover"]["jobs"], names)

    def test_an_interrupted_attempt_is_retried_and_adopted_and_never_stalls(self):
        controller = self.leader()
        self.rig.hold = {"profile"}

        def refuse_logs() -> None:
            if self.held("profile") and not self.rig.calls["logs refused"]:
                self.rig.calls["logs refused"] += 1
                self.rig.hold = set()
                self.store.fail(
                    "logs", POD, code=403, message="forbidden", times=kubernetes_target.LOG_TRIES
                )

        self.rig.on_tick = refuse_logs
        controller.elect()
        controller.pump()
        self.assertTrue(controller.work_once())
        self.rig.on_tick = None
        self.assertEqual(self.record()["stages"]["profile"]["status"], "interrupted")
        reconciling = self.condition(fleet_resource.RECONCILING)
        self.assertEqual((reconciling["status"], reconciling["reason"]), ("True", "Retrying"))
        self.assertEqual(self.condition(fleet_resource.STALLED)["status"], "False")
        # The fleet comes back after the queue's backoff, and the pass adopts the Job.
        self.assertFalse(controller.work_once())
        self.store.clock.advance(1)
        self.work(controller)
        entry = self.record()["stages"]["profile"]
        self.assertEqual((entry["status"], entry["attempt"]), ("passed", 1))
        self.assertEqual(self.rig.kinds.count("profile"), 1)
        self.assertEqual(self.condition(fleet_resource.READY)["status"], "True")

    def test_a_signal_ends_the_process_without_touching_any_job(self):
        since = len(self.rig.requests)
        with (
            patch.object(kubernetes_controller.os, "_exit", side_effect=Exited) as exited,
            self.assertRaises(Exited),
        ):
            kubernetes_controller._exit_now(signal.SIGTERM, None)
        exited.assert_called_once_with(0)
        self.assertEqual(self.rig.requests[since:], [])


class KeyCheckTests(ControllerTest):
    def key_checks(self, since: int = 0) -> list[dict]:
        return [e for e in self.rig.created[since:] if e["kind"] == "key-check"]

    def test_the_key_is_checked_after_an_edit_or_a_request_or_once_a_period(self):
        controller = self.ready()
        self.assertEqual(len(self.key_checks()), 1)
        created = len(self.rig.created)
        for _ in range(3):
            self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
            controller.informer.resync()
            self.work(controller)
        self.assertEqual(self.key_checks(created), [])
        self.store.clock.advance(self.settings.key_check_period)
        controller.informer.resync()
        self.work(controller)
        self.assertEqual(len(self.key_checks(created)), 1)
        created = len(self.rig.created)
        self.annotate({fleet_resource.REQUESTED_AT: "2026-11-28T11:00:00Z"})
        self.work(controller)
        self.assertEqual(len(self.key_checks(created)), 1)
        created = len(self.rig.created)
        self.edit({"slo": {"ttftS": "5"}})
        self.work(controller)
        self.assertEqual(len(self.key_checks(created)), 1)

    def test_the_period_comes_from_the_settings(self):
        self.settings = Settings.of(
            {**self.rig.settings, "admissionPolicy": POLICY, "keyCheckPeriodSeconds": 30}
        )
        controller = self.ready()
        created = len(self.rig.created)
        self.store.clock.advance(kubernetes_controller.RESYNC_SECONDS)
        controller.informer.resync()
        self.work(controller)
        self.assertEqual(len(self.key_checks(created)), 1)

    def test_a_key_checks_log_and_kept_files_go_once_read(self):
        def keep(obj: dict, old: dict | None) -> None:
            labels = obj["metadata"].get("labels") or {}
            if old is None and labels.get(fleet_resource.GATE_LABEL) == "key-check":
                entry = entry_of(obj)
                kept = self.state / entry["keep"]
                kept.mkdir(parents=True)
                (kept / "log").write_text("kept\n")

        self.store.validators[JOB].append(keep)
        controller = self.ready()
        # A later check writes its log beside the run record.
        self.store.clock.advance(self.settings.key_check_period)
        controller.informer.resync()
        self.work(controller)
        self.assertEqual(len(self.key_checks()), 2)
        kept = self.state / "deploy" / "key-check"
        self.assertTrue(kept.is_dir())
        self.assertEqual(list(kept.iterdir()), [])
        self.assertEqual(list((self.directory() / "live").rglob("*.log")), [])

    def test_a_key_check_a_stopped_controller_left_is_deleted_not_adopted(self):
        ttl = kubernetes_controller.LEASE_SECONDS
        first = self.ready(self.leader("controller-a", ttl=ttl))
        # The next check, with the recorded salt, is under way when the process is killed.
        self.store.clock.advance(self.settings.key_check_period)
        first.informer.resync()
        self.rig.hold = {"key-check"}

        def crash() -> None:
            if self.held("key-check"):
                raise Crash

        self.rig.on_tick = crash
        # A killed process runs no cleanup.
        with (
            patch.object(kubernetes_target.KubernetesDeployment, "remove"),
            self.assertRaises(Crash),
        ):
            self.work(first)
        self.rig.on_tick = None
        [name] = {e["name"] for e in self.key_checks()}
        self.assertIsNotNone(self.store.get(JOB, NAMESPACE, name))
        second = self.controller("controller-b", ttl=ttl)
        second.elect()
        self.store.clock.advance(ttl)
        self.rig.hold = set()
        self.ready(second)
        # Its HMAC may be of an earlier key, so the Job is made again rather than adopted.
        self.assertEqual(len(self.key_checks()), 3)
        deletes = [d for d in self.store.deletes if d.name == name and d.kind == "Job"]
        self.assertTrue(deletes and all(d.propagation == "Background" for d in deletes))
        self.rig.settle()
        self.assertEqual(self.rig.live_jobs(), [])


class WeakKeyTests(ControllerTest):
    def test_a_weak_key_stalls_the_fleet_until_a_request_after_the_fix(self):
        self.rig.set_key("short-key")
        controller = self.leader()
        self.work(controller)
        stalled = self.condition(fleet_resource.STALLED)
        self.assertEqual((stalled["status"], stalled["reason"]), ("True", "InputRefused"))
        self.assertIn(
            f"the key {kubernetes_cluster.SECRET_KEY} of the Secret "
            f"{kubernetes_cluster.SECRET_NAME} holds fewer than 32 random bytes",
            stalled["message"],
        )
        self.assertNotIn("short-key", json.dumps(self.status()))
        self.assertEqual(self.rig.kinds, ["key-check"])
        # A resync starts no other key check while the stall holds.
        self.store.clock.advance(self.settings.key_check_period)
        controller.informer.resync()
        self.work(controller)
        self.assertEqual(self.rig.kinds, ["key-check"])
        self.rig.set_key("ab" * 32)
        self.annotate({fleet_resource.REQUESTED_AT: "2026-11-28T11:00:00Z"})
        self.ready(controller)


class ReplayTests(ControllerTest):
    def test_every_write_whose_reply_is_lost_is_replayed_safely(self):
        faults = [
            ("create", lambda: JOB, None),
            ("apply", lambda: STATEFUL_SET, None),
            ("apply", lambda: CONFIG_MAP, None),
            ("patch", lambda: POD, None),
            ("delete", lambda: JOB, None),
            ("patch", lambda: self.fleet_kind, fleet_resource.NAME),
            ("create", lambda: LEASE, None),
            ("replace", lambda: LEASE, None),
        ]
        for verb, kind, name in faults:
            with self.subTest(verb=verb, kind=kind().kind):
                self.doCleanups()
                self.setUp()
                controller = self.controller()
                self.store.fail(verb, kind(), name=name, code=504, commit=True)
                controller.elect()
                for _ in range(2):
                    self.store.clock.advance(TTL / 2)
                    controller.elect()
                self.work(controller)
                self.assertFalse(
                    [f for f in self.store.faults if f.verb == verb], "the fault never fired"
                )
                self.assertEqual(self.rig.kinds, JOBS)
                self.assertEqual(
                    self.condition(fleet_resource.READY).get("status"), "True", self.status()
                )
                # The controller's own Lease, once, beside the one the rig's routers elect on.
                leases = sorted(
                    lease["metadata"]["name"] for lease in self.store.live(LEASE, NAMESPACE)
                )
                self.assertEqual(
                    leases, sorted([fleet_resource.CONTROLLER_LEASE, objects.ROUTER_LEASE])
                )


class ProgressTests(unittest.TestCase):
    @staticmethod
    def entry(stage: str, instance: str, status: str) -> dict:
        return {
            "stage": stage,
            "instance": instance,
            "status": status,
            "reasons": [],
            "started_at": 1.0,
            "ended_at": 2.0,
        }

    def test_an_engine_stage_counts_every_engine_before_each_starts(self):
        record = {
            "stages": {
                "access": self.entry("access", "", run_record.PASSED),
                "engine-start/engine-1": self.entry("engine-start", "engine-1", "running"),
            }
        }
        found = kubernetes_controller.progress(record, until=None, engines=2)
        self.assertEqual(found.stages["engine-start"], {"passed": 0, "total": 2})
        # A run stage runs once, whatever the engine count.
        self.assertEqual(found.stages["access"]["total"], 1)

    def test_a_serving_fleet_keeps_serving_while_router_start_runs_again(self):
        def at(status: str) -> dict:
            entry = self.entry("router-start", "", status)
            if status in (run_record.FAILED, run_record.TIMEOUT):
                entry["failure"] = {"message": "the router-check Job failed"}
            return {"stages": {"router-start": entry}}

        progress = kubernetes_controller.progress
        self.assertTrue(progress(at(run_record.PASSED), until=None, engines=2).serving)
        # The first router-start serves nothing until it passes.
        self.assertFalse(progress(at(run_record.RUNNING), until=None, engines=2).serving)
        # A rerun rolls the routers one at a time, so the fleet still serves.
        rerun = progress(at(run_record.RUNNING), until=None, engines=2, was_serving=True)
        self.assertTrue(rerun.serving)
        for status in (run_record.FAILED, run_record.TIMEOUT):
            with self.subTest(status=status):
                failed = progress(at(status), until=None, engines=2, was_serving=True)
                self.assertFalse(failed.serving)
        stopped = progress(
            at(run_record.RUNNING), until=None, engines=2, stopped=True, was_serving=True
        )
        self.assertFalse(stopped.serving)

    def test_entries_from_before_discover_stopped_the_engines_serve_and_count_nothing(self):
        def record(router: str, started: float) -> dict:
            entries = {
                "router-start": {**self.entry("router-start", "", router), "started_at": started},
                "engine-check/engine-1": {
                    **self.entry("engine-check", "engine-1", run_record.PASSED),
                    "started_at": 30.0,
                },
                "engine-check/engine-2": self.entry("engine-check", "engine-2", run_record.PASSED),
            }
            return {"stages": entries}

        progress = kubernetes_controller.progress
        before = progress(record(run_record.PASSED, 1.0), until=None, engines=2)
        self.assertEqual((before.serving, before.engines), (True, "2/2"))
        # discover stopped the engines at 20: the router entry and engine-2's check are older.
        down = progress(
            record(run_record.PASSED, 1.0), until=None, engines=2, engines_stopped_at=20.0
        )
        self.assertEqual((down.serving, down.engines), (False, "1/2"))
        # router-start runs again after the stop. The fleet served nothing in between, so it was not
        # serving. It serves again only once the stage passes.
        running = progress(
            record(run_record.RUNNING, 40.0), until=None, engines=2, engines_stopped_at=20.0
        )
        self.assertFalse(running.serving)
        passed = progress(
            record(run_record.PASSED, 40.0), until=None, engines=2, engines_stopped_at=20.0
        )
        self.assertTrue(passed.serving)
        # The engines a lost node or the routers hold out count once, by the same entries.
        self.assertEqual(
            kubernetes_controller._without(
                "1/2", record(run_record.PASSED, 1.0), {"engine-2"}, 20.0
            ),
            "1/2",
        )
        self.assertEqual(
            kubernetes_controller._without(
                "1/2", record(run_record.PASSED, 1.0), {"engine-1"}, 20.0
            ),
            "0/2",
        )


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
            # Every Job that runs Narwhal code runs this image, so the controller needs it.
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
            exports = kubernetes_controller.read_state_exports(
                Path("/narwhal-state"), mountinfo=mountinfo
            )
            self.assertEqual(exports, (("nfs.example.com", "/exports/state"),))
            missing = Path(folder) / "missing"
            self.assertEqual(kubernetes_controller.read_state_exports(Path("/x"), missing), ())
        settings = Settings.of(good).backed_by(exports)
        self.assertEqual(settings.policy.state_exports, exports)
        # The fleet's own variables, as the controller derives them, go through the same check.
        source = {"nfs": {"server": "nfs.example.com", "path": "/exports/state/runs"}}
        fleet = {"spec": {"engines": {"modelVolume": source}}}
        with self.assertRaisesRegex(ValueError, "the export behind the state volume"):
            fleet_resource.check_model_volume(fleet, settings.policy)
        with self.assertRaisesRegex(ValueError, "the export behind the state volume"):
            fleet_resource.check_model_volume(
                fleet, fleet_resource.VolumePolicy.from_values(settings.values)
            )
        source["nfs"]["path"] = "/exports/models"
        fleet_resource.check_model_volume(fleet, settings.policy)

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
