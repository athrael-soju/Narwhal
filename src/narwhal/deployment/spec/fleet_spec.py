"""Reading of a fleet file and its secrets, and the stage environment of a fleet on SSH hosts."""

from __future__ import annotations

import json
import os
import posixpath
import re
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from ...runtime.control_token import ROUTER_TOKEN_ENV
from .. import model_fetch
from ..capacity import fabric_budget
from ..launch_engine.plan import API_KEY_ENV
from . import fleet_env, release_manifest, router_settings, topology
from .fleet_env import stage_timeout_env, structural_problems
from .fleet_resource import engines as fleet_resource_engines
from .fleet_resource import identity as fleet_resource
from .fleet_resource import patterns
from .fleet_resource import schema as fleet_resource_schema
from .fleet_resource.crd import with_defaults
from .fleet_resource.engines import PORT_FIELDS
from .fleet_resource.identity import API_VERSION, KIND, LAUNCH_REFUSED, NAME
from .inputs import CALIBRATION, MARGIN, PROFILE, SLO, InputError, claimed_by
from .role_env import ATTESTATION_KEY_ENV

SECRET_KEYS = {
    "routerToken": ROUTER_TOKEN_ENV,
    "engineKey": API_KEY_ENV,
    "attestationKey": ATTESTATION_KEY_ENV,
}
PASSWORDS = "sshPasswords"
MODEL_TOKEN = "modelToken"
MODEL_TOKEN_VARIABLE = "FLEET_MODEL_TOKEN"
LAUNCH_INPUTS = (
    "ENGINE_BACKEND",
    "ENGINE_CONNECTOR",
    "DECODE_CUDA_GRAPH_MEMORY_GB",
    "GPU_IDS",
    "TENSOR_PARALLEL_SIZE",
    "MODEL_DTYPE",
    "KV_CACHE_DTYPE",
    "BLOCK_SIZE",
    "CONTEXT_LENGTH",
    "MAX_SEQUENCES",
    "PREFIX_CACHING",
    "KV_EVENTS",
    "TOKENIZER",
    "LANGUAGE_MODEL_ONLY",
    "GUIDED_DECODING",
    "ENGINE_ARGS",
    "ENGINE_ENV",
    "TRANSFER_TRANSPORT",
    "TRANSFER_NET_DEVICES",
    "TRANSFER_DEVICES",
    "GGUF_PLUGIN_PYTHON_SHA256",
    "GGUF_PLUGIN_EXTENSION_SHA256",
    "MODEL_CONFIG_SHA256",
)
WORKSTATION = (
    "NARWHAL_KUBERNETES_CONTEXT",
    "NARWHAL_KUBECTL",
    "NARWHAL_KUBERNETES_STATE_CLAIM",
    "NARWHAL_STAGE_CLEANUP_GRACE_SECONDS",
    "NARWHAL_STAGE_KILL_GRACE_SECONDS",
)
GENERATED = ("NARWHAL_HOSTS", "NARWHAL_FLEET", "NARWHAL_LAUNCH_CONFIG")


def _node(name: str) -> str:
    """Pattern of the variable of one engine node."""
    return rf"NARWHAL_NODE_(?P<n>[1-9][0-9]*)_{name}"


FIELDS: tuple[tuple[str, str], ...] = (
    ("NARWHAL_SSH_KNOWN_HOSTS", "spec.ssh.knownHosts"),
    ("NARWHAL_SSH_JUMP", "spec.ssh.jump"),
    (_node("SSH_PASSWORD"), f"{PASSWORDS}.<host> in the secrets file"),
    (
        r"NARWHAL_(STANDBY_ROUTER|ROUTER|LOAD_BALANCER)_SSH_PASSWORD",
        f"{PASSWORDS}.<host> in the secrets file",
    ),
    (
        _node("SSH"),
        "spec.ssh.hosts[].destination, of the host spec.engines.nodes[<n-1>].node names",
    ),
    ("NARWHAL_ROUTER_SSH", "spec.ssh.router.host"),
    ("NARWHAL_STANDBY_ROUTER_SSH", "spec.ssh.standby.host"),
    ("NARWHAL_LOAD_BALANCER_SSH", "spec.ssh.loadBalancer.host"),
    ("NARWHAL_ROUTER_URL", "spec.ssh.router.url"),
    ("NARWHAL_STANDBY_ROUTER_URL", "spec.ssh.standby.url"),
    ("NARWHAL_LOAD_BALANCER_URL", "spec.ssh.loadBalancer.url"),
    ("NARWHAL_LOAD_BALANCER_TLS_URL", "spec.ssh.loadBalancer.tls.url"),
    ("NARWHAL_LOAD_BALANCER_TLS_BIND", "spec.ssh.loadBalancer.tls.bind"),
    ("NARWHAL_LOAD_BALANCER_TLS_CERTIFICATE", "spec.ssh.loadBalancer.tls.certificate"),
    ("NARWHAL_WITNESS_SSH", "spec.ssh.lease.witnessHost"),
    ("NARWHAL_SSH_HOST_NAMES", "spec.ssh.hosts[].name"),
    (
        "NARWHAL_WITNESS_URL",
        "spec.ssh.lease.witnessHost, whose address the witness listens on at port 8470",
    ),
    ("NARWHAL_HAPROXY_IMAGE", "spec.images.haproxy"),
    ("NARWHAL_RELEASE_VERSION", "spec.release.version"),
    ("NARWHAL_RELEASE_MANIFEST_SHA256", "spec.release.manifestSha256"),
    ("NARWHAL_MODEL_DIR", "spec.ssh.modelDir"),
    (_node("MODEL_DIR"), "spec.ssh.engines[engine=<n>].modelDir"),
    ("NARWHAL_RUN_DIR", "spec.ssh.runDir"),
    (_node("RUN_DIR"), "spec.ssh.engines[engine=<n>].runDir"),
    (_node("IP"), "spec.ssh.engines[engine=<n>].address"),
    (_node("URL"), "spec.ssh.engines[engine=<n>].url"),
    (_node("ATTESTATION_URL"), "spec.ssh.engines[engine=<n>].attestationUrl"),
    ("NARWHAL_FLEET_NAME", "spec.ssh.monitoring.fleetName"),
    ("NARWHAL_ALERTMANAGER_URL", "spec.ssh.monitoring.alertmanagerUrl"),
    ("NARWHAL_GRAFANA_BIND_ADDRESS", "spec.ssh.monitoring.grafanaBindAddress"),
    ("NARWHAL_PROMETHEUS_LISTEN_ADDRESS", "spec.ssh.monitoring.prometheusListenAddress"),
    ("NARWHAL_GPU_EXPORTER_PORT", "spec.ssh.monitoring.gpuExporterPort"),
    ("NARWHAL_TARGETS_URL", "spec.ssh.monitoring.targetsUrl"),
    (ROUTER_TOKEN_ENV, "routerToken in the secrets file. On Kubernetes, spec.controlTokenSecret"),
    (API_KEY_ENV, "engineKey in the secrets file. On Kubernetes, spec.engines.apiKeySecret"),
    (ATTESTATION_KEY_ENV, "attestationKey in the secrets file"),
    ("NARWHAL_ENGINE_IMAGE", "spec.engines.image"),
    ("NARWHAL_ENGINE_MODEL_NAME", "spec.engines.model.name"),
    ("NARWHAL_MODEL_TREE_SHA256", "spec.engines.model.treeSha256"),
    ("NARWHAL_MODEL_PATH", "spec.engines.model.file, below spec.ssh.modelDir or the model volume"),
    ("NARWHAL_MODEL_SHA256", "spec.engines.model.fileSha256"),
    *(
        (name, f"spec.engines.model.fetch.{field}")
        for name, field in fleet_resource.FETCH_FIELDS.items()
    ),
    (model_fetch.CACHE_ENV, "spec.ssh.modelCache"),
    *((f"NARWHAL_{name}", f"spec.engines.ports.{key}") for key, name in PORT_FIELDS),
    *((_node(name), f"spec.engines.nodes[<n-1>].ports.{key}") for key, name in PORT_FIELDS),
    ("NARWHAL_FABRIC_INTERFACE", "spec.engines.fabricInterface"),
    (_node("FABRIC_INTERFACE"), "spec.engines.nodes[<n-1>].fabricInterface"),
    ("NARWHAL_RDMA_GID_INDEX", "spec.engines.rdma.gidIndex"),
    ("NARWHAL_RDMA_ROCE_MODE", "spec.engines.rdma.roceMode"),
    (_node("RDMA_GID_INDEX"), "spec.engines.nodes[<n-1>].rdma.gidIndex"),
    (_node("RDMA_ROCE_MODE"), "spec.engines.nodes[<n-1>].rdma.roceMode"),
    (_node("KUBERNETES_NODE"), "spec.engines.nodes[<n-1>].node"),
    ("NARWHAL_KUBERNETES_NAMESPACE", "metadata.namespace"),
    (fleet_resource.HAPROXY_IMAGE_ENV, "spec.images.haproxy"),
    (fleet_resource.FABRIC_IMAGE_ENV, "spec.images.host"),
    ("NARWHAL_KUBERNETES_MODEL_VOLUME", "spec.engines.modelVolume"),
    ("NARWHAL_KUBERNETES_GPU_RESOURCE", "spec.engines.resources.gpu"),
    ("NARWHAL_KUBERNETES_RDMA_RESOURCE", "spec.engines.resources.rdma"),
    ("NARWHAL_KUBERNETES_RUNTIME_CLASS", "spec.engines.resources.runtimeClassName"),
    ("NARWHAL_KUBERNETES_API_KEY_SECRET", "spec.engines.apiKeySecret"),
    (fleet_resource.CONTROL_TOKEN_SECRET_ENV, "spec.controlTokenSecret"),
    (fleet_resource.MODEL_TOKEN_SECRET_ENV, "spec.engines.model.fetch.tokenSecret"),
    (fleet_resource.ROUTERS_ENV, "spec.routers"),
    (fleet_resource.HAPROXY_ENV, "spec.haproxy"),
    *(
        (name, f"spec.slo.{key}")
        for name, key in zip(SLO, ("ttftS", "tpotS", "routerOverheadS"), strict=True)
    ),
    (MARGIN, "spec.firstTokenMarginS"),
    (router_settings.MEDIA_ENV, "spec.serving.mediaDomains"),
    *(
        (name, f"spec.profiling.{key}")
        for name, key in zip(
            PROFILE,
            (
                "prefillLens",
                "decodeInputLens",
                "decodeConcurrency",
                "warmupRequests",
                "decodeRepeats",
            ),
            strict=True,
        )
    ),
    *(
        (name, f"spec.calibration.{key}")
        for name, key in zip(
            CALIBRATION, ("inputTokens", "samples", "observationTimeoutS"), strict=True
        )
    ),
    *(
        (name, f"spec.fabric.workload.{key}")
        for (_, name, _), key in zip(
            fabric_budget.WORKLOAD,
            ("promptTokens", "handoffsPerS", "burst", "transferBudgetS", "headroom"),
            strict=True,
        )
    ),
    (fabric_budget.TEST_PORT, "spec.fabric.testPort"),
    (fleet_resource.TIMEOUT_ENV, "spec.timeouts.defaultSeconds"),
    (r"NARWHAL_STAGE_(?P<stage>[A-Z0-9_]+)_TIMEOUT_SECONDS", "spec.timeouts.stages.<stage>"),
    (
        rf"NARWHAL_(NODE_(?P<n>[1-9][0-9]*)_)?({'|'.join(LAUNCH_INPUTS)})",
        "the spec.engines.launch entry <name>",
    ),
)


def field_of(name: str) -> str | None:
    """Fleet field that sets an environment variable, when one does."""
    for pattern, text in FIELDS:
        match = re.fullmatch(pattern, name)
        if match is None:
            continue
        if "<n-1>" in text or "<n>" in text:
            number = int(match["n"])
            text = text.replace("<n-1>", str(number - 1)).replace("<n>", str(number))
        if "<stage>" in text:
            text = text.replace("<stage>", match["stage"].lower().replace("_", "-"))
        return text.replace("<name>", name)
    return None


def terms(message: str) -> str:
    """Message with each environment variable replaced by the fleet field that sets it."""

    def one(match: re.Match[str]) -> str:
        found = field_of(match[0])
        return match[0] if found is None else found.split(". ")[0].split(", ")[0]

    return fleet_env.VARIABLE.sub(one, message)


def read_document(path: Path) -> dict[str, Any]:
    """NarwhalFleet document read from a YAML file."""
    try:
        text = path.read_text()
    except UnicodeDecodeError:
        raise InputError([f"{path} is not a text file"]) from None
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark is not None else ""
        problem = getattr(error, "problem", None)
        raise InputError(
            [f"{path} is not valid YAML{where}" + (f": {problem}" if problem else "")]
        ) from None
    if isinstance(document, dict) and ("apiVersion" in document or "kind" in document):
        return document
    raise InputError(
        [
            f"{path} is not a {KIND} document with apiVersion {API_VERSION} and kind {KIND}; "
            "write one with narwhal deploy init"
        ]
    )


def check_document(document: Mapping[str, Any], *, target: str) -> list[str]:
    """Problems of a fleet document for a target."""
    problems = []
    if document.get("apiVersion") != API_VERSION:
        problems.append(f"set apiVersion to {API_VERSION}")
    if document.get("kind") != KIND:
        problems.append(f"set kind to {KIND}")
    metadata = document.get("metadata")
    if not isinstance(metadata, dict) or metadata.get("name") != NAME:
        problems.append(f"set metadata.name to {NAME}: a namespace holds one {KIND}")
    elif target == "kubernetes" and not metadata.get("namespace"):
        problems.append("set metadata.namespace to the namespace the fleet runs in")
    if "status" in document:
        problems.append("a fleet file holds no status; the controller writes it")
    problems.extend(structural_problems({k: v for k, v in document.items() if k != "status"}))
    spec = document.get("spec")
    slo = spec.get("slo") if isinstance(spec, dict) else None
    if isinstance(slo, dict) and ("ttftS" in slo) != ("tpotS" in slo):
        problems.append("set both spec.slo.ttftS and spec.slo.tpotS, or neither")
    if target == "ssh" and isinstance(spec, dict) and "ssh" not in spec:
        problems.append("set spec.ssh: the hosts and the router")
    if target == "ssh" and isinstance(spec, dict) and "release" not in spec:
        problems.append(
            "set spec.release to the release whose manifest pins the images: SSH hosts run "
            "every step from its narwhal-host image"
        )
    engines = spec.get("engines") if isinstance(spec, dict) else None
    if target == "ssh" and isinstance(engines, dict):
        model = engines.get("model")
        if "image" not in engines:
            problems.append("set spec.engines.image")
        if isinstance(model, dict) and "treeSha256" not in model:
            problems.append("set spec.engines.model.treeSha256")
        if "gpusPerEngine" in engines and "nodes" not in engines:
            problems.append(
                "spec.engines.gpusPerEngine needs spec.engines.nodes on SSH hosts: name each "
                "engine's host there, as narwhal deploy init --gpus-per-engine writes it"
            )
    if target == "ssh":
        problems.extend(
            f"remove {path}, which applies only to Kubernetes{_ON_SSH.get(path, '')}"
            for path, only in fleet_resource_schema.TARGET_ONLY.items()
            if only == "Kubernetes" and _sets(document, path)
        )
    return problems


_ENGINE_HOSTS = "; on SSH hosts, spec.ssh.hosts lists the engine hosts"
_ON_SSH = {
    "spec.engines.modelVolume": "; on SSH hosts, set spec.ssh.modelDir",
    "spec.engines.nodeCount": _ENGINE_HOSTS,
    "spec.engines.nodeSelector": _ENGINE_HOSTS,
    "spec.engines.tolerations": _ENGINE_HOSTS,
    "spec.engines.apiKeySecret": "; on SSH hosts, set engineKey in the secrets file",
    "spec.engines.model.fetch.tokenSecret": "; on SSH hosts, set modelToken in the secrets file",
    "spec.routers": "; on SSH hosts, set spec.ssh.router and spec.ssh.standby",
    "spec.controlTokenSecret": "; on SSH hosts, set routerToken in the secrets file",
    "spec.until": "; on SSH hosts, pass --until to narwhal deploy run",
    "spec.stopped": "; to stop a fleet on SSH hosts, run narwhal deploy down",
    "spec.reuseFrom": "; on SSH hosts, pass --reuse-from with the earlier run directory",
}


def _sets(document: Mapping[str, Any], path: str) -> bool:
    found: Any = document
    for name in path.split("."):
        if not isinstance(found, dict) or name not in found:
            return False
        found = found[name]
    return True


def read_secrets(path: Path) -> dict[str, Any]:
    """Secrets read from a private secrets file."""
    try:
        found = os.lstat(path)
    except FileNotFoundError:
        raise InputError([f"spec.ssh.secretsFile: {path} does not exist"]) from None
    problems = []
    if not stat.S_ISREG(found.st_mode):
        problems.append(f"spec.ssh.secretsFile: {path} is not a regular file")
    elif found.st_uid != os.getuid():
        problems.append(f"spec.ssh.secretsFile: {path} belongs to another user")
    elif found.st_mode & 0o077:
        problems.append(
            f"spec.ssh.secretsFile: {path} has mode {stat.S_IMODE(found.st_mode):04o}; "
            f"restrict it with chmod 600 {path}"
        )
    if problems:
        raise InputError(problems)
    try:
        document = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark is not None else ""
        raise InputError(
            [
                f"spec.ssh.secretsFile: {path} is not valid YAML{where}; quote a value that "
                "starts with a punctuation mark, and indent with spaces"
            ]
        ) from None
    except UnicodeDecodeError:
        raise InputError([f"spec.ssh.secretsFile: {path} is not a text file"]) from None
    if not isinstance(document, dict):
        raise InputError([f"spec.ssh.secretsFile: {path} holds no mapping of secrets"])
    known = ", ".join([*SECRET_KEYS, MODEL_TOKEN, PASSWORDS])
    for number, (key, value) in enumerate(document.items(), start=1):
        if key in SECRET_KEYS or key == MODEL_TOKEN:
            if not isinstance(value, str):
                problems.append(f"{path}: {key} must be a string")
        elif key == PASSWORDS:
            if not isinstance(value, dict) or not all(
                isinstance(host, str) and isinstance(password, str)
                for host, password in value.items()
            ):
                problems.append(f"{path}: {PASSWORDS} maps host names to passwords")
        else:
            problems.append(
                f"{path}: entry {number} is no secret a fleet reads; its keys are {known}"
            )
    if problems:
        raise InputError(problems)
    return document


def _text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return ",".join(_text(item) for item in value)
    return str(value)


def _put(env: dict[str, str], name: str, block: Mapping[str, Any], key: str) -> None:
    if block.get(key) is not None:
        env[name] = _text(block[key])


def _block(document: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = document.get(key)
    return value if isinstance(value, Mapping) else {}


@dataclass
class Hosts:
    """SSH destinations of the named hosts and the roles assigned to them."""

    destinations: dict[str, str] = field(default_factory=dict)
    variables: dict[str, str] = field(default_factory=dict)
    unknown: dict[str, list[int | str]] = field(default_factory=dict)

    def role(self, env: dict[str, str], name: str, host: str, where: int | str) -> None:
        """Assign a role variable to a named host, or note the host as unknown."""
        if host not in self.destinations:
            self.unknown.setdefault(host, []).append(where)
            return
        env[name] = self.destinations[host]
        self.variables.setdefault(host, name)

    def problems(self) -> list[str]:
        """Problems for the fields that name an unknown host."""
        held = ", ".join(self.destinations)
        holds = f"which holds {held}" if held else "which holds no host"
        return [
            f"{_naming(fields)}: {host} is no host of spec.ssh.hosts, {holds}"
            for host, fields in self.unknown.items()
        ]


def _naming(fields: Sequence[int | str]) -> str:
    """Names of the fields that name a host, with node indices joined into ranges."""
    indices = sorted(where for where in fields if isinstance(where, int))
    runs: list[list[int]] = []
    for index in indices:
        if runs and index == runs[-1][-1] + 1:
            runs[-1].append(index)
        else:
            runs.append([index])
    spans = ", ".join(f"{run[0]}..{run[-1]}" if len(run) > 1 else str(run[0]) for run in runs)
    named = [f"spec.engines.nodes[{spans}].node"] if runs else []
    return ", ".join(named + [where for where in fields if isinstance(where, str)])


def _where(name: str) -> str:
    return field_of(name) or name


WITNESS_PORT = 8470


def witness_address(
    ssh: Mapping[str, Any], nodes: Sequence[Mapping[str, Any]], destinations: Mapping[str, str]
) -> str:
    """Address of the lease witness, from a URL on its host or from its SSH destination."""
    router = str(_block(ssh, "router").get("host") or (nodes[0].get("node") if nodes else ""))
    balancer = str(_block(ssh, "loadBalancer").get("host") or router)
    host = str(_block(ssh, "lease").get("witnessHost") or balancer)
    for key, owner in (
        ("loadBalancer", balancer),
        ("router", router),
        ("standby", str(_block(ssh, "standby").get("host") or "")),
    ):
        hostname = urlsplit(str(_block(ssh, key).get("url") or "")).hostname
        if owner == host and hostname:
            return f"[{hostname}]" if ":" in hostname else hostname
    destination = destinations.get(host, "")
    authority = destination.split("://", 1)[-1].split("/", 1)[0].rpartition("@")[2]
    if authority.count(":") > 1 and not authority.startswith("["):
        raise ValueError(
            f"spec.ssh.hosts[{host}].destination: the witness takes its address from "
            f"{destination}, whose IPv6 address has no brackets; write it as "
            "ssh://USER@[ADDRESS], such as ssh://deploy@[2001:db8::3], or set the url of a "
            "router or load balancer on that host"
        )
    hostname = urlsplit(destination if "://" in destination else f"ssh://{destination}").hostname
    if not hostname:
        return ""
    return f"[{hostname}]" if ":" in hostname else hostname


def _launch_owner(name: str, env: Mapping[str, str]) -> str | None:
    """Field that already sets the variable of a launch entry, when one does."""
    field = field_of(name)
    if re.fullmatch(LAUNCH_REFUSED, name):
        return f"{field or 'another field'}, or names a credential"
    if name in env:
        return field or "another field of the fleet"
    if (fact := claimed_by(name)) is not None:
        reads = "which no stage reads as a launch input" if fact == "no input" else fact
        return f"{field or 'another field of the fleet'} ({reads})"
    return None


def ssh_env(
    fleet: Mapping[str, Any],
    secrets: Mapping[str, Any],
    release: release_manifest.Manifest | None = None,
) -> dict[str, str]:
    """Stage environment variables of a fleet on SSH hosts."""
    problems: list[str] = []
    raw_spec = _block(fleet, "spec")
    spec = _block(with_defaults(dict(fleet)), "spec")
    ssh = _block(spec, "ssh")
    engines = _block(spec, "engines")
    nodes = [node for node in engines.get("nodes") or [] if isinstance(node, Mapping)]
    serving = [
        str(entry.get("name", ""))
        for entry in ssh.get("hosts") or []
        if isinstance(entry, Mapping) and entry.get("engines", True) is not False
    ]
    if not serving:
        problems.append(
            "spec.ssh.hosts: every host sets engines: false; leave it out on the hosts with GPUs"
        )
    problems.extend(
        f"spec.engines.nodes[{index}].node: {node.get('node')} sets engines: false in "
        "spec.ssh.hosts, so it runs no engine"
        for index, node in enumerate(nodes)
        if node.get("node") not in serving
        and str(node.get("node", ""))
        in {str(entry.get("name", "")) for entry in ssh.get("hosts") or []}
    )
    if not nodes and serving:
        nodes = [{"node": serving[index]} for index in topology.placement(len(serving))]
    env: dict[str, str] = {}

    hosts = Hosts()
    for entry in ssh.get("hosts") or []:
        destination = str(entry.get("destination", ""))
        if destination in hosts.destinations.values():
            problems.append(
                f"spec.ssh.hosts[{entry.get('name')}]: another host has destination "
                f"{destination}; name one host for it"
            )
        hosts.destinations[str(entry.get("name"))] = destination
    for n, node in enumerate(nodes, start=1):
        hosts.role(env, f"NARWHAL_NODE_{n}_SSH", str(node.get("node", "")), n - 1)
    roles = (
        ("router", "NARWHAL_ROUTER_SSH", "NARWHAL_ROUTER_URL"),
        ("standby", "NARWHAL_STANDBY_ROUTER_SSH", "NARWHAL_STANDBY_ROUTER_URL"),
        ("loadBalancer", "NARWHAL_LOAD_BALANCER_SSH", "NARWHAL_LOAD_BALANCER_URL"),
    )
    for key, host_name, url_name in roles:
        block = _block(ssh, key)
        if block.get("host"):
            hosts.role(env, host_name, str(block["host"]), f"spec.ssh.{key}.host")
        _put(env, url_name, block, "url")
    tls = _block(_block(ssh, "loadBalancer"), "tls")
    _put(env, "NARWHAL_LOAD_BALANCER_TLS_URL", tls, "url")
    _put(env, "NARWHAL_LOAD_BALANCER_TLS_BIND", tls, "bind")
    _put(env, "NARWHAL_LOAD_BALANCER_TLS_CERTIFICATE", tls, "certificate")
    lease = _block(ssh, "lease")
    named = str(lease.get("witnessHost") or "")
    if "standby" in ssh:
        if named:
            hosts.role(env, "NARWHAL_WITNESS_SSH", named, "spec.ssh.lease.witnessHost")
        try:
            address = witness_address(ssh, nodes, hosts.destinations)
        except ValueError as error:
            problems.append(str(error))
            address = ""
        if address:
            env["NARWHAL_WITNESS_URL"] = f"http://{address}:{WITNESS_PORT}"
    elif named:
        problems.append("spec.ssh.lease.witnessHost needs a router pair, spec.ssh.standby")
    env["NARWHAL_SSH_HOST_NAMES"] = json.dumps(
        {destination: name for name, destination in hosts.destinations.items()}, sort_keys=True
    )
    problems.extend(hosts.problems())
    unused = sorted(set(hosts.destinations) - set(hosts.variables))
    if unused and not hosts.unknown:
        problems.append(
            "spec.ssh.hosts: no engine, router, load balancer or witness runs on "
            + ", ".join(unused)
        )
    _put(env, "NARWHAL_SSH_KNOWN_HOSTS", ssh, "knownHosts")
    _put(env, "NARWHAL_SSH_JUMP", ssh, "jump")
    pinned = _block(raw_spec, "release")
    _put(env, "NARWHAL_RELEASE_VERSION", pinned, "version")
    _put(env, "NARWHAL_RELEASE_MANIFEST_SHA256", pinned, "manifestSha256")
    monitoring = _block(ssh, "monitoring")
    for key, name in (
        ("fleetName", "NARWHAL_FLEET_NAME"),
        ("alertmanagerUrl", "NARWHAL_ALERTMANAGER_URL"),
        ("grafanaBindAddress", "NARWHAL_GRAFANA_BIND_ADDRESS"),
        ("prometheusListenAddress", "NARWHAL_PROMETHEUS_LISTEN_ADDRESS"),
        ("gpuExporterPort", "NARWHAL_GPU_EXPORTER_PORT"),
        ("targetsUrl", "NARWHAL_TARGETS_URL"),
    ):
        _put(env, name, monitoring, key)
    if "haproxy" in _block(raw_spec, "images") or "standby" in ssh:
        images = {**release_manifest.image_defaults(release), **_block(spec, "images")}
        _put(env, "NARWHAL_HAPROXY_IMAGE", images, "haproxy")
        if release is not None and images["haproxy"] != release.reference("haproxy"):
            problems.append(
                f"spec.images.haproxy is {images['haproxy']}, but release {release.version} "
                f"pins HAProxy {release.reference('haproxy')}; SSH hosts run the release's "
                "HAProxy, so remove spec.images.haproxy or pin the release that names it"
            )

    _put(env, "NARWHAL_MODEL_DIR", ssh, "modelDir")
    _put(env, "NARWHAL_RUN_DIR", ssh, "runDir")
    own: dict[int, Mapping[str, Any]] = {}
    for entry in ssh.get("engines") or []:
        number = int(entry.get("engine", 0))
        if not 1 <= number <= len(nodes):
            problems.append(
                f"spec.ssh.engines[engine={number}]: the fleet has engines 1 to {len(nodes)}"
            )
            continue
        own[number] = entry
        prefix = f"NARWHAL_NODE_{number}_"
        for key, name in (
            ("modelDir", "MODEL_DIR"),
            ("runDir", "RUN_DIR"),
            ("address", "IP"),
            ("url", "URL"),
            ("attestationUrl", "ATTESTATION_URL"),
        ):
            _put(env, prefix + name, entry, key)
    for n in range(1, len(nodes) + 1):
        for key, name in (("modelDir", "spec.ssh.modelDir"), ("runDir", "spec.ssh.runDir")):
            if key not in ssh and key not in own.get(n, {}):
                problems.append(f"set {name}, or {key} of engine {n} in spec.ssh.engines")

    _put(env, "NARWHAL_ENGINE_IMAGE", engines, "image")
    model = _block(engines, "model")
    _put(env, "NARWHAL_ENGINE_MODEL_NAME", model, "name")
    _put(env, "NARWHAL_MODEL_TREE_SHA256", model, "treeSha256")
    if model.get("file"):
        if "modelDir" in ssh:
            env["NARWHAL_MODEL_PATH"] = posixpath.join(str(ssh["modelDir"]), str(model["file"]))
        for n, entry in own.items():
            if entry.get("modelDir") and entry["modelDir"] != ssh.get("modelDir"):
                env[f"NARWHAL_NODE_{n}_MODEL_PATH"] = posixpath.join(
                    str(entry["modelDir"]), str(model["file"])
                )
    _put(env, "NARWHAL_MODEL_SHA256", model, "fileSha256")
    fetch = _block(model, "fetch")
    for name, key in fleet_resource.FETCH_FIELDS.items():
        _put(env, name, fetch, key)
    _put(env, model_fetch.CACHE_ENV, ssh, "modelCache")
    if fetch and secrets.get(MODEL_TOKEN):
        env[model_fetch.TOKEN_ENV] = MODEL_TOKEN_VARIABLE
        env[MODEL_TOKEN_VARIABLE] = str(secrets[MODEL_TOKEN])

    shared_ports = _block(engines, "ports")
    for key, name in PORT_FIELDS:
        _put(env, f"NARWHAL_{name}", shared_ports, key)
    _put(env, "NARWHAL_FABRIC_INTERFACE", engines, "fabricInterface")
    rdma = _block(engines, "rdma")
    _put(env, "NARWHAL_RDMA_GID_INDEX", rdma, "gidIndex")
    _put(env, "NARWHAL_RDMA_ROCE_MODE", rdma, "roceMode")
    _put(env, fleet_resource.GPUS_PER_ENGINE_ENV, engines, "gpusPerEngine")
    problems.extend(fleet_env.gpu_ids_problems(engines))
    for n, node in enumerate(nodes, start=1):
        prefix = f"NARWHAL_NODE_{n}_"
        _put(env, prefix + "FABRIC_INTERFACE", node, "fabricInterface")
        node_rdma = _block(node, "rdma")
        _put(env, prefix + "RDMA_GID_INDEX", node_rdma, "gidIndex")
        _put(env, prefix + "RDMA_ROCE_MODE", node_rdma, "roceMode")
        ports = _block(node, "ports")
        defaults = fleet_resource_engines.default_ports(n)
        for key, name in PORT_FIELDS:
            if key in ports:
                env[prefix + name] = _text(ports[key])
            elif key not in shared_ports:
                env[prefix + name] = _text(defaults[key])

    slo = _block(spec, "slo")
    for name, key in zip(SLO, ("ttftS", "tpotS", "routerOverheadS"), strict=True):
        _put(env, name, slo, key)
    _put(env, MARGIN, spec, "firstTokenMarginS")
    env.update(router_settings.env(spec))
    profiling = _block(spec, "profiling")
    for name, key in zip(
        PROFILE,
        ("prefillLens", "decodeInputLens", "decodeConcurrency", "warmupRequests", "decodeRepeats"),
        strict=True,
    ):
        _put(env, name, profiling, key)
    calibration = _block(spec, "calibration")
    for name, key in zip(
        CALIBRATION, ("inputTokens", "samples", "observationTimeoutS"), strict=True
    ):
        _put(env, name, calibration, key)
    fabric_block = _block(spec, "fabric")
    workload = _block(fabric_block, "workload")
    for (_, name, _), key in zip(
        fabric_budget.WORKLOAD,
        ("promptTokens", "handoffsPerS", "burst", "transferBudgetS", "headroom"),
        strict=True,
    ):
        _put(env, name, workload, key)
    _put(env, fabric_budget.TEST_PORT, fabric_block, "testPort")
    timeouts = _block(spec, "timeouts")
    _put(env, fleet_resource.TIMEOUT_ENV, timeouts, "defaultSeconds")
    for stage, seconds in _block(timeouts, "stages").items():
        env[stage_timeout_env(stage)] = _text(seconds)

    for item in engines.get("launch") or []:
        name = str(item.get("name", ""))
        owner = _launch_owner(name, env)
        if owner is not None:
            problems.append(f"spec.engines.launch entry {name} is set by {owner}")
            continue
        env[name] = _text(item.get("value", ""))

    for key, name in SECRET_KEYS.items():
        if secrets.get(key):
            env[name] = str(secrets[key])
    for host, password in (secrets.get(PASSWORDS) or {}).items():
        if host not in hosts.destinations:
            problems.append(f"secrets file: {PASSWORDS}.{host} names no host of spec.ssh.hosts")
        elif password:
            env[hosts.variables.get(host, f"NARWHAL_{host}") + "_PASSWORD"] = str(password)

    controlled = sorted(name for name, value in env.items() if re.search(patterns.CONTROL, value))
    if controlled:
        problems.append(f"a control character reaches {', '.join(map(_where, controlled))}")
    if problems:
        raise InputError(list(dict.fromkeys(problems)))
    return env


@dataclass(frozen=True)
class Loaded:
    """Fleet file with its document, environment and release manifest."""

    path: Path
    document: dict[str, Any]
    env: dict[str, str]
    release: release_manifest.Manifest | None = None


def load(
    path: Path,
    *,
    target: str,
    environ: Mapping[str, str] | None = None,
    manifest: bool = False,
    release: str | None = None,
    release_file: Path | None = None,
    fetcher: Callable[[str], bytes] = release_manifest.fetch,
    signed: bool = False,
) -> Loaded:
    """Read and check a fleet file and build its environment for a target."""
    document = read_document(path)
    problems = check_document(document, target=target)
    if problems:
        raise InputError(problems)
    secrets: dict[str, Any] = {}
    if target == "ssh":
        secrets = read_secrets(Path(str(document["spec"]["ssh"]["secretsFile"])))
    found_manifest = None
    if manifest:
        try:
            found_manifest = release_manifest.resolve(
                document, version=release, path=release_file, fetcher=fetcher, signed=signed
            )
        except (release_manifest.ManifestError, OSError) as error:
            raise InputError([f"spec.release: {error}"]) from None
    if target != "ssh":
        from ..kubernetes.cli import fleet_env, permissive

        settings = workstation(environ or {})
        found = fleet_env(document, settings, permissive([document]))
        return Loaded(path, document, found, found_manifest)
    return Loaded(path, document, ssh_env(document, secrets, found_manifest), found_manifest)


def workstation(environ: Mapping[str, str]) -> dict[str, str]:
    """Workstation environment without the NARWHAL variables set by a fleet file."""
    return {
        name: value
        for name, value in environ.items()
        if not name.startswith("NARWHAL_") or name in WORKSTATION
    }


def generated(config: Path) -> dict[str, str]:
    """Paths of the files written by discovery, keyed by environment variable."""
    return {
        "NARWHAL_HOSTS": str(config / "hosts.local.json"),
        "NARWHAL_FLEET": str(config / "fleet.json"),
        "NARWHAL_LAUNCH_CONFIG": str(config / "engine-launch.local.json"),
    }
