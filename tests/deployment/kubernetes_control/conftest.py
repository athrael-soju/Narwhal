"""Share a fake API, a fake Lease, settings and fleets across the controller tests."""

from __future__ import annotations

import base64
import copy
import hashlib
import itertools
import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from narwhal import provenance
from narwhal.deployment.kubernetes import inputs as k8s_inputs
from narwhal.deployment.kubernetes import rollout
from narwhal.deployment.kubernetes.cluster import ApiCluster
from narwhal.deployment.kubernetes.controller.controller import Controller
from narwhal.deployment.kubernetes.controller.reconcile import (
    VALIDATING_ADMISSION_POLICY,
    VALIDATING_ADMISSION_POLICY_BINDING,
)
from narwhal.deployment.kubernetes.controller.settings import Settings
from narwhal.deployment.kubernetes.target.deployment import FLEET, KubernetesDeployment
from narwhal.deployment.pipeline import run_record
from narwhal.deployment.spec.fleet_resource.crd import crd
from narwhal.runtime.kubernetes_api import (
    CUSTOM_RESOURCE_DEFINITION,
    NODE,
    POD,
    ApiClient,
    Conflict,
    Connection,
    Kind,
    KubernetesError,
    Listing,
    WatchEvent,
)

NAMESPACE = "narwhal"

# The source digest and the first API client take over 1 s, once per process.
provenance.source_digest()
ApiClient(Connection("http://api.example.com", NAMESPACE), field_manager="tests").close()

FLEET_UID = "11111111-2222-3333-4444-555555555555"
NARWHAL_IMAGE = "registry.example.com/narwhal@sha256:" + "a" * 64
ENGINE_IMAGE = "registry.example.com/engine@sha256:" + "b" * 64
HOST_IMAGE = "registry.example.com/host@sha256:" + "d" * 64
TREE = "c" * 64
GPU = "gpu.example.com/gpu"
POLICY = "narwhal-narwhal"
JOB_UID_LABEL = "batch.kubernetes.io/controller-uid"
OWNER = {
    "apiVersion": "narwhal-inference.com/v1alpha1",
    "kind": "NarwhalFleet",
    "name": "fleet",
    "uid": FLEET_UID,
    "controller": True,
}
KEY_REPORT = {"hmac_sha256": "e" * 64, "control_hmac_sha256": "f" * 64, "engine_key_weak": False}


class FakeApi:
    """Answer the `ApiClient` verbs from memory and raise the errors a test queues."""

    def __init__(self) -> None:
        self.namespace = NAMESPACE
        self.objects: dict[tuple[str, str], dict[str, Any]] = {}
        self.events: list[WatchEvent] = []
        self.logs: dict[str, bytes] = {}
        self.failures: dict[tuple[str, str], list[Exception]] = {}
        self.writes: list[tuple[str, str, str]] = []
        self.run_job: Callable[[dict[str, Any]], tuple] | None = None
        self._serial = itertools.count(1)

    def fail(self, verb: str, kind: str, *errors: Exception) -> None:
        self.failures.setdefault((verb, kind), []).extend(errors)

    def _call(self, verb: str, kind: Kind, name: str = "") -> None:
        if queued := self.failures.get((verb, kind.kind)):
            raise queued.pop(0)
        if verb not in ("get", "list", "log"):
            self.writes.append((verb, kind.kind, name))

    def put(self, kind: Kind, obj: Mapping[str, Any], event: str | None = None) -> dict[str, Any]:
        stored = copy.deepcopy(dict(obj))
        metadata = stored.setdefault("metadata", {})
        serial = next(self._serial)
        metadata.setdefault("uid", f"00000000-0000-4000-8000-{serial:012d}")
        if kind.namespaced:
            metadata.setdefault("namespace", self.namespace)
        metadata["resourceVersion"] = str(serial)
        stored.setdefault("kind", kind.kind)
        self.objects[(kind.plural, metadata["name"])] = stored
        if event:
            self.events.append(WatchEvent(event, copy.deepcopy(stored)))
        return copy.deepcopy(stored)

    def get(self, kind: Kind, name: str, **_: Any) -> dict[str, Any] | None:
        self._call("get", kind)
        return copy.deepcopy(self.objects.get((kind.plural, name)))

    def list(self, kind: Kind, *, labels: Mapping[str, str] | None = None, **_: Any) -> Listing:
        self._call("list", kind)
        items = [
            copy.deepcopy(obj)
            for (plural, _), obj in sorted(self.objects.items())
            if plural == kind.plural
            and (labels or {}).items() <= (obj["metadata"].get("labels") or {}).items()
        ]
        return Listing(items, str(next(self._serial)))

    def watch(self, kind: Kind, **_: Any) -> Iterator[WatchEvent]:
        events, self.events = self.events, []
        return iter(events)

    def create(self, kind: Kind, obj: Mapping[str, Any]) -> dict[str, Any]:
        name = obj["metadata"]["name"]
        self._call("create", kind, name)
        if (kind.plural, name) in self.objects:
            raise Conflict(409, "AlreadyExists", f"{kind.kind} {name} exists")
        stored = self.put(kind, obj)
        if kind.kind == "Job" and self.run_job is not None:
            condition, log, *pod_status = self.run_job(stored)
            kind_name, _, reason = condition.partition(":")
            ended = {"type": kind_name, "status": "True", "reason": reason}
            self.objects[(kind.plural, name)]["status"] = {"conditions": [ended]}
            phase = "Succeeded" if kind_name == "Complete" else "Failed"
            self.put(POD, job_pod(stored, phase, **(pod_status[0] if pod_status else {})))
            self.logs[f"{name}-pod"] = log.encode()
        return copy.deepcopy(self.objects[(kind.plural, name)])

    def apply(self, kind: Kind, obj: Mapping[str, Any], **_: Any) -> dict[str, Any]:
        self._call("apply", kind, obj["metadata"]["name"])
        return self.put(kind, obj)

    def patch(self, kind: Kind, name: str, operations: Sequence[Mapping], **_: Any) -> dict:
        self._call("patch", kind, name)
        stored = copy.deepcopy(self.objects[(kind.plural, name)])
        for operation in operations:
            parts = [p.replace("~1", "/") for p in operation["path"][1:].split("/")]
            node: Any = stored
            for part in parts[:-1]:
                node = node[int(part)] if isinstance(node, list) else node[part]
            last: Any = int(parts[-1]) if isinstance(node, list) else parts[-1]
            if operation["op"] == "test" and node.get(last) != operation["value"]:
                raise KubernetesError(422, "Invalid", f"test of {operation['path']} failed")
            if operation["op"] == "add":
                node[last] = copy.deepcopy(operation["value"])
            elif operation["op"] == "remove":
                del node[last]
        self.objects[(kind.plural, name)] = stored
        return copy.deepcopy(stored)

    def delete(self, kind: Kind, name: str, **_: Any) -> bool:
        self._call("delete", kind, name)
        found = self.objects.pop((kind.plural, name), None)
        if found is not None and kind.kind == "Job":
            uid = found["metadata"]["uid"]
            for key, pod in list(self.objects.items()):
                if (pod["metadata"].get("labels") or {}).get(JOB_UID_LABEL) == uid:
                    del self.objects[key]
        return found is not None

    def log(self, pod: str, **_: Any) -> bytes:
        self._call("log", POD)
        return self.logs[pod]

    def deleted(self, kind: str) -> list[str]:
        return [name for verb, k, name in self.writes if verb == "delete" and k == kind]


class FakeLease:
    """Answer the controller's Lease calls as the test sets them."""

    def __init__(self, owned: bool = True, is_valid: bool = True) -> None:
        self.owned = owned
        self.is_valid = is_valid
        self.claims = 0
        self.renewals = 0
        self.error: Exception | None = None

    def valid(self) -> bool:
        return self.is_valid

    def claim(self) -> bool:
        self.claims += 1
        if self.error:
            raise self.error
        return self.owned

    def renew(self) -> bool:
        self.renewals += 1
        if self.error:
            raise self.error
        return self.owned


class Clock:
    """Fake clock that a test or `sleep` moves forward."""

    def __init__(self) -> None:
        self.now = 1_700_000_000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def status(api: FakeApi, name: str = "fleet") -> dict[str, Any]:
    """Read the status of fleet `name` from the fake API."""
    return api.objects[("narwhalfleets", name)].get("status") or {}


def condition(api: FakeApi, kind: str, name: str = "fleet") -> tuple[str, str, str]:
    """Read the status, reason and message of condition `kind`."""
    found = next(c for c in status(api, name)["conditions"] if c["type"] == kind)
    return found["status"], found["reason"], found["message"]


def job_pod(job: Mapping[str, Any], phase: str, **status: Any) -> dict[str, Any]:
    """Build the pod of `job` in `phase`."""
    exit_code = 0 if phase == "Succeeded" else 1
    gate = {"name": "gate", "state": {"terminated": {"exitCode": exit_code}}}
    uid = job["metadata"]["uid"]
    return {
        "metadata": {
            "name": f"{job['metadata']['name']}-pod",
            "labels": {JOB_UID_LABEL: uid, "batch.kubernetes.io/job-name": job["metadata"]["name"]},
            "ownerReferences": [{"kind": "Job", "uid": uid, "controller": True}],
        },
        "status": {"phase": phase, "containerStatuses": [gate], **status},
    }


def ready_node(name: str, gpus: str = "1", **allocatable: str) -> dict[str, Any]:
    """Build a Ready node with `gpus` GPUs."""
    return {
        "metadata": {"name": name},
        "status": {
            "allocatable": {GPU: gpus, **allocatable},
            "conditions": [{"type": "Ready", "status": "True"}],
        },
    }


def gate_log(files: Mapping[str, bytes], before: str = "") -> str:
    """Write the gate Job log that returns `files`."""
    lines = [before] if before else []
    lines += [f"narwhal-file {n} {base64.b64encode(d).decode()}" for n, d in files.items()]
    manifest = {
        n: {"sha256": hashlib.sha256(d).hexdigest(), "size": len(d)} for n, d in files.items()
    }
    return "\n".join([*lines, "narwhal-manifest " + json.dumps(manifest)]) + "\n"


def key_check(report: Mapping[str, Any] = KEY_REPORT) -> Callable[[dict], tuple[str, str]]:
    """Complete each Job with the key check `report`."""
    return lambda job: ("Complete", gate_log({"key.json": json.dumps(report).encode()}))


def add_stage(directory: Path, stage: str, instance: str = "", **fields: Any) -> Path:
    """Record a passed attempt of `stage` and return its directory."""
    record = run_record.read(directory)
    attempt = f"stages/{stage}/{instance + '/' if instance else ''}attempt-1"
    entry = {**record["stages"]["access"], "stage": stage, "instance": instance}
    entry.update(directory=attempt, outputs=[], **fields)
    record["stages"][run_record.key(stage, instance)] = entry
    run_record.write(directory, record)
    (directory / attempt).mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory / attempt


@pytest.fixture
def settings_values() -> dict[str, Any]:
    """controller.json as the narwhal chart writes it."""
    return {
        "stateClaim": "narwhal-state",
        "engineServiceAccount": "narwhal-engine",
        "admissionPolicy": POLICY,
        "image": NARWHAL_IMAGE,
        "hostImage": HOST_IMAGE,
        "engineImages": {"vllm": ENGINE_IMAGE},
        "runAsUser": 10002,
        "runAsGroup": 10002,
        "sidecarUser": 10003,
        "fleet": "fleet",
    }


@pytest.fixture
def settings(settings_values: dict[str, Any]) -> Settings:
    """Build the controller settings from `settings_values`."""
    return Settings.of(settings_values)


@pytest.fixture
def fleet() -> dict[str, Any]:
    """Fleet with two engines on the nodes gpu-a and gpu-b."""
    return {
        "apiVersion": "narwhal-inference.com/v1alpha1",
        "kind": "NarwhalFleet",
        "metadata": {"name": "fleet", "namespace": NAMESPACE, "uid": FLEET_UID, "generation": 1},
        "spec": {
            "engines": {
                "model": {"name": "test-model", "treeSha256": TREE},
                "modelVolume": {"persistentVolumeClaim": {"claimName": "models"}},
                "resources": {"gpu": GPU},
                "nodes": [{"node": "gpu-a"}, {"node": "gpu-b"}],
            },
            "slo": {"ttftS": "2.0", "tpotS": "0.1"},
            "until": "access",
        },
    }


@pytest.fixture
def api() -> FakeApi:
    """Fake API with the CRD, the admission policies and two Ready nodes."""
    api = FakeApi()
    api.put(CUSTOM_RESOURCE_DEFINITION, crd())
    for name in (POLICY, f"{POLICY}-secrets"):
        api.put(VALIDATING_ADMISSION_POLICY, {"metadata": {"name": name}})
        binding = {"policyName": name, "validationActions": ["Deny"]}
        api.put(VALIDATING_ADMISSION_POLICY_BINDING, {"metadata": {"name": name}, "spec": binding})
    for name in ("gpu-a", "gpu-b"):
        api.put(NODE, ready_node(name))
    api.run_job = key_check()
    return api


@pytest.fixture
def clock() -> Clock:
    """Fake clock for the controller and the deployment."""
    return Clock()


@pytest.fixture
def state(tmp_path: Path) -> Path:
    """State volume of the controller."""
    return tmp_path / "state"


@pytest.fixture
def lease() -> FakeLease:
    """Held, valid Lease of the controller."""
    return FakeLease()


@pytest.fixture
def make_controller(
    api: FakeApi, settings: Settings, state: Path, clock: Clock, lease: FakeLease
) -> Callable[..., Controller]:
    """Build controllers over the fake API and record their exit codes."""

    def make(**options: Any) -> Controller:
        exits: list[int] = []
        controller = Controller(
            api,  # type: ignore[arg-type]
            settings=options.pop("settings", settings),
            lease=lease,
            state=state,
            clock=clock,
            monotonic=clock,
            exit=exits.append,
            **options,
        )
        controller.exits = exits  # type: ignore[attr-defined]
        return controller

    return make


@pytest.fixture
def controller(make_controller: Callable[..., Controller]) -> Controller:
    """Fleet controller over the fake API."""
    return make_controller()


@pytest.fixture
def run_directory(state: Path) -> Path:
    """Run directory of the test fleet."""
    return state / "runs" / NAMESPACE / FLEET_UID


@pytest.fixture
def env(fleet: dict[str, Any], settings: Settings) -> dict[str, str]:
    """Deployment environment of `fleet`."""
    return rollout.settings_env(fleet, settings.values)


@pytest.fixture
def make_deployment(
    api: FakeApi, env: dict[str, str], tmp_path: Path, clock: Clock
) -> Callable[..., KubernetesDeployment]:
    """Build deployments of the fleet over the fake API and collect their announcements."""

    def make(**options: Any) -> KubernetesDeployment:
        directory = tmp_path / "run"
        directory.mkdir(mode=0o700, exist_ok=True)
        deployment = KubernetesDeployment(
            directory,
            options.pop("env", env),
            cluster=lambda env, logs: ApiCluster(api),  # type: ignore[arg-type]
            state_root=options.pop("state_root", tmp_path),
            **options,
        )
        deployment.clock = clock
        deployment.sleep = clock.sleep
        deployment.lines = []  # type: ignore[attr-defined]
        deployment.announce = deployment.lines.append  # type: ignore[attr-defined]
        return deployment

    return make


@pytest.fixture
def deployment(make_deployment: Callable[..., KubernetesDeployment]) -> KubernetesDeployment:
    """Deployment of the fleet over the fake API."""
    return make_deployment()


@pytest.fixture
def live_fleet(api: FakeApi, fleet: dict[str, Any]) -> dict[str, Any]:
    """Store `fleet` in the fake API."""
    return api.put(FLEET, fleet)


@pytest.fixture
def stage_inputs(env: dict[str, str], settings: Settings) -> dict[str, Any]:
    """Stage inputs of `env`."""
    return k8s_inputs.inputs(env, policy=settings.policy)


@pytest.fixture
def accessed(
    deployment: KubernetesDeployment, live_fleet: dict[str, Any], stage_inputs: dict[str, Any]
) -> KubernetesDeployment:
    """Deployment after a run that passed `access`."""
    deployment.runner().run(stage_inputs, until="access")
    return deployment
