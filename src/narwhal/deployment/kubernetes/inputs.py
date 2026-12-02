"""The inputs a Kubernetes deploy reads and the checks they must pass."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from narwhal import provenance

from ...runtime.control_token import ROUTER_TOKEN_ENV
from .. import model_fetch
from ..capacity import fabric, fabric_budget
from ..launch_engine.backend import (
    engine_backend,
)
from ..launch_engine.kubernetes import (
    API_KEY_SECRET_ENV,
    RUN_AS_GROUP_ENV,
    RUN_AS_USER_ENV,
    SERVICE_ACCOUNT_ENV,
    SIDECAR_IMAGE_ENV,
    SIDECAR_USER_ENV,
    api_key_secret,
    run_as,
    sidecar_user,
)
from ..launch_engine.plan import API_KEY_ENV
from ..pipeline.graph import INPUT as INPUT_FACT
from ..pipeline.runner.contract import Input
from ..provision import discovery
from ..spec import fleet_env, router_settings
from ..spec.fleet_env import VolumePolicy, check_model_volume, variable_fact
from ..spec.fleet_resource import identity as fleet_resource
from ..spec.fleet_resource.identity import (
    CONTROL_TOKEN_SECRET_ENV,
    FABRIC_IMAGE_ENV,
    FLEET_UID_ENV,
    HAPROXY_ENV,
    HAPROXY_IMAGE_ENV,
    MODEL_TOKEN_SECRET_ENV,
    NODE_COUNT_ENV,
    NODE_SELECTOR_ENV,
    ROUTERS_ENV,
    TOLERATIONS_ENV,
)
from ..spec.fleet_resource.identity import MAX_ENGINES as MAX_NODE_COUNT
from ..spec.inputs import InputError, node_number, settings
from . import objects as kubernetes_objects
from .cluster import (
    CONTEXT,
    KUBECTL,
    NAMESPACE,
)
from .graph import KUBERNETES_GRAPH

FLEET_UID = FLEET_UID_ENV
GPU_RESOURCE = "NARWHAL_KUBERNETES_GPU_RESOURCE"
RUNTIME_CLASS = "NARWHAL_KUBERNETES_RUNTIME_CLASS"
SIDECAR_USER = SIDECAR_USER_ENV
RUN_AS_USER = RUN_AS_USER_ENV
RUN_AS_GROUP = RUN_AS_GROUP_ENV
STATE_CLAIM = fleet_resource.STATE_CLAIM_ENV
RDMA_RESOURCE = "NARWHAL_KUBERNETES_RDMA_RESOURCE"
MODEL_VOLUME = "NARWHAL_KUBERNETES_MODEL_VOLUME"
ENGINE_ACCOUNT = SERVICE_ACCOUNT_ENV
WORKSTATION_INPUTS = (CONTEXT, KUBECTL)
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
NODE_NAME = re.compile(r"NARWHAL_NODE_([1-9][0-9]*)_KUBERNETES_NODE")
FILE_KEY = re.compile(r"[-._A-Za-z0-9]{1,253}")
STATE = "/narwhal-state"
MODEL = "/model"
# HAProxy forwards only the serving routes, so a router's own address stands for the router.
ROUTER_URL = f"http://{kubernetes_objects.ROUTER_PODS[0]}.{kubernetes_objects.ROUTER_SERVICE}:{kubernetes_objects.ROUTER_PORT}"
_FABRIC_TEST = re.compile(r"NARWHAL_(FABRIC_TEST_PORT|(NODE_[1-9][0-9]*_)?RDMA_.*)")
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
DNS_NAME = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*")
DNS_LABEL = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?")
DIGEST = re.compile(r"[^\s@]+@sha256:[0-9a-f]{64}")
UID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TRANSPORT = "TRANSFER_TRANSPORT"


def engine_nodes(env: Mapping[str, str]) -> dict[str, str]:
    """Each engine role and the Kubernetes node its pod runs on, in role order."""
    found = {
        f"engine-{match[1]}": value
        for name, value in env.items()
        if (match := NODE_NAME.fullmatch(name))
    }
    return dict(sorted(found.items(), key=lambda item: node_number(item[0])))


def target_env(env: Mapping[str, str]) -> dict[str, str]:
    """Return the environment as the cluster's containers see it."""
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
    """Return the Secret and key that hold the routers' control token."""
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
    """Return the Secret and key of the model fetch's token, or None for a source without one."""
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


def engine_backend_name(env: Mapping[str, str]) -> str:
    """Return the engines' backend: the launch entry NARWHAL_ENGINE_BACKEND, else the default."""
    return env.get("NARWHAL_ENGINE_BACKEND") or engine_backend().name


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
    """Return the fleet's `spec.engines.tolerations`, which the API server checked."""
    try:
        value = json.loads(env.get(TOLERATIONS_ENV) or "[]")
    except ValueError:
        value = None
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ValueError(f"{TOLERATIONS_ENV} must hold a JSON list of tolerations")
    return value


def offered_gpu(nodes: Sequence[Mapping[str, Any]]) -> tuple[str, str]:
    """Return the one `<domain>/gpu` extended resource the `nodes` offer, and a problem if several.

    With none offered, the resource is empty and the node checks name what is missing.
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
_ENGINE_PORTS = (
    ("ENGINE_PORT", "engine port"),
    ("ATTEST_PORT", "attestation port"),
    ("KV_SIDE_CHANNEL_PORT", "side channel port"),
)


def _overlaps(first: range, second: range) -> bool:
    return first.start < second.stop and second.start < first.stop


def port_problems(
    env: Mapping[str, str], nodes: Mapping[str, str], *, named: bool = True
) -> list[str]:
    """Return what keeps the engines' pods from binding their ports.

    `named` says whether the fleet places its engines with spec.engines.nodes.
    """
    problems: list[str] = []
    remedy = (
        "give each engine on one node its own ports in engines.nodes[].ports"
        if named
        else "leave engines.ports out of the fleet, and each engine takes its own ports"
    )
    taken: dict[str, list[tuple[str, str, range]]] = {}
    test = env.get(fabric_budget.TEST_PORT, "")
    for role, node in nodes.items():
        n = node_number(role)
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
                    f"{role}: its {what} holds {fabric_budget.TEST_PORT} {test}, which the "
                    f"fabric Jobs on node {node} listen on"
                )
            for other, other_what, other_span in taken.get(node, []):
                if _overlaps(span, other_span):
                    problems.append(
                        f"{role} and {other} run on node {node}, and {role}'s {what} overlaps "
                        f"{other}'s {other_what}; {remedy}"
                    )
        taken.setdefault(node, []).extend((role, what, span) for what, span in spans)
    return problems


def transport_problems(env: Mapping[str, str], nodes: Mapping[str, str]) -> list[str]:
    """Return what keeps the engines' KV transport from serving on Kubernetes."""
    problems: list[str] = []
    named = {role: discovery.value(env, node_number(role), TRANSPORT) for role in nodes}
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
    if [node_number(role) for role in nodes] != list(range(1, len(nodes) + 1)):
        problems.append("number the engines' NARWHAL_NODE_<n>_KUBERNETES_NODE from 1, with no gap")
    for role, node in nodes.items() or {"engine-1": ""}.items():
        n = node_number(role)
        if node and not DNS_NAME.fullmatch(node):
            problems.append(f"NARWHAL_NODE_{n}_KUBERNETES_NODE must name a Kubernetes node")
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
        problems.append(fleet_env.fleet_terms(str(error)))
    if (
        fetched is not None
        and len(
            {
                discovery.value(env, node_number(r), "MODEL_TREE_SHA256")
                for r in nodes or {"engine-1": ""}
            }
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
        facts["model"]["NARWHAL_MODEL_TREE_SHA256"] = env.get("NARWHAL_MODEL_TREE_SHA256", "")
    sources = {"revision": "the installed package"}
    return {
        name: Input.value(values, sources.get(name, "the fleet")) for name, values in facts.items()
    }
