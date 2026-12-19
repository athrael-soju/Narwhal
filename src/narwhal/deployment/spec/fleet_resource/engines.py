"""Schema of spec.engines in a NarwhalFleet."""

from __future__ import annotations

import itertools
from typing import Any

from ...launch_engine.kubernetes import MODEL_VOLUME_CHOICE, MODEL_VOLUME_SOURCES
from .. import topology
from .identity import (
    ENGINE_KEY_SECRET,
    LAUNCH_REFUSED,
    MAX_ATTRIBUTES,
    MAX_ENGINES,
    MAX_GPUS_PER_ENGINE,
    MAX_LAUNCH,
    MAX_NODE_LABELS,
    MAX_TOLERATIONS,
    WEEK_SECONDS,
)
from .patterns import (
    DNS_SUBDOMAIN,
    DOT_SEGMENT,
    ENGINE_IMAGE,
    FABRIC_INTERFACE,
    PRINTABLE,
    RESOURCE,
    SHA256,
)
from .rules import (
    UNRESERVED,
    absolute_path_field,
    array_field,
    cel_match,
    cel_rule,
    integer_field,
    object_field,
    read_only_field,
    string_field,
)

_MODEL_VOLUME = object_field(
    "The volume that serves the staged checkpoint to every engine pod, read-only. Set "
    "exactly one source.",
    {
        "persistentVolumeClaim": object_field(
            "A PersistentVolumeClaim in the fleet's namespace",
            {
                "claimName": string_field("The claim's name", 253, pattern=DNS_SUBDOMAIN),
                "readOnly": read_only_field(),
            },
            required=["claimName"],
        ),
        "hostPath": object_field(
            "A directory on every engine node. The controller refuses it unless the cluster "
            "admin lists hostPath in the narwhal chart's modelVolumeSources and a prefix of its "
            "path in modelHostPathPrefixes, which is empty by default.",
            {
                "path": absolute_path_field(
                    "The directory's normalized absolute path on the node", host=True
                ),
                "type": string_field(
                    "Directory: the kubelet refuses a path that is not an existing directory",
                    16,
                    enum=["Directory"],
                    default="Directory",
                ),
            },
            required=["path"],
        ),
        "nfs": object_field(
            "An NFS export. The controller refuses it unless the cluster admin lists nfs in the "
            "narwhal chart's modelVolumeSources, its server in modelNfsServers and a directory "
            "above its path in modelNfsPathPrefixes, and refuses one that is, contains or lies "
            "in the export behind the state volume.",
            {
                "server": string_field(
                    "The NFS server's host name or address", 253, pattern=r"^[A-Za-z0-9.:\[\]-]+$"
                ),
                "path": absolute_path_field("The exported directory"),
                "readOnly": read_only_field(),
            },
            required=["server", "path"],
        ),
        "csi": object_field(
            "A CSI ephemeral volume. The controller refuses it unless the cluster admin lists "
            "csi in the narwhal chart's modelVolumeSources and its driver in modelCsiDrivers. "
            "A listed driver must not reach the state volume's storage: the controller can "
            "refuse only server and share attributes, as NFS CSI drivers take them, that name "
            "the export behind the state volume.",
            {
                "driver": string_field("The CSI driver's name", 63, pattern=DNS_SUBDOMAIN),
                "readOnly": read_only_field(),
                "volumeAttributes": {
                    "type": "object",
                    "description": "The driver's volume attributes",
                    "maxProperties": MAX_ATTRIBUTES,
                    "additionalProperties": {
                        "type": "string",
                        "maxLength": 1024,
                        "pattern": PRINTABLE,
                    },
                    "x-kubernetes-validations": [
                        cel_rule(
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
        cel_rule(
            "[" + ", ".join(f"has(self.{name})" for name in MODEL_VOLUME_SOURCES) + "]"
            ".filter(set, set).size() == 1",
            "set exactly one of " + MODEL_VOLUME_CHOICE,
        )
    ],
)


_LAUNCH = array_field(
    "More launch inputs of the engine backend, as the variables discovery reads, such as "
    "NARWHAL_ENGINE_BACKEND or NARWHAL_TRANSFER_NET_DEVICES. A name that another field of the "
    "fleet sets, or that looks like a credential, is refused.",
    object_field(
        "One launch input",
        {
            "name": string_field(
                "The variable's name",
                128,
                pattern=r"^NARWHAL_[A-Z0-9_]+$",
                rules=[
                    cel_rule(
                        "!" + cel_match(LAUNCH_REFUSED),
                        "must not name a variable that another fleet field sets, or look like a "
                        "credential: put credentials in engines.apiKeySecret or "
                        "controlTokenSecret",
                    )
                ],
            ),
            "value": string_field("The variable's value", 4096, pattern=PRINTABLE),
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
    ("nccl", "NCCL_PORT"),
    ("ucxTcpPortRange", "UCX_TCP_PORT_RANGE"),
)


_PORT_RANGE = r"^[0-9]{1,5}-[0-9]{1,5}$"


_SINGLE_PORTS = ("engine", "attestation", "sideChannel", "nccl")


_OUTSIDE = (
    "all(p, p < int(self.ucxTcpPortRange.split('-')[0]) "
    "|| p > int(self.ucxTcpPortRange.split('-')[1]))"
)


PORTS_DIFFER = "the engine, attestation, side channel and NCCL ports must differ"


PORTS_IN_RANGE = (
    "the engine, attestation, side channel and NCCL ports must lie outside the UCX TCP port range"
)


def default_ports(engine: int) -> dict[str, Any]:
    """Default ports of an engine, keyed by schema field."""
    found = topology.default_ports(engine)
    return {
        key: found[name] if key == "ucxTcpPortRange" else int(found[name])
        for key, name in PORT_FIELDS
    }


_PORT_DEFAULTS = (
    "Engine n, the first being 1, uses by default engine port 8000+n, attestation port "
    "9000+n, side channel port 5600+n, NCCL port 5700+n and the UCX TCP ports from "
    "20000+100(n-1) for 100 ports, so engines that share a host never share a port"
)


def _ports(description: str) -> dict:
    fields = {
        "engine": integer_field("The engine's HTTP port", 1, 65535),
        "attestation": integer_field("The attestation sidecar's HTTP port", 1, 65535),
        "sideChannel": integer_field(
            "The port the engine's KV connector listens on for its peers' handshakes",
            1,
            65535,
        ),
        "nccl": integer_field(
            "The port the engine's processes meet on to set up NCCL, for an engine backend "
            "that takes one",
            1,
            65535,
        ),
        "ucxTcpPortRange": string_field(
            "LOW-HIGH, the ports UCX TCP listeners take", 11, pattern=_PORT_RANGE
        ),
    }
    held = ", ".join(f"has(self.{name}) ? self.{name} : -1" for name in _SINGLE_PORTS)
    distinct = " && ".join(
        f"(!has(self.{a}) || !has(self.{b}) || self.{a} != self.{b})"
        for a, b in itertools.combinations(_SINGLE_PORTS, 2)
    )
    return object_field(
        description,
        fields,
        rules=[
            cel_rule(distinct, PORTS_DIFFER),
            cel_rule(f"!has(self.ucxTcpPortRange) || [{held}].{_OUTSIDE}", PORTS_IN_RANGE),
        ],
    )


_SECRET_KEY = r"^[-._A-Za-z0-9]+$"


_FETCH = object_field(
    "Where the model stage fetches the checkpoint from, before discovery. The stage writes the "
    "tree into the model volume, and runs again when a field here or treeSha256 changes. "
    "Omit it to stage the checkpoint manually.",
    {
        "source": string_field(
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
        "revision": string_field(
            "For an hf:// source, the full 40-character commit hash to fetch. A branch or tag "
            "can move, so neither is accepted",
            40,
            pattern=r"^[0-9a-f]{40}$",
        ),
        "endpoint": string_field(
            "The service's https URL, for a Hub mirror or an S3-compatible store other than "
            "AWS. Defaults to https://huggingface.co, or the AWS endpoint of region",
            512,
            pattern=r"^https://[^\s/?#\x00-\x1f\x7f-\x9f]+(/[^\s?#\x00-\x1f\x7f-\x9f]*)?$",
        ),
        "region": string_field(
            "For an s3:// source, the bucket's region, which signs each request. Defaults to "
            "us-east-1",
            32,
            pattern=r"^[a-z0-9-]+$",
        ),
        "tokenSecret": object_field(
            "The Secret with the access token: a Hub token, or <access key ID>:<secret access "
            "key>[:<session token>] for object storage. Only the model Job reads it",
            {
                "name": string_field("The Secret's name", 253, pattern=DNS_SUBDOMAIN),
                "key": string_field("The key in the Secret", 253, pattern=_SECRET_KEY),
            },
            required=["name", "key"],
        ),
    },
    required=["source"],
    rules=[
        cel_rule(
            "self.source.startsWith('hf://') == has(self.revision)",
            "set revision for an hf:// source, and only for one",
        ),
        cel_rule(
            "!has(self.region) || self.source.startsWith('s3://')",
            "set region only for an s3:// source",
        ),
    ],
)


def _rdma(description: str) -> dict:
    return object_field(
        description,
        {
            "gidIndex": integer_field(
                "The global identifier (GID) index of the HCA port. By default, discover selects "
                "the GID for RDMA over Converged Ethernet (RoCE) v2 that matches the fabric "
                "address, or GID 0 of an InfiniBand port",
                0,
                255,
            ),
            "roceMode": string_field(
                "v2 or v1 for RoCE, or infiniband for a native InfiniBand port",
                16,
                enum=["v2", "v1", "infiniband"],
            ),
        },
    )


_NODE = object_field(
    "One engine, in role order, so the first entry is engine-1: the host or node it runs on, "
    "and any value it overrides of those discover derives. Two engines may share a host or "
    "node, each with its own ports.",
    {
        "node": string_field(
            "On SSH hosts, the name of the engine's host in spec.ssh.hosts; on Kubernetes, the "
            "node its pod runs on",
            253,
            pattern=DNS_SUBDOMAIN,
        ),
        "fabricInterface": string_field(
            "The network interface that carries this engine's KV transfers, in place of "
            "engines.fabricInterface and the one discover derives",
            15,
            pattern=FABRIC_INTERFACE,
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


_TOLERATION = object_field(
    "One toleration, as a Kubernetes pod spec writes it",
    {
        "key": string_field(
            "The taint key it matches. Without it, operator Exists matches every taint",
            317,
            pattern=_TAINT_KEY,
        ),
        "operator": string_field(
            "Equal matches the taint's key and value, Exists its key alone. Default Equal",
            8,
            enum=["Equal", "Exists"],
        ),
        "value": string_field("The taint value Equal matches", 63, pattern=_TAINT_VALUE),
        "effect": string_field(
            "The taint effect it matches. Without it, every effect",
            16,
            enum=["NoSchedule", "PreferNoSchedule", "NoExecute"],
        ),
        "tolerationSeconds": integer_field(
            "With effect NoExecute, how long a pod stays on its node once the taint appears. "
            "Without it, the pod stays",
            0,
            WEEK_SECONDS,
        ),
    },
    rules=[
        cel_rule(
            "has(self.key) || (has(self.operator) && self.operator == 'Exists')",
            "a toleration without a key needs operator Exists",
        ),
        cel_rule(
            "!has(self.operator) || self.operator != 'Exists' || !has(self.value) "
            "|| self.value == ''",
            "operator Exists matches no value, so leave value out",
        ),
        cel_rule(
            "!has(self.tolerationSeconds) || (has(self.effect) && self.effect == 'NoExecute')",
            "tolerationSeconds needs effect NoExecute",
        ),
    ],
)


ENGINES = object_field(
    "The engines: their image, model, nodes, ports, fabric and launch inputs",
    {
        "image": string_field(
            "The engine image: on SSH hosts its image ID, sha256:<hex>, or a registry digest, "
            "and required there; on Kubernetes a registry digest, <repository>@sha256:<hex>, by "
            "default the image in the spec.release manifest for the engines' backend, else the "
            "narwhal chart's",
            512,
            pattern=ENGINE_IMAGE,
        ),
        "model": object_field(
            "The checkpoint the engines serve",
            {
                "name": string_field("The served model name", 256, min_length=1, pattern=PRINTABLE),
                "treeSha256": string_field(
                    "The checkpoint's model_tree_sha256, required on SSH hosts and with fetch. "
                    "Without it on Kubernetes, the first discover that passes pins the tree on "
                    "every engine node, reports it in status.model.treeSha256, and every later "
                    "discover of the fleet refuses another tree",
                    64,
                    pattern=SHA256,
                ),
                "file": string_field(
                    "For an engine that serves one model file, its path below spec.ssh.modelDir "
                    "on SSH hosts, or in the model volume on Kubernetes",
                    1024,
                    pattern=r"^[^/\x00-\x1f\x7f-\x9f]+(/[^/\x00-\x1f\x7f-\x9f]+)*$",
                    rules=[
                        cel_rule("!" + cel_match(DOT_SEGMENT), "must not hold a . or .. segment")
                    ],
                ),
                "fileSha256": string_field("The model file's SHA-256", 64, pattern=SHA256),
                "fetch": _FETCH,
            },
            required=["name"],
            rules=[
                cel_rule(
                    "has(self.file) == has(self.fileSha256)", "set file and fileSha256 together"
                ),
                cel_rule(
                    "!has(self.fetch) || has(self.treeSha256)",
                    "set treeSha256 with fetch: the model stage checks the fetched tree against it",
                ),
            ],
        ),
        "modelVolume": _MODEL_VOLUME,
        "resources": object_field(
            "The device plugins' extended resources, and the engine pods' RuntimeClass",
            {
                "gpu": string_field(
                    "The GPU device plugin's extended resource name, <domain>/<name>. Without "
                    "it, access uses the one <domain>/gpu resource the engine nodes offer",
                    316,
                    pattern=RESOURCE,
                    rules=[UNRESERVED],
                ),
                "rdma": string_field(
                    "The extended resource name of the remote direct memory access (RDMA) "
                    "device plugin, which ucx_rdma engines need. On each engine node it exposes "
                    "only the host channel adapter (HCA) in the engine's "
                    "NARWHAL_TRANSFER_NET_DEVICES, shared by the engine pods and the fabric Jobs",
                    316,
                    pattern=RESOURCE,
                    rules=[UNRESERVED],
                ),
                "runtimeClassName": string_field(
                    "The RuntimeClass of nodes whose default container runtime exposes no GPUs",
                    253,
                    pattern=DNS_SUBDOMAIN,
                ),
            },
            default={},
            rules=[
                cel_rule(
                    "!has(self.rdma) || !has(self.gpu) || self.gpu != self.rdma",
                    "gpu and rdma must name two resources",
                )
            ],
        ),
        "fabricInterface": string_field(
            "The network interface that carries every engine's KV transfers, unless its entry "
            "of nodes sets its own. Without either, discover derives each engine's: the chosen "
            "HCA's interface for ucx_rdma, else the default route's",
            15,
            pattern=FABRIC_INTERFACE,
        ),
        "rdma": _rdma(
            "The RDMA port settings of every ucx_rdma engine, unless its entry of nodes sets its "
            "own. Without either, discover derives each engine's from its HCA port"
        ),
        "ports": _ports(
            "The ports every engine serves on, unless its entry of nodes sets its own. "
            + _PORT_DEFAULTS
        ),
        "nodes": array_field(
            "The engines, one entry each, in place of the engines discover derives from the "
            "hosts or nodes. Without it, every host in ssh.hosts, or on Kubernetes the nodes "
            "nodeCount and nodeSelector choose, runs the fewest engines each that give the fleet "
            "two, and on Kubernetes keep two through the loss of any one node where their GPUs "
            "allow, each engine with an equal share of the GPUs. With gpusPerEngine on "
            "Kubernetes, each node runs as many engines as its GPUs allow",
            _NODE,
            MAX_ENGINES,
            min_items=2,
        ),
        "gpusPerEngine": integer_field(
            "Number of GPUs each engine uses, which sets each engine pod's GPU request on "
            "Kubernetes. Without it, each engine takes an equal share of its host's or node's "
            "GPUs. On Kubernetes without nodes, it must divide each node's GPUs, and each node "
            "runs as many engines as its GPUs allow. On SSH hosts it needs nodes, and each host "
            "needs that many GPUs for each engine nodes places there",
            1,
            MAX_GPUS_PER_ENGINE,
        ),
        "nodeCount": integer_field(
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
                cel_rule(
                    "self.all(k, k.size() <= 317)",
                    "a label key holds at most 317 characters",
                )
            ],
        },
        "tolerations": array_field(
            "The tolerations of the engine pods and of the gate Jobs that run on an engine "
            "node, so the engines run on nodes with these taints",
            _TOLERATION,
            MAX_TOLERATIONS,
        ),
        "apiKeySecret": object_field(
            "The Secret with the engines' API key. The key check refuses a key under 32 "
            "random bytes before any engine starts. Name a new Secret to rotate the key. "
            f"Without it, the controller generates the Secret `{ENGINE_KEY_SECRET['name']}`, "
            f"which the fleet owns, and stores the key under `{ENGINE_KEY_SECRET['key']}`",
            {
                "name": string_field("The Secret's name", 253, pattern=DNS_SUBDOMAIN),
                "key": string_field("The key in the Secret", 253, pattern=r"^[-._A-Za-z0-9]+$"),
            },
            required=["name", "key"],
        ),
        "launch": _LAUNCH,
    },
    required=["model"],
    rules=[
        cel_rule(
            "!has(self.nodes) || !(has(self.nodeCount) || has(self.nodeSelector))",
            "nodes places every engine itself; leave out nodeCount and nodeSelector",
        )
    ],
)
