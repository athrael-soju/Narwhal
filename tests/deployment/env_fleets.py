"""Fleet files from `.env`-style variables, for the tests."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import yaml

from narwhal.deployment import model_fetch
from narwhal.deployment.capacity import fabric_budget
from narwhal.deployment.kubernetes import inputs
from narwhal.deployment.kubernetes import inputs as k8s_inputs
from narwhal.deployment.kubernetes.cli import Built, _derived_problems
from narwhal.deployment.kubernetes.target import deployment as target
from narwhal.deployment.launch_engine.kubernetes import (
    API_KEY_SECRET_ENV,
    SIDECAR_IMAGE_ENV,
    api_key_secret,
)
from narwhal.deployment.launch_engine.plan import API_KEY_ENV
from narwhal.deployment.provision import discovery
from narwhal.deployment.spec import fleet_env, fleet_spec
from narwhal.deployment.spec.fleet_env import stage_timeout_env
from narwhal.deployment.spec.fleet_resource import engines as fleet_resource_engines
from narwhal.deployment.spec.fleet_resource import identity as fleet_resource
from narwhal.deployment.spec.fleet_resource.engines import PORT_FIELDS
from narwhal.deployment.spec.fleet_resource.identity import (
    API_VERSION,
    CONTROL_TOKEN_SECRET_ENV,
    FABRIC_IMAGE_ENV,
    FETCH_FIELDS,
    HAPROXY_ENV,
    HAPROXY_IMAGE_ENV,
    KIND,
    LAUNCH_REFUSED,
    MODEL_MOUNT,
    NAME,
    ROUTERS_ENV,
    STAGES,
    TIMEOUT_ENV,
)
from narwhal.deployment.spec.fleet_spec import PASSWORDS, SECRET_KEYS
from narwhal.deployment.spec.inputs import (
    CALIBRATION,
    MARGIN,
    PROFILE,
    SLO,
    InputError,
    node_number,
)
from narwhal.runtime.control_token import ROUTER_TOKEN_ENV

DEFAULT_SECRETS = "config/fleet-secrets.yaml"
_NODE = re.compile(r"NARWHAL_NODE_([1-9][0-9]*)_(.+)")
_ROLE_VARIABLES = (
    ("router", "NARWHAL_ROUTER_SSH"),
    ("standby-router", "NARWHAL_STANDBY_ROUTER_SSH"),
    ("load-balancer", "NARWHAL_LOAD_BALANCER_SSH"),
)


SHARED_ONLY = (
    "ENGINE_IMAGE",
    "ENGINE_MODEL_NAME",
    "MODEL_TREE_SHA256",
    "MODEL_PATH",
    "MODEL_SHA256",
)


def is_input(name: str) -> bool:
    return name.startswith("NARWHAL_") and not fleet_spec.WORKSTATION_NAME.fullmatch(name)


@dataclass
class Converted:
    """The fleet document and secrets an `.env` gives, and what the conversion left out."""

    fleet: dict[str, Any]
    secrets: dict[str, Any]
    notes: list[str] = field(default_factory=list)


def _number(value: str, name: str, problems: list[str]) -> int | None:
    if not re.fullmatch(r"[0-9]{1,9}", value):
        problems.append(f"{name} must be a whole number, not {value!r}")
        return None
    return int(value)


def _numbers(value: str, name: str, problems: list[str]) -> list[int] | None:
    items = value.split(",")
    if not all(re.fullmatch(r"[0-9]{1,9}", item) for item in items):
        problems.append(f"{name} must be whole numbers separated by commas, not {value!r}")
        return None
    return [int(item) for item in items]


def _ports(env: Mapping[str, str], prefix: str, problems: list[str]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for key, name in PORT_FIELDS:
        if (value := env.get(prefix + name)) is None:
            continue
        found[key] = value if key == "ucxTcpPortRange" else _number(value, prefix + name, problems)
    return found


def _rdma(env: Mapping[str, str], prefix: str, problems: list[str]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    if (gid := env.get(prefix + "RDMA_GID_INDEX")) is not None:
        found["gidIndex"] = _number(gid, prefix + "RDMA_GID_INDEX", problems)
    if (mode := env.get(prefix + "RDMA_ROCE_MODE")) is not None:
        found["roceMode"] = mode
    return found


def _put(block: dict[str, Any], key: str, value: Any) -> None:
    if value not in (None, {}, []):
        block[key] = value


def _ssh(env: Mapping[str, str]) -> Converted:
    problems: list[str] = []
    notes: list[str] = []
    used: set[str] = set()

    def take(name: str) -> str | None:
        if name in env:
            used.add(name)
            return env[name]
        return None

    numbers = sorted(
        int(match[1]) for name in env if (match := re.fullmatch(r"NARWHAL_NODE_([0-9]+)_SSH", name))
    )
    if numbers != list(range(1, len(numbers) + 1)):
        problems.append(
            "number the engines' NARWHAL_NODE_<n>_SSH from 1 with no gap: engine <n> becomes "
            "spec.engines.nodes[<n-1>]"
        )
    hosts: dict[str, str] = {}
    secrets: dict[str, Any] = {}

    def host(role: str, variable: str) -> str | None:
        destination = take(variable)
        if not destination:
            return None
        if destination not in hosts:
            hosts[destination] = role.replace("engine-", "node-")
        name = hosts[destination]
        if (password := take(variable + "_PASSWORD")) is not None:
            known = secrets.setdefault(PASSWORDS, {})
            if known.get(name, password) != password:
                problems.append(f"{variable}_PASSWORD differs from another password of {name}")
            known[name] = password
        return name

    nodes: list[dict[str, Any]] = []
    for n in numbers:
        entry: dict[str, Any] = {"node": host(f"engine-{n}", f"NARWHAL_NODE_{n}_SSH")}
        prefix = f"NARWHAL_NODE_{n}_"
        if (interface := take(prefix + "FABRIC_INTERFACE")) is not None:
            entry["fabricInterface"] = interface
        _put(entry, "rdma", _rdma(env, prefix, problems))
        _put(entry, "ports", _ports(env, prefix, problems))
        nodes.append(entry)
    ssh: dict[str, Any] = {}
    for key, role, variable, url in (
        ("router", "router", "NARWHAL_ROUTER_SSH", "NARWHAL_ROUTER_URL"),
        ("standby", "standby-router", "NARWHAL_STANDBY_ROUTER_SSH", "NARWHAL_STANDBY_ROUTER_URL"),
        ("loadBalancer", "load-balancer", "NARWHAL_LOAD_BALANCER_SSH", "NARWHAL_LOAD_BALANCER_URL"),
    ):
        block: dict[str, Any] = {}
        _put(block, "host", host(role, variable))
        _put(block, "url", take(url))
        _put(ssh, key, block)
    witness = host("witness", "NARWHAL_WITNESS_SSH")
    take("NARWHAL_WITNESS_URL")
    ssh["hosts"] = [
        {"name": name, "destination": destination} for destination, name in hosts.items()
    ]
    for key, name in (("knownHosts", "NARWHAL_SSH_KNOWN_HOSTS"), ("jump", "NARWHAL_SSH_JUMP")):
        _put(ssh, key, take(name))
    if witness is not None:
        ssh.setdefault("lease", {})["witnessHost"] = witness
    for key, name in (("modelDir", "NARWHAL_MODEL_DIR"), ("runDir", "NARWHAL_RUN_DIR")):
        _put(ssh, key, take(name))
    engines_own = []
    for n in numbers:
        prefix = f"NARWHAL_NODE_{n}_"
        entry = {"engine": n}
        for key, name in (
            ("modelDir", "MODEL_DIR"),
            ("runDir", "RUN_DIR"),
            ("address", "IP"),
            ("url", "URL"),
            ("attestationUrl", "ATTESTATION_URL"),
        ):
            _put(entry, key, take(prefix + name))
        if len(entry) > 1:
            engines_own.append(entry)
    _put(ssh, "engines", engines_own)
    monitoring: dict[str, Any] = {}
    for key, name in (
        ("fleetName", "NARWHAL_FLEET_NAME"),
        ("alertmanagerUrl", "NARWHAL_ALERTMANAGER_URL"),
        ("grafanaBindAddress", "NARWHAL_GRAFANA_BIND_ADDRESS"),
        ("prometheusListenAddress", "NARWHAL_PROMETHEUS_LISTEN_ADDRESS"),
        ("targetsUrl", "NARWHAL_TARGETS_URL"),
    ):
        _put(monitoring, key, take(name))
    _put(ssh, "monitoring", monitoring)
    ssh["secretsFile"] = DEFAULT_SECRETS
    for key, name in SECRET_KEYS.items():
        if (value := take(name)) is not None:
            secrets[key] = value

    engines: dict[str, Any] = {}
    _put(engines, "image", take("NARWHAL_ENGINE_IMAGE"))
    model: dict[str, Any] = {}
    _put(model, "name", take("NARWHAL_ENGINE_MODEL_NAME"))
    _put(model, "treeSha256", take("NARWHAL_MODEL_TREE_SHA256"))
    if (path := take("NARWHAL_MODEL_PATH")) is not None:
        directory = ssh.get("modelDir", "").rstrip("/")
        if directory and path.startswith(directory + "/"):
            model["file"] = path[len(directory) + 1 :]
        else:
            problems.append("NARWHAL_MODEL_PATH must lie in NARWHAL_MODEL_DIR")
    _put(model, "fileSha256", take("NARWHAL_MODEL_SHA256"))
    fetch: dict[str, Any] = {}
    for name, key in FETCH_FIELDS.items():
        _put(fetch, key, take(name))
    _put(model, "fetch", fetch)
    _put(ssh, "modelCache", take(model_fetch.CACHE_ENV))
    if (token_env := take(model_fetch.TOKEN_ENV)) is not None:
        if token_env in env and not token_env.startswith("NARWHAL_"):
            secrets[fleet_spec.MODEL_TOKEN] = env[token_env]
            notes.append(f"{token_env} moved to {fleet_spec.MODEL_TOKEN} in the secrets file")
        else:
            notes.append(
                f"{model_fetch.TOKEN_ENV} names {token_env}, which the .env does not hold; put "
                f"the token in {fleet_spec.MODEL_TOKEN} in the secrets file"
            )
    _put(engines, "model", model)
    if (interface := take("NARWHAL_FABRIC_INTERFACE")) is not None:
        engines["fabricInterface"] = interface
    _put(engines, "rdma", _rdma(env, "NARWHAL_", problems))
    _put(engines, "ports", _ports(env, "NARWHAL_", problems))
    _put(engines, "nodes", nodes)
    used |= {
        f"NARWHAL_{name}"
        for name in ("RDMA_GID_INDEX", "RDMA_ROCE_MODE", *(n for _, n in PORT_FIELDS))
    }
    used |= {
        f"NARWHAL_NODE_{n}_{name}"
        for n in numbers
        for name in ("RDMA_GID_INDEX", "RDMA_ROCE_MODE", *(item for _, item in PORT_FIELDS))
    }

    spec: dict[str, Any] = {}
    release: dict[str, Any] = {}
    _put(release, "version", take("NARWHAL_RELEASE_VERSION"))
    _put(release, "manifestSha256", take("NARWHAL_RELEASE_MANIFEST_SHA256"))
    _put(spec, "release", release)
    if (image := take("NARWHAL_HAPROXY_IMAGE")) is not None:
        spec["images"] = {"haproxy": image}
    spec["engines"] = engines
    spec.update(_shared(env, take, problems))
    spec["ssh"] = ssh

    launch = []
    for name, value in sorted(env.items()):
        if name in used or not is_input(name):
            continue
        found = fleet_spec.row_of(name)
        row = found[0] if found else None
        node = _NODE.fullmatch(name)
        if node and node[2] in SHARED_ONLY:
            if value != env.get(f"NARWHAL_{node[2]}", value):
                problems.append(
                    f"{name}: every engine of a {KIND} serves one image and model; set "
                    f"{fleet_spec.replacement('NARWHAL_' + node[2])} for all of them"
                )
            continue
        if row is not None and row.field.startswith("none: "):
            notes.append(f"{name} left out: {row.field.removeprefix('none: ')}")
        elif row is not None and row.target == "kubernetes":
            notes.append(f"{name} left out: the SSH target does not read it")
        elif re.fullmatch(LAUNCH_REFUSED, name):
            problems.append(f"{name}: no field of a {KIND} holds it")
        else:
            launch.append({"name": name, "value": value})
    _put(engines, "launch", launch)
    if problems:
        raise InputError(list(dict.fromkeys(problems)))
    fleet = {"apiVersion": API_VERSION, "kind": KIND, "metadata": {"name": NAME}, "spec": spec}
    return Converted(fleet, secrets, notes)


def _shared(env: Mapping[str, str], take: Any, problems: list[str]) -> dict[str, Any]:
    """Return the fields both targets read, such as SLO, margin, profiling and fabric."""
    spec: dict[str, Any] = {}
    slo: dict[str, Any] = {}
    for key, name in zip(("ttftS", "tpotS", "routerOverheadS"), SLO, strict=True):
        _put(slo, key, take(name))
    _put(spec, "slo", slo)
    _put(spec, "firstTokenMarginS", take(MARGIN))
    profiling: dict[str, Any] = {}
    for key, name in zip(
        ("prefillLens", "decodeInputLens", "decodeConcurrency"), PROFILE[:3], strict=True
    ):
        if (value := take(name)) is not None:
            _put(profiling, key, _numbers(value, name, problems))
    if (value := take(PROFILE[3])) is not None:
        _put(profiling, "warmupRequests", _number(value, PROFILE[3], problems))
    _put(spec, "profiling", profiling)
    calibration: dict[str, Any] = {}
    if (value := take(CALIBRATION[0])) is not None:
        _put(calibration, "inputTokens", _numbers(value, CALIBRATION[0], problems))
    if (value := take(CALIBRATION[1])) is not None:
        _put(calibration, "samples", _number(value, CALIBRATION[1], problems))
    _put(calibration, "observationTimeoutS", take(CALIBRATION[2]))
    _put(spec, "calibration", calibration)
    workload: dict[str, Any] = {}
    for (_, name, kind), key in zip(
        fabric_budget.WORKLOAD,
        ("promptTokens", "handoffsPerS", "burst", "transferBudgetS", "headroom"),
        strict=True,
    ):
        if (value := take(name)) is not None:
            workload[key] = _number(value, name, problems) if kind is int else value
    block: dict[str, Any] = {}
    _put(block, "workload", workload)
    if (value := take(fabric_budget.TEST_PORT)) is not None:
        block["testPort"] = _number(value, fabric_budget.TEST_PORT, problems)
    _put(spec, "fabric", block)
    timeouts: dict[str, Any] = {}
    if (value := take(fleet_resource.TIMEOUT_ENV)) is not None:
        timeouts["defaultSeconds"] = _number(value, fleet_resource.TIMEOUT_ENV, problems)
    stages = {}
    for stage in fleet_resource.TIMEOUT_STAGES:
        name = fleet_env.stage_timeout_env(stage)
        if (value := take(name)) is not None:
            stages[stage] = _number(value, name, problems)
    _put(timeouts, "stages", stages)
    _put(spec, "timeouts", timeouts)
    return spec


def _kubernetes(env: Mapping[str, str]) -> Converted:
    built = build(env)
    fleet = built.fleet
    fleet["spec"].pop("stopped", None)
    notes = [f"{name} left out: the controller does not read it" for name in built.dropped]
    return Converted(fleet, {}, notes)


def _inputs(env: Mapping[str, str]) -> dict[str, str]:
    """Return the variables of `env` that `ssh_env` should give back: every SSH deployment input."""
    found = {}
    for name, value in env.items():
        if not is_input(name):
            continue
        row = fleet_spec.row_of(name)
        if row is not None and (row[0].field.startswith("none: ") or row[0].target == "kubernetes"):
            continue
        found[name] = value
    return found


def convert(
    env: Mapping[str, str], *, target: str = "ssh", secrets_file: str | None = None
) -> Converted:
    """Return the fleet and secrets that `env`, an `.env`'s variables, describes for `target`."""
    if target == "kubernetes":
        return _kubernetes(env)
    converted = _ssh(env)
    if secrets_file:
        converted.fleet["spec"]["ssh"]["secretsFile"] = secrets_file
    problems = fleet_spec.check_document(converted.fleet, target="ssh")
    if problems:
        raise InputError([fleet_spec.terms(problem) for problem in problems])
    given = _inputs(fleet_spec.ssh_env(converted.fleet, converted.secrets))
    before = _inputs(env)
    given.pop("NARWHAL_SSH_HOST_NAMES", None)
    for name in sorted(set(before) | set(given)):
        secret = name in SECRET_KEYS.values() or name.endswith("_PASSWORD")
        if before.get(name) == given.get(name) or secret:
            continue
        if name not in before:
            converted.notes.append(f"{name} takes its default, {given[name]}")
        elif name not in given:
            converted.notes.append(f"{name} is left out")
        else:
            converted.notes.append(f"{name} changes from {before[name]!r} to {given[name]!r}")
    return converted


def dump(document: Mapping[str, Any]) -> str:
    return yaml.safe_dump(dict(document), sort_keys=False, default_flow_style=False, width=100)


def _put(block: dict[str, Any], key: str, value: Any) -> None:
    if value not in (None, "", [], {}):
        block[key] = value


def _env_number(env: Mapping[str, str], name: str, problems: list[str]) -> int | None:
    value = env.get(name, "")
    if not value:
        return None
    if not re.fullmatch(r"[0-9]{1,9}", value):
        problems.append(f"{name} must be a whole number, not {value!r}")
        return None
    return int(value)


def _env_numbers(env: Mapping[str, str], name: str, problems: list[str]) -> list[int] | None:
    value = env.get(name, "")
    if not value:
        return None
    items = [item.strip() for item in value.split(",")]
    if not all(re.fullmatch(r"[0-9]{1,9}", item) for item in items):
        problems.append(f"{name} must be whole numbers separated by commas, not {value!r}")
        return None
    return [int(item) for item in items]


def _object(env: Mapping[str, str], name: str, problems: list[str]) -> dict | None:
    value = env.get(name, "")
    if not value:
        return None
    try:
        found = json.loads(value)
    except ValueError:
        found = None
    if not isinstance(found, dict):
        problems.append(f"{name} must hold one JSON object")
        return None
    return found


_FIELDS = (
    HAPROXY_IMAGE_ENV,
    FABRIC_IMAGE_ENV,
    "NARWHAL_ENGINE_IMAGE",
    "NARWHAL_ENGINE_MODEL_NAME",
    "NARWHAL_MODEL_TREE_SHA256",
    "NARWHAL_MODEL_PATH",
    "NARWHAL_MODEL_SHA256",
    *fleet_resource.FETCH_VARIABLES,
    fleet_resource.MODEL_TOKEN_SECRET_ENV,
    target.MODEL_VOLUME,
    inputs.GPU_RESOURCE,
    target.RDMA_RESOURCE,
    inputs.RUNTIME_CLASS,
    *(f"NARWHAL_{name}" for _, name in fleet_resource_engines.PORT_FIELDS),
    API_KEY_SECRET_ENV,
    CONTROL_TOKEN_SECRET_ENV,
    "NARWHAL_FABRIC_INTERFACE",
    "NARWHAL_RDMA_GID_INDEX",
    "NARWHAL_RDMA_ROCE_MODE",
    *SLO,
    MARGIN,
    *PROFILE,
    *CALIBRATION,
    *(name for _, name, _ in fabric_budget.WORKLOAD),
    fabric_budget.TEST_PORT,
    ROUTERS_ENV,
    HAPROXY_ENV,
    TIMEOUT_ENV,
)
_PER_ENGINE = re.compile(
    r"NARWHAL_NODE_[1-9][0-9]*_(KUBERNETES_NODE|FABRIC_INTERFACE|RDMA_GID_INDEX|RDMA_ROCE_MODE"
    r"|URL|ATTESTATION_URL|ENGINE_PORT|ATTEST_PORT|KV_SIDE_CHANNEL_PORT|UCX_TCP_PORT_RANGE)"
)
_WORKSTATION = (target.NAMESPACE, k8s_inputs.CONTEXT, k8s_inputs.KUBECTL, target.STATE_CLAIM)
_SHARED = re.compile(
    r"NARWHAL_NODE_[1-9][0-9]*_(ENGINE_IMAGE|ENGINE_MODEL_NAME|MODEL_TREE_SHA256|MODEL_PATH"
    r"|MODEL_SHA256)"
)


_FLEET_UID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def build(env: Mapping[str, str], *, until: str | None = None) -> Built:
    """Return the `NarwhalFleet` an `.env`'s deployment variables describe."""
    problems: list[str] = []
    for check in (api_key_secret, target.control_token_secret, target.model_token_secret):
        try:
            check(env)
        except ValueError as error:
            problems.append(str(error))
    if not k8s_inputs.DNS_LABEL.fullmatch(env.get(target.NAMESPACE, "")):
        problems.append(f"set {target.NAMESPACE} to the namespace the fleet runs in")
    if SIDECAR_IMAGE_ENV in env:
        problems.append(
            f"unset {SIDECAR_IMAGE_ENV}; the routers, gate Jobs and sidecars run the "
            "controller's own image, the narwhal chart's images.narwhal"
        )
    if until is not None and until not in STAGES:
        problems.append(f"--until {until}: the Kubernetes stage graph has no stage {until}")

    images: dict[str, Any] = {}
    for key, name in (
        ("haproxy", HAPROXY_IMAGE_ENV),
        ("host", FABRIC_IMAGE_ENV),
    ):
        _put(images, key, env.get(name))
    model: dict[str, Any] = {}
    _put(model, "name", env.get("NARWHAL_ENGINE_MODEL_NAME"))
    _put(model, "treeSha256", env.get("NARWHAL_MODEL_TREE_SHA256"))
    if path := env.get("NARWHAL_MODEL_PATH"):
        if path.startswith(MODEL_MOUNT + "/"):
            model["file"] = path[len(MODEL_MOUNT) + 1 :]
        else:
            problems.append(f"NARWHAL_MODEL_PATH must lie in the model volume, {MODEL_MOUNT}")
    _put(model, "fileSha256", env.get("NARWHAL_MODEL_SHA256"))
    fetch: dict[str, Any] = {}
    for name, key in fleet_resource.FETCH_FIELDS.items():
        _put(fetch, key, env.get(name))
    if reference := env.get(fleet_resource.MODEL_TOKEN_SECRET_ENV):
        secret, _, key = reference.partition("/")
        fetch["tokenSecret"] = {"name": secret, "key": key}
    _put(model, "fetch", fetch)
    engines: dict[str, Any] = {}
    _put(engines, "image", env.get("NARWHAL_ENGINE_IMAGE"))
    _put(engines, "model", model)
    _put(engines, "modelVolume", _object(env, target.MODEL_VOLUME, problems))
    resources: dict[str, Any] = {}
    _put(resources, "gpu", env.get(inputs.GPU_RESOURCE))
    _put(resources, "rdma", env.get(target.RDMA_RESOURCE))
    _put(resources, "runtimeClassName", env.get(inputs.RUNTIME_CLASS))
    _put(engines, "resources", resources)

    def port_fields(prefix: str) -> dict[str, Any]:
        found: dict[str, Any] = {}
        for key, name in fleet_resource_engines.PORT_FIELDS:
            if key == "ucxTcpPortRange":
                _put(found, key, env.get(prefix + name))
            else:
                _put(found, key, _env_number(env, prefix + name, problems))
        return found

    ports = port_fields("NARWHAL_")
    _put(engines, "ports", ports)
    if reference := env.get(API_KEY_SECRET_ENV):
        secret, _, key = reference.partition("/")
        engines["apiKeySecret"] = {"name": secret, "key": key}
    roles = target.engine_nodes(env)
    if [node_number(role) for role in roles] != list(range(1, len(roles) + 1)):
        problems.append("number the engines' NARWHAL_NODE_<n>_KUBERNETES_NODE from 1, with no gap")
    nodes = []
    for role, node in roles.items():
        n = node_number(role)
        entry: dict[str, Any] = {"node": node}
        _put(entry, "fabricInterface", discovery.value(env, n, "FABRIC_INTERFACE"))
        rdma: dict[str, Any] = {}
        gid = discovery.value(env, n, "RDMA_GID_INDEX")
        if gid:
            if re.fullmatch(r"[0-9]{1,3}", gid):
                rdma["gidIndex"] = int(gid)
            else:
                problems.append(f"{role}: the RDMA GID index must be a whole number")
        _put(rdma, "roceMode", discovery.value(env, n, "RDMA_ROCE_MODE"))
        _put(entry, "rdma", rdma)
        own = {k: v for k, v in port_fields(f"NARWHAL_NODE_{n}_").items() if ports.get(k) != v}
        _put(entry, "ports", own)
        nodes.append(entry)
    _put(engines, "nodes", nodes)

    spec: dict[str, Any] = {"images": images, "engines": engines}
    if reference := env.get(CONTROL_TOKEN_SECRET_ENV):
        secret, _, key = reference.partition("/")
        spec["controlTokenSecret"] = {"name": secret, "key": key}
    slo: dict[str, Any] = {}
    for key, name in zip(("ttftS", "tpotS", "routerOverheadS"), SLO, strict=True):
        _put(slo, key, env.get(name))
    _put(spec, "slo", slo)
    _put(spec, "firstTokenMarginS", env.get(MARGIN))
    profiling: dict[str, Any] = {}
    for key, name in zip(
        ("prefillLens", "decodeInputLens", "decodeConcurrency"), PROFILE[:3], strict=True
    ):
        _put(profiling, key, _env_numbers(env, name, problems))
    _put(profiling, "warmupRequests", _env_number(env, PROFILE[3], problems))
    _put(spec, "profiling", profiling)
    calibration: dict[str, Any] = {}
    _put(calibration, "inputTokens", _env_numbers(env, CALIBRATION[0], problems))
    _put(calibration, "samples", _env_number(env, CALIBRATION[1], problems))
    _put(calibration, "observationTimeoutS", env.get(CALIBRATION[2]))
    _put(spec, "calibration", calibration)
    workload: dict[str, Any] = {}
    for (_, name, kind), key in zip(
        fabric_budget.WORKLOAD,
        ("promptTokens", "handoffsPerS", "burst", "transferBudgetS", "headroom"),
        strict=True,
    ):
        _put(workload, key, _env_number(env, name, problems) if kind is int else env.get(name))
    fabric_block: dict[str, Any] = {}
    _put(fabric_block, "workload", workload)
    _put(fabric_block, "testPort", _env_number(env, fabric_budget.TEST_PORT, problems))
    _put(spec, "fabric", fabric_block)
    _put(spec, "routers", _object(env, ROUTERS_ENV, problems))
    _put(spec, "haproxy", _object(env, HAPROXY_ENV, problems))
    timeouts: dict[str, Any] = {}
    _put(timeouts, "defaultSeconds", _env_number(env, TIMEOUT_ENV, problems))
    stages = {
        stage: seconds
        for stage in STAGES
        if (seconds := _env_number(env, stage_timeout_env(stage), problems)) is not None
    }
    _put(timeouts, "stages", stages)
    _put(spec, "timeouts", timeouts)
    if until is not None:
        spec["until"] = until
    spec["stopped"] = False

    launch, dropped = [], []
    consumed = set(_FIELDS) | set(_WORKSTATION) | {stage_timeout_env(stage) for stage in STAGES}
    for name, value in sorted(env.items()):
        if name in k8s_inputs.SSH_ONLY:
            dropped.append(name)
            continue
        if name in consumed or _PER_ENGINE.fullmatch(name) or k8s_inputs.fact_of(name) is None:
            continue
        if name in (API_KEY_ENV, ROUTER_TOKEN_ENV):
            continue
        if _SHARED.fullmatch(name):
            shared = name.split("_", 3)[3]
            if value != env.get(f"NARWHAL_{shared}", value):
                problems.append(
                    f"{name}: a NarwhalFleet gives every engine the same NARWHAL_{shared}; "
                    "unset the per-engine value"
                )
            continue
        if re.fullmatch(LAUNCH_REFUSED, name):
            dropped.append(name)
            continue
        launch.append({"name": name, "value": value})
    if len(launch) > fleet_resource.MAX_LAUNCH:
        problems.append(
            f"engines.launch holds at most {fleet_resource.MAX_LAUNCH} variables, not {len(launch)}"
        )
    _put(engines, "launch", launch)
    fleet = {
        "apiVersion": API_VERSION,
        "kind": KIND,
        "metadata": {"name": NAME, "namespace": env.get(target.NAMESPACE, "")},
        "spec": spec,
    }
    if not problems:
        problems.extend(_derived_problems(fleet, env))
    if problems:
        raise InputError(list(dict.fromkeys(problems)))
    return Built(fleet, tuple(dropped))
