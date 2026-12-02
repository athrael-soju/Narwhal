"""The stage graph of `narwhal deploy --target kubernetes`.

`engine-check` follows `engine-start` because the kubelet starts the engine pod first.
"""

from __future__ import annotations

from dataclasses import replace

from ..pipeline import deploy_graph
from ..pipeline.deploy_graph import (
    CACHE_CAPTURE,
    EDGE,
    ENGINE,
    GROUP,
    MODEL_FETCH,
    TRANSFER_MEASUREMENT,
    WORKSTATION,
)
from ..pipeline.graph import INPUT, LIVE, PRODUCT, Fact, Relation, Rerun, Scope, Stage, StageGraph

PAGE = "deploy/Kubernetes.md"

SCOPES = (
    Scope(WORKSTATION, "run", "Once per run, for the whole fleet", single=True),
    Scope(ENGINE, "engine", "Once for each engine pod"),
    Scope(GROUP, "cache group", "Once for each cache-equivalence group"),
    Scope(EDGE, "edge", "Once for each directed edge between the engines' nodes"),
)

RELATIONS = (
    Relation("group", ENGINE, GROUP, "the engine's cache group"),
    Relation("group_edges", ENGINE, EDGE, "every edge leaving a node of the engine's group"),
)

_DEPLOY_STAGES = {stage.name: stage for stage in deploy_graph.STAGES}
_DEPLOY_FACTS = {fact.name: fact for fact in deploy_graph.FACTS}


def _section(title: str) -> tuple[str, str]:
    anchor = "".join(c for c in title.lower() if c.isalnum() or c in " -").replace(" ", "-")
    return title, f"{PAGE}#{anchor}"


def _own(
    name: str, scope: str, title: str, after: tuple[str, ...] = (), produces: tuple[str, ...] = ()
) -> Stage:
    section, page = _section(title)
    return Stage(name, scope, section, page, after, produces)


def _shared(
    name: str, scope: str, after: tuple[str, ...] = (), produces: tuple[str, ...] = ()
) -> Stage:
    return replace(
        _DEPLOY_STAGES[name], scope=scope, after=after, produces=produces, concurrent=False
    )


STAGES = (
    _own("access", WORKSTATION, "Checking cluster access"),
    replace(
        _own("model", WORKSTATION, "Fetching the checkpoint into the model volume", ("access",)),
        capability=MODEL_FETCH,
    ),
    _own(
        "discover",
        WORKSTATION,
        "Discovering the engine nodes",
        ("access", "model"),
        ("topology",),
    ),
    _own("engine-prepare", ENGINE, "Preparing the engine pods", ("discover",), ("launch",)),
    _own("install", WORKSTATION, "Applying the engines", ("engine-prepare",)),
    _own("engine-start", ENGINE, "Starting the engine pods", ("install",), ("engine_identity",)),
    _own("engine-check", ENGINE, "Checking the engine pods", ("engine-start",)),
    replace(
        _shared("cache-capture", ENGINE, ("engine-check",), ("cache_geometry",)),
        capability=CACHE_CAPTURE,
    ),
    replace(
        _shared("transfer-measure", ENGINE, ("engine-check",), ("handoff_geometry",)),
        capability=TRANSFER_MEASUREMENT,
    ),
    _shared("cache-groups", WORKSTATION, ("engine-check", "cache-capture", "transfer-measure")),
    _shared("fabric-budget", GROUP, ("cache-groups",)),
    _shared("fabric-edge", EDGE, ("fabric-budget",), ("link",)),
    _own(
        "attest-capture",
        ENGINE,
        "Reading the sidecar's attestation",
        ("fabric-edge",),
        ("binding", "engine_contract"),
    ),
    _own(
        "sidecar-start",
        ENGINE,
        "Checking the sidecar container",
        ("attest-capture",),
        ("sidecar_identity",),
    ),
    _shared("sidecar-verify", ENGINE, ("sidecar-start",)),
    _shared("finalize-fleet", WORKSTATION, ("sidecar-verify",)),
    _shared("profile", WORKSTATION, ("finalize-fleet",)),
    _shared("calibrate", WORKSTATION, ("profile",)),
    _shared("fleet-limits", WORKSTATION, ("calibrate",)),
    _shared("preflight", WORKSTATION, ("fleet-limits",)),
    _own(
        "router-start",
        WORKSTATION,
        "Starting the router pair",
        ("preflight",),
        ("router_identity",),
    ),
)

_NAMES = {stage.name for stage in STAGES}
_SERVING = ("preflight", "router-start")


def _reruns(*names: str) -> tuple[Rerun, ...]:
    return tuple(Rerun(name) for name in names)


def _shared_fact(name: str, scope: str | None = None) -> Fact:
    """Return a deployment fact whose rules name only this graph's stages."""
    fact = _DEPLOY_FACTS[name]
    return replace(
        fact,
        scope=scope or fact.scope,
        reruns=tuple(rerun for rerun in fact.reruns if rerun.stage in _NAMES),
    )


FACTS = (
    Fact(
        "cluster",
        INPUT,
        WORKSTATION,
        "Namespace or fleet, such as a fleet deleted and made again, the nodes it may run on, "
        "or a node of the inventory that left the cluster",
        "The fleet's namespace and uid, its `engines.nodeCount`, `engines.nodeSelector` and "
        "`engines.tolerations`, and the `access` attempt whose inventory `discover` found a node "
        "gone from",
        (Rerun("access", onward=True),),
        per_run=True,
    ),
    Fact(
        "discovery",
        INPUT,
        WORKSTATION,
        "Engine node, model volume, image, checkpoint, launch policy or transport",
        "The fleet's `images` other than `haproxy`, and its `engines` fields other than "
        "`apiKeySecret` and each node's `rdma`",
        (Rerun("discover", onward=True),),
    ),
    Fact(
        "model",
        INPUT,
        WORKSTATION,
        "Model source, revision or endpoint, or the checkpoint's digest",
        "The fleet's `engines.model.fetch` fields other than `tokenSecret`, and "
        "`engines.model.treeSha256`",
        (Rerun("model", onward=True),),
    ),
    Fact(
        "topology",
        PRODUCT,
        WORKSTATION,
        "Topology discover derived",
        "Each engine's node, GPU IDs, ports, fabric interface, transport, HCA port, GID index "
        "and RoCE mode, and the source of each derived value",
        (Rerun("engine-prepare", onward=True),),
    ),
    Fact(
        "revision",
        INPUT,
        WORKSTATION,
        "Narwhal release",
        "The SHA-256 of the installed package's Python files, which build every object",
        (Rerun("discover", onward=True),),
    ),
    # Rotate by pointing this at a new, immutable Secret; the key-check HMAC catches in-place edits.
    Fact(
        "credential",
        INPUT,
        WORKSTATION,
        "Engine API key Secret, or the key in it",
        "`engines.apiKeySecret`, and an HMAC of the key under the fleet's salt from a key-check "
        "Job, never the key itself",
        _reruns("engine-prepare", "router-start"),
    ),
    # A new Secret, or an edit in place the key-check HMAC catches, restarts the routers.
    Fact(
        "control_credential",
        INPUT,
        WORKSTATION,
        "Router control token Secret, or the token in it",
        "`controlTokenSecret`, and an HMAC of the token under the fleet's salt from a key-check "
        "Job, never the token itself",
        _reruns("router-start"),
    ),
    *(
        _shared_fact(name)
        for name in (
            "slo",
            "deadline_margin",
            "profiling",
            "calibration",
            "fabric_workload",
            "fabric_test",
        )
    ),
    Fact(
        "router",
        INPUT,
        WORKSTATION,
        "Router settings",
        "The fleet's `routers`, `haproxy` and `images.haproxy`",
        _reruns("router-start"),
    ),
    Fact(
        "launch",
        PRODUCT,
        ENGINE,
        "Prepared engine pod",
        "The SHA-256 of the launch directory's `launch.json` and `kubernetes.json`",
        (Rerun("install"), *_reruns("engine-start", "engine-check")),
    ),
    Fact(
        "engine_identity",
        LIVE,
        ENGINE,
        "Engine pod replaced or its engine container restarted",
        "The pod UID and node, and the engine container's ID, image ID and start",
        (
            *_reruns(
                "engine-check",
                "cache-capture",
                "transfer-measure",
                "attest-capture",
                "sidecar-start",
                "sidecar-verify",
                "finalize-fleet",
                "preflight",
            ),
            Rerun("router-start", note="to readmit the engine to a router pair that still runs"),
        ),
    ),
    _shared_fact("cache_geometry"),
    _shared_fact("handoff_geometry"),
    replace(
        _shared_fact("link"),
        change="Fabric route of a directed node edge",
        digest="The link fingerprint: roles, addresses, interfaces, both live routes, "
        "transport, tool version and test parameters",
    ),
    _shared_fact("binding"),
    _shared_fact("engine_contract"),
    Fact(
        "sidecar_identity",
        LIVE,
        ENGINE,
        "Attestation sidecar container restarted",
        "The sidecar container's ID, image ID and start",
        _reruns("sidecar-start", "sidecar-verify", "finalize-fleet"),
    ),
    Fact(
        "router_identity",
        LIVE,
        WORKSTATION,
        "Router pod replaced or restarted",
        "Each router pod's UID and its router container's ID and start",
        _reruns("router-start"),
    ),
)

KUBERNETES_GRAPH = StageGraph(SCOPES, RELATIONS, STAGES, FACTS)

LAST_STAGE = "router-start"
