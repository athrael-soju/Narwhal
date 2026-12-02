"""Define the `NarwhalFleet` custom resource: its API group, schema and deployment inputs."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

from ...contracts import API_GROUP as GROUP
from ...observability.stack.make_targets import DEFAULT_FLEET
from ...profiling.calibration import MIN_SAMPLES_PER_GROUP
from .. import model_fetch
from ..kubernetes.graph import KUBERNETES_GRAPH
from ..launch_engine.kubernetes import (
    MODEL_VOLUME_SOURCES,
)
from ..pipeline.commands import STAGE_LIMITS
from ..pipeline.deploy_graph import DEPLOY_GRAPH
from . import router_settings, topology

STATE_CLAIM_ENV = "NARWHAL_KUBERNETES_STATE_CLAIM"

VERSION = "v1alpha1"
API_VERSION = f"{GROUP}/{VERSION}"
KIND = "NarwhalFleet"
LIST_KIND = f"{KIND}List"
PLURAL = "narwhalfleets"
SINGULAR = "narwhalfleet"
CRD_NAME = f"{PLURAL}.{GROUP}"
NAME = "fleet"


def qualified(name: str) -> str:
    """Return a label, annotation or scheduling gate key in the fleet's group: `<GROUP>/<name>`."""
    return f"{GROUP}/{name}"


PLACEMENT_GATE = qualified("placement")
ATTESTATION_PORT = qualified("attestation-port")
GATE_LABEL = qualified("gate")
CONFIG_SHA256 = qualified("config-sha256")
SCHEMA_SHA256 = qualified("schema-sha256")
REQUESTED_AT = qualified("requested-at")
EXPORT_REQUEST = qualified("export-request")
FLEET_REQUEST = qualified("fleet-request")
# Lease names are DNS subdomains, so the group can follow a label.
CONTROLLER_LEASE = f"controller.{GROUP}"
# The field manager of `narwhal deploy`. The CLI follows a fleet whose spec another manager
# owns and never writes to it.
CLI_MANAGER = "narwhal-cli"
# The CRD's labels. Helm installs it from the narwhal chart's crds/ directory, which it never
# templates, upgrades or deletes, so they name no release.
CRD_LABELS = {"app.kubernetes.io/name": "narwhal", "app.kubernetes.io/part-of": "narwhal"}

READY = "Ready"
RECONCILING = "Reconciling"
STALLED = "Stalled"
STOPPED = "Stopped"
ENGINE_NODES_READY = "EngineNodesReady"
CONDITIONS = (READY, RECONCILING, STALLED, STOPPED, ENGINE_NODES_READY)
STAGE_CONDITION = f"stage.{GROUP}/"
STAGES = KUBERNETES_GRAPH.order()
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
ROUTERS_ENV = "NARWHAL_KUBERNETES_ROUTERS"
CONTROL_TOKEN_SECRET_ENV = "NARWHAL_KUBERNETES_CONTROL_TOKEN_SECRET"
# The Secrets the controller generates, each owned by the fleet, for a fleet that names no
# controlTokenSecret or engines.apiKeySecret. The narwhal chart's Role lets the controller get
# these names alone.
ROUTER_TOKEN_SECRET = {"name": "narwhal-router-token", "key": "token"}
ENGINE_KEY_SECRET = {"name": "narwhal-engine-key", "key": "key"}
GENERATED_SECRETS = (ROUTER_TOKEN_SECRET, ENGINE_KEY_SECRET)
NODE_COUNT_ENV = "NARWHAL_KUBERNETES_NODE_COUNT"
NODE_SELECTOR_ENV = "NARWHAL_KUBERNETES_NODE_SELECTOR"
MAX_NODE_LABELS = 16
TOLERATIONS_ENV = "NARWHAL_KUBERNETES_TOLERATIONS"
MAX_TOLERATIONS = 16
GPUS_PER_ENGINE_ENV = topology.GPUS_PER_ENGINE
MAX_GPUS_PER_ENGINE = 64
GPU_IDS_ENTRY = r"NARWHAL_(NODE_[0-9]+_)?GPU_IDS"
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
ROUTER_VOLUME_LIMIT = "1Gi"
ROUTER_CLAIM_SIZE = "spec.routers.size is required with spec.routers.storageClassName"
HAPROXY_REPLICAS = 2
TIMEOUT_ENV = "NARWHAL_STAGE_TIMEOUT_SECONDS"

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
    r"|.*(SECRET|PASSWORD|PASSWD|CREDENTIAL|APIKEY).*|(.*_)?(TOKENS?|KEYS?|CREDS)(_.*)?"
    r")$"
)
CONTROL = r"[\x00-\x1f\x7f-\x9f]"
_PRINTABLE = r"^[^\x00-\x1f\x7f-\x9f]*$"
NORMALISED = r"^(/[^/\x00-\x1f\x7f-\x9f]+)+$"
HOST_PATH_REFUSED = (
    r"^/(proc|sys|dev|run|var/run|etc|boot|root|home|host|var/log|var/snap|opt/cni"
    r"|var/lib/(kubelet|etcd|containerd|docker|containers|cri-o|crio|rancher|k0s|cni))(/|$)"
    r"|^/(var|var/lib|opt)$"
)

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
DOT_SEGMENT = r"(^|/)\.\.?(/|$)"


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
    rules = [_rule("!" + _matches(DOT_SEGMENT), "must not hold a . or .. segment")]
    if host:
        rules.append(
            _rule(
                "!" + _matches(HOST_PATH_REFUSED),
                "must not be or lie in a node's system, kubelet or container runtime directory",
            )
        )
    return _string(description, 4096, pattern=NORMALISED, rules=rules)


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

PORT_FIELDS = (
    ("engine", "ENGINE_PORT"),
    ("attestation", "ATTEST_PORT"),
    ("sideChannel", "KV_SIDE_CHANNEL_PORT"),
    ("ucxTcpPortRange", "UCX_TCP_PORT_RANGE"),
)
_PORT_RANGE = r"^[0-9]{1,5}-[0-9]{1,5}$"


_SINGLE_PORTS = ("engine", "attestation", "sideChannel")
_OUTSIDE = (
    "all(p, p < int(self.ucxTcpPortRange.split('-')[0]) "
    "|| p > int(self.ucxTcpPortRange.split('-')[1]))"
)
PORTS_IN_RANGE = (
    "the engine, attestation and side channel ports must lie outside the UCX TCP port range"
)


def default_ports(engine: int) -> dict[str, Any]:
    """Return the ports engine `engine` (from 1) takes when no setting names them."""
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
                    pattern=r"^[^/\x00-\x1f\x7f-\x9f]+(/[^/\x00-\x1f\x7f-\x9f]+)*$",
                    rules=[_rule("!" + _matches(DOT_SEGMENT), "must not hold a . or .. segment")],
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
KUBERNETES_REQUIRED_FIELDS = ("spec.engines.modelVolume",)
SSH_REQUIRED_FIELDS = ("spec.engines.image", "spec.engines.model.treeSha256")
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
    """Return the SHA-256 of a CRD the API server returned, over the fields `crd_spec()` sets."""
    spec = block(stored, "spec")
    return hashlib.sha256(canonical({key: spec.get(key) for key in crd_spec()})).hexdigest()


def crd_current(stored: Mapping[str, Any]) -> bool:
    """Return whether a stored CRD holds this module's schema."""
    return (
        block(stored, "metadata").get("name") == CRD_NAME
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


def with_defaults(value: Any, schema: Mapping[str, Any] = SCHEMA) -> Any:
    """Return `value` with the schema's defaults filled in, as the API server fills them in."""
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


def block(document: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    """Return the mapping under `name`, or an empty one."""
    value = document.get(name)
    return value if isinstance(value, Mapping) else {}
