"""Run the narwhal chart and the fleet controller on a local kind cluster with no GPUs.

`make chart-e2e` runs this. It creates a kind cluster with a control plane and two workers,
installs the narwhal chart (the CRD from its crds/ directory, the controller, its RBAC, the
admission policy, the NetworkPolicy and monitoring for the cluster's Prometheus Operator), and
applies a
`NarwhalFleet` with `kubectl apply --server-side` only, as a GitOps tool would. It prints one
JSON line per check and fails on the first check that does not hold.

Each worker advertises a fake GPU and a fake RDMA extended resource for each engine it runs, so
the fleet passes `access`. The fleet runs three engines, two of them on the first worker with
their own ports. The stages after it need what kind cannot give: `discover` reads `nvidia-smi` and
`/proc/driver/nvidia` in the engine image, and `engine-prepare` needs the launcher of an
attested backend. So the controller is tested on the stages it can reach:

- with `spec.until: access`, the fleet becomes Ready, and an SLO edit makes it Ready again
  without running `access` again. The API server refuses the fleet with its routers' control
  token in the engine key's Secret key;
- with `spec.until: discover`, one discovery Job for each worker, which takes all its GPUs,
  and an interface probe for each engine start and wait on a model volume whose directory does
  not exist yet. An SLO edit leaves them running; a checkpoint digest edit
  cancels the stage and starts it again with new Jobs;
- deleting the controller pod mid-Job leaves the Jobs alone, and the next controller adopts
  them: the same Jobs, the same attempt, no duplicate and no stall;
- `spec.stopped` deletes the routers, HAProxy and Jobs and keeps the volumes, and clearing it
  starts the stage again;
- a namespace editor's forged engine pod is refused by the admission policy;
- `narwhal deploy plan|run|status|down --target kubernetes`, as a ServiceAccount holding only
  the workstation's documented role, follows the fleet without changing its spec, copies its
  evidence through an export Job the controller makes, and cannot create a Job itself;
- deleting the fleet leaves its objects to garbage collection;
- the fleet made again with `spec.reuseFrom` naming the deleted one becomes Ready, lists it in
  `status.previousRuns`, and the controller keeps its run directory. The redeploy never reaches
  `profile` and `calibrate` on kind, so the controller tests cover their reuse;
- each Kubernetes reference layout of `deploy/layouts`, its site values set to the cluster's
  workers and fakes, applied with kubectl alone, passes `access` on its nodes and starts
  `discover`: a discovery Job for each node and an interface probe for each engine, waiting on
  the model volume. The two-node layout runs four engines, two on each worker.

The serving path runs on two llama.cpp engines that the chart's `directEngines` starts on
CPUs, as `narwhal dev` starts them on a host. A Job measures their nominal profiles and writes
the fleet file, standing in for the gate Jobs. The router pair and HAProxy come from the
controller's own builders, sent as the controller's ServiceAccount with the fleet as their
owner, because the controller builds them only at `router-start`. The test checks that the
routers run on separate workers and refuse `POST /narwhal/engines` without the control token
(which HAProxy does not forward), sends completions through HAProxy, and under a steady stream
deletes the router pod that holds the router Lease: every request must succeed, and none may
wait longer than the 10 seconds HAProxy holds a request while no router is in rotation. Before
the failover, the admission policy must refuse an ephemeral container on a router pod, whose
token renews the router Lease, both before and after it refuses taking the pod's component
label off, and the routers, holding the Lease the chart made, may create no Lease.

The gateway checks then install the pinned Gateway API and Inference Extension CRDs, Istio with
the Inference Extension on, and one Gateway, and upgrade the release into each `gateway.mode`,
each upgrade applying the chart's CRD server-side first, as an upgrade to a new release does.
Through the HTTPRoute to HAProxy and through the InferencePool, completions are served, the
serving routes answer and `/narwhal/state`, `/narwhal/handoff`, `POST /narwhal/engines`,
`POST /narwhal/lifecycle/drain`, `/metrics` and `POST /health` get 404; a pod of the fleet's
namespace cannot reach the endpoint picker. Under a stream through the InferencePool the test
deletes the Lease holder's pod: the picker holds the requests that find no ready holder,
completions resume within the takeover window, every request is tallied as served or as the new
holder's `not_ready` 503, none gets the picker's 503 or reaches a standby, and the picker never
picks the deleted router again. The release then returns to its values.

The cluster, its volumes and the Narwhal image it builds are removed at the end, unless
`--keep` is given.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import copy
import hashlib
import itertools
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(1, str(ROOT))
sys.path.insert(2, str(ROOT / "tools" / "maintenance"))

import gateway_crds
import operator_schemas

from narwhal.config.loading import load as load_fleet
from narwhal.deployment import fleet_resource, kubernetes_cli, kubernetes_target
from narwhal.deployment import kubernetes_objects as objects
from narwhal.deployment.direct_engine_set import direct_values, fleet_engines
from narwhal.deployment.role_env import read_environment
from narwhal.serving.control_token import ROUTER_TOKEN_ENV
from tests.deployment import chart_live, fleet_fixtures
from tests.deployment import layouts as reference_layouts

CHART = ROOT / "deploy" / "helm" / "narwhal"
RELEASE = "narwhal"
NAMESPACE = "narwhal-e2e"
CONTROLLER = f"{RELEASE}-controller"
CONTROLLER_ACCOUNT = f"system:serviceaccount:{NAMESPACE}:{CONTROLLER}"
# A user with the namespace's edit role, who forges an engine pod.
EDITOR = "chart-e2e-editor"
# The workstation's ServiceAccount, which holds the documented workstation role alone.
WORKSTATION = "chart-e2e-workstation"
# The field manager the fleet is applied under, as Argo CD or Flux applies it server-side.
GITOPS_MANAGER = "chart-e2e-gitops"
NODE_IMAGE = (
    "kindest/node:v1.37.0@sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5"
)
# llama.cpp's CPU server image (build 12808) and HAProxy, by registry digest.
ENGINE_IMAGE = (
    "ghcr.io/ggml-org/llama.cpp@sha256:"
    "535b0b2eb8e184668698ebe8204f86ed5e57825965fc5b81b9992c556822e6b9"
)
ENGINE_BINARY = "/app/llama-server"
HAPROXY_IMAGE = (
    "docker.io/library/haproxy@sha256:"
    "8aa6458a9d22a8364a2d2ee9ce93de0cc4a2789e3cf63f0b44adc972863724d7"
)
# The model and fleet settings of the default `narwhal dev` template.
TEMPLATE = ROOT / "src" / "narwhal" / "dev" / "direct-ernie45-03b-v1.json"
MODEL_CACHE = ROOT / "local" / "cache" / "chart-e2e"
SCHEMAS = ROOT / "local" / "schemas"
ENGINES = 2
ENGINE_CPUS = 4
# The fleet's engines by worker: two share the first worker, as engines on one node do, and
# one runs on the second.
FLEET_ENGINES = (0, 0, 1)
# engine-2's own ports beside engine-1's on the first worker.
OWN_PORTS = {
    "engine": 8101,
    "attestation": 8201,
    "sideChannel": 5601,
    "ucxTcpPortRange": "20100-20199",
}
# The fake extended resources each worker advertises, as device plugins would.
GPU = "gpu.example.com/gpu"
RDMA = "rdma.example.com/hca"
# HAProxy holds a request for up to 10 one-second retries while no router is in rotation.
TAKEOVER_WINDOW_S = 10.0
# Seconds one completion of the stream may take once a router serves it.
SERVE_ALLOWANCE_S = 5.0
STREAM_LOOPS = 2
STREAM_BEFORE_S = 15.0
STREAM_AFTER_S = 30.0
# Every worker mounts one host directory here, so a hostPath volume in it is ReadWriteMany.
NODE_VOLUMES = "/var/lib/narwhal-e2e"
SHARED_VOLUMES = {"narwhal-state": "1Gi", "narwhal-engine-shared": "1Gi"}
NODE_MODELS = "/narwhal-models"
STORAGE_CLASS = "narwhal-e2e"
# The direct engines' model claim, and the fleet's, whose directory appears only on demand.
MODEL_CLAIM = "narwhal-models"
FLEET_MODEL_CLAIM = "fleet-model"
FLEET_MODEL_DIR = f"{NODE_VOLUMES}/fleet-model"
# The routers' fleet file and its profiles, in a directory of the state volume that the
# profile Job and the routers mount by its own subPath, as the controller's Jobs mount theirs.
SERVING_DIR = "deploy/chart-e2e"
FLEET_FILE = f"{SERVING_DIR}/fleet.json"
# The routers' control token, which the routes that change membership or lifecycle require.
CONTROL_SECRET = {"name": "router-token-v1", "key": "token"}
GATE_SELECTOR = f"{objects.COMPONENT_LABEL}={objects.GATE}"
GATE_KIND_LABEL = fleet_resource.qualified("gate")
FLEET_KINDS = ("statefulsets", "deployments", "jobs", "services", "configmaps", "pods")
PROFILE_SCRIPT = """
import base64, json, os, sys
from pathlib import Path
from narwhal.backends import load
from narwhal.deployment.direct_start import measure
from narwhal.profiling.model import nominal_profile
from narwhal.profiling.store import ProfileStore
fleet, runtime = json.loads(sys.argv[1]), json.loads(sys.argv[2])
start = load(fleet["engine"]["backend"]).direct_start()
store = ProfileStore(Path(fleet["profiles"]["path"]))
for iid, figures in measure(start, fleet, runtime).items():
    store.put(nominal_profile(iid, prefill_token_s=figures.prefill_token_s,
        token_interval_s=figures.token_interval_s, kv_capacity_tokens=figures.kv_capacity_tokens,
        max_requests=figures.max_requests))
pending = Path(sys.argv[3] + ".pending")
pending.write_text(json.dumps(fleet, indent=2) + "\\n")
os.replace(pending, sys.argv[3])
# The controller gives the routers these files in a ConfigMap, never the state volume.
files = {Path(p).name: base64.b64encode(Path(p).read_bytes()).decode()
         for p in (sys.argv[3], fleet["profiles"]["path"])}
print("router-files", json.dumps(files, sort_keys=True))
print("profiled", ", ".join(engine["iid"] for engine in fleet["engines"]))
"""
# The client streams completions through HAProxy and prints one JSON line per request.
CLIENT_SCRIPT = """
import json, sys, threading, time, urllib.error, urllib.request
url, model, ready_s, duration_s, loops = sys.argv[1], sys.argv[2], *map(float, sys.argv[3:6])
body = json.dumps({"model": model, "prompt": "The capital of France is", "max_tokens": 8,
                   "temperature": 0}).encode()
def complete():
    request = urllib.request.Request(url, body, {"content-type": "application/json"})
    started = time.time()
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            reply = json.load(response)
            status, error = response.status, ""
            if not reply.get("choices"):
                status, error = 0, "no choices"
    except urllib.error.HTTPError as exc:
        status, error = exc.code, exc.read().decode(errors="replace")[:200]
    except Exception as exc:
        status, error = 0, f"{type(exc).__name__}: {exc}"
    return {"start": started, "end": time.time(), "status": status, "error": error}
deadline = time.time() + ready_s
while True:
    first = complete()
    if first["status"] == 200:
        break
    if time.time() > deadline:
        print(json.dumps({"ready": False, **first}), flush=True)
        sys.exit(1)
    time.sleep(1)
print(json.dumps({"ready": True, **first}), flush=True)
stop = time.time() + duration_s
lock = threading.Lock()
def loop():
    while time.time() < stop:
        result = complete()
        with lock:
            print(json.dumps(result), flush=True)
threads = [threading.Thread(target=loop) for _ in range(int(loops))]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join()
print(json.dumps({"done": True}), flush=True)
"""


class Failure(RuntimeError):
    pass


def run(argv: Sequence[str], *, capture: bool = False, check: bool = True, **kwargs: Any) -> str:
    result = subprocess.run(list(argv), check=False, text=True, capture_output=capture, **kwargs)
    if check and result.returncode:
        detail = (result.stderr or result.stdout or "").strip() if capture else ""
        raise Failure(f"{' '.join(argv[:4])} exited {result.returncode}: {detail[-2000:]}")
    return result.stdout if capture else ""


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def fetch_model(model: dict) -> Path:
    """The template's model file in the cache, downloaded and checked against its SHA-256."""
    MODEL_CACHE.mkdir(parents=True, exist_ok=True)
    path = MODEL_CACHE / model["filename"]
    if path.is_file() and sha256(path) == model["sha256"]:
        return path
    url = (
        f"https://huggingface.co/{model['repository']}/resolve/{model['revision']}/"
        f"{model['filename']}"
    )
    with (
        tempfile.NamedTemporaryFile(dir=MODEL_CACHE, delete=False) as pending,
        urllib.request.urlopen(url, timeout=600) as response,
    ):
        shutil.copyfileobj(response, pending)
    if sha256(Path(pending.name)) != model["sha256"]:
        os.unlink(pending.name)
        raise Failure(f"{url} differs from the template's SHA-256")
    os.replace(pending.name, path)
    return path


def wait_for(
    what: str, condition: Callable[[], Any], timeout_s: float, interval_s: float = 1.0
) -> Any:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(interval_s)
    raise Failure(f"timed out after {timeout_s:g} s waiting for {what}")


class Summary:
    """One JSON line per check, and the run's elapsed time."""

    def __init__(self) -> None:
        self.started = time.monotonic()
        self.checks: list[dict[str, Any]] = []

    def passed(self, name: str, **details: Any) -> dict[str, Any]:
        line = {"check": name, "passed": True, "at_s": self.elapsed(), **details}
        self.checks.append(line)
        print(json.dumps(line), flush=True)
        return line

    def skipped(self, name: str, reason: str) -> None:
        line = {"check": name, "skipped": True, "at_s": self.elapsed(), "reason": reason}
        self.checks.append(line)
        print(json.dumps(line), flush=True)

    def failed(self, error: str) -> None:
        print(json.dumps({"passed": False, "at_s": self.elapsed(), "error": error}), flush=True)

    def elapsed(self) -> float:
        return round(time.monotonic() - self.started, 1)


class Cluster:
    """One kind cluster with two workers, and the kubectl and helm that reach it."""

    def __init__(self, tools: Path, work: Path) -> None:
        self.tools = tools
        self.name = f"narwhal-e2e-{uuid.uuid4().hex[:8]}"
        self.workers = [f"{self.name}-worker", f"{self.name}-worker2"]
        self.kubeconfig = work / "kubeconfig"
        self.work = work
        self.volumes = work / "volumes"
        self.created = False

    def kubectl_argv(self) -> list[str]:
        return [str(self.tools / "kubectl"), "--kubeconfig", str(self.kubeconfig), "-n", NAMESPACE]

    def kubectl(self, *args: str, capture: bool = True, check: bool = True, **kw: Any) -> str:
        return run([*self.kubectl_argv(), *args], capture=capture, check=check, **kw)

    def get(self, *args: str) -> Any:
        return json.loads(self.kubectl("get", *args, "-o", "json"))

    def apply(self, document: dict, *, as_controller: bool = False) -> None:
        if as_controller:
            # As the controller writes its objects: server-side, under its field manager.
            self.kubectl(
                "apply",
                "--server-side",
                "--field-manager",
                objects.MANAGER,
                "--as",
                CONTROLLER_ACCOUNT,
                "-f",
                "-",
                input=json.dumps(document),
            )
        else:
            self.kubectl("apply", "-f", "-", input=json.dumps(document))

    def helm(self, *args: str) -> str:
        return run(
            [str(self.tools / "helm"), "--kubeconfig", str(self.kubeconfig), *args], capture=True
        )

    def node_exec(self, node: str, *args: str, check: bool = True) -> str:
        return run(["docker", "exec", node, *args], capture=True, check=check)

    def create(self, models: Path) -> None:
        self.volumes.mkdir(mode=0o755)
        for name in SHARED_VOLUMES:
            (self.volumes / name).mkdir()
            # The controller, the routers and the Jobs run as different users.
            (self.volumes / name).chmod(0o777)
        worker = {
            "role": "worker",
            "extraMounts": [
                {"hostPath": str(models), "containerPath": NODE_MODELS, "readOnly": True},
                {"hostPath": str(self.volumes), "containerPath": NODE_VOLUMES},
            ],
        }
        config = {
            "kind": "Cluster",
            "apiVersion": "kind.x-k8s.io/v1alpha4",
            "nodes": [{"role": "control-plane"}, worker, worker],
        }
        path = self.work / "kind.json"
        path.write_text(json.dumps(config))
        self.created = True
        run(
            [
                str(self.tools / "kind"),
                "create",
                "cluster",
                "--name",
                self.name,
                "--image",
                NODE_IMAGE,
                "--config",
                str(path),
                "--kubeconfig",
                str(self.kubeconfig),
                "--wait",
                "180s",
            ],
            capture=True,
        )

    def delete(self) -> None:
        if not self.created:
            return
        # Files the cluster's users wrote in the shared directory; the host user cannot.
        for name in [*SHARED_VOLUMES, Path(FLEET_MODEL_DIR).name]:
            self.node_exec(self.workers[0], "rm", "-rf", f"{NODE_VOLUMES}/{name}", check=False)
        run([str(self.tools / "kind"), "delete", "cluster", "--name", self.name], check=False)

    def load_image(self, tag: str) -> str:
        """Load a local image into every node and return its reference by digest."""
        run(
            [str(self.tools / "kind"), "load", "docker-image", tag, "--name", self.name],
            capture=True,
        )
        name = "docker.io/library/" + tag if "/" not in tag.split(":")[0] else tag
        reference = ""
        for node in [f"{self.name}-control-plane", *self.workers]:
            listing = self.node_exec(node, "ctr", "-n", "k8s.io", "images", "ls")
            for line in listing.splitlines():
                fields = line.split()
                if fields and fields[0] == name:
                    digest = fields[2]
                    break
            else:
                raise Failure(f"node {node} holds no image {name} after kind load")
            reference = name.rsplit(":", 1)[0] + "@" + digest
            # The kubelet finds an image by the reference a pod names.
            self.node_exec(node, "ctr", "-n", "k8s.io", "images", "tag", name, reference)
        return reference

    def read_state(self, relative: str) -> str:
        """A file on the state volume, read as root on a worker."""
        return self.node_exec(
            self.workers[0], "cat", f"{NODE_VOLUMES}/narwhal-state/{relative}", check=False
        )


def persistent_volume(name: str, size: str, path: str, *, read_only: bool = False) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "PersistentVolume",
        "metadata": {"name": f"{NAMESPACE}-{name}"},
        "spec": {
            "capacity": {"storage": size},
            "accessModes": ["ReadOnlyMany" if read_only else "ReadWriteMany"],
            "persistentVolumeReclaimPolicy": "Retain",
            "storageClassName": STORAGE_CLASS,
            "claimRef": {"namespace": NAMESPACE, "name": name},
            "hostPath": {"path": path, "type": "Directory"},
        },
    }


def claim(name: str, size: str) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {"name": name},
        "spec": {
            "accessModes": ["ReadOnlyMany"],
            "storageClassName": STORAGE_CLASS,
            "resources": {"requests": {"storage": size}},
        },
    }


def prepare(cluster: Cluster) -> None:
    """The namespace, the volumes behind every claim and the workers' fake devices."""
    admin = cluster.kubectl_argv()[:3]
    # kind waits for the control plane only. A pod on a worker whose network and Service
    # proxy are not up yet cannot reach the API server.
    run([*admin, "wait", "--for=condition=Ready", "node", "--all", "--timeout=180s"], capture=True)
    for daemon in ("kindnet", "kube-proxy"):
        run(
            [
                *admin,
                "--namespace=kube-system",
                "rollout",
                "status",
                f"daemonset/{daemon}",
                "--timeout=180s",
            ],
            capture=True,
        )
    run([*admin, "create", "namespace", NAMESPACE], capture=True)
    for name, size in SHARED_VOLUMES.items():
        cluster.apply(persistent_volume(name, size, f"{NODE_VOLUMES}/{name}"))
    cluster.apply(persistent_volume(MODEL_CLAIM, "1Gi", NODE_MODELS, read_only=True))
    cluster.apply(claim(MODEL_CLAIM, "1Gi"))
    # The fleet's model directory does not exist, so a discovery Job waits for its mount.
    cluster.apply(persistent_volume(FLEET_MODEL_CLAIM, "1Gi", FLEET_MODEL_DIR, read_only=True))
    cluster.apply(claim(FLEET_MODEL_CLAIM, "1Gi"))
    # Sent on stdin, so the token is in no argument list.
    cluster.apply(
        {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": CONTROL_SECRET["name"]},
            "type": "Opaque",
            "stringData": {CONTROL_SECRET["key"]: secrets.token_hex(32)},
        }
    )
    offer(cluster, [cluster.workers[worker] for worker in FLEET_ENGINES])


def offer(cluster: Cluster, engine_nodes: Sequence[str]) -> None:
    """One fake GPU and one fake HCA on each worker for each engine of `engine_nodes` there."""
    devices = {node: str(list(engine_nodes).count(node)) for node in cluster.workers}
    for node in cluster.workers:
        patch = [
            {
                "op": "add",
                "path": f"/status/capacity/{name.replace('/', '~1')}",
                "value": devices[node],
            }
            for name in (GPU, RDMA)
        ]
        cluster.kubectl(
            "patch",
            "node",
            node,
            "--subresource=status",
            "--type=json",
            "-p",
            json.dumps(patch),
        )
    for node in cluster.workers:
        wait_for(
            f"{node} to offer {GPU} and {RDMA}",
            lambda node=node: all(
                cluster.get("node", node)["status"].get("allocatable", {}).get(name)
                == devices[node]
                for name in (GPU, RDMA)
            ),
            60,
        )


def values(narwhal_image: str, model: dict, runtime: dict) -> dict:
    engines = direct_values(
        backend=runtime["backend"],
        runtime=runtime,
        binary=ENGINE_BINARY,
        model_file=model["filename"],
        served_name=model["served_name"],
        count=ENGINES,
        image=ENGINE_IMAGE,
        resources={
            "requests": {"cpu": str(ENGINE_CPUS), "memory": "2Gi"},
            "limits": {"cpu": str(ENGINE_CPUS), "memory": "2Gi"},
        },
        model_volume={"persistentVolumeClaim": {"claimName": MODEL_CLAIM, "readOnly": True}},
        shared={
            "storageClassName": STORAGE_CLASS,
            "size": SHARED_VOLUMES["narwhal-engine-shared"],
        },
        namespace=NAMESPACE,
    )
    return {
        # The fabric Jobs only run Python here, so the Narwhal image stands in for narwhal-host,
        # as the release manifest's would for a fleet that names no spec.images.
        "images": {"narwhal": narwhal_image, "host": narwhal_image},
        "directEngines": engines,
        "state": {"storageClassName": STORAGE_CLASS, "size": SHARED_VOLUMES["narwhal-state"]},
        # The cluster's Prometheus Operator and Grafana watch the fleet.
        "monitoring": {
            "enabled": True,
            "serviceMonitors": {"enabled": True},
            "dashboardConfigMap": {"enabled": True},
        },
    }


def install(cluster: Cluster, document: dict, summary: Summary) -> None:
    """The Prometheus Operator's CRDs, then the narwhal chart, whose CRD Helm installs first."""
    bundle = cluster.work / operator_schemas.BUNDLE
    bundle.write_bytes(operator_schemas.bundle(SCHEMAS))
    run(
        [
            *cluster.kubectl_argv()[:3],
            "apply",
            "--server-side",
            "-f",
            str(bundle),
        ],
        capture=True,
    )
    run(
        [
            *cluster.kubectl_argv()[:3],
            "wait",
            "--for=condition=Established",
            "crd",
            "--all",
            "--timeout=60s",
        ],
        capture=True,
    )
    path = cluster.work / "values.json"
    path.write_text(json.dumps(document))
    cluster.helm("install", RELEASE, str(CHART), "--namespace", NAMESPACE, "-f", str(path))
    cluster.kubectl("rollout", "status", f"deployment/{CONTROLLER}", "--timeout=180s")
    pod = controller_pod(cluster)
    holder = wait_for("the controller to hold its Lease", lambda: lease_holder(cluster) == pod, 120)
    rendered = {
        (item["kind"], item["metadata"]["name"])
        for item in manifests(cluster)
        if item["kind"] in ("ValidatingAdmissionPolicy", "NetworkPolicy", "ClusterRole", "Role")
    }
    summary.passed(
        "install",
        controller=pod,
        lease=bool(holder),
        policies=sorted(f"{kind}/{name}" for kind, name in rendered),
    )
    # Every Prometheus Operator object the chart renders, as the API server stored it.
    monitors = [
        item for item in manifests(cluster) if item["apiVersion"].startswith("monitoring.coreos")
    ]
    missing = [
        f"{item['kind']}/{item['metadata']['name']}"
        for item in monitors
        if not cluster.kubectl(
            "get", item["kind"].lower(), item["metadata"]["name"], "-o", "name", check=False
        ).strip()
    ]
    if not monitors or missing:
        raise Failure(f"the Prometheus Operator objects are not stored: {missing or 'none'}")
    summary.passed(
        "service-monitors",
        operator=operator_schemas.VERSION,
        objects=sorted(f"{item['kind']}/{item['metadata']['name']}" for item in monitors),
    )


def manifests(cluster: Cluster) -> list[dict]:
    import yaml

    text = cluster.helm("get", "manifest", RELEASE, "--namespace", NAMESPACE)
    return [document for document in yaml.safe_load_all(text) if document]


def controller_pod(cluster: Cluster) -> str:
    pods = cluster.get("pods", "-l", f"{objects.COMPONENT_LABEL}=controller")["items"]
    running = [
        pod["metadata"]["name"]
        for pod in pods
        if pod["status"].get("phase") == "Running" and not pod["metadata"].get("deletionTimestamp")
    ]
    return running[0] if len(running) == 1 else ""


def lease_holder(cluster: Cluster) -> str:
    return cluster.kubectl(
        "get",
        "lease",
        fleet_resource.CONTROLLER_LEASE,
        "-o",
        "jsonpath={.spec.holderIdentity}",
        check=False,
    ).strip()


# The fleet.


def fleet_document(narwhal_image: str, cluster: Cluster, **changes: Any) -> dict:
    """The NarwhalFleet the test applies: three engines on the two workers, two of them on the
    first with their own ports and GPUs, the fake devices, and a model claim whose directory is
    missing."""
    document = fleet_fixtures.fleet()
    document["metadata"] = {"name": fleet_resource.NAME, "namespace": NAMESPACE}
    spec = document["spec"]
    # The controller runs its own image, the chart's images.narwhal, in every Narwhal Job.
    spec["images"] = {"haproxy": HAPROXY_IMAGE, "host": narwhal_image}
    engines = spec["engines"]
    # The engine image only has to run the discovery Job's Python.
    engines["image"] = narwhal_image
    engines["modelVolume"] = {
        "persistentVolumeClaim": {"claimName": FLEET_MODEL_CLAIM, "readOnly": True}
    }
    engines["resources"] = {"gpu": GPU, "rdma": RDMA}
    engines["nodes"] = [
        {"node": cluster.workers[worker], "fabricInterface": "eth0"} for worker in FLEET_ENGINES
    ]
    engines["nodes"][1]["ports"] = dict(OWN_PORTS)
    engines["launch"] = [
        *engines["launch"],
        *({"name": f"NARWHAL_NODE_{n}_GPU_IDS", "value": str(n - 1)} for n in (1, 2)),
    ]
    # Each router keeps its state in an emptyDir, and HAProxy runs its default count: one pod
    # on each of the two workers the engines run on.
    spec["routers"] = {"size": "64Mi"}
    spec["haproxy"].pop("replicas", None)
    spec["controlTokenSecret"] = dict(CONTROL_SECRET)
    spec["timeouts"] = {"defaultSeconds": 1800}
    spec["until"] = "access"
    for path, value in changes.items():
        target = spec
        *parents, last = path.split(".")
        for part in parents:
            target = target[part]
        target[last] = value
    return document


class Fleet:
    """The fleet as `kubectl apply` writes it, and what its status and run record say."""

    def __init__(self, cluster: Cluster, image: str) -> None:
        self.cluster = cluster
        self.image = image
        self.changes: dict[str, Any] = {}
        self.path = cluster.work / "fleet.json"
        self.uid = ""
        # The routers' fleet file and profiles, as the profile Job wrote them.
        self.router_files: dict[str, bytes] = {}

    def apply(self, **changes: Any) -> int:
        """Edit the fleet file and apply it, as a GitOps tool syncs a commit."""
        self.changes.update(changes)
        self.path.write_text(json.dumps(fleet_document(self.image, self.cluster, **self.changes)))
        self.cluster.kubectl(
            "apply", "--server-side", "--field-manager", GITOPS_MANAGER, "-f", str(self.path)
        )
        live = self.get()
        self.uid = live["metadata"]["uid"]
        return int(live["metadata"]["generation"])

    def get(self) -> dict:
        return self.cluster.get("narwhalfleet", fleet_resource.NAME)

    def conditions(self) -> dict[str, dict]:
        status = self.get().get("status") or {}
        return {c["type"]: c for c in status.get("conditions") or []}

    def condition(self, kind: str) -> str:
        return self.conditions().get(kind, {}).get("status", "")

    def ready(self, generation: int) -> bool:
        live = self.get()
        status = live.get("status") or {}
        found = {c["type"]: c["status"] for c in status.get("conditions") or []}
        return status.get("observedGeneration") == generation and found.get("Ready") == "True"

    def record(self) -> dict:
        text = self.cluster.read_state(f"runs/{NAMESPACE}/{self.uid}/run.json")
        return json.loads(text) if text.strip() else {}

    def stage(self, name: str) -> dict:
        return self.record().get("stages", {}).get(name) or {}

    def engine_nodes(self) -> dict[str, str]:
        """Each engine role and its node, as the last passed discover derived them."""
        entry = self.stage("discover")
        if entry.get("status") != "passed":
            raise Failure(f"discover has not passed: {entry}")
        name = kubernetes_target.TOPOLOGY_ENV
        path = f"runs/{NAMESPACE}/{self.uid}/{entry['directory']}/config/{name}"
        with tempfile.TemporaryDirectory() as folder:
            env = Path(folder) / name
            env.write_text(self.cluster.read_state(path))
            return kubernetes_target.engine_nodes(read_environment(env))

    def access_mark(self) -> tuple[Any, Any]:
        """What changes when access runs again: its attempt and its last passed time."""
        passed = ((self.get().get("status") or {}).get("stages") or {}).get("access") or {}
        return self.stage("access").get("attempt"), passed.get("lastPassedTime")

    def not_stalled(self) -> None:
        conditions = self.conditions()
        if conditions.get("Stalled", {}).get("status") == "True":
            raise Failure(f"the fleet stalled: {conditions['Stalled'].get('message')}")


def gate_jobs(cluster: Cluster) -> dict[str, dict]:
    """The live gate Jobs: name to uid, gate kind and node."""
    found = {}
    for job in cluster.get("jobs", "-l", GATE_SELECTOR)["items"]:
        if job["metadata"].get("deletionTimestamp"):
            continue
        labels = job["metadata"].get("labels") or {}
        found[job["metadata"]["name"]] = {
            "uid": job["metadata"]["uid"],
            "gate": labels.get(GATE_KIND_LABEL, ""),
            "node": job["spec"]["template"]["spec"].get("nodeName", ""),
        }
    return found


def fleet_nodes(cluster: Cluster) -> list[str]:
    """The worker of each engine of the fleet `fleet_document` writes."""
    return [cluster.workers[worker] for worker in FLEET_ENGINES]


def no_duplicates(
    cluster: Cluster, jobs: dict[str, dict], engine_nodes: Sequence[str] | None = None
) -> None:
    """Fail when one gate on one node has more live Jobs than it runs there: an interface probe
    for each engine of the node, and one Job of every other gate."""
    counted: dict[tuple[str, str], list[str]] = {}
    for name, job in jobs.items():
        counted.setdefault((job["gate"], job["node"]), []).append(name)
    engine_nodes = list(engine_nodes or fleet_nodes(cluster))
    probes = {node: engine_nodes.count(node) for node in set(engine_nodes)}
    duplicates = {
        f"{gate}@{node}": names
        for (gate, node), names in counted.items()
        if len(names) > (probes.get(node, 1) if gate == "fabric-probe" else 1)
    }
    if duplicates:
        raise Failure(f"duplicate gate Jobs: {duplicates}")


def discovery_held(
    cluster: Cluster, engine_nodes: Sequence[str] | None = None
) -> dict[str, dict] | None:
    """The discover stage's Jobs once all are made and every discovery pod waits for its
    model volume."""
    engine_nodes = list(engine_nodes or fleet_nodes(cluster))
    jobs = gate_jobs(cluster)
    discovery = [name for name, job in jobs.items() if job["gate"] == "discovery"]
    probes = [name for name, job in jobs.items() if job["gate"] == "fabric-probe"]
    # The stage starts one discovery Job for each node, which takes every GPU of the node, and
    # an interface probe for each engine. Two discovery Jobs on the first worker could not
    # both run: the kubelet would refuse the second.
    nodes = len(set(engine_nodes))
    if len(discovery) != nodes or len(probes) != len(engine_nodes):
        return None
    waiting = 0
    for pod in cluster.get("pods", "-l", GATE_SELECTOR)["items"]:
        owner = (pod["metadata"].get("ownerReferences") or [{}])[0].get("name")
        if owner in discovery and pod["status"].get("phase") == "Pending":
            waiting += 1
    return jobs if waiting == nodes else None


def gitops(cluster: Cluster, fleet: Fleet, summary: Summary) -> None:
    """Apply the fleet with kubectl alone and wait until it is Ready up to access, with the
    documented `kubectl wait --for=condition=Ready`."""
    generation = fleet.apply()
    cluster.kubectl(
        "wait",
        "--for=condition=Ready",
        f"narwhalfleet/{fleet_resource.NAME}",
        "--timeout=180s",
    )
    # kubectl wait returns only for the Ready condition of the applied generation.
    if not fleet.ready(generation):
        raise Failure(f"kubectl wait returned before generation {generation} was Ready")
    printed = cluster.kubectl("get", "narwhalfleet", fleet_resource.NAME).strip()
    # The controller writes only status, so the applied spec has no drift.
    diff = subprocess.run(
        [
            *cluster.kubectl_argv(),
            "diff",
            "--server-side",
            "--field-manager",
            GITOPS_MANAGER,
            "-f",
            str(fleet.path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if diff.returncode != 0:
        raise Failure(f"kubectl diff --server-side shows drift on the fleet: {diff.stdout[-2000:]}")
    summary.passed(
        "gitops-ready",
        generation=generation,
        kubectl_wait=True,
        stages=(fleet.get().get("status") or {}).get("stages"),
        columns=printed.splitlines()[-1].split(),
        fleet_drift=False,
    )
    # The engines hold their key, so the API server refuses a control token in its Secret key.
    shared = fleet_document(fleet.image, cluster, **fleet.changes)
    shared["spec"]["engines"]["apiKeySecret"] = dict(CONTROL_SECRET)
    refused = subprocess.run(
        [
            *cluster.kubectl_argv(),
            "apply",
            "--server-side",
            "--dry-run=server",
            "--field-manager",
            GITOPS_MANAGER,
            "-f",
            "-",
        ],
        input=json.dumps(shared),
        capture_output=True,
        text=True,
        check=False,
    )
    if refused.returncode == 0 or fleet_resource.SHARED_SECRET not in refused.stderr:
        raise Failure(
            "the API server did not refuse a control token in the engine key's Secret: "
            f"{(refused.stderr or refused.stdout).strip()}"
        )
    summary.passed("control-token-own-secret", refused=True)
    summary.skipped(
        "controller-serving",
        "the controller cannot pass discover on kind: discovery reads nvidia-smi and "
        "/proc/driver/nvidia in the engine image, and engine-prepare needs an attested "
        "backend's launcher. The serving checks run on direct engines, with the routers and "
        "HAProxy from the controller's builders.",
    )


def edits(cluster: Cluster, fleet: Fleet, summary: Summary) -> dict[str, dict]:
    """Each edit reruns only the stages its fact reruns."""
    access = fleet.access_mark()
    slo = dict(fleet_fixtures.fleet()["spec"]["slo"], ttftS="5")
    generation = fleet.apply(slo=slo)
    wait_for("the fleet to be Ready after an SLO edit", lambda: fleet.ready(generation), 120)
    if fleet.access_mark() != access:
        raise Failure(f"an SLO edit ran access again: {access} became {fleet.access_mark()}")
    summary.passed("edit-slo", generation=generation, access_reran=False)

    generation = fleet.apply(until="discover")
    jobs = wait_for(
        "the discovery Jobs to wait for the model volume", lambda: discovery_held(cluster), 180
    )
    no_duplicates(cluster, jobs)
    attempt = fleet.stage("discover").get("attempt")
    if fleet.access_mark() != access:
        raise Failure("extending until to discover ran access again")
    summary.passed(
        "until-discover",
        generation=generation,
        discover_attempt=attempt,
        jobs=sorted(f"{job['gate']}@{job['node']}" for job in jobs.values()),
        access_reran=False,
    )

    # An SLO edit reruns nothing up to discover, so the running stage keeps its Jobs.
    generation = fleet.apply(slo=dict(slo, ttftS="6"))
    time.sleep(15)
    kept = gate_jobs(cluster)
    if kept != jobs or fleet.stage("discover").get("attempt") != attempt:
        raise Failure(f"an SLO edit restarted discover: {sorted(jobs)} became {sorted(kept)}")
    fleet.not_stalled()
    summary.passed("edit-slo-while-discover-runs", generation=generation, discover_restarted=False)

    # The checkpoint digest is a discovery input: the running stage is cancelled and runs again.
    tree = hashlib.sha256(b"chart-e2e checkpoint").hexdigest()
    model = dict(fleet_fixtures.fleet()["spec"]["engines"]["model"], treeSha256=tree)
    generation = fleet.apply(**{"engines.model": model})

    def rerun() -> dict[str, dict] | None:
        fleet.not_stalled()
        held = discovery_held(cluster)
        if not held or set(held) & set(jobs):
            return None
        later = fleet.stage("discover").get("attempt")
        return held if isinstance(later, int) and later > attempt else None

    replaced = wait_for("discover to run again with new Jobs", rerun, 180)
    no_duplicates(cluster, replaced)
    if fleet.access_mark() != access:
        raise Failure("a checkpoint edit ran access again")
    fleet.not_stalled()
    summary.passed(
        "edit-checkpoint-while-discover-runs",
        generation=generation,
        discover_attempt=fleet.stage("discover").get("attempt"),
        old_jobs_deleted=True,
        access_reran=False,
    )
    return replaced


def restart(cluster: Cluster, fleet: Fleet, jobs: dict[str, dict], summary: Summary) -> None:
    """Delete the controller pod mid-Job; the next controller adopts the running Jobs."""
    old = controller_pod(cluster)
    attempt = fleet.stage("discover").get("attempt")
    started = time.monotonic()
    cluster.kubectl("delete", "pod", old, "--wait=false")
    new = wait_for(
        "a new controller pod",
        lambda: (pod := controller_pod(cluster)) and pod != old and pod,
        120,
    )
    wait_for("the new controller to hold the Lease", lambda: lease_holder(cluster) == new, 90)

    def adopted() -> bool:
        record = fleet.record()
        stage = record.get("stages", {}).get("discover") or {}
        return new in json.dumps(record.get("lock")) and stage.get("status") == "running"

    wait_for("the new controller to resume discover", adopted, 90)
    takeover = round(time.monotonic() - started, 1)
    # Long enough for the adopted attempt to have made a Job again, if it would.
    time.sleep(10)
    kept = gate_jobs(cluster)
    no_duplicates(cluster, kept)
    if kept != jobs:
        raise Failure(
            f"the restarted controller changed the Jobs: {sorted(jobs)} became {sorted(kept)}"
        )
    stage = fleet.stage("discover")
    if stage.get("attempt") != attempt:
        raise Failure(
            f"the restarted controller started attempt {stage.get('attempt')}, not {attempt}"
        )
    if set(stage.get("jobs") or []) - set(kept):
        raise Failure(f"the record names Jobs that do not run: {stage.get('jobs')}")
    fleet.not_stalled()
    summary.passed(
        "controller-restart-adopts",
        old=old,
        new=new,
        takeover_s=takeover,
        attempt=attempt,
        jobs=len(kept),
        duplicates=0,
    )


def stop(cluster: Cluster, fleet: Fleet, summary: Summary) -> None:
    """`spec.stopped` deletes the workloads and keeps the volumes; clearing it runs again."""
    access = fleet.access_mark()
    attempt = fleet.stage("discover").get("attempt")
    before = owned(cluster, fleet.uid)
    fleet.apply(stopped=True)
    wait_for("the fleet to report Stopped", lambda: fleet.condition("Stopped") == "True", 120)
    if left := owned(cluster, fleet.uid):
        raise Failure(f"the stopped fleet still owns {sorted(left.values())}")
    # Their pods end after them.
    wait_for("the stopped fleet's pods to end", lambda: not remaining(cluster, before), 120, 2)
    claims = {item["metadata"]["name"] for item in cluster.get("pvc")["items"]}
    kept = {"narwhal-state"}
    if not kept <= claims:
        raise Failure(f"the stopped fleet lost claims: {sorted(kept - claims)}")
    # The routers' volumes are emptyDir volumes, so the router StatefulSet left no claim.
    if made := sorted(claim for claim in claims if claim.startswith(objects.ROUTER_VOLUME)):
        raise Failure(f"the routers made claims: {made}")
    summary.passed(
        "stopped",
        deleted=len(before),
        kinds=sorted({name.split("/")[0] for name in before.values()}),
        claims_kept=sorted(kept),
    )
    fleet.apply(stopped=False)

    def again() -> dict[str, dict] | None:
        fleet.not_stalled()
        later = fleet.stage("discover").get("attempt")
        if fleet.condition("Stopped") != "False" or not (
            isinstance(later, int) and later > attempt
        ):
            return None
        return discovery_held(cluster)

    jobs = wait_for("discover to run again after the stop", again, 180)
    no_duplicates(cluster, jobs)
    if fleet.access_mark() != access:
        raise Failure("clearing spec.stopped ran access again")
    summary.passed(
        "unstopped", discover_attempt=fleet.stage("discover").get("attempt"), access_reran=False
    )


def generated_secrets(cluster: Cluster, uid: str, *, required: bool = True) -> list[str]:
    """The Secrets the controller generated for the fleet `uid`: each Opaque, immutable, and
    controlled by the fleet. With `required`, fail unless both exist."""
    found = []
    for secret in fleet_resource.GENERATED_SECRETS:
        result = cluster.kubectl("get", "secret", secret["name"], "-o", "json", check=False)
        if not result.strip():
            if required:
                raise Failure(f"the controller generated no Secret {secret['name']}")
            continue
        item = json.loads(result)
        controllers = [
            ref["uid"]
            for ref in item["metadata"].get("ownerReferences") or []
            if ref.get("controller")
        ]
        if controllers != [uid]:
            if required:
                raise Failure(f"the Secret {secret['name']} is controlled by {controllers}")
            continue
        if item.get("type") != "Opaque" or not item.get("immutable"):
            raise Failure(f"the generated Secret {secret['name']} is not Opaque and immutable")
        if secret["key"] not in (item.get("data") or {}):
            raise Failure(f"the generated Secret {secret['name']} holds no {secret['key']}")
        found.append(secret["name"])
    return found


def owned(cluster: Cluster, uid: str) -> dict[str, str]:
    """The objects whose controlling owner is the fleet, or a workload of the fleet's, by uid."""
    items = cluster.get(",".join(FLEET_KINDS))["items"]
    owners = {uid}
    # Pods belong to the fleet through their Job, StatefulSet or ReplicaSet.
    for item in cluster.get("replicasets")["items"] + items:
        if any(ref.get("uid") in owners for ref in item["metadata"].get("ownerReferences") or []):
            owners.add(item["metadata"]["uid"])
    return {
        item["metadata"]["uid"]: f"{item['kind']}/{item['metadata']['name']}"
        for item in items
        if any(ref.get("uid") in owners for ref in item["metadata"].get("ownerReferences") or [])
    }


def remaining(cluster: Cluster, recorded: dict[str, str]) -> list[str]:
    """The recorded objects that still exist, terminating ones included. A pod whose Job is
    gone no longer leads back to the fleet, so it is found by its uid."""
    items = cluster.get(",".join(FLEET_KINDS))["items"]
    return sorted(recorded[i["metadata"]["uid"]] for i in items if i["metadata"]["uid"] in recorded)


def forged(cluster: Cluster, summary: Summary) -> None:
    """A namespace editor's engine pod on the host network is refused by the admission policy."""
    binding = {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "RoleBinding",
        "metadata": {"name": EDITOR, "namespace": NAMESPACE},
        "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "edit"},
        "subjects": [{"apiGroup": "rbac.authorization.k8s.io", "kind": "User", "name": EDITOR}],
    }
    cluster.apply(binding)
    refusals = {}
    for name in (
        "an engine pod on the host network",
        "an engine pod naming the engine StatefulSet as its owner",
    ):
        case = chart_live.forged(RELEASE)[name]
        document = copy.deepcopy(case.document)
        document["metadata"]["namespace"] = NAMESPACE
        result = subprocess.run(
            [*cluster.kubectl_argv(), "create", "--as", EDITOR, "-f", "-"],
            input=json.dumps(document),
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            cluster.kubectl(
                "delete", "pod", document["metadata"]["name"], "--wait=false", check=False
            )
            raise Failure(f"the admission policy admitted {name} from a namespace editor")
        if case.words not in result.stderr:
            raise Failure(f"{name} was refused for another reason: {result.stderr.strip()}")
        refusals[name] = result.stderr.strip().splitlines()[-1][:300]
    cluster.kubectl("delete", "rolebinding", EDITOR)
    summary.passed("forged-engine-pod-refused", editor=EDITOR, refusals=refusals)


def chart_drift(cluster: Cluster, summary: Summary) -> None:
    """The controller changed nothing the chart rendered."""
    import yaml

    text = yaml.safe_dump_all(manifests(cluster))
    diff = subprocess.run(
        [*cluster.kubectl_argv(), "diff", "--server-side", "--force-conflicts", "-f", "-"],
        input=text,
        capture_output=True,
        text=True,
        check=False,
    )
    if diff.returncode != 0:
        raise Failure(f"the chart's objects drifted: {(diff.stdout or diff.stderr)[-3000:]}")
    summary.passed("chart-no-drift", objects=len(manifests(cluster)))


def workstation(cluster: Cluster) -> Path:
    """A kubeconfig for the ServiceAccount `WORKSTATION`, bound to the chart's fleet-editor Role
    and `kubernetes_cli.WORKSTATION_RULES` alone."""
    account = {
        "apiVersion": "v1",
        "kind": "ServiceAccount",
        "metadata": {"name": WORKSTATION, "namespace": NAMESPACE},
    }
    role = {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "Role",
        "metadata": {"name": WORKSTATION, "namespace": NAMESPACE},
        "rules": list(kubernetes_cli.WORKSTATION_RULES),
    }
    subject = [{"kind": "ServiceAccount", "name": WORKSTATION, "namespace": NAMESPACE}]
    bindings = [
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "RoleBinding",
            "metadata": {"name": name, "namespace": NAMESPACE},
            "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": role_name},
            "subjects": subject,
        }
        for name, role_name in (
            (WORKSTATION, WORKSTATION),
            (f"{WORKSTATION}-fleet-editor", f"{RELEASE}-fleet-editor"),
        )
    ]
    documents: list[dict[str, Any]] = [account, role, *bindings]
    for document in documents:
        cluster.apply(document)
    token = cluster.kubectl("create", "token", WORKSTATION, "--duration=1h").strip()
    path = cluster.work / "workstation.kubeconfig"
    shutil.copy(cluster.kubeconfig, path)
    path.chmod(0o600)
    config = [str(cluster.tools / "kubectl"), "--kubeconfig", str(path), "config"]
    run([*config, "set-credentials", WORKSTATION, f"--token={token}"], capture=True)
    run(
        [
            *config,
            "set-context",
            WORKSTATION,
            f"--cluster=kind-{cluster.name}",
            f"--user={WORKSTATION}",
            f"--namespace={NAMESPACE}",
        ],
        capture=True,
    )
    return path


def workstation_cli(cluster: Cluster, fleet: Fleet, summary: Summary) -> None:
    """`narwhal deploy plan|run|status|down --target kubernetes` from a workstation that holds
    only its documented role: it follows the fleet kubectl applied without changing its spec,
    copies the evidence through an export Job the controller makes, and cannot create a Job."""
    # Stop the discovery that waits on the missing model directory, then run up to access.
    fleet.apply(stopped=True)
    wait_for("the fleet to report Stopped", lambda: fleet.condition("Stopped") == "True", 120)
    generation = fleet.apply(stopped=False, until="access")
    wait_for("the fleet to be Ready up to access", lambda: fleet.ready(generation), 180)
    spec = fleet.get()["spec"]
    kubeconfig = workstation(cluster)
    kubectl = [str(cluster.tools / "kubectl"), "--kubeconfig", str(kubeconfig)]
    # The role holds no verb on Jobs, so neither the CLI nor anyone with its token makes one.
    can = run(
        [*kubectl, "--context", WORKSTATION, "auth", "can-i", "create", "jobs"],
        capture=True,
        check=False,
    ).strip()
    if can != "no":
        raise Failure(f"the workstation's role may create Jobs: {can}")
    job = pod_job(f"{WORKSTATION}-job", fleet.image, ["true"], {})
    created = subprocess.run(
        [*kubectl, "--context", WORKSTATION, "create", "--dry-run=server", "-f", "-"],
        input=json.dumps(job),
        capture_output=True,
        text=True,
        check=False,
    )
    if created.returncode == 0 or "forbidden" not in created.stderr.lower():
        raise Failure(f"the workstation's role created a Job: {created.stdout}{created.stderr}")
    # The workstation's fleet file is the fleet kubectl applied, as an operator keeps it.
    live = fleet.get()
    fleet_file = cluster.work / "fleet.yaml"
    fleet_file.write_text(
        json.dumps(
            {
                "apiVersion": live["apiVersion"],
                "kind": live["kind"],
                "metadata": {
                    "name": live["metadata"]["name"],
                    "namespace": live["metadata"]["namespace"],
                },
                "spec": live["spec"],
            }
        )
    )
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(cluster.work),
        "KUBECONFIG": str(kubeconfig),
        "NARWHAL_KUBECTL": str(cluster.tools / "kubectl"),
        "NARWHAL_KUBERNETES_CONTEXT": WORKSTATION,
        "NARWHAL_KUBERNETES_STATE_CLAIM": "narwhal-state",
    }
    directory = cluster.work / "workstation-run"
    narwhal = Path(sys.executable).with_name("narwhal")
    results: dict[str, dict[str, Any]] = {}
    for action, wanted in (("plan", {0}), ("run", {0}), ("status", {0, 3}), ("down", {2})):
        argv = [str(narwhal), "deploy", action, "--target", "kubernetes", "--run", str(directory)]
        argv += ["--fleet", str(fleet_file)]
        if action == "run":
            argv += ["--timeout", "300"]
        done = subprocess.run(
            [*argv, "--format", "json"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=600,
        )
        try:
            result = json.loads(done.stdout)
        except ValueError:
            raise Failure(f"deploy {action} printed no result: {done.stderr[-2000:]}") from None
        if done.returncode not in wanted:
            raise Failure(
                f"deploy {action} --target kubernetes exited {done.returncode}: "
                f"{json.dumps(result.get('errors'))} {done.stderr[-2000:]}"
            )
        results[action] = {"exit": done.returncode, "data": result.get("data") or {}}
    if spec != fleet.get()["spec"]:
        raise Failure("the workstation changed the fleet's spec")
    managers = results["run"]["data"].get("managers") or []
    if not any(GITOPS_MANAGER in manager for manager in managers) or results["run"]["data"].get(
        "applied"
    ):
        raise Failure(f"run applied a fleet another manager owns: {managers}")
    evidence = results["run"]["data"].get("evidence") or {}
    if not evidence.get("jobs") or not evidence.get("files") or not evidence.get("complete"):
        raise Failure(f"run copied no evidence through an export Job: {evidence}")
    mirrored = sorted(
        str(path.relative_to(directory)) for path in directory.rglob("*") if path.is_file()
    )
    if "run.json" not in mirrored or not any(
        n.startswith("stages/access/attempt-") for n in mirrored
    ):
        raise Failure(f"the run directory mirrors no record or access evidence: {mirrored}")
    if any(n.endswith(("run.salt", "credential.json")) for n in mirrored):
        raise Failure(f"an export copied a secret of the run directory: {mirrored}")
    answers = (fleet.get().get("status") or {}).get("exports") or []
    jobs = json.loads(cluster.kubectl("get", "jobs", "-o", "json", "--show-managed-fields"))
    exports = [
        item
        for item in jobs["items"]
        if item["metadata"].get("labels", {}).get(GATE_KIND_LABEL) == "export"
    ]
    if not answers or not exports:
        raise Failure(f"the controller named no export Job: {answers}")
    for item in exports:
        pod = item["spec"]["template"]["spec"]
        mounts = pod["containers"][0]["volumeMounts"]
        # Who wrote the Job itself; the Job controller writes its status.
        writers = {
            entry["manager"]
            for entry in item["metadata"].get("managedFields") or []
            if entry.get("subresource") != "status"
        }
        if (
            pod.get("automountServiceAccountToken") is not False
            or not all(mount.get("readOnly") for mount in mounts)
            or any(mount["subPath"].count("/") < 3 for mount in mounts)
            or writers != {objects.MANAGER}
        ):
            raise Failure(f"export Job {item['metadata']['name']} is not the controller's: {item}")
    summary.passed(
        "workstation-cli",
        account=WORKSTATION,
        can_create_jobs=False,
        exits={action: found["exit"] for action, found in results.items()},
        managers=managers,
        evidence=evidence,
        export_jobs=len(exports),
        mirrored=len(mirrored),
        spec_unchanged=True,
    )


def delete(cluster: Cluster, fleet: Fleet, summary: Summary) -> None:
    """Deleting the fleet leaves its objects to garbage collection."""
    before = owned(cluster, fleet.uid)
    started = time.monotonic()
    cluster.kubectl("delete", "narwhalfleet", fleet_resource.NAME, "--wait=true", "--timeout=60s")
    deleted_s = round(time.monotonic() - started, 1)
    wait_for(
        "garbage collection of the fleet's objects", lambda: not remaining(cluster, before), 180, 2
    )
    claims = {item["metadata"]["name"] for item in cluster.get("pvc")["items"]}
    if "narwhal-state" not in claims:
        raise Failure("deleting the fleet deleted the state claim")
    summary.passed(
        "delete-garbage-collected",
        owned_before=len(before),
        kinds=sorted({name.split("/")[0] for name in before.values()}),
        fleet_deleted_s=deleted_s,
        gc_s=round(time.monotonic() - started, 1),
    )


def redeploy_reusing(cluster: Cluster, fleet: Fleet, summary: Summary) -> None:
    """The deleted fleet made again with `spec.reuseFrom` naming it becomes Ready, lists it in
    `status.previousRuns` and keeps its run directory; then it is deleted again."""
    source = fleet.uid
    generation = fleet.apply(reuseFrom=source)
    if fleet.uid == source:
        raise Failure("applying the fleet again did not make a new fleet")
    wait_for("the fleet made again to be Ready up to access", lambda: fleet.ready(generation), 180)
    fleet.not_stalled()
    previous = (fleet.get().get("status") or {}).get("previousRuns") or []
    if source not in previous:
        raise Failure(f"status.previousRuns {previous} does not name the reused run {source}")
    if not cluster.read_state(f"runs/{NAMESPACE}/{source}/run.json").strip():
        raise Failure(f"the controller removed run {source}, which spec.reuseFrom names")
    summary.passed("reuse-from-ready", source=source, uid=fleet.uid, previous_runs=previous)
    summary.skipped(
        "reuse-profile-calibrate",
        "the controller cannot pass discover on kind, so the redeploy never reaches profile "
        "and calibrate. The controller tests reuse both into a new run and run fleet-limits on "
        "the copies in its work directories.",
    )
    before = owned(cluster, fleet.uid)
    cluster.kubectl("delete", "narwhalfleet", fleet_resource.NAME, "--wait=true", "--timeout=60s")
    wait_for(
        "garbage collection of the reusing fleet's objects",
        lambda: not remaining(cluster, before),
        180,
        2,
    )
    fleet.changes.pop("reuseFrom")


# The reference layouts.


def layout_document(layout: reference_layouts.Layout, image: str, cluster: Cluster) -> dict:
    """The layout's fleet with each example value set to what the kind cluster offers, run
    until discover, the last stage kind can start."""
    template = json.loads(TEMPLATE.read_text())
    settings = {
        "metadata.namespace": NAMESPACE,
        "spec.engines.image": image,
        "spec.engines.model.name": template["model"]["served_name"],
        "spec.engines.modelVolume.persistentVolumeClaim.claimName": FLEET_MODEL_CLAIM,
        "spec.engines.resources.gpu": GPU,
    }
    if any(example.path == ("engines", "resources", "rdma") for example in layout.examples):
        settings["spec.engines.resources.rdma"] = RDMA
    document: dict = reference_layouts.replace(reference_layouts.document(layout), settings)
    spec = document["spec"]
    spec["slo"] = {**spec.get("slo", {}), "ttftS": "4", "tpotS": "0.1"}
    spec["images"] = {"haproxy": HAPROXY_IMAGE, "host": image}
    # The kind nodes' fake HCAs, which discover's probes cannot read.
    spec["engines"]["launch"] = [
        *spec["engines"].get("launch", []),
        {"name": "NARWHAL_TRANSFER_NET_DEVICES", "value": "hca0:1"},
        {"name": "NARWHAL_TRANSFER_DEVICES", "value": '["/dev/infiniband/uverbs0"]'},
    ]
    spec["until"] = "discover"
    return document


def layouts(cluster: Cluster, image: str, summary: Summary) -> None:
    """Apply each Kubernetes reference layout as its page does, with kubectl alone, and follow
    it as far as kind can: the controller generates the fleet's Secrets, access takes every
    node that offers a GPU, and discover derives the engines from them and starts one
    discovery Job for each node and an interface probe for each engine, which wait for the
    model volume. Deleting it leaves its objects and Secrets to garbage collection."""
    for layout in reference_layouts.KUBERNETES:
        document = layout_document(layout, image, cluster)
        if "nodes" in document["spec"]["engines"]:
            raise Failure(f"{layout.name} places its engines; discover derives them")
        # The layout names no node: the workers that offer a GPU are the engine nodes.
        engine_nodes = [
            cluster.workers[machine] for machine in reference_layouts.engine_machines(layout)
        ]
        offer(cluster, engine_nodes)
        path = cluster.work / f"{layout.name}.json"
        path.write_text(json.dumps(document))
        cluster.kubectl(
            "apply", "--server-side", "--field-manager", GITOPS_MANAGER, "-f", str(path)
        )
        fleet = Fleet(cluster, image)
        fleet.uid = fleet.get()["metadata"]["uid"]

        def started(fleet: Fleet = fleet, nodes: list[str] = engine_nodes) -> Any:
            fleet.not_stalled()
            stages = (fleet.get().get("status") or {}).get("stages") or {}
            if not (stages.get("access") or {}).get("lastPassedTime"):
                return None
            return discovery_held(cluster, nodes)

        jobs = wait_for(f"{layout.name} to pass access and start discover", started, 240, 2)
        no_duplicates(cluster, jobs, engine_nodes)
        access = fleet.stage("access")
        if access.get("status") != "passed":
            raise Failure(f"{layout.name}: the run record holds access as {access}")
        generated = generated_secrets(cluster, fleet.uid)
        before = owned(cluster, fleet.uid)
        cluster.kubectl(
            "delete", "narwhalfleet", fleet_resource.NAME, "--wait=true", "--timeout=60s"
        )
        wait_for(
            f"garbage collection of {layout.name}'s objects",
            lambda before=before: not remaining(cluster, before),
            180,
            2,
        )
        wait_for(
            f"garbage collection of {layout.name}'s Secrets",
            lambda uid=fleet.uid: not generated_secrets(cluster, uid, required=False),
            180,
            2,
        )
        summary.passed(
            f"layout-{layout.name}",
            generated_secrets=generated,
            engines=len(engine_nodes),
            nodes={node: engine_nodes.count(node) for node in sorted(set(engine_nodes))},
            jobs=sorted(f"{job['gate']}@{job['node']}" for job in jobs.values()),
            access="passed",
            garbage_collected=len(before),
        )


# The serving path.


def fleet_file(spec: dict, engines: dict) -> dict:
    """The fleet of the direct engines, as the local target writes it for a host."""
    document = {
        "schema": "narwhal.fleet",
        "schema_version": 2,
        "model": spec["model"]["served_name"],
        "hardware": {"accelerator": "cpu", "accelerators_per_engine": 1, "tensor_parallel": 1},
        "engines": fleet_engines(engines),
        "slo": spec["slo"],
        "controller": spec["controller"],
        **({"serving": spec["serving"]} if "serving" in spec else {}),
        "profiles": {"path": f"/narwhal-state/{SERVING_DIR}/profiles.json"},
        # Relative to the router's working directory on its own volume.
        "recovery": {"state_path": "router-state.json"},
        "engine": {"backend": spec["runtime"]["backend"], "first_token_timeout_s": 10.0},
    }
    with tempfile.TemporaryDirectory() as folder:
        trial = Path(folder) / "fleet.json"
        trial.write_text(json.dumps(document))
        load_fleet(trial)
    return document


def gate_job(name: str, *arguments: Any) -> dict:
    """`pod_job` labelled as a gate Job of the controller's, as the admission policy lets only
    those mount the state claim."""
    job = pod_job(name, *arguments)
    labels = objects.labels(objects.GATE, gate="state")
    job["metadata"]["labels"] = labels
    job["spec"]["template"]["metadata"] = {"labels": labels}
    return job


def pod_job(
    name: str,
    image: str,
    command: list[str],
    mounts: dict[str, str],
    sub_paths: dict[str, str] | None = None,
) -> dict:
    """A Job of one container that mounts each claim of `mounts` at its path, by the subPath
    `sub_paths` names for it."""
    paths = sub_paths or {}
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name},
        "spec": {
            "backoffLimit": 0,
            "template": {
                "spec": {
                    "restartPolicy": "Never",
                    "enableServiceLinks": False,
                    "automountServiceAccountToken": False,
                    "securityContext": {"seccompProfile": {"type": "RuntimeDefault"}},
                    "containers": [
                        {
                            "name": name,
                            "image": image,
                            "command": command,
                            "securityContext": {
                                "allowPrivilegeEscalation": False,
                                "capabilities": {"drop": ["ALL"]},
                            },
                            "volumeMounts": [
                                {
                                    "name": claim,
                                    "mountPath": path,
                                    **({"subPath": paths[claim]} if claim in paths else {}),
                                }
                                for claim, path in mounts.items()
                            ],
                        }
                    ],
                    "volumes": [
                        {"name": claim, "persistentVolumeClaim": {"claimName": claim}}
                        for claim in mounts
                    ],
                }
            },
        },
    }


def wait_job(cluster: Cluster, name: str, timeout_s: float) -> str:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        status = cluster.get("job", name)["status"]
        if status.get("succeeded"):
            return cluster.kubectl("logs", f"job/{name}")
        if status.get("failed"):
            raise Failure(
                f"job {name} failed: {cluster.kubectl('logs', f'job/{name}', check=False)}"
            )
        time.sleep(2)
    raise Failure(f"job {name} did not finish within {timeout_s:g} s")


def router_ready(cluster: Cluster, pod: str) -> int:
    """The HTTP status of a router's /ready, read inside its own pod."""
    script = (
        "import os, urllib.error, urllib.request\n"
        "url = f\"http://{os.environ['NARWHAL_POD_IP']}:8000/ready\"\n"
        "try:\n    print(urllib.request.urlopen(url, timeout=3).status)\n"
        "except urllib.error.HTTPError as exc:\n    print(exc.code)\n"
        "except OSError:\n    print(0)\n"
    )
    output = cluster.kubectl(
        "exec", pod, "-c", "router", "--", "python3", "-c", script, check=False
    )
    return int(output.strip() or 0) if output.strip().isdigit() else 0


# Sent from inside a router pod: the NetworkPolicy admits only HAProxy, the gate Jobs, the other
# router and monitoring to the routers. Prints the HTTP status of each request.
CONTROL_PROBE = """
import json, os, sys, urllib.error, urllib.request
def post(url, headers):
    request = urllib.request.Request(url, b"{}", {"content-type": "application/json", **headers})
    try:
        return urllib.request.urlopen(request, timeout=5).status
    except urllib.error.HTTPError as exc:
        return exc.code
    except OSError:
        return 0
own = f"http://{os.environ['NARWHAL_POD_IP']}:8000/narwhal/engines"
peer, balancer = sys.argv[1], sys.argv[2]
wrong = {"Authorization": "Bearer " + "0" * 64}
print(json.dumps({"own": post(own, {}), "own_wrong_token": post(own, wrong),
                  "peer": post(peer, {}), "haproxy": post(balancer, {})}))
"""


def control_routes(cluster: Cluster, summary: Summary) -> None:
    """A control route sent to a router without the control token is refused with 401, and
    HAProxy does not forward it at all."""
    domain = f"{objects.ROUTER_SERVICE}.{NAMESPACE}.svc.cluster.local"
    balancer = (
        f"http://{objects.HAPROXY}.{NAMESPACE}.svc.cluster.local:{objects.HAPROXY_PORT}"
        "/narwhal/engines"
    )
    expected = {"own": 401, "own_wrong_token": 401, "peer": 401, "haproxy": 404}
    found = {}
    for pod in objects.ROUTER_PODS:
        [peer] = [other for other in objects.ROUTER_PODS if other != pod]
        output = cluster.kubectl(
            "exec",
            pod,
            "-c",
            objects.ROUTER,
            "--",
            "python3",
            "-I",
            "-c",
            CONTROL_PROBE,
            f"http://{peer}.{domain}:{objects.ROUTER_PORT}/narwhal/engines",
            balancer,
        )
        found[pod] = json.loads(output.strip().splitlines()[-1])
        if found[pod] != expected:
            raise Failure(f"POST /narwhal/engines from {pod} answered {found[pod]}, not {expected}")
    summary.passed("control-routes-need-token", route="POST /narwhal/engines", statuses=found)


def router_ephemeral(cluster: Cluster, summary: Summary) -> None:
    """No one adds an ephemeral container to a router pod, whose token renews the router Lease,
    nor opens the pod to one by taking its component label off first."""
    pod = objects.ROUTER_PODS[0]
    # Named by digest and on the pod's seccomp filter, so only the ephemeral rule refuses it.
    debug = {"name": "debug", "image": chart_live.NARWHAL, "command": ["true"]}
    patch = {"spec": {"ephemeralContainers": [debug]}}
    refusals = {}

    def kubectl(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*cluster.kubectl_argv(), *args], capture_output=True, text=True, check=False
        )

    def attach(when: str) -> None:
        result = kubectl(
            "patch",
            "pod",
            pod,
            "--subresource=ephemeralcontainers",
            "--type=strategic",
            "--dry-run=server",
            "-p",
            json.dumps(patch),
        )
        if result.returncode == 0:
            raise Failure(f"the admission policy let an ephemeral container onto {pod} {when}")
        if chart_live.EPHEMERAL not in result.stderr:
            raise Failure(
                f"{pod}'s ephemeral container was refused for another reason: "
                f"{result.stderr.strip()}"
            )
        refusals[when] = result.stderr.strip().splitlines()[-1][:300]

    attach("before the relabel")
    # Sent for real, so that a policy that let it through leaves the pod unlabelled for the
    # attach after it.
    result = kubectl("label", "pod", pod, f"{objects.COMPONENT_LABEL}-")
    if result.returncode == 0:
        kubectl("label", "pod", pod, f"{objects.COMPONENT_LABEL}={objects.ROUTER}")
        raise Failure(f"the admission policy let {pod}'s component label be taken off")
    if chart_live.RELABEL not in result.stderr:
        raise Failure(f"{pod}'s relabel was refused for another reason: {result.stderr.strip()}")
    refusals["relabel"] = result.stderr.strip().splitlines()[-1][:300]
    attach("after the relabel")
    summary.passed("router-ephemeral-refused", pod=pod, refusals=refusals)


def router_access(cluster: Cluster, summary: Summary) -> None:
    """The routers hold the Lease the chart made, and their ServiceAccount creates no Lease, so
    it cannot take the controller Lease's name while that Lease is missing."""
    account = f"system:serviceaccount:{NAMESPACE}:{objects.ROUTER_ACCOUNT}"
    found = {}
    for verb, target in (
        ("get", f"leases.coordination.k8s.io/{objects.ROUTER_LEASE}"),
        ("update", f"leases.coordination.k8s.io/{objects.ROUTER_LEASE}"),
        ("create", "leases.coordination.k8s.io"),
        ("create", f"leases.coordination.k8s.io/{fleet_resource.CONTROLLER_LEASE}"),
    ):
        answer = cluster.kubectl("auth", "can-i", verb, target, "--as", account, check=False)
        found[f"{verb} {target}"] = answer.strip()
    expected = {key: "no" if key.startswith("create") else "yes" for key in found}
    if found != expected:
        raise Failure(f"the routers' ServiceAccount may {found}, not {expected}")
    lease = cluster.get("lease", objects.ROUTER_LEASE)
    managers = lease["metadata"].get("labels", {}).get("app.kubernetes.io/managed-by")
    if managers != "Helm":
        raise Failure(f"the router Lease is not the chart's: managed-by {managers}")
    summary.passed("router-lease-access", access=found)


def active_router(cluster: Cluster) -> str | None:
    ready = [pod for pod in objects.ROUTER_PODS if router_ready(cluster, pod) == 200]
    return ready[0] if len(ready) == 1 else None


def serving_objects(cluster: Cluster, fleet: Fleet) -> list[dict]:
    """The router pair and HAProxy, as `router-start` builds them for this fleet."""
    spec = fleet.get()["spec"]
    built = objects.Fleet(
        objects.Owner(fleet_resource.NAME, fleet.uid, NAMESPACE),
        narwhal_image=fleet.image,
        state_claim="narwhal-state",
        haproxy_image=spec["images"]["haproxy"],
        fabric_image=spec["images"]["host"],
        control_token=objects.ApiKey(
            ROUTER_TOKEN_ENV, spec["controlTokenSecret"]["name"], spec["controlTokenSecret"]["key"]
        ),
        engine_account=f"{RELEASE}-engine",
        rdma_resource=spec["engines"]["resources"]["rdma"],
        model_volume=fleet_resource.model_volume(spec["engines"]),
        cluster_domain=spec["haproxy"]["clusterDomain"],
        haproxy_replicas=spec["haproxy"].get("replicas")
        or objects.haproxy_replicas(
            [entry["node"] for entry in spec["engines"].get("nodes") or []]
            or fleet.engine_nodes().values()
        ),
    )
    settings = objects.Routers.of(spec["routers"], FLEET_FILE, fleet.router_files)
    return [*objects.routers(built, settings), *objects.haproxy(built)]


# The long-running pods that keep a ReadWriteMany claim, by component, and why: the controller
# holds every run directory on the state claim, and direct engines hand KV over through slot
# files on their shared claim. docs/deploy/Kubernetes.md#storage-on-a-lost-node says to mount
# both soft. No other long-running pod (engine, sidecar, router, HAProxy, endpoint picker,
# Prometheus or Grafana) mounts one: a pod whose node lost an NFS server mounted `hard` would
# hang the node's shutdown as it exits.
KEPT_CLAIMS = {"controller": "narwhal-state", "direct-engine": "narwhal-engine-shared"}
WORKLOADS = ("Deployment", "StatefulSet", "DaemonSet", "ReplicaSet")


def _pod_spec(document: dict) -> dict:
    spec = document.get("spec") or {}
    return (spec.get("template") or {}).get("spec") or {} if "template" in spec else spec


def shared_claims(documents: list[dict], access: dict[str, list[str]]) -> dict[str, list[str]]:
    """Fail if a long-running pod, or a workload that makes one, mounts a ReadWriteMany claim
    other than the one KEPT_CLAIMS lets its component keep. `access` holds each claim's access
    modes; an unknown claim counts as ReadWriteMany. Return the claims each one mounts."""
    found: dict[str, list[str]] = {}
    for document in documents:
        kind = document["kind"]
        metadata = document["metadata"]
        owners = {ref["kind"] for ref in metadata.get("ownerReferences") or []}
        if kind not in (*WORKLOADS, "Pod") or (kind == "Pod" and "Job" in owners):
            continue
        labels = (document.get("spec", {}).get("template", {}).get("metadata") or metadata).get(
            "labels"
        ) or {}
        component = labels.get(objects.COMPONENT_LABEL, "")
        claims = sorted(
            volume["persistentVolumeClaim"]["claimName"]
            for volume in _pod_spec(document).get("volumes") or []
            if "persistentVolumeClaim" in volume
        )
        for claim in claims:
            shared = "ReadWriteMany" in access.get(claim, ["ReadWriteMany"])
            if shared and KEPT_CLAIMS.get(component) != claim:
                raise Failure(
                    f"{kind.lower()} {metadata['name']} ({component or 'no component'}) mounts "
                    f"the ReadWriteMany claim {claim}"
                )
        if claims:
            found[f"{kind.lower()}/{metadata['name']}"] = claims
    return found


def claim_access(cluster: Cluster) -> dict[str, list[str]]:
    return {
        item["metadata"]["name"]: item["spec"].get("accessModes") or []
        for item in cluster.get("persistentvolumeclaims")["items"]
    }


def no_shared_claims(cluster: Cluster, rendered: list[dict]) -> dict[str, dict[str, list[str]]]:
    """`shared_claims` of the `rendered` workloads and of every live pod and workload in the
    namespace, gate Jobs' pods aside."""
    access = claim_access(cluster)
    # Each item of a list carries its kind.
    live = [
        item
        for kind in ("pods", "deployments", "statefulsets", "daemonsets", "replicasets")
        for item in cluster.get(kind)["items"]
    ]
    return {"rendered": shared_claims(rendered, access), "live": shared_claims(live, access)}


def apply_serving(cluster: Cluster, fleet: Fleet) -> None:
    """Send the serving objects as the controller's ServiceAccount, which the admission policy
    trusts with their labels."""
    for item in serving_objects(cluster, fleet):
        cluster.apply(item, as_controller=True)


def serve(
    cluster: Cluster, fleet: Fleet, template: dict, document: dict, reference: str, summary: Summary
) -> None:
    """Direct engines, their profiles, then the router pair and HAProxy in front of them."""
    selector = f"{objects.COMPONENT_LABEL}=direct-engine"
    wait_for(
        "the engine pods",
        lambda: (
            len(cluster.kubectl("get", "pods", "-l", selector, "-o", "name").split()) == ENGINES
        ),
        120,
    )
    cluster.kubectl("wait", "--for=condition=Ready", "pod", "-l", selector, "--timeout=600s")
    profiled = fleet_file(template, document["directEngines"])
    # It stands in for the controller's gate Jobs, which alone may mount the state claim, so
    # it carries their labels and is sent as the controller.
    cluster.kubectl(
        "create",
        "--as",
        CONTROLLER_ACCOUNT,
        "-f",
        "-",
        input=json.dumps(
            gate_job(
                "profile",
                reference,
                [
                    "python3",
                    "-I",
                    "-c",
                    PROFILE_SCRIPT,
                    json.dumps(profiled),
                    json.dumps(template["runtime"]),
                    f"/narwhal-state/{FLEET_FILE}",
                ],
                {"narwhal-state": f"/narwhal-state/{SERVING_DIR}"},
                {"narwhal-state": SERVING_DIR},
            )
        ),
    )
    lines = wait_job(cluster, "profile", 600).strip().splitlines()
    # It carries a gate Job's labels, so it goes before the checks that count the gate Jobs.
    cluster.kubectl("delete", "job", "profile", "--cascade=foreground", "--wait=true")
    [files] = [line.split(" ", 1)[1] for line in lines if line.startswith("router-files ")]
    fleet.router_files = {
        name: base64.b64decode(value) for name, value in json.loads(files).items()
    }
    profile = lines[-1]
    apply_serving(cluster, fleet)
    wait_for("a router to hold the router Lease", lambda: active_router(cluster), 240, 2)
    cluster.kubectl("rollout", "status", f"deployment/{objects.HAPROXY}", "--timeout=180s")
    routers = cluster.get("pods", "-l", f"{objects.COMPONENT_LABEL}={objects.ROUTER}")["items"]
    nodes = {pod["metadata"]["name"]: pod["spec"].get("nodeName") for pod in routers}
    if len(set(nodes.values())) != len(objects.ROUTER_PODS):
        raise Failure(f"the routers share a node: {nodes}")
    # The chart's workloads, the serving objects router-start builds, and everything running.
    claimed = no_shared_claims(cluster, [*manifests(cluster), *serving_objects(cluster, fleet)])
    owners = {
        f"{kind}/{name}": [
            ref["uid"] for ref in cluster.get(kind, name)["metadata"].get("ownerReferences") or []
        ]
        for kind, name in (
            ("statefulset", objects.ROUTER_SET),
            ("deployment", objects.HAPROXY),
            ("service", objects.ROUTER_SERVICE),
            ("service", objects.HAPROXY),
        )
    }
    if any(uids != [fleet.uid] for uids in owners.values()):
        raise Failure(f"the serving objects are not owned by the fleet: {owners}")
    summary.passed(
        "serving-objects",
        engines=ENGINES,
        profile=profile,
        router_nodes=nodes,
        claims=claimed,
        owned_by_fleet=True,
        sent_as=CONTROLLER_ACCOUNT,
    )


def client_status(cluster: Cluster) -> str | None:
    """`succeeded` or `failed` once the client Job ends, otherwise None."""
    status = cluster.get("job", "client")["status"]
    if status.get("succeeded"):
        return "succeeded"
    if status.get("failed"):
        return "failed"
    return None


def failover(cluster: Cluster, model: dict, summary: Summary) -> dict:
    """Stream completions through HAProxy, delete the lease holder's pod, and judge the stream."""
    url = f"http://{objects.HAPROXY}.{NAMESPACE}.svc.cluster.local:{objects.HAPROXY_PORT}/v1/completions"
    duration = STREAM_BEFORE_S + STREAM_AFTER_S
    image = cluster.get("pod", objects.ROUTER_PODS[0])["spec"]["containers"][0]["image"]
    cluster.apply(
        pod_job(
            "client",
            image,
            [
                "python3",
                "-I",
                "-c",
                CLIENT_SCRIPT,
                url,
                model["served_name"],
                "300",
                str(duration),
                str(STREAM_LOOPS),
            ],
            {},
        )
    )
    pod = wait_for(
        "the client pod",
        lambda: cluster.kubectl(
            "get",
            "pods",
            "-l",
            "job-name=client",
            "-o",
            "jsonpath={.items[0].metadata.name}",
            check=False,
        ).strip(),
        120,
    )
    wait_for(
        "the client pod to run",
        lambda: (
            cluster.kubectl(
                "get", "pod", pod, "-o", "jsonpath={.status.phase}", check=False
            ).strip()
            in ("Running", "Succeeded", "Failed")
        ),
        300,
    )
    lines: list[dict] = []
    # Followed only once the container runs; kubectl gives up on a container still waiting.
    log = subprocess.Popen(
        [*cluster.kubectl_argv(), "logs", "-f", pod],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert log.stdout is not None
    opening = log.stdout.readline()
    if not opening:
        raise Failure(f"the client log ended before its first line; kubectl exited {log.wait()}")
    first = json.loads(opening)
    if not first.get("ready"):
        raise Failure(f"no completion through HAProxy: {first}")
    summary.passed(
        "completion", status=first["status"], seconds=round(first["end"] - first["start"], 2)
    )
    holder = active_router(cluster)
    if holder is None:
        raise Failure("no single router answers /ready with 200 before the failover")
    standby = objects.ROUTER_PODS[1] if holder == objects.ROUTER_PODS[0] else objects.ROUTER_PODS[0]
    restarts = router_container(cluster, standby).get("restartCount", 0)
    time.sleep(STREAM_BEFORE_S)
    deleted_at = time.time()
    cluster.kubectl("delete", "pod", holder, "--wait=false")
    done = False
    # The container log carries the client's stderr too, so a line need not be a record.
    unparsed: list[str] = []
    for line in log.stdout:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            unparsed.append(line.rstrip("\n"))
            print(f"client log line that is not JSON: {line.rstrip()!r}", file=sys.stderr)
            continue
        if not isinstance(record, dict):
            unparsed.append(line.rstrip("\n"))
            continue
        if record.get("done"):
            done = True
            break
        lines.append(record)
    following = log.wait(timeout=60)
    # A stream cut off early would be judged on part of its requests.
    status = wait_for("the client Job to finish", lambda: client_status(cluster), 120)
    if not done or following != 0 or status != "succeeded":
        raise Failure(
            f"the client stream is incomplete: done line {'seen' if done else 'missing'}, "
            f"kubectl logs exited {following}, client Job {status}"
        )
    new_holder = wait_for("the standby to hold the lease", lambda: active_router(cluster), 60)
    if new_holder != standby:
        raise Failure(f"{new_holder} holds the lease after deleting {holder}, not {standby}")
    wait_for(
        f"the replaced {holder} to stand by",
        lambda: router_ready(cluster, holder) == 503,
        180,
    )
    # The standby that took over must keep serving: a restart drops every request in flight.
    container = router_container(cluster, standby)
    if container.get("restartCount", 0) != restarts:
        raise Failure(
            f"{standby} restarted after it took over: "
            f"{(container.get('lastState') or {}).get('terminated')}"
        )
    failed = [record for record in lines if record["status"] != 200]
    ends = sorted(record["end"] for record in lines)
    after = [end for end in ends if end >= deleted_at]
    # The longest time the stream went without a completion, wherever it fell.
    gap = max((b - a for a, b in itertools.pairwise(ends)), default=float("inf"))
    slowest = max(record["end"] - record["start"] for record in lines)
    # Each router names its slot files, so files of both routers mean both handed KV over.
    files = cluster.node_exec(
        cluster.workers[0], "ls", f"{NODE_VOLUMES}/narwhal-engine-shared"
    ).split()
    routers = {name.split("-")[1] for name in files if name.startswith("narwhal-")}
    result = {
        "requests": len(lines),
        "non_200": len(failed),
        "unparsed": len(unparsed),
        "deleted": holder,
        "new_holder": new_holder,
        "gap_s": round(gap, 3),
        "slowest_s": round(slowest, 3),
        "window_s": TAKEOVER_WINDOW_S,
        "handoff_routers": len(routers),
    }
    if failed:
        raise Failure(f"{len(failed)} of {len(lines)} requests failed: {failed[:5]}")
    # A traceback means a client thread died, and its requests stopped being counted.
    if any(line.startswith("Traceback") for line in unparsed):
        raise Failure(f"the client raised: {unparsed}")
    if not after:
        raise Failure("no request completed after the lease holder's pod was deleted")
    # A request held for the whole window still needs the time it takes to serve.
    if gap > TAKEOVER_WINDOW_S or slowest > TAKEOVER_WINDOW_S + SERVE_ALLOWANCE_S:
        raise Failure(
            f"the takeover stopped completions for {gap:.1f} s (slowest request "
            f"{slowest:.1f} s), past the {TAKEOVER_WINDOW_S:g} s HAProxy holds a request"
        )
    if len(routers) < 2:
        raise Failure(f"the engines' shared directory holds slot files of {len(routers)} router")
    summary.passed("router-failover", **result)
    return result


# The Gateway API: the pinned CRDs, Istio as the Gateway implementation, one Gateway, and the
# chart's HTTPRoute in each gateway.mode.
ISTIO_VERSION = "1.32.0"
ISTIO_PILOT_IMAGE = (
    "docker.io/istio/pilot@sha256:5383df363d976589a51ab438831f82e9b5303dfc42128f2fb1f493b3f6acca78"
)
ISTIO_PROXY_IMAGE = (
    "docker.io/istio/proxyv2@sha256:"
    "b8d47c6d8d6e4b3fee7ae1e6f44339ec13091c24dc07f113a35efb0141a688d0"
)
GATEWAY_NAMESPACE = "gateway"
GATEWAY_NAME = "inference"
# Istio names a Gateway's Service <gateway>-<class>.
GATEWAY_URL = f"http://{GATEWAY_NAME}-istio.{GATEWAY_NAMESPACE}.svc.cluster.local"
GATEWAY_PEERS = [
    {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": GATEWAY_NAMESPACE}},
        "podSelector": {"matchLabels": {"gateway.networking.k8s.io/gateway-name": GATEWAY_NAME}},
    }
]
PICKER = f"{RELEASE}-endpoint-picker"
PICKER_SELECTOR = f"{objects.COMPONENT_LABEL}=endpoint-picker"
# Sent through the Gateway from a pod of the fleet's namespace: the status of each route, and
# whether a pod that is not the Gateway's reaches the endpoint picker.
GATEWAY_PROBE = """
import json, socket, sys, time, urllib.error, urllib.request
base, model, picker = sys.argv[1], sys.argv[2], sys.argv[3]
def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else (b"{}" if method == "POST" else None)
    request = urllib.request.Request(base + path, data, {"content-type": "application/json"},
                                     method=method)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            bodies[path] = exc.read().decode(errors="replace")[:300]
        return exc.code
    except OSError as exc:
        bodies[path] = f"{type(exc).__name__}: {exc}"
        return 0
bodies = {}
deadline = time.time() + 180
while call("GET", "/v1/models") != 200 and time.time() < deadline:
    time.sleep(1)
completion = {"model": model, "prompt": "The capital of France is", "max_tokens": 8,
              "temperature": 0}
chat = {"model": model, "messages": [{"role": "user", "content": "Hi"}], "max_tokens": 8}
found = {
    "completion": call("POST", "/v1/completions", completion),
    "chat": call("POST", "/v1/chat/completions", chat),
    "models": call("GET", "/v1/models"),
    "health": call("GET", "/health"),
    "ready": call("GET", "/ready"),
    "targets": call("GET", "/narwhal/targets"),
    "state": call("GET", "/narwhal/state"),
    "handoff": call("GET", "/narwhal/handoff"),
    "engines": call("POST", "/narwhal/engines"),
    "drain": call("POST", "/narwhal/lifecycle/drain"),
    "metrics": call("GET", "/metrics"),
    "post_health": call("POST", "/health"),
}
if picker:
    try:
        socket.create_connection((picker, 9002), timeout=3).close()
        found["picker_from_fleet_namespace"] = "reached"
    except OSError as exc:
        found["picker_from_fleet_namespace"] = type(exc).__name__
print(json.dumps(bodies))
print(json.dumps(found))
"""
ROUTE_STATUSES = {
    "completion": 200,
    "chat": 200,
    "models": 200,
    "health": 200,
    "ready": 200,
    "targets": 200,
    "state": 404,
    "handoff": 404,
    "engines": 404,
    "drain": 404,
    "metrics": 404,
    "post_health": 404,
}
# The 503 a request through the InferencePool may still get while the Lease moves: the new
# holder's own while it finishes taking over, which the picker cannot see. The picker holds a
# request while no ready router holds the Lease, so its `no_router` is a failure here, and so is
# a standby's `standby`.
TAKEOVER_CODES = ('"code":"not_ready"', '"code": "not_ready"')
PICKER_METRICS = (
    "import urllib.request; print(urllib.request.urlopen("
    "'http://127.0.0.1:9090/metrics', timeout=3).read().decode())"
)


def admin(cluster: Cluster, *args: str, **kw: Any) -> str:
    """kubectl without the fleet's namespace, for cluster objects and other namespaces."""
    return run([*cluster.kubectl_argv()[:3], *args], capture=True, **kw)


def conditions(item: dict) -> list[dict[str, dict]]:
    """Each parent's conditions in a route's or a pool's status, by type."""
    return [
        {c["type"]: c for c in parent.get("conditions") or []}
        for parent in (item.get("status") or {}).get("parents") or []
    ]


def accepted(item: dict) -> bool:
    found = conditions(item)
    return bool(found) and all(
        parent.get(kind, {}).get("status") == "True"
        for parent in found
        for kind in ("Accepted", "ResolvedRefs")
    )


def install_gateway(cluster: Cluster, summary: Summary) -> None:
    """The pinned Gateway API and Inference Extension CRDs, Istio with the Inference Extension
    on and no retries, and a Gateway every namespace's routes may attach to."""
    bundles = gateway_crds.install(SCHEMAS)
    for bundle in bundles:
        admin(cluster, "apply", "--server-side", "-f", str(bundle))
    admin(cluster, "wait", "--for=condition=Established", "crd", "--all", "--timeout=60s")
    # The gateway's Envoy retries a request on its fallback load balancer, which may pick any
    # pod of the pool; without retries it sends each request only to the picked router.
    operator = {
        "apiVersion": "install.istio.io/v1alpha1",
        "kind": "IstioOperator",
        "spec": {
            "profile": "minimal",
            "meshConfig": {"defaultHttpRetryPolicy": {"attempts": 0}},
            "values": {
                "pilot": {
                    "image": ISTIO_PILOT_IMAGE,
                    "env": {"ENABLE_GATEWAY_API_INFERENCE_EXTENSION": "true"},
                },
                "global": {"proxy": {"image": ISTIO_PROXY_IMAGE}},
            },
        },
    }
    path = cluster.work / "istio.json"
    path.write_text(json.dumps(operator))
    run(
        [
            str(cluster.tools / "istioctl"),
            "install",
            "--kubeconfig",
            str(cluster.kubeconfig),
            "-y",
            "-f",
            str(path),
        ],
        capture=True,
    )
    admin(cluster, "create", "namespace", GATEWAY_NAMESPACE)
    gateway = {
        "apiVersion": "gateway.networking.k8s.io/v1",
        "kind": "Gateway",
        "metadata": {
            "name": GATEWAY_NAME,
            "namespace": GATEWAY_NAMESPACE,
            # kind has no load balancer; clients reach the Gateway inside the cluster.
            "annotations": {"networking.istio.io/service-type": "ClusterIP"},
        },
        "spec": {
            "gatewayClassName": "istio",
            "listeners": [
                {
                    "name": "http",
                    "port": 80,
                    "protocol": "HTTP",
                    "allowedRoutes": {"namespaces": {"from": "All"}},
                }
            ],
        },
    }
    admin(cluster, "apply", "-f", "-", input=json.dumps(gateway))

    def programmed() -> bool:
        item = json.loads(
            admin(cluster, "get", "gateway", GATEWAY_NAME, "-n", GATEWAY_NAMESPACE, "-o", "json")
        )
        found = {c["type"]: c["status"] for c in (item.get("status") or {}).get("conditions", [])}
        return found.get("Programmed") == "True"

    wait_for("the Gateway to be programmed", programmed, 300, 2)
    summary.passed(
        "gateway-install",
        gateway_api=gateway_crds.GATEWAY_API_VERSION,
        inference_extension=gateway_crds.INFERENCE_EXTENSION_VERSION,
        istio=ISTIO_VERSION,
    )


def upgrade(cluster: Cluster, document: dict) -> None:
    """Apply the chart's CRD server-side, taking its fields from Helm's install, then upgrade
    the release, as Kubernetes.md upgrades it."""
    run(
        [
            *cluster.kubectl_argv()[:3],
            "apply",
            "--server-side",
            "--force-conflicts",
            "-f",
            str(CHART / "crds"),
        ],
        capture=True,
    )
    path = cluster.work / "values.json"
    path.write_text(json.dumps(document))
    cluster.helm("upgrade", RELEASE, str(CHART), "--namespace", NAMESPACE, "-f", str(path))


def gateway_values(document: dict, mode: str) -> dict:
    values = copy.deepcopy(document)
    values["gateway"] = {
        "mode": mode,
        "parentRefs": [{"name": GATEWAY_NAME, "namespace": GATEWAY_NAMESPACE}],
        "peers": copy.deepcopy(GATEWAY_PEERS),
    }
    return values


def probe_gateway(cluster: Cluster, image: str, model: dict, name: str, picker: str) -> dict:
    job = pod_job(
        name,
        image,
        ["python3", "-I", "-c", GATEWAY_PROBE, GATEWAY_URL, model["served_name"], picker],
        {},
    )
    cluster.apply(job)
    *_, bodies, found = wait_job(cluster, name, 300).strip().splitlines()
    print(json.dumps({"probe": name, "failed_bodies": json.loads(bodies)}), flush=True)
    return json.loads(found)


def picker_counts(cluster: Cluster) -> dict[str, float]:
    """The endpoint picker pods' metrics, summed over the pods."""
    total: dict[str, float] = {}
    pods = cluster.get("pods", "-l", PICKER_SELECTOR)["items"]
    for pod in pods:
        if pod["metadata"].get("deletionTimestamp"):
            continue
        text = cluster.kubectl(
            "exec", pod["metadata"]["name"], "--", "python3", "-I", "-c", PICKER_METRICS
        )
        for line in text.splitlines():
            if line and not line.startswith("#"):
                key, _, value = line.rpartition(" ")
                total[key] = total.get(key, 0.0) + float(value)
    return total


def picks(counts: dict[str, float], router: str) -> float:
    return counts.get(f'narwhal_endpoint_picker_picks_total{{router="{router}"}}', 0.0)


def gateway_routes(cluster: Cluster, document: dict, model: dict, summary: Summary) -> None:
    """The HTTPRoute mode: the Gateway forwards the serving routes to HAProxy, and answers 404
    to every control and state route."""
    image = cluster.get("pod", objects.ROUTER_PODS[0])["spec"]["containers"][0]["image"]
    upgrade(cluster, gateway_values(document, "httpRoute"))
    wait_for(
        "the HTTPRoute to be accepted",
        lambda: accepted(cluster.get("httproute", RELEASE)),
        180,
        2,
    )
    found = probe_gateway(cluster, image, model, "gateway-route-probe", "")
    if found != ROUTE_STATUSES:
        raise Failure(f"through the HTTPRoute to HAProxy: {found}, not {ROUTE_STATUSES}")
    summary.passed("gateway-http-route", backend=objects.HAPROXY, statuses=found)


def gateway_pool(cluster: Cluster, document: dict, model: dict, summary: Summary) -> None:
    """The InferencePool mode: the endpoint picker sends every request to the Lease holder, the
    route filter holds, and only the Gateway reaches the picker."""
    image = cluster.get("pod", objects.ROUTER_PODS[0])["spec"]["containers"][0]["image"]
    upgrade(cluster, gateway_values(document, "inferencePool"))
    cluster.kubectl("rollout", "status", f"deployment/{PICKER}", "--timeout=180s")
    for kind in ("httproute", "inferencepool"):
        wait_for(
            f"the {kind} to be accepted",
            lambda kind=kind: accepted(cluster.get(kind, RELEASE)),
            180,
            2,
        )
    holder = active_router(cluster)
    if holder is None:
        raise Failure("no single router answers /ready with 200 before the InferencePool checks")
    [standby] = [pod for pod in objects.ROUTER_PODS if pod != holder]
    picker = f"{PICKER}.{NAMESPACE}.svc.cluster.local"
    found = probe_gateway(cluster, image, model, "gateway-pool-probe", picker)
    reached = found.pop("picker_from_fleet_namespace")
    if found != ROUTE_STATUSES:
        logs = cluster.kubectl("logs", f"deployment/{PICKER}", "--tail=40", check=False)
        raise Failure(
            f"through the InferencePool: {found}, not {ROUTE_STATUSES}; the picker logged "
            f"{logs[-3000:]}; its metrics {picker_counts(cluster)}"
        )
    # The picker's NetworkPolicy admits only the Gateway's pods.
    if reached == "reached":
        raise Failure("a pod of the fleet's namespace reached the endpoint picker")
    counts = picker_counts(cluster)
    if picks(counts, holder) < 1 or picks(counts, standby):
        raise Failure(f"the picker did not pick only {holder}: {counts}")
    summary.passed(
        "gateway-inference-pool",
        holder=holder,
        picks={pod: picks(counts, pod) for pod in objects.ROUTER_PODS},
        statuses=found,
        picker_from_fleet_namespace=reached,
    )


def gateway_failover(cluster: Cluster, model: dict, summary: Summary) -> None:
    """Stream completions through the InferencePool and delete the Lease holder's pod: the
    picks move to the new holder within the takeover window, every request is tallied, and no
    request reaches a standby."""
    holder = active_router(cluster)
    if holder is None:
        raise Failure("no single router answers /ready with 200 before the gateway failover")
    [standby] = [pod for pod in objects.ROUTER_PODS if pod != holder]
    image = cluster.get("pod", standby)["spec"]["containers"][0]["image"]
    name = "gateway-client"
    cluster.apply(
        pod_job(
            name,
            image,
            [
                "python3",
                "-I",
                "-c",
                CLIENT_SCRIPT,
                f"{GATEWAY_URL}/v1/completions",
                model["served_name"],
                "120",
                str(STREAM_BEFORE_S + STREAM_AFTER_S),
                str(STREAM_LOOPS),
            ],
            {},
        )
    )
    pod = wait_for(
        "the gateway client pod",
        lambda: cluster.kubectl(
            "get",
            "pods",
            "-l",
            f"job-name={name}",
            "-o",
            "jsonpath={.items[0].metadata.name}",
            check=False,
        ).strip(),
        120,
    )
    wait_for(
        "the gateway client pod to run",
        lambda: (
            cluster.kubectl(
                "get", "pod", pod, "-o", "jsonpath={.status.phase}", check=False
            ).strip()
            in ("Running", "Succeeded", "Failed")
        ),
        300,
    )
    # Followed only for the first completion, which starts the clock; the whole log is read once
    # the Job ends.
    log = subprocess.Popen(
        [*cluster.kubectl_argv(), "logs", "-f", pod], stdout=subprocess.PIPE, text=True
    )
    assert log.stdout is not None
    first = json.loads(log.stdout.readline() or "{}")
    log.terminate()
    log.wait(timeout=30)
    if not first.get("ready"):
        raise Failure(f"no completion through the InferencePool: {first}")
    time.sleep(STREAM_BEFORE_S)
    deleted_at = time.time()
    cluster.kubectl("delete", "pod", holder, "--wait=false")
    # The deleted pod is not ready from its deletion on, so the picker stops picking it.
    time.sleep(1)
    before = picker_counts(cluster)
    status = wait_for("the gateway client Job to finish", lambda: job_status(cluster, name), 180)
    records = []
    for line in cluster.kubectl("logs", pod).splitlines():
        with contextlib.suppress(json.JSONDecodeError):
            records.append(json.loads(line))
    records = [r for r in records if isinstance(r, dict)]
    done = any(r.get("done") for r in records)
    lines = [r for r in records if "status" in r and "ready" not in r]
    if not done or status != "succeeded":
        raise Failure(f"the gateway client stream is incomplete: done {done}, Job {status}")
    new_holder = wait_for("the standby to hold the lease", lambda: active_router(cluster), 60)
    if new_holder != standby:
        raise Failure(f"{new_holder} holds the lease after deleting {holder}, not {standby}")
    wait_for(
        f"the replaced {holder} to stand by", lambda: router_ready(cluster, holder) == 503, 180
    )
    after = picker_counts(cluster)
    served = [r for r in lines if r["status"] == 200]
    held = [
        r
        for r in lines
        if r["status"] == 503 and any(code in r["error"] for code in TAKEOVER_CODES)
    ]
    other = [r for r in lines if r not in served and r not in held]
    ends = sorted(r["end"] for r in served)
    gap = max((b - a for a, b in itertools.pairwise(ends)), default=float("inf"))
    result = {
        "requests": len(lines),
        "served": len(served),
        "takeover_503": len(held),
        "slowest_s": round(max(r["end"] - r["start"] for r in lines), 3),
        "held": after.get("narwhal_endpoint_picker_held_total", 0.0),
        "other": len(other),
        "deleted": holder,
        "new_holder": new_holder,
        "gap_s": round(gap, 3),
        "window_s": TAKEOVER_WINDOW_S,
        "picks_of_deleted_after": picks(after, holder) - picks(before, holder),
        "picks_of_new_holder": picks(after, new_holder),
        "lease_changes": after.get("narwhal_endpoint_picker_lease_changes_total", 0.0),
    }
    if other:
        raise Failure(
            f"{len(other)} requests through the InferencePool failed otherwise: {other[:5]}"
        )
    if not [end for end in ends if end >= deleted_at]:
        raise Failure("no request completed through the InferencePool after the deletion")
    # A request held for the whole window still needs the time it takes to serve.
    if gap > TAKEOVER_WINDOW_S or result["slowest_s"] > TAKEOVER_WINDOW_S + SERVE_ALLOWANCE_S:
        raise Failure(f"the InferencePool stopped completions for {gap:.1f} s: {result}")
    if result["picks_of_deleted_after"] or not result["picks_of_new_holder"]:
        raise Failure(f"the picks did not move to {new_holder} alone: {result}")
    if not result["lease_changes"]:
        raise Failure(f"the picker saw no Lease change: {result}")
    summary.passed("gateway-failover", **result)


def job_status(cluster: Cluster, name: str) -> str | None:
    status = cluster.get("job", name)["status"]
    if status.get("succeeded"):
        return "succeeded"
    if status.get("failed"):
        return "failed"
    return None


def gateways(cluster: Cluster, document: dict, model: dict, summary: Summary) -> None:
    """Both gateway modes on the running fleet, then the release as it was."""
    install_gateway(cluster, summary)
    gateway_routes(cluster, document, model, summary)
    gateway_pool(cluster, document, model, summary)
    gateway_failover(cluster, model, summary)
    upgrade(cluster, document)
    wait_for(
        "the endpoint picker to go",
        lambda: not cluster.get("pods", "-l", PICKER_SELECTOR)["items"],
        120,
        2,
    )


# A paused worker stops answering, as a node cut off from the cluster: the node lifecycle
# controller marks it NotReady after its grace period, about 50 s on kind, and taints it, and
# HAProxy's pod leaves it HAPROXY_EVICTION_SECONDS later.
NODE_LOSS_S = 180.0
HEALTH_SCRIPT = """
import json, sys, time, urllib.request
url, count = sys.argv[1], int(sys.argv[2])
answers = []
for _ in range(count):
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            answers.append(response.status)
    except Exception as exc:
        answers.append(f"{type(exc).__name__}: {exc}")
    time.sleep(0.25)
print(json.dumps(answers))
"""


def haproxy_pods(cluster: Cluster) -> dict[str, str]:
    """The HAProxy pods that are not being deleted, each with its node."""
    pods = cluster.get("pods", "-l", f"{objects.COMPONENT_LABEL}={objects.HAPROXY}")["items"]
    return {
        pod["metadata"]["name"]: pod["spec"].get("nodeName", "")
        for pod in pods
        if not pod["metadata"].get("deletionTimestamp")
    }


def ready_endpoints(cluster: Cluster) -> set[str]:
    """The pods the Service haproxy sends connections to."""
    slices = cluster.get("endpointslices", "-l", f"kubernetes.io/service-name={objects.HAPROXY}")
    return {
        endpoint["targetRef"]["name"]
        for item in slices["items"]
        for endpoint in item.get("endpoints") or []
        if (endpoint.get("conditions") or {}).get("ready") and endpoint.get("targetRef")
    }


def node_ready(cluster: Cluster, node: str) -> bool:
    conditions = (cluster.get("node", node).get("status") or {}).get("conditions") or []
    return any(c["type"] == "Ready" and c["status"] == "True" for c in conditions)


def router_holder(cluster: Cluster) -> str:
    """The router pod that holds the routers' Lease, from its holder identity."""
    holder = cluster.kubectl(
        "get",
        "lease",
        objects.ROUTER_LEASE,
        "-o",
        "jsonpath={.spec.holderIdentity}",
        check=False,
    ).strip()
    return holder.split(":", 1)[0]


def router_container(cluster: Cluster, pod: str) -> dict:
    statuses = cluster.get("pod", pod).get("status", {}).get("containerStatuses") or []
    return next((status for status in statuses if status["name"] == "router"), {})


def router_reason(cluster: Cluster, pod: str) -> str:
    """The `reason` of a router's /ready, read inside its own pod, or "" without one."""
    script = (
        "import json, os, urllib.error, urllib.request\n"
        "url = f\"http://{os.environ['NARWHAL_POD_IP']}:8000/ready\"\n"
        "try:\n    body = urllib.request.urlopen(url, timeout=3).read()\n"
        "except urllib.error.HTTPError as exc:\n    body = exc.read()\n"
        "except OSError:\n    body = b'{}'\n"
        "print(json.loads(body or b'{}').get('reason') or '')\n"
    )
    output = cluster.kubectl(
        "exec", pod, "-c", "router", "--", "python3", "-c", script, check=False
    )
    return output.strip()


def fleet_status(cluster: Cluster, fleet: Fleet, inside: str) -> dict:
    """`narwhal fleet status` as the controller's router-check Job runs it, from inside the
    router pod `inside`, which the NetworkPolicy lets reach both routers."""
    domain = f"{objects.ROUTER_SERVICE}.{NAMESPACE}.svc.cluster.local"
    urls = [f"http://{pod}.{domain}:{objects.ROUTER_PORT}" for pod in objects.ROUTER_PODS]
    engines = json.loads(fleet.router_files[FLEET_FILE.rpartition("/")[2]])["engines"]
    request = {
        "verb": "status",
        "engines": [],
        "deadline_s": None,
        "timeout_s": 30,
        "fleet_engines": engines,
    }
    output = cluster.kubectl(
        "exec",
        inside,
        "-c",
        "router",
        "--",
        *("python3", "-I", "-m", "narwhal.deployment.host_http", "fleet"),
        *("--request", json.dumps(request), *urls),
        check=False,
    )
    for line in output.splitlines():
        if line.startswith("narwhal-file result.json "):
            return json.loads(base64.b64decode(line.split(" ", 2)[2]))
    raise Failure(f"fleet status from {inside} returned no result: {output[-2000:]}")


def recovered(found: dict) -> str:
    """Why `fleet status` does not find the pair and its engines whole yet, or ""."""
    if found.get("outcome") != "ok":
        return f"outcome {found.get('outcome')}: {found.get('error')}; {found.get('differences')}"
    routers = {row["url"]: row for row in found.get("routers") or []}
    others = [row for url, row in routers.items() if url != found.get("router")]
    if [row.get("reason") for row in others] != ["shadowing"]:
        return f"the other router is not standing by: {others}"
    rows = (found.get("membership") or {}).get("engines") or []
    out = [row["engine"] for row in rows if not row["accepts_new"] or row["state"] != "active"]
    return f"engines out of placement: {out}" if out else ""


def node_loss(cluster: Cluster, fleet: Fleet, summary: Summary) -> None:
    """Pause the worker the controller does not run on, as a node that stops answering, with
    the router that holds the routers' Lease on it. Once Kubernetes marks it NotReady, the
    Service must send nothing to its HAProxy pod, every request through HAProxy must reach the
    other pod, the lost pod's replacement must start on the live worker, and the fleet's
    EngineNodesReady condition must name the node; the other router must take the Lease.

    Once the worker resumes, the router there finds its Lease taken: it must exit with status
    3 and come back as the standby, the routers must take the engine there back into
    placement, `narwhal fleet status` must find the pair and every engine whole, the fleet
    must be Ready, and the controller must have logged the loss and the return."""
    held = cluster.get("pod", controller_pod(cluster))["spec"]["nodeName"]
    [lost] = [worker for worker in cluster.workers if worker != held]
    routers = {
        pod["metadata"]["name"]: pod["spec"].get("nodeName")
        for pod in cluster.get("pods", "-l", f"{objects.COMPONENT_LABEL}={objects.ROUTER}")["items"]
    }
    [active] = [pod for pod, node in routers.items() if node == lost]
    [other] = [pod for pod in routers if pod != active]
    if router_holder(cluster) != active:
        # Move the Lease to the router on the worker about to be lost.
        cluster.kubectl("delete", "pod", other, "--wait=false")
        wait_for(f"{active} to hold the router Lease", lambda: router_holder(cluster) == active, 60)
        wait_for(
            f"the replaced {other} to stand by", lambda: router_ready(cluster, other) == 503, 180
        )
    restarts = int(router_container(cluster, active).get("restartCount") or 0)
    pods = haproxy_pods(cluster)
    if sorted(pods.values()) != sorted(cluster.workers):
        raise Failure(f"HAProxy does not run one pod on each worker: {pods}")
    [gone] = [name for name, node in pods.items() if node == lost]
    url = f"http://{objects.HAPROXY}.{NAMESPACE}.svc.cluster.local:{objects.HAPROXY_PORT}/health"
    run(["docker", "pause", lost])
    paused = time.monotonic()
    try:
        wait_for(f"{other} to take the router Lease", lambda: router_holder(cluster) == other, 60)
        took_s = time.monotonic() - paused
        wait_for(f"{lost} to be NotReady", lambda: not node_ready(cluster, lost), NODE_LOSS_S, 2)
        not_ready_s = time.monotonic() - paused
        wait_for(
            f"the Service haproxy to drop {gone}",
            lambda: ready_endpoints(cluster) == set(pods) - {gone},
            NODE_LOSS_S,
            2,
        )
        dropped_s = time.monotonic() - paused
        job = pod_job(
            "node-loss-client", fleet.image, ["python3", "-I", "-c", HEALTH_SCRIPT, url, "40"], {}
        )
        job["spec"]["template"]["spec"]["nodeName"] = held
        cluster.apply(job)
        answers = json.loads(wait_job(cluster, "node-loss-client", 120).strip().splitlines()[-1])
        if any(answer != 200 for answer in answers):
            raise Failure(f"HAProxy did not answer every request with {lost} lost: {answers}")

        def replaced() -> str:
            now = haproxy_pods(cluster)
            fresh = [name for name, node in now.items() if name not in pods and node == held]
            if not fresh:
                return ""
            pod = cluster.get("pod", fresh[0])
            ready = [c for c in pod["status"].get("conditions") or [] if c["type"] == "Ready"]
            return fresh[0] if ready and ready[0]["status"] == "True" else ""

        replacement = wait_for(f"a new HAProxy pod on {held}", replaced, NODE_LOSS_S, 2)
        replaced_s = time.monotonic() - paused

        def reported() -> str:
            found = fleet.conditions().get(fleet_resource.ENGINE_NODES_READY) or {}
            message = str(found.get("message", ""))
            return message if found.get("status") == "False" and f"node {lost} " in message else ""

        message = wait_for("EngineNodesReady to name the lost node", reported, NODE_LOSS_S, 2)
    finally:
        run(["docker", "unpause", lost], check=False)
    resumed = time.monotonic()
    wait_for(f"{lost} to be Ready again", lambda: node_ready(cluster, lost), NODE_LOSS_S, 2)
    wait_for(
        "EngineNodesReady to be True again",
        lambda: fleet.condition(fleet_resource.ENGINE_NODES_READY) == "True",
        NODE_LOSS_S,
        2,
    )
    # The router that lost its Lease leaves for the kubelet to start it again as the standby,
    # instead of staying fenced with its pod Ready.
    wait_for(
        f"the fenced {active} to exit and restart",
        lambda: int(router_container(cluster, active).get("restartCount") or 0) > restarts,
        NODE_LOSS_S,
        2,
    )
    ended = (router_container(cluster, active).get("lastState") or {}).get("terminated") or {}
    if ended.get("exitCode") != 3:
        raise Failure(f"the fenced {active} ended with {ended}, not exit status 3")
    wait_for(f"{active} to stand by", lambda: router_reason(cluster, active) == "shadowing", 180, 2)
    if router_holder(cluster) != other:
        raise Failure(
            f"{router_holder(cluster)} holds the router Lease after the loss, not {other}"
        )
    # The routers take the engine on the resumed worker back, and status finds the pair whole.
    wait_for(
        "fleet status to find the pair and its engines whole",
        lambda: not recovered(fleet_status(cluster, fleet, other)),
        NODE_LOSS_S,
        5,
    )
    whole_s = time.monotonic() - resumed
    found = fleet_status(cluster, fleet, other)
    wait_for(
        "the fleet to be Ready again",
        lambda: fleet.condition(fleet_resource.READY) == "True",
        NODE_LOSS_S,
        2,
    )
    log = cluster.kubectl("logs", f"deployment/{CONTROLLER}", check=False)
    lines = [line for line in log.splitlines() if " httpx " not in line]
    said = {
        "loss": any(
            f"engine node {lost} " in line and "serve nothing until it returns" in line
            for line in lines
        ),
        "return": any(f"engine node {lost} is Ready again" in line for line in lines),
    }
    if not all(said.values()):
        raise Failure(f"the controller did not log the node's loss and return: {said}")
    if "FileExistsError" in log:
        raise Failure("the controller log holds a FileExistsError")
    summary.passed(
        "node-loss",
        lost=lost,
        lease_taken_s=round(took_s, 1),
        not_ready_s=round(not_ready_s, 1),
        endpoint_dropped_s=round(dropped_s, 1),
        requests=len(answers),
        replacement=replacement,
        replaced_s=round(replaced_s, 1),
        condition=message,
        fenced_router=active,
        fenced_exit=ended.get("exitCode"),
        whole_after_s=round(whole_s, 1),
        status=found["outcome"],
        routers={row["url"]: row["reason"] for row in found["routers"]},
    )


@contextlib.contextmanager
def narwhal_image() -> Iterator[str]:
    tag = f"narwhal-e2e:{uuid.uuid4().hex[:12]}"
    run(["docker", "build", "-q", "-t", tag, str(ROOT)], capture=True)
    try:
        yield tag
    finally:
        run(["docker", "image", "rm", "-f", tag], capture=True, check=False)


# The lines of each router log `diagnose` prints, from the end.
ROUTER_LOG_LINES = 150


def routine(line: str) -> bool:
    """A router log line that says nothing about its lease or role: its HTTP client's, its
    access log's, or a monitoring pass's summary, which come several times a second."""
    return (
        " httpx " in line
        or (line.startswith("INFO:") and " HTTP/1." in line)
        or " narwhal.monitoring_loop loop | " in line
    )


def router_logs(cluster: Cluster) -> str:
    """Each router container's log, and the log of the one before it when the kubelet
    restarted it, without the HTTP client's lines: why a router fenced, exited or restarted."""
    parts = []
    for pod in objects.ROUTER_PODS:
        try:
            status = router_container(cluster, pod)
        except Failure as error:
            parts.append(f"--- {pod}: {error}")
            continue
        last = (status.get("lastState") or {}).get("terminated")
        parts.append(f"--- {pod}: restarts {status.get('restartCount')}, last exit {last}")
        for previous in (True, False) if last else (False,):
            argv = ["logs", pod, "-c", objects.ROUTER, *(["--previous"] if previous else [])]
            log = cluster.kubectl(*argv, check=False)
            lines = [line for line in log.splitlines() if not routine(line)]
            parts.append(f"--- {pod}, {'previous' if previous else 'current'} container")
            parts.extend(lines[-ROUTER_LOG_LINES:])
    return "\n".join(parts)


def diagnose(cluster: Cluster) -> None:
    with contextlib.suppress(Failure):
        print(cluster.kubectl("get", "narwhalfleet,pods,jobs", "-o", "wide"), file=sys.stderr)
    with contextlib.suppress(Failure):
        log = cluster.kubectl("logs", f"deployment/{CONTROLLER}", check=False)
        # The controller's own lines, without its HTTP client's.
        lines = [line for line in log.splitlines() if " httpx " not in line]
        print("\n".join(lines[-60:]), file=sys.stderr)
    with contextlib.suppress(Failure):
        print(router_logs(cluster), file=sys.stderr)
    with contextlib.suppress(Failure):
        events = cluster.kubectl(
            "get", "events", "--sort-by=.lastTimestamp", "-o", "wide", check=False
        )
        print("\n".join(events.splitlines()[-80:]), file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--tools", type=Path, required=True, help="directory with kind, kubectl and helm"
    )
    parser.add_argument("--keep", action="store_true", help="keep the cluster for inspection")
    args = parser.parse_args()
    for name in ("kind", "kubectl", "helm", "istioctl"):
        if not (args.tools / name).is_file():
            raise SystemExit(f"{args.tools / name} is missing; run make chart-e2e-tools")
    template = json.loads(TEMPLATE.read_text())
    model, runtime = template["model"], template["runtime"]
    model_path = fetch_model(model)
    work = Path(tempfile.mkdtemp(prefix="narwhal-chart-e2e-"))
    cluster = Cluster(args.tools.resolve(), work)
    summary = Summary()
    try:
        with narwhal_image() as tag:
            cluster.create(model_path.parent)
            print(json.dumps({"cluster": cluster.name, "nodes": cluster.workers}), flush=True)
            reference = cluster.load_image(tag)
            prepare(cluster)
            document = values(reference, model, runtime)
            install(cluster, document, summary)
            fleet = Fleet(cluster, reference)
            gitops(cluster, fleet, summary)
            serve(cluster, fleet, template, document, reference, summary)
            control_routes(cluster, summary)
            router_ephemeral(cluster, summary)
            router_access(cluster, summary)
            result = failover(cluster, model, summary)
            gateways(cluster, document, model, summary)
            node_loss(cluster, fleet, summary)
            jobs = edits(cluster, fleet, summary)
            restart(cluster, fleet, jobs, summary)
            stop(cluster, fleet, summary)
            forged(cluster, summary)
            chart_drift(cluster, summary)
            workstation_cli(cluster, fleet, summary)
            # Garbage collection takes the serving objects too.
            apply_serving(cluster, fleet)
            delete(cluster, fleet, summary)
            redeploy_reusing(cluster, fleet, summary)
            layouts(cluster, reference, summary)
            print(
                json.dumps(
                    {
                        "passed": True,
                        "elapsed_s": summary.elapsed(),
                        "checks": len(summary.checks),
                        "failover": {
                            key: result[key]
                            for key in ("requests", "non_200", "gap_s", "slowest_s")
                        },
                    }
                ),
                flush=True,
            )
    except Failure as error:
        summary.failed(str(error))
        diagnose(cluster)
        return 1
    finally:
        if args.keep:
            print(f"kept cluster {cluster.name}; kubeconfig {cluster.kubeconfig}")
        else:
            cluster.delete()
            shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
