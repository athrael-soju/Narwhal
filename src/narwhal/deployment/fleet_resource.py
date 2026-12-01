"""Define the `NarwhalFleet` custom resource: its API group, its schema and its deployment inputs.

`GROUP` is `contracts.API_GROUP`, the one place the API group is written. Every label,
annotation, condition type, scheduling gate and Lease name derives from it.

`SCHEMA` is the only copy of the schema. `tools/maintenance/crd_schema.py` renders the CRD
from it, and the unit suite fails when the rendered chart is stale. Every array has `maxItems`,
every string `maxLength` and every map `maxProperties`, to keep each CEL rule within the API
server's cost budget.

`spec_env` turns a fleet into the variables `kubernetes_target.inputs()` reads, so input
validation, digests and rerun rules stay in that function.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..contracts import API_GROUP as GROUP
from ..observability.stack.make_targets import DEFAULT_FLEET
from ..profiling.calibration import MIN_SAMPLES_PER_GROUP
from . import fabric, model_fetch, router_settings, topology
from .deploy import CALIBRATION, MARGIN, PROFILE, SLO
from .deploy_graph import DEPLOY_GRAPH
from .hosts import STAGE_LIMITS
from .kubernetes_graph import KUBERNETES_GRAPH
from .launch_engine.kubernetes import (
    API_KEY_SECRET_ENV,
    GPU_RESOURCE_ENV,
    MODEL_VOLUME_ENV,
    MODEL_VOLUME_SOURCES,
    RDMA_RESOURCE_ENV,
    RUNTIME_CLASS_ENV,
)

# The state PersistentVolumeClaim, which the controller and its gate Jobs mount.
STATE_CLAIM_ENV = "NARWHAL_KUBERNETES_STATE_CLAIM"

VERSION = "v1alpha1"
API_VERSION = f"{GROUP}/{VERSION}"
KIND = "NarwhalFleet"
LIST_KIND = f"{KIND}List"
PLURAL = "narwhalfleets"
SINGULAR = "narwhalfleet"
CRD_NAME = f"{PLURAL}.{GROUP}"
# A namespace holds one fleet, and it has this name. A CEL rule refuses any other.
NAME = "fleet"


def qualified(name: str) -> str:
    """Return a label, annotation or scheduling gate key in the fleet's group: `<GROUP>/<name>`."""
    return f"{GROUP}/{name}"


PLACEMENT_GATE = qualified("placement")
# The port of an engine pod's attestation sidecar, which the controller sets as it pins the pod,
# so a PodMonitor can scrape each sidecar at its own port.
ATTESTATION_PORT = qualified("attestation-port")
GATE_LABEL = qualified("gate")
CONFIG_SHA256 = qualified("config-sha256")
# On the CRD: the SHA-256 of its spec, which the controller compares with `schema_digest()`.
SCHEMA_SHA256 = qualified("schema-sha256")
# On the fleet: a new value asks a stalled fleet to run again.
REQUESTED_AT = qualified("requested-at")
# A workstation's request for an export Job; see `kubernetes_export`.
EXPORT_REQUEST = qualified("export-request")
# A workstation's `narwhal fleet` request; see `kubernetes_fleet`.
FLEET_REQUEST = qualified("fleet-request")
# Lease names are DNS subdomains, so the group can follow a label.
CONTROLLER_LEASE = f"controller.{GROUP}"
# The field manager of `narwhal deploy`. The CLI follows a fleet whose spec another manager
# owns and never writes to it.
CLI_MANAGER = "narwhal-cli"
# The CRD's labels. Helm installs it from the narwhal chart's crds/ directory, which it never
# templates, upgrades or deletes, so they name no release.
CRD_LABELS = {"app.kubernetes.io/name": "narwhal", "app.kubernetes.io/part-of": "narwhal"}

# kstatus conditions, and one condition per stage.
READY = "Ready"
RECONCILING = "Reconciling"
STALLED = "Stalled"
STOPPED = "Stopped"
# Whether every node the engines run on is Ready, and which engines a lost node holds.
ENGINE_NODES_READY = "EngineNodesReady"
CONDITIONS = (READY, RECONCILING, STALLED, STOPPED, ENGINE_NODES_READY)
STAGE_CONDITION = f"stage.{GROUP}/"
STAGES = KUBERNETES_GRAPH.order()
# The stages spec.timeouts.stages may limit: those of both targets, and the SSH target's
# status and down commands.
TIMEOUT_STAGES = (
    *STAGES,
    *sorted((set(DEPLOY_GRAPH.order()) | set(STAGE_LIMITS)) - set(STAGES)),
)


def stage_condition(stage: str) -> str:
    """Return the condition type that reports `stage`."""
    if stage not in STAGES:
        raise ValueError(f"{stage} is not a stage of the Kubernetes graph")
    return STAGE_CONDITION + stage


# The engine pods' headless Service. Engine n answers at engine-<n>.<ENGINE_SERVICE>.<ns>.svc.
ENGINE_SERVICE = "engines"
ATTESTATION_PATH = "/v1/attestation"
MODEL_MOUNT = "/model"
NAMESPACE_ENV = "NARWHAL_KUBERNETES_NAMESPACE"
FLEET_UID_ENV = "NARWHAL_KUBERNETES_FLEET_UID"
HAPROXY_IMAGE_ENV = "NARWHAL_KUBERNETES_HAPROXY_IMAGE"
FABRIC_IMAGE_ENV = "NARWHAL_KUBERNETES_FABRIC_IMAGE"
# The `routers` and `haproxy` blocks, as canonical JSON.
ROUTERS_ENV = "NARWHAL_KUBERNETES_ROUTERS"
# The Secret and key of the routers' control token, as <secret name>/<key>.
CONTROL_TOKEN_SECRET_ENV = "NARWHAL_KUBERNETES_CONTROL_TOKEN_SECRET"
# The Secrets the controller generates, each owned by the fleet, for a fleet that names no
# controlTokenSecret or engines.apiKeySecret. The narwhal chart's Role lets the controller get
# these names alone.
ROUTER_TOKEN_SECRET = {"name": "narwhal-router-token", "key": "token"}
ENGINE_KEY_SECRET = {"name": "narwhal-engine-key", "key": "key"}
GENERATED_SECRETS = (ROUTER_TOKEN_SECRET, ENGINE_KEY_SECRET)
# How many of the matching nodes the engines run on, and the labels those nodes carry, as a
# JSON object.
NODE_COUNT_ENV = "NARWHAL_KUBERNETES_NODE_COUNT"
NODE_SELECTOR_ENV = "NARWHAL_KUBERNETES_NODE_SELECTOR"
MAX_NODE_LABELS = 16
# The tolerations the engine pods and the gate Jobs pinned to a node carry, as a JSON list.
TOLERATIONS_ENV = "NARWHAL_KUBERNETES_TOLERATIONS"
MAX_TOLERATIONS = 16
# The GPUs each engine takes, on both targets.
GPUS_PER_ENGINE_ENV = topology.GPUS_PER_ENGINE
MAX_GPUS_PER_ENGINE = 64
# A launch entry that names one engine's GPUs, or every engine's.
GPU_IDS_ENTRY = r"NARWHAL_(NODE_[0-9]+_)?GPU_IDS"
# The Secret and key that hold the model fetch's token, as `<name>/<key>`.
MODEL_TOKEN_SECRET_ENV = "NARWHAL_KUBERNETES_MODEL_TOKEN_SECRET"
# The variable each field of spec.engines.model.fetch sets. On SSH hosts the same variables
# come from the inputs file, with NARWHAL_MODEL_SOURCE_TOKEN_ENV naming the token's variable
# in place of tokenSecret.
FETCH_FIELDS = {
    model_fetch.SOURCE_ENV: "source",
    model_fetch.REVISION_ENV: "revision",
    model_fetch.ENDPOINT_ENV: "endpoint",
    model_fetch.REGION_ENV: "region",
}
FETCH_VARIABLES = tuple(FETCH_FIELDS)
# The engines hold their key, so the control token in the same Secret key would let an engine
# change the fleet.
SHARED_SECRET = (
    "controlTokenSecret names the Secret and key of engines.apiKeySecret; keep the control "
    "token in its own Secret"
)
HAPROXY_ENV = "NARWHAL_KUBERNETES_HAPROXY"
# A router without a storage class keeps its journal and handoff state in an emptyDir of
# this size limit, unless spec.routers.size sets another.
ROUTER_VOLUME_LIMIT = "1Gi"
ROUTER_CLAIM_SIZE = "spec.routers.size is required with spec.routers.storageClassName"
# HAProxy pods when spec.haproxy.replicas is unset: one per engine node, at most this many.
HAPROXY_REPLICAS = 2
TIMEOUT_ENV = "NARWHAL_STAGE_TIMEOUT_SECONDS"

# The `engines.launch` names a fleet refuses. They are the variables that the fleet's own
# fields set, the variables that the runner or the pod sets, the names that are not inputs,
# and any name that looks like a credential. The same expression runs in the API server's CEL
# rule and in `spec_env`, so it uses only syntax that Python and RE2 share.
LAUNCH_REFUSED = (
    r"^NARWHAL_(NODE_[0-9]+_)?("
    r"KUBERNETES_.*|KUBECTL|HELM|ENGINE_(IMAGE|MODEL_NAME|PORT|LAUNCH_CONFIG)|ATTEST_PORT"
    r"|KV_SIDE_CHANNEL_PORT|UCX_TCP_PORT_RANGE"
    r"|MODEL_(TREE_SHA256|PATH|SHA256|DIR|SOURCE(_.*)?)|URL|ATTESTATION_URL|IP|FABRIC_.*|RDMA_.*"
    r"|RUN_DIR|ROUTER_.*|TTFT_S|TPOT_S|FIRST_TOKEN_MARGIN_S|PROFILE_.*|CALIBRATION_.*"
    r"|STAGE_.*|TRIAL_.*|SSH.*|HOSTS|FLEET(_.*)?|LAUNCH_CONFIG|WHEEL.*|REQUIREMENTS.*|TOOLS_COMMIT"
    r"|DEPLOYMENT_.*|ROLE|POD_.*|NODE_NAME|GPUS_PER_ENGINE"
    # A credential is a name that holds a word only credentials use, or that has a word naming
    # one as a whole segment. The name can have any prefix and any suffix, such as _FILE.
    r"|.*(SECRET|PASSWORD|PASSWD|CREDENTIAL|APIKEY).*|(.*_)?(TOKENS?|KEYS?|CREDS)(_.*)?"
    r")$"
)
# Characters that must not reach a variable or an argument: C0 and C1 controls and DEL.
CONTROL = r"[\x00-\x1f\x7f-\x9f]"
_PRINTABLE = r"^[^\x00-\x1f\x7f-\x9f]*$"
# A normalised absolute path: one or more segments, no empty segment and no trailing slash.
_NORMALISED = r"^(/[^/\x00-\x1f\x7f-\x9f]+)+$"
# The host directories no model volume may be, or lie in: kernel and device interfaces, node
# configuration, the kubelet's and container runtimes' state, and the directories that hold
# them. Matched by whole segments.
HOST_PATH_REFUSED = (
    r"^/(proc|sys|dev|run|var/run|etc|boot|root|home|host|var/log|var/snap|opt/cni"
    r"|var/lib/(kubelet|etcd|containerd|docker|containers|cri-o|crio|rancher|k0s|cni))(/|$)"
    r"|^/(var|var/lib|opt)$"
)

# Bounds. Each keeps a fleet small and each CEL rule's cost estimate low.
MAX_ENGINES = 64
MAX_LAUNCH = 64
MAX_ROUTER_ARGS = 32
MAX_RETAINED_RUNS = 16
MAX_ATTRIBUTES = 32
WEEK_SECONDS = 7 * 24 * 3600

_DIGEST = r"^[^\s@\x00-\x1f\x7f-\x9f]+@sha256:[0-9a-f]{64}$"
_DNS_LABEL = r"[a-z0-9]([-a-z0-9]*[a-z0-9])?"
_DNS_SUBDOMAIN = rf"^{_DNS_LABEL}(\.{_DNS_LABEL})*$"
_RESOURCE = r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?/[A-Za-z0-9]([-A-Za-z0-9_.]*[A-Za-z0-9])?$"
# A decimal number as a string: the Kubernetes API conventions keep floating point out of a spec.
_DECIMAL = r"^(0|[1-9][0-9]{0,6})(\.[0-9]{1,6})?$"
_QUANTITY = r"^[0-9]+(\.[0-9]+)?([KMGTPE]i?)?$"
_SHA256 = r"^[0-9a-f]{64}$"
_UID = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
_TIME = 64
# A path segment that is `.` or `..`.
_DOT_SEGMENT = r"(^|/)\.\.?(/|$)"


def _rule(rule: str, message: str) -> dict:
    return {"rule": rule, "message": message}


def _matches(pattern: str) -> str:
    """Return a CEL test of `self` against `pattern`, written as a raw CEL string."""
    if "'" in pattern:
        raise ValueError("a CEL pattern must not hold a single quote")
    return f"self.matches(r'{pattern}')"


def _string(
    description: str,
    max_length: int,
    *,
    pattern: str | None = None,
    enum: Sequence[str] = (),
    min_length: int | None = None,
    default: str | None = None,
    rules: Sequence[dict] = (),
    format: str | None = None,
) -> dict:
    node: dict[str, Any] = {"type": "string", "description": description, "maxLength": max_length}
    if min_length is not None:
        node["minLength"] = min_length
    if pattern is not None:
        node["pattern"] = pattern
    if enum:
        node["enum"] = list(enum)
    if format is not None:
        node["format"] = format
    if default is not None:
        node["default"] = default
    if rules:
        node["x-kubernetes-validations"] = list(rules)
    return node


def _integer(description: str, minimum: int, maximum: int, *, default: int | None = None) -> dict:
    node: dict[str, Any] = {
        "type": "integer",
        "description": description,
        "minimum": minimum,
        "maximum": maximum,
    }
    if default is not None:
        node["default"] = default
    return node


def _boolean(description: str, *, default: bool | None = None, rules: Sequence[dict] = ()) -> dict:
    node: dict[str, Any] = {"type": "boolean", "description": description}
    if default is not None:
        node["default"] = default
    if rules:
        node["x-kubernetes-validations"] = list(rules)
    return node


def _object(
    description: str,
    properties: Mapping[str, dict],
    *,
    required: Sequence[str] = (),
    rules: Sequence[dict] = (),
    default: Mapping[str, Any] | None = None,
) -> dict:
    node: dict[str, Any] = {
        "type": "object",
        "description": description,
        "properties": dict(properties),
    }
    if required:
        node["required"] = list(required)
    if default is not None:
        # An empty object, so the API server and the SSH target fill in its fields' defaults.
        node["default"] = dict(default)
    if rules:
        node["x-kubernetes-validations"] = list(rules)
    return node


def _array(
    description: str,
    items: dict,
    max_items: int,
    *,
    min_items: int | None = None,
    map_keys: Sequence[str] = (),
    rules: Sequence[dict] = (),
) -> dict:
    node: dict[str, Any] = {"type": "array", "description": description, "items": items}
    if min_items is not None:
        node["minItems"] = min_items
    node["maxItems"] = max_items
    if map_keys:
        node["x-kubernetes-list-type"] = "map"
        node["x-kubernetes-list-map-keys"] = list(map_keys)
    else:
        node["x-kubernetes-list-type"] = "atomic"
    if rules:
        node["x-kubernetes-validations"] = list(rules)
    return node


def _decimal(
    description: str,
    *,
    positive: bool = True,
    at_least_one: bool = False,
    default: str | None = None,
) -> dict:
    rules = []
    if at_least_one:
        rules.append(_rule("double(self) >= 1.0", "must be at least 1"))
    elif positive:
        rules.append(_rule("double(self) > 0.0", "must be greater than 0"))
    return _string(description, 16, pattern=_DECIMAL, rules=rules, default=default)


def _lengths(description: str, *, default: Sequence[int] | None = None) -> dict:
    node = _array(description, _integer("A token count", 1, 10_000_000), 64, min_items=1)
    if default is not None:
        node["default"] = list(default)
    return node


# Kubernetes reserves the kubernetes.io and k8s.io domains.
_UNRESERVED = _rule(
    "!" + _matches(r"^([^/]*\.)?(kubernetes|k8s)\.io/"),
    "the kubernetes.io and k8s.io domains are reserved",
)


def _read_only() -> dict:
    return _boolean(
        "Always true: engines read the model and never write it",
        default=True,
        rules=[_rule("self", "the model volume is mounted read-only")],
    )


def _absolute(description: str, *, host: bool = False) -> dict:
    rules = [_rule("!" + _matches(_DOT_SEGMENT), "must not hold a . or .. segment")]
    if host:
        rules.append(
            _rule(
                "!" + _matches(HOST_PATH_REFUSED),
                "must not be or lie in a node's system, kubelet or container runtime directory",
            )
        )
    return _string(description, 4096, pattern=_NORMALISED, rules=rules)


_MODEL_VOLUME = _object(
    "The volume that serves the staged checkpoint to every engine pod, read-only. Set "
    "exactly one source.",
    {
        "persistentVolumeClaim": _object(
            "A PersistentVolumeClaim in the fleet's namespace",
            {
                "claimName": _string("The claim's name", 253, pattern=_DNS_SUBDOMAIN),
                "readOnly": _read_only(),
            },
            required=["claimName"],
        ),
        "hostPath": _object(
            "A directory on every engine node. The controller refuses it unless the cluster "
            "admin lists hostPath in the narwhal chart's modelVolumeSources and a prefix that "
            "holds it in modelHostPathPrefixes, which is empty by default.",
            {
                "path": _absolute(
                    "The directory's normalised absolute path on the node", host=True
                ),
                "type": _string(
                    "Directory: the kubelet refuses a path that is not an existing directory",
                    16,
                    enum=["Directory"],
                    default="Directory",
                ),
            },
            required=["path"],
        ),
        "nfs": _object(
            "An NFS export. The controller refuses it unless the cluster admin lists nfs in "
            "the narwhal chart's modelVolumeSources, its server in modelNfsServers and a "
            "directory that holds its path in modelNfsPathPrefixes, and refuses one that is, "
            "holds or lies in the export behind the state volume.",
            {
                "server": _string(
                    "The NFS server's host name or address", 253, pattern=r"^[A-Za-z0-9.:\[\]-]+$"
                ),
                "path": _absolute("The exported directory"),
                "readOnly": _read_only(),
            },
            required=["server", "path"],
        ),
        "csi": _object(
            "A CSI ephemeral volume. The controller refuses it unless the cluster admin lists "
            "csi in the narwhal chart's modelVolumeSources and its driver in modelCsiDrivers. "
            "A listed driver must not reach the state volume's storage: the controller can "
            "refuse only server and share attributes, as NFS CSI drivers take them, that name "
            "the export behind the state volume.",
            {
                "driver": _string("The CSI driver's name", 63, pattern=_DNS_SUBDOMAIN),
                "readOnly": _read_only(),
                "volumeAttributes": {
                    "type": "object",
                    "description": "The driver's volume attributes",
                    "maxProperties": MAX_ATTRIBUTES,
                    "additionalProperties": {
                        "type": "string",
                        "maxLength": 1024,
                        "pattern": _PRINTABLE,
                    },
                    "x-kubernetes-validations": [
                        _rule(
                            "self.all(k, k.size() <= 253)",
                            "an attribute name holds at most 253 characters",
                        )
                    ],
                },
            },
            required=["driver"],
        ),
    },
    rules=[
        _rule(
            "[" + ", ".join(f"has(self.{name})" for name in MODEL_VOLUME_SOURCES) + "]"
            ".filter(set, set).size() == 1",
            "set exactly one of " + ", ".join(MODEL_VOLUME_SOURCES),
        )
    ],
)

_LAUNCH = _array(
    "More launch inputs of the engine backend, as the variables discovery reads, such as "
    "NARWHAL_ENGINE_BACKEND or NARWHAL_TRANSFER_NET_DEVICES. A name another field of the "
    "fleet sets, or that names a credential, is refused.",
    _object(
        "One launch input",
        {
            "name": _string(
                "The variable's name",
                128,
                pattern=r"^NARWHAL_[A-Z0-9_]+$",
                rules=[
                    _rule(
                        "!" + _matches(LAUNCH_REFUSED),
                        "another field of the fleet sets this variable, or it names a "
                        "credential, which belongs in engines.apiKeySecret or controlTokenSecret",
                    )
                ],
            ),
            "value": _string("The variable's value", 4096, pattern=_PRINTABLE),
        },
        required=["name", "value"],
    ),
    MAX_LAUNCH,
    map_keys=["name"],
)

# Each port field of an engine, and the variable it becomes: `NARWHAL_<name>` for the fleet,
# `NARWHAL_NODE_<n>_<name>` for one engine, as an SSH host's per-node overrides.
PORT_FIELDS = (
    ("engine", "ENGINE_PORT"),
    ("attestation", "ATTEST_PORT"),
    ("sideChannel", "KV_SIDE_CHANNEL_PORT"),
    ("ucxTcpPortRange", "UCX_TCP_PORT_RANGE"),
)
_PORT_RANGE = r"^[0-9]{1,5}-[0-9]{1,5}$"


_SINGLE_PORTS = ("engine", "attestation", "sideChannel")
# Each port in a list lies outside `self.ucxTcpPortRange`, LOW-HIGH.
_OUTSIDE = (
    "all(p, p < int(self.ucxTcpPortRange.split('-')[0]) "
    "|| p > int(self.ucxTcpPortRange.split('-')[1]))"
)
PORTS_IN_RANGE = (
    "the engine, attestation and side channel ports must lie outside the UCX TCP port range"
)


def default_ports(engine: int) -> dict[str, Any]:
    """Return the ports engine `engine` (from 1) takes when no setting names them.

    Engines that share a host or node never take each other's ports.
    """
    found = topology.default_ports(engine)
    return {
        key: found[name] if key == "ucxTcpPortRange" else int(found[name])
        for key, name in PORT_FIELDS
    }


_PORT_DEFAULTS = (
    "Engine n, the first being 1, takes by default engine port 8000+n, attestation port "
    "9000+n, side channel port 5600+n and the UCX TCP ports from 20000+100(n-1) for 100 ports, "
    "so engines that share a host never share a port"
)


def _ports(description: str) -> dict:
    fields = {
        "engine": _integer("The engine's HTTP port", 1, 65535),
        "attestation": _integer("The attestation sidecar's HTTP port", 1, 65535),
        "sideChannel": _integer(
            "The port the engine's KV connector listens on for its peers' handshakes",
            1,
            65535,
        ),
        "ucxTcpPortRange": _string(
            "LOW-HIGH, the ports UCX TCP listeners take", 11, pattern=_PORT_RANGE
        ),
    }
    # Either level may set some of the ports and leave the others to the engine's own entry or
    # the defaults. So the controller and the SSH target check the ports they resolve, and the
    # rules check the ports this object sets.
    held = ", ".join(f"has(self.{name}) ? self.{name} : -1" for name in _SINGLE_PORTS)
    pairs = [("engine", "attestation"), ("engine", "sideChannel"), ("attestation", "sideChannel")]
    distinct = " && ".join(
        f"(!has(self.{a}) || !has(self.{b}) || self.{a} != self.{b})" for a, b in pairs
    )
    return _object(
        description,
        fields,
        rules=[
            _rule(distinct, "the engine, attestation and side channel ports must differ"),
            _rule(f"!has(self.ucxTcpPortRange) || [{held}].{_OUTSIDE}", PORTS_IN_RANGE),
        ],
    )


_SECRET_KEY = r"^[-._A-Za-z0-9]+$"

_FETCH = _object(
    "Where the model stage fetches the checkpoint from, before discovery. The stage writes the "
    "tree into the model volume, and runs again when a field here or treeSha256 changes. "
    "Leave it out to stage the checkpoint by hand.",
    {
        "source": _string(
            "hf://<owner>/<name> for a Hugging Face Hub model repository, or "
            "s3://<bucket>/<prefix> for the objects under a prefix of an S3-compatible bucket. "
            "On SSH hosts, an absolute workstation path or host:<path> on every engine host "
            "too",
            1024,
            min_length=1,
            pattern=r"^(hf://[A-Za-z0-9][A-Za-z0-9._/-]*"
            r"|s3://[a-z0-9][a-z0-9.-]*[a-z0-9](/[^\x00-\x1f\x7f-\x9f]*)?"
            r"|(host:|file://)?/[^\x00-\x1f\x7f-\x9f]+)$",
        ),
        "revision": _string(
            "For an hf:// source, the full 40-character commit hash to fetch. A branch or tag "
            "can move, so neither is accepted",
            40,
            pattern=r"^[0-9a-f]{40}$",
        ),
        "endpoint": _string(
            "The service's https URL, for a Hub mirror or an S3-compatible store other than "
            "AWS. Defaults to https://huggingface.co, or the AWS endpoint of region",
            512,
            pattern=r"^https://[^\s/?#\x00-\x1f\x7f-\x9f]+(/[^\s?#\x00-\x1f\x7f-\x9f]*)?$",
        ),
        "region": _string(
            "For an s3:// source, the bucket's region, which signs each request. Defaults to "
            "us-east-1",
            32,
            pattern=r"^[a-z0-9-]+$",
        ),
        "tokenSecret": _object(
            "The Secret that holds the access token: a Hub token, or <access key "
            "ID>:<secret access key>[:<session token>] for object storage. Only the model Job "
            "reads it",
            {
                "name": _string("The Secret's name", 253, pattern=_DNS_SUBDOMAIN),
                "key": _string("The key in the Secret", 253, pattern=_SECRET_KEY),
            },
            required=["name", "key"],
        ),
    },
    required=["source"],
    rules=[
        _rule(
            "self.source.startsWith('hf://') == has(self.revision)",
            "set revision for an hf:// source, and only for one",
        ),
        _rule(
            "!has(self.region) || self.source.startsWith('s3://')",
            "set region only for an s3:// source",
        ),
    ],
)

# A Linux interface name: at most 15 characters, none of them '/', whitespace or a character a
# shell reads, as the host probes quote it anyway.
_FABRIC_INTERFACE = r"^[A-Za-z0-9_.@-]{1,15}$"


def _rdma(description: str) -> dict:
    return _object(
        description,
        {
            "gidIndex": _integer("The GID index of the HCA port", 0, 255),
            "roceMode": _string(
                "v2 or v1 for RoCE, or infiniband for a native InfiniBand port",
                16,
                enum=["v2", "v1", "infiniband"],
            ),
        },
    )


_NODE = _object(
    "One engine, in role order, so the first entry is engine-1: the host or node it runs on, "
    "and any value it overrides of those discover derives. Two engines may share a host or "
    "node, each with its own ports.",
    {
        "node": _string(
            "On SSH hosts, the name of the engine's host in spec.ssh.hosts; on Kubernetes, the "
            "node its pod runs on",
            253,
            pattern=_DNS_SUBDOMAIN,
        ),
        "fabricInterface": _string(
            "The network interface that carries this engine's KV transfers, in place of "
            "engines.fabricInterface and the one discover derives",
            15,
            pattern=_FABRIC_INTERFACE,
        ),
        "rdma": _rdma(
            "This engine's RDMA port settings, in place of engines.rdma and those discover derives"
        ),
        "ports": _ports(
            "This engine's ports in place of engines.ports. Engines that share a host or node "
            "need ports no other engine there uses: engine pods run on the node's host network, "
            "and the controller checks them"
        ),
    },
    required=["node"],
)

# A taint's key, a qualified name with an optional DNS subdomain prefix, and its value.
_TAINT_KEY = r"^([a-z0-9]([-a-z0-9.]*[a-z0-9])?/)?[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?$"
_TAINT_VALUE = r"^(([A-Za-z0-9][-A-Za-z0-9_.]*)?[A-Za-z0-9])?$"
_TOLERATION = _object(
    "One toleration, as a Kubernetes pod spec writes it",
    {
        "key": _string(
            "The taint key it matches. Without it, operator Exists matches every taint",
            317,
            pattern=_TAINT_KEY,
        ),
        "operator": _string(
            "Equal matches the taint's key and value, Exists its key alone. Default Equal",
            8,
            enum=["Equal", "Exists"],
        ),
        "value": _string("The taint value Equal matches", 63, pattern=_TAINT_VALUE),
        "effect": _string(
            "The taint effect it matches. Without it, every effect",
            16,
            enum=["NoSchedule", "PreferNoSchedule", "NoExecute"],
        ),
        "tolerationSeconds": _integer(
            "With effect NoExecute, how long a pod stays on its node once the taint appears. "
            "Without it, the pod stays",
            0,
            WEEK_SECONDS,
        ),
    },
    rules=[
        _rule(
            "has(self.key) || (has(self.operator) && self.operator == 'Exists')",
            "a toleration without a key needs operator Exists",
        ),
        _rule(
            "!has(self.operator) || self.operator != 'Exists' || !has(self.value) "
            "|| self.value == ''",
            "operator Exists matches no value, so leave value out",
        ),
        _rule(
            "!has(self.tolerationSeconds) || (has(self.effect) && self.effect == 'NoExecute')",
            "tolerationSeconds needs effect NoExecute",
        ),
    ],
)

# The digest forms an SSH host's engine image may take: an image ID or a registry digest.
# A cluster pulls the image, so it needs a registry digest.
_ENGINE_IMAGE = r"^(sha256:[0-9a-f]{64}|[^\s@\x00-\x1f\x7f-\x9f]+@sha256:[0-9a-f]{64})$"

_ENGINES = _object(
    "The engines",
    {
        "image": _string(
            "The engine image: on SSH hosts its image ID, sha256:<hex>, or a registry digest, "
            "and required there; on Kubernetes a registry digest, <repository>@sha256:<hex>, by "
            "default the image the manifest of spec.release names for the engines' backend, "
            "else the narwhal chart's",
            512,
            pattern=_ENGINE_IMAGE,
        ),
        "model": _object(
            "The checkpoint the engines serve",
            {
                "name": _string("The served model name", 256, min_length=1, pattern=_PRINTABLE),
                "treeSha256": _string(
                    "The checkpoint's model_tree_sha256, required on SSH hosts and with fetch. "
                    "Without it on Kubernetes, the first discover that passes pins the tree "
                    "every engine node holds, reports it in status.model.treeSha256, and every "
                    "later discover of the fleet refuses another tree",
                    64,
                    pattern=_SHA256,
                ),
                "file": _string(
                    "For an engine that serves one model file, its path below spec.ssh.modelDir "
                    "on SSH hosts, or in the model volume on Kubernetes",
                    1024,
                    # Relative and normalised: no leading, doubled or trailing slash.
                    pattern=r"^[^/\x00-\x1f\x7f-\x9f]+(/[^/\x00-\x1f\x7f-\x9f]+)*$",
                    rules=[_rule("!" + _matches(_DOT_SEGMENT), "must not hold a . or .. segment")],
                ),
                "fileSha256": _string("The model file's SHA-256", 64, pattern=_SHA256),
                "fetch": _FETCH,
            },
            required=["name"],
            rules=[
                _rule("has(self.file) == has(self.fileSha256)", "set file and fileSha256 together"),
                _rule(
                    "!has(self.fetch) || has(self.treeSha256)",
                    "set treeSha256 with fetch: the model stage checks the fetched tree against it",
                ),
            ],
        ),
        "modelVolume": _MODEL_VOLUME,
        "resources": _object(
            "The device plugins' extended resources, and the engine pods' RuntimeClass",
            {
                "gpu": _string(
                    "The GPU device plugin's extended resource name, <domain>/<name>. Without "
                    "it, access takes the one <domain>/gpu resource the engine nodes offer",
                    316,
                    pattern=_RESOURCE,
                    rules=[_UNRESERVED],
                ),
                "rdma": _string(
                    "The RDMA device plugin's extended resource name, which ucx_rdma engines "
                    "need. On each engine node it holds only the HCA the engine's "
                    "NARWHAL_TRANSFER_NET_DEVICES names, shared by the engine pods and the "
                    "fabric Jobs",
                    316,
                    pattern=_RESOURCE,
                    rules=[_UNRESERVED],
                ),
                "runtimeClassName": _string(
                    "The RuntimeClass of nodes whose default container runtime exposes no GPUs",
                    253,
                    pattern=_DNS_SUBDOMAIN,
                ),
            },
            default={},
            rules=[
                _rule(
                    "!has(self.rdma) || !has(self.gpu) || self.gpu != self.rdma",
                    "gpu and rdma must name two resources",
                )
            ],
        ),
        "fabricInterface": _string(
            "The network interface that carries every engine's KV transfers, unless its entry "
            "of nodes sets its own. Without either, discover derives each engine's: the chosen "
            "HCA's interface for ucx_rdma, else the default route's",
            15,
            pattern=_FABRIC_INTERFACE,
        ),
        "rdma": _rdma(
            "The RDMA port settings of every ucx_rdma engine, unless its entry of nodes sets its "
            "own. Without either, discover derives each engine's from its HCA port"
        ),
        "ports": _ports(
            "The ports every engine serves on, unless its entry of nodes sets its own. "
            + _PORT_DEFAULTS
        ),
        "nodes": _array(
            "The engines, one entry each, in place of the engines discover derives from the "
            "hosts or nodes. Without it, every host in ssh.hosts, or on Kubernetes the nodes "
            "nodeCount and nodeSelector choose, runs the fewest engines each that give the "
            "fleet two, and on Kubernetes keep two through the loss of any one node where "
            "their GPUs allow, each engine with an equal share of the GPUs. With gpusPerEngine "
            "on Kubernetes, each node runs as many engines as its GPUs hold",
            _NODE,
            MAX_ENGINES,
            min_items=2,
        ),
        "gpusPerEngine": _integer(
            "How many GPUs each engine takes, which sets each engine pod's GPU request on "
            "Kubernetes. Without it, each engine takes an equal share of its host's or node's "
            "GPUs. On Kubernetes without nodes, it must divide each node's GPUs, and each node "
            "runs as many engines as its GPUs hold. On SSH hosts it needs nodes, and each "
            "host needs that many GPUs for each engine nodes places there",
            1,
            MAX_GPUS_PER_ENGINE,
        ),
        "nodeCount": _integer(
            "How many nodes the engines run on: the first, by name, of the Ready, schedulable "
            "nodes that offer the GPU resource and match nodeSelector. Every such node by "
            "default",
            1,
            MAX_ENGINES,
        ),
        "nodeSelector": {
            "type": "object",
            "description": "The labels a node must carry for the engines to run on it",
            "maxProperties": MAX_NODE_LABELS,
            "additionalProperties": {
                "type": "string",
                "maxLength": 63,
                "pattern": r"^(([A-Za-z0-9][-A-Za-z0-9_.]*)?[A-Za-z0-9])?$",
            },
            "x-kubernetes-validations": [
                _rule(
                    "self.all(k, k.size() <= 317)",
                    "a label key holds at most 317 characters",
                )
            ],
        },
        "tolerations": _array(
            "The tolerations of the engine pods and of the gate Jobs that run on an engine "
            "node, so the engines run on nodes with these taints",
            _TOLERATION,
            MAX_TOLERATIONS,
        ),
        "apiKeySecret": _object(
            "The Secret that holds the engines' API key. The key check refuses a key under 32 "
            "random bytes before any engine starts. Name a new Secret to rotate the key. "
            f"Without it, the controller generates the Secret {ENGINE_KEY_SECRET['name']}, "
            f"key {ENGINE_KEY_SECRET['key']}, which the fleet owns",
            {
                "name": _string("The Secret's name", 253, pattern=_DNS_SUBDOMAIN),
                "key": _string("The key in the Secret", 253, pattern=r"^[-._A-Za-z0-9]+$"),
            },
            required=["name", "key"],
        ),
        "launch": _LAUNCH,
    },
    required=["model"],
    rules=[
        _rule(
            "!has(self.nodes) || !(has(self.nodeCount) || has(self.nodeSelector))",
            "nodes places every engine itself; leave out nodeCount and nodeSelector",
        )
    ],
)

_IMAGES = _object(
    "The images the fleet runs besides the engine's, each in place of the release's. The "
    "routers, gate Jobs and attestation sidecars run the controller's own image on Kubernetes, "
    "which the narwhal chart's images.narwhal pins",
    {
        "haproxy": _string(
            "The HAProxy image of a router pair, by registry digest. SSH hosts run the release "
            "manifest's, which this field may only repeat. On Kubernetes, by default the "
            "manifest of spec.release names it, and without spec.release the narwhal chart's "
            "images.haproxy",
            512,
            pattern=_ENGINE_IMAGE,
        ),
        "host": _string(
            "The narwhal-host image, by registry digest, which the fabric Jobs run iperf3 and "
            "ib_write_bw from. By default the manifest of spec.release names it; without "
            "spec.release, the narwhal chart's images.host",
            512,
            pattern=_DIGEST,
        ),
    },
    default={},
)

_RELEASE = _object(
    "The Narwhal release the fleet deploys: narwhal deploy reads its release manifest, from "
    "--release-manifest or the GitHub release, and refuses one whose SHA-256 differs. On "
    "Kubernetes the controller reads the narwhal chart's releaseManifest, refuses the fleet "
    "unless it matches and names the chart's images, and runs its images wherever the fleet "
    "names none",
    {
        "version": _string(
            "The release, MAJOR.MINOR.PATCH",
            32,
            pattern=r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$",
        ),
        "manifestSha256": _string(
            "The SHA-256 of the release's narwhal-release-manifest.json", 64, pattern=_SHA256
        ),
    },
    required=["version", "manifestSha256"],
)

_SLO = _object(
    "The fleet's service-level objective, in seconds. Without ttftS and tpotS, fleet-limits "
    "derives both from the profiles and calibration and marks them derived",
    {
        "ttftS": _decimal("The time-to-first-token target"),
        "tpotS": _decimal("The time-per-output-token target"),
        "routerOverheadS": _decimal(
            "The router's own share of each request, which router-start measures",
            positive=False,
            default="0.05",
        ),
    },
    rules=[
        _rule(
            "has(self.ttftS) == has(self.tpotS)",
            "set both spec.slo.ttftS and spec.slo.tpotS, or neither",
        )
    ],
)

_PROFILING = _object(
    "The profiling sweep. The sweep drops the lengths that do not fit an engine's live context",
    {
        "prefillLens": _lengths(
            "The prompt lengths of the prefill sweep",
            default=(1024, 1300, 2300, 4096, 4300, 8192, 8300, 12300),
        ),
        "decodeInputLens": _lengths(
            "The input lengths of the decode sweep", default=(512, 4096, 8192)
        ),
        "decodeConcurrency": _lengths(
            "The concurrency levels of the decode sweep; narwhal-profile's own by default"
        ),
        "warmupRequests": _integer("Requests sent before measuring", 0, 100_000, default=2),
    },
    default={},
)

_CALIBRATION = _object(
    "The first-token calibration",
    {
        "inputTokens": _lengths(
            "The input lengths calibration measures. The longest must leave two output tokens "
            "within every engine's live context",
            default=(256, 1024, 4096),
        ),
        "samples": _integer(
            "Samples per group, at least the 100 that preflight accepts",
            MIN_SAMPLES_PER_GROUP,
            100_000,
            default=MIN_SAMPLES_PER_GROUP,
        ),
        "observationTimeoutS": _decimal(
            "Seconds calibration waits for one observation", default="20"
        ),
    },
    default={},
)

_FABRIC = _object(
    "Fabric qualification. The default workload sizes each edge for one handoff of 1024 prompt "
    "tokens a second; set the workload you serve",
    {
        "workload": _object(
            "The workload the fabric budget sizes each edge for",
            {
                "promptTokens": _integer(
                    "Prompt tokens per KV handoff", 1, 10_000_000, default=1024
                ),
                "handoffsPerS": _decimal(
                    "Peak remote KV handoffs per second on each directed edge, for each source "
                    "cache group",
                    default="1",
                ),
                "burst": _integer("Handoffs in a burst", 1, 1_000_000, default=1),
                "transferBudgetS": _decimal(
                    "Seconds in which one burst must transfer", default="1"
                ),
                "headroom": _decimal(
                    "Multiplier on the required rate", at_least_one=True, default="1.25"
                ),
            },
            default={},
        ),
        "testPort": _integer(
            "The TCP port the fabric test listens on at each destination. The firewall between "
            "the fabric addresses must allow it",
            1,
            65535,
            default=5201,
        ),
    },
    default={},
)

_ROUTERS = _object(
    "The router pair on Kubernetes",
    {
        "storageClassName": _string(
            "The storage class of a PersistentVolumeClaim for each router's journal and "
            "handoff state. Without it, each router keeps them in an emptyDir on its node",
            253,
            pattern=_DNS_SUBDOMAIN,
        ),
        "size": _string(
            "The size of each router's volume: the claim's request, or the emptyDir's size "
            f"limit, by default {ROUTER_VOLUME_LIMIT}",
            32,
            pattern=_QUANTITY,
        ),
        "args": _array(
            "More narwhal-serve options, such as --lease-ttl 6",
            _string("One option or value", 256, pattern=_PRINTABLE),
            MAX_ROUTER_ARGS,
        ),
    },
    rules=[_rule("!has(self.storageClassName) || has(self.size)", ROUTER_CLAIM_SIZE)],
)

_HAPROXY = _object(
    "The HAProxy load balancer in front of the routers on Kubernetes",
    {
        "replicas": _integer(
            "HAProxy pods. By default, one for each node the engines run on, at most "
            f"{HAPROXY_REPLICAS}",
            1,
            16,
        ),
        "clusterDomain": _string(
            "The cluster's DNS domain", 253, pattern=_DNS_SUBDOMAIN, default="cluster.local"
        ),
    },
)

_TIMEOUTS = _object(
    "Seconds a stage may run. On Kubernetes the limit covers a whole stage attempt, with its "
    "Jobs and waits. On SSH hosts it covers each command a stage runs, on a host or on the "
    "workstation",
    {
        "defaultSeconds": _integer("Every stage's limit", 1, WEEK_SECONDS),
        "stages": _object(
            "One stage's limit, by stage name",
            {
                stage: _integer(f"The {stage} stage's limit", 1, WEEK_SECONDS)
                for stage in TIMEOUT_STAGES
            },
        ),
    },
)

# SSH hosts.

_DESTINATION = r"^[^-\s\x00-\x1f\x7f-\x9f][^\s\x00-\x1f\x7f-\x9f]*$"
_HOST_NAME = rf"^{_DNS_LABEL}$"
_ORIGIN = r"^http://[^\s/\x00-\x1f\x7f-\x9f]+/?$"
_PATH = r"^[^\x00-\x1f\x7f-\x9f]+$"


def _path(description: str) -> dict:
    return _string(description, 4096, min_length=1, pattern=_PATH)


def _origin(description: str) -> dict:
    return _string(description, 256, pattern=_ORIGIN)


def _role_host(description: str, *, url: str, required: Sequence[str] = ("url",)) -> dict:
    return _object(
        description,
        {
            "host": _string("The name of the host in spec.ssh.hosts", 63, pattern=_HOST_NAME),
            "url": _origin(url),
        },
        required=required,
    )


_SSH_ENGINE = _object(
    "One engine's own settings on its host, by engine number",
    {
        "engine": _integer(
            "The engine's number, from 1, as discover or engines.nodes numbers them", 1, 64
        ),
        "modelDir": _path("The checkpoint directory on this engine's host"),
        "runDir": _path("An existing directory on this engine's host"),
        "address": _string(
            "The fabric address, when the interface has several global addresses",
            45,
            pattern=r"^[0-9A-Fa-f:.]+$",
        ),
        "url": _origin("The engine's URL, when it is reachable at another address or port"),
        "attestationUrl": _string(
            "The attestation sidecar's URL, http://HOST:PORT/v1/attestation, when it is "
            "reachable at another address or port",
            256,
            pattern=r"^http://[^\s/\x00-\x1f\x7f-\x9f]+/v1/attestation$",
        ),
    },
    required=["engine"],
)

_SSH = _object(
    "SSH hosts only: the hosts, how the workstation reaches them, the router pair, the "
    "release they install and the monitoring stack. The fleet controller ignores it. Relative "
    "paths are relative to the directory narwhal deploy runs in",
    {
        "knownHosts": _path(
            "The known-hosts file with the verified key of every host and of the jump host. "
            "narwhal deploy checks each key against it and never writes to it"
        ),
        "jump": _string(
            "The one jump host every connection goes through, an alias or user@host. It "
            "authenticates with a key or the SSH agent",
            253,
            pattern=_DESTINATION,
        ),
        "secretsFile": _path(
            "The file that holds the router control token, the engine API key and the SSH "
            "passwords. It must be a regular file the user owns, readable by nobody else, mode "
            "0600 or 0400"
        ),
        "hosts": _array(
            "The hosts. Engines, routers and the load balancer that name one host share it",
            _object(
                "One host",
                {
                    "name": _string(
                        "The host's name, which engines.nodes[].node and the router fields use",
                        63,
                        pattern=_HOST_NAME,
                    ),
                    "destination": _string(
                        "The SSH destination: an alias of your SSH config, user@host, or "
                        "ssh://user@host:port",
                        253,
                        pattern=_DESTINATION,
                    ),
                    "engines": _boolean(
                        "Whether discover places engines on the host. false for a host without "
                        "GPUs that runs only a router, HAProxy or the witness",
                        default=True,
                    ),
                },
                required=["name", "destination"],
            ),
            MAX_ENGINES + 3,
            min_items=1,
            map_keys=["name"],
        ),
        "router": _role_host(
            "The primary router. Its host is the host of engine-1 by default",
            url="http://HOST:PORT the router binds. With a standby, the standby and the load "
            "balancer reach it there, so HOST is not a loopback address",
        ),
        "standby": _role_host(
            "The standby router of a router pair, on another host than the primary's. Without "
            "it, the fleet runs one router with no failover",
            url="http://HOST:PORT the standby router binds",
            required=("host", "url"),
        ),
        "loadBalancer": _role_host(
            "The HAProxy load balancer of a router pair. Its host is the primary router's by "
            "default",
            url="http://HOST:PORT HAProxy binds, the origin clients use",
        ),
        "lease": _object(
            "How the router pair elects its primary: through narwhal-witness, which grants the "
            "lease",
            {
                "witnessHost": _string(
                    "The host, from spec.ssh.hosts, that runs the witness on port 8470. It "
                    "defaults to the load balancer's host. Give a host other than both router "
                    "hosts, so the pair survives the loss of either",
                    63,
                    pattern=_HOST_NAME,
                ),
            },
        ),
        "modelDir": _path(
            "The checkpoint directory on each engine host, which the engine mounts read-only. "
            "Required unless every engine sets its own in spec.ssh.engines"
        ),
        "runDir": _path(
            "An existing directory on each engine host. Required unless every engine sets its "
            "own in spec.ssh.engines"
        ),
        "modelCache": _path(
            "The workstation directory the model stage fetches spec.engines.model.fetch into "
            f"before it streams the tree to each engine host. Defaults to "
            f"{model_fetch.DEFAULT_CACHE}"
        ),
        "engines": _array(
            "Settings of single engines on their hosts", _SSH_ENGINE, 64, map_keys=["engine"]
        ),
        "monitoring": _object(
            "The monitoring stack on the primary router's host",
            {
                "fleetName": _string(
                    "The fleet label of every series",
                    63,
                    pattern=r"^[a-z0-9][a-z0-9_.-]{0,62}$",
                    default=DEFAULT_FLEET,
                ),
                "alertmanagerUrl": _string(
                    "The Alertmanager Prometheus sends alerts to, http(s)://HOST:PORT with an "
                    "optional path. Without one, alerts show only on the Prometheus alerts page",
                    512,
                    pattern=_PRINTABLE,
                ),
                "grafanaBindAddress": _string(
                    "The address Grafana listens on, without a port: Grafana always listens on "
                    "port 3000",
                    64,
                    pattern=_PRINTABLE,
                ),
                "prometheusListenAddress": _string(
                    "The address and port Prometheus listens on, ADDRESS:PORT, which the capacity "
                    "trial queries",
                    64,
                    pattern=_PRINTABLE,
                ),
                "targetsUrl": _string(
                    "The router whose targets make observe scrapes", 256, pattern=_PRINTABLE
                ),
            },
            default={},
        ),
    },
    required=["knownHosts", "secretsFile", "hosts", "router"],
    rules=[
        _rule(
            "!has(self.standby) || has(self.loadBalancer)",
            "a router pair needs spec.ssh.loadBalancer",
        )
    ],
)

# One workstation: `narwhal deploy --target local` reads spec.local. The CRD does not hold it,
# because no cluster runs a workstation's fleet. That target checks `LOCAL_SPEC`.
LOCAL = _object(
    "A fleet on one workstation, from a dev template that pins the model, the runtime, the "
    "memory budget and the ports. Each field but template overrides the template",
    {
        "template": _string(
            "The dev template: an installed template's file name, such as "
            "direct-ernie45-03b-v1.json, or a template file's path, relative to the fleet file",
            1024,
            min_length=1,
            pattern=_PATH,
        ),
        "templateSha256": _string(
            "The template file's SHA-256, which init writes; plan and run refuse a template "
            "that differs",
            64,
            pattern=_SHA256,
        ),
        "engineCount": _integer("Engines; the template's own count by default", 2, 8),
        "portBase": _integer(
            "The router's port. Engine HTTP ports start at +1, and for engines the template "
            "launches attestation ports at +101 and KV side-channel ports at +201",
            1,
            65535,
        ),
        "accelerator": _string(
            "For a template that starts its engines directly, the engine build: auto selects "
            "by the host's devices, none keeps the model on the CPU, and another value names a "
            "build the template pins. Default auto",
            32,
            pattern=r"^[a-z0-9][a-z0-9_.-]*$",
        ),
        "engineBinary": _path(
            "For a template that starts its engines directly, an engine server executable of "
            "the pinned build, in place of the one run downloads"
        ),
        "model": _path(
            "The model on the workstation, matching the template's checksums: a GGUF file, or "
            "a checkpoint directory. Default: the Hugging Face cache's copy, or one run downloads"
        ),
        "tokenizerDir": _path(
            "For a template that launches its engines, the directory with the tokenizer files "
            "and config.json. Default: the Hugging Face cache's copy, or one run downloads"
        ),
        "gpus": _array(
            "For a template that launches its engines, physical GPU UUIDs. One entry is the GPU "
            "every engine shares; with several, engine n runs on the nth. Default: the only GPU "
            "nvidia-smi lists",
            _string("A GPU UUID", 128, pattern=r"^GPU-[0-9A-Za-z-]+$"),
            8,
            min_items=1,
        ),
        "interface": _string(
            "For a template that launches its engines, the KV transfer interface. Default eth0",
            15,
            pattern=_FABRIC_INTERFACE,
        ),
        "memory": _object(
            "For a template that launches its engines, each engine's GPU memory and the memory "
            "the engines on one GPU may take: in MiB, or as fractions of the GPU's memory",
            {
                "engineMiB": _integer("Each engine's GPU memory in MiB", 1, 2**31 - 1),
                "deviceMiB": _integer("The GPU memory the engines on one GPU take", 1, 2**31 - 1),
                "engineFraction": _decimal("Each engine's fraction of the GPU's memory"),
                "deviceFraction": _decimal("The fraction the engines on one GPU take"),
            },
        ),
    },
    required=["template"],
)
# The spec fields the local target reads: spec.local, and the fields it lets override the
# template's own.
LOCAL_SPEC = _object(
    "The inputs of a fleet on one workstation",
    {
        "local": LOCAL,
        "slo": _SLO,
        "controller": router_settings.schema("controller", "The router's role controller"),
        "serving": router_settings.schema("serving", "The router's admission and queue"),
        "recovery": router_settings.schema("recovery", "How the router ejects and readmits"),
        "profiling": _PROFILING,
    },
    required=["local"],
)

# The fields a fleet needs on Kubernetes besides those the schema requires everywhere. The API
# server checks them as CEL rules of spec. The SSH target does not read them.
KUBERNETES_REQUIRED = (
    ("has(self.engines.modelVolume)", "spec.engines.modelVolume is required on Kubernetes"),
    (
        "!has(self.engines.image) || !self.engines.image.startsWith('sha256:')",
        "a cluster pulls spec.engines.image, so name it by registry digest, not image ID",
    ),
    (
        "!has(self.images.haproxy) || !self.images.haproxy.startsWith('sha256:')",
        "a cluster pulls spec.images.haproxy, so name it by registry digest, not image ID",
    ),
)
# The fields the rules above require on Kubernetes, and every engine's interface unless
# engines.fabricInterface gives it.
KUBERNETES_REQUIRED_FIELDS = ("spec.engines.modelVolume",)
# The fields SSH hosts require, which Kubernetes defaults or derives.
SSH_REQUIRED_FIELDS = ("spec.engines.image", "spec.engines.model.treeSha256")
# The fields only one target reads, by path. The reference page names the target of each.
# Every other field holds on both targets.
TARGET_ONLY = {
    "spec.ssh": "SSH",
    "spec.engines.modelVolume": "Kubernetes",
    "spec.engines.resources": "Kubernetes",
    "spec.engines.nodeCount": "Kubernetes",
    "spec.engines.nodeSelector": "Kubernetes",
    "spec.engines.tolerations": "Kubernetes",
    "spec.engines.apiKeySecret": "Kubernetes",
    "spec.engines.model.fetch.tokenSecret": "Kubernetes",
    "spec.images.host": "Kubernetes",
    "spec.routers": "Kubernetes",
    "spec.controlTokenSecret": "Kubernetes",
    "spec.haproxy": "Kubernetes",
    "spec.until": "Kubernetes",
    "spec.stopped": "Kubernetes",
    "spec.retainRuns": "Kubernetes",
}

_SPEC = _object(
    "The deployment inputs of the fleet",
    {
        "release": _RELEASE,
        "images": _IMAGES,
        "engines": _ENGINES,
        # An empty object, so the router overhead takes its default without targets.
        "slo": {**_SLO, "default": {}},
        "firstTokenMarginS": _decimal(
            "Seconds the first-token deadline adds to the calibrated candidate", default="0.1"
        ),
        "controller": router_settings.schema(
            "controller",
            "The role controller of the routers. A field left out keeps the router's default",
        ),
        "serving": router_settings.schema(
            "serving",
            "Admission, the queue, retries and request limits of the routers. A field left out "
            "keeps the router's default",
        ),
        "recovery": router_settings.schema(
            "recovery",
            "How the routers take a failing engine out of placement and back. A field left out "
            "keeps the router's default",
        ),
        "profiling": _PROFILING,
        "calibration": _CALIBRATION,
        "fabric": _FABRIC,
        "routers": _ROUTERS,
        "controlTokenSecret": _object(
            "The Secret that holds the routers' control token, which the routes that change "
            "membership, trust or lifecycle require: at least 32 random bytes, as 64 hex digits "
            "or 43 base64url characters. Name a new Secret to rotate the token. Without it, "
            f"the controller generates the Secret {ROUTER_TOKEN_SECRET['name']}, key "
            f"{ROUTER_TOKEN_SECRET['key']}, which the fleet owns",
            {
                "name": _string("The Secret's name", 253, pattern=_DNS_SUBDOMAIN),
                "key": _string("The key in the Secret", 253, pattern=r"^[-._A-Za-z0-9]+$"),
            },
            required=["name", "key"],
        ),
        "haproxy": _HAPROXY,
        "timeouts": _TIMEOUTS,
        "ssh": _SSH,
        "until": _string("The last stage to run; every stage by default", 63, enum=STAGES),
        "stopped": _boolean(
            "Stop the routers, HAProxy, engines and Jobs, keeping the volumes", default=False
        ),
        "retainRuns": _integer(
            "Run directories kept, the current one included", 1, MAX_RETAINED_RUNS, default=3
        ),
        "reuseFrom": _string(
            "The fleet UID of an earlier run directory of the namespace, from "
            "status.previousRuns, whose profiles and calibration a pass copies while every input "
            "they depend on matches. Pruning keeps that directory",
            36,
            pattern=_UID,
        ),
    },
    required=["engines"],
    rules=[
        *(_rule(rule, message) for rule, message in KUBERNETES_REQUIRED),
        _rule(
            "!has(self.engines.apiKeySecret) || !has(self.controlTokenSecret) || "
            "self.engines.apiKeySecret.name != self.controlTokenSecret.name || "
            "self.engines.apiKeySecret.key != self.controlTokenSecret.key",
            SHARED_SECRET,
        ),
    ],
)

# metav1.Condition, as controller-gen writes it.
_CONDITION = _object(
    "One condition of the fleet",
    {
        "type": _string(
            "The condition's type",
            316,
            pattern=r"^([a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*/)?"
            r"(([A-Za-z0-9][-A-Za-z0-9_.]*)?[A-Za-z0-9])$",
        ),
        "status": _string("True, False or Unknown", 7, enum=["True", "False", "Unknown"]),
        "observedGeneration": {
            "type": "integer",
            "format": "int64",
            "minimum": 0,
            "description": "The generation the condition was set from",
        },
        "lastTransitionTime": _string("When the status last changed", _TIME, format="date-time"),
        "reason": _string(
            "A CamelCase reason",
            1024,
            min_length=1,
            pattern=r"^[A-Za-z]([A-Za-z0-9_,:]*[A-Za-z0-9_])?$",
        ),
        "message": _string("What the reason means for this fleet", 32768),
    },
    required=["type", "status", "lastTransitionTime", "reason", "message"],
)

_STAGE_STATUS = _object(
    "One stage's instances",
    {
        "passed": _integer("Instances that passed", 0, 1_000_000),
        "total": _integer("Instances the stage runs", 0, 1_000_000),
        "lastPassedTime": _string("When an instance last passed", _TIME, format="date-time"),
    },
)

_STATUS = _object(
    "What the controller observed. Per-instance detail stays in the run record.",
    {
        "observedGeneration": {
            "type": "integer",
            "format": "int64",
            "minimum": 0,
            "description": "The generation the latest pass started from",
        },
        "conditions": _array(
            "Ready, Reconciling, Stalled, Stopped, EngineNodesReady, and one per stage",
            _CONDITION,
            len(CONDITIONS) + len(STAGES),
            map_keys=["type"],
        ),
        "serving": _boolean("The routers serve through HAProxy"),
        "stage": _string(
            "The stage the latest pass runs or stopped at, or `stopped` once spec.stopped took "
            "effect",
            63,
        ),
        "engines": _string(
            "Engines checked, of those the fleet names", 16, pattern=r"^[0-9]+/[0-9]+$"
        ),
        "stages": _object(
            "Each stage's instances",
            dict.fromkeys(STAGES, _STAGE_STATUS),
        ),
        "model": _object(
            "The checkpoint discover pinned",
            {
                "treeSha256": _string(
                    "The tree the first discover that passed found on every engine node, for a "
                    "fleet that sets no spec.engines.model.treeSha256. Every later discover of "
                    "this fleet refuses another tree",
                    64,
                    pattern=_SHA256,
                )
            },
        ),
        "previousRuns": _array(
            "The fleet UIDs of the run directories an earlier fleet of this name left",
            _string("A fleet UID", 36, pattern=_UID),
            MAX_RETAINED_RUNS,
        ),
        "exports": _array(
            f"The export Jobs the controller made for the latest {EXPORT_REQUEST} values",
            _object(
                "One export request's answer: its Job and, once the Job's pod succeeds, the "
                "pod and the SHA-256 and size of the log the controller read from it; or why "
                "the export failed",
                {
                    "nonce": _string("The request's nonce", 32, pattern=r"^[0-9a-f]{32}$"),
                    "job": _string("The export Job's name", 63),
                    "uid": _string("The export Job's UID", 36, pattern=_UID),
                    "pod": _string("The export Job's pod the controller read", 253),
                    "sha256": _string(
                        "The SHA-256 of the pod's log", 64, pattern=r"^[0-9a-f]{64}$"
                    ),
                    "size": _integer("The size of the pod's log in bytes", 0, 2**31 - 1),
                    "error": _string("Why the export failed", 1024),
                },
                required=["nonce"],
            ),
            4,
            map_keys=["nonce"],
        ),
        "fleetRequests": _array(
            f"The controller's answers to the latest {FLEET_REQUEST} values",
            _object(
                "One fleet request's answer: the router-check Job that runs it, then the "
                "outcome and the result document; or why the request failed",
                {
                    "nonce": _string("The request's nonce", 32, pattern=r"^[0-9a-f]{32}$"),
                    "verb": _string(
                        "The request's verb", 16, enum=["status", "drain", "readmit", "reset"]
                    ),
                    "job": _string("The router-check Job's name", 63),
                    "outcome": _string(
                        "The result's outcome", 16, enum=["ok", "degraded", "refused", "failed"]
                    ),
                    "result": _string("The result document, as JSON", 32 * 1024),
                    "error": _string("Why the request failed", 1024),
                },
                required=["nonce"],
            ),
            4,
            map_keys=["nonce"],
        ),
    },
)

SCHEMA = _object(
    "A Narwhal fleet: the engines, routers and gate Jobs of one namespace, and the inputs of "
    "its stage graph",
    {
        "apiVersion": _string("The resource's API version", 64),
        "kind": _string("The resource's kind", 64),
        "metadata": {"type": "object"},
        "spec": _SPEC,
        "status": _STATUS,
    },
    required=["spec"],
    rules=[
        _rule(
            f"self.metadata.name == '{NAME}'",
            f"a namespace holds one {KIND}, and it is named {NAME}",
        )
    ],
)

PRINTER_COLUMNS = [
    {"name": "Serving", "type": "boolean", "jsonPath": ".status.serving"},
    {
        "name": "Ready",
        "type": "string",
        "jsonPath": f'.status.conditions[?(@.type=="{READY}")].status',
    },
    {"name": "Stage", "type": "string", "jsonPath": ".status.stage"},
    {"name": "Engines", "type": "string", "jsonPath": ".status.engines"},
    {"name": "Age", "type": "date", "jsonPath": ".metadata.creationTimestamp"},
]


def crd_spec() -> dict:
    """Return the CRD's spec."""
    return {
        "group": GROUP,
        "names": {
            "kind": KIND,
            "listKind": LIST_KIND,
            "plural": PLURAL,
            "singular": SINGULAR,
            "categories": ["narwhal"],
        },
        "scope": "Namespaced",
        "versions": [
            {
                "name": VERSION,
                "served": True,
                "storage": True,
                "schema": {"openAPIV3Schema": SCHEMA},
                "subresources": {"status": {}},
                "additionalPrinterColumns": PRINTER_COLUMNS,
            }
        ],
    }


def canonical(document: Any) -> bytes:
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode()


def schema_digest() -> str:
    """Return the SHA-256 of the CRD's spec, which its `SCHEMA_SHA256` annotation carries."""
    return hashlib.sha256(canonical(crd_spec())).hexdigest()


def stored_digest(stored: Mapping[str, Any]) -> str:
    """Return the SHA-256 of a CRD the API server returned, over the fields `crd_spec()` sets.

    The API server adds defaults, such as `conversion`, so only the fields this module sets count.
    The function computes the digest from the stored spec itself and never trusts the CRD's
    `SCHEMA_SHA256` annotation.
    """
    spec = _block(stored, "spec")
    return hashlib.sha256(canonical({key: spec.get(key) for key in crd_spec()})).hexdigest()


def crd_current(stored: Mapping[str, Any]) -> bool:
    """Return whether a stored CRD holds this module's schema.

    The controller sets `Stalled` when it does not.
    """
    return (
        _block(stored, "metadata").get("name") == CRD_NAME
        and stored_digest(stored) == schema_digest()
    )


def crd() -> dict:
    """Return the CRD, as the narwhal chart's crds/ directory holds it."""
    return {
        "apiVersion": "apiextensions.k8s.io/v1",
        "kind": "CustomResourceDefinition",
        "metadata": {
            "name": CRD_NAME,
            "labels": dict(CRD_LABELS),
            "annotations": {SCHEMA_SHA256: schema_digest()},
        },
        "spec": crd_spec(),
    }


# The schema outside an API server: the SSH target reads a fleet file no API server checked.


def with_defaults(value: Any, schema: Mapping[str, Any] = SCHEMA) -> Any:
    """Return `value` with the schema's defaults filled in, as the API server fills them in.

    An absent field takes its default, and an object that a default creates takes its fields'
    defaults.
    """
    if isinstance(value, Mapping) and schema.get("type", "object") == "object":
        filled = dict(value)
        for name, child in (schema.get("properties") or {}).items():
            if name not in filled and "default" in child:
                filled[name] = json.loads(json.dumps(child["default"]))
            if name in filled:
                filled[name] = with_defaults(filled[name], child)
        return filled
    if isinstance(value, list) and schema.get("type") == "array":
        return [with_defaults(item, schema["items"]) for item in value]
    return value


_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "boolean": (bool,),
    "object": (dict,),
    "array": (list,),
}


def structural_problems(
    value: Any, schema: Mapping[str, Any] = SCHEMA, path: str = ""
) -> list[str]:
    """Return what the schema's structure refuses in `value`, by field.

    It covers unknown fields, missing required fields, types, bounds, patterns and choices. The
    CEL rules belong to the API server. The SSH target checks the same things from the variables
    that `ssh_env` gives.
    """
    where = path or "the fleet"
    kind = schema.get("type")
    if kind is not None:
        valid = isinstance(value, _TYPES[kind]) and not (
            kind == "integer" and isinstance(value, bool)
        )
        if not valid:
            return [f"{where} must be {'an' if kind[0] in 'aeiou' else 'a'} {kind}"]
    problems: list[str] = []
    if isinstance(value, dict):
        properties = schema.get("properties")
        extra = schema.get("additionalProperties")
        if "maxProperties" in schema and len(value) > schema["maxProperties"]:
            problems.append(f"{where} holds at most {schema['maxProperties']} entries")
        problems.extend(
            f"set {path + '.' if path else ''}{name}"
            for name in schema.get("required") or []
            if name not in value
        )
        for name, item in value.items():
            child_path = f"{path}.{name}" if path else str(name)
            if properties is not None and name in properties:
                problems.extend(structural_problems(item, properties[name], child_path))
            elif isinstance(extra, Mapping):
                problems.extend(structural_problems(item, extra, child_path))
            elif properties is not None:
                problems.append(f"{child_path} is no field of a {KIND}")
    elif isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            problems.append(f"{where} needs at least {schema['minItems']} items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            problems.append(f"{where} holds at most {schema['maxItems']} items")
        keys = schema.get("x-kubernetes-list-map-keys") or []
        seen: set[tuple] = set()
        for index, item in enumerate(value):
            problems.extend(structural_problems(item, schema["items"], f"{path}[{index}]"))
            if keys and isinstance(item, dict):
                found = tuple(json.dumps(item.get(key)) for key in keys)
                if found in seen:
                    problems.append(f"{path}[{index}] repeats {', '.join(keys)} of an earlier item")
                seen.add(found)
    elif isinstance(value, str):
        if len(value) > schema.get("maxLength", len(value)):
            problems.append(f"{where} holds at most {schema['maxLength']} characters")
        if len(value) < schema.get("minLength", 0):
            problems.append(f"{where} holds at least {schema['minLength']} characters")
        # As the API server's RE2 reads it: `$` is the end of the text, not a place before
        # a final newline.
        pattern = re.sub(r"(?<!\\)\$$", r"\\Z", schema.get("pattern", ""))
        if "pattern" in schema and not re.search(pattern, value):
            problems.append(f"{where}: {value!r} is not of the form the field takes")
        if "enum" in schema and value not in schema["enum"]:
            problems.append(f"{where} must be one of {', '.join(schema['enum'])}")
    elif isinstance(value, int) and not isinstance(value, bool):
        low, high = schema.get("minimum"), schema.get("maximum")
        if (low is not None and value < low) or (high is not None and value > high):
            problems.append(f"{where} must lie from {low} to {high}")
    return problems


# Spec to variables.


def _text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _set(env: dict[str, str], name: str, block: Mapping[str, Any], field: str) -> None:
    if block.get(field) is not None:
        env[name] = _text(block[field])


def _block(document: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    value = document.get(name)
    return value if isinstance(value, Mapping) else {}


def _joined(env: dict[str, str], name: str, block: Mapping[str, Any], field: str) -> None:
    if isinstance(block.get(field), list):
        env[name] = ",".join(_text(item) for item in block[field])


def stage_timeout_env(stage: str) -> str:
    """Return the variable that holds one stage's limit, as `stages.run` reads it."""
    return "NARWHAL_STAGE_" + re.sub(r"[^A-Z0-9]", "_", stage.upper()) + "_TIMEOUT_SECONDS"


def _normalised(path: str) -> bool:
    return bool(re.fullmatch(_NORMALISED, path)) and not re.search(_DOT_SEGMENT, path)


# The key of the controller's settings that holds the NFS exports behind the state volume, which
# the controller reads from its own mount of the state claim at start.
STATE_EXPORTS = "stateExports"


@dataclass(frozen=True)
class VolumePolicy:
    """The cluster admin's allow-lists for a fleet's model volume, as the chart's values hold them.

    The defaults are the chart's: only a PersistentVolumeClaim. `state_exports` are the (server,
    path) pairs of the NFS export behind the state volume. The controller sets them when it finds
    an export under its own mount of the state claim. No model volume may reach them.
    """

    sources: tuple[str, ...] = ("persistentVolumeClaim",)
    host_path_prefixes: tuple[str, ...] = ()
    nfs_servers: tuple[str, ...] = ()
    csi_drivers: tuple[str, ...] = ()
    nfs_path_prefixes: tuple[str, ...] = ()
    state_exports: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        unknown = sorted(set(self.sources) - set(MODEL_VOLUME_SOURCES))
        if unknown:
            raise ValueError(f"modelVolumeSources: {', '.join(unknown)} is no model volume source")
        for name, prefixes in (
            ("modelHostPathPrefixes", self.host_path_prefixes),
            ("modelNfsPathPrefixes", self.nfs_path_prefixes),
        ):
            for prefix in prefixes:
                if not _normalised(prefix):
                    raise ValueError(f"{name}: {prefix!r} is not a normalised absolute path")

    @classmethod
    def from_values(cls, values: Mapping[str, Any]) -> VolumePolicy:
        """Return the policy the narwhal chart's values set, with the chart's defaults.

        The controller adds the state volume's exports from its settings.
        """
        default = cls()
        return cls(
            tuple(values.get("modelVolumeSources", default.sources)),
            tuple(values.get("modelHostPathPrefixes", ())),
            tuple(values.get("modelNfsServers", ())),
            tuple(values.get("modelCsiDrivers", ())),
            tuple(values.get("modelNfsPathPrefixes", ())),
            tuple((str(server), str(path)) for server, path in values.get(STATE_EXPORTS, ())),
        )


def _unescaped(field: str) -> str:
    r"""Return a mountinfo field with its octal escapes, such as \040 for a space, decoded."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def _host(server: str) -> str:
    return server.strip("[]").lower()


def state_exports(mountinfo: str, mount_point: str) -> tuple[tuple[str, str], ...]:
    """Return the NFS export behind the mount at `mount_point`, as (server, path) pairs.

    `mountinfo` is the text of /proc/self/mountinfo. The server appears under the name the mount
    used and under the address the kernel resolved it to. The path is the path of the export, or
    for a bind mount of a directory inside the export, that directory. The result is empty when
    the mount is not NFS.
    """
    found: list[str] | None = None
    for line in mountinfo.splitlines():
        fields = line.split()
        if "-" not in fields[6:]:
            continue
        if len(fields) > 4 and _unescaped(fields[4]) == mount_point:
            # A later mount at the same point hides an earlier one.
            found = fields
    if found is None:
        return ()
    tail = found[found.index("-", 6) + 1 :]
    if len(tail) < 2 or tail[0] not in ("nfs", "nfs4"):
        return ()
    source = _unescaped(tail[1])
    if source.startswith("["):
        server, _, path = source[1:].partition("]:")
    else:
        server, _, path = source.partition(":")
    if not server or not path.startswith("/"):
        return ()
    servers = {_host(server)}
    for option in (tail[2] if len(tail) > 2 else "").split(","):
        if option.startswith("addr="):
            servers.add(_host(option.removeprefix("addr=")))
    paths = {_path_of(path)}
    root = _unescaped(found[3])
    if root not in ("", "/"):
        paths.add(_path_of(path, root))
    return tuple(sorted((s, p) for s in servers for p in paths))


def _path_of(*parts: str) -> str:
    """Return the absolute path of `parts` joined, with empty segments dropped."""
    segments = [segment for part in parts for segment in part.split("/") if segment]
    return "/" + "/".join(segments)


def _overlaps(path: str, other: str) -> bool:
    """Whether one path is, holds or lies in the other, by whole segments."""
    if path == other or "/" in (path, other):
        return True
    return path.startswith(other + "/") or other.startswith(path + "/")


def _check_state_exports(field: str, server: str, path: str, policy: VolumePolicy) -> None:
    """Refuse an NFS location that is, holds or lies in the state volume's export.

    The model volume would otherwise mount the run directories' salts and the key check's HMACs.
    """
    for state_server, state_path in policy.state_exports:
        if _host(server) == state_server and _overlaps(path, state_path):
            raise ValueError(
                f"{field}: {server}:{path} is, holds or lies in {state_server}:{state_path}, "
                "the export behind the state volume; serve the model from other storage"
            )


def check_model_volume(fleet: Mapping[str, Any], policy: VolumePolicy) -> None:
    """Refuse a fleet whose model volume the admin's `policy` does not allow.

    The source must be one of `policy.sources` and meet the rule for its kind: `_check_host_path`
    for a hostPath, `policy.nfs_servers` and `policy.nfs_path_prefixes` for NFS, and
    `policy.csi_drivers` for CSI. An empty list turns that source off. Only the controller also
    refuses an export in `policy.state_exports`, because the admission policy cannot see the state
    volume's storage.
    """
    source = _block(_block(_block(fleet, "spec"), "engines"), "modelVolume")
    if len(source) != 1 or next(iter(source)) not in MODEL_VOLUME_SOURCES:
        raise ValueError(
            "engines.modelVolume: set exactly one of " + ", ".join(MODEL_VOLUME_SOURCES)
        )
    [(kind, settings)] = source.items()
    settings = settings if isinstance(settings, Mapping) else {}
    if kind not in policy.sources:
        raise ValueError(
            f"engines.modelVolume.{kind}: the cluster admin allows only "
            f"{', '.join(policy.sources) or 'no source'} in modelVolumeSources"
        )
    if kind == "hostPath":
        _check_host_path(str(settings.get("path", "")), policy.host_path_prefixes)
    elif kind == "nfs":
        server, path = str(settings.get("server", "")), str(settings.get("path", ""))
        if server not in policy.nfs_servers:
            raise ValueError(f"engines.modelVolume.nfs.server: {server} is not in modelNfsServers")
        _check_nfs_path(path, policy.nfs_path_prefixes)
        _check_state_exports("engines.modelVolume.nfs", server, path, policy)
    elif kind == "csi":
        if settings.get("driver") not in policy.csi_drivers:
            raise ValueError(
                f"engines.modelVolume.csi.driver: {settings.get('driver')} is not in "
                "modelCsiDrivers"
            )
        attributes = settings.get("volumeAttributes")
        attributes = attributes if isinstance(attributes, Mapping) else {}
        if "server" in attributes and "share" in attributes:
            share = [str(attributes["share"]), str(attributes.get("subDir", ""))]
            if any(segment in (".", "..") for part in share for segment in part.split("/")):
                raise ValueError(
                    "engines.modelVolume.csi.volumeAttributes: share and subDir must hold no "
                    ". or .. segment"
                )
            _check_state_exports(
                "engines.modelVolume.csi.volumeAttributes",
                str(attributes["server"]),
                _path_of(*share),
                policy,
            )


def _check_nfs_path(path: str, prefixes: Sequence[str]) -> None:
    """Refuse a model NFS path unless it is normalised and at or below one of `prefixes`.

    The match is by whole segments. Without a prefix, nfs is off.
    """
    if not _normalised(path):
        raise ValueError(
            f"engines.modelVolume.nfs.path: {path!r} is not a normalised absolute path"
        )
    if not prefixes:
        raise ValueError(
            "engines.modelVolume.nfs: nfs is off; the cluster admin turns it on by listing the "
            "directories models are exported from in modelNfsPathPrefixes"
        )
    if not any(path == prefix or path.startswith(prefix + "/") for prefix in prefixes):
        raise ValueError(f"engines.modelVolume.nfs.path: {path} lies outside modelNfsPathPrefixes")


def _check_host_path(path: str, prefixes: Sequence[str]) -> None:
    """Refuse a model hostPath unless it is normalised, allowed and below a prefix.

    The path must lie at or below one of `prefixes`, matched by whole segments. Without a prefix,
    hostPath is off.
    """
    if not _normalised(path):
        raise ValueError(
            f"engines.modelVolume.hostPath.path: {path!r} is not a normalised absolute path"
        )
    if re.search(HOST_PATH_REFUSED, path):
        raise ValueError(
            f"engines.modelVolume.hostPath.path: {path} is or lies in a system, kubelet or "
            "container runtime directory"
        )
    if not prefixes:
        raise ValueError(
            "engines.modelVolume.hostPath: hostPath is off; the cluster admin turns it on by "
            "listing prefixes in modelHostPathPrefixes"
        )
    if not any(path == prefix or path.startswith(prefix + "/") for prefix in prefixes):
        raise ValueError(
            f"engines.modelVolume.hostPath.path: {path} lies outside modelHostPathPrefixes"
        )


def model_volume(spec: Mapping[str, Any]) -> dict:
    """Return the model volume source of an engines block that `check_model_volume` allowed.

    It sets `readOnly` and sets a hostPath's type to Directory.
    """
    [(kind, settings)] = _block(spec, "modelVolume").items()
    settings = dict(settings) if isinstance(settings, Mapping) else {}
    if kind == "hostPath":
        settings["type"] = "Directory"
    else:
        settings["readOnly"] = True
    return {kind: settings}


def node_ports(engines: Mapping[str, Any], engine: int) -> dict[str, Any]:
    """Return the ports engine `engine` (from 1) takes: its own, the fleet's, or the defaults."""
    nodes = engines.get("nodes") or []
    own = _block(nodes[engine - 1], "ports") if engine <= len(nodes) else {}
    return {**default_ports(engine), **_block(engines, "ports"), **own}


def check_router_margin(fleet: Mapping[str, Any], picker_margin: float) -> None:
    """Refuse routers that fence earlier than the endpoint picker stops picking them.

    The picker stops picking a holder `picker_margin` seconds before the Lease it last saw
    renewed would expire. A router fences itself `--lease-safety-margin` seconds before then.
    If the router margin is above the picker's, the picker sends requests to a holder that
    already refuses them, for the difference. If the router margin is smaller, the picker
    only holds requests a little longer while the Lease changes hands.
    """
    routers = _block(_block(fleet, "spec"), "routers")
    margin = router_settings.lease_safety_margin([str(a) for a in routers.get("args") or ()])
    if margin > picker_margin:
        raise ValueError(
            f"routers.args: --lease-safety-margin {margin:g} exceeds the endpoint picker's "
            f"{picker_margin:g}, the narwhal chart's gateway.endpointPicker.leaseSafetyMargin, "
            "so the picker would keep sending requests to a holder that has fenced itself; "
            "give the routers a margin no larger than the picker's"
        )


def gpu_ids_problems(engines: Mapping[str, Any]) -> list[str]:
    """Return a problem for each GPU IDs launch entry whose count is not `gpusPerEngine`.

    `engines` is the fleet's `spec.engines`. A fleet without `gpusPerEngine` has none.
    """
    per = engines.get("gpusPerEngine")
    if per is None:
        return []
    problems = []
    for item in engines.get("launch") or []:
        name = str(item.get("name", ""))
        ids = [part for part in str(item.get("value", "")).split(",") if part.strip()]
        if re.fullmatch(GPU_IDS_ENTRY, name) and len(ids) != per:
            problems.append(
                f"the spec.engines.launch entry {name} names {len(ids)} "
                f"{'GPU' if len(ids) == 1 else 'GPUs'} and spec.engines.gpusPerEngine is {per}: "
                f"give the entry {per} GPU IDs, or leave it out"
            )
    return problems


def spec_env(
    fleet: Mapping[str, Any],
    *,
    state_claim: str,
    policy: VolumePolicy,
    picker_margin: float | None = None,
) -> dict[str, str]:
    """Return the variables `kubernetes_target.inputs()` reads, from a `NarwhalFleet` object.

    `state_claim` names the state PersistentVolumeClaim that the chart made. `policy` holds the
    admin's model volume allow-lists. `picker_margin` is the endpoint picker's lease safety margin
    when the chart runs a picker, and `check_router_margin` holds the routers to it. A field that
    the fleet leaves out gives no variable. Raise `ValueError` for a fleet with another name, or
    for a value that the launch, model volume, router margin or key checks refuse.
    """
    metadata = _block(fleet, "metadata")
    if metadata.get("name") != NAME:
        raise ValueError(f"a namespace holds one {KIND}, and it is named {NAME}")
    # The API server filled the defaults in already; a fleet read from a file has them too.
    fleet = with_defaults(fleet)
    spec = _block(fleet, "spec")
    engines = _block(spec, "engines")
    refused = sorted(
        str(item.get("name"))
        for item in engines.get("launch") or []
        if not re.fullmatch(r"NARWHAL_[A-Z0-9_]+", str(item.get("name")))
        or re.fullmatch(LAUNCH_REFUSED, str(item.get("name")))
    )
    if refused:
        raise ValueError(f"engines.launch: the fleet sets or refuses {', '.join(refused)}")
    env = {str(item["name"]): _text(item.get("value", "")) for item in engines.get("launch") or []}
    namespace = str(metadata.get("namespace", ""))
    env[NAMESPACE_ENV] = namespace
    env[FLEET_UID_ENV] = str(metadata.get("uid", ""))
    env[STATE_CLAIM_ENV] = state_claim

    images = _block(spec, "images")
    _set(env, HAPROXY_IMAGE_ENV, images, "haproxy")
    _set(env, FABRIC_IMAGE_ENV, images, "host")

    _set(env, "NARWHAL_ENGINE_IMAGE", engines, "image")
    model = _block(engines, "model")
    _set(env, "NARWHAL_ENGINE_MODEL_NAME", model, "name")
    _set(env, "NARWHAL_MODEL_TREE_SHA256", model, "treeSha256")
    if model.get("file"):
        env["NARWHAL_MODEL_PATH"] = f"{MODEL_MOUNT}/{model['file']}"
    _set(env, "NARWHAL_MODEL_SHA256", model, "fileSha256")
    fetch = _block(model, "fetch")
    for name, field in FETCH_FIELDS.items():
        _set(env, name, fetch, field)
    token_secret = _block(fetch, "tokenSecret")
    if token_secret:
        env[MODEL_TOKEN_SECRET_ENV] = (
            f"{token_secret.get('name', '')}/{token_secret.get('key', '')}"
        )
    if "modelVolume" in engines:
        check_model_volume(fleet, policy)
        env[MODEL_VOLUME_ENV] = json.dumps(model_volume(engines), sort_keys=True)
    resources = _block(engines, "resources")
    _set(env, GPU_RESOURCE_ENV, resources, "gpu")
    _set(env, RDMA_RESOURCE_ENV, resources, "rdma")
    _set(env, RUNTIME_CLASS_ENV, resources, "runtimeClassName")
    ports = _block(engines, "ports")
    for field, name in PORT_FIELDS:
        _set(env, f"NARWHAL_{name}", ports, field)
    _set(env, "NARWHAL_FABRIC_INTERFACE", engines, "fabricInterface")
    shared_rdma = _block(engines, "rdma")
    _set(env, "NARWHAL_RDMA_GID_INDEX", shared_rdma, "gidIndex")
    _set(env, "NARWHAL_RDMA_ROCE_MODE", shared_rdma, "roceMode")
    secret = _block(engines, "apiKeySecret")
    if secret:
        env[API_KEY_SECRET_ENV] = f"{secret.get('name', '')}/{secret.get('key', '')}"
    _set(env, NODE_COUNT_ENV, engines, "nodeCount")
    if "nodeSelector" in engines:
        env[NODE_SELECTOR_ENV] = canonical(engines["nodeSelector"]).decode()
    if "tolerations" in engines:
        env[TOLERATIONS_ENV] = canonical(engines["tolerations"]).decode()
    if problems := gpu_ids_problems(engines):
        raise ValueError("; ".join(problems))
    _set(env, GPUS_PER_ENGINE_ENV, engines, "gpusPerEngine")
    for n, node in enumerate(engines.get("nodes") or [], start=1):
        role = f"engine-{n}"
        prefix = f"NARWHAL_NODE_{n}_"
        _set(env, prefix + "KUBERNETES_NODE", node, "node")
        _set(env, prefix + "FABRIC_INTERFACE", node, "fabricInterface")
        rdma = _block(node, "rdma")
        _set(env, prefix + "RDMA_GID_INDEX", rdma, "gidIndex")
        _set(env, prefix + "RDMA_ROCE_MODE", rdma, "roceMode")
        own = _block(node, "ports")
        for field, name in PORT_FIELDS:
            _set(env, prefix + name, own, field)
        resolved = node_ports(engines, n)
        for field, name in PORT_FIELDS:
            if field not in own and field not in ports:
                env[prefix + name] = _text(resolved[field])
        host = f"{role}.{ENGINE_SERVICE}.{namespace}.svc"
        if resolved.get("engine") is not None:
            env[prefix + "URL"] = f"http://{host}:{resolved['engine']}"
        if resolved.get("attestation") is not None:
            env[prefix + "ATTESTATION_URL"] = f"http://{host}:{resolved['attestation']}" + (
                ATTESTATION_PATH
            )

    slo = _block(spec, "slo")
    for name, field in zip(SLO, ("ttftS", "tpotS", "routerOverheadS"), strict=True):
        _set(env, name, slo, field)
    _set(env, MARGIN, spec, "firstTokenMarginS")
    env.update(router_settings.env(spec))
    profiling = _block(spec, "profiling")
    for name, field in zip(
        PROFILE[:3], ("prefillLens", "decodeInputLens", "decodeConcurrency"), strict=True
    ):
        _joined(env, name, profiling, field)
    _set(env, PROFILE[3], profiling, "warmupRequests")
    calibration = _block(spec, "calibration")
    _joined(env, CALIBRATION[0], calibration, "inputTokens")
    _set(env, CALIBRATION[1], calibration, "samples")
    _set(env, CALIBRATION[2], calibration, "observationTimeoutS")
    fabric_block = _block(spec, "fabric")
    workload = _block(fabric_block, "workload")
    for (_, name, _), field in zip(
        fabric.WORKLOAD,
        ("promptTokens", "handoffsPerS", "burst", "transferBudgetS", "headroom"),
        strict=True,
    ):
        _set(env, name, workload, field)
    _set(env, fabric.TEST_PORT, fabric_block, "testPort")

    if picker_margin is not None:
        check_router_margin(fleet, picker_margin)
    if "routers" in spec:
        env[ROUTERS_ENV] = canonical(spec["routers"]).decode()
    token = _block(spec, "controlTokenSecret")
    if token:
        env[CONTROL_TOKEN_SECRET_ENV] = f"{token.get('name', '')}/{token.get('key', '')}"
        if env[CONTROL_TOKEN_SECRET_ENV] == env.get(API_KEY_SECRET_ENV):
            raise ValueError(SHARED_SECRET)
    if "haproxy" in spec:
        env[HAPROXY_ENV] = canonical(spec["haproxy"]).decode()
    timeouts = _block(spec, "timeouts")
    _set(env, TIMEOUT_ENV, timeouts, "defaultSeconds")
    for stage, seconds in _block(timeouts, "stages").items():
        env[stage_timeout_env(stage)] = _text(seconds)
    controlled = sorted(name for name, value in env.items() if re.search(CONTROL, value))
    if controlled:
        raise ValueError(f"a control character reaches {', '.join(controlled)}")
    return env


# The fact of each variable `spec_env` gives, by the full name's pattern. `None` marks a
# variable that is no input. `kubernetes_target.inputs()` files every NARWHAL_ variable that
# it does not claim under `discovery`.
VARIABLE_FACTS: tuple[tuple[str, str | None], ...] = (
    (NAMESPACE_ENV, "cluster"),
    # The nodes access lists for discover to place the engines on.
    (NODE_COUNT_ENV, "cluster"),
    (NODE_SELECTOR_ENV, "cluster"),
    (TOLERATIONS_ENV, "cluster"),
    *((name, "model") for name in FETCH_VARIABLES),
    # Rotating the token changes no file, so its Secret is no input.
    (MODEL_TOKEN_SECRET_ENV, None),
    (FLEET_UID_ENV, "cluster"),
    (API_KEY_SECRET_ENV, "credential"),
    (CONTROL_TOKEN_SECRET_ENV, "control_credential"),
    (ROUTERS_ENV, "router"),
    (HAPROXY_ENV, "router"),
    # Only router-start runs HAProxy; the fabric image stays under discovery, whose interface
    # probe runs it.
    (HAPROXY_IMAGE_ENV, "router"),
    (fabric.TEST_PORT, "fabric_test"),
    (r"NARWHAL_(NODE_[1-9][0-9]*_)?RDMA_(GID_INDEX|ROCE_MODE)", "fabric_test"),
    *((name, "fabric_workload") for _, name, _ in fabric.WORKLOAD),
    *((name, "slo") for name in SLO),
    (MARGIN, "deadline_margin"),
    (router_settings.ENV, "slo"),
    *((name, "profiling") for name in PROFILE),
    *((name, "calibration") for name in CALIBRATION),
    (r"NARWHAL_STAGE_([A-Z0-9_]+_)?TIMEOUT_SECONDS", None),
    (r"NARWHAL_[A-Z0-9_]+", "discovery"),
)


def variable_fact(name: str) -> str | None:
    """Return the fact a `spec_env` variable belongs to, from the first matching row.

    The rows are `VARIABLE_FACTS`.
    """
    for pattern, fact in VARIABLE_FACTS:
        if re.fullmatch(pattern, name):
            return fact
    raise ValueError(f"{name} is no variable of a fleet")


# The fleet field each engine's variable comes from, under spec.engines.nodes[<n - 1>], and
# the field each fleet-wide variable comes from.
NODE_FIELDS = {
    "KUBERNETES_NODE": "node",
    "FABRIC_INTERFACE": "fabricInterface",
    "RDMA_GID_INDEX": "rdma.gidIndex",
    "RDMA_ROCE_MODE": "rdma.roceMode",
    **{name: f"ports.{field}" for field, name in PORT_FIELDS},
}
SHARED_FIELDS = {
    **{
        name.removeprefix("NARWHAL_"): f"spec.engines.model.fetch.{field}"
        for name, field in FETCH_FIELDS.items()
    },
    "ENGINE_IMAGE": "spec.engines.image",
    "ENGINE_MODEL_NAME": "spec.engines.model.name",
    "MODEL_TREE_SHA256": "spec.engines.model.treeSha256",
    "FABRIC_INTERFACE": "spec.engines.fabricInterface",
    "RDMA_GID_INDEX": "spec.engines.rdma.gidIndex",
    "RDMA_ROCE_MODE": "spec.engines.rdma.roceMode",
    **{name: f"spec.engines.ports.{field}" for field, name in PORT_FIELDS},
}
# A deployment variable that a message names. If the message already names the variable as a
# launch entry, the variable stays as it is, so neither rewrite names the entry twice.
VARIABLE = re.compile(
    r"(?<!spec\.engines\.launch entry )"
    r"\bNARWHAL_(?:NODE_([1-9][0-9]*)_)?([A-Z][A-Z0-9_]*[A-Z0-9])\b"
)
# `NARWHAL_X or NARWHAL_NODE_<n>_X`, as a message on SSH hosts names an input of one engine.
_EITHER = re.compile(r"\bNARWHAL_([A-Z][A-Z0-9_]*[A-Z0-9]) or NARWHAL_NODE_([1-9][0-9]*)_\1\b")


def _launch(name: str) -> bool:
    """Whether `name` is a variable spec.engines.launch may set."""
    return re.fullmatch(LAUNCH_REFUSED, name) is None


def _field(node: str | None, name: str) -> str | None:
    if node is not None and name in NODE_FIELDS:
        return f"spec.engines.nodes[{int(node) - 1}].{NODE_FIELDS[name]}"
    if node is None and name in SHARED_FIELDS:
        return SHARED_FIELDS[name]
    if node is None and name in NODE_FIELDS:
        return f"spec.engines.nodes[].{NODE_FIELDS[name]}"
    variable = f"NARWHAL_{f'NODE_{node}_' if node else ''}{name}"
    return f"the spec.engines.launch entry {variable}" if _launch(variable) else None


def fleet_terms(message: str) -> str:
    """Return `message` with each deployment variable it names replaced by the field that sets it.

    The message is one that SSH hosts word with variable names. A variable that no field sets
    stays in the message.
    """

    def either(match: re.Match[str]) -> str:
        name, node = match[1], match[2]
        if name in NODE_FIELDS:
            return str(_field(node, name))
        variable = f"NARWHAL_{name}"
        if _launch(variable):
            return f"the spec.engines.launch entry {variable} or NARWHAL_NODE_{node}_{name}"
        return match[0]

    def one(match: re.Match[str]) -> str:
        return _field(match[1], match[2]) or match[0]

    # The text between the pairs is translated variable by variable.
    found = list(_EITHER.finditer(message))
    out = []
    for index, match in enumerate(found):
        text = message[(found[index - 1].end() if index else 0) : match.start()]
        out.append(VARIABLE.sub(one, text))
        out.append(either(match))
    out.append(VARIABLE.sub(one, message[found[-1].end() if found else 0 :]))
    return "".join(out)
