"""`narwhal deploy convert-env`: turn an `.env` into a fleet file and a secrets file.

On SSH hosts every variable becomes its own field verbatim, so `fleet_spec.ssh_env` gives the
`.env`'s variables back and a migrated fleet reruns no stage: a per-engine value equal to the
shared one stays the engine's own. `convert` checks that round trip and names each variable it
would change. On Kubernetes `kubernetes_cli.build` makes the fleet, as `narwhal deploy` did from
the environment, so the fleet in the cluster stays the same.

The fleet file holds no secret. The router control token, the engine API key and the SSH
passwords go to the secrets file only.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import fabric, fleet_resource, fleet_spec, kubernetes_cli, model_fetch
from .deploy import CALIBRATION, MARGIN, PROFILE, SLO, InputError
from .deploy_init import secrets_path
from .fleet_resource import API_VERSION, FETCH_FIELDS, KIND, LAUNCH_REFUSED, NAME, PORT_FIELDS
from .fleet_spec import PASSWORDS, SECRET_KEYS

# The secrets file init writes beside the fleet file the docs have convert-env print to.
DEFAULT_SECRETS = secrets_path(Path("config/fleet.yaml")).as_posix()
_NODE = re.compile(r"NARWHAL_NODE_([1-9][0-9]*)_(.+)")
_ROLE_VARIABLES = (
    ("router", "NARWHAL_ROUTER_SSH"),
    ("standby-router", "NARWHAL_STANDBY_ROUTER_SSH"),
    ("load-balancer", "NARWHAL_LOAD_BALANCER_SSH"),
)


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
    """The SSH fleet an `.env` describes, field for variable."""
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
    # Hosts by destination, named as discovery names them: node-<n> after the first engine on
    # the host, else after its role.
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
    # The witness runs on the load balancer's host unless the inventory names its own, and
    # listens at the address of its host, which the fleet derives.
    witness = host("witness", "NARWHAL_WITNESS_SSH")
    take("NARWHAL_WITNESS_URL")
    ssh["hosts"] = [
        {"name": name, "destination": destination} for destination, name in hosts.items()
    ]
    for key, name in (("knownHosts", "NARWHAL_SSH_KNOWN_HOSTS"), ("jump", "NARWHAL_SSH_JUMP")):
        _put(ssh, key, take(name))
    if (lease := take("NARWHAL_LEASE_PATH")) is not None:
        ssh["lease"] = {"path": lease}
    if witness is not None:
        ssh.setdefault("lease", {})["witnessHost"] = witness
    package: dict[str, Any] = {}
    for key, name in (
        ("wheel", "NARWHAL_WHEEL"),
        ("wheelSha256", "NARWHAL_WHEEL_SHA256"),
        ("requirements", "NARWHAL_REQUIREMENTS"),
        ("requirementsSha256", "NARWHAL_REQUIREMENTS_SHA256"),
    ):
        _put(package, key, take(name))
    _put(ssh, "package", package)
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
        # The token's variable may sit in the .env too; the token moves to the secrets file.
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
    if (image := take("NARWHAL_HAPROXY_IMAGE")) is not None:
        spec["images"] = {"haproxy": image}
    spec["engines"] = engines
    spec.update(_shared(env, take, problems))
    spec["ssh"] = ssh

    launch = []
    for name, value in sorted(env.items()):
        if name in used or not fleet_spec.is_input(name):
            continue
        found = fleet_spec.row_of(name)
        row = found[0] if found else None
        node = _NODE.fullmatch(name)
        if node and node[2] in fleet_spec.SHARED_ONLY:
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
    """The fields both targets read: SLO, margin, profiling, calibration, fabric, timeouts."""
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
        fabric.WORKLOAD,
        ("promptTokens", "handoffsPerS", "burst", "transferBudgetS", "headroom"),
        strict=True,
    ):
        if (value := take(name)) is not None:
            workload[key] = _number(value, name, problems) if kind is int else value
    block: dict[str, Any] = {}
    _put(block, "workload", workload)
    if (value := take(fabric.TEST_PORT)) is not None:
        block["testPort"] = _number(value, fabric.TEST_PORT, problems)
    _put(spec, "fabric", block)
    timeouts: dict[str, Any] = {}
    if (value := take(fleet_resource.TIMEOUT_ENV)) is not None:
        timeouts["defaultSeconds"] = _number(value, fleet_resource.TIMEOUT_ENV, problems)
    stages = {}
    for stage in fleet_resource.TIMEOUT_STAGES:
        name = fleet_resource.stage_timeout_env(stage)
        if (value := take(name)) is not None:
            stages[stage] = _number(value, name, problems)
    _put(timeouts, "stages", stages)
    _put(spec, "timeouts", timeouts)
    return spec


def _kubernetes(env: Mapping[str, str]) -> Converted:
    """The fleet `narwhal deploy --target kubernetes` built from the environment."""
    built = kubernetes_cli.build(env)
    fleet = built.fleet
    fleet["spec"].pop("stopped", None)
    notes = [f"{name} left out: the controller does not read it" for name in built.dropped]
    return Converted(fleet, {}, notes)


def _inputs(env: Mapping[str, str]) -> dict[str, str]:
    """The variables of `env` that `ssh_env` should give back: every SSH deployment input."""
    found = {}
    for name, value in env.items():
        if not fleet_spec.is_input(name):
            continue
        row = fleet_spec.row_of(name)
        if row is not None and (row[0].field.startswith("none: ") or row[0].target == "kubernetes"):
            continue
        found[name] = value
    return found


def convert(
    env: Mapping[str, str], *, target: str = "ssh", secrets_file: str | None = None
) -> Converted:
    """The fleet and secrets `env`, an `.env`'s variables, describes for `target`. Raises
    `InputError` naming each variable no field can hold."""
    if target == "kubernetes":
        return _kubernetes(env)
    converted = _ssh(env)
    if secrets_file:
        converted.fleet["spec"]["ssh"]["secretsFile"] = secrets_file
    problems = fleet_spec.check_document(converted.fleet, target="ssh")
    if problems:
        raise InputError([fleet_spec.terms(problem) for problem in problems])
    # Only deployment inputs are compared, so no secret reaches a note.
    given = _inputs(fleet_spec.ssh_env(converted.fleet, converted.secrets))
    before = _inputs(env)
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
    """`document` as YAML, in the order its fields were written."""
    return yaml.safe_dump(dict(document), sort_keys=False, default_flow_style=False, width=100)
