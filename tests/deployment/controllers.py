"""A fleet controller run against the fake Kubernetes cluster."""

import contextlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from narwhal.deployment.kubernetes import objects
from narwhal.deployment.kubernetes.controller import controller as fleet_controller
from narwhal.deployment.kubernetes.controller import fencing
from narwhal.deployment.kubernetes.controller.controller import Controller
from narwhal.deployment.kubernetes.controller.reconcile import (
    VALIDATING_ADMISSION_POLICY,
    VALIDATING_ADMISSION_POLICY_BINDING,
)
from narwhal.deployment.kubernetes.controller.settings import Settings
from narwhal.deployment.kubernetes.target import deployment as kubernetes_target
from narwhal.deployment.spec.fleet_resource import identity as fleet_resource
from narwhal.runtime.kubernetes_api import ApiClient, Connection
from narwhal.runtime.kubernetes_lease import KubernetesLease
from tests.deployment.kubernetes_cluster import (
    CONFIG_MAP,
    DEPLOYMENT,
    JOB,
    NAMESPACE,
    SERVER,
    SERVICE,
    STATEFUL_SET,
    Kind,
    Rig,
)


class Exited(Exception):
    """`os._exit`, as a test's controller calls it."""


POLICY = f"{NAMESPACE}-narwhal"

# Test Leases last an hour, so a pass on the rig's clock never outlasts one. The controller's own
# timings are client-go's.
TTL = 3600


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
            return fencing.fenced_client(
                Connection(SERVER, NAMESPACE),
                lease,
                timeout_s=timeout_s,
                lost=lambda: self.exits.append((holder, "write")),
                transport=self.rig.transport,
                sleep=lambda seconds: None,
            )

        return Controller(
            fenced(10.0),
            writer=fenced(fleet_controller.WRITE_TIMEOUT_SECONDS),
            settings=self.settings,
            lease=lease,
            state=self.state,
            clock=self.store.clock,
            monotonic=self.store.clock,
            exit=exit,
        )

    def leader(self, holder: str = "controller-a", *, ttl: int = TTL) -> Controller:
        controller = self.controller(holder, ttl=ttl)
        self.assertFalse(controller.elect())
        for _ in range(2):
            self.store.clock.advance(ttl / 2)
            controller.elect()
        self.assertTrue(controller.elect())
        return controller

    def work(self, controller: Controller) -> int:
        for count in range(20):
            controller.elect()
            controller.pump()
            controller.exports.export_once()
            controller.grafana.grafana_admin_once()
            if not controller.work_once():
                return count
        raise AssertionError("the queue never emptied")

    def fleet(self) -> dict:
        return self.store.get(self.fleet_kind, NAMESPACE, fleet_resource.NAME)

    def status(self) -> dict:
        return self.fleet().get("status") or {}

    def condition(self, kind: str) -> dict:
        found = {c["type"]: c for c in self.status().get("conditions") or []}
        return found.get(kind) or {}

    def edit(self, spec: dict) -> None:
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
        record = json.loads(data)
        ended = subprocess.Popen([sys.executable, "-c", "pass"])
        ended.wait()
        record["lock"]["owner"]["pid"] = ended.pid
        (self.directory() / "run.json").write_text(json.dumps(record))


DERIVED = (JOB, CONFIG_MAP, SERVICE, STATEFUL_SET, DEPLOYMENT)


def store_kind(kind: kubernetes_target.Kind) -> Kind:
    return Kind(kind.group, kind.version, kind.kind, kind.plural, namespaced=kind.namespaced)


JOBS = [
    "key-check",
    *("discovery", "fabric-probe") * 2,
    *("prepare",) * 2,
    *("engine-check",) * 2,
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
