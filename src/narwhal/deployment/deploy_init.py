"""`narwhal deploy init`: write a complete, commented NarwhalFleet file for SSH hosts.

It reads the release manifest of the installed Narwhal. It pulls the release's `narwhal-host` image
on each host and inspects the host from it: the GPUs, interfaces and HCAs, the model's `config.json`
and the checkpoint's tree digest, which every host must share. A model to fetch is fetched once into
the workstation cache that the `model` stage reads, which gives its digest. Every other value is a
documented starting value. `fleet-limits` derives the SLO targets from the measured fleet, so init
leaves them out. It generates the credentials into the secrets file that `spec.ssh.secretsFile`
names, beside the fleet. A Kubernetes fleet needs no init: the controller derives its nodes,
defaults its images and generates its Secrets.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shlex
import uuid
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path, PurePosixPath
from secrets import token_hex
from typing import Any
from urllib.parse import urlsplit

import narwhal

from ..backends import DEFAULT_BACKEND
from ..profiling.calibration import MIN_OUTPUT_TOKENS
from . import (
    discovery,
    fleet_resource,
    images,
    model_fetch,
    release_manifest,
    remote,
    topology,
)
from .hosts import SSH, Host, parallel, write_private
from .launch_engine import checkpoint
from .launch_engine.backend import engine_backend
from .launch_engine.plan import (
    DEFAULT_MODEL_DTYPE,
    MAX_DISCOVERED_CONTEXT,
    model_context_length,
    unloadable_dtype,
)
from .topology import PROBE, RDMA, SERVING_ENGINES, TCP, Engine, Machine, host_machine, layout

DOCS = "https://athrael-soju.github.io/Narwhal/"
FLEET_PAGE = DOCS + "deploy/NarwhalFleet/"
# The sources `--model` may name for the model stage to fetch.
FETCHED = ("hf://", "s3://")
# The starting values of Getting started.
PREFILL_LENS = (1024, 1300, 2300, 4096, 4300, 8192, 8300, 12300)
DECODE_INPUT_LENS = (512, 4096, 8192)
SHORT_CALIBRATION = 256
# Over ucx_tcp the KV of each prompt crosses TCP before its first token, so the first-token deadline
# grows with the longest calibration length. A fleet over ucx_tcp starts here.
TCP_CONTEXT = 8192
ROUTER_PORT = 8000
# HAProxy's port in front of a router pair, and the hosts a pair takes: the primary, the
# standby, and the witness and HAProxy on a third.
BALANCER_PORT = 8080
PAIR_HOSTS = 3
FLEET_NAME = "first-fleet"
# A fleet name: the fleet label of its series, and its run directory's name.
FLEET_LABEL = re.compile(r"[a-z0-9][a-z0-9_.-]{0,62}")
# The fleet file init writes, and plan and run read, by default.
FLEET_FILE = "narwhal-fleet.yaml"
# Below each host's home: the engines' run directory, which init creates, and the parent of a
# fetched model's directory, which the model stage creates.
HOST_ROOT = "narwhal"
RUNS, MODELS = "runs", "models"


@dataclass(frozen=True)
class Value:
    """One field init writes, its value, and where the value came from."""

    name: str
    value: Any
    source: str

    def row(self) -> dict[str, Any]:
        return {"name": self.name, "value": self.value, "source": self.source}


@dataclass
class Written:
    """What init wrote, for the command's output."""

    target: str
    out: Path
    secrets: Path
    secret_names: list[str]
    values: list[Value]
    notes: list[str]
    next_steps: list[str]
    # The fleet in a few labelled lines, for a terminal: hosts, engines, model and router.
    facts: list[tuple[str, str]] = field(default_factory=list)
    # The notes that `facts` already state.
    covered: list[str] = field(default_factory=list)
    # What the operator should act on before deploying, such as a router on a public address.
    warnings: list[str] = field(default_factory=list)

    def data(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "out": str(self.out),
            "secrets": {"file": str(self.secrets), "names": self.secret_names},
            "values": [value.row() for value in self.values],
            "notes": [*self.notes, *(f"warning: {warning}" for warning in self.warnings)],
            "next": self.next_steps,
        }


# The model.


@dataclass(frozen=True)
class Model:
    """The `--model` argument: a checkpoint directory or a source to fetch.

    A directory is one every engine host holds, at one absolute path. A source is the `hf://` or
    `s3://` source the model stage fetches.
    """

    directory: str | None
    fetch: str | None = None

    @classmethod
    def read(cls, argument: str | None) -> Model:
        if not argument:
            raise ValueError(
                "--model: name the checkpoint directory every engine host holds, or the hf:// "
                "or s3:// source to fetch"
            )
        if argument.startswith(FETCHED):
            # init pins the revision itself, so a stand-in checks only the source.
            env = {model_fetch.SOURCE_ENV: argument}
            if argument.startswith("hf://"):
                env[model_fetch.REVISION_ENV] = "0" * 40
            try:
                model_fetch.source(env)
            except ValueError as error:
                raise ValueError(f"--model {argument}: {error}") from None
            return cls(None, fetch=argument)
        path = PurePosixPath(argument)
        directory = path.parent if path.suffix == ".json" else path
        if not directory.is_absolute() or ":" in argument or "," in argument:
            raise ValueError(
                f"--model {argument}: give the checkpoint directory's absolute path on the "
                "engine hosts, without ':' or ','"
            )
        return cls(str(directory))

    @property
    def name(self) -> str:
        """Return the served model name.

        The name is the model directory's own name, or the last segment of the source to fetch.
        """
        if self.fetch is not None:
            return self.fetch.split("://", 1)[1].rstrip("/").rsplit("/", 1)[-1]
        return PurePosixPath(str(self.directory)).name


def context_length(
    config: Mapping[str, Any] | None, source: str, transport: str
) -> tuple[int, str]:
    """Return the engines' context and where it came from.

    The context is the model's declared context, at most the launch cap, and at most TCP_CONTEXT
    over ucx_tcp.
    """
    if config is not None:
        declared = model_context_length(dict(config))
        context = min(declared, MAX_DISCOVERED_CONTEXT)
        where = f"{source}: max_position_embeddings {declared}"
        if context < declared:
            where += f", capped at {MAX_DISCOVERED_CONTEXT}, the longest context init writes"
    else:
        context = MAX_DISCOVERED_CONTEXT
        where = "the longest context the launch discovers; give --model to read the model's own"
    if transport == TCP and context > TCP_CONTEXT:
        context = TCP_CONTEXT
        where += (
            f"; at most {TCP_CONTEXT} over ucx_tcp, where the KV of a long prompt crosses TCP "
            "before its first token"
        )
    return context, where


def calibration_lengths(context: int, shortfall: int = 0) -> list[int]:
    """Return the short, middle and longest calibration inputs.

    Each input leaves two output tokens within the engines' live context, `shortfall` tokens below
    `context`.
    """
    live = context - shortfall
    longest = live - MIN_OUTPUT_TOKENS
    return sorted({length for length in (SHORT_CALIBRATION, context // 2, longest) if length > 0})


def fitting(lengths: Sequence[int], context: int) -> list[int]:
    """Return the lengths below `context`, or half of it where none is."""
    return [length for length in lengths if length < context] or [max(1, context // 2)]


# The release.


@dataclass(frozen=True)
class Release:
    """The release manifest init pins: the installed Narwhal's, and its SHA-256."""

    manifest: release_manifest.Manifest
    sha256: str
    source: str


def resolve_release(
    version: str | None,
    path: Path | None,
    *,
    fetcher: Callable[[str], bytes] = release_manifest.fetch,
    signed: bool = False,
    bundle_fetcher: Callable[[str], bytes] = release_manifest.fetch_bundle,
) -> Release:
    """Return the manifest of release `version`, from its GitHub release or from `path`.

    `version` is the installed Narwhal's by default. The function refuses any other release, because
    the workstation and the hosts run one release. With `signed`, `release_manifest.verify` checks
    the bytes with the bundle beside `path`, or the release's bundle.
    """
    installed = narwhal.__version__
    if path is not None:
        data, source = path.read_bytes(), f"--release-manifest {path}"
    else:
        wanted = version or installed
        data = fetcher(wanted)
        source = f"the manifest of release {wanted} on its GitHub release"
    manifest = release_manifest.parse(data)
    if manifest.version != installed:
        raise ValueError(
            f"the release manifest is for {manifest.version}, but this Narwhal is {installed}; "
            f"install Narwhal {manifest.version} on this workstation, or deploy release "
            f"{installed}"
        )
    if signed:
        bundle = release_manifest.read_bundle(path, manifest.version, bundle_fetcher)
        release_manifest.verify(data, bundle, manifest.version)
    return Release(manifest, release_manifest.sha256(data), source)


# The hosts.


@dataclass(frozen=True)
class Inspected:
    """What init found on one host.

    It holds the probe's observations, the SSH user's home, and the checkpoint manifest of
    `--model`'s directory when the host holds its config.json.
    """

    observed: dict[str, Any]
    home: str
    checkpoint: dict[str, Any] | None


# Each host's home, after its run directory exists.
_HOME = "narwhal-home "


def prepare_script(release: Release) -> str:
    """Return the host script that prepares a host for inspection.

    The script pulls the release's host image and checks its ID, creates the engines' run directory,
    and prints the SSH user's home.
    """
    wanted = {release_manifest.HOST: release.manifest.images[release_manifest.HOST]}
    runs = shlex.quote(f"{HOST_ROOT}/{RUNS}")
    return (
        images.pull_script(wanted)
        + f"cd\n(umask 077 && mkdir -p {runs})\nprintf '{_HOME}%s\\n' \"$(pwd)\"\n"
    )


def inspect_hosts(
    env: Mapping[str, str],
    hosts: Sequence[Host],
    model_dir: str | None,
    logs: Path,
    release: Release,
    step: Callable[[str], None] = lambda _: None,
) -> dict[str, Inspected]:
    """Inspect each host from the release's host image, and return the findings by host ID.

    Each host first pulls the image. A host that holds the config.json of `model_dir` also has its
    checkpoint hashed. `step` hears what is under way.
    """
    ssh = SSH(env, logs)
    names = ", ".join(host.id for host in hosts)
    wanted = {release_manifest.HOST: release.manifest.images[release_manifest.HOST]}

    def prepare(host: Host) -> tuple[str, str]:
        output = ssh.run(host, "discover", "pull the release's host image", prepare_script(release))
        platform, found = images.found_images(output)
        images.check(host, platform, found, wanted)
        home = next(
            (line[len(_HOME) :] for line in output.splitlines() if line.startswith(_HOME)), ""
        )
        if not home.startswith("/"):
            raise ValueError(f"{host.id}: the host reported no home directory")
        return found[release_manifest.HOST], home

    step(f"Pulling the release's host image on {names}")
    prepared = {host.id: found for host, found in parallel(ssh, prepare, list(hosts), 6)}
    paths = (model_dir,) if model_dir else ()
    shell = remote.ImageShell(
        ssh,
        lambda host: remote.Container(prepared[host.id][0], images.DEPLOY_ROOT, paths, gpus="auto"),
    )
    argument = shlex.quote(json.dumps({"model_dir": model_dir or ""}))
    probe_script = "python3 -c " + shlex.quote(PROBE) + " " + argument
    checkpoint_script = "python3 -c " + shlex.quote(Path(checkpoint.__file__).read_text())
    payload = logs / "checkpoint-inputs.json"
    write_private(payload, json.dumps({"model_dir": model_dir or ""}).encode())

    def probe(host: Host) -> Inspected:
        found: dict[str, Any] = json.loads(
            shell.run(host, "discover", "inspect GPUs, interfaces and HCAs for init", probe_script)
        )
        manifest = None
        if model_dir and found.get("model") is not None:
            step(f"Hashing the checkpoint at {model_dir} on {names}")
            manifest = json.loads(
                shell.run(
                    host,
                    "discover",
                    "hash the checkpoint files",
                    checkpoint_script,
                    payload=payload,
                    reason=checkpoint.FAILURE,
                )
            )
        return Inspected(found, prepared[host.id][1], manifest)

    step(f"Inspecting {names}: GPUs, interfaces and the checkpoint")
    return {host.id: found for host, found in parallel(shell, probe, list(hosts), 6)}


# The derivation: what the machines and the model give, apart from any file format.


@dataclass
class Derivation:
    """Every value init derives for a fleet, with its source, before any emitter writes it."""

    machines: list[Machine]
    engines: list[Engine]
    layout: str
    transport: str
    context: int
    context_source: str
    backend: str
    model: Model
    notes: list[str] = field(default_factory=list)
    # Where the checkpoint's dtype came from, when the engines do not load it and the fleet
    # names DEFAULT_MODEL_DTYPE in its place.
    dtype_source: str = ""
    # Each machine's SSH destination and its SSH user's home.
    destinations: list[str] = field(default_factory=list)
    homes: list[str] = field(default_factory=list)
    # Why the engines use `transport`: --transport, or the rule discover derives it by.
    transport_source: str = ""
    # The option that placed the engines, when the fleet names each one in spec.engines.nodes
    # in place of the engines discover derives.
    placed: str = ""
    # The note that says where the engines run and how they send KV.
    layout_note: str = ""
    release: Release | None = None
    # The checkpoint's tree digest and where it came from, and for a hf:// source the commit.
    tree: str = ""
    tree_source: str = ""
    revision: str | None = None
    # The secrets init writes besides the credentials it generates, such as the model token.
    secrets: dict[str, str] = field(default_factory=dict)
    # The fleet's name: its series' fleet label and its run directory's name.
    name: str = ""
    # Whether the fleet runs a router pair, from --router-pair.
    router_pair: bool = False
    # Each host of --hosts in order, as (machine, SSH destination, whether it runs engines).
    # A host whose inspection found no GPU runs none, only a router, HAProxy or the witness.
    hosts: list[tuple[Machine, str, bool]] = field(default_factory=list)
    # The interface that --interface names, where the routers, engines and sidecars serve.
    interface: str = ""

    @property
    def calibration(self) -> list[int]:
        return calibration_lengths(self.context, engine_backend(self.backend).context_shortfall)

    @property
    def rdma(self) -> bool:
        return self.transport == RDMA

    def nodes(self) -> dict[str, str]:
        return {f"engine-{e.n}": self.machines[e.machine].name for e in self.engines}


def _derive(
    machines: list[Machine],
    *,
    model: Model,
    config: Mapping[str, Any] | None,
    config_source: str,
    backend: str,
    notes: list[str],
    transport: str | None = None,
    lacking: Callable[[Machine], str] = topology.no_hca,
    gpus_per_engine: int | None = None,
) -> Derivation:
    """Return the layout `discover` derives from `machines`, and the context the transport allows.

    `transport` comes from --transport, else discover derives one, and `lacking` says which machine
    cannot send KV over ucx_rdma. With `gpus_per_engine`, from --gpus-per-engine, the engines are
    placed so that each takes that many GPUs, and the fleet names each one.
    """
    if gpus_per_engine is None:
        engines, why = layout(machines, node_loss=False)
    else:
        try:
            engines, why = topology.layout_by_gpus(machines, gpus_per_engine)
        except ValueError as error:
            raise ValueError(f"--gpus-per-engine {gpus_per_engine}: {error}") from None
    reason = "--transport"
    if transport is None:
        transport, reason = topology.transport({}, machines, engines, lacking=lacking)
    context, source = context_length(config, config_source, transport)
    derived = Derivation(machines, engines, why, transport, context, source, backend, model, notes)
    derived.transport_source = reason
    found = unloadable_dtype(config) if config is not None else None
    if found is not None:
        derived.dtype_source = (
            f"{config_source}: dtype {found}, which the engines do not load as it is"
        )
        notes.append(
            f"The model's dtype {found} is one the engines do not load, so the "
            f"spec.engines.launch entry NARWHAL_MODEL_DTYPE is {DEFAULT_MODEL_DTYPE}: set it "
            "to float16 to serve in float16"
        )
    if gpus_per_engine is None:
        derived.layout_note = (
            f"discover derives the engines from the hosts: {why}; "
            f"they send KV over {transport}: {reason}. Set spec.engines.nodes, or a "
            "NARWHAL_NODE_<n>_ launch entry, only to override a derived value"
        )
    else:
        derived.placed = f"--gpus-per-engine {gpus_per_engine}"
        derived.layout_note = (
            f"spec.engines.nodes places {why}; they send KV over {transport}: {reason}"
        )
    derived.notes.append(derived.layout_note)
    return derived


def _same_tree(inventory: Sequence[Host], found: Mapping[str, Inspected], directory: str) -> str:
    """Return the tree digest every host's checkpoint at `directory` shares.

    When the hosts differ, return the first file that differs from the first host's.
    """
    first = inventory[0]
    baseline = found[first.id].checkpoint
    assert baseline is not None
    files = {row["path"]: row for row in baseline["files"]}
    for host in inventory[1:]:
        manifest = found[host.id].checkpoint
        assert manifest is not None
        if manifest["model_tree_sha256"] == baseline["model_tree_sha256"]:
            continue
        theirs = {row["path"]: row for row in manifest["files"]}
        differing = next(
            (p for p in sorted(files.keys() | theirs.keys()) if files.get(p) != theirs.get(p)),
            "<manifest digest>",
        )
        raise ValueError(
            f"--model {directory}: the checkpoint on {host.id} differs from {first.id}'s at "
            f"{differing}; copy one checkpoint to every engine host"
        )
    return str(baseline["model_tree_sha256"])


def fetch_model(
    model: Model,
    token: str | None,
    cache: Path,
    *,
    revision: str | None = None,
    announce: Callable[[str], None] = print,
) -> tuple[str, str | None, dict[str, Any] | None]:
    """Fetch `model`'s source into the workstation cache that the model stage reads.

    Return the tree digest, the commit of a hf:// source, and the tree's config.json when it holds
    one. The commit is `main`'s unless `revision` names one.
    """
    assert model.fetch is not None
    location = model.fetch.split("://", 1)[1].rstrip("/")
    env = {model_fetch.SOURCE_ENV: model.fetch}
    if model.fetch.startswith("hf://"):
        revision = revision or model_fetch.hub_head(location, token)
        env[model_fetch.REVISION_ENV] = revision
    found = model_fetch.source(env)
    assert found is not None
    tree, manifest = model_fetch.fetch(found, token, cache.resolve(), None, announce=announce)
    config_path = tree / "config.json"
    config = json.loads(config_path.read_text()) if config_path.is_file() else None
    return (
        str(manifest["model_tree_sha256"]),
        revision,
        config if isinstance(config, dict) else None,
    )


def derive_ssh(
    hosts: Sequence[str],
    model_argument: str | None,
    logs: Path,
    *,
    known_hosts: str,
    release: Release,
    jump: str | None = None,
    backend: str = "",
    transport: str | None = None,
    model_token: str | None = None,
    cache: Path = Path(model_fetch.DEFAULT_CACHE),
    gpus_per_engine: int | None = None,
    interface: str | None = None,
    step: Callable[[str], None] = lambda _: None,
) -> Derivation:
    """Derive a fleet from the SSH hosts.

    The hosts are reached through the known-hosts file and the optional jump host, as the stages do,
    and inspected from the release's host image. `transport`, from --transport, replaces the
    transport that discover derives from the hosts' HCAs. `gpus_per_engine`, from --gpus-per-engine,
    replaces the engines that discover derives from the hosts. `interface`, from --interface,
    replaces the default route's interface as the one every host serves on.
    """
    destinations = _split(hosts)
    if not destinations:
        raise ValueError("--hosts: name each engine host's SSH destination, such as deploy@host-a")
    model = Model.read(model_argument)
    probe_env = {"NARWHAL_SSH_KNOWN_HOSTS": known_hosts}
    if jump:
        probe_env["NARWHAL_SSH_JUMP"] = jump
    probe_env.update({f"NARWHAL_NODE_{n}_SSH": d for n, d in enumerate(destinations, start=1)})
    inventory = discovery.derive_hosts(probe_env)
    found = inspect_hosts(probe_env, inventory, model.directory, logs, release, step)
    every = inventory
    # A host with no GPU runs no engine. A host whose GPUs the probe failed to read is refused.
    inventory = [host for host in every if not topology.without_gpus(found[host.id].observed)]
    if not inventory:
        raise ValueError(
            "none of --hosts has a GPU for an engine: "
            + ", ".join(host.id for host in every)
            + " show no GPU device node, /dev/nvidiactl or /dev/kfd"
        )
    machines = [host_machine(host.id, found[host.id].observed, True) for host in inventory]
    products = {machine.product for machine in machines}
    if len(products) > 1:
        raise ValueError(
            "the engines need one GPU product; the hosts have "
            + "; ".join(f"{m.label}: {m.product}" for m in machines)
        )
    notes = [f"Private command logs: {logs}"]
    missing = [m.label for m in machines if m.hca is None]
    if transport == RDMA and missing:
        raise ValueError(
            f"--transport {RDMA}: {', '.join(missing)} has no ACTIVE HCA port with a verbs "
            "device, which ucx_rdma needs"
        )
    revision = None
    if model.directory is not None:
        lacking = [host.id for host in inventory if found[host.id].observed.get("model") is None]
        if lacking:
            raise ValueError(
                f"--model {model.directory}: {', '.join(lacking)} holds no config.json there; "
                "copy the checkpoint to every engine host, or give the hf:// or s3:// source "
                "the model stage fetches"
            )
        config = found[inventory[0].id].observed["model"]
        source = f"{model.directory}/config.json on {inventory[0].id}"
        tree = _same_tree(inventory, found, model.directory)
        tree_source = f"the checkpoint at {model.directory}, the same on every engine host"
    else:
        step(f"Fetching {model.fetch}")
        tree, revision, config = fetch_model(model, model_token, cache)
        source = f"config.json of the tree fetched from {model.fetch}"
        tree_source = (
            f"the tree fetched from {model.fetch} into {cache}, which the model stage reads"
        )
        if config is None:
            source = ""
    derived = _derive(
        machines,
        model=model,
        config=config,
        config_source=source,
        backend=backend,
        notes=notes,
        transport=transport,
        gpus_per_engine=gpus_per_engine,
    )
    if derived.transport != RDMA:
        for machine, host in zip(machines, inventory, strict=True):
            topology.network(machine, found[host.id].observed, False)
    derived.destinations = [probe_env[host.ssh_env] for host in inventory]
    derived.homes = [found[host.id].home for host in inventory]
    engine_machines = {host.id: machine for host, machine in zip(inventory, machines, strict=True)}
    for host in every:
        machine = engine_machines.get(host.id) or topology.network(
            Machine(host.id, host.id, []), found[host.id].observed, False
        )
        derived.hosts.append((machine, probe_env[host.ssh_env], host.id in engine_machines))
        if host.id not in engine_machines:
            derived.notes.append(
                f"{host.id} has no GPU, so it runs no engine; spec.ssh.hosts marks it "
                "engines: false"
            )
    if interface:
        _serve_on(derived, interface)
    derived.release = release
    derived.tree, derived.tree_source, derived.revision = tree, tree_source, revision
    if model_token:
        derived.secrets[MODEL_TOKEN_KEY] = model_token
    return derived


def _serve_on(derived: Derivation, interface: str) -> None:
    """Give each host of `derived` the address of `interface` to serve on, from --interface.

    Each host must hold one global address on it, of its default route's IP version where it
    holds both. Over ucx_rdma an engine host's KV takes the interface's HCA port, so the interface
    needs an ACTIVE one with a verbs device.
    """
    problems = []
    for machine, _, engines in derived.hosts:
        names = {found.get("ifname") for found in machine.observed.get("interfaces") or []}
        address = topology.interface_address(machine.observed, interface)
        if interface not in names:
            problems.append(f"{machine.label} has no interface {interface}")
        elif not address:
            problems.append(
                f"{interface} on {machine.label} holds no global address, or several of one IP "
                "version"
            )
        elif derived.rdma and engines and not topology.interface_port(machine.observed, interface):
            problems.append(
                f"{interface} on {machine.label} has no ACTIVE HCA port with a verbs device, "
                f"which the engines' KV over {RDMA} takes; give --transport {TCP}, or name the "
                "interface of an HCA port"
            )
        machine.route_address = address
    if problems:
        raise ValueError(f"--interface {interface}: " + "; ".join(problems))
    derived.interface = interface


def _address_source(derived: Derivation, machine: Machine, port: int) -> str:
    """Return the source of the URL at port `port` on `machine` that init writes."""
    if derived.interface:
        return f"--interface: the address of {derived.interface} on {machine.label}, port {port}"
    return f"discovery: the default route's address on {machine.label}, port {port}"


def _split(hosts: Sequence[str]) -> list[str]:
    found = [part.strip() for entry in hosts for part in entry.split(",") if part.strip()]
    if len(set(found)) != len(found):
        raise ValueError("--hosts names a host more than once")
    return found


# The emitter: a NarwhalFleet, with a comment on each field init set.


class _Tree:
    """A fleet spec under construction, with a comment and a `Value` for each field set."""

    def __init__(self, prefix: tuple[Any, ...] = ()) -> None:
        self.root: dict[str, Any] = {}
        self.comments: dict[tuple[Any, ...], list[str]] = {}
        self.values: list[Value] = []
        self.prefix = prefix

    def note(self, path: tuple[Any, ...], *lines: str) -> None:
        self.comments.setdefault((*self.prefix, *path), []).extend(lines)

    def _place(self, path: tuple[Any, ...], value: Any) -> None:
        node: Any = self.root
        for key, following in pairwise(path):
            empty: Any = [] if isinstance(following, int) else {}
            if isinstance(node, list):
                while len(node) <= key:
                    node.append(empty)
                node = node[key]
            else:
                node = node.setdefault(key, empty)
        if isinstance(node, list):
            node.append(value)
        else:
            node[path[-1]] = value

    def put(self, path: tuple[Any, ...], value: Any, source: str) -> None:
        self._place(path, value)
        self.note(path, f"From: {source}")
        self.values.append(Value(_dotted((*self.prefix, *path)), value, source))

    def launch(self, name: str, value: Any, source: str) -> None:
        """Return an `engines.launch` entry, with its value's comment."""
        entries = self.root.setdefault("engines", {}).setdefault("launch", [])
        path = ("engines", "launch", len(entries))
        self._place(path, {"name": name, "value": str(value)})
        self.note(path, f"From: {source}")
        dotted = _dotted((*self.prefix, "engines", "launch"))
        self.values.append(Value(f"{dotted} entry {name}", value, source))


def _dotted(path: Sequence[Any]) -> str:
    text = ""
    for key in path:
        text += f"[{key}]" if isinstance(key, int) else (f".{key}" if text else str(key))
    return text


def _flat(value: Any) -> bool:
    if isinstance(value, dict):
        return not value
    if isinstance(value, list):
        return all(not isinstance(item, (dict, list)) for item in value)
    return True


def yaml_lines(
    node: Mapping[str, Any], comments: Mapping[tuple[Any, ...], list[str]], path: tuple = ()
) -> list[str]:
    """Return `node` as block YAML, with the comment lines of each path above it.

    Each scalar is in its JSON form, which YAML reads unchanged.
    """
    lines: list[str] = []
    for key, value in node.items():
        here = (*path, key)
        lines += [f"# {line}" for line in comments.get(here, [])]
        if _flat(value):
            lines.append(f"{key}: {json.dumps(value)}")
            continue
        lines.append(f"{key}:")
        if isinstance(value, dict):
            lines += ["  " + line for line in yaml_lines(value, comments, here)]
            continue
        for index, item in enumerate(value):
            item_path = (*here, index)
            lines += [f"  # {line}" for line in comments.get(item_path, [])]
            if not isinstance(item, dict):
                lines.append(f"  - {json.dumps(item)}")
                continue
            inner = yaml_lines(item, comments, item_path)
            first = next(i for i, line in enumerate(inner) if not line.startswith("#"))
            lines += [f"  {line}" for line in inner[:first]]
            lines.append(f"  - {inner[first]}")
            lines += [f"    {line}" for line in inner[first + 1 :]]
    return lines


STARTING = "documented starting value"


def fleet_spec(derived: Derivation) -> _Tree:
    """Return the fleet spec of `derived`.

    The spec holds every derived value with its source and each starting value Getting started
    gives. The engines take the default ports, and the `ssh` section, which `ssh_section` writes,
    holds the hosts and credentials.
    """
    tree = _Tree(("spec",))
    release = derived.release
    assert release is not None
    backend = derived.backend or DEFAULT_BACKEND
    tested = release.manifest.engines.get(backend)
    if tested is None:
        raise ValueError(
            f"release {release.manifest.version} pins no engine image for backend {backend}; "
            f"give --backend one of {', '.join(sorted(release.manifest.engines)) or 'none'}"
        )
    tree.put(
        ("engines", "image"),
        tested.reference,
        f"the release manifest's tested {backend} engine image",
    )
    model = derived.model
    named = (
        "the last segment of the --model source" if model.fetch else "the --model directory's name"
    )
    tree.put(("engines", "model", "name"), model.name, named)
    tree.put(("engines", "model", "treeSha256"), derived.tree, derived.tree_source)
    if model.fetch:
        tree.put(
            ("engines", "model", "fetch", "source"),
            model.fetch,
            "--model; the model stage copies the fetched tree to each engine host",
        )
        if derived.revision:
            tree.put(
                ("engines", "model", "fetch", "revision"),
                derived.revision,
                "the commit main named when init fetched the tree; a branch can move",
            )
    if derived.placed:
        tree.put(("engines", "gpusPerEngine"), len(derived.engines[0].gpu_ids), derived.placed)
        # Each engine by name, in role order, in place of the engines discover derives.
        for index, engine in enumerate(derived.engines):
            host = derived.machines[engine.machine]
            share = len(engine.gpu_ids)
            tree.put(
                ("engines", "nodes", index, "node"),
                host.name,
                f"{derived.placed}: engine-{engine.n} takes {share} of the "
                f"{len(host.gpus)} GPUs of {host.label}",
            )
    if derived.interface:
        tree.put(
            ("engines", "fabricInterface"),
            derived.interface,
            "--interface: discover gives each engine and its sidecar this interface's address "
            "on its host",
        )
    if derived.backend:
        tree.launch("NARWHAL_ENGINE_BACKEND", derived.backend, "NARWHAL_ENGINE_BACKEND")
    if derived.transport_source == "--transport":
        tree.launch("NARWHAL_TRANSFER_TRANSPORT", derived.transport, "--transport")
    tree.launch("NARWHAL_CONTEXT_LENGTH", derived.context, derived.context_source)
    if derived.dtype_source:
        tree.launch("NARWHAL_MODEL_DTYPE", DEFAULT_MODEL_DTYPE, derived.dtype_source)
    for name, value in backend_launch_defaults(derived.backend or DEFAULT_BACKEND):
        tree.launch(name, value, f"{STARTING} for the {derived.backend or DEFAULT_BACKEND} backend")
    _run_settings(tree, derived)
    return tree


def backend_launch_defaults(name: str) -> tuple[tuple[str, str], ...]:
    """Return the launch entries `name`'s discovery requires that no host gives."""
    from ..backends import load

    return load(name).launch_defaults


def ssh_section(
    tree: _Tree,
    derived: Derivation,
    *,
    known_hosts: str,
    jump: str | None,
    secrets_file: Path,
) -> None:
    """Return `spec.ssh`, the section that describes the SSH deployment.

    It holds the hosts and their destinations, the router on engine 1's host, the release and the
    directories on the hosts.
    """
    machines = derived.machines
    here = ("ssh",)
    tree.put((*here, "knownHosts"), known_hosts, "--known-hosts, which init checked keys against")
    if jump:
        tree.put((*here, "jump"), jump, "--jump, which init connected through")
    tree.put((*here, "secretsFile"), str(secrets_file), "the secrets file init wrote, mode 0600")
    listed = derived.hosts or [
        (machine, destination, True)
        for machine, destination in zip(machines, derived.destinations, strict=True)
    ]
    for index, (machine, destination, engines) in enumerate(listed):
        tree.put((*here, "hosts", index, "name"), machine.name, "discovery's host ID")
        tree.put((*here, "hosts", index, "destination"), destination, "--hosts")
        if not engines:
            tree.put(
                (*here, "hosts", index, "engines"),
                False,
                "discovery: the host has no GPU, so it runs no engine",
            )
    router = machines[0]
    tree.note(
        (*here, "router"), f"From discovery: the router runs on {router.label}, engine 1's host."
    )
    if not router.route_address:
        raise ValueError(
            f"{router.label} has no default route, so init cannot name the router's address; "
            "give the host a default route"
        )
    tree.put(
        (*here, "router", "url"),
        f"http://{_url_host(router.route_address)}:{ROUTER_PORT}",
        _address_source(derived, router, ROUTER_PORT),
    )
    serving = {router.name}
    if derived.router_pair:
        held = Counter(derived.nodes().values())
        serving |= _router_pair(tree, derived, router, listed, held)
    # A host that runs no engine must run a router, HAProxy or the witness: `plan` refuses a
    # host of the fleet file that runs nothing.
    idle = [
        machine.label
        for machine, _, engines in listed
        if not engines and machine.name not in serving
    ]
    if idle:
        one = len(idle) == 1
        raise ValueError(
            f"{' and '.join(idle)} {'has' if one else 'have'} no GPU and "
            f"{'takes' if one else 'take'} no role: "
            + (
                "one host without GPUs runs HAProxy and the witness of the router pair; "
                if derived.router_pair
                else "with --router-pair, a host without GPUs runs HAProxy and the witness; "
            )
            + "leave out of --hosts a host the fleet does not use"
        )
    release = derived.release
    assert release is not None
    tree.put(("release", "version"), release.manifest.version, "the installed Narwhal's release")
    tree.put(("release", "manifestSha256"), release.sha256, f"the SHA-256 of {release.source}")
    _host_directories(tree, derived)
    tree.put(
        (*here, "monitoring", "fleetName"),
        derived.name or FLEET_NAME,
        ("--name" if derived.name else f"init's default without --name, {FLEET_NAME}")
        + ": the fleet label of every series, and the name of the fleet's run directory",
    )


def _pair_hosts(count: int) -> None:
    """Refuse `--router-pair` on fewer than PAIR_HOSTS hosts."""
    if count < PAIR_HOSTS:
        raise ValueError(
            f"--router-pair needs {PAIR_HOSTS} hosts or more, not {count}: the standby router "
            "takes one host besides the primary's, and the witness and HAProxy a third, since a "
            "witness on a router's host fails with it. Give another host, such as a small one "
            "without GPUs, or write spec.ssh.standby, spec.ssh.loadBalancer and spec.ssh.lease "
            "with a host of your own"
        )


def _router_pair(
    tree: _Tree,
    derived: Derivation,
    router: Machine,
    hosts: Sequence[tuple[Machine, str, bool]],
    engines: Mapping[str, int],
) -> set[str]:
    """Place the router pair, with `--router-pair`, and return the names of the two hosts it uses.

    The pair is a standby router on another host than the primary's, and HAProxy and the witness
    that grants the pair's lease on a third, so the routers survive the loss of either router host.
    HAProxy and the witness take the first host without engines where one is listed, else the
    third host. The standby takes the first host left. `engines` counts the engines of each host
    by name, which the note of the host losses the fleet survives reads.
    """
    _pair_hosts(len(hosts))
    others = [machine for machine, _, _ in hosts if machine.name != router.name]
    spare = [machine for machine, _, engines in hosts if not engines]
    balancer = spare[0] if spare else others[1]
    standby = next(machine for machine in others if machine.name != balancer.name)
    for machine in (standby, balancer):
        if not machine.route_address:
            raise ValueError(
                f"{machine.label} has no default route, so init cannot name its address for "
                "the router pair; give the host a default route"
            )
    here = ("ssh",)
    tree.note(
        (*here, "standby"),
        f"From --router-pair: the standby router runs on {standby.label}, and HAProxy and the "
        f"witness on {balancer.label}. "
        + _survival([machine for machine, _, _ in hosts], balancer, engines),
    )
    tree.put(
        (*here, "standby", "host"), standby.name, "--router-pair: a host besides the primary's"
    )
    tree.put(
        (*here, "standby", "url"),
        f"http://{_url_host(standby.route_address)}:{ROUTER_PORT}",
        _address_source(derived, standby, ROUTER_PORT),
    )
    tree.put(
        (*here, "loadBalancer", "host"),
        balancer.name,
        "--router-pair: a host that runs neither router"
        + (", and no engine" if balancer in spare else ""),
    )
    tree.put(
        (*here, "loadBalancer", "url"),
        f"http://{_url_host(balancer.route_address)}:{BALANCER_PORT}",
        _address_source(derived, balancer, BALANCER_PORT) + "; clients send requests here",
    )
    tree.put(
        (*here, "lease", "witnessHost"),
        balancer.name,
        "--router-pair: the load balancer's host, which runs neither router",
    )
    return {standby.name, balancer.name}


def _survival(hosts: Sequence[Machine], balancer: Machine, engines: Mapping[str, int]) -> str:
    """Return which single host losses a router pair's fleet survives.

    The fleet serves while HAProxy and the witness on `balancer`, a router and SERVING_ENGINES
    engines remain. The two routers run on two other hosts, so either router host's loss leaves one.
    """
    total = sum(engines.values())
    short = [
        machine.label
        for machine in hosts
        if machine.name != balancer.name and total - engines.get(machine.name, 0) < SERVING_ENGINES
    ]
    kept = [
        machine.label
        for machine in hosts
        if machine.name != balancer.name and machine.label not in short
    ]
    text = f"The fleet keeps serving through the loss of {' or '.join(kept) or 'no single host'}."
    if short:
        text += f" The loss of {' or '.join(short)} leaves fewer than {SERVING_ENGINES} engines."
    return text + f" The loss of {balancer.label} stops HAProxy and the witness."


def _host_directories(tree: _Tree, derived: Derivation) -> None:
    """Return the model and run directories.

    They are one path for every host when the SSH users share a home, else one for each engine,
    below its host's home.
    """
    model = derived.model

    def paths(home: str) -> dict[str, str]:
        found = {"runDir": f"{home}/{HOST_ROOT}/{RUNS}"}
        found["modelDir"] = model.directory or f"{home}/{HOST_ROOT}/{MODELS}/{model.name}"
        return found

    runs = f"the run directory init created below the SSH user's home, ~/{HOST_ROOT}/{RUNS}"
    sources = {
        "runDir": runs,
        "modelDir": (
            "--model: every engine host holds the checkpoint there"
            if model.directory
            else f"~/{HOST_ROOT}/{MODELS}/{model.name}, whose parent the model stage creates"
        ),
    }
    if len(set(derived.homes)) == 1:
        for key, value in paths(derived.homes[0]).items():
            tree.put(("ssh", key), value, sources[key])
        return
    for index, engine in enumerate(derived.engines):
        tree.put(("ssh", "engines", index, "engine"), engine.n, "discover's layout")
        for key, value in paths(derived.homes[engine.machine]).items():
            tree.put(
                ("ssh", "engines", index, key), value, sources[key] + "; the hosts' homes differ"
            )


def _url_host(address: str) -> str:
    return f"[{address}]" if ":" in address else address


def _run_settings(tree: _Tree, derived: Derivation) -> None:
    """Return the SLO, profiling, calibration and fabric settings.

    The SLO targets are left out, so fleet-limits derives them from preflight's own figures.
    """
    context = derived.context
    tree.note(
        ("slo",),
        "fleet-limits derives slo.ttftS and slo.tpotS from the measured fleet. Set both to fix "
        "them instead.",
    )
    tree.put(("slo", "routerOverheadS"), "0.05", STARTING + ". router-start measures it")
    tree.put(("firstTokenMarginS",), "0.1", STARTING)
    lengths = f"the documented starting lengths below the context of {context} tokens"
    half = f"half the context of {context} tokens, which no documented starting length is below"
    for name, starting in (("prefillLens", PREFILL_LENS), ("decodeInputLens", DECODE_INPUT_LENS)):
        note = lengths if min(starting) < context else half
        tree.put(("profiling", name), fitting(starting, context), note)
    tree.put(("profiling", "warmupRequests"), 2, STARTING)
    backend = engine_backend(derived.backend)
    live = (
        f"{backend.context_shortfall} tokens below it on {backend.label}"
        if backend.context_shortfall
        else f"the context itself on {backend.label}"
    )
    tree.put(
        ("calibration", "inputTokens"),
        derived.calibration,
        f"the context of {context} tokens: {SHORT_CALIBRATION}, half the context, and the "
        f"longest input that leaves {MIN_OUTPUT_TOKENS} output tokens within the live "
        f"context, {live}",
    )
    tree.put(("calibration", "samples"), 100, STARTING + ", the fewest preflight accepts")
    tree.put(("calibration", "observationTimeoutS"), "20", STARTING)
    for key, value in (
        ("promptTokens", 1024),
        ("handoffsPerS", "1"),
        ("burst", 1),
        ("transferBudgetS", "1"),
        ("headroom", "1.25"),
    ):
        tree.put(("fabric", "workload", key), value, STARTING)
    tree.put(("fabric", "testPort"), 5201, STARTING)


def fleet_text(tree: _Tree, namespace: str, header: Sequence[str]) -> str:
    """Return the fleet file: `header` as comments, then the NarwhalFleet."""
    metadata: dict[str, Any] = {"name": fleet_resource.NAME}
    if namespace:
        metadata["namespace"] = namespace
    document = {
        "apiVersion": fleet_resource.API_VERSION,
        "kind": fleet_resource.KIND,
        "metadata": metadata,
        "spec": tree.root,
    }
    lines = [*(f"# {line}" for line in header), "", *yaml_lines(document, tree.comments)]
    return "\n".join(lines) + "\n"


# The secrets.


def next_plan(out: Path, release_file: Path | None = None, unsigned: bool = False) -> str:
    """Return the plan command that checks the file init wrote.

    `plan` alone reads the default fleet file, and a release that is not on GitHub needs its
    manifest again, with `--skip-signature-check` when init skipped the check (`unsigned`).
    """
    command = "narwhal deploy plan"
    if out != Path(FLEET_FILE):
        command += f" --fleet {shlex.quote(str(out))}"
    if release_file is not None:
        command += f" --release-manifest {shlex.quote(str(release_file))}"
        if unsigned:
            command += " --skip-signature-check"
    return command


def secrets_path(out: Path) -> Path:
    """Where init writes the Secrets of the fleet at `out`."""
    return out.with_name(f"{out.stem}-secrets{out.suffix or '.yaml'}")


def _check_out(*paths: Path) -> None:
    for path in paths:
        if path.exists() or path.is_symlink():
            raise FileExistsError(f"{path} exists; init never overwrites a file")
        if not path.parent.is_dir():
            raise ValueError(f"{path}: create the directory {path.parent} first")


# The SSH target's secrets file: the keys `fleet_spec.SECRET_KEYS` reads.
ROUTER_TOKEN_KEY, ENGINE_KEY_KEY, MODEL_TOKEN_KEY = "routerToken", "engineKey", "modelToken"


def ssh_secrets_text(secrets: Mapping[str, str]) -> str:
    """Return the secrets file `spec.ssh.secretsFile` names, holding each generated secret."""
    lines = [
        "# The secrets of the fleet narwhal deploy init wrote. Keep this file at mode 0600.",
        "# routerToken is the routers' control token; engineKey, when present, the engine API",
        "# key, and modelToken the private model source's token. Add sshPasswords, a map from",
        "# a host's name to its SSH password, for a host that logs in with neither a key nor",
        "# the SSH agent.",
        *yaml_lines(dict(secrets), {}),
    ]
    return "\n".join(lines) + "\n"


def ssh_init(
    out: Path,
    hosts: Sequence[str],
    model: str | None,
    *,
    known_hosts: str,
    jump: str | None = None,
    engine_key: bool = False,
    backend: str = "",
    transport: str | None = None,
    release: str | None = None,
    release_file: Path | None = None,
    model_token_env: str | None = None,
    name: str | None = None,
    router_pair: bool = False,
    gpus_per_engine: int | None = None,
    interface: str | None = None,
    fetcher: Callable[[str], bytes] = release_manifest.fetch,
    signed: bool = False,
    step: Callable[[str], None] = lambda _: None,
) -> Written:
    """Derive a fleet from the SSH hosts and write it at `out`, with the secrets file beside it.

    The fleet holds `spec.ssh` and every value plan needs. Both files have mode 0600. With
    `signed`, the manifest's signature is checked before any host is reached. `step` hears what is
    under way, for a terminal that shows it.
    """
    secrets_file = secrets_path(out)
    _check_out(out, secrets_file)
    if name is not None and not FLEET_LABEL.fullmatch(name):
        raise ValueError(
            f"--name {name}: give lowercase letters, digits, '.', '_' or '-', at most 63, "
            "starting with a letter or digit"
        )
    if router_pair and len(given := _split(hosts)) < PAIR_HOSTS:
        # Refused before any host is reached.
        _pair_hosts(len(given))
    if not Path(known_hosts).is_file():
        raise ValueError(
            f"--known-hosts {known_hosts}: write the hosts' keys to this file first; init "
            "accepts only the host keys it holds"
        )
    token = None
    if model_token_env:
        token = os.environ.get(model_token_env)
        if not token:
            raise ValueError(f"--model-token-env {model_token_env} is unset or empty")
    step("Reading the release manifest")
    resolved = resolve_release(release, release_file, fetcher=fetcher, signed=signed)
    logs = Path("runs") / f"init-{uuid.uuid4().hex}"
    derived = derive_ssh(
        hosts,
        model,
        logs,
        known_hosts=known_hosts,
        release=resolved,
        jump=jump,
        backend=backend,
        transport=transport,
        model_token=token,
        gpus_per_engine=gpus_per_engine,
        interface=interface,
        step=step,
    )
    derived.name = name or ""
    derived.router_pair = router_pair
    tree = fleet_spec(derived)
    ssh_section(tree, derived, known_hosts=known_hosts, jump=jump, secrets_file=secrets_file)
    generated = {ROUTER_TOKEN_KEY: token_hex(32), **derived.secrets}
    if engine_key:
        generated[ENGINE_KEY_KEY] = token_hex(32)
    else:
        derived.notes.append(
            "The engines run without an API key; give --engine-key to generate one in the "
            "secrets file"
        )
    plan = next_plan(out, release_file, unsigned=release_file is not None and not signed)
    header = [
        "narwhal deploy init wrote this NarwhalFleet from the SSH hosts, inspected from the",
        f"release's host image. Check it with {plan}.",
        f"Its secrets are in {secrets_file}. Every field: {FLEET_PAGE}",
    ]
    write_private(secrets_file, ssh_secrets_text(generated).encode())
    write_private(out, fleet_text(tree, "", header).encode())
    written = Written(
        "ssh", out, secrets_file, sorted(generated), tree.values, derived.notes, [plan]
    )
    written.facts = _facts(derived, written)
    written.covered = [derived.layout_note]
    written.warnings = _exposure(derived, written)
    return written


def _valued(written: Written, name: str) -> str:
    """Return the value `written` holds for the field `name`, or nothing."""
    return next((str(value.value) for value in written.values if value.name == name), "")


def _facts(derived: Derivation, written: Written) -> list[tuple[str, str]]:
    """Return the fleet `written` holds in a few labelled lines.

    The lines cover its hosts and their GPUs, the engines and how they send KV, the model, the
    engine image, the router and the release.
    """
    hosts = ", ".join(
        f"{machine.name} ({len(machine.gpus)} {'GPU' if len(machine.gpus) == 1 else 'GPUs'})"
        if engines
        else f"{machine.name} (no GPU, no engine)"
        for machine, _, engines in derived.hosts
    )
    router = derived.machines[derived.engines[0].machine].name
    release = derived.release
    facts = [
        ("Hosts", hosts),
        ("Engines", f"{derived.layout}; KV over {derived.transport}"),
        ("Model", f"{derived.model.name}, context {derived.context} tokens"),
        ("Engine image", _valued(written, "spec.engines.image").partition("@")[0]),
        ("Router", f"{_valued(written, 'spec.ssh.router.url')} on {router}"),
        ("Release", release.manifest.version if release is not None else ""),
        (
            "Secrets",
            f"{written.secrets}, mode 0600: {', '.join(written.secret_names)}",
        ),
    ]
    return [(label, value) for label, value in facts if value]


def _exposure(derived: Derivation, written: Written) -> list[str]:
    """Return a warning when the router's address is a public one.

    Init takes the address from the interface that --interface names, else from the default route
    of engine 1's host.
    """
    url = _valued(written, "spec.ssh.router.url")
    try:
        address = ipaddress.ip_address(urlsplit(url).hostname or "")
    except ValueError:
        return []
    if not address.is_global:
        return []
    host = derived.machines[derived.engines[0].machine].name
    source = (
        f"{derived.interface}'s on {host}, which --interface names"
        if derived.interface
        else f"the default route's on {host}"
    )
    return [
        f"the router will serve on {address}, a public address: it is {source}, and discover "
        "gives the engines and sidecars the same interface. Unless a firewall closes it, anyone "
        "on the internet reaches them. To serve on another interface, remove "
        f"{written.out} and {written.secrets} and write them again with --interface and the "
        "interface's name"
    ]
