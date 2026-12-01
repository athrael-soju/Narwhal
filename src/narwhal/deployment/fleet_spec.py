"""The fleet file: the one input format of `narwhal deploy`, on SSH hosts and on Kubernetes.

A fleet file is a `NarwhalFleet` manifest, YAML or JSON, checked against
`fleet_resource.SCHEMA`. On Kubernetes, narwhal applies it as written. On SSH hosts, `ssh_env`
turns it into the deployment variables that `deploy.inputs()` checks and digests. It uses the
file and the secrets file that `spec.ssh.secretsFile` names, as `fleet_resource.spec_env`
does for the fleet controller. Digests, rerun rules and stages therefore depend on those
variables and never on the file's layout.

`MAPPING` names the field that replaces each variable the `.env` held. It drives the refusal
of an `.env`, the messages that name fields instead of variables, and the table in the
upgrade guide.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import shlex
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from ..backends import RETIRED_SIDE_CHANNEL_PORTS
from ..serving.control_token import ROUTER_TOKEN_ENV
from . import (
    fabric,
    fleet_resource,
    model_fetch,
    release_manifest,
    router_settings,
    topology,
)
from .deploy import CALIBRATION, MARGIN, PROFILE, SLO, InputError, claimed_by
from .fleet_resource import (
    API_VERSION,
    KIND,
    LAUNCH_REFUSED,
    NAME,
    PORT_FIELDS,
    stage_timeout_env,
    structural_problems,
    with_defaults,
)
from .launch_engine.plan import API_KEY_ENV

# The secrets file's keys, and the variable each one gives.
SECRET_KEYS = {
    "routerToken": ROUTER_TOKEN_ENV,
    "engineKey": API_KEY_ENV,
}
PASSWORDS = "sshPasswords"
# The model fetch's access token: the secrets file's key, and the variable outside NARWHAL_
# that `ssh_env` puts it in, which NARWHAL_MODEL_SOURCE_TOKEN_ENV names.
MODEL_TOKEN = "modelToken"
MODEL_TOKEN_VARIABLE = "FLEET_MODEL_TOKEN"
# The engine launch policy, which a fleet sets as `spec.engines.launch` entries, for every
# engine or as `NARWHAL_NODE_<n>_<name>` for one.
LAUNCH_INPUTS = (
    "ENGINE_BACKEND",
    "ENGINE_CONNECTOR",
    "DECODE_CUDA_GRAPH_MEMORY_GB",
    "GPU_IDS",
    "TENSOR_PARALLEL_SIZE",
    "MODEL_DTYPE",
    "BLOCK_SIZE",
    "CONTEXT_LENGTH",
    "MAX_SEQUENCES",
    "PREFIX_CACHING",
    "KV_EVENTS",
    "TOKENIZER",
    "LANGUAGE_MODEL_ONLY",
    "ENGINE_ARGS",
    "ENGINE_ENV",
    "TRANSFER_TRANSPORT",
    "TRANSFER_NET_DEVICES",
    "TRANSFER_DEVICES",
    "GGUF_PLUGIN_PYTHON_SHA256",
    "GGUF_PLUGIN_EXTENSION_SHA256",
    "MODEL_CONFIG_SHA256",
)
# Variables `narwhal deploy` reads from the workstation's environment. They set how it
# reaches a cluster, as KUBECONFIG does, and the cleanup budgets of the workstation's stage
# runner, which `narwhal dev` shares. None is a deployment input.
WORKSTATION = (
    "NARWHAL_KUBERNETES_CONTEXT",
    "NARWHAL_KUBECTL",
    "NARWHAL_KUBERNETES_STATE_CLAIM",
    "NARWHAL_STAGE_CLEANUP_GRACE_SECONDS",
    "NARWHAL_STAGE_KILL_GRACE_SECONDS",
)
WORKSTATION_NAME = re.compile(
    "|".join(re.escape(name) for name in WORKSTATION) + r"|NARWHAL_TRIAL_.*"
)
# The generated files the stages of `run` name for each other, and the standalone subcommands
# find under `--config`.
GENERATED = ("NARWHAL_HOSTS", "NARWHAL_FLEET", "NARWHAL_LAUNCH_CONFIG")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@dataclass(frozen=True)
class Row:
    """One row of the mapping: the variables a pattern matches, and the field that replaces them.

    `node` marks a field of one engine, where `<n>` stands for the engine's number.
    """

    pattern: str
    shown: str
    field: str
    target: str = "both"
    node: bool = False


def _node(name: str) -> str:
    return rf"NARWHAL_NODE_(?P<n>[1-9][0-9]*)_{name}"


# Each variable the `.env` held, and the field that replaces it. The first matching row wins.
MAPPING: tuple[Row, ...] = (
    Row("NARWHAL_SSH_KNOWN_HOSTS", "NARWHAL_SSH_KNOWN_HOSTS", "spec.ssh.knownHosts", "ssh"),
    Row("NARWHAL_SSH_JUMP", "NARWHAL_SSH_JUMP", "spec.ssh.jump", "ssh"),
    Row(
        _node("SSH_PASSWORD"),
        "NARWHAL_NODE_<n>_SSH_PASSWORD",
        f"{PASSWORDS}.<host> in the secrets file",
        "ssh",
    ),
    Row(
        r"NARWHAL_(STANDBY_ROUTER|ROUTER|LOAD_BALANCER)_SSH_PASSWORD",
        "NARWHAL_ROUTER_SSH_PASSWORD, NARWHAL_STANDBY_ROUTER_SSH_PASSWORD, "
        "NARWHAL_LOAD_BALANCER_SSH_PASSWORD",
        f"{PASSWORDS}.<host> in the secrets file",
        "ssh",
    ),
    Row(
        _node("SSH"),
        "NARWHAL_NODE_<n>_SSH",
        "spec.ssh.hosts[].destination, of the host spec.engines.nodes[<n-1>].node names",
        "ssh",
        node=True,
    ),
    Row("NARWHAL_ROUTER_SSH", "NARWHAL_ROUTER_SSH", "spec.ssh.router.host", "ssh"),
    Row("NARWHAL_STANDBY_ROUTER_SSH", "NARWHAL_STANDBY_ROUTER_SSH", "spec.ssh.standby.host", "ssh"),
    Row(
        "NARWHAL_LOAD_BALANCER_SSH",
        "NARWHAL_LOAD_BALANCER_SSH",
        "spec.ssh.loadBalancer.host",
        "ssh",
    ),
    Row("NARWHAL_ROUTER_URL", "NARWHAL_ROUTER_URL", "spec.ssh.router.url", "ssh"),
    Row("NARWHAL_STANDBY_ROUTER_URL", "NARWHAL_STANDBY_ROUTER_URL", "spec.ssh.standby.url", "ssh"),
    Row(
        "NARWHAL_LOAD_BALANCER_URL",
        "NARWHAL_LOAD_BALANCER_URL",
        "spec.ssh.loadBalancer.url",
        "ssh",
    ),
    Row(
        r"NARWHAL_(LEASE_PATH|ROUTER_LEASE)",
        "NARWHAL_LEASE_PATH, NARWHAL_ROUTER_LEASE",
        "none: a router pair elects its primary through narwhal-witness only. Name its host in "
        "spec.ssh.lease.witnessHost",
        "ssh",
    ),
    Row("NARWHAL_WITNESS_SSH", "NARWHAL_WITNESS_SSH", "spec.ssh.lease.witnessHost", "ssh"),
    Row("NARWHAL_SSH_HOST_NAMES", "NARWHAL_SSH_HOST_NAMES", "spec.ssh.hosts[].name", "ssh"),
    Row(
        "NARWHAL_WITNESS_URL",
        "NARWHAL_WITNESS_URL",
        "spec.ssh.lease.witnessHost, whose address the witness listens on at port 8470",
        "ssh",
    ),
    Row("NARWHAL_HAPROXY_IMAGE", "NARWHAL_HAPROXY_IMAGE", "spec.images.haproxy"),
    Row("NARWHAL_RELEASE_VERSION", "NARWHAL_RELEASE_VERSION", "spec.release.version", "ssh"),
    Row(
        "NARWHAL_(WHEEL|REQUIREMENTS)(_SHA256)?",
        "NARWHAL_WHEEL, NARWHAL_WHEEL_SHA256, NARWHAL_REQUIREMENTS, NARWHAL_REQUIREMENTS_SHA256",
        "none: the hosts run the release's images, which spec.release pins",
        "ssh",
    ),
    Row(
        "NARWHAL_RELEASE_MANIFEST_SHA256",
        "NARWHAL_RELEASE_MANIFEST_SHA256",
        "spec.release.manifestSha256",
        "ssh",
    ),
    Row("NARWHAL_MODEL_DIR", "NARWHAL_MODEL_DIR", "spec.ssh.modelDir", "ssh"),
    Row(
        _node("MODEL_DIR"),
        "NARWHAL_NODE_<n>_MODEL_DIR",
        "spec.ssh.engines[engine=<n>].modelDir",
        "ssh",
        node=True,
    ),
    Row("NARWHAL_RUN_DIR", "NARWHAL_RUN_DIR", "spec.ssh.runDir", "ssh"),
    Row(
        _node("RUN_DIR"),
        "NARWHAL_NODE_<n>_RUN_DIR",
        "spec.ssh.engines[engine=<n>].runDir",
        "ssh",
        node=True,
    ),
    Row(
        _node("IP"),
        "NARWHAL_NODE_<n>_IP",
        "spec.ssh.engines[engine=<n>].address",
        "ssh",
        node=True,
    ),
    Row(
        _node("URL"),
        "NARWHAL_NODE_<n>_URL",
        "spec.ssh.engines[engine=<n>].url",
        "ssh",
        node=True,
    ),
    Row(
        _node("ATTESTATION_URL"),
        "NARWHAL_NODE_<n>_ATTESTATION_URL",
        "spec.ssh.engines[engine=<n>].attestationUrl",
        "ssh",
        node=True,
    ),
    Row("NARWHAL_FLEET_NAME", "NARWHAL_FLEET_NAME", "spec.ssh.monitoring.fleetName", "ssh"),
    Row(
        "NARWHAL_ALERTMANAGER_URL",
        "NARWHAL_ALERTMANAGER_URL",
        "spec.ssh.monitoring.alertmanagerUrl",
        "ssh",
    ),
    Row(
        "NARWHAL_GRAFANA_BIND_ADDRESS",
        "NARWHAL_GRAFANA_BIND_ADDRESS",
        "spec.ssh.monitoring.grafanaBindAddress",
        "ssh",
    ),
    Row(
        "NARWHAL_PROMETHEUS_LISTEN_ADDRESS",
        "NARWHAL_PROMETHEUS_LISTEN_ADDRESS",
        "spec.ssh.monitoring.prometheusListenAddress",
        "ssh",
    ),
    Row("NARWHAL_TARGETS_URL", "NARWHAL_TARGETS_URL", "spec.ssh.monitoring.targetsUrl", "ssh"),
    Row(
        ROUTER_TOKEN_ENV,
        ROUTER_TOKEN_ENV,
        "routerToken in the secrets file. On Kubernetes, spec.controlTokenSecret",
    ),
    Row(
        API_KEY_ENV,
        API_KEY_ENV,
        "engineKey in the secrets file. On Kubernetes, spec.engines.apiKeySecret",
    ),
    Row(
        r"NARWHAL_CONTROL_(METRICS_URL|CONSOLE_URL|TOKEN)",
        "NARWHAL_CONTROL_METRICS_URL, NARWHAL_CONTROL_CONSOLE_URL, NARWHAL_CONTROL_TOKEN",
        "none: narwhal fleet drains, readmits and resets engines",
    ),
    Row("NARWHAL_ENGINE_IMAGE", "NARWHAL_ENGINE_IMAGE", "spec.engines.image"),
    Row("NARWHAL_ENGINE_MODEL_NAME", "NARWHAL_ENGINE_MODEL_NAME", "spec.engines.model.name"),
    Row("NARWHAL_MODEL_TREE_SHA256", "NARWHAL_MODEL_TREE_SHA256", "spec.engines.model.treeSha256"),
    Row(
        "NARWHAL_MODEL_PATH",
        "NARWHAL_MODEL_PATH",
        "spec.engines.model.file, below spec.ssh.modelDir or the model volume",
    ),
    Row("NARWHAL_MODEL_SHA256", "NARWHAL_MODEL_SHA256", "spec.engines.model.fileSha256"),
    *(
        Row(name, name, f"spec.engines.model.fetch.{field}")
        for name, field in fleet_resource.FETCH_FIELDS.items()
    ),
    Row(
        model_fetch.TOKEN_ENV,
        model_fetch.TOKEN_ENV,
        f"none: put the token itself in {MODEL_TOKEN} in the secrets file. On Kubernetes, name its "
        "Secret in spec.engines.model.fetch.tokenSecret",
    ),
    Row(model_fetch.CACHE_ENV, model_fetch.CACHE_ENV, "spec.ssh.modelCache", "ssh"),
    *(
        Row(f"NARWHAL_{name}", f"NARWHAL_{name}", f"spec.engines.ports.{key}")
        for key, name in PORT_FIELDS
    ),
    *(
        Row(
            _node(name),
            f"NARWHAL_NODE_<n>_{name}",
            f"spec.engines.nodes[<n-1>].ports.{key}",
            node=True,
        )
        for key, name in PORT_FIELDS
    ),
    Row(
        f"NARWHAL_({'|'.join(RETIRED_SIDE_CHANNEL_PORTS)})",
        ", ".join(f"NARWHAL_{name}" for name in RETIRED_SIDE_CHANNEL_PORTS),
        "spec.engines.ports.sideChannel",
    ),
    Row(
        _node(f"({'|'.join(RETIRED_SIDE_CHANNEL_PORTS)})"),
        ", ".join(f"NARWHAL_NODE_<n>_{name}" for name in RETIRED_SIDE_CHANNEL_PORTS),
        "spec.engines.nodes[<n-1>].ports.sideChannel",
        node=True,
    ),
    Row("NARWHAL_FABRIC_INTERFACE", "NARWHAL_FABRIC_INTERFACE", "spec.engines.fabricInterface"),
    Row(
        _node("FABRIC_INTERFACE"),
        "NARWHAL_NODE_<n>_FABRIC_INTERFACE",
        "spec.engines.nodes[<n-1>].fabricInterface",
        node=True,
    ),
    Row("NARWHAL_RDMA_GID_INDEX", "NARWHAL_RDMA_GID_INDEX", "spec.engines.rdma.gidIndex"),
    Row("NARWHAL_RDMA_ROCE_MODE", "NARWHAL_RDMA_ROCE_MODE", "spec.engines.rdma.roceMode"),
    Row(
        _node("RDMA_GID_INDEX"),
        "NARWHAL_NODE_<n>_RDMA_GID_INDEX",
        "spec.engines.nodes[<n-1>].rdma.gidIndex",
        node=True,
    ),
    Row(
        _node("RDMA_ROCE_MODE"),
        "NARWHAL_NODE_<n>_RDMA_ROCE_MODE",
        "spec.engines.nodes[<n-1>].rdma.roceMode",
        node=True,
    ),
    Row(
        _node("KUBERNETES_NODE"),
        "NARWHAL_NODE_<n>_KUBERNETES_NODE",
        "spec.engines.nodes[<n-1>].node",
        "kubernetes",
        node=True,
    ),
    Row(
        _node("(ENGINE_IMAGE|ENGINE_MODEL_NAME|MODEL_TREE_SHA256|MODEL_PATH|MODEL_SHA256)"),
        "NARWHAL_NODE_<n>_ENGINE_IMAGE, _ENGINE_MODEL_NAME, _MODEL_TREE_SHA256, _MODEL_PATH, "
        "_MODEL_SHA256",
        "none: every engine of a fleet serves one image and model. Set spec.engines.image "
        "and spec.engines.model",
    ),
    Row("NARWHAL_KUBERNETES_NAMESPACE", "NARWHAL_KUBERNETES_NAMESPACE", "metadata.namespace"),
    Row(
        fleet_resource.HAPROXY_IMAGE_ENV,
        fleet_resource.HAPROXY_IMAGE_ENV,
        "spec.images.haproxy",
        "kubernetes",
    ),
    Row(
        fleet_resource.FABRIC_IMAGE_ENV,
        fleet_resource.FABRIC_IMAGE_ENV,
        "spec.images.host",
        "kubernetes",
    ),
    Row(
        "NARWHAL_KUBERNETES_MODEL_VOLUME",
        "NARWHAL_KUBERNETES_MODEL_VOLUME",
        "spec.engines.modelVolume",
        "kubernetes",
    ),
    Row(
        "NARWHAL_KUBERNETES_GPU_RESOURCE",
        "NARWHAL_KUBERNETES_GPU_RESOURCE",
        "spec.engines.resources.gpu",
        "kubernetes",
    ),
    Row(
        "NARWHAL_KUBERNETES_RDMA_RESOURCE",
        "NARWHAL_KUBERNETES_RDMA_RESOURCE",
        "spec.engines.resources.rdma",
        "kubernetes",
    ),
    Row(
        "NARWHAL_KUBERNETES_RUNTIME_CLASS",
        "NARWHAL_KUBERNETES_RUNTIME_CLASS",
        "spec.engines.resources.runtimeClassName",
        "kubernetes",
    ),
    Row(
        "NARWHAL_KUBERNETES_API_KEY_SECRET",
        "NARWHAL_KUBERNETES_API_KEY_SECRET",
        "spec.engines.apiKeySecret",
        "kubernetes",
    ),
    Row(
        fleet_resource.CONTROL_TOKEN_SECRET_ENV,
        fleet_resource.CONTROL_TOKEN_SECRET_ENV,
        "spec.controlTokenSecret",
        "kubernetes",
    ),
    Row(
        fleet_resource.MODEL_TOKEN_SECRET_ENV,
        fleet_resource.MODEL_TOKEN_SECRET_ENV,
        "spec.engines.model.fetch.tokenSecret",
        "kubernetes",
    ),
    Row(fleet_resource.ROUTERS_ENV, fleet_resource.ROUTERS_ENV, "spec.routers", "kubernetes"),
    Row(fleet_resource.HAPROXY_ENV, fleet_resource.HAPROXY_ENV, "spec.haproxy", "kubernetes"),
    Row(
        "NARWHAL_KUBERNETES_SIDECAR_IMAGE",
        "NARWHAL_KUBERNETES_SIDECAR_IMAGE",
        "none: the sidecars run the controller's image, the narwhal chart's images.narwhal",
        "kubernetes",
    ),
    *(
        Row(name, name, f"spec.slo.{key}")
        for name, key in zip(SLO, ("ttftS", "tpotS", "routerOverheadS"), strict=True)
    ),
    Row(MARGIN, MARGIN, "spec.firstTokenMarginS"),
    *(
        Row(name, name, f"spec.profiling.{key}")
        for name, key in zip(
            PROFILE,
            ("prefillLens", "decodeInputLens", "decodeConcurrency", "warmupRequests"),
            strict=True,
        )
    ),
    *(
        Row(name, name, f"spec.calibration.{key}")
        for name, key in zip(
            CALIBRATION, ("inputTokens", "samples", "observationTimeoutS"), strict=True
        )
    ),
    *(
        Row(name, name, f"spec.fabric.workload.{key}")
        for (_, name, _), key in zip(
            fabric.WORKLOAD,
            ("promptTokens", "handoffsPerS", "burst", "transferBudgetS", "headroom"),
            strict=True,
        )
    ),
    Row(fabric.TEST_PORT, fabric.TEST_PORT, "spec.fabric.testPort"),
    Row(
        fleet_resource.TIMEOUT_ENV,
        fleet_resource.TIMEOUT_ENV,
        "spec.timeouts.defaultSeconds",
    ),
    Row(
        r"NARWHAL_STAGE_(?P<stage>[A-Z0-9_]+)_TIMEOUT_SECONDS",
        "NARWHAL_STAGE_<STAGE>_TIMEOUT_SECONDS",
        "spec.timeouts.stages.<stage>",
    ),
    Row(
        "|".join(GENERATED),
        ", ".join(GENERATED),
        "none: run names the files each stage generates. The subcommands run alone read "
        "them from --config",
        "ssh",
    ),
    Row(
        "NARWHAL_DEPLOYMENT_REVISION",
        "NARWHAL_DEPLOYMENT_REVISION",
        "none: images writes spec.release.manifestSha256 into each role environment",
        "ssh",
    ),
    Row(
        rf"NARWHAL_(NODE_(?P<n>[1-9][0-9]*)_)?({'|'.join(LAUNCH_INPUTS)})",
        "NARWHAL_ENGINE_BACKEND, NARWHAL_GPU_IDS, NARWHAL_TRANSFER_TRANSPORT and the rest of "
        "the launch policy, each also as NARWHAL_NODE_<n>_<name>",
        "one spec.engines.launch entry each, with the variable's name and value",
    ),
)
_FIELDLESS = "none: "


def row_of(name: str) -> tuple[Row, re.Match[str]] | None:
    """Return the mapping row of a variable, and the match that names its engine or stage."""
    for row in MAPPING:
        if match := re.fullmatch(row.pattern, name):
            return row, match
    return None


def replacement(name: str) -> str | None:
    """Return the field that replaces variable `name`, with its engine's index filled in.

    Return None for a variable that was no deployment input.
    """
    found = row_of(name)
    if found is None:
        return None
    row, match = found
    text = row.field
    if "<n-1>" in text or "<n>" in text:
        number = int(match["n"])
        text = text.replace("<n-1>", str(number - 1)).replace("<n>", str(number))
    if "<stage>" in text:
        text = text.replace("<stage>", match["stage"].lower().replace("_", "-"))
    if text.startswith("one spec.engines.launch"):
        text = f"the spec.engines.launch entry {name}"
    return text


def retired(env: Mapping[str, str]) -> list[str]:
    """Return a problem for each deployment variable `env` sets, naming its replacement field."""
    problems = []
    for name in sorted(env):
        if not name.startswith("NARWHAL_") or WORKSTATION_NAME.fullmatch(name):
            continue
        found = replacement(name)
        if found is None:
            continue
        if found.startswith(_FIELDLESS):
            problems.append(f"{name} is retired: {found.removeprefix(_FIELDLESS)}")
        else:
            problems.append(f"{name} is retired: set {found}")
    return problems


def terms(message: str) -> str:
    """Return `message` with each deployment variable it names replaced by the fleet field.

    A problem that `deploy.inputs()` finds in the variables then names what to change in the file.
    """

    def one(match: re.Match[str]) -> str:
        found = replacement(match[0])
        if found is None or found.startswith(_FIELDLESS):
            return match[0]
        return found.split(". ")[0].split(", ")[0]

    return fleet_resource.VARIABLE.sub(one, message)


# Reading files.


class EnvFileRefused(InputError):
    """`--fleet` named an `.env`: each problem names a variable and the field replacing it."""


def parse_env(text: str, source: str = ".env") -> dict[str, str]:
    """Return the variables of an `.env` as the shell's `set -a; . ./.env` would set them.

    It reads files of `NAME=value` lines with shell quoting and expands nothing.
    """
    values: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        try:
            words = shlex.split(line, comments=True)
        except ValueError as error:
            raise ValueError(f"{source} line {number}: {error}") from None
        if words[:1] == ["export"]:
            words = words[1:]
        if not words:
            continue
        name, separator, value = words[0].partition("=")
        if len(words) != 1 or not separator or not ENV_NAME.fullmatch(name):
            raise ValueError(f"{source} line {number}: expected NAME=value")
        values[name] = value
    return values


def read_document(path: Path) -> dict[str, Any]:
    """Return the fleet document in `path`.

    An `.env` is refused, naming the field that replaces each variable it sets. A file that is
    neither YAML nor an `.env` is refused with the line where the YAML parser stopped.
    """
    try:
        text = path.read_text()
    except UnicodeDecodeError:
        raise InputError([f"{path} is not a text file"]) from None
    malformed = ""
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as error:
        document = None
        mark = getattr(error, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark is not None else ""
        problem = getattr(error, "problem", None)
        malformed = f"{path} is not valid YAML{where}" + (f": {problem}" if problem else "")
    if isinstance(document, dict) and ("apiVersion" in document or "kind" in document):
        return document
    try:
        env = parse_env(text, str(path))
    except ValueError:
        env = {}
    if env:
        problems = retired(env) or [f"{path} sets no deployment variable"]
        raise EnvFileRefused(
            [
                f"{path} is an .env file, which narwhal deploy no longer reads; write a "
                f"{KIND} file: narwhal deploy init writes one from the hosts",
                *problems,
            ]
        )
    if malformed:
        raise InputError([malformed])
    raise InputError([f"{path} holds no {KIND}: give apiVersion {API_VERSION} and kind {KIND}"])


def check_document(document: Mapping[str, Any], *, target: str) -> list[str]:
    """Return what is wrong with a fleet document for `target`, field by field."""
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
    # The API server's rule of spec.slo: fleet-limits derives both targets or neither.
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
        # Kubernetes defaults the image to the chart's and pins the tree at discover.
        model = engines.get("model")
        if "image" not in engines:
            problems.append("set spec.engines.image")
        if isinstance(model, dict) and "treeSha256" not in model:
            problems.append("set spec.engines.model.treeSha256")
        problems.extend(
            f"spec.engines.{name} chooses Kubernetes nodes; on SSH hosts spec.ssh.hosts lists "
            "the engine hosts"
            for name in ("nodeCount", "nodeSelector", "tolerations")
            if name in engines
        )
        # discover places engines on hosts before it inspects them, so the fleet names each one.
        if "gpusPerEngine" in engines and "nodes" not in engines:
            problems.append(
                "spec.engines.gpusPerEngine needs spec.engines.nodes on SSH hosts: name each "
                "engine's host there, as narwhal deploy init --gpus-per-engine writes it"
            )
    if target == "ssh" and isinstance(spec, dict) and "reuseFrom" in spec:
        # A fleet UID names a controller's run directory; SSH hosts have none to name.
        problems.append(
            "spec.reuseFrom names an earlier Kubernetes fleet; on SSH hosts, pass --reuse-from "
            "with the earlier run directory"
        )
    return problems


def read_secrets(path: Path) -> dict[str, Any]:
    """Return the secrets file, after a check that it is a regular file that the user owns.

    Nobody else may read or write it.
    """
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
    # No message below quotes the file: a parser's error shows the line it stopped at, and a
    # key the file misplaces may be a secret's value.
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


# The fleet as the SSH target's variables.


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
    """The hosts of a fleet.

    It holds each host's destination, which is the destination variable of its first role (its
    `_PASSWORD` variable carries the host's password as discovery reads it). It also holds the
    fields that name each host that `spec.ssh.hosts` does not hold, as an engine's index into
    `spec.engines.nodes` or as the field's name.
    """

    destinations: dict[str, str] = field(default_factory=dict)
    variables: dict[str, str] = field(default_factory=dict)
    unknown: dict[str, list[int | str]] = field(default_factory=dict)

    def role(self, env: dict[str, str], name: str, host: str, where: int | str) -> None:
        if host not in self.destinations:
            self.unknown.setdefault(host, []).append(where)
            return
        env[name] = self.destinations[host]
        self.variables.setdefault(host, name)

    def problems(self) -> list[str]:
        """Return one problem for each host name that `spec.ssh.hosts` does not hold.

        It names the fields that name that host and the hosts that `spec.ssh.hosts` does hold.
        """
        held = ", ".join(self.destinations)
        holds = f"which holds {held}" if held else "which holds no host"
        return [
            f"{_naming(fields)}: {host} is no host of spec.ssh.hosts, {holds}"
            for host, fields in self.unknown.items()
        ]


def _naming(fields: Sequence[int | str]) -> str:
    """Return the fields that name one host, with the engines' indices folded into runs.

    The result looks like `spec.engines.nodes[0..7].node, spec.ssh.router.host`.
    """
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
    return replacement(name) or name


# The port `narwhal-witness` listens on, at its host's address.
WITNESS_PORT = 8470


def witness_address(
    ssh: Mapping[str, Any], nodes: Sequence[Mapping[str, Any]], destinations: Mapping[str, str]
) -> str:
    """Return the address the witness binds and both routers reach, or "" when the spec has none.

    The witness runs on `lease.witnessHost`, else on the load balancer's host, which is the
    primary router's host unless the spec names another. The primary router's host is engine 1's
    host unless the spec names another. The address is that of a router or of the load balancer on
    the same host, as their URLs give it. If neither is on that host, it is the host part of the
    host's SSH destination. Raise ValueError for a destination whose IPv6 address lacks brackets,
    which gives no host part.
    """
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
    """Return what sets the variable that a `spec.engines.launch` entry names.

    The setter is the field that sets the variable in this fleet, the stage input that reads the
    variable from another field, or the rule that refuses credentials and the runner's own
    variables. The result is None for a name of the launch policy.
    """
    field = replacement(name)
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
    """Return the deployment variables the SSH target reads, from a checked fleet document.

    It also reads the secrets and the release manifest that `spec.release` pins. The manifest's
    images replace the images that the fleet leaves out. Raise `InputError` naming each field that
    does not fit.
    """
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
        # The engines discover derives: every host that may run engines, as the layout
        # places them.
        nodes = [{"node": serving[index]} for index in topology.placement(len(serving))]
    env: dict[str, str] = {}

    # Hosts and roles, in the order discovery assigns them to hosts.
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
    # Stages, logs and notes name each host as the fleet file does.
    env["NARWHAL_SSH_HOST_NAMES"] = json.dumps(
        {destination: name for name, destination in hosts.destinations.items()}, sort_keys=True
    )
    problems.extend(hosts.problems())
    unused = sorted(set(hosts.destinations) - set(hosts.variables))
    # A host that the fleet names nowhere may be the host that a misspelt name meant. So the
    # check reports it only when every name is a host's.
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
        ("targetsUrl", "NARWHAL_TARGETS_URL"),
    ):
        _put(env, name, monitoring, key)
    # A single router runs no HAProxy, so the image's default applies to a router pair only.
    if "haproxy" in _block(raw_spec, "images") or "standby" in ssh:
        images = {**release_manifest.image_defaults(release), **_block(spec, "images")}
        _put(env, "NARWHAL_HAPROXY_IMAGE", images, "haproxy")
        # The images stage pulls every image a host runs from the release manifest.
        if release is not None and images["haproxy"] != release.reference("haproxy"):
            problems.append(
                f"spec.images.haproxy is {images['haproxy']}, but release {release.version} "
                f"pins HAProxy {release.reference('haproxy')}; SSH hosts run the release's "
                "HAProxy, so remove spec.images.haproxy or pin the release that names it"
            )

    # The engines' host paths and addresses.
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

    # The model and image every engine serves.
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
        # The token stays out of every NARWHAL_ variable, each of which is a run input.
        env[model_fetch.TOKEN_ENV] = MODEL_TOKEN_VARIABLE
        env[MODEL_TOKEN_VARIABLE] = str(secrets[MODEL_TOKEN])

    # Each engine's interface, RDMA port and ports: its own, else the fleet's, else a default.
    shared_ports = _block(engines, "ports")
    for key, name in PORT_FIELDS:
        _put(env, f"NARWHAL_{name}", shared_ports, key)
    _put(env, "NARWHAL_FABRIC_INTERFACE", engines, "fabricInterface")
    rdma = _block(engines, "rdma")
    _put(env, "NARWHAL_RDMA_GID_INDEX", rdma, "gidIndex")
    _put(env, "NARWHAL_RDMA_ROCE_MODE", rdma, "roceMode")
    _put(env, fleet_resource.GPUS_PER_ENGINE_ENV, engines, "gpusPerEngine")
    problems.extend(fleet_resource.gpu_ids_problems(engines))
    for n, node in enumerate(nodes, start=1):
        prefix = f"NARWHAL_NODE_{n}_"
        _put(env, prefix + "FABRIC_INTERFACE", node, "fabricInterface")
        node_rdma = _block(node, "rdma")
        _put(env, prefix + "RDMA_GID_INDEX", node_rdma, "gidIndex")
        _put(env, prefix + "RDMA_ROCE_MODE", node_rdma, "roceMode")
        ports = _block(node, "ports")
        defaults = fleet_resource.default_ports(n)
        for key, name in PORT_FIELDS:
            if key in ports:
                env[prefix + name] = _text(ports[key])
            elif key not in shared_ports:
                env[prefix + name] = _text(defaults[key])

    # The stage inputs both targets share.
    slo = _block(spec, "slo")
    for name, key in zip(SLO, ("ttftS", "tpotS", "routerOverheadS"), strict=True):
        _put(env, name, slo, key)
    _put(env, MARGIN, spec, "firstTokenMarginS")
    env.update(router_settings.env(spec))
    profiling = _block(spec, "profiling")
    for name, key in zip(
        PROFILE,
        ("prefillLens", "decodeInputLens", "decodeConcurrency", "warmupRequests"),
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
        fabric.WORKLOAD,
        ("promptTokens", "handoffsPerS", "burst", "transferBudgetS", "headroom"),
        strict=True,
    ):
        _put(env, name, workload, key)
    _put(env, fabric.TEST_PORT, fabric_block, "testPort")
    timeouts = _block(spec, "timeouts")
    _put(env, fleet_resource.TIMEOUT_ENV, timeouts, "defaultSeconds")
    for stage, seconds in _block(timeouts, "stages").items():
        env[stage_timeout_env(stage)] = _text(seconds)

    # The launch policy, as discovery reads it, once every other field has set its variables.
    for item in engines.get("launch") or []:
        name = str(item.get("name", ""))
        owner = _launch_owner(name, env)
        if owner is not None:
            # `terms` keeps a name that follows "spec.engines.launch entry".
            problems.append(f"spec.engines.launch entry {name} is set by {owner}")
            continue
        env[name] = _text(item.get("value", ""))

    # The secrets.
    for key, name in SECRET_KEYS.items():
        if secrets.get(key):
            env[name] = str(secrets[key])
    for host, password in (secrets.get(PASSWORDS) or {}).items():
        if host not in hosts.destinations:
            problems.append(f"secrets file: {PASSWORDS}.{host} names no host of spec.ssh.hosts")
        elif password:
            env[hosts.variables.get(host, f"NARWHAL_{host}") + "_PASSWORD"] = str(password)

    controlled = sorted(
        name for name, value in env.items() if re.search(fleet_resource.CONTROL, value)
    )
    if controlled:
        problems.append(f"a control character reaches {', '.join(map(_where, controlled))}")
    if problems:
        raise InputError(list(dict.fromkeys(problems)))
    return env


@dataclass(frozen=True)
class Loaded:
    """A fleet file read for one target.

    The manifest is the one its `spec.release` pins.
    """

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
    """Read and check the fleet file at `path` for `target`, `ssh` or `kubernetes`.

    Return the variables that the target reads: `ssh_env`'s on SSH hosts, and the fleet
    controller's on Kubernetes, with the workstation's settings from `environ`. With `manifest`
    (as `plan` and `run` read the fleet), a fleet with `spec.release` reads the release manifest
    from `release_file` or `fetcher`. It must match the pin and, with `signed`, its signature.
    Raise `InputError` naming every problem by field.
    """
    document = read_document(path)
    problems = check_document(document, target=target)
    if problems:
        raise InputError(problems)
    # The secrets file is on this workstation, so it is read before the release manifest,
    # which may come over the network.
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
        from .kubernetes_cli import fleet_env, permissive

        settings = workstation(environ or {})
        found = fleet_env(document, settings, permissive([document]))
        return Loaded(path, document, found, found_manifest)
    return Loaded(path, document, ssh_env(document, secrets, found_manifest), found_manifest)


def workstation(environ: Mapping[str, str]) -> dict[str, str]:
    """Return the part of the workstation's environment `narwhal deploy` keeps.

    It is everything but the `NARWHAL_` variables, apart from those `WORKSTATION` names.
    """
    return {
        name: value
        for name, value in environ.items()
        if not name.startswith("NARWHAL_") or WORKSTATION_NAME.fullmatch(name)
    }


def generated(config: Path) -> dict[str, str]:
    """Return the variables that name the files `discover` generates under `config`.

    They serve the subcommands that run alone.
    """
    return {
        "NARWHAL_HOSTS": str(config / "hosts.local.json"),
        "NARWHAL_FLEET": str(config / "fleet.json"),
        "NARWHAL_LAUNCH_CONFIG": str(config / "engine-launch.local.json"),
    }
