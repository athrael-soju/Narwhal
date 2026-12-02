"""The Kubernetes objects that the fleet controller derives from a `NarwhalFleet`."""

from __future__ import annotations

import base64
import copy
import gzip
import hashlib
import json
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from importlib import resources
from typing import Any

from narwhal import __version__

from ...contracts import API_GROUP as GROUP
from ..balancer import route_rules
from ..launch_engine import engine_set
from ..launch_engine.kubernetes import MODEL_VOLUME_SOURCES
from ..pipeline import supervision
from ..spec import router_settings
from ..spec.fleet_resource.identity import (
    API_VERSION,
    CONFIG_SHA256,
    ENGINE_SERVICE,
    HAPROXY_REPLICAS,
    KIND,
    MAX_ROUTER_ARGS,
    PLACEMENT_GATE,
    ROUTER_VOLUME_LIMIT,
)

MANAGER = "narwhal-controller"

NAME_LABEL = "app.kubernetes.io/name"
COMPONENT_LABEL = "app.kubernetes.io/component"
MANAGED_BY_LABEL = "app.kubernetes.io/managed-by"
VERSION_LABEL = "app.kubernetes.io/version"
CONFIG_ANNOTATION = CONFIG_SHA256
ALLOWED_LABELS = (NAME_LABEL, COMPONENT_LABEL, MANAGED_BY_LABEL, VERSION_LABEL)
ALLOWED_PREFIX = f"{GROUP}/"
# Helm, Argo CD and Flux tracking metadata. A `(key, value)` entry refuses that value only.
NEVER_COPIED: tuple[str | tuple[str, str], ...] = (
    "app.kubernetes.io/instance",
    (MANAGED_BY_LABEL, "Helm"),
    "helm.sh/chart",
    "argocd.argoproj.io/",
    "meta.helm.sh/",
    "kustomize.toolkit.fluxcd.io/",
    "helm.toolkit.fluxcd.io/",
)

ENGINE = "engine"
GATE = "gate"
HAPROXY = "haproxy"
ROUTER_SERVICE = "routers"
ROUTER_PODS = ("router-0", "router-1")
HAPROXY_PORT = 8000
GATE_KINDS = (
    "discovery",
    "prepare",
    "engine-check",
    "state",
    "pod-evidence",
    "fabric-probe",
    "transfer-measure",
    "fabric-server",
    "fabric-client",
    "sidecar-verify",
    "finalize-fleet",
    "profile",
    "calibrate",
    "preflight",
    "router-check",
    "key-check",
    "model-fetch",
)
# Gates that call engines get the key, and a key check reports its HMAC. Preparing a launch calls
# no engine, so no launch file holds the key.
CREDENTIAL_KINDS = (
    "key-check",
    "engine-check",
    "pod-evidence",
    "transfer-measure",
    "sidecar-verify",
    "finalize-fleet",
    "profile",
    "calibrate",
    "preflight",
)
# Gates that call the routers' control routes get the control token; a key check reports its HMAC.
CONTROL_KINDS = ("key-check", "router-check")
NODE_KINDS = ("discovery", "fabric-probe", "fabric-server", "fabric-client", "transfer-measure")
# The chart's admission policy allows the host network and IPC_LOCK on these and the engine pods.
HOST_NETWORK_KINDS = ("fabric-probe", "fabric-server", "fabric-client", "transfer-measure")
ACCOUNT_KIND = "sidecar-verify"
# The chart's admission policy lets these alone mount the model volume read-write.
MODEL_WRITE_KINDS = ("model-fetch",)
KEEP_ENV = "NARWHAL_GATE_KEEP"
KEEP_MOUNT = "/narwhal-keep"
STATE_MOUNT = "/narwhal-state"
INPUT_MOUNT = "/narwhal-input"
MODEL_MOUNT = "/model"
INPUT_VOLUME = "narwhal-input"
STATE_VOLUME = "narwhal-state"
MODEL_VOLUME = engine_set.MODEL_VOLUME
# A ConfigMap holds at most 1 MiB.
INPUTS_BYTES = 1024 * 1024

DNS_LABEL = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?")
DNS_NAME = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*")
DIGEST = re.compile(r"[^\s@]+@sha256:[0-9a-f]{64}")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
RESOURCE_NAME = re.compile(
    r"([a-z0-9]([-a-z0-9.]*[a-z0-9])?/)?[A-Za-z0-9]([-A-Za-z0-9_.]*[A-Za-z0-9])?"
)
QUANTITY = re.compile(r"[0-9]+(\.[0-9]+)?([KMGTPE]i?)?")
LABEL_VALUE = re.compile(r"(([A-Za-z0-9][-A-Za-z0-9_.]{0,61})?[A-Za-z0-9])?")
KEEP = re.compile(r"deploy(/[A-Za-z0-9][A-Za-z0-9._-]*)+")
# The run directories under runs/ are the controller's alone.
STATE_PATH = re.compile(r"(deploy|engines)(/[A-Za-z0-9][A-Za-z0-9._-]*)+")
FILE_NAME = re.compile(r"[-._A-Za-z0-9]+")

BACKGROUND = "Background"
RUNTIME_DEFAULT = "RuntimeDefault"
# Deletion order: workloads before what they mount.
PRUNED_KINDS = ("Deployment", "StatefulSet", "Job", "Service", "ConfigMap")

RESOLVERS = """resolvers kubernetes
    parse-resolv-conf
    resolve_retries 3
    timeout resolve 1s
    timeout retry 1s
    hold valid 1s
    hold obsolete 1s
    hold nx 1s
    hold refused 1s
    hold timeout 1s
    hold other 1s
"""


def _name(value: object, what: str, pattern: re.Pattern[str] = DNS_NAME) -> str:
    if not isinstance(value, str) or len(value) > 253 or not pattern.fullmatch(value):
        raise ValueError(f"{what} must be a Kubernetes name, not {value!r}")
    return value


def _digest(value: object, what: str) -> str:
    if not isinstance(value, str) or not DIGEST.fullmatch(value):
        raise ValueError(f"{what} must name an image by registry digest, not {value!r}")
    return value


@dataclass(frozen=True)
class Owner:
    """The fleet every derived object names as its controlling owner."""

    name: str
    uid: str
    namespace: str

    def __post_init__(self) -> None:
        _name(self.name, "the fleet's name")
        _name(self.namespace, "the fleet's namespace", DNS_LABEL)
        if not isinstance(self.uid, str) or not self.uid:
            raise ValueError("the fleet has no uid; build objects only for a stored fleet")

    @classmethod
    def of(cls, fleet: Mapping[str, Any]) -> Owner:
        """Return the owner of a fleet as the API returns it."""
        if fleet.get("apiVersion") != API_VERSION or fleet.get("kind") != KIND:
            raise ValueError(f"expected a {API_VERSION} {KIND}")
        metadata = fleet.get("metadata") or {}
        return cls(metadata.get("name", ""), metadata.get("uid", ""), metadata.get("namespace", ""))

    def reference(self) -> dict[str, Any]:
        return {
            "apiVersion": API_VERSION,
            "kind": KIND,
            "name": self.name,
            "uid": self.uid,
            "controller": True,
        }


def labels(component: str, **extra: str) -> dict[str, str]:
    """Return the selector labels of one component."""
    found = {NAME_LABEL: "narwhal", COMPONENT_LABEL: component}
    found.update({f"{ALLOWED_PREFIX}{key}": value for key, value in extra.items()})
    return found


def _version() -> str:
    """Return the installed Narwhal version as a label value, which allows no `+`."""
    value = re.sub(r"[^A-Za-z0-9_.-]", "_", __version__)[:63]
    return value.strip("_.-") or "unknown"


def metadata(
    owner: Owner,
    name: str,
    component: str,
    *,
    extra: Mapping[str, str] | None = None,
    annotations: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Return an object's metadata."""
    found = labels(component, **dict(extra or {}))
    found[MANAGED_BY_LABEL] = MANAGER
    found[VERSION_LABEL] = _version()
    document: dict[str, Any] = {
        "name": name,
        "namespace": owner.namespace,
        "labels": found,
        "ownerReferences": [owner.reference()],
    }
    if annotations:
        document["annotations"] = dict(annotations)
    _check_keys(document, name)
    return document


def denied(key: str, value: object) -> bool:
    """Return whether `NEVER_COPIED` refuses this label or annotation."""
    for entry in NEVER_COPIED:
        if isinstance(entry, tuple):
            if (key, value) == entry:
                return True
        elif key == entry or (entry.endswith("/") and key.startswith(entry)):
            return True
    return False


def _check_keys(document: Mapping[str, Any], where: str) -> None:
    for field_name in ("labels", "annotations"):
        for key, value in (document.get(field_name) or {}).items():
            if denied(key, value):
                raise ValueError(f"{where}: {field_name} may never hold {key}={value}")
            allowed = key.startswith(ALLOWED_PREFIX) or (
                field_name == "labels" and key in ALLOWED_LABELS
            )
            if not allowed:
                raise ValueError(f"{where}: {field_name} may not hold {key}")
            if field_name == "labels" and not (
                isinstance(value, str) and LABEL_VALUE.fullmatch(value)
            ):
                raise ValueError(f"{where}: label {key} has the invalid value {value!r}")


def _metadata_blocks(document: Any, path: str = "") -> Iterator[tuple[str, Mapping[str, Any]]]:
    """Return every metadata mapping an object holds."""
    if isinstance(document, Mapping):
        for key, value in document.items():
            here = f"{path}.{key}" if path else key
            if key == "metadata" and isinstance(value, Mapping):
                yield here, value
            else:
                yield from _metadata_blocks(value, here)
    elif isinstance(document, list):
        for index, value in enumerate(document):
            yield from _metadata_blocks(value, f"{path}[{index}]")


def check_metadata(document: Mapping[str, Any]) -> None:
    """Refuse an object with a label or annotation key outside the allow-list."""
    name = f"{document.get('kind')} {(document.get('metadata') or {}).get('name')}"
    for path, block in _metadata_blocks(document):
        _check_keys(block, f"{name} {path}")


def controlled(owner: Owner, document: Mapping[str, Any]) -> bool:
    """Whether the fleet is the object's controlling owner."""
    references = (document.get("metadata") or {}).get("ownerReferences") or []
    return any(
        reference.get("uid") == owner.uid
        and reference.get("kind") == KIND
        and str(reference.get("apiVersion", "")).split("/")[0] == GROUP
        and reference.get("controller") is True
        for reference in references
    )


def _finished(document: dict[str, Any]) -> dict[str, Any]:
    check_metadata(document)
    return document


CREDENTIAL = "credential"


def generated_secret(owner: Owner, name: str, key: str, value: str) -> dict[str, Any]:
    """Return an Opaque Secret that holds `value` under `key`, owned by the fleet.

    The controller creates it once and never changes it.
    """
    _name(name, "the Secret's name")
    if not re.fullmatch(r"[-._A-Za-z0-9]+", key):
        raise ValueError(f"{key!r} is not a Secret key")
    return _finished(
        {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": metadata(owner, name, CREDENTIAL),
            "type": "Opaque",
            "immutable": True,
            "data": {key: base64.b64encode(value.encode()).decode()},
        }
    )


@dataclass(frozen=True)
class ApiKey:
    """A credential in a Secret, set in the variable `env`."""

    env: str
    secret: str
    key: str

    def __post_init__(self) -> None:
        if not ENV_NAME.fullmatch(self.env):
            raise ValueError(f"the credential variable {self.env!r} is not a variable name")
        _name(self.secret, f"the {self.env} Secret")
        if not FILE_NAME.fullmatch(self.key):
            raise ValueError(f"the {self.env} Secret key {self.key!r} is not a key name")

    def reference(self) -> dict[str, str]:
        return {"name": self.secret, "key": self.key}

    def variable(self) -> dict[str, Any]:
        return {"name": self.env, "valueFrom": {"secretKeyRef": self.reference()}}


@dataclass(frozen=True)
class Fleet:
    """What every derived object of one fleet shares."""

    owner: Owner
    narwhal_image: str
    state_claim: str
    haproxy_image: str | None = None
    fabric_image: str | None = None
    api_key: ApiKey | None = None
    control_token: ApiKey | None = None
    engine_account: str | None = None
    rdma_resource: str | None = None
    model_volume: Mapping[str, Any] | None = None
    model_token: ApiKey | None = None
    cluster_domain: str = "cluster.local"
    haproxy_replicas: int = 1
    run_as_user: int = 10001
    run_as_group: int = 10001
    tolerations: tuple[Mapping[str, Any], ...] = ()

    def __post_init__(self) -> None:
        _digest(self.narwhal_image, "the Narwhal image")
        for image, what in ((self.haproxy_image, "HAProxy"), (self.fabric_image, "fabric")):
            if image is not None:
                _digest(image, f"the {what} image")
        _name(self.state_claim, "the state claim")
        _name(self.cluster_domain, "the cluster domain")
        if self.engine_account is not None:
            _name(self.engine_account, "the engines' ServiceAccount")
            if self.engine_account == ROUTER_ACCOUNT:
                raise ValueError(
                    f"the engines' ServiceAccount may not be {ROUTER_ACCOUNT}, the routers'"
                )
        if self.rdma_resource is not None and not RESOURCE_NAME.fullmatch(self.rdma_resource):
            raise ValueError(f"{self.rdma_resource!r} is not a resource name")
        if self.model_volume is not None:
            _volume_source(self.model_volume, "the model volume")
        if not isinstance(self.haproxy_replicas, int) or self.haproxy_replicas < 1:
            raise ValueError("HAProxy needs at least one replica")
        for value, what in ((self.run_as_user, "user"), (self.run_as_group, "group")):
            # 0 is root; Kubernetes takes IDs up to 2^31 - 1.
            if type(value) is not int or not 0 < value < 2**31:
                raise ValueError(f"the routers run as a non-root {what} ID, not {value!r}")
        if not all(isinstance(toleration, Mapping) for toleration in self.tolerations):
            raise ValueError("each toleration must be an object")


def _volume_source(source: Mapping[str, Any], what: str) -> None:
    if (
        not isinstance(source, Mapping)
        or len(source) != 1
        or next(iter(source)) not in MODEL_VOLUME_SOURCES
        or not isinstance(next(iter(source.values())), Mapping)
    ):
        raise ValueError(f"{what} must be one of {', '.join(MODEL_VOLUME_SOURCES)}")


def engine_pod(values: Mapping[str, Any]) -> dict[str, Any]:
    """Return the engine pod."""
    spec = copy.deepcopy(dict(values["podTemplate"]))
    limits = {values["gpuResource"]: str(values["gpus"])}
    # A ucx_tcp engine pod holds no HCA.
    if values["rdmaResource"] is not None:
        limits[values["rdmaResource"]] = "1"
    for container in [*spec["initContainers"], *spec["containers"]]:
        if "image" in container and container["image"] is None:
            container["image"] = values["image"]
        if "resources" in container and container["resources"] is None:
            container["resources"] = {"limits": dict(limits)}
    for volume in spec["volumes"]:
        if volume["name"] == MODEL_VOLUME:
            volume.update(copy.deepcopy(dict(values["modelVolume"])))
    return spec


def engines(
    fleet: Fleet, values: Mapping[str, Any], placement: Mapping[str, str] | None = None
) -> list[dict[str, Any]]:
    """Return the engines' hook ConfigMaps, headless Service and StatefulSet."""
    owner = fleet.owner
    engine_set.check(
        values,
        namespace=owner.namespace,
        narwhal_image=fleet.narwhal_image,
        api_key_secret=fleet.api_key.reference() if fleet.api_key else None,
    )
    if values["serviceName"] != ENGINE_SERVICE:
        raise ValueError(
            f"the engine URLs name the headless Service {values['serviceName']}; prepare the "
            f"engines with engine URLs in the fleet's Service {ENGINE_SERVICE}"
        )
    # The fabric and discovery gates read these from the fleet, so the pods must use the same.
    if values["rdmaResource"] is not None and values["rdmaResource"] != fleet.rdma_resource:
        raise ValueError(
            f"the engine pods request RDMA resource {values['rdmaResource']} and the fleet "
            f"names {fleet.rdma_resource}; prepare the engines with the fleet's RDMA resource"
        )
    if values["modelVolume"] != fleet.model_volume:
        raise ValueError(
            "the engine pods mount another model volume than the fleet names; prepare the "
            "engines with the fleet's model volume"
        )
    service = ENGINE_SERVICE
    spec = engine_pod(values)
    if claimed := [
        volume["name"]
        for volume in spec["volumes"]
        if "persistentVolumeClaim" in volume and volume["name"] != MODEL_VOLUME
    ]:
        raise ValueError(f"the engine pods mount the claims of {', '.join(claimed)}")
    account = spec.get("serviceAccountName")
    if account != fleet.engine_account:
        raise ValueError(
            f"the engine pods run as ServiceAccount {account} and the fleet's engines run as "
            f"{fleet.engine_account}; prepare the engines with the fleet's ServiceAccount"
        )
    count = int(values["count"])
    if placement:
        roles = [f"engine-{n}" for n in range(1, count + 1)]
        for role in roles:
            if role not in placement:
                raise ValueError(
                    f"placement names no node for {role}; every engine pod runs on the node "
                    "discovery measured it on"
                )
            _name(placement[role], f"{role}'s node")
        spec["schedulingGates"] = [{"name": PLACEMENT_GATE}]
    if fleet.tolerations:
        spec["tolerations"] = [*spec.get("tolerations", []), *map(dict, fleet.tolerations)]
    documents: list[dict[str, Any]] = []
    for item in values["configMaps"]:
        name = _name(item["metadata"]["name"], "an engine ConfigMap")
        document: dict[str, Any] = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": metadata(owner, name, ENGINE),
        }
        document.update({k: item[k] for k in ("immutable", "data", "binaryData") if k in item})
        documents.append(document)
    selector = labels(ENGINE)
    documents.append(
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": metadata(owner, service, ENGINE),
            "spec": {
                "clusterIP": "None",
                # The gate Jobs and routers reach an engine by its pod name before it is ready.
                "publishNotReadyAddresses": True,
                "selector": selector,
            },
        }
    )
    documents.append(
        {
            "apiVersion": "apps/v1",
            "kind": "StatefulSet",
            "metadata": metadata(owner, engine_set.STATEFULSET, ENGINE),
            "spec": {
                "serviceName": service,
                "replicas": count,
                "ordinals": {"start": 1},
                "podManagementPolicy": "Parallel",
                # Only a drain and readmission replaces an engine.
                "updateStrategy": {"type": "OnDelete"},
                "selector": {"matchLabels": selector},
                "template": {"metadata": {"labels": dict(selector)}, "spec": spec},
            },
        }
    )
    return [_finished(document) for document in documents]


def job_name(kind: str, uid: str, stage: str, instance: str, attempt: int, index: int) -> str:
    """Return the name of the Job of gate `index` in one attempt of a stage instance.

    The name is the same on every replay, so a create that conflicts adopts the existing Job.
    """
    if kind not in GATE_KINDS:
        raise ValueError(f"{kind!r} is no gate kind")
    seed = json.dumps([uid, stage, instance, attempt, index], separators=(",", ":"))
    return f"{kind}-{hashlib.sha256(seed.encode()).hexdigest()[:12]}"


@dataclass(frozen=True)
class GateJob:
    """One gate Job: its kind, command, time limit, keep directory, placement and mounts."""

    name: str
    kind: str
    command: Sequence[str]
    deadline_seconds: int
    keep: str
    node: str | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    resources: Mapping[str, str] = field(default_factory=dict)
    image: str | None = None
    runtime_class: str | None = None
    host_network: bool = False
    inputs: str | None = None
    model_volume: Mapping[str, Any] | None = None
    service_account: bool = False
    run: str | None = None
    state: Mapping[str, bool] = field(default_factory=dict)
    # A fabric sample over TCP, as between ucx_tcp engines: it opens no RDMA device.
    tcp: bool = False
    model_writes: bool = False

    def __post_init__(self) -> None:
        _name(self.name, "a Job's name", DNS_LABEL)
        if self.kind not in GATE_KINDS:
            raise ValueError(f"{self.name}: {self.kind!r} is no gate kind")
        if not self.command or not all(isinstance(part, str) for part in self.command):
            raise ValueError(f"{self.name}: the command must be a list of strings")
        if not isinstance(self.deadline_seconds, int) or self.deadline_seconds < 1:
            raise ValueError(f"{self.name}: the time limit must be a positive whole second")
        if not isinstance(self.keep, str) or not KEEP.fullmatch(self.keep):
            raise ValueError(
                f"{self.name}: keep must be a directory under deploy/, not {self.keep!r}"
            )
        if self.node is not None:
            _name(self.node, f"{self.name}'s node")
        elif self.kind in NODE_KINDS:
            raise ValueError(
                f"{self.name}: a {self.kind} Job runs on the node it inspects; name it"
            )
        for name, value in self.env.items():
            if not ENV_NAME.fullmatch(name) or not isinstance(value, str):
                raise ValueError(f"{self.name}: invalid variable {name!r}")
            if name == KEEP_ENV:
                raise ValueError(f"{self.name}: {KEEP_ENV} is the Job's own")
        for name, quantity in self.resources.items():
            if not RESOURCE_NAME.fullmatch(name) or not QUANTITY.fullmatch(str(quantity)):
                raise ValueError(f"{self.name}: invalid resource {name}={quantity!r}")
        if self.image is not None:
            _digest(self.image, f"{self.name}'s image")
        if self.runtime_class is not None:
            _name(self.runtime_class, f"{self.name}'s runtime class")
        if self.inputs is not None:
            _name(self.inputs, f"{self.name}'s inputs ConfigMap")
        if self.model_volume is not None:
            _volume_source(self.model_volume, f"{self.name}'s model volume")
        if self.host_network and self.kind not in HOST_NETWORK_KINDS:
            raise ValueError(
                f"{self.name}: only {', '.join(HOST_NETWORK_KINDS)} Jobs run on the host network"
            )
        if self.service_account and self.kind != ACCOUNT_KIND:
            raise ValueError(
                f"{self.name}: only a {ACCOUNT_KIND} Job runs as the engines' ServiceAccount"
            )
        if self.run is not None and not LABEL_VALUE.fullmatch(self.run):
            raise ValueError(f"{self.name}: the run id {self.run!r} is no label value")
        for path, writes in self.state.items():
            if not isinstance(path, str) or not STATE_PATH.fullmatch(path):
                raise ValueError(
                    f"{self.name}: a gate mounts directories under deploy/ or engines/ of the "
                    f"state volume, not {path!r}"
                )
            if not isinstance(writes, bool):
                raise ValueError(f"{self.name}: say whether the gate writes {path}")
        if self.state and (self.image is not None or self.kind.startswith("fabric-")):
            raise ValueError(
                f"{self.name}: only a gate in the controller's own image mounts the state volume"
            )
        if self.tcp and self.kind not in ("fabric-server", "fabric-client"):
            raise ValueError(f"{self.name}: only a fabric sample runs over TCP")
        if self.model_writes and (self.kind not in MODEL_WRITE_KINDS or self.model_volume is None):
            raise ValueError(
                f"{self.name}: only a {', '.join(MODEL_WRITE_KINDS)} Job writes a model volume, "
                "which it names"
            )
        if self.model_writes and self.image is not None:
            raise ValueError(f"{self.name}: a gate that writes the model runs the Narwhal image")


def _gate_labels(gate: GateJob) -> dict[str, str]:
    extra = {"gate": gate.kind}
    if gate.run:
        extra["run"] = gate.run
    return extra


def job(fleet: Fleet, gate: GateJob) -> dict[str, Any]:
    """Return the Job of one gate, which runs once within its time limit."""
    fabric = gate.kind.startswith("fabric-")
    probe = gate.kind == "fabric-probe"
    rdma = fabric and not gate.tcp and (not probe or fleet.rdma_resource is not None)
    if fabric and not fleet.fabric_image:
        raise ValueError(
            f"gate {gate.name} needs the narwhal-host image: spec.images.host, or the narwhal "
            "chart's images.host"
        )
    if rdma and not probe and not fleet.rdma_resource:
        raise ValueError(f"gate {gate.name} measures the engines' RDMA resource; name it first")
    if gate.service_account and not fleet.engine_account:
        raise ValueError(f"gate {gate.name} runs as the engines' ServiceAccount; name it first")
    model = gate.model_volume
    if model is None and gate.kind == "discovery":
        model = fleet.model_volume
    env: list[dict[str, Any]] = [{"name": KEEP_ENV, "value": KEEP_MOUNT}]
    # The kubelet expands `$$` and `$(NAME)` in a container's command and environment; a gate's
    # scripts and values reach its shell as written.
    env += [{"name": name, "value": engine_set.escape(gate.env[name])} for name in sorted(gate.env)]
    if fleet.api_key and gate.kind in CREDENTIAL_KINDS:
        env.append(fleet.api_key.variable())
    if fleet.control_token and gate.kind in CONTROL_KINDS:
        env.append(fleet.control_token.variable())
    if fleet.model_token and gate.kind in MODEL_WRITE_KINDS:
        env.append(fleet.model_token.variable())
    container: dict[str, Any] = {
        "name": GATE,
        "image": gate.image or (fleet.fabric_image if fabric else fleet.narwhal_image),
        "command": [engine_set.escape(part) for part in gate.command],
        "env": env,
    }
    if rdma or gate.resources:
        limits: dict[str, str] = {}
        if rdma:
            assert fleet.rdma_resource is not None
            limits[fleet.rdma_resource] = "1"
        limits.update({name: str(gate.resources[name]) for name in sorted(gate.resources)})
        container["resources"] = {"limits": limits}
    if fabric:
        capabilities: dict[str, list[str]] = {"drop": ["ALL"]}
        if rdma and not probe:
            # RDMA memory registration locks memory; the probe registers none.
            capabilities["add"] = ["IPC_LOCK"]
        container["securityContext"] = {
            "allowPrivilegeEscalation": False,
            "capabilities": capabilities,
        }
    mounts: list[dict[str, Any]] = [
        {"name": STATE_VOLUME, "mountPath": KEEP_MOUNT, "subPath": gate.keep}
    ]
    for path in sorted(gate.state):
        mount = {"name": STATE_VOLUME, "mountPath": f"{STATE_MOUNT}/{path}", "subPath": path}
        mounts.append(mount if gate.state[path] else {**mount, "readOnly": True})
    if gate.inputs:
        mounts.append({"name": INPUT_VOLUME, "mountPath": INPUT_MOUNT, "readOnly": True})
    if model and gate.model_writes:
        mounts.append({"name": MODEL_VOLUME, "mountPath": MODEL_MOUNT})
        model = {
            kind: {name: value for name, value in settings.items() if name != "readOnly"}
            for kind, settings in model.items()
        }
    elif model:
        mounts.append({"name": MODEL_VOLUME, "mountPath": MODEL_MOUNT, "readOnly": True})
    container["volumeMounts"] = mounts
    volumes: list[dict[str, Any]] = [
        {"name": STATE_VOLUME, "persistentVolumeClaim": {"claimName": fleet.state_claim}}
    ]
    if gate.inputs:
        volumes.append({"name": INPUT_VOLUME, "configMap": {"name": gate.inputs}})
    if model:
        volumes.append({"name": MODEL_VOLUME, **copy.deepcopy(dict(model))})
    spec: dict[str, Any] = {
        "restartPolicy": "Never",
        "enableServiceLinks": False,
        # The chart's admission policy refuses a pod outside the engines without a seccomp filter.
        "securityContext": {"seccompProfile": {"type": RUNTIME_DEFAULT}},
    }
    if not fabric and gate.image is None:
        # The attestation sidecars share their published attempts with the controller's group.
        spec["securityContext"].update(
            runAsUser=fleet.run_as_user, runAsGroup=fleet.run_as_group, runAsNonRoot=True
        )
    if gate.service_account:
        spec["serviceAccountName"] = fleet.engine_account
        spec["automountServiceAccountToken"] = True
    else:
        spec["automountServiceAccountToken"] = False
    if gate.node:
        spec["nodeName"] = gate.node
        if fleet.tolerations:
            spec["tolerations"] = [dict(toleration) for toleration in fleet.tolerations]
    if gate.runtime_class:
        spec["runtimeClassName"] = gate.runtime_class
    if fabric or gate.host_network:
        spec["hostNetwork"] = True
        spec["dnsPolicy"] = "ClusterFirstWithHostNet"
    spec["containers"] = [container]
    spec["volumes"] = volumes
    extra = _gate_labels(gate)
    return _finished(
        {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": metadata(fleet.owner, gate.name, GATE, extra=extra),
            "spec": {
                "backoffLimit": 0,
                # A pod the cluster evicts, preempts or ends for a node shutdown fails nothing:
                # the Job starts another, within its time limit.
                "podFailurePolicy": {
                    "rules": [
                        {"action": "Ignore", "onPodConditions": [{"type": "DisruptionTarget"}]}
                    ]
                },
                "activeDeadlineSeconds": gate.deadline_seconds,
                "template": {"metadata": {"labels": labels(GATE, **extra)}, "spec": spec},
            },
        }
    )


def inputs(fleet: Fleet, gate: GateJob, files: Mapping[str, bytes]) -> dict[str, Any]:
    """Return the ConfigMap a gate's `inputs` names, holding `files`."""
    if gate.inputs is None:
        raise ValueError(f"gate {gate.name} names no inputs ConfigMap")
    for name in files:
        if not FILE_NAME.fullmatch(name):
            raise ValueError(f"gate {gate.name}: {name!r} is not a ConfigMap key")
    data = {name: base64.b64encode(files[name]).decode() for name in sorted(files)}
    if sum(len(name) + len(value) for name, value in data.items()) > INPUTS_BYTES:
        raise ValueError(f"gate {gate.name}: its inputs exceed a ConfigMap's 1 MiB")
    return _finished(
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": metadata(fleet.owner, gate.inputs, GATE, extra=_gate_labels(gate)),
            "binaryData": data,
        }
    )


def deployment_status(fleet: Fleet, document: Mapping[str, Any]) -> dict[str, Any]:
    """Return the ConfigMap that gives the routers the run's `narwhal.deployment-status`."""
    data = json.dumps(document, indent=2, sort_keys=True) + "\n"
    if len(DEPLOYMENT_STATUS_KEY) + len(data.encode()) > INPUTS_BYTES:
        raise ValueError("the deployment status exceeds a ConfigMap's 1 MiB")
    return _finished(
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": metadata(fleet.owner, DEPLOYMENT_STATUS, ROUTER),
            "data": {DEPLOYMENT_STATUS_KEY: data},
        }
    )


def sidecar_targets(fleet: Fleet, addresses: Sequence[str]) -> dict[str, Any]:
    """Return the ConfigMap that lists each engine's attestation sidecar as `host:port`."""
    targets = [{"targets": list(addresses)}] if addresses else []
    return _finished(
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": metadata(fleet.owner, SIDECAR_TARGETS, ENGINE),
            "data": {SIDECAR_TARGETS_KEY: json.dumps(targets, indent=2) + "\n"},
        }
    )


def haproxy_config(namespace: str, cluster_domain: str) -> str:
    """Return deploy/ha/haproxy.cfg, forwarding only `SERVING_ROUTES`."""
    config = resources.files("narwhal.deployment").joinpath("haproxy.cfg").read_text()
    bind = f"    bind :{HAPROXY_PORT}\n"
    if config.count(bind) != 1:
        raise ValueError(f"deploy/ha/haproxy.cfg has no single line {bind.strip()!r}")
    config = config.replace(bind, bind + route_rules())
    domain = f"{ROUTER_SERVICE}.{namespace}.svc.{cluster_domain}"
    for server, pod in zip("ab", ROUTER_PODS, strict=True):
        placeholder = f"server router-{server} ROUTER_{server.upper()}_ADDRESS:{HAPROXY_PORT}"
        if placeholder not in config:
            raise ValueError(f"deploy/ha/haproxy.cfg has no line {placeholder!r}")
        address = f"server router-{server} {pod}.{domain}:{HAPROXY_PORT}"
        config = config.replace(placeholder, f"{address} resolvers kubernetes init-addr none")
    return f"{config}\n{RESOLVERS}"


# Seconds an HAProxy pod stays on a node that stopped answering, instead of the default 300.
HAPROXY_EVICTION_SECONDS = 30
NODE_LOST_TAINTS = ("node.kubernetes.io/unreachable", "node.kubernetes.io/not-ready")


def spread(selector: Mapping[str, str]) -> list[dict[str, Any]]:
    """Return a pod anti-affinity that spreads pods of `selector` across nodes."""
    return [
        {
            "maxSkew": 1,
            "topologyKey": "kubernetes.io/hostname",
            "whenUnsatisfiable": "DoNotSchedule",
            "nodeTaintsPolicy": "Honor",
            "labelSelector": {"matchLabels": dict(selector)},
        }
    ]


def haproxy_replicas(nodes: Iterable[str]) -> int:
    """Return the HAProxy pod count when the fleet sets none."""
    return max(1, min(HAPROXY_REPLICAS, len(set(nodes))))


def haproxy(fleet: Fleet) -> list[dict[str, Any]]:
    """Return HAProxy's ConfigMap, Deployment and Service in front of the router pair."""
    if fleet.haproxy_image is None:
        raise ValueError("HAProxy needs its image")
    owner = fleet.owner
    config = haproxy_config(owner.namespace, fleet.cluster_domain)
    selector = labels(HAPROXY)
    digest = hashlib.sha256(config.encode()).hexdigest()
    documents: list[dict[str, Any]] = [
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": metadata(owner, HAPROXY, HAPROXY),
            "data": {"haproxy.cfg": config},
        },
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": metadata(owner, HAPROXY, HAPROXY),
            "spec": {
                "replicas": fleet.haproxy_replicas,
                "selector": {"matchLabels": selector},
                "template": {
                    "metadata": {
                        "labels": dict(selector),
                        "annotations": {CONFIG_ANNOTATION: digest},
                    },
                    "spec": {
                        "enableServiceLinks": False,
                        "automountServiceAccountToken": False,
                        "securityContext": {"seccompProfile": {"type": RUNTIME_DEFAULT}},
                        "topologySpreadConstraints": spread(selector),
                        "tolerations": [
                            {
                                "key": taint,
                                "operator": "Exists",
                                "effect": "NoExecute",
                                "tolerationSeconds": HAPROXY_EVICTION_SECONDS,
                            }
                            for taint in NODE_LOST_TAINTS
                        ],
                        "containers": [
                            {
                                "name": HAPROXY,
                                "image": fleet.haproxy_image,
                                "ports": [{"name": "http", "containerPort": HAPROXY_PORT}],
                                "volumeMounts": [
                                    {
                                        "name": "config",
                                        "mountPath": "/usr/local/etc/haproxy",
                                        "readOnly": True,
                                    }
                                ],
                            }
                        ],
                        "volumes": [{"name": "config", "configMap": {"name": HAPROXY}}],
                    },
                },
            },
        },
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": metadata(owner, HAPROXY, HAPROXY),
            "spec": {
                "selector": selector,
                "ports": [{"name": "http", "port": HAPROXY_PORT, "targetPort": "http"}],
            },
        },
    ]
    return [_finished(document) for document in documents]


ROUTER = "router"
ROUTER_SET = "router"
# The chart makes this ServiceAccount and its Role; the controller holds no RBAC verbs.
ROUTER_ACCOUNT = "narwhal-router"
ROUTER_LEASE = "narwhal-router"
ROUTER_PORT = 8000
ROUTER_PROBE_SECONDS = 2
ROUTER_HOME = "/narwhal-router"
ROUTER_VOLUME = "router-state"
API_VOLUME = "narwhal-api"
TOKEN_MOUNT = "/var/run/secrets/kubernetes.io/serviceaccount"
TOKEN_SECONDS = 3600
TMP_VOLUME = "tmp"
TMP_MOUNT = "/tmp"
TMP_LIMIT = "64Mi"
DEPLOYMENT_STATUS = "deployment-status"
DEPLOYMENT_STATUS_KEY = "deployment-status.json"
DEPLOYMENT_STATUS_MOUNT = "/narwhal-deployment"
SIDECAR_TARGETS = "sidecar-targets"
SIDECAR_TARGETS_KEY = "sidecars.json"
# Files travel gzip-compressed in parts of ROUTER_PART_BYTES, as binaryData keys `<file>.gz.<n>`.
ROUTER_FLEET_MAP = "router-fleet"
ROUTER_FLEET_VOLUME = "router-fleet"
ROUTER_PACKED_VOLUME = "router-fleet-packed"
ROUTER_PACKED_MOUNT = "/narwhal-router-packed"
ROUTER_UNPACKED_MOUNT = "/narwhal-router-fleet"
ROUTER_UNPACK = "unpack"
ROUTER_PART_BYTES = 1000 * 1024
ROUTER_FLEET_MAPS = 16
ROUTER_UNPACK_SCRIPT = """\
import gzip, hashlib, json, os, sys
pins, source, target = json.loads(sys.argv[1]), sys.argv[2], sys.argv[3]
parts = {}
for key in sorted(os.listdir(source)):
    if key.startswith(".."):
        continue
    name, separator, index = key.rpartition(".gz.")
    if not separator or name not in pins or not index.isdigit():
        sys.exit(f"narwhal: {source}/{key} is no part of a file the pod pins")
    parts.setdefault(name, {})[int(index)] = key
for name, pinned in sorted(pins.items()):
    found = parts.get(name, {})
    if not found or sorted(found) != list(range(len(found))):
        sys.exit(f"narwhal: {source} lacks parts of {name}")
    packed = b""
    for index in range(len(found)):
        with open(os.path.join(source, found[index]), "rb") as stream:
            packed += stream.read()
    data = gzip.decompress(packed)
    if hashlib.sha256(data).hexdigest() != pinned:
        sys.exit(f"narwhal: {name} differs from the SHA-256 the pod pins")
    path = os.path.join(target, name)
    with open(path + ".pending", "wb") as stream:
        stream.write(data)
    os.chmod(path + ".pending", 0o444)
    os.replace(path + ".pending", path)
"""
ROUTER_FLEET = re.compile(
    r"deploy(/[A-Za-z0-9][A-Za-z0-9._-]*)+/[A-Za-z0-9_-][A-Za-z0-9._-]*\.json"
)
ROUTER_ARG_LENGTH = 256
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# More options may not set these again: argparse takes the last value, so a repeat would move a
# router off the Lease that fences the pair.
ROUTER_OPTIONS = (
    "--fleet",
    "--host",
    "--port",
    "--journal",
    "--kubernetes-lease",
    "--lease-path",
    "--lease-witness",
    "--lease-url",
    "--router-id",
    "--standby-of",
    "--first-start-primary",
    "--deployment-status",
)
# Anything else with a leading dash is refused: --help, --version and -h exit, -- ends option
# parsing, and an abbreviation or unknown option stops the router at start.
ROUTER_SERVE_OPTIONS = (
    "--log-level",
    "--max-concurrent",
    "--graceful-timeout",
    "--shutdown-drain",
    "--standby-probe-interval",
    "--standby-takeover-after",
    "--standby-max-handoff-age",
    "--lease-ttl",
    "--lease-renew-interval",
    "--lease-safety-margin",
    "--resume",
)
NEGATIVE_NUMBER = re.compile(r"-[0-9.]+")

ROUTER_VOLUME_CHECK = """\
home = os.getcwd()
probe = os.path.join(home, f".narwhal-write-check-{os.getpid()}")
try:
    os.close(os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    os.unlink(probe)
except OSError as error:
    sys.exit(
        f"narwhal: the router volume {home} is not writable by UID {os.getuid()}: {error}. "
        "Delete this router's router-state PVC if an earlier image wrote it."
    )
"""

ROUTER_START = """\
# Start one router of the pair, router-0 or router-1, with the narwhal-serve arguments after
# its own. The routers elect the primary through the Kubernetes Lease. On the first install,
# router-0 finds no handoff at its state path and starts with --first-start-primary: it claims
# the Lease while the Lease is absent, and otherwise shadows the other router. Every other
# start is a standby of the other router, as a supervisor restarts a router of the pair.
import json
import os
import sys

{check}
name = os.environ["NARWHAL_POD_NAME"]
base, _, index = name.rpartition("-")
peer = f"http://{base}-{1 - int(index)}.{os.environ['NARWHAL_ROUTERS_DOMAIN']}:8000"
arguments = sys.argv[1:]
with open(arguments[arguments.index("--fleet") + 1]) as stream:
    recovery = json.load(stream).get("recovery") or {}
saved = os.path.exists(recovery.get("state_path", "runs/state.json"))
standby = ["--standby-of", peer]
if index == "0" and not saved:
    standby.append("--first-start-primary")
argv = [sys.executable, "-I", "-m", "narwhal.cli", *arguments, "--router-id", name, *standby]
os.execv(sys.executable, argv)  # noqa: S606 - the router replaces this process
""".replace("{check}\n", ROUTER_VOLUME_CHECK)


def _option_problem(argument: str) -> str:
    """Return why a fleet may not add this narwhal-serve argument.

    The result is "" for an option of ROUTER_SERVE_OPTIONS or a value.
    """
    if not argument.startswith("-") or NEGATIVE_NUMBER.fullmatch(argument):
        return ""
    option = argument.split("=", 1)[0]
    if option in ROUTER_SERVE_OPTIONS:
        return ""
    for reserved in ROUTER_OPTIONS:
        if option.startswith("--") and reserved.startswith(option):
            return f"sets {reserved}, the pair's own"
    return f"is no option the pair takes; it takes {', '.join(ROUTER_SERVE_OPTIONS)}"


@dataclass(frozen=True)
class Routers:
    """The router pair's settings."""

    fleet_file: str
    files: Mapping[str, bytes]
    storage_class: str = ""
    size: str = ""
    args: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.fleet_file, str) or not ROUTER_FLEET.fullmatch(self.fleet_file):
            raise ValueError(
                "the routers' fleet file must be a .json path under deploy/ of the state volume, "
                f"with no hidden or parent part, not {self.fleet_file!r}"
            )
        if self.fleet_file.rpartition("/")[2] not in self.files:
            raise ValueError(f"the routers' files hold no {self.fleet_file.rpartition('/')[2]}")
        for name, content in self.files.items():
            if not FILE_NAME.fullmatch(name) or not isinstance(content, bytes):
                raise ValueError(f"the routers' file {name!r} is not a ConfigMap key and bytes")
        if self.storage_class:
            _name(self.storage_class, "the routers' storage class")
            if not self.size:
                raise ValueError("the routers' volume claim needs a size")
        if self.size and (not isinstance(self.size, str) or not QUANTITY.fullmatch(self.size)):
            raise ValueError(f"the routers' volume size {self.size!r} is not a quantity")
        if not isinstance(self.args, tuple) or len(self.args) > MAX_ROUTER_ARGS:
            raise ValueError(f"the routers take a tuple of at most {MAX_ROUTER_ARGS} options")
        for argument in self.args:
            if (
                not isinstance(argument, str)
                or len(argument) > ROUTER_ARG_LENGTH
                or CONTROL.search(argument)
            ):
                raise ValueError(f"the router option {argument!r} is not a printable string")
            if problem := _option_problem(argument):
                raise ValueError(f"the router option {argument} {problem}")

    @classmethod
    def of(cls, spec: Mapping[str, Any], fleet_file: str, files: Mapping[str, bytes]) -> Routers:
        """Return the settings in a fleet's `spec.routers`."""
        return cls(
            fleet_file,
            dict(files),
            spec.get("storageClassName", ""),
            spec.get("size", ""),
            tuple(spec.get("args") or ()),
        )

    def fleet_map(self) -> str:
        """Return the name that the ConfigMaps holding `files` start with."""
        digest = hashlib.sha256()
        for name in sorted(self.files):
            digest.update(hashlib.sha256(name.encode()).digest())
            digest.update(hashlib.sha256(self.files[name]).digest())
        return f"{ROUTER_FLEET_MAP}-{digest.hexdigest()[:12]}"

    def stop_timeout(self) -> int:
        """Return the seconds a router pod has after SIGTERM."""
        document = json.loads(self.files[self.fleet_file.rpartition("/")[2]])
        if not isinstance(document, dict):
            raise ValueError(f"the routers' fleet file {self.fleet_file} is not a JSON object")
        return supervision.stop_timeout(router_settings.drain_seconds(document, self.args))

    def pins(self) -> dict[str, str]:
        """Return the SHA-256 of each file, which the router pod's init container checks."""
        return {name: hashlib.sha256(self.files[name]).hexdigest() for name in sorted(self.files)}

    def packed(self) -> list[dict[str, bytes]]:
        """Return the binaryData of each ConfigMap."""
        maps: list[dict[str, bytes]] = [{}]
        used = 0
        for name in sorted(self.files):
            # No timestamp, so the same files give the same parts and names.
            compressed = gzip.compress(self.files[name], compresslevel=9, mtime=0)
            for index, start in enumerate(range(0, len(compressed), ROUTER_PART_BYTES)):
                key = f"{name}.gz.{index}"
                part = compressed[start : start + ROUTER_PART_BYTES]
                if maps[-1] and used + len(key) + len(part) > INPUTS_BYTES:
                    maps.append({})
                    used = 0
                maps[-1][key] = part
                used += len(key) + len(part)
        if len(maps) > ROUTER_FLEET_MAPS:
            raise ValueError(
                f"the routers' fleet file, profiles and calibration take {len(maps)} ConfigMaps "
                f"of 1 MiB compressed, more than {ROUTER_FLEET_MAPS} ({self.fleet_map()}); "
                "calibrate fewer input lengths or samples"
            )
        return maps

    def unpacked_limit(self) -> str:
        """Return the size limit of the emptyDir the files are unpacked to."""
        total = sum(len(content) for content in self.files.values())
        return f"{-(-total // (1024 * 1024)) + 1}Mi"

    def volume(self) -> dict[str, Any] | None:
        """Return the router's own volume when it is an emptyDir, or None for a claim."""
        if self.storage_class:
            return None
        return {"name": ROUTER_VOLUME, "emptyDir": {"sizeLimit": self.size or ROUTER_VOLUME_LIMIT}}

    def claims(self) -> list[dict[str, Any]]:
        """Return the StatefulSet's volume claim templates."""
        if not self.storage_class:
            return []
        return [
            {
                "metadata": {"name": ROUTER_VOLUME},
                "spec": {
                    "accessModes": ["ReadWriteOnce"],
                    "storageClassName": self.storage_class,
                    "resources": {"requests": {"storage": self.size}},
                },
            }
        ]


def router_fleet(fleet: Fleet, settings: Routers) -> list[dict[str, Any]]:
    """Return the ConfigMaps that give the routers the fleet file and the files beside it."""
    base = settings.fleet_map()
    return [
        _finished(
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": metadata(fleet.owner, f"{base}-{index}", ROUTER),
                "binaryData": {
                    key: base64.b64encode(part).decode() for key, part in sorted(data.items())
                },
                "immutable": True,
            }
        )
        for index, data in enumerate(settings.packed())
    ]


def router_unpack(fleet: Fleet, settings: Routers) -> dict[str, Any]:
    """Return the router pod's init container, which unpacks the routers' files."""
    return {
        "name": ROUTER_UNPACK,
        "image": fleet.narwhal_image,
        "command": [
            "python3",
            "-I",
            "-c",
            ROUTER_UNPACK_SCRIPT,
            engine_set.escape(json.dumps(settings.pins(), sort_keys=True)),
            ROUTER_PACKED_MOUNT,
            ROUTER_UNPACKED_MOUNT,
        ],
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        },
        "volumeMounts": [
            {"name": ROUTER_PACKED_VOLUME, "mountPath": ROUTER_PACKED_MOUNT, "readOnly": True},
            {"name": ROUTER_FLEET_VOLUME, "mountPath": ROUTER_UNPACKED_MOUNT},
        ],
    }


def routers(fleet: Fleet, settings: Routers) -> list[dict[str, Any]]:
    """Return the routers' fleet file ConfigMaps and the router pair's Service and StatefulSet."""
    owner = fleet.owner
    domain = f"{ROUTER_SERVICE}.{owner.namespace}.svc.{fleet.cluster_domain}"
    folder = settings.fleet_file.rpartition("/")[0]
    selector = labels(ROUTER)
    packed = router_fleet(fleet, settings)
    command = [
        "python3",
        "-I",
        "-c",
        ROUTER_START,
        "--fleet",
        f"{STATE_MOUNT}/{settings.fleet_file}",
        "--host",
        "$(NARWHAL_POD_IP)",
        "--port",
        str(ROUTER_PORT),
        "--journal",
        f"{ROUTER_HOME}/journal.jsonl",
        "--kubernetes-lease",
        ROUTER_LEASE,
        "--deployment-status",
        f"{DEPLOYMENT_STATUS_MOUNT}/{DEPLOYMENT_STATUS_KEY}",
        # The kubelet expands $(NAME) in a command; a fleet's option stays as written.
        *(engine_set.escape(argument) for argument in settings.args),
    ]
    env: list[dict[str, Any]] = [
        {"name": "NARWHAL_POD_IP", "valueFrom": {"fieldRef": {"fieldPath": "status.podIP"}}},
        {"name": "NARWHAL_POD_NAME", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}},
        {"name": "NARWHAL_ROUTERS_DOMAIN", "value": domain},
    ]
    if fleet.api_key:
        env.append(fleet.api_key.variable())
    if fleet.control_token is None:
        raise ValueError("the routers need the control token's Secret, spec.controlTokenSecret")
    env.append(fleet.control_token.variable())
    container = {
        "name": ROUTER,
        "image": fleet.narwhal_image,
        "command": command,
        "env": env,
        "workingDir": ROUTER_HOME,
        "ports": [{"name": "http", "containerPort": ROUTER_PORT}],
        # /health answers 200 on the primary and a standby, and 503 once the router lost its Lease.
        "readinessProbe": {
            "httpGet": {"path": "/health", "port": "http"},
            "periodSeconds": ROUTER_PROBE_SECONDS,
            "timeoutSeconds": ROUTER_PROBE_SECONDS,
            # A router busy enough to miss one answer stays Ready.
            "failureThreshold": 3,
        },
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        },
        "volumeMounts": [
            {
                "name": ROUTER_FLEET_VOLUME,
                "mountPath": f"{STATE_MOUNT}/{folder}",
                "readOnly": True,
            },
            {"name": API_VOLUME, "mountPath": TOKEN_MOUNT, "readOnly": True},
            {"name": ROUTER_VOLUME, "mountPath": ROUTER_HOME},
            {"name": TMP_VOLUME, "mountPath": TMP_MOUNT},
            {"name": DEPLOYMENT_STATUS, "mountPath": DEPLOYMENT_STATUS_MOUNT, "readOnly": True},
        ],
    }
    token = {
        "name": API_VOLUME,
        "projected": {
            "defaultMode": 0o444,
            "sources": [
                {"serviceAccountToken": {"path": "token", "expirationSeconds": TOKEN_SECONDS}},
                {
                    "configMap": {
                        "name": "kube-root-ca.crt",
                        "items": [{"key": "ca.crt", "path": "ca.crt"}],
                    }
                },
                {
                    "downwardAPI": {
                        "items": [
                            {
                                "path": "namespace",
                                "fieldRef": {"fieldPath": "metadata.namespace"},
                            }
                        ]
                    }
                },
            ],
        },
    }
    spec = {
        "enableServiceLinks": False,
        "serviceAccountName": ROUTER_ACCOUNT,
        "automountServiceAccountToken": False,
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": fleet.run_as_user,
            "runAsGroup": fleet.run_as_group,
            "fsGroup": fleet.run_as_group,
            "fsGroupChangePolicy": "OnRootMismatch",
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        # They keep the default eviction from a lost node: the StatefulSet makes no new pod.
        "topologySpreadConstraints": spread(selector),
        "terminationGracePeriodSeconds": settings.stop_timeout(),
        "initContainers": [router_unpack(fleet, settings)],
        "containers": [container],
        "volumes": [
            {
                "name": ROUTER_PACKED_VOLUME,
                "projected": {
                    "defaultMode": 0o444,
                    "sources": [
                        {"configMap": {"name": document["metadata"]["name"]}} for document in packed
                    ],
                },
            },
            {
                "name": ROUTER_FLEET_VOLUME,
                "emptyDir": {"sizeLimit": settings.unpacked_limit()},
            },
            token,
            *([own] if (own := settings.volume()) else []),
            {"name": TMP_VOLUME, "emptyDir": {"sizeLimit": TMP_LIMIT}},
            # Optional: a router started before the first status exports none.
            {
                "name": DEPLOYMENT_STATUS,
                "configMap": {
                    "name": DEPLOYMENT_STATUS,
                    "optional": True,
                    "defaultMode": 0o444,
                },
            },
        ],
    }
    documents = [
        *packed,
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": metadata(owner, ROUTER_SERVICE, ROUTER),
            "spec": {
                "clusterIP": "None",
                # A standby answers /ready with 503 yet must resolve, for its peer and HAProxy.
                "publishNotReadyAddresses": True,
                "selector": selector,
                "ports": [{"name": "http", "port": ROUTER_PORT}],
            },
        },
        {
            "apiVersion": "apps/v1",
            "kind": "StatefulSet",
            "metadata": metadata(owner, ROUTER_SET, ROUTER),
            "spec": {
                "serviceName": ROUTER_SERVICE,
                "replicas": len(ROUTER_PODS),
                "podManagementPolicy": "Parallel",
                "selector": {"matchLabels": selector},
                "template": {"metadata": {"labels": dict(selector)}, "spec": spec},
                **({"volumeClaimTemplates": claims} if (claims := settings.claims()) else {}),
            },
        },
    ]
    return [_finished(document) for document in documents]


@dataclass(frozen=True)
class Deletion:
    """One object to delete, and the delete options to send with it."""

    kind: str
    name: str
    namespace: str
    uid: str | None

    def options(self) -> dict[str, Any]:
        if not self.uid:
            raise ValueError(
                f"{self.kind} {self.name}: no uid to delete it by; read the object first"
            )
        return {
            "apiVersion": "v1",
            "kind": "DeleteOptions",
            "propagationPolicy": BACKGROUND,
            "preconditions": {"uid": self.uid},
        }


def mounted_maps(pods: Iterable[Mapping[str, Any]]) -> set[str]:
    """Return the ConfigMaps the pods mount, directly or through a projected volume.

    An engine pod keeps the spec it started with until engine-start replaces it, so the hook
    ConfigMaps it mounts stay until then.
    """
    names = set()
    for pod in pods:
        for volume in (pod.get("spec") or {}).get("volumes") or []:
            sources = [volume.get("configMap")] + [
                source.get("configMap")
                for source in (volume.get("projected") or {}).get("sources") or []
            ]
            names |= {source["name"] for source in sources if source and source.get("name")}
    return names


def prune(
    owner: Owner,
    desired: Iterable[Mapping[str, Any]],
    live: Iterable[Mapping[str, Any]],
    pods: Iterable[Mapping[str, Any]] = (),
) -> list[Deletion]:
    """Return the live objects the fleet controls that `desired` no longer holds, in deletion order.

    A ConfigMap one of `pods` still mounts stays, and so does an object already being deleted.
    """
    wanted = set()
    for document in desired:
        if not controlled(owner, document):
            raise ValueError(
                f"{document['kind']} {document['metadata']['name']} names another owner"
            )
        wanted.add((document["kind"], document["metadata"]["name"]))
    kept = mounted_maps(pods)
    found = []
    for document in live:
        kind, meta = document.get("kind"), document.get("metadata") or {}
        name = meta.get("name")
        if (
            kind not in PRUNED_KINDS
            or meta.get("namespace") != owner.namespace
            or not controlled(owner, document)
            or (kind, name) in wanted
            or meta.get("deletionTimestamp")
            or (kind == "ConfigMap" and name in kept)
        ):
            continue
        found.append(Deletion(str(kind), str(name), owner.namespace, meta.get("uid")))
    return sorted(found, key=lambda item: (PRUNED_KINDS.index(item.kind), item.name))
