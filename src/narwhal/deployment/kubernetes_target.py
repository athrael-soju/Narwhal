"""`narwhal deploy --target kubernetes`: the stage graph on a Kubernetes cluster, for one fleet.

The actions reach the cluster through a `Cluster`: `ApiCluster` in the fleet controller, or
`KubectlCluster` for the dry deployment that a workstation's `plan` and `status` read.
`kubernetes_objects` builds every object with the fleet as its controlling owner.

Every stage that checks the cluster runs the check as a gate Job. A Job's name follows from
the fleet's uid, the stage instance, the attempt and the Job's place in the attempt, so a
replayed attempt adopts the Job it started. Inputs travel in a ConfigMap and outputs come back
in the Job's log, as `kubernetes_gate` prints them.

A Job or pod that cannot run fails its stage at once. The engine API key never reaches the
runner: pods and Jobs read it from the Secret the fleet names or the controller generates.
"""

from __future__ import annotations

import copy
import functools
import hashlib
import inspect
import json
import math
import os
import re
import secrets
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, TypeVar, cast
from urllib.parse import urlsplit

from narwhal import provenance
from narwhal.contracts import canonical_digest
from narwhal.engines.attestation import AttestationDocument, launch_digest
from narwhal.runtime import kubernetes_api
from narwhal.runtime.kubernetes_api import (
    CONFIG_MAP,
    DEPLOYMENT,
    JOB,
    LEASE,
    NODE,
    POD,
    SERVICE,
    STATEFUL_SET,
    ApiClient,
    Conflict,
    Kind,
    KubernetesError,
    LogTooLarge,
    NotFound,
    OutcomeUnknown,
    Unavailable,
)

from ..command_results import redact_secrets
from ..serving.control_token import BASE64URL_CHARACTERS, GENERATE, HEX_DIGITS, ROUTER_TOKEN_ENV
from . import (
    cache_groups,
    deployment_status,
    discovery,
    fabric,
    fleet_resource,
    kubernetes_gate,
    kubernetes_objects,
    model_fetch,
    release_manifest,
    remote,
    reuse,
    router_settings,
    run_record,
    topology,
)
from .attestation_contract.pod_engine import CONTAINERS
from .deploy import InputError, limits_slo, settings
from .deploy import recovery_url as recovery_url
from .deploy_graph import CACHE_CAPTURE, EDGE, ENGINE, GROUP, MODEL_FETCH, TRANSFER_MEASUREMENT
from .engine_launch import check_hardware, load_launches, profiling_limits
from .fleet_resource import (
    CONTROL_TOKEN_SECRET_ENV,
    ENGINE_KEY_SECRET,
    FABRIC_IMAGE_ENV,
    FLEET_UID_ENV,
    HAPROXY_ENV,
    HAPROXY_IMAGE_ENV,
    MODEL_TOKEN_SECRET_ENV,
    NODE_COUNT_ENV,
    NODE_SELECTOR_ENV,
    ROUTER_TOKEN_SECRET,
    ROUTERS_ENV,
    TOLERATIONS_ENV,
    VolumePolicy,
    check_model_volume,
    spec_env,
    variable_fact,
)
from .fleet_resource import MAX_ENGINES as MAX_NODE_COUNT
from .graph import INPUT as INPUT_FACT
from .hosts import HOST_CAUSE, SSH, Host, replace_private, write_private
from .kubernetes_graph import KUBERNETES_GRAPH
from .kubernetes_objects import GateJob, Owner, controlled
from .launch_engine import checkpoint as checkpoint_manifest
from .launch_engine import engine_set
from .launch_engine.accelerators import HCA_COUNTERS_MISSING, driver_identity, gpu_inventory
from .launch_engine.backend import (
    CacheRegistration,
    ModelFormats,
    cache_capture,
    engine_backend,
    launcher,
    plan_launcher,
    transfer_measurement,
)
from .launch_engine.kubernetes import (
    API_KEY_SECRET_ENV,
    CHECKED_ANNOTATION,
    POD_RECORDS,
    RUN_AS_GROUP_ENV,
    RUN_AS_USER_ENV,
    SERVICE_ACCOUNT_ENV,
    SIDECAR_IMAGE_ENV,
    SIDECAR_USER_ENV,
    api_key_secret,
    run_as,
    sidecar_user,
)
from .launch_engine.plan import API_KEY_ENV, checkpoint_dtype, conv_state_layers, gpu_transport
from .reuse import Read, host_fingerprint
from .role_env import HELPER_DIRECTORY, helpers, read_environment, select_values, write_environment
from .run_record import PASSED, key
from .runner import (
    Cancelled,
    Held,
    Input,
    Interrupted,
    Outcome,
    Runner,
    RunResult,
    StageContext,
    Stop,
    Unobserved,
    check_directory,
)
from .stages import StageTimeout
from .topology import GONE, SERVING_ENGINES, node_not_ready

TARGET = "kubernetes"
LAST_STAGE = "router-start"

NAMESPACE = fleet_resource.NAMESPACE_ENV
FLEET_UID = FLEET_UID_ENV
CONTEXT = "NARWHAL_KUBERNETES_CONTEXT"
KUBECTL = "NARWHAL_KUBECTL"
STATE_CLAIM = fleet_resource.STATE_CLAIM_ENV
GPU_RESOURCE = "NARWHAL_KUBERNETES_GPU_RESOURCE"
RDMA_RESOURCE = "NARWHAL_KUBERNETES_RDMA_RESOURCE"
MODEL_VOLUME = "NARWHAL_KUBERNETES_MODEL_VOLUME"
RUNTIME_CLASS = "NARWHAL_KUBERNETES_RUNTIME_CLASS"
# The engines' ServiceAccount. The chart makes it as `<release>-engine` and names it in the
# controller's settings. No fleet sets it.
ENGINE_ACCOUNT = SERVICE_ACCOUNT_ENV
# From the controller's settings: the user the engine pods' attestation sidecars run as, and
# the user and group the controller and its gates run as. The group is the sidecars' primary
# group.
SIDECAR_USER = SIDECAR_USER_ENV
RUN_AS_USER = RUN_AS_USER_ENV
RUN_AS_GROUP = RUN_AS_GROUP_ENV
# How the workstation reaches the cluster. The controller in the cluster needs neither.
WORKSTATION_INPUTS = (CONTEXT, KUBECTL)
# The inputs `narwhal-engine prepare --backend kubernetes` reads from its Job's role file.
# The engine pod's init container that checks its GPUs, HCA and launch before the engine starts.
RUNTIME_CHECK_CONTAINER = "runtime-check"

POD_INPUTS = (
    GPU_RESOURCE,
    RDMA_RESOURCE,
    MODEL_VOLUME,
    RUNTIME_CLASS,
    API_KEY_SECRET_ENV,
    ENGINE_ACCOUNT,
    SIDECAR_IMAGE_ENV,
    SIDECAR_USER,
    RUN_AS_USER,
    RUN_AS_GROUP,
)
# The engine node of engine role n.
NODE_NAME = re.compile(r"NARWHAL_NODE_([1-9][0-9]*)_KUBERNETES_NODE")
DNS_NAME = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*")
DNS_LABEL = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?")
FILE_KEY = re.compile(r"[-._A-Za-z0-9]{1,253}")
DIGEST = re.compile(r"[^\s@]+@sha256:[0-9a-f]{64}")
UID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

# The fleet, as the API serves it.
FLEET = Kind(
    fleet_resource.GROUP, fleet_resource.VERSION, fleet_resource.KIND, fleet_resource.PLURAL
)

# Where the cluster's containers see things.
STATE = "/narwhal-state"
INPUT = "/narwhal-input"
MODEL = "/model"
ROUTER_HOME = "/narwhal-router"
ROUTERS = kubernetes_objects.ROUTER_PODS
# What fleet-limits writes to the state volume: the fleet file, then the profiles and
# calibration it names beside it, then the profiles' samples. Preflight checks the samples.
LIMITS_FILES = (
    "fleet.json",
    "first-token-calibration.json",
    "profiles.json",
    "profiles.samples.json",
)
# What the routers read from their ConfigMaps. A router loads the fitted profiles and checks
# every attempt of the calibration. It reads no profile sample, which stays in the run record.
ROUTER_FILES = LIMITS_FILES[:3]
# The first router pod, by its name in the routers' headless Service of the fleet's namespace.
# HAProxy forwards only the serving routes, so a router's own address stands for the router.
ROUTER_URL = (
    f"http://{ROUTERS[0]}.{kubernetes_objects.ROUTER_SERVICE}:{kubernetes_objects.ROUTER_PORT}"
)
ROUTER_COMPONENT = "router"
# Where a host-script Job unpacks its inputs, as an SSH host's deployment directory.
REMOTE_DIR = "/tmp/narwhal-in"
ENGINE_CONTAINER = "engine"
SIDECAR_CONTAINER = "attestation"
GATE_CONTAINER = kubernetes_objects.GATE
# The scheduling gate each engine pod waits at until engine-start pins it to its node.
PLACEMENT_GATE = fleet_resource.PLACEMENT_GATE
ATTESTATION_PORT = fleet_resource.ATTESTATION_PORT
# The label the Job controller gives each pod of a Job.
JOB_NAME_LABEL = "batch.kubernetes.io/job-name"
# The label the Job controller gives each pod of a Job: the Job's uid, which no client chooses.
CONTROLLER_UID_LABEL = "batch.kubernetes.io/controller-uid"

# Seconds each Job may run, and how long the runner waits on the cluster around it.
JOB_SECONDS = {
    "discovery": 1800,
    "prepare": 1800,
    "engine-check": 600,
    "state": 600,
    "pod-evidence": 1200,
    "fabric-probe": 120,
    "transfer-measure": 900,
    "fabric-server": 180,
    "fabric-client": 180,
    "sidecar-verify": 300,
    "finalize-fleet": 600,
    "profile": 7200,
    "calibrate": 3600,
    "preflight": 1800,
    "router-check": 600,
    "key-check": 300,
    "model-fetch": 21600,
}
GRACE_SECONDS = 120
POLL_SECONDS = 2.0
START_SECONDS = 1800
ROUTER_SECONDS = 600
# How long a router-check Job waits for one router of the pair to control the fleet, within
# the Job's own limit. A router that claims a fresh Lease waits one lease duration to serve.
CONTROL_SECONDS = 180
# How long a fleet request's action may take at the router. It runs within its router-check
# Job's time limit, once the Job has waited for the router that controls the fleet.
FLEET_REQUEST_SECONDS = 360
# A router pod may wait this long for a node, as when a cluster autoscaler adds one.
ROUTER_UNSCHEDULABLE_SECONDS = 300
# The Progressing reason of a Deployment whose rollout passed its progress deadline.
STUCK = "ProgressDeadlineExceeded"
# How long a Job being deleted may take to go before its name is free again.
GONE_SECONDS = 120
# Reads of a finished Job's log, and the longest wait between reads the API refused.
LOG_TRIES = 5
BACKOFF_SECONDS = 30.0
PUBLISH_SECONDS = 900
# A gate's log is read whole. The kubelet rotates a container log at 10 MiB by default.
LOG_BYTES = kubernetes_api.LOG_MAX_BYTES
# A write whose outcome is unknown is read back, and made again at most this many times.
WRITE_TRIES = 3

# A container that waits for one of these never starts by itself.
# The list omits CreateContainerError, because the runtime also gives it for passing causes.
NEVER_STARTS = ("CreateContainerConfigError", "InvalidImageName")
# An engine pod that waits for its image this way runs no other image.
IMAGE_FAILURES = ("ErrImagePull", "ImagePullBackOff")
# The reasons the kubelet gives a pod it ends for its node's sake: an eviction for node pressure,
# a node shutdown, and the preemption of a critical pod. The pod could run on that node later.
DISRUPTIONS = ("Evicted", "Terminated", "Shutdown", "NodeShutdown", "Preempting")

_COMPLETION_PROMPT = "Return one sentence about narwhals."
_FABRIC_TEST = re.compile(r"NARWHAL_(FABRIC_TEST_PORT|(NODE_[1-9][0-9]*_)?RDMA_.*)")
# The SSH target's router pair, monitoring and `make observe` inputs. The chart and the
# controller set these on a cluster, so a shared `.env` that holds them leaves them out.
SSH_ONLY = (
    "NARWHAL_STANDBY_ROUTER_SSH",
    "NARWHAL_STANDBY_ROUTER_URL",
    "NARWHAL_LOAD_BALANCER_SSH",
    "NARWHAL_LOAD_BALANCER_URL",
    "NARWHAL_WITNESS_SSH",
    "NARWHAL_WITNESS_URL",
    "NARWHAL_HAPROXY_IMAGE",
    "NARWHAL_FLEET_NAME",
    "NARWHAL_ALERTMANAGER_URL",
    "NARWHAL_GRAFANA_BIND_ADDRESS",
    "NARWHAL_PROMETHEUS_LISTEN_ADDRESS",
    "NARWHAL_TARGETS_URL",
)
_NOT_INPUTS = re.compile(
    r"NARWHAL_(HOSTS|FLEET|LAUNCH_CONFIG|STAGE_.*_TIMEOUT_SECONDS|STAGE_TIMEOUT_SECONDS"
    r"|STAGE_CLEANUP_GRACE_SECONDS|STAGE_KILL_GRACE_SECONDS|TRIAL_.*)"
)
_ROUTER_INPUTS = ("NARWHAL_ROUTER_URL",)

# The key check. Its Job reports the HMAC of the engine API key under the fleet's salt. The
# run directory keeps the salt and the last HMAC in CREDENTIAL_FILE.
KEY_CHECK = "key-check"
CREDENTIAL_FILE = "credential.json"
HEX64 = re.compile(r"[0-9a-f]{64}")
# The key check reports the HMAC of each credential its Job holds: the engine API key and the
# routers' control token. Each HMAC goes in its own field. It also reports whether the engine API
# key holds fewer than 32 random bytes, by the rule `plan` applies on SSH hosts, never the key.
ENGINE_KEY_WEAK = "engine_key_weak"
_KEY_HMAC = f"""import hashlib, hmac, json, os
from narwhal.serving.control_token import token_problem
salt = bytes.fromhex(open('/tmp/narwhal-in/salt').read().strip())
names = {{"hmac_sha256": {API_KEY_ENV!r}, "control_hmac_sha256": {ROUTER_TOKEN_ENV!r}}}
digests = {{
    field: hmac.new(salt, os.environ[name].encode(), hashlib.sha256).hexdigest()
    for field, name in names.items()
    if name in os.environ
}}
if {API_KEY_ENV!r} in os.environ:
    digests[{ENGINE_KEY_WEAK!r}] = token_problem(os.environ[{API_KEY_ENV!r}]) is not None
with open('/tmp/narwhal-key.json', 'w') as out:
    json.dump(digests, out)
"""
# The input fact of each credential the key check reports an HMAC of, by the HMAC's field.
KEYED_FACTS = {"hmac_sha256": "credential", "control_hmac_sha256": "control_credential"}
# The field of `CREDENTIAL_FILE` that keeps each HMAC.
_RECORDED = {"hmac_sha256": "hmac", "control_hmac_sha256": "control_hmac"}

# The digest of a gate Job's spec and inputs, which adoption matches exactly.
SPEC_ANNOTATION = fleet_resource.qualified("spec-sha256")

# The time functions the deployment waits with.
_sleep: Callable[[float], None] = time.sleep
_clock: Callable[[], float] = time.monotonic
# The time of day a marker records, to compare with the run record's own times.
_wall: Callable[[], float] = time.time


# A failed request to the cluster: the API's own errors, or a kubectl that failed.
ClusterError = KubernetesError

_T = TypeVar("_T")


class GateFailed(remote.StepFailed):
    """A gate Job failed. Exit status 1 is its check's rejection, as on an SSH host."""


class GateOutputError(ValueError):
    """A gate Job's log holds no complete set of returned files."""


class JobReplaced(ValueError):
    """A Job under a gate's name is not the one its attempt created.

    Another client deleted that Job and made this one, so its log is no evidence of the gate.
    """


class KeyRefused(InputError):
    """The Secret that spec.engines.apiKeySecret names holds an engine API key too weak to use.

    The key check finds it before any engine starts. The message names the Secret, never the key.
    """


class NodeLost(Interrupted):
    """Work pinned to a node that is not Ready, which cannot run or report there.

    The attempt is recorded interrupted, so the fleet retries instead of stalling. A pass after
    the node returns runs the work again.
    """


# What a failed `discover` adds once it stopped the engines.
ENGINES_STOPPED = "engines stopped for discovery; the fleet is not serving"
ENGINES_STOPPED_FILE = "engines-stopped.json"
# In the run directory: the `access` attempt whose node inventory `discover` found stale,
# because a node of it is gone from the cluster. It joins the `cluster` input. The next pass
# therefore runs `access` again and takes the nodes the cluster holds now.
STALE_INVENTORY_FILE = "stale-inventory.json"
# The topology discover derived, under its attempt's config directory. It holds each variable
# the fleet leaves to discover, such as an engine's node, GPU IDs, ports, interface and RDMA
# port.
TOPOLOGY_ENV = "topology.env"
# The checkpoint tree the first discover pinned for a fleet that sets no treeSha256, in the
# run directory. Its topology gives the source of the pinned value.
TREE_PIN_FILE = "model-tree.json"
PINNED_TREE = "the tree the first discover found on every engine node"


def engines_stopped_at(directory: Path) -> float | None:
    """Return when a `discover` attempt last stopped the fleet's engines, or None.

    The time is in seconds since the epoch, as the run record counts them.
    """
    found = []
    for marker in (directory / "stages" / "discover").glob(f"attempt-*/{ENGINES_STOPPED_FILE}"):
        try:
            wall = _json(marker).get("wall")
            # A marker without a recorded time of day takes its file's time.
            found.append(float(wall) if wall is not None else marker.stat().st_mtime)
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return max(found, default=None)


def stale_inventory(directory: Path) -> dict[str, Any] | None:
    """Return what `discover` last recorded of a stale node inventory, or None.

    It holds the `access` attempt that took the inventory and the nodes gone since.
    """
    try:
        found = _json(directory / STALE_INVENTORY_FILE)
    except (OSError, ValueError):
        return None
    return found if isinstance(found, dict) else None


class EnginesStopped(remote.StepFailed):
    """`discover` failed after it stopped the fleet's engines.

    They stay stopped until a pass gets past `discover`. The exception keeps the failure's host
    and exit status, so a rejected check is still a failed gate.
    """

    def __init__(self, error: BaseException) -> None:
        if isinstance(error, remote.StepFailed):
            self.host, self.context = error.host, dict(error.context)
        else:
            self.host, self.context = "cluster", {"host": "cluster", "exit_status": 4}
        RuntimeError.__init__(self, f"{error}; {ENGINES_STOPPED}")


# How often discovery starts its Jobs, while each failure passes by itself.
DISCOVERY_TRIES = 3
# Each TCP port the interface probe finds listening on its node's host network, in hex, as
# /proc/net/tcp and tcp6 show it. A line that ends the list follows.
LISTENING = "narwhal-port-in-use"
LISTENING_DONE = "narwhal-ports-read"
LISTENING_SCRIPT = (
    "cat /proc/net/tcp /proc/net/tcp6 2>/dev/null | while read -r _ local _ state _; do\n"
    f'  if [ "$state" = 0A ]; then echo "{LISTENING} ${{local##*:}}"; fi\n'
    "done\n"
    f"echo {LISTENING_DONE}\n"
)


# The tools the interface probe runs in the narwhal-host image, and the package of each.
PROBE_TOOLS = (("ip", "iproute2"), ("tr", "coreutils"), ("cat", "coreutils"))


def interface_script(image: str, hca_ports: Sequence[str] = ()) -> str:
    """Return the interface probe's script.

    It runs `topology.NODE_PROBE`, then prints the node's default routes, its HCA ports with their
    transmit counters, a `narwhal-hca <hca>:<port> <reading>` line for each of `hca_ports`, and
    the ports in use. The reading is the counter, `HCA_COUNTERS_MISSING` for a port without the
    counter file, or the reason `cat` could not read it. The probe runs on the node's host
    network, as the engine pods do, because a pod in its own network namespace lists the HCAs
    without their counters.
    """
    checks = ""
    for tool, package in PROBE_TOOLS:
        missing = shlex.quote(
            f"{HOST_CAUSE}the narwhal-host image {image or '(unset)'} has no {tool}; build it "
            f"with the {package} package"
        )
        checks += f"command -v {tool} > /dev/null 2>&1 || {{ echo {missing} >&2; exit 1; }}\n"
    counters = ""
    for entry in hca_ports:
        device, _, port = entry.partition(":")
        folder = f"/sys/class/infiniband/{device}/ports/{port or 1}"
        path = shlex.quote(f"{folder}/counters/port_xmit_data")
        name = shlex.quote(entry)
        counters += (
            f"if [ -d {shlex.quote(folder)} ] && [ ! -e {path} ]; then "
            f"reading={HCA_COUNTERS_MISSING}\n"
            f"elif reading=$(cat {path} 2>&1); then :; fi\n"
            f"printf 'narwhal-hca %s %s\\n' {name} \"$(printf '%s' \"$reading\" | tr -d '\\n')\"\n"
        )
    return checks + topology.NODE_PROBE + counters + LISTENING_SCRIPT


def hca_readings(output: str) -> dict[str, str | None]:
    """Return each HCA port the interface probe read.

    The value is None for a counter that read as a number, otherwise what the probe printed.
    """
    found: dict[str, str | None] = {}
    for line in output.splitlines():
        if not line.startswith("narwhal-hca "):
            continue
        _, port, reading = [*line.split(" ", 2), "", ""][:3]
        reading = reading.strip()
        found[port] = None if reading.isdigit() else reading or "the counter read as empty"
    return found


def transient(error: GateFailed) -> bool:
    """Return whether a gate Job failed for a cause that passes by itself.

    Either it did not finish in time, as when its image did not pull, or it was deleted under it.
    """
    status = getattr(error, "context", {}).get("exit_status")
    return status == 124 or "the Job is gone before it finished" in str(error)


def stage_seconds(env: Mapping[str, str], stage: str) -> float | None:
    """Return the fleet's time limit for `stage` from spec.timeouts, or None when it sets none."""
    for name in (
        "NARWHAL_STAGE_" + re.sub(r"[^A-Z0-9]", "_", stage.upper()) + "_TIMEOUT_SECONDS",
        fleet_resource.TIMEOUT_ENV,
    ):
        value = env.get(name, "")
        if value.isdecimal():
            return float(value)
    return None


@dataclass(frozen=True)
class _Limit:
    """The spec.timeouts limit of the stage attempt a thread runs, and when it ends."""

    where: str
    seconds: float
    deadline: float
    evidence: Path


TIMEOUT_RECOVERY = (
    "raise the stage's limit in spec.timeouts, or fix what held it, then set the fleet's "
    "requested-at annotation"
)


# What the runner may do in the fleet's namespace and in the cluster. Each entry is a verb a
# `Cluster` call below sends, as a Role's rules name it. The narwhal chart grants the controller
# these.
RULES: tuple[dict[str, Any], ...] = (
    {"apiGroups": [fleet_resource.GROUP], "resources": [FLEET.plural], "verbs": ["get"]},
    {"apiGroups": ["batch"], "resources": ["jobs"], "verbs": ["get", "list", "create", "delete"]},
    {"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list", "patch", "delete"]},
    {"apiGroups": [""], "resources": ["pods/log"], "verbs": ["get"]},
    {
        "apiGroups": [""],
        "resources": ["configmaps", "services"],
        "verbs": ["get", "list", "create", "patch", "delete"],
    },
    {
        "apiGroups": ["apps"],
        "resources": ["statefulsets", "deployments"],
        "verbs": ["get", "list", "create", "patch", "delete"],
    },
    # router-start reads the holder of the routers' Lease, and never writes it.
    {
        "apiGroups": ["coordination.k8s.io"],
        "resources": ["leases"],
        "resourceNames": [kubernetes_objects.ROUTER_LEASE],
        "verbs": ["get"],
    },
)
CLUSTER_RULES: tuple[dict[str, Any], ...] = (
    {"apiGroups": [""], "resources": ["nodes"], "verbs": ["get"]},
)
# The RBAC verbs each `Cluster` method needs. A server-side apply that makes an object needs
# `create` as well as `patch`.
VERBS = {
    "get": ("get",),
    "list": ("list",),
    "create": ("create",),
    "apply": ("create", "patch"),
    "patch": ("patch",),
    "delete": ("delete",),
    "log": ("get",),
}


# The cluster.


class Cluster(Protocol):
    """The API verbs the actions use, on plain dictionaries, in the fleet's namespace.

    `get` returns None for an object that does not exist, and `delete` returns False. A write
    raises `Conflict` for a name that exists and `OutcomeUnknown` when it may have taken effect.
    The caller reads the object again before it decides.
    """

    namespace: str

    def get(self, kind: Kind, name: str) -> dict[str, Any] | None: ...

    def list(self, kind: Kind, labels: Mapping[str, str] | None = None) -> list[dict[str, Any]]: ...

    def create(self, kind: Kind, obj: Mapping[str, Any]) -> dict[str, Any]: ...

    def apply(self, kind: Kind, obj: Mapping[str, Any]) -> dict[str, Any]: ...

    def patch(
        self, kind: Kind, name: str, operations: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]: ...

    def delete(self, kind: Kind, name: str, *, uid: str | None = None) -> bool: ...

    def log(self, pod: str, container: str) -> bytes: ...


def _typed(kind: Kind, items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """List items with their apiVersion and kind, which the API leaves off them."""
    return [{"apiVersion": kind.api_version, "kind": kind.kind, **dict(item)} for item in items]


class ApiCluster:
    """A `Cluster` over the API client, as the fleet controller reaches its own namespace.

    Applies take every field they set, as `kubernetes_objects.MANAGER`, and every delete
    propagates in the background.
    """

    def __init__(self, client: ApiClient) -> None:
        self.client = client
        self.namespace = client.namespace

    def get(self, kind: Kind, name: str) -> dict[str, Any] | None:
        return self.client.get(kind, name)

    def list(self, kind: Kind, labels: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
        return _typed(kind, self.client.list(kind, labels=labels).items)

    def create(self, kind: Kind, obj: Mapping[str, Any]) -> dict[str, Any]:
        return self.client.create(kind, obj)

    def apply(self, kind: Kind, obj: Mapping[str, Any]) -> dict[str, Any]:
        return self.client.apply(kind, obj, force=True)

    def patch(
        self, kind: Kind, name: str, operations: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        return self.client.patch(kind, name, operations)

    def delete(self, kind: Kind, name: str, *, uid: str | None = None) -> bool:
        return self.client.delete(kind, name, propagation=kubernetes_objects.BACKGROUND, uid=uid)

    def log(self, pod: str, container: str) -> bytes:
        return self.client.log(pod, container=container, limit_bytes=LOG_BYTES)


class Answered:
    """A `Cluster` that calls `answered()` after each request the API server answers.

    The fleet controller counts each answer as progress of the pass that sent the request.
    """

    def __init__(self, cluster: Cluster, answered: Callable[[], None]) -> None:
        self.cluster = cluster
        self.answered = answered
        self.namespace = cluster.namespace

    def _call(self, call: Callable[[], _T]) -> _T:
        try:
            found = call()
        except KubernetesError as error:
            # A refusal is an answer. An outage, or a write whose reply was lost, is none.
            if error.code and not isinstance(error, Unavailable | OutcomeUnknown):
                self.answered()
            raise
        self.answered()
        return found

    def get(self, kind: Kind, name: str) -> dict[str, Any] | None:
        return self._call(lambda: self.cluster.get(kind, name))

    def list(self, kind: Kind, labels: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
        return self._call(lambda: self.cluster.list(kind, labels))

    def create(self, kind: Kind, obj: Mapping[str, Any]) -> dict[str, Any]:
        return self._call(lambda: self.cluster.create(kind, obj))

    def apply(self, kind: Kind, obj: Mapping[str, Any]) -> dict[str, Any]:
        return self._call(lambda: self.cluster.apply(kind, obj))

    def patch(
        self, kind: Kind, name: str, operations: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        return self._call(lambda: self.cluster.patch(kind, name, operations))

    def delete(self, kind: Kind, name: str, *, uid: str | None = None) -> bool:
        return self._call(lambda: self.cluster.delete(kind, name, uid=uid))

    def log(self, pod: str, container: str) -> bytes:
        return self._call(lambda: self.cluster.log(pod, container))


def in_cluster(env: Mapping[str, str], logs: Path) -> Cluster:
    """Return the cluster as the pod this runs in reaches it, through its ServiceAccount."""
    del env, logs
    connection = kubernetes_api.in_cluster()
    return ApiCluster(ApiClient(connection, field_manager=kubernetes_objects.MANAGER))


class KubectlCluster:
    """A `Cluster` through `kubectl` on a workstation, each call logged under `logs`."""

    def __init__(self, env: Mapping[str, str], logs: Path) -> None:
        self.namespace = env.get(NAMESPACE, "")
        self.context = env.get(CONTEXT, "")
        self.kubectl_path = env.get(KUBECTL) or "kubectl"
        self.log_dir = logs
        self._count = 0

    def _run(self, argv: list[str], data: str | None, timeout: float, *, write: bool) -> str:
        self.log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._count += 1
        log = self.log_dir / f"{self._count:03d}-kubectl-{argv[1]}.log"
        try:
            # kubectl reads standard input only for a write. It never reads the runner's.
            result = subprocess.run(
                argv,
                input=data,
                stdin=None if data is not None else subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            write_private(log, f"$ {shlex.join(argv)}\ntimed out after {timeout:g}s\n".encode())
            raise _kubectl_error(argv, 124, "timed out", log, write=write) from None
        # Logs keep the command and its standard error. Standard output is the caller's.
        write_private(
            log, f"$ {shlex.join(argv)}\nexit {result.returncode}\n{result.stderr}".encode()
        )
        if result.returncode:
            raise _kubectl_error(
                argv, result.returncode, result.stderr or result.stdout, log, write=write
            )
        return result.stdout

    def kubectl(
        self, *args: str, data: str | None = None, timeout: float = 120, write: bool = False
    ) -> str:
        context = ["--context", self.context] if self.context else []
        argv = [self.kubectl_path, *args[:1], *context, "--namespace", self.namespace, *args[1:]]
        return self._run(argv, data, timeout, write=write)

    @staticmethod
    def _resource(kind: Kind) -> str:
        return f"{kind.plural}.{kind.group}" if kind.group else kind.plural

    def get(self, kind: Kind, name: str) -> dict[str, Any] | None:
        output = self.kubectl(
            "get", self._resource(kind), name, "--ignore-not-found", "--output", "json"
        )
        return json.loads(output) if output.strip() else None

    def list(self, kind: Kind, labels: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
        selector = ",".join(f"{name}={value}" for name, value in sorted((labels or {}).items()))
        args = ["get", self._resource(kind), "--output", "json"]
        if selector:
            args += ["--selector", selector]
        return _typed(kind, json.loads(self.kubectl(*args))["items"])

    def create(self, kind: Kind, obj: Mapping[str, Any]) -> dict[str, Any]:
        output = self.kubectl(
            "create", "--filename", "-", "--output", "json", data=json.dumps(obj), write=True
        )
        return dict(json.loads(output))

    def apply(self, kind: Kind, obj: Mapping[str, Any]) -> dict[str, Any]:
        output = self.kubectl(
            "apply",
            "--server-side",
            "--force-conflicts",
            f"--field-manager={kubernetes_objects.MANAGER}",
            "--filename",
            "-",
            "--output",
            "json",
            data=json.dumps(obj),
            write=True,
        )
        return dict(json.loads(output))

    def patch(
        self, kind: Kind, name: str, operations: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        output = self.kubectl(
            "patch",
            self._resource(kind),
            name,
            "--type",
            "json",
            "--patch",
            json.dumps(list(operations)),
            "--output",
            "json",
            write=True,
        )
        return dict(json.loads(output))

    def delete(self, kind: Kind, name: str, *, uid: str | None = None) -> bool:
        if uid is not None:
            # kubectl names no precondition, so the delete goes to the object's own path with
            # DeleteOptions that hold the uid.
            options = {
                "apiVersion": "v1",
                "kind": "DeleteOptions",
                "propagationPolicy": "Background",
                "preconditions": {"uid": uid},
            }
            try:
                self.kubectl(
                    "delete",
                    "--raw",
                    f"{kind.path(self.namespace)}/{name}",
                    "-f",
                    "-",
                    data=json.dumps(options),
                    write=True,
                )
            except NotFound:
                return False
            return True
        output = self.kubectl(
            "delete",
            self._resource(kind),
            name,
            "--ignore-not-found",
            "--wait=false",
            "--cascade=background",
            write=True,
        )
        return bool(output.strip())

    def log(self, pod: str, container: str) -> bytes:
        output = self.kubectl(
            "logs", f"pod/{pod}", "--container", container, f"--limit-bytes={LOG_BYTES + 1}"
        )
        data = output.encode()
        if len(data) > LOG_BYTES:
            raise LogTooLarge(0, "LogTooLarge", f"pod {pod} logged more than {LOG_BYTES} bytes")
        return data


def _kubectl_error(
    argv: Sequence[str], status: int, cause: str, log: Path, *, write: bool
) -> KubernetesError:
    """Return the API error a failed kubectl reports, by the reason it prints."""
    detail = cause.strip().splitlines()[-1] if cause.strip() else "no output"
    message = f"{shlex.join(argv[:3])} exited {status}: {detail}; inspect {log}"
    if "(AlreadyExists)" in cause or "(Conflict)" in cause:
        return Conflict(409, "Conflict", message)
    if "(NotFound)" in cause:
        return NotFound(404, "NotFound", message)
    lost = status == 124 or any(
        text in cause for text in ("Unable to connect", "i/o timeout", "connection refused")
    )
    if lost:
        if write:
            return OutcomeUnknown(0, "OutcomeUnknown", f"{message}; read the object again")
        return Unavailable(0, "Unavailable", message)
    return KubernetesError(status, "KubectlFailed", message)


# The kinds of the objects the fleet owns, by name.
KINDS = {kind.kind: kind for kind in (CONFIG_MAP, SERVICE, STATEFUL_SET, DEPLOYMENT, JOB, POD)}
# What `stop` deletes, and the order of the components it deletes.
STOP_KINDS = (DEPLOYMENT, STATEFUL_SET, JOB, SERVICE, CONFIG_MAP)
STOP_ORDER = (
    ROUTER_COMPONENT,
    kubernetes_objects.HAPROXY,
    kubernetes_objects.ENGINE,
    kubernetes_objects.GATE,
)

# The stages whose objects `stop` deletes. Stopping marks them invalidated in the run record.
# The next run therefore applies the engines and starts the engines, sidecars and routers
# again, and nothing reads a stopped fleet's routers as running.
STOP_INVALIDATES = ("install", "engine-start", "sidecar-start", "router-start")


def kind_of(document: Mapping[str, Any]) -> Kind:
    """Return the kind of an object `kubernetes_objects` built."""
    found = KINDS.get(str(document.get("kind")))
    if found is None or document.get("apiVersion") != found.api_version:
        raise ValueError(f"{document.get('apiVersion')} {document.get('kind')} is no fleet object")
    return found


# Gate Jobs.


@dataclass(frozen=True)
class Gate:
    """One gate Job: its kind and command, where it runs, and the files it receives."""

    kind: str
    label: str
    command: Sequence[str]
    node: str | None = None
    files: Mapping[str, bytes] = field(default_factory=dict)
    env: Mapping[str, str] = field(default_factory=dict)
    resources: Mapping[str, str] = field(default_factory=dict)
    image: str | None = None
    runtime_class: str | None = None
    host_network: bool = False
    model_volume: Mapping[str, Any] | None = None
    service_account: bool = False
    # A gate whose command prints only plain output, such as a fabric probe, returns its log.
    plain: bool = False
    # The directories of the state volume the gate mounts, by path, and whether it writes each.
    state: Mapping[str, bool] = field(default_factory=dict)
    # A fabric sample over TCP, which holds no RDMA device.
    tcp: bool = False
    # The model Job writes its model volume.
    model_writes: bool = False


@dataclass(frozen=True)
class GateResult:
    name: str
    log: Path
    output: str
    files: Mapping[str, bytes]
    pod: Mapping[str, Any]


# How many of its last lines a gate's unreadable output is reported with.
TAIL_LINES = 5


def output_tail(output: str) -> str:
    """Return a gate log's last lines of the command's own output, without the files it returns."""
    protocol = (kubernetes_gate.FILE, kubernetes_gate.FILE_GZ, kubernetes_gate.MANIFEST)
    lines = [line for line in output.splitlines() if line.strip() and not line.startswith(protocol)]
    return " | ".join(lines[-TAIL_LINES:]) or "the Job printed nothing else"


def gate_json(result: GateResult, data: bytes | str, what: str, where: str = "cluster") -> Any:
    """Return `data`, the JSON a gate returned as `what`, or raise a failure.

    The failure names the gate's last output lines, which say why the gate wrote no JSON.
    """
    try:
        return json.loads(data)
    except ValueError as error:
        raise GateFailed(
            where,
            f"Job {result.name}",
            4,
            f"its {what} is no JSON ({error}); the Job's last lines: {output_tail(result.output)}",
            result.log,
        ) from None


def gate_files(output: str) -> dict[str, bytes]:
    """Return the files a gate's log returns, checked against its last manifest line."""
    manifests = [line for line in output.splitlines() if line.startswith(kubernetes_gate.MANIFEST)]
    if not manifests:
        raise GateOutputError(
            "the Job's log holds no manifest of its files; the log may have been truncated; "
            f"its last lines: {output_tail(output)}"
        )
    try:
        manifest = json.loads(manifests[-1][len(kubernetes_gate.MANIFEST) :])
    except ValueError as error:
        raise GateOutputError(
            f"the Job's manifest of its files is no JSON ({error}); the log may have been "
            f"truncated; its last lines: {output_tail(output)}"
        ) from None
    files = remote.files(output)
    if set(files) != set(manifest):
        missing = sorted(set(manifest) - set(files))
        raise GateOutputError(
            f"the Job's log returns other files than its manifest names: missing {missing}"
        )
    for name, data in files.items():
        entry = manifest[name]
        if len(data) != entry["size"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise GateOutputError(f"the Job's log returns {name} other than its manifest records")
    return files


def _gate_command(*, inputs: bool, returns: Mapping[str, str], command: Sequence[str]) -> list[str]:
    """Return a Narwhal image's command around `command`: unpack the inputs, return the files."""
    argv = ["python", "-m", "narwhal.deployment.kubernetes_gate", "run"]
    if inputs:
        argv += ["--inputs", f"{INPUT}/{kubernetes_gate.INPUTS}", "--into", "/tmp/narwhal-in"]
    for name, path in returns.items():
        argv += ["--return", f"{name}={path}"]
    return [*argv, "--", *command]


# Every gate Job keeps its output on the state volume, in the directory this variable names.
# It also prints the output for the runner: the log, the exit status, and the files it
# returns.
KEEP_ENV = kubernetes_gate.KEEP_ENV
_KEEP = f"""[ -d "${KEEP_ENV}" ] || exit 4
{{ "$@"; echo "$?" > "${KEEP_ENV}/status"; }} 2>&1 | tee "${KEEP_ENV}/output.log"
exit "$(cat "${KEEP_ENV}/status")"
"""


def _on_state(path: str) -> str:
    """Return a path in the containers' view of the state volume, as the volume's own path."""
    if not path.startswith(f"{STATE}/"):
        raise ValueError(f"{path} is not on the state volume")
    return path.removeprefix(f"{STATE}/")


def _shell(script: str) -> list[str]:
    return ["sh", "-c", "set -eu\n" + script]


# The lines a gate's log names its failure with: each Narwhal command's, such as
# `narwhal-gate: `, `narwhal-host: ` or `narwhal-profile: `, and the job wrapper's own last
# line, which says only that the command exited.
CAUSE = re.compile(r"narwhal(?:-[a-z]+)*: (.+)")
EXITED = re.compile(r"\S+ exited with status [0-9]+")
# A check's report line for a gate that failed, as `narwhal-check` prints it.
REPORT_FAIL = "  FAIL  "
# The last line of a Python traceback: the exception that ended the command.
RAISED = re.compile(r"(?:[A-Za-z_][\w.]*\.)?[A-Z]\w*(?:Error|Exception): .+")
# An error a shell tool printed, such as `cp: cannot stat ...`. The gates' own protocol
# lines, such as `narwhal-file-gz <name> <data>`, never name one.
TOOL_ERROR = re.compile(
    r".*\b(?:cannot|can't|error|failed|denied|not found|no such|refused|invalid|missing|"
    r"unable|fatal|timed out)\b.*",
    re.IGNORECASE,
)
PROTOCOL = re.compile(r"narwhal(?:-[a-z]+)* .*|narwhal(?:-[a-z]+)*")
# A credential a tool may echo: `NAME=value` of a secret-like name.
ASSIGNED_SECRET = re.compile(r"(?i)\b(\w*(?:KEY|TOKEN|PASSWORD|SECRET|CREDENTIAL)\w*=)\S+")
# The most of a tool's line a failure message carries.
TOOL_LINE_CHARS = 300


def failure_cause(output: str) -> str | None:
    """Return the failure a gate's log names, or None.

    It takes the first of these that exists: the last cause line other than the wrapper's exit
    status, the check report's failed lines, the exception a traceback ends with, the last error
    line a tool printed together with the wrapper's line, or the wrapper's line. A tool's line is
    bounded and any credential it shows is redacted.
    """
    lines = output.splitlines()
    causes = [found[1] for line in lines if (found := CAUSE.fullmatch(line))]
    named = [cause for cause in causes if not EXITED.fullmatch(cause)]
    if named:
        return named[-1]
    failed = [line[len(REPORT_FAIL) :].strip() for line in lines if line.startswith(REPORT_FAIL)]
    if failed:
        return "; ".join(failed)
    raised = [line for line in lines if RAISED.fullmatch(line)]
    if raised:
        return raised[-1]
    wrapper = causes[-1] if causes else None
    printed = [
        line.strip()
        for line in lines
        if not PROTOCOL.fullmatch(line) and TOOL_ERROR.fullmatch(line.strip())
    ]
    if wrapper is None or not printed:
        return wrapper
    return f"{_tool_line(printed[-1])} ({wrapper})"


def _tool_line(line: str) -> str:
    """Return a tool's error line as a failure message may carry it.

    The line is printable, has credentials redacted and is at most `TOOL_LINE_CHARS` long.
    """
    text = "".join(ch if ch.isprintable() else "?" for ch in line)
    text = ASSIGNED_SECRET.sub(r"\1[REDACTED]", redact_secrets(text))
    if len(text) > TOOL_LINE_CHARS:
        text = text[: TOOL_LINE_CHARS - 3] + "..."
    return text


def _conditions(obj: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {c.get("type"): c for c in (obj.get("status") or {}).get("conditions") or []}


def disrupted(pod: Mapping[str, Any]) -> str | None:
    """Return why the cluster ended the pod for its own reasons, or None.

    Kubernetes gives the DisruptionTarget condition to a pod it evicts, preempts or ends for a
    node shutdown. A failed pod with one of DISRUPTIONS as its reason counts too.
    """
    status = pod.get("status") or {}
    condition = _conditions(pod).get("DisruptionTarget") or {}
    if condition.get("status") == "True":
        reason, message = condition.get("reason"), condition.get("message")
    elif status.get("phase") == "Failed" and status.get("reason") in DISRUPTIONS:
        reason, message = status["reason"], status.get("message")
    else:
        return None
    node = (pod.get("spec") or {}).get("nodeName") or "its node"
    name = (pod.get("metadata") or {}).get("name")
    return f"the cluster ended pod {name} on {node}: {reason}: {message or 'no message'}"


def _other_pod(uid: str, pod: Mapping[str, Any]) -> bool:
    return (pod.get("metadata") or {}).get("uid") != uid


def never_runs(pod: Mapping[str, Any], *, scheduled: bool) -> str | None:
    """Return why a pod will never run by itself, or None.

    The causes are a container whose configuration the kubelet cannot build and a pod the kubelet
    refused at admission, such as `OutOfnvidia.com/gpu` on a node a Job is pinned to. With
    `scheduled`, a pod no node can schedule is a cause too. A pod the cluster ended for its own
    reasons, as `disrupted` says, is no cause: another pod takes its place.
    """
    status = pod.get("status") or {}
    if status.get("phase") == "Failed" and status.get("reason") and not disrupted(pod):
        node = (pod.get("spec") or {}).get("nodeName") or "its node"
        return f"the kubelet on {node} refused the pod: {status['reason']}: " + str(
            status.get("message") or "no message"
        )
    containers = [
        *(status.get("initContainerStatuses") or []),
        *(status.get("containerStatuses") or []),
    ]
    for container in containers:
        waiting = (container.get("state") or {}).get("waiting") or {}
        if waiting.get("reason") in NEVER_STARTS:
            return f"container {container.get('name')}: {waiting['reason']}: " + str(
                waiting.get("message") or "no message"
            )
    if scheduled and (cause := unschedulable(pod)):
        return cause
    return None


def refused_check(pod: Mapping[str, Any]) -> str | None:
    """Return why the engine pod's runtime check refused, or None while it has not.

    The check reads the pod's own GPUs, HCA and launch. A restart of the container does not
    change them, so the first failed run is final.
    """
    for container in (pod.get("status") or {}).get("initContainerStatuses") or []:
        if container.get("name") != RUNTIME_CHECK_CONTAINER:
            continue
        for when in ("state", "lastState"):
            ended = (container.get(when) or {}).get("terminated") or {}
            if ended.get("exitCode", 0) != 0:
                message = str(ended.get("message") or "").strip()
                return "the engine pod's runtime check refused: " + (
                    message.splitlines()[-1] if message else f"exit {ended['exitCode']}"
                )
    return None


def unschedulable(pod: Mapping[str, Any]) -> str | None:
    """Return why the scheduler finds no node for the pod, or None.

    A pod that waits for its PersistentVolumeClaims to bind is not unschedulable: the claim binds
    by itself.
    """
    placed = _conditions(pod).get("PodScheduled") or {}
    if placed.get("status") != "False" or placed.get("reason") != "Unschedulable":
        return None
    message = str(placed.get("message") or "Unschedulable")
    if "unbound" in message and "PersistentVolumeClaim" in message:
        return None
    return f"no node can schedule the pod: {message}"


# Discovery in the engine image, which holds the engine's Python but not Narwhal.

POD_PROBE = (
    inspect.getsource(conv_state_layers)
    + inspect.getsource(checkpoint_dtype)
    + inspect.getsource(gpu_inventory)
    + inspect.getsource(driver_identity)
    + r"""
import hashlib, json, os, re, subprocess, sys
from importlib.metadata import distributions
from pathlib import Path

inputs = json.load(sys.stdin)


def command(args):
    result = subprocess.run(args, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError("Inspection failed: " + args[0])
    return result.stdout


model_path = Path(inputs["model_dir"]) / "config.json"
model_bytes = model_path.read_bytes()
model = json.loads(model_bytes)
tokenizer_path = Path(inputs["model_dir"]) / "tokenizer_config.json"
tokenizer = json.loads(tokenizer_path.read_text()) if tokenizer_path.is_file() else {}


def has_custom_code(value):
    if isinstance(value, dict):
        return bool(value.get("auto_map")) or any(has_custom_code(item) for item in value.values())
    if isinstance(value, list):
        return any(has_custom_code(item) for item in value)
    return False


wanted = re.compile(inputs["packages"])
packages = {
    d.metadata["Name"].lower(): d.version
    for d in distributions()
    if wanted.fullmatch(d.metadata["Name"].lower())
}
runtime, gpus, common_devices = gpu_inventory(command)
allowed = tuple(inputs["environment_prefixes"])
environment = {}
# The Job's own variables are the image's, apart from the ones the runner set.
for name, value in sorted(os.environ.items()):
    if name in inputs["job_environment"] or name in inputs["managed_environment"]:
        continue
    if name.startswith(allowed) or name in ("LD_LIBRARY_PATH", "PYTHONPATH"):
        if not any(
            word in name
            for word in ("PASSWORD", "TOKEN", "SECRET", "API_KEY", "SSH", "SKIP_COMPAT")
        ):
            environment[name] = value
text_model = model.get("text_config", model)
print(
    json.dumps(
        {
            "model_sha256": hashlib.sha256(model_bytes).hexdigest(),
            "requires_trust_remote_code": has_custom_code(model) or has_custom_code(tokenizer),
            "conv_state_layers": conv_state_layers(model),
            "multimodal": any(key in model for key in ("vision_config", "audio_config")),
            "model_dtype": checkpoint_dtype(model),
            "max_model_len": text_model.get("max_position_embeddings", 16384),
            "packages": packages,
            "runtime": runtime,
            "gpus": gpus,
            "common_devices": common_devices,
            "drivers": driver_identity(command),
            "image_environment": environment,
        }
    )
)
"""
)

# Copy an engine container's published attestation attempt out of a copy of its pod's
# directory, which `fetch` made from the attestation sidecar.
_PUBLISHED = """import shutil, sys
from pathlib import Path
from narwhal.deployment.attestation_contract.capture import published_attempt
shutil.copytree(published_attempt(Path(sys.argv[1])), sys.argv[2])
"""
# Copies an engine pod's evidence from its attestation sidecar once it holds what a gate reads.
_FETCH = "python -m narwhal.deployment.attestation_contract.cli fetch"
# Where a gate keeps that copy, laid out as the pod's own directory.
POD_COPY = "/tmp/narwhal-pod"


# Inputs.


def _node(role: str) -> int:
    return int(role.split("-")[1])


def engine_nodes(env: Mapping[str, str]) -> dict[str, str]:
    """Each engine role and the Kubernetes node its pod runs on, in role order."""
    found = {
        f"engine-{match[1]}": value
        for name, value in env.items()
        if (match := NODE_NAME.fullmatch(name))
    }
    return dict(sorted(found.items(), key=lambda item: _node(item[0])))


def node_loss_risks(nodes: Mapping[str, str]) -> list[str]:
    """Return, for each node whose loss leaves fewer than SERVING_ENGINES engines, what it leaves.

    The engines are the engine roles in `nodes`, counted on the other nodes.
    """
    held: dict[str, list[str]] = {}
    for role, node in nodes.items():
        held.setdefault(node, []).append(role)
    risks = []
    for node, roles in sorted(held.items()):
        left = len(nodes) - len(roles)
        if left < SERVING_ENGINES:
            engines = "engine" if left == 1 else "engines"
            risks.append(f"losing node {node} ({', '.join(roles)}) leaves {left} {engines}")
    return risks


def placement_roles(nodes: Mapping[str, str]) -> dict[str, str]:
    """Return the role discovery starts each engine role of `nodes` in."""
    grouped: dict[str, list[str]] = {}
    for role, node in nodes.items():
        grouped.setdefault(node, []).append(f"n{_node(role)}")
    started = discovery.start_roles(list(grouped.values()))
    return {f"engine-{iid[1:]}": role for iid, role in started.items()}


def role_loss_risks(nodes: Mapping[str, str], roles: Mapping[str, str] | None = None) -> list[str]:
    """Return, for each node that holds every engine starting in some role, what losing it leaves.

    The other nodes must keep SERVING_ENGINES engines. `roles` gives each engine role's role in
    the fleet file, or the one discovery would start it in.
    """
    started = dict(roles) if roles else placement_roles(nodes)
    held: dict[str, list[str]] = {}
    for role, node in nodes.items():
        held.setdefault(node, []).append(role)
    risks = []
    for node, engines in sorted(held.items()):
        if len(nodes) - len(engines) < SERVING_ENGINES:
            continue
        gone = [
            kind
            for kind in sorted(set(started.values()))
            if all(nodes.get(engine) == node for engine, role in started.items() if role == kind)
        ]
        if gone:
            risks.append(
                f"losing node {node} ({', '.join(engines)}) leaves no engine that starts as "
                f"{' or '.join(gone)}"
            )
    return risks


def node_loss_note(nodes: Mapping[str, str], roles: Mapping[str, str] | None = None) -> str:
    """Return how a node loss can stop the fleet with its engines on `nodes`, or "" when it cannot.

    `roles` gives the roles the fleet file starts the engines in, or None for the ones discovery
    would start them in.
    """
    notes = []
    if risks := node_loss_risks(nodes):
        notes.append(
            f"a node loss can stop serving: {'; '.join(risks)}, and the routers need "
            f"{SERVING_ENGINES}, one prefill and one decode. Keep at least {SERVING_ENGINES} "
            "engines off any one node"
        )
    if gaps := role_loss_risks(nodes, roles):
        notes.append(
            f"a node loss can leave a role empty: {'; '.join(gaps)}. The routers serve again "
            "once engine monitoring moves an engine into that role, which an engine backend "
            "with fixed roles cannot do"
        )
    return "; ".join(notes)


def _pointer(key: str) -> str:
    """`key` as one JSON Pointer reference token."""
    return key.replace("~", "~0").replace("/", "~1")


def recorded_topology(directory: Path) -> dict[str, str]:
    """Return the variables the last passed `discover` of the run directory derived, or none."""
    try:
        entry = run_record.read(directory)["stages"].get(key("discover", ""))
        if entry is None or entry["status"] != PASSED:
            return {}
        return read_environment(directory / entry["directory"] / "config" / TOPOLOGY_ENV)
    except (OSError, ValueError, KeyError):
        return {}


def recorded_engine_nodes(directory: Path) -> dict[str, str]:
    """Return each engine role and its node, as the last passed `discover` derived them, or none."""
    return engine_nodes(recorded_topology(directory))


@dataclass(frozen=True)
class EngineNodes:
    """Each engine role's node, and why each of those nodes that is not Ready is not.

    `roles` names each engine role's role in the fleet file, where fleet-limits has written it.
    The routers start each engine in that role and may move it later.
    """

    nodes: dict[str, str]
    lost: dict[str, str]
    roles: dict[str, str] = field(default_factory=dict)

    @classmethod
    def read(
        cls,
        get: Callable[[str], Mapping[str, Any] | None],
        env: Mapping[str, str],
        roles: Mapping[str, str] | None = None,
    ) -> EngineNodes:
        """Return the engine nodes of `env`, each read once with `get`."""
        nodes = engine_nodes(env)
        lost = {}
        for name in sorted(set(nodes.values())):
            if why := node_not_ready(get(name)):
                lost[name] = why
        return cls(nodes, lost, dict(roles or {}))

    def rows(self) -> list[dict[str, Any]]:
        """One entry per engine for the deployment status: its iid, node and readiness."""
        return [
            {"iid": f"n{_node(role)}", "node": node, "ready": node not in self.lost}
            for role, node in self.nodes.items()
        ]

    def condition(self) -> tuple[bool, str, str]:
        """Return the fleet's EngineNodesReady condition: its status, reason and message."""
        if not self.lost:
            message = "every engine node is Ready"
            if note := node_loss_note(self.nodes, self.roles or None):
                message += f"; {note}"
            return True, "NodesReady", message
        parts = []
        for name, why in self.lost.items():
            engines = ", ".join(
                f"{role} ({self.roles[role]})" if role in self.roles else role
                for role, node in self.nodes.items()
                if node == name
            )
            parts.append(f"node {name} {why}, with {engines}")
        left = sum(node not in self.lost for node in self.nodes.values())
        counts = f"{left} of {len(self.nodes)} engines are on Ready nodes"
        started = [
            (role, [engine for engine in self.nodes if self.roles.get(engine) == role])
            for role in sorted(set(self.roles.values()))
        ]
        if started:
            kept = ", ".join(
                f"{role} {sum(self.nodes[e] not in self.lost for e in engines)} of {len(engines)}"
                for role, engines in started
            )
            counts += f" (in the roles the fleet file starts them in: {kept})"
        return (
            False,
            "NodeNotReady",
            f"{'; '.join(parts)}. {counts}, and the routers serve while {SERVING_ENGINES} "
            "remain, one prefill and one decode. An engine pod stays on its node: Kubernetes "
            "makes no other while the node may still run it, and the engine serves again when "
            "its node returns",
        )


# The engines' KV transport, as NARWHAL_TRANSFER_TRANSPORT or NARWHAL_NODE_<n>_TRANSFER_TRANSPORT.
TRANSPORT = "TRANSFER_TRANSPORT"


def target_env(env: Mapping[str, str]) -> dict[str, str]:
    """Return the environment as the cluster's containers see it.

    The model is at /model, and the router URL is the first router pod's address unless the
    fleet sets it. `discover` derives the engines' transport where the fleet names none.
    """
    return {
        **env,
        "NARWHAL_MODEL_DIR": MODEL,
        "NARWHAL_RUN_DIR": env.get("NARWHAL_RUN_DIR") or STATE,
        "NARWHAL_ROUTER_URL": env.get("NARWHAL_ROUTER_URL") or ROUTER_URL,
    }


def _object(env: Mapping[str, str], name: str) -> dict[str, Any]:
    """Return a variable that holds one JSON object, as `spec_env` writes a fleet's blocks."""
    try:
        value = json.loads(env.get(name) or "{}")
    except ValueError:
        value = None
    if not isinstance(value, dict):
        raise ValueError(f"{name} must hold one JSON object")
    return value


def control_token_secret(env: Mapping[str, str]) -> dict[str, str]:
    """Return the Secret and key that hold the routers' control token.

    The routers and the gates that call their control routes read the token by this reference
    only. An environment that holds the token itself is refused.
    """
    if env.get(ROUTER_TOKEN_ENV):
        raise ValueError(
            f"{ROUTER_TOKEN_ENV} holds the router control token; the routers read it from the "
            f"Secret {CONTROL_TOKEN_SECRET_ENV} names, so unset it"
        )
    name, _, key = env.get(CONTROL_TOKEN_SECRET_ENV, "").partition("/")
    if not DNS_NAME.fullmatch(name) or len(name) > 253 or not FILE_KEY.fullmatch(key):
        raise ValueError(
            f"set {CONTROL_TOKEN_SECRET_ENV} to <secret name>/<key>, the Secret that holds the "
            "router control token: spec.controlTokenSecret"
        )
    if f"{name}/{key}" == env.get(API_KEY_SECRET_ENV):
        raise ValueError(fleet_resource.SHARED_SECRET)
    return {"name": name, "key": key}


def model_token_secret(env: Mapping[str, str]) -> dict[str, str] | None:
    """Return the Secret and key of the model fetch's token, or None for a source without one.

    Only the model Job reads the token, from the Secret: the runner never holds it.
    """
    value = env.get(MODEL_TOKEN_SECRET_ENV, "")
    if not value:
        return None
    name, _, key = value.partition("/")
    if not DNS_NAME.fullmatch(name) or len(name) > 253 or not FILE_KEY.fullmatch(key):
        raise ValueError(
            f"set {MODEL_TOKEN_SECRET_ENV} to <secret name>/<key>, the Secret that holds the "
            "model token: spec.engines.model.fetch.tokenSecret"
        )
    return {"name": name, "key": key}


def model_source(env: Mapping[str, str]) -> model_fetch.Source | None:
    """Return the source the model Job fetches from, or None when the fleet names none.

    Raises `ValueError` for a source a Job cannot reach: a path is on SSH hosts only.
    """
    found = model_fetch.source({k: v for k, v in env.items() if k != model_fetch.TOKEN_ENV})
    if found is not None and found.kind not in (model_fetch.HUB, model_fetch.OBJECT):
        raise ValueError(
            "spec.engines.model.fetch.source: a Kubernetes fleet fetches from hf:// or s3://; "
            "stage a checkpoint at a path in the model volume by hand"
        )
    if found is None and env.get(MODEL_TOKEN_SECRET_ENV):
        raise ValueError("spec.engines.model.fetch.tokenSecret needs a source")
    return found


def fact_of(name: str) -> str | None:
    """Return the input fact a variable belongs to, or None for a variable that is no input."""
    if not name.startswith("NARWHAL_") or _NOT_INPUTS.fullmatch(name) or name in SSH_ONLY:
        return None
    if name in WORKSTATION_INPUTS:
        return "cluster"
    if name in _ROUTER_INPUTS:
        return "router"
    if _FABRIC_TEST.fullmatch(name):
        return "fabric_test"
    return variable_fact(name)


def settings_env(fleet: Mapping[str, Any], settings: Mapping[str, Any]) -> dict[str, str]:
    """Return the variables `inputs()` reads, from a NarwhalFleet and the controller's settings.

    The chart writes the settings to controller.json: the state claim, the engines' ServiceAccount,
    the sidecars' and the controller's user and group, the controller's image and the cluster
    admin's model volume allow-lists. The routers, sidecars and most Jobs run that image. The fabric
    and discovery Jobs run the fleet's images and write only their own state volume directories. The
    chart's images fill in the images the fleet leaves out, unless `spec.release` supplies them.
    """
    policy = VolumePolicy.from_values(settings)
    picker = settings.get("pickerLeaseSafetyMargin")
    env = spec_env(
        fleet,
        state_claim=str(settings["stateClaim"]),
        policy=policy,
        picker_margin=None if picker is None else float(picker),
    )
    env[ENGINE_ACCOUNT] = str(settings["engineServiceAccount"])
    if settings.get("image"):
        env[SIDECAR_IMAGE_ENV] = str(settings["image"])
    release = release_images(fleet, settings)
    if release is not None:
        # The pinned release's images, for those the fleet leaves out.
        haproxy, host, engines = release
        env.setdefault(HAPROXY_IMAGE_ENV, haproxy)
        env.setdefault(FABRIC_IMAGE_ENV, host)
        controller_defaults(env, engines)
    else:
        # The chart's images, stamped from its release manifest, for those the fleet leaves out.
        env.setdefault(
            HAPROXY_IMAGE_ENV, str(settings.get("haproxyImage") or release_manifest.HAPROXY_IMAGE)
        )
        if settings.get("hostImage"):
            env.setdefault(FABRIC_IMAGE_ENV, str(settings["hostImage"]))
        controller_defaults(env, settings.get("engineImages") or {})
    if "sidecarUser" in settings:
        env[SIDECAR_USER] = str(settings["sidecarUser"])
    for name, variable in (("runAsUser", RUN_AS_USER), ("runAsGroup", RUN_AS_GROUP)):
        if name in settings:
            env[variable] = str(settings[name])
    return env


# The chart's settings for the images it runs itself, by the manifest entry each must match.
CHART_IMAGES = {
    "image": (release_manifest.NARWHAL, "images.narwhal"),
    "prometheusImage": ("prometheus", "monitoring.prometheus.image"),
    "grafanaImage": ("grafana", "monitoring.grafana.image"),
}


def image_digest(reference: str) -> str:
    """Return the sha256:<hex> digest a `<repository>@sha256:<hex>` reference pins."""
    return reference.rpartition("@")[2]


def release_images(
    fleet: Mapping[str, Any], settings: Mapping[str, Any]
) -> tuple[str, str, dict[str, str]] | None:
    """Return the HAProxy, narwhal-host and per-backend engine images of the pinned release.

    The result is None for a fleet whose `spec.release` pins none. The chart's `releaseManifest`
    must hash to the pin, and the chart's own pods, the controller's image and the chart's
    Prometheus and Grafana must be its images, by digest. Raises `ValueError` naming the problem.
    """
    if release_manifest.pin(fleet) is None:
        return None
    data = settings.get("releaseManifest") or ""
    if not data:
        version = release_manifest.pin(fleet)[0]  # type: ignore[index]
        raise ValueError(
            f"spec.release pins release {version}, and the narwhal chart carries no release "
            "manifest; install it with --set-file releaseManifest=narwhal-release-manifest.json, "
            "the manifest whose SHA-256 is spec.release.manifestSha256"
        )
    try:
        manifest = release_manifest.resolve(fleet, fetcher=lambda version: str(data).encode())
    except release_manifest.ManifestError as error:
        raise ValueError(f"spec.release: {error}") from None
    assert manifest is not None
    for name, (entry, value) in CHART_IMAGES.items():
        found = settings.get(name)
        wanted = manifest.images[entry].digest
        if found and image_digest(str(found)) != wanted:
            raise ValueError(
                f"spec.release: release {manifest.version} names the {entry} image {wanted}, "
                f"but the narwhal chart's {value} is {found}; install the chart with the "
                "release's images, or a copy of each at the same digest"
            )
    engines = {backend: image.reference for backend, image in manifest.engines.items()}
    return manifest.reference("haproxy"), manifest.reference(release_manifest.HOST), engines


def secret_reference(secret: Mapping[str, str]) -> str:
    return f"{secret['name']}/{secret['key']}"


# The Secret references the controller generates, by the variable that names each.
GENERATED = {
    CONTROL_TOKEN_SECRET_ENV: secret_reference(ROUTER_TOKEN_SECRET),
    API_KEY_SECRET_ENV: secret_reference(ENGINE_KEY_SECRET),
}


def engine_backend_name(env: Mapping[str, str]) -> str:
    """Return the engines' backend: the launch entry NARWHAL_ENGINE_BACKEND, else the default."""
    return env.get("NARWHAL_ENGINE_BACKEND") or engine_backend().name


def controller_defaults(env: dict[str, str], engine_images: Mapping[str, Any]) -> None:
    """Set what the controller gives a fleet that leaves it out.

    These are the Secrets it generates for the control token and the engine API key, and the
    engine image that `engine_images` names for the engines' backend.
    """
    for name, reference in GENERATED.items():
        env.setdefault(name, reference)
    image = engine_images.get(engine_backend_name(env))
    if not env.get("NARWHAL_ENGINE_IMAGE") and isinstance(image, str) and image:
        env["NARWHAL_ENGINE_IMAGE"] = image


def generated_secrets(env: Mapping[str, str]) -> list[dict[str, str]]:
    """Return the Secrets the controller generates for this fleet: each one it names by default."""
    return [
        secret
        for name, secret in (
            (CONTROL_TOKEN_SECRET_ENV, ROUTER_TOKEN_SECRET),
            (API_KEY_SECRET_ENV, ENGINE_KEY_SECRET),
        )
        if env.get(name) == GENERATED[name]
    ]


# A node label's key, [<DNS subdomain>/]<name>, and its value.
_LABEL_NAME = r"[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?"
LABEL_KEY = re.compile(rf"([a-z0-9]([-a-z0-9.]{{0,251}}[a-z0-9])?/)?{_LABEL_NAME}")
LABEL_VALUE = re.compile(rf"({_LABEL_NAME})?")


def node_choice(env: Mapping[str, str]) -> tuple[int | None, dict[str, str]]:
    """Return the fleet's nodeCount and nodeSelector, or None and {} for every Ready GPU node.

    Raises `ValueError` naming the field that does not fit.
    """
    count = env.get(NODE_COUNT_ENV)
    if count is not None and (not count.isdecimal() or not 1 <= int(count) <= MAX_NODE_COUNT):
        raise ValueError(f"spec.engines.nodeCount must lie from 1 to {MAX_NODE_COUNT}")
    selector = _object(env, NODE_SELECTOR_ENV)
    bad = [
        key
        for key, value in selector.items()
        if not LABEL_KEY.fullmatch(key) or not isinstance(value, str)
        or not LABEL_VALUE.fullmatch(value)
    ]  # fmt: skip
    if bad:
        raise ValueError(
            f"spec.engines.nodeSelector: {', '.join(sorted(bad))} is not a node label key and value"
        )
    return (int(count) if count is not None else None), dict(selector)


def tolerations(env: Mapping[str, str]) -> list[dict[str, Any]]:
    """Return the fleet's `spec.engines.tolerations`, which the API server checked.

    The engine pods and the gate Jobs pinned to a node carry them.
    """
    try:
        value = json.loads(env.get(TOLERATIONS_ENV) or "[]")
    except ValueError:
        value = None
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ValueError(f"{TOLERATIONS_ENV} must hold a JSON list of tolerations")
    return value


def offered_gpu(nodes: Sequence[Mapping[str, Any]]) -> tuple[str, str]:
    """Return the one `<domain>/gpu` extended resource the `nodes` offer, and a problem if several.

    For a fleet that names none. With none offered, the resource is empty and the node checks
    name what is missing.
    """
    offered = sorted(
        {
            name
            for node in nodes
            for name, amount in ((node.get("status") or {}).get("allocatable") or {}).items()
            if name.endswith("/gpu") and str(amount).isdigit() and int(amount) > 0
        }
    )
    if len(offered) > 1:
        return "", (
            f"the nodes offer the GPU resources {', '.join(offered)}; set "
            "spec.engines.resources.gpu to the one the engines request"
        )
    return (offered[0] if offered else ""), ""


def selected_nodes(
    listed: Sequence[Mapping[str, Any]], selector: Mapping[str, str]
) -> tuple[list[Mapping[str, Any]], list[str]]:
    """Return the `listed` nodes that carry every label of `selector`, and a line for each other."""
    if not selector:
        return list(listed), []
    kept, skipped = [], []
    for node in listed:
        labels = (node.get("metadata") or {}).get("labels") or {}
        if all(labels.get(key) == value for key, value in selector.items()):
            kept.append(node)
        else:
            skipped.append(f"node {node['metadata']['name']} does not match nodeSelector")
    return kept, skipped


def _check_model_volume(env: Mapping[str, str], policy: VolumePolicy) -> None:
    source = json.loads(env[MODEL_VOLUME])
    check_model_volume({"spec": {"engines": {"modelVolume": source}}}, policy)


_PORT_RANGE = re.compile(r"([0-9]{1,5})-([0-9]{1,5})")
# Each port an engine pod binds on its node's host network, as `discovery.value` names it.
_ENGINE_PORTS = (
    ("ENGINE_PORT", "engine port"),
    ("ATTEST_PORT", "attestation port"),
    ("KV_SIDE_CHANNEL_PORT", "side channel port"),
)


def _overlaps(first: range, second: range) -> bool:
    return first.start < second.stop and second.start < first.stop


def port_problems(env: Mapping[str, str], nodes: Mapping[str, str]) -> list[str]:
    """Return what keeps the engines' pods from binding their ports.

    Engine pods and fabric Jobs run on the node's host network, so on one node no two engines
    may share a port or overlap their UCX TCP port ranges, no engine's port may lie in its own
    range, and no port may be the fabric test port.
    """
    problems: list[str] = []
    taken: dict[str, list[tuple[str, str, range]]] = {}
    test = env.get(fabric.TEST_PORT, "")
    for role, node in nodes.items():
        n = _node(role)
        spans: list[tuple[str, range]] = []
        for name, what in _ENGINE_PORTS:
            value = discovery.value(env, n, name)
            if not value.isdecimal() or not 1 <= int(value) <= 65535:
                problems.append(f"{role}: set NARWHAL_{name} or NARWHAL_NODE_{n}_{name} to a port")
                continue
            port = int(value)
            if any(port in span for _, span in spans):
                problems.append(
                    f"{role}: its engine, attestation and side channel ports must differ"
                )
            spans.append((what, range(port, port + 1)))
        value = discovery.value(env, n, "UCX_TCP_PORT_RANGE")
        bounds = _PORT_RANGE.fullmatch(value)
        if bounds is None or not 1 <= int(bounds[1]) <= int(bounds[2]) <= 65535:
            problems.append(
                f"{role}: set NARWHAL_UCX_TCP_PORT_RANGE or NARWHAL_NODE_{n}_UCX_TCP_PORT_RANGE "
                "to a port range LOW-HIGH"
            )
        else:
            ucx = range(int(bounds[1]), int(bounds[2]) + 1)
            for what, span in spans:
                if _overlaps(span, ucx):
                    problems.append(
                        f"{role}: its {what} {span.start} lies in its UCX TCP port range "
                        f"{value}, where UCX listeners take ports"
                    )
            spans.append(("UCX TCP port range", ucx))
        for what, span in spans:
            if test.isdecimal() and int(test) in span:
                problems.append(
                    f"{role}: its {what} holds {fabric.TEST_PORT} {test}, which the fabric Jobs "
                    f"on node {node} listen on"
                )
            for other, other_what, other_span in taken.get(node, []):
                if _overlaps(span, other_span):
                    problems.append(
                        f"{role} and {other} run on node {node}, and {role}'s {what} overlaps "
                        f"{other}'s {other_what}; give each engine on one node its own ports in "
                        "engines.nodes[].ports"
                    )
        taken.setdefault(node, []).extend((role, what, span) for what, span in spans)
    return problems


def transport_problems(env: Mapping[str, str], nodes: Mapping[str, str]) -> list[str]:
    """Return what keeps the engines' KV transport from serving on Kubernetes.

    Engines send KV over `ucx_rdma` through the HCA the RDMA resource holds, or over `ucx_tcp`
    through their node's network, which needs no HCA. Where the fleet names no transport,
    `discover` derives it as `topology.transport` says. The engines share one pod template, so
    they all take the same transport.
    """
    problems: list[str] = []
    named = {role: discovery.value(env, _node(role), TRANSPORT) for role in nodes}
    problems.extend(
        f"{role}: NARWHAL_TRANSFER_TRANSPORT is {value}, not ucx_rdma or ucx_tcp"
        for role, value in named.items()
        if value not in ("", "ucx_rdma", "ucx_tcp")
    )
    transports = {value or "ucx_tcp" for value in named.values()}
    if len(transports) > 1:
        problems.append(
            "give every engine one NARWHAL_TRANSFER_TRANSPORT: the engine pods share one pod "
            "template"
        )
    if "ucx_rdma" in transports and not env.get(RDMA_RESOURCE):
        problems.append(f"set {RDMA_RESOURCE}; the ucx_rdma engine pods request its HCA")
    return problems


def inputs(env: Mapping[str, str], *, policy: VolumePolicy | None = None) -> dict[str, Input]:
    """Return the digest of every input fact of the Kubernetes graph, after checking each input.

    `policy` is the cluster admin's allow-list of model volumes, the narwhal chart's by default.
    Raises `InputError` naming every missing or malformed input, before the cluster is touched.
    """
    policy = policy or VolumePolicy()
    problems: list[str] = []
    env = target_env(env)
    try:
        settings(env)
    except InputError as error:
        problems.extend(error.problems)
    if not DNS_LABEL.fullmatch(env.get(NAMESPACE, "")):
        problems.append(f"set {NAMESPACE} to the namespace the fleet runs in")
    if not UID.fullmatch(env.get(FLEET_UID, "")):
        problems.append(f"set {FLEET_UID} to the uid of the NarwhalFleet this run deploys")
    problems.extend(
        f"set {name} to the {what} image by registry digest"
        for name, what in (
            (SIDECAR_IMAGE_ENV, "Narwhal"),
            (FABRIC_IMAGE_ENV, "narwhal-host"),
            (HAPROXY_IMAGE_ENV, "HAProxy"),
        )
        if not DIGEST.fullmatch(env.get(name, ""))
    )
    if not DNS_NAME.fullmatch(env.get(ENGINE_ACCOUNT, "")):
        problems.append(
            f"set {ENGINE_ACCOUNT} to the engines' ServiceAccount, which the chart makes"
        )
    for name in (ROUTERS_ENV, HAPROXY_ENV):
        try:
            block = _object(env, name)
        except ValueError as error:
            problems.append(str(error))
            continue
        if name == ROUTERS_ENV and "storageClassName" in block and "size" not in block:
            problems.append(f"{ROUTERS_ENV}: {fleet_resource.ROUTER_CLAIM_SIZE}")
    for check in (api_key_secret, run_as, sidecar_user, control_token_secret, model_token_secret):
        try:
            check(env)
        except ValueError as error:
            problems.append(str(error))
    if env.get(API_KEY_ENV):
        problems.append(
            f"{API_KEY_ENV} holds the engine API key; the fleet reads it from the Secret "
            f"{API_KEY_SECRET_ENV} names, so unset it"
        )
    # The engines the fleet places itself. Without any, discover derives them from the nodes, and
    # these checks run on the first engine's fleet-wide values.
    nodes = engine_nodes(env)
    try:
        count, selector = node_choice(env)
    except ValueError as error:
        problems.append(str(error))
    else:
        if nodes and (count is not None or selector):
            problems.append(
                "spec.engines.nodes places every engine itself; leave out nodeCount and "
                "nodeSelector"
            )
    if len(nodes) == 1:
        problems.append("set NARWHAL_NODE_<n>_KUBERNETES_NODE for each engine, at least two")
    if [_node(role) for role in nodes] != list(range(1, len(nodes) + 1)):
        problems.append("number the engines' NARWHAL_NODE_<n>_KUBERNETES_NODE from 1, with no gap")
    for role, node in nodes.items() or {"engine-1": ""}.items():
        n = _node(role)
        if node and not DNS_NAME.fullmatch(node):
            problems.append(f"NARWHAL_NODE_{n}_KUBERNETES_NODE must name a Kubernetes node")
        # Without a digest, the first discover pins the tree it finds.
        try:
            if discovery.value(env, n, "MODEL_TREE_SHA256"):
                discovery.expected_tree(env, n)
        except ValueError as error:
            problems.append(str(error))
        if not DIGEST.fullmatch(discovery.value(env, n, "ENGINE_IMAGE")):
            problems.append(
                f"{role}: set spec.engines.image to an image by registry digest; neither the "
                "release spec.release pins nor the narwhal chart names an engine image for "
                f"the backend {engine_backend_name(env)}"
                if not discovery.value(env, n, "ENGINE_IMAGE")
                else f"{role}: pin NARWHAL_ENGINE_IMAGE to an image by registry digest"
            )
        problems.extend(
            f"{role}: set NARWHAL_NODE_{n}_{field}"
            for field in ("URL", "ATTESTATION_URL")
            if node and not env.get(f"NARWHAL_NODE_{n}_{field}")
        )
    problems.extend(port_problems(env, nodes))
    problems.extend(transport_problems(env, nodes))
    if not env.get(MODEL_VOLUME):
        problems.append(f"set {MODEL_VOLUME}; the engine pods read it")
    if not env.get(STATE_CLAIM):
        problems.append(f"set {STATE_CLAIM}; the controller and its gate Jobs mount it")
    if env.get(MODEL_VOLUME):
        try:
            _check_model_volume(env, policy)
        except ValueError as error:
            problems.append(f"{MODEL_VOLUME}: {error}")
    try:
        fabric.inputs(env)
    except ValueError as error:
        problems.append(str(error))
    if not env.get("NARWHAL_ENGINE_MODEL_NAME"):
        problems.append("set NARWHAL_ENGINE_MODEL_NAME to the served model name")
    fetched = None
    try:
        fetched = model_source(env)
    except ValueError as error:
        problems.append(fleet_resource.fleet_terms(str(error)))
    if (
        fetched is not None
        and len(
            {discovery.value(env, _node(r), "MODEL_TREE_SHA256") for r in nodes or {"engine-1": ""}}
            - {""}
        )
        != 1
    ):
        problems.append(
            "the model stage stages one tree and checks it against its digest; set one "
            "treeSha256 for every engine"
        )
    problems.extend(router_settings.problems(env))
    if problems:
        raise InputError(list(dict.fromkeys(problems)))
    facts: dict[str, dict[str, str]] = {
        name: {} for name, fact in KUBERNETES_GRAPH.facts.items() if fact.kind == INPUT_FACT
    }
    for name, value in env.items():
        fact = fact_of(name)
        if fact is not None:
            facts[fact][name] = value
    facts["revision"] = {"source": provenance.source_digest()}
    if fetched is not None:
        # The Job fetches the tree of this digest, so a new digest fetches again.
        facts["model"]["NARWHAL_MODEL_TREE_SHA256"] = env.get("NARWHAL_MODEL_TREE_SHA256", "")
    sources = {"revision": "the installed package"}
    return {
        name: Input.value(values, sources.get(name, "the fleet")) for name, values in facts.items()
    }


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _json(path: Path) -> Any:
    return json.loads(path.read_text())


def _private(path: Path, document: Any) -> None:
    write_private(path, (json.dumps(document, indent=2) + "\n").encode())


def _container(pod: Mapping[str, Any], name: str) -> dict | None:
    for status in pod.get("status", {}).get("containerStatuses", []) or []:
        if status.get("name") == name:
            return dict(status)
    return None


def container_identity(pod: Mapping[str, Any], name: str) -> dict | None:
    """Return the running container's ID, image ID and start, or None while it does not run."""
    status = _container(pod, name)
    running = (status or {}).get("state", {}).get("running")
    if status is None or not running or not status.get("containerID"):
        return None
    return {
        "container_id": status["containerID"].partition("://")[2] or status["containerID"],
        "image_id": status.get("imageID", ""),
        "started_at": running.get("startedAt", ""),
    }


def pod_ready(pod: Mapping[str, Any]) -> bool:
    conditions = pod.get("status", {}).get("conditions", []) or []
    return any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)


def observed(workload: Mapping[str, Any] | None) -> str:
    """Return '' once the workload's controller has seen its current spec, else what it waits for.

    Until then its status, including its update revision, describes the previous spec.
    """
    if workload is None:
        return "it does not exist"
    generation = int(workload["metadata"].get("generation") or 0)
    seen = int((workload.get("status") or {}).get("observedGeneration") or 0)
    return "" if seen >= generation else f"its controller has not seen generation {generation}"


def statefulset_rolled(
    statefulset: Mapping[str, Any] | None, pods: Mapping[str, Mapping[str, Any] | None]
) -> str:
    """Return '' once a RollingUpdate StatefulSet has rolled out its current spec.

    Its controller has seen the spec, its current revision is its update revision, and each of
    `pods`, by name, carries that revision and is Ready. Else return what the rollout waits for.
    """
    if why := observed(statefulset):
        return why
    assert statefulset is not None
    status = statefulset.get("status") or {}
    revision = status.get("updateRevision") or ""
    if not revision or status.get("currentRevision") != revision:
        return f"it is rolling its pods to revision {revision or 'unknown'}"
    for name, pod in pods.items():
        if pod is None:
            return f"pod {name} does not exist"
        if pod["metadata"].get("deletionTimestamp"):
            return f"pod {name} is terminating"
        held = (pod["metadata"].get("labels") or {}).get("controller-revision-hash")
        if held != revision:
            return f"pod {name} runs revision {held}, not {revision}"
        if not pod_ready(pod):
            return f"pod {name} is not Ready"
    return ""


def deployment_rolled(deployment: Mapping[str, Any] | None) -> str:
    """Return '' once a Deployment has rolled out its current spec.

    Its controller has seen the spec, every replica is updated and available, and no old replica
    is left. Else return what the rollout waits for.
    """
    if why := observed(deployment):
        return why
    assert deployment is not None
    status = deployment.get("status") or {}
    wanted = int(deployment.get("spec", {}).get("replicas", 1))
    updated = int(status.get("updatedReplicas") or 0)
    if updated < wanted:
        return f"{updated} of {wanted} pods run its current template"
    if (old := int(status.get("replicas") or 0) - updated) > 0:
        return f"{old} old pods are still running"
    if (available := int(status.get("availableReplicas") or 0)) < updated:
        return f"{available} of {updated} updated pods are available"
    return ""


def deployment_stuck(deployment: Mapping[str, Any] | None) -> str:
    """Return the message of a Deployment whose rollout passed its progress deadline, else ''."""
    for condition in (deployment or {}).get("status", {}).get("conditions", []) or []:
        if condition.get("type") == "Progressing" and condition.get("reason") == STUCK:
            return str(condition.get("message") or STUCK)
    return ""


def _instant(stamp: str) -> datetime | None:
    try:
        instant = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return instant if instant.tzinfo else instant.replace(tzinfo=UTC)


def lease_holder(lease: Mapping[str, Any] | None, routers: Mapping[str, Mapping[str, Any]]) -> str:
    """Return '' when the router Lease names a router process of `routers`, else why not.

    `routers` holds each router pod's identity by name. A holder is `<pod name>:<process id>`, so
    its name alone does not tell an old pod from a new pod of the same name. A Lease acquired
    before the start of the pod's router container, which the node's kubelet stamps to the
    second, names an earlier process.
    """
    if lease is None:
        return f"the Lease {kubernetes_objects.ROUTER_LEASE} does not exist"
    spec = lease.get("spec") or {}
    holder = str(spec.get("holderIdentity") or "")
    if not holder:
        return f"the Lease {kubernetes_objects.ROUTER_LEASE} names no holder"
    pod = holder.partition(":")[0]
    if pod not in routers:
        return f"the Lease holder {holder} is no router pod"
    acquired = _instant(str(spec.get("acquireTime") or ""))
    started = _instant(str(routers[pod].get("started_at") or ""))
    if acquired is None or started is None or acquired < started:
        return f"the Lease holder {holder} took the Lease before pod {pod}'s router started"
    return ""


def stamp(job: dict[str, Any], inputs: Mapping[str, Any] | None) -> dict[str, Any]:
    """Annotate a gate Job with the digest of everything it runs.

    The digest covers the Job's labels, which name the run, its whole pod template and its inputs
    ConfigMap's content.
    """
    content = (inputs or {}).get("binaryData") or {}, (inputs or {}).get("data") or {}
    digest = canonical_digest(
        {
            "labels": job["metadata"].get("labels") or {},
            "spec": job["spec"],
            "inputs": content,
        }
    )
    job["metadata"].setdefault("annotations", {})[SPEC_ANNOTATION] = digest
    return job


def _same_gate(live: Mapping[str, Any], desired: Mapping[str, Any]) -> bool:
    """Return whether a Job found under a name is the one `desired` describes.

    The comparison is the digest of its spec and inputs. A Job another run, attempt or older
    Narwhal made under the name is not.
    """

    def digest(job: Mapping[str, Any]) -> str | None:
        return (job["metadata"].get("annotations") or {}).get(SPEC_ANNOTATION)

    return digest(desired) is not None and digest(live) == digest(desired)


def _finished(job: Mapping[str, Any] | None) -> bool:
    """Whether a Job has completed or failed. A missing Job has finished too."""
    if job is None:
        return True
    return any(
        _conditions(job).get(kind, {}).get("status") == "True" for kind in ("Complete", "Failed")
    )


def _fresh(work: str, *names: str) -> str:
    """Return the shell line that removes a gate's outputs from its attempt's work directory first.

    The tools refuse to write over an output, and an earlier pod of a resumed attempt may have
    written part of it there.
    """
    return "rm -f -- " + " ".join(shlex.quote(f"{work}/{name}") for name in names) + "\n"


def _empty(directory: Path) -> None:
    """Remove what an interrupted attempt wrote in its own directory, without following links."""
    for path in directory.iterdir():
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()


def name_fields(error: BaseException) -> None:
    """Make a failure that names SSH deployment variables name the NarwhalFleet fields instead."""
    if error.args and isinstance(error.args[0], str):
        named = fleet_resource.fleet_terms(error.args[0])
        if named != error.args[0]:
            error.args = (named, *error.args[1:])


class _Action:
    """A stage action as the runner calls it, with the Jobs of its attempt kept in order.

    A new attempt first deletes the Jobs earlier attempts left, which the record names in
    `stale_jobs`. An attempt that passes deletes its own Jobs, and one that fails keeps them
    for inspection until the next attempt. `adopt` tells the runner whether an interrupted
    attempt's Jobs still exist, so it resumes that attempt. A resumed attempt starts from an
    empty directory and reads each adopted Job's evidence again from its log.
    """

    def __init__(
        self,
        deployment: KubernetesDeployment,
        name: str,
        action: Callable[[StageContext], Outcome | None],
    ) -> None:
        self.deployment = deployment
        self.name = name
        self.action = action

    def __call__(self, context: StageContext) -> Outcome | None:
        deployment = self.deployment
        where = key(self.name, context.instance)
        resumed = " (resumed)" if context.resumed else ""
        deployment.announce(f"{where}: attempt {context.attempt}{resumed}")
        seconds = stage_seconds(deployment.env, self.name)
        if seconds is not None:
            evidence = context.directory / "logs"
            limit = _Limit(where, seconds, deployment.clock() + seconds, evidence)
            deployment.limits.current = limit
        try:
            deployment.begin(context)
            deployment.save_credential()
            if context.resumed:
                _empty(context.directory)
            else:
                deployment.remove_stale(context)
            try:
                outcome = self.action(context)
            except Exception as error:
                name_fields(error)
                raise
            deployment.clean_up(context)
        finally:
            deployment.limits.current = None
        deployment.announce(f"{where}: passed")
        return outcome

    def adopt(self, previous: Mapping[str, Any]) -> bool:
        return self.deployment.adopt(previous)


class KeyedRunner(Runner):
    """The deployment's runner, which keys the credential inputs by HMAC.

    Its `credential` input also holds the HMAC of the engine API key and its `control_credential`
    input holds the HMAC of the routers' control token, so an edit of either Secret in place
    reruns the stages that hold it. `run` reads the HMACs through a key-check Job first. `plan`
    takes the HMACs the last run recorded and starts no Job.
    """

    def __init__(self, deployment: KubernetesDeployment, *args: Any, **options: Any) -> None:
        super().__init__(*args, **options)
        self.deployment = deployment

    def run(
        self,
        inputs: Mapping[str, Input],
        *,
        until: str | None = None,
        stop: Stop | None = None,
        reuse_from: Path | None = None,
    ) -> RunResult:
        deployment = self.deployment
        # A record without the HMAC of a credential the fleet names, such as the control token's,
        # needs a key check, as a missing record does.
        recorded = deployment.recorded_credential() or {}
        held = {"control_hmac", *(["hmac"] if api_key_secret(deployment.env) else [])}
        observe = deployment.key_check or not held <= set(recorded)
        keyed = deployment.located(deployment.keyed(inputs, observe=observe))
        return super().run(keyed, until=until, stop=stop, reuse_from=reuse_from)

    def plan(
        self,
        inputs: Mapping[str, Input],
        *,
        until: str | None = None,
        reuse_from: Path | None = None,
    ) -> RunResult:
        keyed = self.deployment.located(self.deployment.keyed(inputs, observe=False))
        return super().plan(keyed, until=until, reuse_from=reuse_from)


class KubernetesDeployment:
    """The actions, live checks and topology of one fleet's deployment in one run directory."""

    def __init__(
        self,
        directory: Path,
        env: Mapping[str, str],
        *,
        dry: bool = False,
        cluster: Callable[[Mapping[str, str], Path], Cluster] | None = None,
        max_age: Mapping[str, float] | None = None,
        state_root: Path | None = None,
    ) -> None:
        """Set up the runner.

        `state_root` is where this process mounts the state volume, as the fleet controller
        does. The key check removes what its Job kept there once it is read.
        """
        self.directory = directory
        self.env = target_env(env)
        # A dry deployment runs no Job: `plan`, and `status` while another runner holds the run.
        self.dry = dry
        self._cluster = cluster or KubectlCluster
        self.max_age = dict(max_age or {})
        self.sleep: Callable[[float], None] = _sleep
        self.clock: Callable[[], float] = _clock
        self.announce: Callable[[str], None] = lambda line: print(line, flush=True)
        # What a pass did not do and why, such as a route it held: the controller logs each
        # when it changes.
        self.notes: list[str] = []
        self._fabric: tuple[str, fabric.Fabric] | None = None
        self._fleet: kubernetes_objects.Fleet | None = None
        # The Jobs each running attempt started, in order, by stage instance and attempt.
        self._jobs: dict[tuple[str, str, int], list[str]] = {}
        # The uid of each gate Job this process created or adopted, by name: the gate reads
        # that Job alone, whatever holds its name later.
        self._uids: dict[str, str] = {}
        # The fleet's pods being deleted on each gate Job's node as the Job was made, by name.
        self._old_pods: dict[str, list[str]] = {}
        # The key check's salt and HMAC, until the run directory can keep them.
        self._credential: dict[str, str] | None = None
        self.state_root = state_root
        # Whether `run` reads the key's HMAC through a key-check Job, or takes the recorded one. The
        # fleet controller checks only after an edit or once a period.
        self.key_check = True
        # When this deployment's key check last returned, on the wall clock.
        self.key_checked_at: float | None = None
        # The variables of the topology discover derived, once read or derived.
        self._topology: dict[str, str] | None = None
        # The spec.timeouts limit of the stage attempt each thread runs, as `current`.
        self.limits = threading.local()
        # Called at each wait of a stage and with each answer of the API server, as the fleet
        # controller's sign that its pass makes progress.
        self.progress: Callable[[], None] | None = None

    # The runner.

    def runner(self) -> KeyedRunner:
        actions = {
            "access": self.access,
            "model": self.model,
            "discover": self.discover,
            "engine-prepare": self.engine_prepare,
            "install": self.install,
            "engine-start": self.engine_start,
            "engine-check": self.engine_check,
            "cache-capture": self.cache_capture,
            "transfer-measure": self.transfer_measure,
            "cache-groups": self.cache_groups,
            "fabric-budget": self.fabric_budget,
            "fabric-edge": self.fabric_edge,
            "attest-capture": self.attest_capture,
            "sidecar-start": self.sidecar_start,
            "sidecar-verify": self.sidecar_verify,
            "finalize-fleet": self.finalize_fleet,
            "profile": self.profile,
            "calibrate": self.calibrate,
            "fleet-limits": self.fleet_limits,
            "preflight": self.preflight,
            "router-start": self.router_start,
        }
        return KeyedRunner(
            self,
            KUBERNETES_GRAPH,
            self.directory,
            target=TARGET,
            revision=provenance.source_digest(),
            actions={name: _Action(self, name, action) for name, action in actions.items()},
            topology=Topology(self),
            probes={
                "engine_identity": self.engine_running,
                "link": self.link_now,
                "sidecar_identity": self.sidecar_running,
                "router_identity": self.routers_running,
            },
            max_age=self.max_age,
            fingerprint=self.host_fingerprints,
            place=self.place_reused,
        )

    def place_reused(self, context: StageContext, files: Sequence[reuse.Evidence]) -> None:
        """Write a reused attempt's `host/` files into its work directory on the state volume.

        The gates of later stages read the work directories of earlier attempts. The directory is
        the new attempt's own and must not exist yet, so a copy that ended part way is never
        resumed. The next pass copies into the next attempt's directory.
        """
        if self.state_root is None:
            raise ValueError(
                f"{context.stage}: only the fleet controller, which mounts the state volume, "
                "copies reused evidence"
            )
        host = [item for item in files if item.path.startswith("host/")]
        moved = [
            reuse.Evidence(item.path.removeprefix("host/"), item.data, item.mode) for item in host
        ]
        reuse.write(self.state_root / _on_state(self.state_dir(context)), moved)

    def host_fingerprints(self, read: Read) -> dict[str, Any]:
        """Return each engine node's fingerprint, from the inspection records `discover` wrote."""
        return {
            key("host_fingerprint", role): host_fingerprint(
                json.loads(read("discover", f"inspection/{role}.json"))
            )
            for role in self.engines()
        }

    # Recorded outputs.

    def topology_env(self) -> dict[str, str]:
        """Return the fleet's variables with the topology of the last or current `discover`.

        Before any `discover` passed, they are the fleet's own.
        """
        if self._topology is None:
            try:
                path = self.recorded("discover") / "config" / TOPOLOGY_ENV
                self._topology = read_environment(path)
            except (OSError, ValueError, KeyError):
                return self.env
        return topology.overlay(self.env, self._topology)

    def engines(self) -> list[str]:
        return list(engine_nodes(self.topology_env()))

    def node(self, role: str) -> str:
        return engine_nodes(self.topology_env())[role]

    def attestation_url(self, role: str) -> str:
        return discovery.value(self.topology_env(), _node(role), "ATTESTATION_URL")

    def recorded(self, stage: str, instance: str = "") -> Path:
        """Return the attempt directory of a stage's last passed attempt, from the run record."""
        entry = run_record.read(self.directory)["stages"].get(key(stage, instance))
        if entry is None or entry["status"] != PASSED:
            raise ValueError(f"{key(stage, instance)} has not passed in {self.directory}")
        return self.directory / entry["directory"]

    def start_roles(self) -> dict[str, str]:
        """Return each engine role's role in the fleet file fleet-limits wrote, or {} before it ran.

        The routers start each engine in it and may move it later.
        """
        try:
            fleet = _json(self.recorded("fleet-limits") / "fleet.json")
        except (OSError, ValueError):
            return {}
        engines = fleet.get("engines") if isinstance(fleet, dict) else None
        found = {}
        for engine in engines if isinstance(engines, list) else []:
            iid = engine.get("iid") if isinstance(engine, dict) else None
            if isinstance(iid, str) and re.fullmatch(r"n[1-9][0-9]*", iid):
                found[f"engine-{iid[1:]}"] = str(engine.get("role") or "decode")
        return found

    def stage_env(self) -> dict[str, str]:
        """Return the environment with the variables discovery derived."""
        config = self.recorded("discover") / "config"
        return topology.overlay(self.env, read_environment(config / "deployment.env"))

    def package(self) -> Path:
        return self.recorded("discover") / "package"

    def cluster(self, context: StageContext | None = None) -> Cluster:
        logs = context.directory / "logs" if context is not None else self.directory / "live"
        cluster = self._cluster(self.env, logs)
        return cluster if self.progress is None else Answered(cluster, self.progress)

    @staticmethod
    def node_lost(cluster: Cluster, name: str) -> str:
        """Why the node `name` is not Ready, as `node_not_ready` says, or "" when it is."""
        return node_not_ready(cluster.get(NODE, name)) if name else ""

    @staticmethod
    def state_dir(context: StageContext) -> str:
        """Return the attempt directory's counterpart on the state volume."""
        relative = context.directory.relative_to(context.run_directory).as_posix()
        return f"{STATE}/deploy/{context.run_id}/{relative}"

    # The fleet.

    # The engine API key and the control token, seen only through their HMACs.

    def keyed(self, inputs: Mapping[str, Input], *, observe: bool) -> dict[str, Input]:
        """Return `inputs` with each credential's HMAC added to its fact.

        The engine API key's goes to `credential` and the control token's to `control_credential`.
        With `observe`, a key-check Job reads them. Otherwise they are the ones the last run
        recorded.
        """
        found = dict(inputs)
        if not any(fact in found for fact in KEYED_FACTS.values()):
            return found
        if observe and not self._fleet_holds():
            # Its Job would go with the fleet it names. `access` says why the run stops.
            return found
        digests = self.key_hmacs(observe=observe)
        for reported, fact in KEYED_FACTS.items():
            if fact in found and digests.get(reported) is not None:
                reference = found[fact]
                found[fact] = Input.value(
                    {"reference": reference.digest, "key_hmac_sha256": digests[reported]},
                    reference.source,
                )
        return found

    def located(self, inputs: Mapping[str, Input]) -> dict[str, Input]:
        """Return `inputs` with the stale node inventory `discover` recorded added to `cluster`.

        `access` then runs again once and takes the nodes the cluster holds now. A run directory
        without that record keeps its `cluster` input as it was.
        """
        found = dict(inputs)
        stale = stale_inventory(self.directory)
        if stale is not None and "cluster" in found:
            reference = found["cluster"]
            found["cluster"] = Input.value(
                {"reference": reference.digest, "stale_inventory": stale}, reference.source
            )
        return found

    def _fleet_holds(self) -> bool:
        """Whether the namespace holds the fleet of this run's uid."""
        live = self.cluster().get(FLEET, fleet_resource.NAME)
        return live is not None and live["metadata"].get("uid") == self.env[FLEET_UID]

    def recorded_credential(self) -> dict[str, str] | None:
        """Return the salt and the HMACs the last key check left in the run directory, or None.

        `hmac` is the engine API key's and `control_hmac` the control token's. A record can hold
        `hmac` alone.
        """
        path = self.directory / CREDENTIAL_FILE
        if not path.is_file():
            return None
        found = _json(path)
        fields = (
            [field for field in _RECORDED.values() if field in found]
            if isinstance(found, dict)
            else []
        )
        if not isinstance(found, dict) or not all(
            isinstance(found.get(field), str) and HEX64.fullmatch(found[field])
            for field in ("salt", *fields)
        ):
            raise ValueError(f"{path} holds no salt and HMAC; remove it and run again")
        return {field: found[field] for field in ("salt", *fields)}

    def key_hmacs(self, *, observe: bool) -> dict[str, str]:
        """Return the HMAC-SHA256 of each credential under the fleet's salt, by `KEYED_FACTS` field.

        The salt is drawn once per run directory and kept there. A digest therefore shows a change
        of the credential and nothing else. It is never the credential and never a plain hash of it.
        """
        recorded = self.recorded_credential()
        if not observe:
            return {
                field: recorded[name]
                for field, name in _RECORDED.items()
                if recorded and name in recorded
            }
        salt = recorded["salt"] if recorded else secrets.token_hex(32)
        digests = self._key_check(salt)
        self._credential = {
            "salt": salt,
            **{_RECORDED[field]: digest for field, digest in digests.items()},
        }
        self.save_credential()
        self.key_checked_at = time.time()
        return digests

    def save_credential(self) -> None:
        """Keep the key check's salt and HMAC once the run directory holds its record."""
        if self._credential is None or not (self.directory / run_record.RECORD).is_file():
            return
        path = self.directory / CREDENTIAL_FILE
        if path.is_file() and _json(path) == self._credential:
            return
        pending = path.with_name(f".{CREDENTIAL_FILE}.{os.getpid()}")
        write_private(pending, (json.dumps(self._credential) + "\n").encode())
        os.replace(pending, path)

    def _key_check(self, salt: str) -> dict[str, str]:
        """Run a key-check Job and return the credentials' HMACs by `KEYED_FACTS` field.

        The Job holds each credential from its Secret.
        """
        cluster = self.cluster()
        # One name per fleet: a key check a stopped process left is deleted, never adopted,
        # since its HMAC may be of an earlier key.
        name = kubernetes_objects.job_name(KEY_CHECK, self.env[FLEET_UID], KEY_CHECK, "", 0, 0)
        command = _gate_command(
            inputs=True,
            returns={"key.json": "/tmp/narwhal-key.json"},
            command=["python", "-c", _KEY_HMAC],
        )
        files = {kubernetes_gate.INPUTS: kubernetes_gate.pack({"salt": salt.encode()})}
        gate = Gate(KEY_CHECK, KEY_CHECK, command, files=files)
        keep = f"deploy/{KEY_CHECK}/{name}"
        job = self._gate_job_at(gate, name, keep, None)
        fleet = self.fleet()
        inputs = kubernetes_objects.inputs(fleet, job, gate.files)
        with tempfile.TemporaryDirectory() as folder:
            logs = Path(folder)
            if (self.directory / run_record.RECORD).is_file():
                logs = self.directory / "live" / KEY_CHECK
            context = cast(StageContext, _KeyContext(logs))
            try:
                self.remove(cluster, JOB, name)
                self._gone(cluster, name)
                self.apply(cluster, inputs)
                self.create_job(cluster, stamp(kubernetes_objects.job(fleet, job), inputs))
                result = self.finish_gate(context, gate, name)
            finally:
                self.remove(cluster, JOB, name)
                self.remove(cluster, CONFIG_MAP, name)
        reported = gate_json(result, result.files["key.json"], "key.json")
        held = {"control_hmac_sha256": "the router control token"}
        if api_key_secret(self.env) is not None:
            held["hmac_sha256"] = "the engine API key"
        digests = {}
        for name_of, what in held.items():
            digest = reported.get(name_of) if isinstance(reported, dict) else None
            if not isinstance(digest, str) or not HEX64.fullmatch(digest):
                raise GateOutputError(f"Job {name} reported no HMAC of {what}")
            digests[name_of] = digest
        # Read: its log and what the Job kept are not needed again.
        result.log.unlink(missing_ok=True)
        if self.state_root is not None:
            kept = self.state_root / keep
            if kept.is_dir() and not kept.is_symlink():
                shutil.rmtree(kept, ignore_errors=True)
        if (secret := api_key_secret(self.env)) is not None:
            weak = reported.get(ENGINE_KEY_WEAK)
            if not isinstance(weak, bool):
                raise GateOutputError(f"Job {name} reported no check of the engine API key")
            if weak:
                raise KeyRefused(
                    [
                        f"spec.engines.apiKeySecret: the key {secret['key']} of the Secret "
                        f"{secret['name']} holds fewer than 32 random bytes. Put {HEX_DIGITS} hex "
                        f"digits or {BASE64URL_CHARACTERS} base64url characters, such as "
                        f"{GENERATE} prints, in a new Secret and name it in "
                        "spec.engines.apiKeySecret"
                    ]
                )
        return digests

    def owner(self) -> Owner:
        return Owner(fleet_resource.NAME, self.env[FLEET_UID], self.env[NAMESPACE])

    def fleet(self) -> kubernetes_objects.Fleet:
        """Return what every object this deployment builds shares, from the fleet's inputs."""
        if self._fleet is None:
            env = self.env
            secret = api_key_secret(env)
            control = control_token_secret(env)
            fetch_token = model_token_secret(env)
            haproxy = _object(env, HAPROXY_ENV)
            self._fleet = kubernetes_objects.Fleet(
                self.owner(),
                narwhal_image=env[SIDECAR_IMAGE_ENV],
                state_claim=env[STATE_CLAIM],
                haproxy_image=env.get(HAPROXY_IMAGE_ENV) or None,
                fabric_image=env.get(FABRIC_IMAGE_ENV) or None,
                api_key=(
                    kubernetes_objects.ApiKey(API_KEY_ENV, secret["name"], secret["key"])
                    if secret
                    else None
                ),
                control_token=kubernetes_objects.ApiKey(
                    ROUTER_TOKEN_ENV, control["name"], control["key"]
                ),
                engine_account=env.get(ENGINE_ACCOUNT) or None,
                rdma_resource=env.get(RDMA_RESOURCE) or None,
                model_volume=json.loads(env[MODEL_VOLUME]),
                model_token=(
                    kubernetes_objects.ApiKey(
                        model_fetch.JOB_TOKEN, fetch_token["name"], fetch_token["key"]
                    )
                    if fetch_token
                    else None
                ),
                cluster_domain=str(haproxy.get("clusterDomain", "cluster.local")),
                haproxy_replicas=int(
                    haproxy.get("replicas")
                    or kubernetes_objects.haproxy_replicas(
                        engine_nodes(self.topology_env()).values()
                    )
                ),
                run_as_user=run_as(env)[0],
                run_as_group=run_as(env)[1],
                tolerations=tuple(tolerations(env)),
            )
        return self._fleet

    def launches(self) -> dict[str, Path]:
        """Each engine's prepared launch directory, from the passed engine-prepare stages."""
        return {role: self.recorded("engine-prepare", role) / "launch" for role in self.engines()}

    def placement(self, roles: Sequence[str]) -> dict[str, str]:
        """Return the node discovery measured each engine role on, for engine-start to pin."""
        nodes = engine_nodes(self.topology_env())
        if missing := [role for role in roles if role not in nodes]:
            raise ValueError(
                f"{', '.join(missing)}: no discovered node; set NARWHAL_NODE_<n>_KUBERNETES_NODE "
                "and discover again"
            )
        return {role: nodes[role] for role in roles}

    # Writes. Each reads the object back when its outcome is unknown.

    def apply(self, cluster: Cluster, document: Mapping[str, Any]) -> dict[str, Any]:
        """Apply one object the fleet owns.

        An apply is idempotent, so one whose outcome is unknown is made again.
        """
        kind = kind_of(document)
        for attempt in range(WRITE_TRIES):
            try:
                return cluster.apply(kind, document)
            except OutcomeUnknown:
                if attempt + 1 == WRITE_TRIES:
                    raise
        raise AssertionError("unreachable")

    def controls(self, cluster: Cluster, live: Mapping[str, Any]) -> bool:
        """Return whether the fleet controls an object, directly or for a pod through its owner.

        The owner is the StatefulSet or Job that controls the pod.
        """
        owner = self.owner()
        if controlled(owner, live):
            return True
        if live.get("kind") != POD.kind:
            return False
        for reference in live["metadata"].get("ownerReferences") or []:
            kind = {"StatefulSet": STATEFUL_SET, "Job": JOB}.get(reference.get("kind", ""))
            if reference.get("controller") is True and kind is not None:
                parent = cluster.get(kind, reference.get("name", ""))
                return (
                    parent is not None
                    and parent["metadata"].get("uid") == reference.get("uid")
                    and controlled(owner, parent)
                )
        return False

    def remove(self, cluster: Cluster, kind: Kind, name: str) -> None:
        """Delete one object the fleet controls, in the background.

        An object another owner controls stays. The delete names the uid that was read, so an object
        made again under the name in between stays. A delete whose outcome is unknown is made again
        until the object is gone.
        """
        for attempt in range(WRITE_TRIES):
            live = cluster.get(kind, name)
            if (
                live is None
                or (live.get("metadata") or {}).get("deletionTimestamp")
                or not self.controls(cluster, live)
            ):
                return
            try:
                cluster.delete(kind, name, uid=live["metadata"]["uid"])
                return
            except Conflict:
                # Another object holds the name now. The next read decides on it.
                continue
            except OutcomeUnknown:
                if attempt + 1 == WRITE_TRIES:
                    raise

    def create_job(
        self, cluster: Cluster, job: Mapping[str, Any], *, recorded: str | None = None
    ) -> bool:
        """Create a gate Job, or adopt the one of its name, and return whether it was adopted.

        The gate reads the Job of the uid the API gave it, and no other. `recorded` is the uid
        the attempt recorded for the name before the runner restarted: that Job is adopted, and a
        Job of another uid is refused with `JobReplaced`. With no recorded uid, the call deletes
        any Job of that name, with its uid as the precondition, and creates it again. A Job
        another owner controls is refused.
        """
        name = job["metadata"]["name"]
        self._uids.pop(name, None)
        unknown = False
        for attempt in range(WRITE_TRIES):
            try:
                created = cluster.create(JOB, job)
            except (Conflict, OutcomeUnknown) as error:
                unknown = unknown or isinstance(error, OutcomeUnknown)
                live = cluster.get(JOB, name)
                if live is None:
                    if isinstance(error, Conflict) or attempt + 1 == WRITE_TRIES:
                        raise
                    # The lost create made nothing, so a Job of the name found later is
                    # another client's, whatever owner and digest it copied.
                    unknown = False
                    continue
                if not controlled(self.owner(), live):
                    raise ValueError(
                        f"Job {name} exists and another owner controls it; this fleet's gate "
                        "cannot run under its name, so remove it"
                    ) from None
                uid = str(live["metadata"].get("uid") or "")
                if (live.get("metadata") or {}).get("deletionTimestamp"):
                    self._gone(cluster, name)
                    recorded = None
                    continue
                if recorded is not None and uid != recorded:
                    raise JobReplaced(
                        f"Job {name} was replaced: its uid is {uid}, not {recorded}, the uid of "
                        "the Job this attempt created, so another client made it under the "
                        "name. It is not adopted and its log is not read; the next attempt "
                        "deletes it and runs the gate again"
                    ) from None
                if not _same_gate(live, job):
                    self.announce(f"Job {name} is another run's or attempt's; replacing it")
                    self.remove(cluster, JOB, name)
                    self._gone(cluster, name)
                    recorded = None
                    continue
                if recorded is None and not unknown:
                    self.announce(
                        f"Job {name} is none this attempt recorded creating; replacing it"
                    )
                    self.remove(cluster, JOB, name)
                    self._gone(cluster, name)
                    continue
                self._uids[name] = uid
                if recorded is not None:
                    self.announce(f"adopted Job {name}")
                    return True
                return False
            self._uids[name] = str(created["metadata"]["uid"])
            return False
        raise ValueError(f"Job {name} could not be created after {WRITE_TRIES} tries")

    def replaced(self, name: str, job: Mapping[str, Any]) -> str:
        """Return why the Job read under `name` is not the gate Job this process made."""
        bound = self._uids.get(name)
        uid = str((job.get("metadata") or {}).get("uid") or "")
        if bound is None:
            return f"Job {name} is no Job this attempt created, so its log is not read"
        if uid != bound:
            return (
                f"Job {name} was replaced: its uid is {uid}, not {bound}, the uid of the Job "
                "this attempt created, so another client made it under the name. Its log is "
                "not read; the next attempt deletes it and runs the gate again"
            )
        return ""

    def _gone(self, cluster: Cluster, name: str) -> None:
        """Wait until the Job of `name` and its pods are deleted.

        A background delete removes the Job first. Its pod holds its node's resources, such as the
        GPUs a discovery Job takes, until the kubelet ends it, and a Job started on that node before
        then is refused at admission. A pod being deleted on a node that is not Ready stays until
        the node returns, and holds nothing a Job can use meanwhile, so the wait leaves it out.
        """

        def held(pod: Mapping[str, Any]) -> bool:
            node = (pod.get("spec") or {}).get("nodeName")
            if not node or not pod["metadata"].get("deletionTimestamp"):
                return True
            return not self.node_lost(cluster, node)

        self._wait_gone(
            f"Job {name}",
            lambda: (
                cluster.get(JOB, name) is not None
                or any(held(pod) for pod in cluster.list(POD, {JOB_NAME_LABEL: name}))
            ),
        )

    def _wait_gone(self, what: str, left: Callable[[], bool]) -> None:
        """Poll until `left()` is false, for at most GONE_SECONDS."""
        deadline = self.clock() + GONE_SECONDS
        while left():
            if self.clock() > deadline:
                raise ValueError(f"{what} was not deleted within {GONE_SECONDS}s")
            self.pause(POLL_SECONDS)

    def pause(self, seconds: float) -> None:
        """Wait `seconds` between two reads of a wait, unless the stage attempt ran out of time."""
        self.check_limit()
        if self.progress is not None:
            self.progress()
        self.sleep(seconds)

    def check_limit(self) -> None:
        """Raise `StageTimeout` once the stage attempt this thread runs is past its limit.

        spec.timeouts sets the limit. An attempt of a stage it sets none for runs on.
        """
        limit: _Limit | None = getattr(self.limits, "current", None)
        if limit is not None and self.clock() >= limit.deadline:
            raise StageTimeout(
                limit.where,
                {
                    "budget_seconds": limit.seconds,
                    "evidence": str(limit.evidence),
                    "recovery": TIMEOUT_RECOVERY,
                },
            )

    def limited(self, seconds: float) -> float:
        """Return how long a wait or Job of the running stage attempt may take.

        That is the limit spec.timeouts sets for the stage, else `seconds`, the wait's own.
        """
        limit: _Limit | None = getattr(self.limits, "current", None)
        return seconds if limit is None else limit.seconds

    # Jobs across restarts.

    @staticmethod
    def _attempt(context: StageContext) -> tuple[str, str, int]:
        return (context.stage, context.instance, context.attempt)

    def begin(self, context: StageContext) -> None:
        """Restart the numbering of this attempt's Jobs from the first.

        A resumed attempt replays its action and meets each Job it started under the same name.
        """
        self._jobs[self._attempt(context)] = []

    def adopt(self, previous: Mapping[str, Any]) -> bool:
        """Return whether any Job an interrupted attempt recorded exists, so the runner resumes it.

        A recorded name another owner holds is refused. A Job that finished with no pod left to read
        holds no outcome, and resuming would read it again on every pass, so the attempt does not
        resume. The next attempt deletes its Jobs and starts its own.
        """
        cluster = self.cluster()
        found = False
        where = key(previous["stage"], previous["instance"])
        uids = previous.get("job_uids") or {}
        for name in previous.get("jobs") or []:
            live = cluster.get(JOB, name)
            if live is None or (live.get("metadata") or {}).get("deletionTimestamp"):
                continue
            if not controlled(self.owner(), live):
                raise ValueError(
                    f"Job {name}, which {where} recorded, exists and another owner controls it; "
                    "remove it"
                )
            if name in uids and live["metadata"].get("uid") != uids[name]:
                # Not the attempt's Job: the attempt resumes and fails on it, naming it.
                found = True
                continue
            if _finished(live) and not self.job_pods(cluster, live):
                self.announce(
                    f"{where}: Job {name} finished and no pod of it is left to read; attempt "
                    f"{previous['attempt']} does not resume, and a new attempt starts"
                )
                return False
            found = True
        return found

    def remove_stale(self, context: StageContext) -> None:
        """Delete the Jobs, and their inputs, that earlier attempts of this stage left."""
        stale = list(context.stale_jobs)
        if not stale:
            return
        cluster = self.cluster(context)
        for name in stale:
            self.remove(cluster, JOB, name)
            self.remove(cluster, CONFIG_MAP, name)
        # This attempt's Jobs may need the same node's resources.
        for name in stale:
            self._gone(cluster, name)
        context.jobs_deleted(stale)

    def clean_up(self, context: StageContext) -> None:
        """Delete the Jobs of a passed attempt, and those a resumed attempt did not meet.

        A Job left behind goes with the next attempt, or with the fleet.
        """
        cluster = self.cluster(context)
        started = self._jobs.pop(self._attempt(context), [])
        recorded = list(context.previous["jobs"]) if context.resumed and context.previous else []
        for name in dict.fromkeys([*started, *recorded]):
            try:
                self.remove(cluster, JOB, name)
            except KubernetesError as error:
                self.announce(f"{key(context.stage, context.instance)}: Job {name} stays: {error}")

    # Gate Jobs.

    def _job_name(self, context: StageContext, kind: str) -> str:
        started = self._jobs.setdefault(self._attempt(context), [])
        name = kubernetes_objects.job_name(
            kind,
            self.env[FLEET_UID],
            context.stage,
            context.instance,
            context.attempt,
            len(started),
        )
        started.append(name)
        return name

    def next_job_name(self, context: StageContext, kind: str) -> str:
        """Return the name the attempt's next Job takes, without taking it."""
        started = self._jobs.get(self._attempt(context), [])
        return kubernetes_objects.job_name(
            kind,
            self.env[FLEET_UID],
            context.stage,
            context.instance,
            context.attempt,
            len(started),
        )

    def _gate_job(self, context: StageContext, gate: Gate, name: str) -> GateJob:
        keep = self.state_dir(context).removeprefix(f"{STATE}/") + f"/jobs/{name}"
        seconds = int(self.limited(JOB_SECONDS[gate.kind]))
        return self._gate_job_at(gate, name, keep, context.run_id, seconds)

    @staticmethod
    def _gate_job_at(
        gate: Gate, name: str, keep: str, run: str | None, seconds: int | None = None
    ) -> GateJob:
        return GateJob(
            name=name,
            kind=gate.kind,
            command=["sh", "-c", _KEEP, "sh", *gate.command],
            deadline_seconds=seconds or JOB_SECONDS[gate.kind],
            keep=keep,
            node=gate.node,
            env=dict(gate.env),
            resources=dict(gate.resources),
            image=gate.image,
            runtime_class=gate.runtime_class,
            host_network=gate.host_network,
            inputs=name if gate.files else None,
            model_volume=gate.model_volume,
            service_account=gate.service_account,
            run=run,
            state=dict(gate.state),
            tcp=gate.tcp,
            model_writes=gate.model_writes,
        )

    def start_gates(
        self,
        context: StageContext,
        gates: Sequence[Gate],
        before: Callable[[], None] | None = None,
    ) -> list[str]:
        """Start each gate's Job, with its inputs ConfigMap, and return their names.

        Every Job and ConfigMap is built before any is written, so a gate whose objects cannot
        be built changes nothing. `before` runs once all are built, before the first write.
        The run record names every Job before the first is created, so a runner that restarts
        finds them. A Job that already exists under its name is adopted.
        """
        cluster = self.cluster(context)
        fleet = self.fleet()
        names = [self._job_name(context, gate.kind) for gate in gates]
        built = []
        for gate, name in zip(gates, names, strict=True):
            job = self._gate_job(context, gate, name)
            inputs = kubernetes_objects.inputs(fleet, job, gate.files) if gate.files else None
            built.append((name, inputs, stamp(kubernetes_objects.job(fleet, job), inputs)))
        if before is not None:
            before()
        record = getattr(context, "record_jobs", None)
        if record is not None:
            record(names)
        recorded: Mapping[str, str] = getattr(context, "job_uids", None) or {}
        record_uid = getattr(context, "record_job_uid", None)
        for gate, (name, inputs, document) in zip(gates, built, strict=True):
            # A refusal at admission may come from these, even once they are gone.
            self._old_pods[name] = self.old_pods(cluster, gate.node, {}) if gate.node else []
            if isinstance(context, _LiveContext):
                # A live check never adopts a Job: one under its name is an earlier check's.
                self.remove(cluster, JOB, name)
                self._gone(cluster, name)
            if inputs is not None:
                self.apply(cluster, inputs)
            self.create_job(cluster, document, recorded=recorded.get(name))
            if record_uid is not None:
                record_uid(name, self._uids[name])
        return names

    def job_pods(self, cluster: Cluster, job: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Return the Job's own pods, newest last.

        These are the pods the Job controller labelled with the Job's uid and that the Job of that
        uid controls. A pod of a Job made later under the name is none of them.
        """
        uid = job["metadata"].get("uid")
        if not uid:
            return []
        pods = [
            pod
            for pod in cluster.list(POD, {CONTROLLER_UID_LABEL: uid})
            if any(
                r.get("uid") == uid and r.get("controller") is True
                for r in pod["metadata"].get("ownerReferences") or []
            )
        ]
        return sorted(pods, key=lambda pod: pod["metadata"].get("creationTimestamp", ""))

    def job_log(self, cluster: Cluster, job: Mapping[str, Any], *, finished: bool = True) -> str:
        """Return the log of the Job's newest pod.

        For a finished Job the log is its evidence. A read the API refuses is tried again with
        backoff, and a read that still fails interrupts the attempt, whose next pass adopts the Job
        and reads it again. While the Job runs, a pod with no log to read yet gives "".
        """
        name = job["metadata"]["name"]
        backoff = POLL_SECONDS
        for attempt in range(LOG_TRIES):
            try:
                pods = self.job_pods(cluster, job)
                if not pods:
                    if finished:
                        raise Interrupted(f"Job {name} finished and no pod of it is left to read")
                    return ""
                return cluster.log(pods[-1]["metadata"]["name"], GATE_CONTAINER).decode(
                    errors="replace"
                )
            except LogTooLarge as error:
                raise GateOutputError(f"Job {name}: {error}") from None
            except KubernetesError as error:
                if not finished:
                    return ""
                if isinstance(error, Unavailable):
                    # An outage is the caller's to wait out.
                    raise
                if attempt + 1 == LOG_TRIES:
                    raise Interrupted(
                        f"Job {name}: its log could not be read ({error}); the next pass "
                        "adopts the Job and reads it again"
                    ) from error
                self.pause(backoff)
                backoff = min(backoff * 2, BACKOFF_SECONDS)
        raise AssertionError("unreachable")

    def _patient(self, name: str, limit: float, call: Callable[[], Any]) -> Any:
        """Return `call`, tried again with backoff while the API is unavailable.

        After that the attempt is interrupted, for the next pass to adopt its Job.
        """
        started = self.clock()
        backoff = POLL_SECONDS
        while True:
            try:
                return call()
            except Unavailable as error:
                if self.clock() - started > limit:
                    raise Interrupted(
                        f"Job {name}: the API was unavailable for {self.clock() - started:.0f}s; "
                        "the next pass adopts the Job"
                    ) from error
                self.pause(backoff)
                backoff = min(backoff * 2, BACKOFF_SECONDS)

    def _cancel(self, context: StageContext, cluster: Cluster) -> None:
        """Delete every Job the cancelled attempt started, wait for their pods, and end it.

        The next attempt's Jobs then find their nodes' resources free.
        """
        names = self._jobs.get(self._attempt(context), [])
        for name in names:
            self.remove(cluster, JOB, name)
            self.remove(cluster, CONFIG_MAP, name)
        for name in names:
            self._gone(cluster, name)
        raise Cancelled(f"{key(context.stage, context.instance)} was cancelled; its Jobs are gone")

    def finish_gate(
        self, context: StageContext, gate: Gate, name: str, where: str = ""
    ) -> GateResult:
        """Wait for one gate Job, keep its log, and return its output and files.

        A cancelled stage deletes its Jobs. A Job whose pod will never run fails at once and
        is deleted, so its pod holds nothing on its node. Each read must find the Job of the
        uid the attempt created or adopted under `name`. A Job of another uid fails the gate,
        and its log is never read.
        """
        cluster = self.cluster(context)
        here = where or gate.node or "cluster"
        limit = self.limited(JOB_SECONDS[gate.kind]) + GRACE_SECONDS
        deadline = self.clock() + limit
        while True:
            if getattr(context, "cancelled", False):
                self._cancel(context, cluster)
            # An API outage while the Job runs is waited out for as long as the Job may run.
            job = self._patient(name, limit, lambda: cluster.get(JOB, name))
            if job is None:
                raise GateFailed(
                    here, f"Job {name}", 4, "the Job is gone before it finished", context.directory
                )
            if replaced := self.replaced(name, job):
                raise GateFailed(here, f"Job {name}", 4, replaced, context.directory)
            conditions = _conditions(job)
            done = [c for t, c in conditions.items() if t in ("Complete", "Failed")]
            if any(c.get("status") == "True" for c in done):
                break
            pods = self._patient(name, limit, functools.partial(self.job_pods, cluster, job))
            for pod in pods:
                if cause := never_runs(pod, scheduled=False):
                    self.remove(cluster, JOB, name)
                    self._refused_for_old_pods(context, cluster, gate, name, pod, cause, deadline)
                    raise GateFailed(here, f"Job {name}", 4, cause, context.directory / "logs")
            if gate.node and (
                why := self._patient(
                    name, limit, functools.partial(self.node_lost, cluster, gate.node)
                )
            ):
                # The kubelet of a lost node neither starts the pod nor reports its end, so the
                # Job would wait out its whole time limit.
                self.remove(cluster, JOB, name)
                if gate.files:
                    self.remove(cluster, CONFIG_MAP, name)
                raise NodeLost(
                    f"Job {name} cannot run: node {gate.node} {why}; "
                    + (
                        self.node_gone(gate.node)
                        if why == GONE
                        else "the controller tries again once the node is Ready"
                    )
                )
            if self.clock() > deadline:
                self.check_limit()
                raise GateFailed(
                    here,
                    f"Job {name}",
                    124,
                    "did not finish within its time limit",
                    context.directory / "logs",
                )
            self.pause(POLL_SECONDS)
        failed = conditions.get("Failed", {}).get("status") == "True"
        if failed and conditions["Failed"].get("reason") == "DeadlineExceeded":
            # The Job controller ended its pods at the Job's deadline and left no log to read.
            # The Job ran out of time, as one whose image never pulled does. A Job started
            # within its stage's attempt with the stage's limit takes the stage past it too.
            self.check_limit()
            raise GateFailed(
                here,
                f"Job {name}",
                124,
                "did not finish within its time limit",
                context.directory / "logs",
            )
        pods = self._patient(name, limit, lambda: self.job_pods(cluster, job))
        pod = pods[-1] if pods else {}
        if failed and pod and (why := disrupted(pod)):
            # The Job starts another pod for a disruption its pod failure policy names. The Job
            # failed, so the cluster ended this pod in a way that policy does not name.
            self.remove(cluster, JOB, name)
            if gate.files:
                self._patient(name, limit, lambda: self.remove(cluster, CONFIG_MAP, name))
            raise Interrupted(f"Job {name}: {why}; the next pass runs the gate again")
        if failed and pod and (cause := never_runs(pod, scheduled=False)):
            self._refused_for_old_pods(context, cluster, gate, name, pod, cause, deadline)
            # A pod the kubelet refused ran nothing, so it has no log to read.
            output = ""
        else:
            output = self._patient(name, limit, lambda: self.job_log(cluster, job))
        log = context.directory / "logs" / f"{name}.log"
        log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # A Job's name comes back. Each controller pass numbers its live checks from the first
        # again, and a resumed attempt reads the Job it adopted. The log belongs to the Job just
        # read, so it replaces the one a previous Job of the name left.
        replace_private(log, output.encode())
        if gate.files:
            self._patient(name, limit, lambda: self.remove(cluster, CONFIG_MAP, name))
        if failed:
            terminated = (_container(pod, GATE_CONTAINER) or {}).get("state", {}).get("terminated")
            status = int((terminated or {}).get("exitCode", 4))
            reason = conditions["Failed"].get("message") or conditions["Failed"].get("reason", "")
            cause = failure_cause(output) or never_runs(pod, scheduled=False)
            raise GateFailed(
                here, f"Job {name}", status, cause or reason or f"exited {status}", log
            )
        files = {} if gate.plain else gate_files(output)
        return GateResult(name, log, output, files, pod)

    def old_pods(self, cluster: Cluster, node: str, pod: Mapping[str, Any]) -> list[str]:
        """Return the fleet's engine and gate pods, but `pod`, that are being deleted on `node`.

        Such a pod holds its node's resources, such as GPUs, until the kubelet ends it. The pods
        are found by their labels, since their StatefulSet or Job may be gone.
        """
        uid = (pod.get("metadata") or {}).get("uid")
        found = set()
        for component in (kubernetes_objects.ENGINE, kubernetes_objects.GATE):
            for other in cluster.list(POD, kubernetes_objects.labels(component)):
                meta = other.get("metadata") or {}
                on_node = (other.get("spec") or {}).get("nodeName") == node
                if on_node and meta.get("uid") != uid and meta.get("deletionTimestamp"):
                    found.add(str(meta.get("name")))
        return sorted(found)

    def _refused_for_old_pods(
        self,
        context: StageContext,
        cluster: Cluster,
        gate: Gate,
        name: str,
        pod: Mapping[str, Any],
        cause: str,
        deadline: float,
    ) -> None:
        """Interrupt a gate the kubelet refused for want of what the fleet's old pods still hold.

        A node that returns ends the pods deleted while it was lost only then, and refuses a new
        pod meanwhile with `OutOf<resource>`. The gate waits for them to go, within its own and
        its stage's limit, and the next pass runs it again. Without such a pod, now or as the Job
        was made, the refusal is a shortage, and this returns for the caller to fail the gate.
        """
        reason = str((pod.get("status") or {}).get("reason") or "")
        if not gate.node or not reason.startswith("OutOf"):
            return
        old = sorted({*self.old_pods(cluster, gate.node, pod), *self._old_pods.get(name, [])})
        if not old:
            return
        self.remove(cluster, JOB, name)
        if gate.files:
            self.remove(cluster, CONFIG_MAP, name)
        self.announce(
            f"Job {name}: {cause}; waiting for the fleet's pods {', '.join(old)}, which node "
            f"{gate.node} still ends, to go"
        )
        while left := self.old_pods(cluster, gate.node, pod):
            if why := self.node_lost(cluster, gate.node):
                raise NodeLost(
                    f"Job {name} cannot run: node {gate.node} {why}; "
                    + (
                        self.node_gone(gate.node)
                        if why == GONE
                        else "the controller tries again once the node is Ready"
                    )
                )
            if self.clock() > deadline:
                raise GateFailed(
                    gate.node,
                    f"Job {name}",
                    4,
                    f"{cause}; the fleet's pods {', '.join(left)} being deleted on node "
                    f"{gate.node} still hold it",
                    context.directory / "logs",
                )
            self.pause(POLL_SECONDS)
        raise Interrupted(
            f"Job {name}: {cause}, while the fleet's pods {', '.join(old)} being deleted on node "
            f"{gate.node} held its resources. They are gone, and the next pass runs the gate again"
        )

    def gates(
        self, context: StageContext, gates: Sequence[Gate], into: Path | None = None
    ) -> list[GateResult]:
        """Run gate Jobs together. Write each one's returned files under `into`."""
        names = self.start_gates(context, gates)
        results = [
            self.finish_gate(context, gate, name) for gate, name in zip(gates, names, strict=True)
        ]
        if isinstance(context, _LiveContext):
            # A live check's Jobs belong to no attempt, so none outlives its check.
            cluster = self.cluster(context)
            for name in names:
                self.remove(cluster, JOB, name)
        for result in results:
            remote.write(into or context.directory, result.files)
        return results

    def gate(self, context: StageContext, gate: Gate, into: Path | None = None) -> GateResult:
        return self.gates(context, [gate], into)[0]

    def narwhal_gate(
        self,
        context: StageContext,
        kind: str,
        script: str,
        returns: Mapping[str, str],
        files: Mapping[str, bytes] | None = None,
        **options: Any,
    ) -> GateResult:
        """Return a gate Job in the Narwhal image that runs `script` and returns `returns`."""
        archive = {kubernetes_gate.INPUTS: kubernetes_gate.pack(dict(files))} if files else {}
        command = _gate_command(inputs=bool(files), returns=returns, command=_shell(script))
        return self.gate(
            context, Gate(kind, context.instance or kind, command, files=archive, **options)
        )

    # access

    def access(self, context: StageContext) -> None:
        """Check the namespace holds the fleet and each engine's node offers the pods' resources.

        It records the inventory `discover` derives the topology from. The inventory holds the nodes
        the fleet names, else the Ready GPU nodes that match `nodeSelector`: all of them, or the
        first `nodeCount` by name.
        """
        cluster = self.cluster(context)
        problems = []
        found = cluster.get(FLEET, fleet_resource.NAME)
        uid = (found or {}).get("metadata", {}).get("uid")
        if found is None:
            problems.append(
                f"namespace {cluster.namespace} holds no {fleet_resource.KIND} "
                f"{fleet_resource.NAME}"
            )
        elif uid != self.env[FLEET_UID]:
            problems.append(
                f"the {fleet_resource.KIND} in {cluster.namespace} has uid {uid}, not "
                f"{self.env[FLEET_UID]}; the fleet was deleted and made again, so start a new run"
            )
        nodes = {}
        rdma = self.env.get(RDMA_RESOURCE, "")
        inventory: list[dict[str, Any]] = []
        named = engine_nodes(self.env)
        tolerated = tolerations(self.env)
        resource = self.env.get(GPU_RESOURCE) or ""
        if not resource:
            offering: list[Mapping[str, Any]]
            if named:
                got = [cluster.get(NODE, name) for name in dict.fromkeys(named.values())]
                offering = [entry for entry in got if entry is not None]
            else:
                offering, _ = selected_nodes(cluster.list(NODE), node_choice(self.env)[1])
            resource, problem = offered_gpu(offering)
            if problem:
                problems.append(problem)
        for role, name in named.items():
            node = cluster.get(NODE, name)
            if node is None:
                problems.append(
                    f"the cluster has no node {name} for {role}: take {role} out of "
                    "spec.engines.nodes, or bring the node back"
                )
                continue
            allocatable = node.get("status", {}).get("allocatable", {})
            nodes[role] = {"node": name, "allocatable": allocatable}
            if name not in [entry["node"] for entry in inventory]:
                inventory.append({"node": name, "allocatable": allocatable})
            if (
                not str(allocatable.get(resource, "0")).isdigit()
                or int(allocatable.get(resource, "0")) < 1
            ):
                problems.append(f"node {name} of {role} offers no {resource}")
            if rdma and not str(allocatable.get(rdma, "0")).strip("0"):
                problems.append(f"node {name} of {role} offers no {rdma}")
            # A taint Kubernetes sets for a node's condition passes, or the node is lost and
            # the stages that run there wait for it.
            taints = [
                taint
                for taint in topology.untolerated(node, [resource, rdma], tolerated)
                if not taint.startswith(topology.CONDITION_TAINTS)
            ]
            if taints:
                one = len(taints) == 1
                problems.append(
                    f"node {name} of {role} {topology.tainted(taints)}: remove the "
                    f"{'taint' if one else 'taints'}, or place {role} on another node, or "
                    f"tolerate {'it' if one else 'them'} in spec.engines.tolerations"
                )
        if not named:
            # The inventory discover derives the engines from: every Ready, schedulable node
            # that offers the GPU resource and matches the selector, or the first of them.
            count, selector = node_choice(self.env)
            listed = cluster.list(NODE)
            matching, skipped = selected_nodes(listed, selector)
            try:
                machines, unusable = topology.node_machines(matching, (), resource, tolerated)
            except ValueError as error:
                problems.append(
                    f"{error} that matches spec.engines.nodeSelector" if selector else str(error)
                )
                machines, unusable = [], []
            skipped += unusable
            if count is not None and machines and len(machines) < count:
                one = len(machines) == 1
                nodes_that = "node that offers" if one else "nodes that offer"
                matches = f" and {'matches' if one else 'match'} spec.engines.nodeSelector"
                problems.append(
                    f"spec.engines.nodeCount is {count}, but the cluster has only "
                    f"{len(machines)} Ready, schedulable {nodes_that} {resource}"
                    + (matches if selector else "")
                    + f": {', '.join(machine.name for machine in machines)}"
                )
            elif count is not None:
                skipped += [
                    f"node {m.name} is beyond spec.engines.nodeCount" for m in machines[count:]
                ]
                machines = machines[:count]
            by_name = {str(node["metadata"]["name"]): node for node in listed}
            for machine in machines:
                allocatable = (by_name[machine.name].get("status") or {}).get("allocatable") or {}
                inventory.append({"node": machine.name, "allocatable": allocatable})
            for line in skipped:
                self.announce(f"access: skipped {line}")
        _private(
            context.directory / "access.json",
            {
                "namespace": cluster.namespace,
                "fleet": {"name": fleet_resource.NAME, "uid": uid},
                "nodes": nodes,
                "inventory": inventory,
                "gpu_resource": resource,
            },
        )
        if problems:
            raise GateFailed(
                "cluster", "access", 1, "; ".join(problems), context.directory / "access.json"
            )

    # model

    def model(self, context: StageContext) -> None:
        """Fetch the checkpoint into the model volume with one model Job.

        A hostPath volume, which each node holds apart, takes one Job on each engine node. The Job
        runs the controller's image as the controller's user and is the one workload that mounts the
        model volume read-write. It reads the token from the Secret the fleet names. A volume that
        already holds the tree is kept.
        """
        found = model_source(self.env)
        assert found is not None
        volume = json.loads(self.env[MODEL_VOLUME])
        expected = discovery.expected_tree(self.env, 1)
        request = {"tree_sha256": expected, "source": model_fetch.source_fields(found)}
        nodes: list[str | None] = [None]
        if "hostPath" in volume:
            nodes = [*sorted(self.inventory())]
        archive = {
            kubernetes_gate.INPUTS: kubernetes_gate.pack(
                {"model.json": json.dumps(request).encode()}
            )
        }
        gates = []
        for index, node in enumerate(nodes):
            out = f"/tmp/narwhal-out/staged-{index}.json"
            command = [
                "python",
                "-m",
                "narwhal.deployment.model_fetch",
                "volume",
                "--spec",
                "/tmp/narwhal-in/model.json",
                "--root",
                MODEL,
                "--out",
                out,
            ]
            gates.append(
                Gate(
                    "model-fetch",
                    node or "model",
                    _gate_command(
                        inputs=True, returns={f"staged-{index}.json": out}, command=command
                    ),
                    node=node,
                    files=archive,
                    model_volume=volume,
                    model_writes=True,
                )
            )
        results = self.gates(context, gates)
        for result in results:
            for name, data in result.files.items():
                staged = gate_json(result, data, name)
                self.announce(f"model: {staged['action']} the checkpoint {staged['tree_sha256']}")

    # discover

    def _discovery_gates(self, role: str) -> tuple[Gate, Gate, dict[str, Any]]:
        """Return the inspection Job of `role`'s node, its interface probe Job and inputs.

        Every engine of a node takes the same inputs, so its first engine's Job inspects the node
        for all of them.
        """
        env = self.topology_env()
        n = _node(role)
        node = self.node(role)
        engine = engine_backend(env.get("NARWHAL_ENGINE_BACKEND")).engine_launcher()
        packages = engine.image_packages
        if discovery.model_file(env, n, MODEL) is not None:
            if not isinstance(engine, ModelFormats):
                raise ValueError(
                    f"{role}: this engine serves a model directory; unset NARWHAL_MODEL_PATH"
                )
            if engine.model_file_packages:
                packages += "|" + engine.model_file_packages
        # The Job's own variables that the runner sets, which the image's environment is not.
        job_env = [API_KEY_ENV] if env.get(API_KEY_SECRET_ENV) else []
        selected = {
            "image": discovery.value(env, n, "ENGINE_IMAGE"),
            "model_dir": MODEL,
            # The engine image mounts only the Job's keep directory of the state volume.
            "run_dir": kubernetes_objects.KEEP_MOUNT,
            "environment_prefixes": engine.environment_prefixes,
            "managed_environment": sorted(engine.managed_environment),
            "job_environment": job_env,
            "packages": packages,
        }
        # Discovery inspects every GPU the node offers, as an SSH host shows them all.
        count = str(self.inventory()[node][self.gpu_resource()])
        script = (
            "mkdir -p /tmp/narwhal-out\n"
            f"python3 {INPUT}/probe.py < {INPUT}/inputs.json > /tmp/narwhal-out/observed.json\n"
            f"python3 {INPUT}/checkpoint.py < {INPUT}/inputs.json "
            "> /tmp/narwhal-out/checkpoint.json\n"
        )
        command = [
            "python3",
            f"{INPUT}/gate.py",
            "run",
            "--return",
            "observed.json=/tmp/narwhal-out/observed.json",
            "--return",
            "checkpoint.json=/tmp/narwhal-out/checkpoint.json",
            "--return",
            f"model-config.json={MODEL}/config.json",
            "--",
            *_shell(script),
        ]
        files = {
            "probe.py": POD_PROBE.encode(),
            "checkpoint.py": Path(checkpoint_manifest.__file__).read_bytes(),
            "gate.py": Path(kubernetes_gate.__file__).read_bytes(),
            "inputs.json": json.dumps(selected).encode(),
        }
        inspect_gate = Gate(
            "discovery",
            role,
            command,
            node=node,
            files=files,
            resources={self.gpu_resource(): count},
            image=str(selected["image"]),
            runtime_class=env.get(RUNTIME_CLASS) or None,
            model_volume=json.loads(env[MODEL_VOLUME]),
        )
        interfaces = Gate(
            "fabric-probe",
            f"{role}-interfaces",
            _shell(
                interface_script(
                    env.get(FABRIC_IMAGE_ENV, ""),
                    discovery.rdma_ports(env, n),
                )
            ),
            node=node,
            host_network=True,
            plain=True,
        )
        return inspect_gate, interfaces, selected

    def stop_engines(self, cluster: Cluster, stopped: Callable[[], None] | None = None) -> bool:
        """Delete the engine StatefulSet, wait for its pods to go, and return whether any ran.

        Discovery's Jobs take every GPU of their nodes, which running engine pods hold, so
        `discover` stops the engines first. `install` and `engine-start` start them again.
        `stopped` runs once the StatefulSet is deleted, before the wait for its pods, so a wait
        that fails still leaves the record that the engines no longer serve.
        """
        component = {kubernetes_objects.COMPONENT_LABEL: kubernetes_objects.ENGINE}
        pods = {
            pod["metadata"]["uid"]
            for pod in cluster.list(POD, component)
            if self.controls(cluster, pod)
        }
        sets = [
            item["metadata"]["name"]
            for item in cluster.list(STATEFUL_SET, component)
            if controlled(self.owner(), item)
        ]
        if not pods and not sets:
            return False
        self.announce("discover: stopping the engines, whose pods hold the GPUs it inspects")
        # The garbage collector deletes the pods with their StatefulSet.
        for name in sets:
            self.remove(cluster, STATEFUL_SET, name)
        if stopped is not None:
            stopped()
        self._wait_gone(
            "the engine pods",
            lambda: any(pod["metadata"].get("uid") in pods for pod in cluster.list(POD, component)),
        )
        return True

    def _engines_down(self, context: StageContext, cluster: Cluster) -> bool:
        """Return whether an attempt of `discover` stopped the engines and none runs."""
        attempts = context.directory.parent.glob(f"attempt-*/{ENGINES_STOPPED_FILE}")
        if not any(path.is_file() for path in attempts):
            return False
        component = {kubernetes_objects.COMPONENT_LABEL: kubernetes_objects.ENGINE}
        # A pod that is being deleted serves nothing, even while a lost node keeps it listed.
        return not any(
            self.controls(cluster, pod) and not pod["metadata"].get("deletionTimestamp")
            for pod in cluster.list(POD, component)
        )

    def discover(self, context: StageContext) -> Outcome:
        cluster = self.cluster(context)
        try:
            return self._discover(context, cluster)
        except (Interrupted, Cancelled):
            raise
        except Exception as error:
            try:
                down = self._engines_down(context, cluster)
            except KubernetesError:
                down = (context.directory / ENGINES_STOPPED_FILE).is_file()
            if not down:
                raise
            raise EnginesStopped(error) from error

    def _nodes_hold(self, cluster: Cluster, nodes: Sequence[str]) -> None:
        """Raise `NodeLost` unless every node `discover` inspects is in the cluster and Ready.

        `discover` runs a Job on each engine node and stops the engines first, so with a node
        that is not Ready it stops nothing and the engines on the other nodes keep serving. The
        same holds for a lost node that still holds an engine pod. A node gone from the cluster
        makes the inventory `access` took stale, and the record of that reruns `access` at the
        next pass.
        """
        found = {name: cluster.get(NODE, name) for name in nodes}
        gone = sorted(name for name, node in found.items() if node is None)
        named = bool(engine_nodes(self.env))
        if gone:
            self.inventory_stale(gone)
            one = len(gone) == 1
            raise NodeLost(
                f"discover cannot run: {'node' if one else 'nodes'} {', '.join(gone)} "
                f"{'is' if one else 'are'} gone from the cluster. It stopped no engine, and "
                + self.access_again()
            )
        lost = {name: why for name, node in found.items() if (why := node_not_ready(node))}
        # An engine pod on a lost node stays Terminating until the node returns or its Node
        # object is deleted. The stop could not finish, so such a node holds discover too, even when
        # the fleet places no engine there.
        component = {kubernetes_objects.COMPONENT_LABEL: kubernetes_objects.ENGINE}
        for pod in cluster.list(POD, component):
            name = (pod.get("spec") or {}).get("nodeName")
            if not name or name in found or name in lost or not self.controls(cluster, pod):
                continue
            node = cluster.get(NODE, name)
            if node is not None and (why := node_not_ready(node)):
                lost[name] = f"{why} and holds the engine pod {pod['metadata']['name']}"
        if lost:
            leave = "delete its Node object once you know the node is off"
            if named:
                leave += ", and take its engines out of spec.engines.nodes"
            raise NodeLost(
                "discover cannot run: "
                + "; ".join(f"node {name} {why}" for name, why in sorted(lost.items()))
                + ". It inspects every engine node and stops the fleet's engines to do it, and "
                "an engine pod on a lost node cannot be deleted, so it stopped none, and the "
                "controller tries again once every node is Ready. For a node that will not "
                f"return, {leave}"
            )

    def inventory_stale(self, gone: Sequence[str]) -> None:
        """Record that the nodes `gone` left the inventory `access` took, so it runs again.

        The record joins the `cluster` input of the next pass. Nodes an earlier record of the same
        inventory names stay in it.
        """
        access = self.recorded("access").relative_to(self.directory).as_posix()
        recorded = stale_inventory(self.directory) or {}
        if recorded.get("access") == access and isinstance(recorded.get("gone"), list):
            gone = [*gone, *map(str, recorded["gone"])]
        record = {"access": access, "gone": sorted(set(gone))}
        if record != recorded:
            _private(self.directory / STALE_INVENTORY_FILE, record)

    def access_again(self) -> str:
        """Return what the pass after a node left the cluster does, as the end of a message."""
        return "the next pass runs access again, which " + (
            "fails until spec.engines.nodes names only nodes the cluster has"
            if engine_nodes(self.env)
            else "takes the Ready GPU nodes the cluster has now"
        )

    def node_gone(self, node: str) -> str:
        """Record that `node` left the cluster, and return what the next pass does about it.

        Before `access` passed there is no inventory to mark, and the next pass runs it anyway.
        """
        try:
            self.inventory_stale([node])
        except ValueError:
            return "the next pass runs access"
        return self.access_again()

    def gpu_resource(self) -> str:
        """Return the GPU resource the engine pods request."""
        return self.env.get(GPU_RESOURCE) or str(
            _json(self.recorded("access") / "access.json")["gpu_resource"]
        )

    def inventory(self) -> dict[str, dict[str, Any]]:
        """Each node of the inventory `access` recorded, with what it can allocate."""
        recorded = _json(self.recorded("access") / "access.json")
        found = {entry["node"]: entry["allocatable"] for entry in recorded.get("inventory", [])}
        # An access record without an inventory names the engines' nodes alone.
        for entry in recorded["nodes"].values():
            found.setdefault(entry["node"], entry["allocatable"])
        return found

    def _layout(self) -> tuple[list[topology.Machine], list[topology.Engine], str]:
        """Return the machines of the inventory `access` recorded and the engines on them.

        These are the engines the fleet places, or as many as each node's GPUs hold at
        `gpusPerEngine`, or the layout that keeps the fleet serving through a node loss where the
        GPUs allow.
        """
        env = self.env
        resource = self.gpu_resource()
        machines = [
            topology.Machine(
                name,
                f"node {name}",
                [str(index) for index in range(int(str(allocatable.get(resource, "0"))))],
                gpu_resource=resource,
            )
            for name, allocatable in self.inventory().items()
        ]
        named = engine_nodes(env)
        per_engine = topology.gpus_per_engine(env)
        if not named and per_engine is not None:
            try:
                engines, why = topology.layout_by_gpus(machines, per_engine)
            except ValueError as error:
                raise ValueError(f"spec.engines.gpusPerEngine {per_engine}: {error}") from None
            return machines, engines, why
        if not named:
            engines, why = topology.layout(machines, node_loss=True)
            return machines, engines, why
        index = {machine.name: at for at, machine in enumerate(machines)}
        engines = topology.assign(machines, [index[node] for node in named.values()], per_engine)
        return machines, engines, "the engines spec.engines.nodes places"

    def _derive(
        self,
        machines: Sequence[topology.Machine],
        engines: Sequence[topology.Engine],
        observed: Mapping[str, Mapping[str, Any]],
    ) -> tuple[topology.Derived, str]:
        """Return each engine's node, GPU IDs, ports, URLs, interface, transport and RDMA port.

        Only values the fleet sets none of are derived. They come from each node's interface probe,
        `observed` by node. The result also holds why the engines take their transport.
        """
        env = self.env
        for machine in machines:
            topology.network(machine, observed.get(machine.name, {}), True)

        def lacking(machine: topology.Machine) -> str:
            if not env.get(RDMA_RESOURCE):
                return "the fleet names no engines.resources.rdma"
            return topology.no_hca(machine)

        chosen, reason = topology.transport(env, machines, engines, lacking=lacking)
        if chosen != topology.RDMA:
            for machine in machines:
                topology.network(machine, observed.get(machine.name, {}), False)
        derived = topology.derive(env, machines, engines, node_variable="KUBERNETES_NODE")
        namespace = env[NAMESPACE]
        for engine in engines:
            n = engine.n
            merged = {**env, **derived.values}
            host = f"engine-{n}.{fleet_resource.ENGINE_SERVICE}.{namespace}.svc"
            port = discovery.value(merged, n, "ENGINE_PORT")
            attest = discovery.value(merged, n, "ATTEST_PORT")
            derived.put(env, n, "URL", f"http://{host}:{port}", "the engine's Service and port")
            derived.put(
                env,
                n,
                "ATTESTATION_URL",
                f"http://{host}:{attest}{fleet_resource.ATTESTATION_PATH}",
                "the engine's Service and attestation port",
            )
        merged = {**env, **derived.values}
        nodes = engine_nodes(merged)
        problems = [*port_problems(merged, nodes), *transport_problems(merged, nodes)]
        if problems:
            raise ValueError("; ".join(fleet_resource.fleet_terms(p) for p in problems))
        return derived, f"the engines send KV over {chosen}: {reason}"

    def _discover(self, context: StageContext, cluster: Cluster) -> Outcome:
        """Derive the topology and inspect each engine's node.

        The layout, GPU IDs and ports come from the inventory before any Job runs. The interface,
        HCA port and transport come from the interface probes.
        """
        machines, engines, why = self._layout()
        derived, _ = self._derive(machines, engines, {})
        self._topology = derived.written()
        roles = self.engines()
        # One inspection Job for each node, which its engines share, and one interface probe for
        # each engine. Two Jobs that each take every GPU of one node could not both run.
        by_node: dict[str, list[str]] = {}
        for role in roles:
            by_node.setdefault(self.node(role), []).append(role)
        pending = {role: self._discovery_gates(role) for role in roles}
        gates: list[Gate] = []
        for node_roles in by_node.values():
            gates.append(pending[node_roles[0]][0])
            gates.extend(pending[role][1] for role in node_roles)

        def stop() -> None:
            # Only once every Job is built: a fleet whose Jobs cannot be built keeps serving.
            marker = context.directory / ENGINES_STOPPED_FILE

            def stopped() -> None:
                if not marker.exists():
                    _private(marker, {"at": self.clock(), "wall": _wall()})

            self.stop_engines(cluster, stopped)

        # Nothing that serves is stopped for an inspection that cannot finish.
        self._nodes_hold(cluster, list(by_node))
        finished = self._discovery_jobs(context, cluster, gates, stop)
        results: dict[str, tuple[GateResult, GateResult]] = {}
        at = 0
        for node_roles in by_node.values():
            inspected = finished[at]
            for offset, role in enumerate(node_roles, start=1):
                results[role] = (inspected, finished[at + offset])
            at += 1 + len(node_roles)
        for role in roles:
            remote.write(context.directory / "inspection" / role, results[role][0].files)
        # Each node's interfaces, routes and HCA ports, from the first interface probe there.
        probed: dict[str, dict[str, Any]] = {}
        for role in roles:
            node, output = self.node(role), results[role][1].output
            if node not in probed and topology.NODE_PROBE_DONE in output.splitlines():
                probed[node] = topology.node_observation(output)
        derived, transport = self._derive(machines, engines, probed)
        # The engines whose tree the fleet leaves to discover, and the tree pinned for them.
        unpinned = [
            r for r in roles if not discovery.value(self.env, _node(r), "MODEL_TREE_SHA256")
        ]
        if unpinned:
            trees = {
                role: str(
                    gate_json(
                        results[role][0],
                        results[role][0].files["checkpoint.json"],
                        "checkpoint.json",
                        self.node(role),
                    ).get("model_tree_sha256", "")
                )
                for role in unpinned
            }
            tree = self.tree_to_pin(trees)
            for role in unpinned:
                derived.put(self.env, _node(role), "MODEL_TREE_SHA256", tree, PINNED_TREE)
        self._topology = derived.written()
        self.announce(f"discover: {why}; {transport}")
        env = self.topology_env()
        if missing := [r for r in roles if not discovery.value(env, _node(r), "FABRIC_INTERFACE")]:
            raise ValueError(
                f"{', '.join(missing)}: discovery found no single global address on the "
                "default route's interface of its node; set spec.engines.fabricInterface, or "
                "fabricInterface in the engine's entry of spec.engines.nodes"
            )
        _private(context.directory / "inspection" / "topology.json", derived.record())
        observations: dict[str, dict] = {}
        checkpoints: dict[str, dict] = {}
        for role in roles:
            inspected, interfaces = results[role]
            node = self.node(role)
            observed = gate_json(inspected, inspected.files["observed.json"], "observed.json", node)
            checkpoint = gate_json(
                inspected, inspected.files["checkpoint.json"], "checkpoint.json", node
            )
            status = _container(inspected.pod, GATE_CONTAINER) or {}
            image = pending[role][2]["image"]
            image_id = str(status.get("imageID", ""))
            if not image_id.endswith("@" + image.rpartition("@")[2]):
                raise GateFailed(
                    self.node(role),
                    f"{role} discovery",
                    1,
                    f"the Job ran image {image_id or 'unknown'}, not {image}",
                    inspected.log,
                )
            lines = dict(
                line.split(" ", 1)
                for line in interfaces.output.splitlines()
                if line.startswith("narwhal-interfaces ")
            )
            self._ports_free(role, interfaces)
            readings = hca_readings(interfaces.output)
            ports = discovery.rdma_ports(env, _node(role))
            observed["hca_counters"] = {port: readings[port] for port in ports if port in readings}
            # The probe lists every interface of the node. The engine's fabric interface is the one
            # its KV takes.
            interface = discovery.value(env, _node(role), "FABRIC_INTERFACE")
            listed = gate_json(
                interfaces, lines.get("narwhal-interfaces", "[]"), "interface list", node
            )
            observed.update(
                hostname=self.node(role),
                image_id=image,
                interfaces=[
                    entry
                    for entry in listed
                    if isinstance(entry, Mapping) and entry.get("ifname") == interface
                ],
                model_tree_sha256=checkpoint["model_tree_sha256"],
                model_file_count=checkpoint["file_count"],
            )
            relative = discovery.model_file(env, _node(role), MODEL)
            if relative is not None:
                files = {row["path"]: row["sha256"] for row in checkpoint["files"]}
                if relative not in files:
                    raise ValueError(
                        f"{role}: NARWHAL_MODEL_PATH names no file in the model volume"
                    )
                observed.update(model_file=relative, model_file_sha256=files[relative])
            if checkpoint["model_tree_sha256"] != discovery.expected_tree(env, _node(role)):
                raise GateFailed(
                    self.node(role),
                    f"{role} checkpoint",
                    1,
                    f"checkpoint tree digest {checkpoint['model_tree_sha256']} differs from "
                    + (
                        f"{discovery.expected_tree(env, _node(role))}, the tree the first "
                        "discover pinned in status.model.treeSha256; set "
                        "spec.engines.model.treeSha256 to accept another tree"
                        if role in unpinned
                        else "NARWHAL_MODEL_TREE_SHA256"
                    ),
                    inspected.log,
                )
            observations[role] = observed
            checkpoints[role] = checkpoint
            _private(context.directory / "inspection" / f"{role}.json", observed)
            _private(context.directory / "inspection" / f"{role}-checkpoint.json", checkpoint)
        self._write_records(context, observations)
        values = derived.written()
        if not self.env.get(GPU_RESOURCE):
            # The resource the nodes offered, which the engine pods then request.
            values[GPU_RESOURCE] = self.gpu_resource()
        write_environment(context.directory / "config" / TOPOLOGY_ENV, values)
        if unpinned:
            # Pinned last, once every check holds: a discover that fails leaves no pin.
            self.pin_tree(tree)
        return Outcome({"topology": derived.product()})

    def pinned_tree(self) -> str | None:
        """Return the tree the first discover of this run directory pinned, or None before it."""
        try:
            found = _json(self.directory / TREE_PIN_FILE)
        except FileNotFoundError:
            return None
        tree = found.get("tree_sha256") if isinstance(found, dict) else None
        if not isinstance(tree, str) or not HEX64.fullmatch(tree):
            raise ValueError(f"{self.directory / TREE_PIN_FILE} holds no tree digest")
        return tree

    def tree_to_pin(self, trees: Mapping[str, str]) -> str:
        """Return the tree the engines of `trees` must hold.

        `trees` maps each engine to its checkpoint tree digest. The tree is the one pinned already,
        else the one they all hold, which `pin_tree` pins once `discover` passes. Raises
        `ValueError` when the engines hold different trees.
        """
        pinned = self.pinned_tree()
        if pinned is not None:
            return pinned
        found = set(trees.values())
        if len(found) != 1 or not HEX64.fullmatch(next(iter(found))):
            listed = "; ".join(f"{role} {tree}" for role, tree in sorted(trees.items()))
            raise ValueError(
                "the engine nodes hold different checkpoint trees, so discover pins none: "
                f"{listed}; stage one tree on every node, or set spec.engines.model.treeSha256"
            )
        return found.pop()

    def pin_tree(self, tree: str) -> None:
        """Pin `tree` in the run directory unless a tree is pinned already.

        A later discover of the fleet then refuses a tree that changed.
        """
        if self.pinned_tree() is not None:
            return
        _private(self.directory / TREE_PIN_FILE, {"tree_sha256": tree, "at": self.clock()})
        self.announce(f"discover: pinned the checkpoint tree {tree}")

    def _discovery_jobs(
        self,
        context: StageContext,
        cluster: Cluster,
        gates: Sequence[Gate],
        before: Callable[[], None],
    ) -> list[GateResult]:
        """Run discovery's Jobs and return their results.

        Some failures pass by themselves, such as an image pull or a node that did not run the
        Job in time. After one, the stage's Jobs start again, up to DISCOVERY_TRIES times within the
        stage's time limit.
        """
        budget = stage_seconds(self.env, "discover")
        started = self.clock()
        for attempt in range(1, DISCOVERY_TRIES + 1):
            names = self.start_gates(context, gates, before if attempt == 1 else None)
            try:
                return [
                    self._discovery_result(context, gate, name)
                    for gate, name in zip(gates, names, strict=True)
                ]
            except GateFailed as error:
                if not transient(error) or attempt == DISCOVERY_TRIES:
                    raise
                if budget is not None and self.clock() - started >= budget:
                    raise
                for name in names:
                    self.remove(cluster, JOB, name)
                    self.remove(cluster, CONFIG_MAP, name)
                for name in names:
                    self._gone(cluster, name)
                self.announce(f"discover: {error}; starting its Jobs again ({attempt + 1})")
        raise AssertionError("unreachable")

    def _discovery_result(self, context: StageContext, gate: Gate, name: str) -> GateResult:
        try:
            return self.finish_gate(context, gate, name)
        except GateFailed as error:
            resource = self.gpu_resource()
            if gate.kind != "discovery" or f"OutOf{resource}" not in str(error):
                raise
            # The fleet's own engines are gone, so another workload holds the node's GPUs.
            raise GateFailed(
                gate.node or "cluster",
                f"Job {name}",
                4,
                f"the kubelet on {gate.node} refused the pod: OutOf{resource}: the node has "
                f"fewer {resource} free than it offers, so another workload holds some, such "
                "as another fleet's engines. Run one fleet on each GPU node",
                context.directory / "logs",
            ) from error

    def _ports_free(self, role: str, probe: GateResult) -> None:
        """Fail when a port `role`'s engine binds is already in use on its node's host network.

        The fleet's own engines are stopped, so another workload holds it, such as another fleet's
        engines.
        """
        lines = probe.output.splitlines()
        if LISTENING_DONE not in lines:
            raise GateFailed(
                self.node(role),
                f"{role} interface probe",
                4,
                "the probe did not report the node's listening ports",
                probe.log,
            )
        listening = {
            int(match[1], 16)
            for line in lines
            if (match := re.fullmatch(rf"{LISTENING} ([0-9A-Fa-f]{{1,4}})", line))
        }
        n = _node(role)
        env = self.topology_env()
        wanted: dict[str, range] = {}
        for name, what in _ENGINE_PORTS:
            bound = int(discovery.value(env, n, name))
            wanted[what] = range(bound, bound + 1)
        low, high = discovery.value(env, n, "UCX_TCP_PORT_RANGE").split("-")
        wanted["UCX TCP port range"] = range(int(low), int(high) + 1)
        busy = [
            f"its {what} {', '.join(str(port) for port in sorted(listening & set(span)))}"
            for what, span in wanted.items()
            if listening & set(span)
        ]
        if busy:
            raise GateFailed(
                self.node(role),
                f"{role} interface probe",
                1,
                f"{role}: {'; '.join(busy)} already in use on node {self.node(role)}, by "
                "another workload such as another fleet's engines. Run one fleet on each GPU "
                "node, or give this engine other ports",
                probe.log,
            )

    def hosts(self) -> list[Host]:
        """One host for each engine node, holding its engine roles, as the fabric reads them."""
        grouped: dict[str, list[str]] = {}
        for role, node in engine_nodes(self.topology_env()).items():
            grouped.setdefault(node, []).append(role)
        return [Host(node, NAMESPACE, None, tuple(roles)) for node, roles in grouped.items()]

    def _write_records(self, context: StageContext, observations: dict[str, dict]) -> None:
        """Write the fleet, launch records and role files discovery derives, as `package` does."""
        env = self.topology_env()
        hosts = self.hosts()
        out = context.directory / "inspection"
        for line in discovery.check_hca_counters(hosts, env, observations):
            self.announce(f"discover: {line}")
        fleet, launches, sources, derived = discovery.build_records(hosts, env, observations, out)
        config = context.directory / "config"
        config.mkdir(mode=0o700)
        stage_env = {**env, **derived}
        revision = env[SIDECAR_IMAGE_ENV].rpartition("@sha256:")[2]
        if env.get(API_KEY_SECRET_ENV):
            # The routers and the Jobs that call engines hold the key in this variable, from the
            # Secret. No file the runner writes holds it.
            fleet.setdefault("engine", {})["engine_api_key_env"] = API_KEY_ENV
        engine = launcher(fleet.get("engine", {}).get("backend"))
        selected = {}
        for role in launches["engines"]:
            selected[role] = select_values(
                "engine", _node(role), fleet, stage_env, by_reference=True
            )
            selected[role]["NARWHAL_DEPLOYMENT_REVISION"] = revision
        for role, entry in launches["engines"].items():
            # Engine pods share no IPC namespace. KV between ucx_tcp pods therefore takes the GPU
            # runtime's copy transport, never the GPU IPC that an SSH host's ucx_tcp engines use.
            if entry["transfer"]["transport"] == "ucx_tcp":
                entry["transfer"]["gpu_tls"] = gpu_transport(
                    role, entry["transfer"], entry["gpu_visibility_env"], pod=True
                )
        _private(config / "engine-launch.json", launches)
        records = load_launches(config / "engine-launch.json", list(selected), selected)
        check_hardware(fleet, records)
        snapshots = {helper.name: helper.source.read_bytes() for helper in helpers(engine)}
        for helper in helpers(engine):
            for role in selected:
                selected[role][helper.sha256_env] = hashlib.sha256(
                    snapshots[helper.name]
                ).hexdigest()
        router = select_values("router", None, fleet, stage_env, by_reference=True)
        package = context.directory / "package"
        for host in hosts:
            folder = package / host.id
            folder.mkdir(mode=0o700, parents=True)
            for role in host.roles:
                write_environment(folder / f".env.{role}", selected[role])
                _private(folder / f"engine-launch.{role}.json", records[role])
            for name, content in snapshots.items():
                write_private(folder / name, content)
        _private(package / "profiling-limits.json", profiling_limits(records, fleet))
        # The cluster's fleet names each engine's URL itself: no router file resolves them.
        resolved = copy.deepcopy(fleet)
        for entry in resolved["engines"]:
            for name in ("url", "attestation_url"):
                reference = re.fullmatch(r"\$\{([^}]+)\}", entry.get(name, ""))
                if reference:
                    entry[name] = router[reference[1]]
        _private(config / "fleet.json", fleet)
        _private(package / "fleet.json", resolved)
        _private(config / "engine-launch.sources.json", sources)
        write_environment(config / "deployment.env", {**(self._topology or {}), **derived})

    # engine-prepare

    def job_env(
        self,
        role_env: Mapping[str, str],
        *,
        credential: bool,
        extra: Mapping[str, str] | None = None,
    ) -> bytes:
        """Return a role file for a Job's inputs ConfigMap, which holds no secret.

        With `credential`, for a Job that calls engines, `NARWHAL_ENGINE_API_KEY` comes from the
        Job's own variable, which its Secret sets. Without `credential`, the file names no key.
        """
        fleet = _json(self.package() / "fleet.json")
        key = fleet.get("engine", {}).get("engine_api_key_env")
        values = {**role_env, **(extra or {})}
        lines = [
            f"export {name}={shlex.quote(value)}\n"
            for name, value in sorted(values.items())
            if name not in (key, "NARWHAL_ENGINE_API_KEY")
        ]
        if credential and key:
            lines.append(f'export NARWHAL_ENGINE_API_KEY="${{{key}:?the Job has no {key}}}"\n')
        return "".join(lines).encode()

    def engine_prepare(self, context: StageContext) -> Outcome:
        role = context.instance
        package = self.package()
        host = self.node(role)
        role_env = read_environment(package / host / f".env.{role}")
        # The launch names the engines' Secret and reads none: preparing calls no engine.
        pod_inputs = {name: self.env[name] for name in POD_INPUTS if self.env.get(name)}
        # The pods request the fleet's GPU resource, or the one access found the nodes offer.
        pod_inputs[GPU_RESOURCE] = self.gpu_resource()
        files = {
            ".env": self.job_env(role_env, credential=False, extra=pod_inputs),
            f"config/engine-launch.{role}.json": (
                package / host / f"engine-launch.{role}.json"
            ).read_bytes(),
        }
        engine = launcher(
            json.loads(files[f"config/engine-launch.{role}.json"]).get("runtime", {}).get("backend")
        )
        for helper in helpers(engine):
            files[f"{HELPER_DIRECTORY}/{helper.name}"] = (package / host / helper.name).read_bytes()
        script = (
            "cd /tmp/narwhal-in\nset -a\n. ./.env\nset +a\n"
            "narwhal-engine prepare --backend kubernetes --out /tmp/narwhal-launch\n"
        )
        self.narwhal_gate(
            context,
            "prepare",
            script,
            {"launch/": "/tmp/narwhal-launch"},
            files,
            node=host,
            model_volume=json.loads(self.env[MODEL_VOLUME]),
        )
        launch = context.directory / "launch"
        return Outcome(
            {
                "launch": {
                    "plan_sha256": _digest(launch / "launch.json"),
                    "manifests_sha256": _digest(launch / "kubernetes.json"),
                }
            }
        )

    # install

    def engine_objects(self) -> list[dict[str, Any]]:
        """Return the engines' hook ConfigMaps, Service and StatefulSet.

        They come from every prepared launch. The gate is the placement gate.
        """
        values = engine_set.statefulset_values(list(self.launches().values()))
        roles = [f"engine-{n}" for n in range(1, int(values["count"]) + 1)]
        return kubernetes_objects.engines(self.fleet(), values, self.placement(roles))

    def install(self, context: StageContext) -> None:
        """Apply the engines' objects, then delete the engine objects the fleet does not hold.

        A hook ConfigMap a running engine pod mounts stays until engine-start replaces the pod,
        which keeps the spec it started with.
        """
        cluster = self.cluster(context)
        desired = self.engine_objects()
        _private(context.directory / "objects.json", _redacted(desired))
        for document in desired:
            self.apply(cluster, document)
        component = {kubernetes_objects.COMPONENT_LABEL: kubernetes_objects.ENGINE}
        live = [
            item
            for kind in (STATEFUL_SET, SERVICE, CONFIG_MAP)
            for item in cluster.list(kind, component)
        ]
        pods = cluster.list(POD, component)
        for deletion in kubernetes_objects.prune(self.owner(), desired, live, pods):
            self.remove(cluster, KINDS[deletion.kind], deletion.name)
        statefulset = cluster.get(STATEFUL_SET, engine_set.STATEFULSET) or {}
        _private(context.directory / "statefulset.json", statefulset.get("status", {}))

    # engine-start

    def engine_start(self, context: StageContext) -> Outcome:
        role = context.instance
        cluster = self.cluster(context)
        launch = context.product("launch", role)
        previous = context.previous
        recorded = (previous or {}).get("products", {}).get("engine_identity") if previous else None
        pod = cluster.get(POD, role)
        statefulset = self._observed_engines(context)
        revision = statefulset.get("status", {}).get("updateRevision", "")
        if pod is not None:
            current = pod.get("metadata", {}).get("labels", {}).get("controller-revision-hash")
            # A pod that started this plan keeps running. A pod of a previous template that runs
            # another plan is replaced.
            same = (
                recorded is not None
                and recorded.get("pod_uid") == pod["metadata"].get("uid")
                and recorded.get("plan_sha256") == launch["plan_sha256"]
            )
            node = pod.get("spec", {}).get("nodeName")
            placed = node in (None, "", self.node(role))
            if not placed or (not same and current != revision):
                why = f"on node {node}" if not placed else f"of revision {current}"
                self.announce(f"engine-start[{role}]: replacing pod {role} {why}")
                old = pod["metadata"].get("uid")
                self.remove(cluster, POD, role)
                pod = self._wait_pod(context, role, lambda p: p["metadata"].get("uid") != old)
        self._pin(cluster, self._wait_pod(context, role, lambda p: True), role)
        identity = None
        seconds = self.limited(START_SECONDS)
        deadline = self.clock() + seconds
        while identity is None:
            pod = cluster.get(POD, role)
            if pod is not None:
                running = container_identity(pod, ENGINE_CONTAINER)
                status = _container(pod, ENGINE_CONTAINER) or {}
                if running is not None and status.get("ready"):
                    identity = running
                    break
                waiting = status.get("state", {}).get("waiting") or {}
                if why := self.node_lost(cluster, self.node(role)):
                    # Its pod is pinned to that node, which runs nothing new while it is lost. A
                    # node gone from the cluster never returns, so access runs again.
                    raise NodeLost(
                        f"{role} cannot start: node {self.node(role)} {why}; "
                        + (
                            self.node_gone(self.node(role))
                            if why == GONE
                            else "the controller tries again once the node is Ready"
                        )
                    )
                if ended := disrupted(pod):
                    # The StatefulSet makes the pod again, held at the placement gate.
                    self.announce(f"engine-start[{role}]: {ended}; pinning its replacement")
                    self.remove(cluster, POD, role)
                    pod = self._wait_pod(
                        context, role, functools.partial(_other_pod, pod["metadata"]["uid"])
                    )
                    self._pin(cluster, pod, role)
                    continue
                cause = never_runs(pod, scheduled=True) or refused_check(pod)
                if cause is None and waiting.get("reason") in IMAGE_FAILURES:
                    cause = waiting.get("message", waiting["reason"])
                if cause is not None:
                    raise GateFailed(
                        self.node(role), f"{role} start", 4, cause, context.directory / "logs"
                    )
            if self.clock() > deadline:
                raise GateFailed(
                    self.node(role),
                    f"{role} start",
                    124,
                    f"the engine container did not become ready within {seconds:g}s",
                    context.directory / "logs",
                )
            self.pause(POLL_SECONDS)
        assert pod is not None
        node = pod.get("spec", {}).get("nodeName", "")
        _private(
            context.directory / "pod.json",
            {"metadata": pod["metadata"], "status": pod.get("status", {})},
        )
        if node != self.node(role):
            raise GateFailed(
                node or "cluster",
                f"{role} placement",
                1,
                f"the scheduler placed {role} on {node}, and discovery inspected "
                f"{self.node(role)}; free {self.node(role)} for it or set "
                f"NARWHAL_NODE_{_node(role)}_KUBERNETES_NODE to {node} and discover again",
                context.directory / "pod.json",
            )
        value = {
            "pod": role,
            "pod_uid": pod["metadata"]["uid"],
            "node": node,
            "plan_sha256": launch["plan_sha256"],
            **identity,
        }
        return Outcome({"engine_identity": value}, ({"name": role, "host": node, **value},))

    def _pin(self, cluster: Cluster, pod: Mapping[str, Any], role: str) -> None:
        """Pin a pod held at its scheduling gate to the node discovery measured, then release it.

        A gated pod accepts added node affinity, so each pod of the one StatefulSet lands on its
        own node. A pin an earlier attempt half applied only needs the gate removed. A patch
        whose outcome is unknown is followed by a read of the pod, and the pin goes on from what
        that read shows.
        """
        for attempt in range(WRITE_TRIES):
            try:
                self._pin_once(cluster, pod, role)
                return
            except OutcomeUnknown:
                if attempt + 1 == WRITE_TRIES:
                    raise
                pod = cluster.get(POD, role) or {}
                if pod.get("metadata", {}).get("uid") is None:
                    raise

    def _pin_once(self, cluster: Cluster, pod: Mapping[str, Any], role: str) -> None:
        spec = pod.get("spec", {})
        gates = [gate.get("name") for gate in spec.get("schedulingGates", []) or []]
        if PLACEMENT_GATE not in gates:
            return
        node = self.node(role)
        term = {"matchFields": [{"key": "metadata.name", "operator": "In", "values": [node]}]}
        affinity = {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [term]}}
        present = (spec.get("affinity") or {}).get("nodeAffinity")
        uid = pod["metadata"]["uid"]
        # Each patch applies only to the pod that was read, never to a new pod of its name.
        same = {"op": "test", "path": "/metadata/uid", "value": uid}
        if present is None:
            value = {**(spec.get("affinity") or {}), "nodeAffinity": affinity}
            operation = "replace" if "affinity" in spec else "add"
            cluster.patch(
                POD, role, [same, {"op": operation, "path": "/spec/affinity", "value": value}]
            )
        elif present != affinity:
            raise ValueError(
                f"pod {role} has node affinity for another node than {node}; delete the pod so "
                "the StatefulSet makes a new one"
            )
        index = gates.index(PLACEMENT_GATE)
        path = f"/spec/schedulingGates/{index}"
        # The sidecar's port goes on with the gate's removal, so a scheduled pod carries it.
        port = urlsplit(self.attestation_url(role)).port
        if port is None:
            raise ValueError(f"discover derived no attestation URL for {role}")
        annotations = pod["metadata"].get("annotations")
        annotate: dict[str, Any] = {
            "op": "add",
            "path": "/metadata/annotations/" + _pointer(ATTESTATION_PORT),
            "value": str(port),
        }
        if annotations is None:
            annotate = {
                "op": "add",
                "path": "/metadata/annotations",
                "value": {ATTESTATION_PORT: str(port)},
            }
        cluster.patch(
            POD,
            role,
            [
                same,
                # The gate at this index must be this one when the API applies the patch.
                {"op": "test", "path": f"{path}/name", "value": PLACEMENT_GATE},
                annotate,
                {"op": "remove", "path": path},
            ],
        )
        self.announce(f"engine-start[{role}]: pinned pod {role} to node {node}")

    def _observed_engines(self, context: StageContext) -> dict:
        """Return the engine StatefulSet once its controller has seen the applied template.

        Until then its update revision is that of the previous template.
        """
        cluster = self.cluster(context)
        deadline = self.clock() + START_SECONDS
        while why := observed(statefulset := cluster.get(STATEFUL_SET, engine_set.STATEFULSET)):
            if self.clock() > deadline:
                raise GateFailed(
                    "cluster",
                    f"StatefulSet {engine_set.STATEFULSET}",
                    124,
                    why,
                    context.directory / "logs",
                )
            self.pause(POLL_SECONDS)
        assert statefulset is not None
        return statefulset

    def _wait_pod(
        self, context: StageContext, name: str, condition: Callable[[dict], bool]
    ) -> dict:
        cluster = self.cluster(context)
        deadline = self.clock() + START_SECONDS
        while True:
            pod = cluster.get(POD, name)
            if pod is not None and condition(pod):
                return pod
            if self.clock() > deadline:
                raise GateFailed(
                    "cluster", f"pod {name}", 124, "no new pod started", context.directory / "logs"
                )
            self.pause(POLL_SECONDS)

    # engine-check

    def _launch_files(self, role: str) -> dict[str, bytes]:
        """Return the files of the launch engine-prepare wrote for `role`, by path within it."""
        launch = self.recorded("engine-prepare", role) / "launch"
        return {
            path.relative_to(launch).as_posix(): path.read_bytes()
            for path in sorted(launch.rglob("*"))
            if path.is_file()
        }

    def engine_check(self, context: StageContext) -> None:
        """Check the records of the engine pod that engine-start started.

        Its attestation sidecar serves them from the pod's emptyDir. The check goes to the
        sidecar in the pod's CHECKED_ANNOTATION. The check, and the records it kept, stay in the
        attempt.
        """
        role = context.instance
        identity = context.product("engine_identity", role)
        uid = identity["pod_uid"]
        work = "/tmp/narwhal-check"
        script = (
            f"{_FETCH} --run /tmp/narwhal-in --into {POD_COPY} --seconds {START_SECONDS}\n"
            f"cp -R /tmp/narwhal-in {work}\n"
            f"narwhal-engine check --run {work} --pod-evidence {POD_COPY}\n"
        )
        result = self.narwhal_gate(
            context,
            "engine-check",
            script,
            {"checked.json": f"{work}/checked.json", f"{POD_RECORDS}/": f"{work}/{POD_RECORDS}"},
            self._launch_files(role),
        )
        text = (context.directory / "checked.json").read_text()
        checked = gate_json(result, text, "checked.json", identity["node"])
        if not isinstance(checked, dict) or checked.get("pod_uid") != uid:
            raise GateFailed(
                identity["node"],
                f"{role} check",
                1,
                f"the records the sidecar served belong to pod {checked.get('pod_uid')!r}, not "
                f"to pod {uid} that engine-start started; start the engine again",
                result.log,
            )
        self._give_check(self.cluster(context), role, uid, text)

    def _give_check(self, cluster: Cluster, role: str, uid: str, text: str) -> None:
        """Set the CHECKED_ANNOTATION of pod `role`, only while it is the pod `uid`.

        A patch whose outcome is unknown is followed by a read of the pod.
        """
        pointer = "/metadata/annotations/" + _pointer(CHECKED_ANNOTATION)
        for attempt in range(WRITE_TRIES):
            pod = cluster.get(POD, role) or {}
            metadata = pod.get("metadata") or {}
            if metadata.get("uid") != uid:
                raise GateFailed(
                    "cluster",
                    f"{role} check",
                    4,
                    f"pod {role} is no longer the checked pod {uid}",
                    Path(),
                )
            annotations = metadata.get("annotations")
            if (annotations or {}).get(CHECKED_ANNOTATION) == text:
                return
            same = {"op": "test", "path": "/metadata/uid", "value": uid}
            operation: dict[str, Any] = {"op": "add", "path": pointer, "value": text}
            if annotations is None:
                operation = {
                    "op": "add",
                    "path": "/metadata/annotations",
                    "value": {CHECKED_ANNOTATION: text},
                }
            try:
                cluster.patch(POD, role, [same, operation])
                return
            except OutcomeUnknown:
                if attempt + 1 == WRITE_TRIES:
                    raise

    # cache-capture, cache-groups, fabric-budget and fabric-edge

    def _published(self, context: StageContext, role: str, into: str) -> None:
        """Copy the engine container's published attestation attempt into the attempt.

        The copy comes from the pod's evidence that its attestation sidecar serves.
        """
        identity = context.product("engine_identity", role)
        container = shlex.quote(identity["container_id"])
        launch = self.recorded("engine-prepare", role) / "launch" / "launch.json"
        script = (
            f"{_FETCH} --run /tmp/narwhal-in --into {POD_COPY} --published {container} "
            f"--seconds {PUBLISH_SECONDS}\n"
            f"python -c {shlex.quote(_PUBLISHED)} {POD_COPY}/{CONTAINERS}/{container} "
            "/tmp/narwhal-published\n"
        )
        self.narwhal_gate(
            context,
            "pod-evidence",
            script,
            {f"{into}/": "/tmp/narwhal-published"},
            {"launch.json": launch.read_bytes()},
        )

    def cache_capture(self, context: StageContext) -> Outcome:
        role = context.instance
        self._published(context, role, "published")
        source = context.directory / "published" / "cache-layout.json"
        if not source.is_file():
            raise ValueError(f"{role}: the sidecar's attestation holds no cache-layout.json")
        write_private(context.directory / "cache-layout.json", source.read_bytes())
        layout = context.directory / "cache-layout.json"
        return Outcome({"cache_geometry": cache_groups.geometry_digest(layout)})

    def transfer_measure(self, context: StageContext) -> Outcome:
        """Measure one engine's KV handoffs to its decode peer, as the SSH target does.

        A Job on the engine's node runs the packaged measurement tool.
        """
        env = self.stage_env()
        package = self.package()
        engines, peers, prompt = fabric.measure_handoffs(
            self.hosts(), {"remote_dir": REMOTE_DIR}, package, env
        )
        role = context.instance
        engine = engines[role]
        node = engine.host.id
        files = {
            f"runs/deployment/.env.{role}": self.job_env(
                read_environment(package / node / f".env.{role}"), credential=True
            ),
            f"config/engine-launch.{role}.json": (
                package / node / f"engine-launch.{role}.json"
            ).read_bytes(),
        }
        backend = launcher(self.env.get("NARWHAL_ENGINE_BACKEND"))
        for helper in helpers(backend):
            files[f"{HELPER_DIRECTORY}/{helper.name}"] = (package / node / helper.name).read_bytes()
        shell = JobShell(self, context, kind="transfer-measure", files=files)
        digest = fabric.measure_transfer(
            engine,
            engines[peers[role]],
            cast(SSH, shell),
            REMOTE_DIR,
            prompt,
            context.directory / "transfer",
        )
        return Outcome({"handoff_geometry": digest})

    def cache_groups(self, context: StageContext) -> None:
        backend = launcher(self.env.get("NARWHAL_ENGINE_BACKEND"))
        layouts, transfers = {}, {}
        for role in self.engines():
            if cache_capture(backend) is not None:
                layouts[role] = context.outputs("cache-capture", role) / "cache-layout.json"
            if transfer_measurement(backend) is not None:
                transfers[role] = (
                    context.outputs("transfer-measure", role) / "transfer" / "transfer.json"
                )
        cache_groups.derive(
            self.recorded("discover") / "config" / "engine-launch.json",
            layouts,
            transfers,
            self.package(),
            context.directory,
        )

    def fabric_plan(self) -> fabric.Fabric:
        groups = self.recorded("cache-groups") / cache_groups.EVIDENCE
        cache = _digest(groups)
        if self._fabric is None or self._fabric[0] != cache:
            env = self.stage_env()
            plan = fabric.load(self.hosts(), {"remote_dir": "/tmp"}, self.package(), env, groups)
            self._fabric = (cache, plan)
        return self._fabric[1]

    def fabric_budget(self, context: StageContext) -> None:
        """Size one cache group's source budget from its representative's configuration and layout.

        The inputs are the representative's model configuration, launch record and captured cache
        layout.
        """
        plan = self.fabric_plan()
        group = next(group for group in plan.groups if group.name == context.instance)
        launch = plan.engines[group.name].launch.read_bytes()
        model = _model_config(self, group.name)
        layout = plan.layouts.get(group.name)
        transfer = plan.transfers.get(group.name, {})
        try:
            result = fabric.budget(
                model,
                launch,
                plan.workload,
                runtime_layout=layout,
                transfer=transfer.get("transfer.json"),
            )
        except (ValueError, KeyError, TypeError) as error:
            raise fabric.FabricFailure(fabric.FABRIC_BUDGET, group.name, str(error)) from None
        result["cache_group"] = list(group.roles)
        directory = context.directory / "budget"
        directory.mkdir(mode=0o700)
        write_private(directory / "engine-launch.json", launch)
        write_private(directory / "model-config.json", model)
        if layout is not None:
            write_private(directory / "cache-layout.json", layout)
        for name, data in transfer.items():
            write_private(directory / name, data)
        _private(directory / "budget.json", result)

    def fabric_edge(self, context: StageContext) -> Outcome:
        plan = self.fabric_plan()
        edge = next(edge for edge in plan.edges() if edge.name == context.instance)
        budgets = {
            role: context.outputs("fabric-budget", plan.group(role).name) / "budget" / "budget.json"
            for role in plan.engines
        }
        retained = None
        if context.previous is not None:
            earlier = self.directory / context.previous["directory"] / "edge"
            retained = earlier if earlier.is_dir() else None
        # The fabric module runs host scripts through an SSH runner's `run`, as JobShell does.
        shell = cast(SSH, JobShell(self, context))
        results = fabric.qualify_edge(
            plan, shell, edge, budgets, context.directory / "edge", retained
        )
        # The routers export each edge's measured bandwidth against its budget from these.
        _private(context.directory / deployment_status.EDGE_RESULTS, results)
        return Outcome({"link": {result["sample"]: result["link_sha256"] for result in results}})

    # Attestation.

    def attest_capture(self, context: StageContext) -> Outcome:
        role = context.instance
        self._published(context, role, "attestation")
        self._representative_check(context, role)
        document = AttestationDocument.load(
            context.directory / "attestation" / "engine-attestation.json"
        )
        if document.launch is None:
            raise ValueError(f"{role}: the attestation holds no launch evidence")
        contract = document.contract.fields()
        return Outcome(
            {"binding": launch_digest(contract, document.launch), "engine_contract": contract}
        )

    def _representative_layout(self, context: StageContext, role: str) -> str | None:
        """Return the KV cache layout the representative of `role`'s cache group resolved.

        The SSH target passes it to `capture --representative-layout`.
        """
        groups = _json(context.outputs("cache-groups") / cache_groups.EVIDENCE)["groups"]
        group = next(group for group in groups if role in group["roles"])
        representative = group["representative"]
        if representative == role:
            return None
        try:
            source = context.outputs("cache-capture", representative) / "cache-layout.json"
        except KeyError:
            return None
        names = {rank.get("kv_cache_layout") for rank in _json(source)["ranks"]}
        names.discard(None)
        if len(names) != 1:
            return None
        return str(names.pop())

    def _representative_check(self, context: StageContext, role: str) -> None:
        """Refuse an attestation whose live cache layout differs from its group's.

        An SSH capture runs the same check before it writes the document. The sidecar captured on
        the pod, so this check reads the layout its attestation holds.
        """
        expected = self._representative_layout(context, role)
        if expected is None:
            return
        plan = _json(self.recorded("engine-prepare", role) / "launch" / "launch.json")
        engine = plan_launcher(plan)
        if not isinstance(engine, CacheRegistration):
            raise ValueError(
                f"{role}: {engine_backend(plan.get('engine')).label} engines register no cache "
                "layout to match a representative's"
            )
        source = context.directory / "attestation" / "cache-layout.json"
        layout = engine.cache_layout(source)
        if layout != expected:
            raise GateFailed(
                self.node(role),
                f"{role} attestation",
                1,
                f"Resolved layout {layout} differs from the representative's {expected}",
                source,
            )

    def sidecar_start(self, context: StageContext) -> Outcome:
        role = context.instance
        engine = context.product("engine_identity", role)
        cluster = self.cluster(context)
        deadline = self.clock() + self.limited(START_SECONDS)
        while True:
            pod = cluster.get(POD, role) or {}
            if pod.get("metadata", {}).get("uid") != engine["pod_uid"]:
                raise GateFailed(
                    engine["node"],
                    f"{role} sidecar",
                    4,
                    f"pod {role} is no longer the checked pod",
                    context.directory / "logs",
                )
            identity = container_identity(pod, SIDECAR_CONTAINER)
            if identity is not None and (_container(pod, SIDECAR_CONTAINER) or {}).get("ready"):
                break
            if self.clock() > deadline:
                raise GateFailed(
                    engine["node"],
                    f"{role} sidecar",
                    124,
                    "the attestation sidecar did not become ready",
                    context.directory / "logs",
                )
            self.pause(POLL_SECONDS)
        value = {"pod": role, "pod_uid": engine["pod_uid"], "node": engine["node"], **identity}
        return Outcome(
            {"sidecar_identity": value},
            ({"name": f"{role}-sidecar", "host": engine["node"], **value},),
        )

    def sidecar_verify(self, context: StageContext) -> None:
        role = context.instance
        identity = context.product("engine_identity", role)
        files = {f"launch/{name}": data for name, data in self._launch_files(role).items()}
        files["launch/checked.json"] = (
            self.recorded("engine-check", role) / "checked.json"
        ).read_bytes()
        container = shlex.quote(identity["container_id"])
        # The check keeps its captures in the Job's own scratch directory, and reads a copy of
        # the pod's directory, which the sidecar serves.
        script = (
            "mkdir -p /tmp/narwhal-checks /tmp/narwhal-verify\n"
            f"{_FETCH} --run /tmp/narwhal-in/launch --into {POD_COPY} --published {container} "
            f"--seconds {PUBLISH_SECONDS}\n"
            "out=$(python -m narwhal.deployment.attestation_contract.cli verify "
            f"--run /tmp/narwhal-in/launch --pod-evidence {POD_COPY} --into /tmp/narwhal-checks)\n"
            "printf '%s\\n' \"$out\" >&2\n"
            'cp -R "${out##*captures in }"/. /tmp/narwhal-verify/\n'
        )
        self.narwhal_gate(
            context,
            "sidecar-verify",
            script,
            {"verify/": "/tmp/narwhal-verify"},
            files,
            service_account=True,
        )

    # The fleet: finalize, profile, calibrate, limits, preflight.

    def finalize_fleet(self, context: StageContext) -> None:
        work = self.state_dir(context)
        fleet = (self.package() / "fleet.json").read_bytes()
        self.narwhal_gate(
            context,
            "finalize-fleet",
            f"mkdir -p {work}\ninstall -m 600 /tmp/narwhal-in/fleet.json {work}/fleet.json\n"
            "python -m narwhal.deployment.attestation_contract.cli finalize-fleet "
            f"--fleet {work}/fleet.json\n",
            {"host/": work},
            {"fleet.json": fleet},
            state={_on_state(work): True},
        )

    def profile(self, context: StageContext) -> None:
        values = settings(self.env)
        work = self.state_dir(context)
        fleet = _json(context.outputs("finalize-fleet") / "host" / "fleet.json")
        fleet["profiles"]["path"] = f"{work}/profiles.json"
        args = [
            "narwhal-profile",
            "--fleet",
            f"{work}/fleet.json",
            "--limits",
            f"{work}/profiling-limits.json",
            "--prefill-lens",
            values.prefill_lens,
            "--decode-input-lens",
            values.decode_input_lens,
            "--warmup-requests",
            str(values.warmup_requests),
        ]
        if values.decode_concurrency:
            args += ["--decode-concurrency", values.decode_concurrency]
        if transfer_measurement(launcher(self.env.get("NARWHAL_ENGINE_BACKEND"))) is not None:
            # The sweep switches each engine's peer. No router serves the engines yet.
            args.append("--no-router")
        self.narwhal_gate(
            context,
            "profile",
            f"mkdir -p {work}\ncp /tmp/narwhal-in/fleet.json /tmp/narwhal-in/profiling-limits.json "
            f"{work}/\n{_fresh(work, 'profiles.json', 'profiles.samples.json')}"
            f"{shlex.join(args)}\n",
            {"host/": work},
            {
                "fleet.json": (json.dumps(fleet, indent=2) + "\n").encode(),
                "profiling-limits.json": (self.package() / "profiling-limits.json").read_bytes(),
            },
            state={_on_state(work): True},
        )

    def calibrate(self, context: StageContext) -> None:
        values = settings(self.env)
        work = self.state_dir(context)
        source = context.outputs("profile") / "host" / "fleet.json"
        args = [
            "narwhal-check",
            "--fleet",
            f"{work}/fleet.json",
            "--calibrate-first-token",
            "--input-tokens",
            values.input_tokens,
            "--samples",
            str(values.samples),
            "--observation-timeout-s",
            f"{values.observation_timeout_s:g}",
            "--calibration-out",
            f"{work}/first-token-calibration.json",
        ]
        self.narwhal_gate(
            context,
            "calibrate",
            f"mkdir -p {work}\ncp /tmp/narwhal-in/fleet.json {work}/\n"
            f"{_fresh(work, 'first-token-calibration.json')}{shlex.join(args)}\n",
            {"host/": work},
            {"fleet.json": source.read_bytes()},
            state={_on_state(work): True},
        )

    def fleet_limits(self, context: StageContext) -> None:
        """Write the SLO targets, deadline and calibration into the routers' fleet file.

        The file is on the state volume.
        """
        values = settings(self.env)
        profiled = context.outputs("profile") / "host"
        calibrated = context.outputs("calibrate") / "host"
        artifact = _json(calibrated / "first-token-calibration.json")
        candidate = artifact.get("candidate_deadline_s")
        if not isinstance(candidate, (int, float)) or not math.isfinite(candidate):
            raise ValueError("the first-token calibration names no candidate deadline")
        work = self.state_dir(context)
        fleet = _json(calibrated / "fleet.json")
        engine = fleet.setdefault("engine", {})
        engine["first_token_timeout_s"] = round(candidate + values.margin_s, 6)
        limits_slo(values, fleet, artifact, profiled / "profiles.json", context)
        engine["first_token_calibration_path"] = f"{work}/first-token-calibration.json"
        fleet["profiles"]["path"] = f"{work}/profiles.json"
        # Each router keeps its recovery state on its own volume, an emptyDir unless the
        # fleet names a storage class.
        router_settings.merge(fleet, router_settings.read(self.env))
        fleet.setdefault("recovery", {})["state_path"] = f"{ROUTER_HOME}/router-state.json"
        _private(context.directory / "fleet.json", fleet)
        files = {"fleet.json": (context.directory / "fleet.json").read_bytes()}
        folders = {"first-token-calibration.json": calibrated}
        for name in LIMITS_FILES[1:]:
            files[name] = (folders.get(name, profiled) / name).read_bytes()
            write_private(context.directory / name, files[name])
        # The calibration and profiles grow with the engines, and the calibration grows with
        # the square of their count. The gate therefore copies them from the work directories
        # of calibrate and profile on the state volume, not from its inputs ConfigMap. It
        # checks every copy against the copy this attempt keeps, which the routers load.
        sources = {
            name: f"{self._state_of(context, folders.get(name, profiled).parent)}/{name}"
            for name in LIMITS_FILES[1:]
        }
        pins = "".join(
            f"{hashlib.sha256(files[name]).hexdigest()}  {work}/{name}\n" for name in sorted(files)
        )
        copies = " ".join(f"{work}/{name}" for name in sorted(files))
        # The work directory also holds jobs/, which the kubelet makes as root for each Job's keep
        # mount. The gate therefore changes the mode of its own files alone.
        script = (
            f"mkdir -p {work}\ncp /tmp/narwhal-in/fleet.json {work}/\n"
            + "".join(f"cp {source} {work}/{name}\n" for name, source in sources.items())
            + f"sha256sum --check --strict --quiet <<'EOF'\n{pins}EOF\nchmod 644 {copies}\n"
        )
        self.narwhal_gate(
            context,
            "state",
            script,
            {"state/fleet.json": f"{work}/fleet.json"},
            {"fleet.json": files["fleet.json"]},
            state={
                _on_state(work): True,
                **{_on_state(source.rpartition("/")[0]): False for source in sources.values()},
            },
        )
        self.announce(
            f"fleet-limits: first-token deadline {engine['first_token_timeout_s']}s from the "
            f"calibrated candidate {candidate}s"
        )

    def _state_of(self, context: StageContext, directory: Path) -> str:
        """Return the state volume's counterpart of an earlier attempt's directory of this run."""
        relative = directory.relative_to(context.run_directory).as_posix()
        return f"{STATE}/deploy/{context.run_id}/{relative}"

    def _limits(self, context: StageContext) -> str:
        """Return the fleet file fleet-limits wrote, as a path of the state volume."""
        relative = context.outputs("fleet-limits").relative_to(context.run_directory).as_posix()
        return f"deploy/{context.run_id}/{relative}/fleet.json"

    def preflight(self, context: StageContext) -> None:
        work = self.state_dir(context)
        self.narwhal_gate(
            context,
            "preflight",
            f"mkdir -p {work}\n{_fresh(work, 'preflight-evidence.json')}"
            + shlex.join(
                [
                    "narwhal-check",
                    "--fleet",
                    f"{STATE}/{self._limits(context)}",
                    "--evidence-out",
                    f"{work}/preflight-evidence.json",
                ]
            )
            + "\n",
            {"host/": work},
            # The fleet file names the profiles and calibration beside it.
            state={_on_state(work): True, self._limits(context).rpartition("/")[0]: False},
        )

    # router-start

    def _routers(
        self, cluster: Cluster, pods: Mapping[str, Mapping[str, Any] | None] | None = None
    ) -> dict[str, dict] | None:
        """Return each router pod's UID and router container identity, from `pods` or read afresh.

        The result is None while a router container does not run or is not ready.
        """
        found = {}
        for name in ROUTERS:
            pod = cluster.get(POD, name) if pods is None else pods[name]
            identity = container_identity(pod or {}, "router")
            if (
                pod is None
                or identity is None
                or not (_container(pod, "router") or {}).get("ready")
            ):
                return None
            found[name] = {"pod_uid": pod["metadata"]["uid"], **identity}
        return found

    def _rolled_routers(self, cluster: Cluster) -> tuple[dict[str, dict] | None, str]:
        """Return the router pods' identities once the routers have rolled out, else None and why.

        The router StatefulSet and HAProxy must have rolled out their current specs, and the router
        Lease must name a router of the new pods. Ready router pods may be the previous ones: a new
        fleet file or router setting changes the StatefulSet's template, and its controller then
        replaces the pods one at a time, once it has seen the change.
        """
        pods = {name: cluster.get(POD, name) for name in ROUTERS}
        statefulset = cluster.get(STATEFUL_SET, kubernetes_objects.ROUTER_SET)
        if why := statefulset_rolled(statefulset, pods):
            return None, f"StatefulSet {kubernetes_objects.ROUTER_SET}: {why}"
        routers = self._routers(cluster, pods)
        if routers is None:
            return None, "a router container is not ready"
        if why := deployment_rolled(cluster.get(DEPLOYMENT, kubernetes_objects.HAPROXY)):
            return None, f"Deployment {kubernetes_objects.HAPROXY}: {why}"
        if why := lease_holder(cluster.get(LEASE, kubernetes_objects.ROUTER_LEASE), routers):
            return None, why
        return routers, ""

    def router_objects(self, fleet_file: str, files: Mapping[str, bytes]) -> list[dict[str, Any]]:
        """Return the router pair's objects, from the fleet's `routers` block, and HAProxy's.

        `fleet_file` is a path of the state volume, and `files` holds the files of its directory.
        """
        fleet = self.fleet()
        settings = kubernetes_objects.Routers.of(_object(self.env, ROUTERS_ENV), fleet_file, files)
        return [*kubernetes_objects.routers(fleet, settings), *kubernetes_objects.haproxy(fleet)]

    def router_start(self, context: StageContext) -> Outcome:
        cluster = self.cluster(context)
        fleet_path = self._limits(context)
        limits = context.outputs("fleet-limits")
        fleet = limits / "fleet.json"
        engines = {role: context.product("engine_identity", role) for role in self.engines()}
        # The copies fleet-limits kept of what it wrote to the state volume.
        files = {name: (limits / name).read_bytes() for name in ROUTER_FILES}
        objects = self.router_objects(fleet_path, files)
        # The routers are readmitted only while their objects are the ones they run, so a
        # new Secret or router setting restarts them.
        state = {
            "fleet_sha256": _digest(fleet),
            "fleet": fleet_path,
            "engines": engines,
            "objects_sha256": hashlib.sha256(
                json.dumps(objects, sort_keys=True).encode()
            ).hexdigest(),
        }
        previous = context.previous
        if previous is not None and previous["status"] == PASSED:
            kept = self._readmit(context, cluster, previous, state)
            if kept is not None:
                return kept
        _private(context.directory / "objects.json", _redacted(objects))
        for document in objects:
            self.apply(cluster, document)
        seconds = self.limited(ROUTER_SECONDS)
        deadline = self.clock() + seconds
        # When each router pod, by uid, was first found with no node to run on.
        waiting: dict[str, float] = {}
        while True:
            routers, pending = self._rolled_routers(cluster)
            if routers is not None:
                break
            if stuck := deployment_stuck(cluster.get(DEPLOYMENT, kubernetes_objects.HAPROXY)):
                raise GateFailed("cluster", "HAProxy rollout", 4, stuck, context.directory / "logs")
            for name in ROUTERS:
                pod = cluster.get(POD, name)
                if pod is None:
                    continue
                cause = never_runs(pod, scheduled=False)
                if cause is None and (unplaced := unschedulable(pod)):
                    # Routers schedule anywhere the chart allows, so a node may yet come.
                    since = waiting.setdefault(pod["metadata"]["uid"], self.clock())
                    if self.clock() - since > ROUTER_UNSCHEDULABLE_SECONDS:
                        cause = f"{unplaced}, for {ROUTER_UNSCHEDULABLE_SECONDS}s"
                if cause:
                    raise GateFailed(
                        "cluster", f"router {name}", 4, cause, context.directory / "logs"
                    )
            if self.clock() > deadline:
                raise GateFailed(
                    "cluster",
                    "router pair",
                    124,
                    f"the router pair did not roll out within {seconds:g}s: {pending}",
                    context.directory / "logs",
                )
            self.pause(POLL_SECONDS)
        _private(context.directory / "router.json", state)
        self._prune_router_files(cluster, objects)
        self._router_responses(context, completion=True)
        return Outcome(
            {"router_identity": routers},
            tuple({"name": name, "host": "cluster", **value} for name, value in routers.items()),
        )

    def _prune_router_files(self, cluster: Cluster, objects: Sequence[Mapping[str, Any]]) -> None:
        """Delete the routers' fleet file ConfigMaps of earlier fleet files that no pod mounts."""
        prefix = f"{kubernetes_objects.ROUTER_FLEET_MAP}-"
        component = {kubernetes_objects.COMPONENT_LABEL: kubernetes_objects.ROUTER}
        desired = [
            item
            for item in objects
            if item["kind"] == "ConfigMap" and item["metadata"]["name"].startswith(prefix)
        ]
        live = [
            item
            for item in cluster.list(CONFIG_MAP, component)
            if item["metadata"]["name"].startswith(prefix)
        ]
        pods = cluster.list(POD, component)
        for deletion in kubernetes_objects.prune(self.owner(), desired, live, pods):
            self.remove(cluster, KINDS[deletion.kind], deletion.name)

    def _readmit(
        self,
        context: StageContext,
        cluster: Cluster,
        previous: Mapping[str, Any],
        state: Mapping[str, Any],
    ) -> Outcome | None:
        earlier = self.directory / previous["directory"] / "router.json"
        recorded = previous["products"].get("router_identity")
        if not earlier.is_file() or recorded is None:
            return None
        before = _json(earlier)
        if (
            before["fleet_sha256"] != state["fleet_sha256"]
            or before.get("objects_sha256") != state["objects_sha256"]
            or self._routers(cluster) != recorded
        ):
            return None
        restarted = sorted(
            role
            for role, engine in state["engines"].items()
            if before["engines"].get(role) != engine
        )
        iids = [f"n{_node(role)}" for role in restarted]
        lifecycle = self.directory / previous["directory"] / "router" / "lifecycle.json"
        starts = _json(lifecycle).get("process_starts", {}) if lifecycle.is_file() else {}
        engines = [f"{iid}={starts[iid]!r}" if iid in starts else iid for iid in iids]
        self.announce(f"router-start: readmitting {', '.join(iids) or 'no engines'}")
        self._host_http(context, "readmit", "readmit", "120", *engines)
        _private(context.directory / "router.json", state)
        self._router_responses(context, completion=False)
        return Outcome(
            {"router_identity": recorded},
            tuple({"name": name, "host": "cluster", **value} for name, value in recorded.items()),
        )

    # The deployment status the routers export.

    def publish_deployment_status(self, fleet_name: str) -> dict[str, Any] | None:
        """Write the run's `narwhal.deployment-status` and return it.

        It goes beside the run record and to the ConfigMap the routers mount, as an SSH run uploads
        it to each router host. Each router exports it on /metrics. A run with no record yet writes
        nothing, and a status the ConfigMap already holds is not written again.
        """
        if not (self.directory / run_record.RECORD).is_file():
            return None
        record = run_record.read(self.directory)
        local = self.directory / deployment_status.LOCAL_NAME
        previous = _json(local) if local.is_file() else None
        cluster = self.cluster()
        nodes = EngineNodes.read(lambda name: cluster.get(NODE, name), self.topology_env())
        status = deployment_status.build(
            record,
            self.directory,
            KUBERNETES_GRAPH.order(),
            record.get("until") or LAST_STAGE,
            fleet_name,
            TARGET,
            previous,
            engine_nodes=nodes.rows(),
        )
        if status != previous:
            staged = local.with_name(local.name + ".tmp")
            staged.unlink(missing_ok=True)
            _private(staged, status)
            staged.replace(local)
        desired = kubernetes_objects.deployment_status(self.fleet(), status)
        live = cluster.get(CONFIG_MAP, kubernetes_objects.DEPLOYMENT_STATUS)
        if live is None or live.get("data") != desired["data"]:
            self.apply(cluster, desired)
        return status

    def publish_sidecar_targets(self) -> list[str] | None:
        """List each engine's attestation sidecar, `host:port`, in the Prometheus ConfigMap.

        The ConfigMap is the chart's sidecar discovery file. The list comes from the fleet, so a
        sidecar whose node is down stays a target and its scrape fails. Before any engine is known
        it writes nothing, and a list the ConfigMap already holds is not written again.
        """
        urls = [self.attestation_url(role) for role in self.engines()]
        if not urls or not all(urls):
            return None
        addresses = [urlsplit(url).netloc for url in urls]
        desired = kubernetes_objects.sidecar_targets(self.fleet(), addresses)
        cluster = self.cluster()
        live = cluster.get(CONFIG_MAP, kubernetes_objects.SIDECAR_TARGETS)
        if live is None or live.get("data") != desired["data"]:
            self.apply(cluster, desired)
        return addresses

    def router_urls(self) -> list[str]:
        """Return each router pod's own address.

        HAProxy forwards only the serving routes, so router checks and lifecycle calls reach a
        router here.
        """
        fleet = self.fleet()
        domain = f"{kubernetes_objects.ROUTER_SERVICE}.{self.env[NAMESPACE]}.svc"
        return [
            f"http://{pod}.{domain}.{fleet.cluster_domain}:{kubernetes_objects.ROUTER_PORT}"
            for pod in ROUTERS
        ]

    def _host_http(self, context: StageContext, into: str, action: str, *args: str) -> None:
        """Run a `host_http` action at the router that controls the fleet, in a router-check Job.

        The Job first waits, for up to CONTROL_SECONDS, until exactly one router's
        `/narwhal/targets` answers 200. A router that claims a fresh Lease serves only once any
        unseen holder's lease has lapsed, and the standby answers 503 until then.
        """
        tool = "python -m narwhal.deployment.host_http"
        script = (
            f"base=$({tool} control {CONTROL_SECONDS} {shlex.join(self.router_urls())}) || exit 1\n"
            f'exec {tool} {shlex.quote(action)} "$base" {shlex.join(args)}\n'
        )
        command = ["sh", "-c", script]
        result = self.gate(context, Gate("router-check", context.stage, command, plain=True))
        remote.write(context.directory / into, remote.files(result.output))

    def fleet_request(
        self, nonce: str, verb: str, engines: Sequence[str], deadline_s: float | None
    ) -> dict[str, Any]:
        """Run one `narwhal fleet` request at the router that controls the fleet.

        The request runs in a router-check Job. A drain, readmit or reset first waits until exactly
        one router controls the fleet. The Job is deleted once read, and its log stays under
        `fleet/logs` of the run directory.
        """
        self.recorded("router-start")
        request: dict[str, Any] = {
            "verb": verb,
            "engines": list(engines),
            "deadline_s": deadline_s,
            "timeout_s": FLEET_REQUEST_SECONDS,
        }
        if verb in ("status", "reset"):
            request["fleet_engines"] = _json(self.recorded("fleet-limits") / "fleet.json")[
                "engines"
            ]
        tool = "python -m narwhal.deployment.host_http"
        urls = shlex.join(self.router_urls())
        script = (
            "" if verb == "status" else f"{tool} control {CONTROL_SECONDS} {urls} >&2 || exit 1\n"
        )
        script += f"exec {tool} fleet --request {shlex.quote(json.dumps(request))} {urls}\n"
        context = cast(StageContext, _FleetContext(self.directory, instance=nonce))
        result = self.gate(context, Gate("router-check", verb, ["sh", "-c", script], plain=True))
        found = remote.files(result.output).get("result.json")
        if found is None:
            raise GateOutputError(
                f"Job {result.name} returned no result; its last lines: "
                f"{output_tail(result.output)}"
            )
        document = gate_json(result, found, "result")
        if not isinstance(document, dict):
            raise GateOutputError(f"Job {result.name} returned a result that is no JSON object")
        return document

    def _router_responses(self, context: StageContext, *, completion: bool) -> None:
        fleet = _json(context.outputs("fleet-limits") / "fleet.json")
        body = json.dumps({"model": fleet["model"], "prompt": _COMPLETION_PROMPT, "max_tokens": 32})
        self._host_http(
            context,
            "router",
            "responses",
            *(["--completion", body] if completion else []),
        )

    # Live checks. Each returns the recorded value while it holds, and None once gone.

    def engine_running(self, instance: str, recorded: Any) -> Any:
        pod = self.cluster().get(POD, recorded["pod"])
        if pod is None or pod["metadata"].get("uid") != recorded["pod_uid"]:
            return None
        identity = container_identity(pod, ENGINE_CONTAINER)
        if identity is None or any(identity[k] != recorded[k] for k in identity):
            return None
        return recorded

    def sidecar_running(self, instance: str, recorded: Any) -> Any:
        pod = self.cluster().get(POD, recorded["pod"])
        if pod is None or pod["metadata"].get("uid") != recorded["pod_uid"]:
            return None
        identity = container_identity(pod, SIDECAR_CONTAINER)
        if identity is None or any(identity[k] != recorded[k] for k in identity):
            return None
        return recorded

    def routers_running(self, instance: str, recorded: Any) -> Any:
        return recorded if self._routers(self.cluster()) == recorded else None

    def link_now(self, instance: str, recorded: Any) -> Any:
        if self.dry:
            # Observing a route needs a Job on each node, which a dry pass must not start.
            return Unobserved(recorded)
        plan = self.fabric_plan()
        edge = next(edge for edge in plan.edges() if edge.name == instance)
        cluster = self.cluster()
        lost = [
            f"node {host.id} {why}"
            for host in (edge.source, edge.destination)
            if (why := self.node_lost(cluster, host.id))
        ]
        if lost:
            # No Job runs on a lost node, and no KV crosses the edge while it is lost. The
            # route is observed again on the first pass after the node returns.
            self.notes.append(
                f"link[{instance}] held, not observed: {'; '.join(lost)}; the first pass "
                "after the node returns observes it"
            )
            return Held(recorded)
        shell = JobShell(self, None)
        return {
            observation.sample.name: observation.fingerprint
            for observation in fabric.observe(plan, cast(SSH, shell), edge)
        }

    # down

    def stop(self, cluster: Cluster) -> list[kubernetes_objects.Deletion]:
        """Delete every workload the fleet controls, keeping the volumes, and return the deletions.

        The order is the routers, HAProxy, the engines and then the Jobs, each workload before the
        Services and ConfigMaps it uses. Only objects whose controlling owner is this fleet are
        deleted. It returns once their pods are gone, so a fleet started again at once finds the
        GPUs free.
        """
        pods = {pod["metadata"]["uid"] for pod in cluster.list(POD) if self.controls(cluster, pod)}
        live = [item for kind in STOP_KINDS for item in cluster.list(kind)]
        components = {
            (item["kind"], item["metadata"]["name"]): (item["metadata"].get("labels") or {}).get(
                kubernetes_objects.COMPONENT_LABEL, ""
            )
            for item in live
        }
        deletions = kubernetes_objects.prune(self.owner(), [], live)

        def order(deletion: kubernetes_objects.Deletion) -> tuple[int, int, str]:
            component = components[(deletion.kind, deletion.name)]
            rank = STOP_ORDER.index(component) if component in STOP_ORDER else len(STOP_ORDER)
            return rank, kubernetes_objects.PRUNED_KINDS.index(deletion.kind), deletion.name

        deletions = sorted(deletions, key=order)
        for deletion in deletions:
            self.remove(cluster, KINDS[deletion.kind], deletion.name)
        self._wait_gone(
            "the stopped fleet's pods",
            lambda: any(pod["metadata"].get("uid") in pods for pod in cluster.list(POD)),
        )
        return deletions

    def down(self) -> list[dict[str, Any]]:
        """Stop the routers, engines and gate Jobs of this run's fleet, keeping the volumes.

        Only a fleet this run deployed is changed. The record must be a Kubernetes run whose
        last passed access found the fleet the environment names, by uid. Reports each process
        the run recorded, and whether it ran until now.
        """
        check_directory(self.directory)
        stopped = []
        with run_record.locked(self.directory):
            record = run_record.read(self.directory)
            if record["target"] != TARGET:
                raise ValueError(f"{self.directory} holds a {record['target']} run")
            entry = record["stages"].get("access")
            if entry is None or not (self.directory / entry["directory"] / "access.json").is_file():
                self.announce(f"{self.directory}: access never ran; this run changed no fleet")
                return []
            access = _json(self.directory / entry["directory"] / "access.json")
            uid = (access.get("fleet") or {}).get("uid")
            if access.get("namespace") != self.env[NAMESPACE] or uid != self.env[FLEET_UID]:
                raise ValueError(
                    f"down changed nothing: the run deployed fleet {uid} in "
                    f"{access.get('namespace')}, and the environment names "
                    f"{self.env[FLEET_UID]} in {self.env[NAMESPACE]}; load the environment the "
                    "run used"
                )
            cluster = self.cluster()
            for entry in record["stages"].values():
                if entry["stage"] not in ("router-start", "sidecar-start", "engine-start"):
                    continue
                for process in entry["processes"]:
                    pod = cluster.get(POD, process.get("pod", process["name"]))
                    recorded = process.get("pod_uid")
                    ran = pod is not None and recorded in (None, pod["metadata"].get("uid"))
                    host = process.get("host", "cluster")
                    stopped.append({"name": process["name"], "host": host, "stopped": ran})
            self.stop(cluster)
            self.forget_started()
        return stopped

    def forget_started(self) -> None:
        """Mark the passed instances of `STOP_INVALIDATES` invalidated in the run record.

        `stop` deleted their objects. The caller holds the run lock.
        """
        if not (self.directory / run_record.RECORD).is_file():
            return
        record = run_record.read(self.directory)
        changed = False
        for entry in record["stages"].values():
            if entry["stage"] in STOP_INVALIDATES and entry["status"] == PASSED:
                entry.update(
                    status=run_record.INVALIDATED, invalidation="stop deleted the objects it made"
                )
                changed = True
        if changed:
            run_record.write(self.directory, record)


def _redacted(objects: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return the objects an attempt keeps: every ConfigMap's content by its digest only."""
    kept = copy.deepcopy([dict(item) for item in objects])
    for item in kept:
        if item.get("kind") != "ConfigMap":
            continue
        for field_name in ("data", "binaryData"):
            if field_name in item:
                item[field_name] = {
                    name: hashlib.sha256(str(value).encode()).hexdigest()
                    for name, value in item[field_name].items()
                }
    return kept


def _model_config(deployment: KubernetesDeployment, role: str) -> bytes:
    """Return the model configuration discovery read from `role`'s model volume."""
    return (
        deployment.recorded("discover") / "inspection" / role / "model-config.json"
    ).read_bytes()


def held_hca(rdma: fabric.Rdma | None, roles: Sequence[str]) -> str:
    """Return the lines a fabric sample's Job runs first, on RDMA.

    The HCA the RDMA device plugin allocated to the Job must be the one `ib_write_bw -d` names.
    That is the HCA `roles` send KV through, so the sample measures the engines' own HCA.
    """
    if rdma is None:
        return ""
    return (
        f"want={shlex.quote(rdma.device)}\n"
        f"roles={shlex.quote(', '.join(roles))}\n"
        "set -- /dev/infiniband/uverbs*\n"
        'if [ "$#" -ne 1 ] || [ ! -e "$1" ]; then\n'
        '  echo "narwhal-host: the Job holds no single RDMA verbs device under '
        '/dev/infiniband" >&2\n'
        "  exit 1\n"
        "fi\n"
        'held=$(cat "/sys/class/infiniband_verbs/${1##*/}/ibdev")\n'
        'if [ "$held" != "$want" ]; then\n'
        '  echo "narwhal-host: the RDMA device plugin allocated HCA $held to this Job, and $roles '
        "send KV through $want; give the fleet an RDMA resource that holds only $want on this "
        'node, which the engine pods and the fabric Jobs share" >&2\n'
        "  exit 1\n"
        "fi\n"
    )


class JobShell:
    """The SSH runner's `run` over gate Jobs, for the fabric stages' host scripts.

    Each script runs in a Job on the host's node, on the host network, in the narwhal-host image.
    `sample` runs a directed sample's server and client as their own Jobs.
    """

    def __init__(
        self,
        deployment: KubernetesDeployment,
        context: StageContext | None,
        *,
        kind: str = "fabric-probe",
        files: Mapping[str, bytes] | None = None,
    ) -> None:
        self.deployment = deployment
        self.context = context
        self.kind = kind
        self.files = dict(files or {})

    def _gate(self, host: Host, script: str) -> Gate:
        """Return a Job on the host's node and network that runs `script`.

        It unpacks its files where the script expects its host's deployment directory first.
        """
        archive = {}
        if self.files:
            archive = {kubernetes_gate.INPUTS: kubernetes_gate.pack(self.files)}
            unpack = (
                "from pathlib import Path; from narwhal.deployment.kubernetes_gate import unpack; "
                f"unpack(Path('{INPUT}/{kubernetes_gate.INPUTS}'), Path('{REMOTE_DIR}'))"
            )
            script = f"python -c {shlex.quote(unpack)}\n" + script
        return Gate(
            self.kind,
            f"{host.id}-{self.kind}",
            ["sh", "-c", script],
            node=host.id,
            files=archive,
            host_network=True,
            plain=True,
        )

    def _context(self) -> StageContext:
        if self.context is None:
            raise ValueError("a live fabric check runs Jobs only within a stage")
        return self.context

    def run(
        self,
        host: Host,
        stage: str,
        operation: str,
        script: str,
        payload: Path | None = None,
        reason: str | None = None,
    ) -> str:
        del stage, operation, payload, reason
        context = self.context
        if context is None:
            # A probe Job outside a stage, for `status`: its log lands beside the run record.
            context = cast(StageContext, _LiveContext(self.deployment.directory))
        return self.deployment.gate(context, self._gate(host, script)).output

    def sample(self, plan: fabric.Fabric, where: str, sample: fabric.Sample) -> bytes:
        context = self._context()
        deployment = self.deployment
        for host in (sample.source.host, sample.destination.host):
            fabric._listeners(plan, cast(SSH, self), where, host)
        server, client = fabric._client_argv(plan, sample)
        port = plan.test_port
        window = (
            fabric.SERVER_WINDOW_S
            + fabric.TCP_OMIT_S
            + max(fabric.TCP_DURATION_S, fabric.RDMA_DURATION_S)
        )
        server_script = held_hca(sample.destination.rdma, sample.destination_roles)
        server_script += f"""timeout -k 5 {window} {shlex.join(server)} &
pid=$!
until ss -Hltn "sport = :{port}" | grep -q .; do
  kill -0 "$pid" 2> /dev/null ||
    {{ echo "narwhal-host: the {server[0]} server exited" >&2; exit 1; }}
  sleep 0.1
done
echo narwhal-listening
wait "$pid"
"""
        client_script = held_hca(sample.source.rdma, sample.source_roles)
        client_script += f"""status=0
{shlex.join(client)} > /tmp/narwhal-report 2> /tmp/narwhal-client.err || status=$?
cat /tmp/narwhal-client.err >&2
printf 'narwhal-file report %s\\n' "$(base64 -w 0 < /tmp/narwhal-report)"
test "$status" -eq 0 ||
  {{ echo "narwhal-host: the {client[0]} client exited with status $status" >&2; exit 1; }}
"""
        server_gate = Gate(
            "fabric-server",
            f"{sample.name}-server",
            _shell(server_script),
            node=sample.destination.host.id,
            host_network=True,
            plain=True,
            tcp=sample.source.rdma is None,
        )
        client_gate = Gate(
            "fabric-client",
            f"{sample.name}-client",
            _shell(client_script),
            node=sample.source.host.id,
            host_network=True,
            plain=True,
            tcp=sample.source.rdma is None,
        )
        [server_name] = deployment.start_gates(context, [server_gate])
        cluster = deployment.cluster(context)
        deadline = deployment.clock() + deployment.limited(JOB_SECONDS["fabric-server"])
        while True:
            job = cluster.get(JOB, server_name) or {}
            replaced = bool(job) and bool(deployment.replaced(server_name, job))
            if (
                job
                and not replaced
                and "narwhal-listening" in deployment.job_log(cluster, job, finished=False)
            ):
                break
            finished = any(
                c.get("status") == "True" for t, c in _conditions(job).items() if t != "Suspended"
            )
            lost = deployment.node_lost(cluster, server_gate.node or "")
            if not job or replaced or finished or lost or deployment.clock() > deadline:
                # On a lost node it raises NodeLost, and on a replaced Job GateFailed.
                deployment.finish_gate(context, server_gate, server_name, where)
                raise GateFailed(
                    sample.destination.host.id,
                    f"{where} {server[0]} server",
                    4,
                    "the server did not listen",
                    context.directory / "logs",
                )
            deployment.pause(POLL_SECONDS)
        if getattr(context, "resumed", False) and _finished(cluster.get(JOB, server_name)):
            following = deployment.next_job_name(context, "fabric-client")
            if cluster.get(JOB, following) is None:
                # A resumed sample whose server window passed while no runner ran has no
                # server for its client. Its server goes, and the next pass, which adopts the
                # attempt again, measures the sample with a new one.
                deployment.remove(cluster, JOB, server_name)
                deployment.remove(cluster, CONFIG_MAP, server_name)
                raise Interrupted(
                    f"{where}: the {server[0]} server's window passed while no runner ran"
                )
        [client_name] = deployment.start_gates(context, [client_gate])
        try:
            result = deployment.finish_gate(context, client_gate, client_name, where)
        finally:
            deployment.finish_gate(context, server_gate, server_name, where)
        report = remote.files(result.output).get("report")
        if report is None:
            raise GateOutputError(f"{where}: the {client[0]} client's log holds no report")
        return report + b"\n"


@dataclass
class _KeyContext:
    """The parts of a stage context the key check's Job uses: where its log goes."""

    directory: Path
    stage: str = KEY_CHECK
    instance: str = ""


@dataclass
class _LiveContext:
    """The parts of a stage context a live probe's Job uses."""

    run_directory: Path
    stage: str = "live"
    instance: str = ""
    attempt: int = 0

    def __post_init__(self) -> None:
        self.directory = self.run_directory / "live"
        self.run_id = str(run_record.read(self.run_directory)["run_id"])
        # A live check's Jobs are deleted once read. One a stopped process left goes before its
        # name is used again.
        self.attempt = 0


@dataclass
class _FleetContext(_LiveContext):
    """The parts of a stage context a fleet request's Job uses.

    Its log lands under `fleet` of the run directory, and its name follows from the request's
    nonce.
    """

    stage: str = "fleet"

    def __post_init__(self) -> None:
        super().__post_init__()
        self.directory = self.run_directory / "fleet"


def capable(env: Mapping[str, str], capability: str) -> bool:
    """Return whether the fleet `env` describes has `capability`.

    Each capability is the fleet's, the same for every engine: the backend's or the model
    source's.
    """
    backend = launcher(env.get("NARWHAL_ENGINE_BACKEND"))
    if capability == CACHE_CAPTURE:
        return cache_capture(backend) is not None
    if capability == TRANSFER_MEASUREMENT:
        return transfer_measurement(backend) is not None
    if capability == MODEL_FETCH:
        return model_fetch.enabled(env)
    raise ValueError(f"the Kubernetes topology has no capability {capability}")


class Topology:
    """The deployment's instances, from the inputs and the outputs of passed stages."""

    def __init__(self, deployment: KubernetesDeployment) -> None:
        self.deployment = deployment

    def instances(self, scope: str) -> Sequence[str]:
        if scope == ENGINE:
            return self.deployment.engines()
        if scope == GROUP:
            path = self.deployment.recorded("cache-groups") / cache_groups.EVIDENCE
            return [group["representative"] for group in _json(path)["groups"]]
        if scope == EDGE:
            return [edge.name for edge in self.deployment.fabric_plan().edges()]
        raise ValueError(f"the Kubernetes topology has no scope {scope}")

    def capable(self, capability: str, instance: str) -> bool:
        return capable(self.deployment.env, capability)

    def related(self, relation: str, instance: str) -> Sequence[str]:
        path = self.deployment.recorded("cache-groups") / cache_groups.EVIDENCE
        group = next(g for g in _json(path)["groups"] if instance in g["roles"])
        if relation == "group":
            return [group["representative"]]
        if relation == "group_edges":
            nodes = {self.deployment.node(role) for role in group["roles"]}
            return [
                edge.name
                for edge in self.deployment.fabric_plan().edges()
                if edge.source.id in nodes
            ]
        raise ValueError(f"the Kubernetes topology has no relation {relation}")


# The name `narwhal deploy` uses for each target's deployment.
Deployment = KubernetesDeployment
