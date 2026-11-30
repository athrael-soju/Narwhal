"""`narwhal deploy init`: write a commented NarwhalFleet file for a first fleet.

It derives every value it can from read-only discovery of the SSH hosts or the cluster's nodes
and from the model's `config.json`, writes each documented starting value, and leaves a marked
placeholder, `placeholders.PLACEHOLDER`, for every value it cannot derive, such as the SLO
targets, paths on the hosts and digests. `plan` refuses each placeholder by name. It generates
the credentials and writes them beside the fleet: as Secret manifests for a cluster, and as the
secrets file `spec.ssh.secretsFile` names on SSH hosts.
"""

from __future__ import annotations

import base64
import json
import shlex
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from secrets import token_hex
from typing import Any

import narwhal

from ..profiling.calibration import MIN_OUTPUT_TOKENS
from ..runtime.kubernetes_api import NODE
from . import (
    discovery,
    fleet_resource,
    kubernetes_target,
    model_fetch,
    release_manifest,
    topology,
)
from .hosts import SSH, Host, parallel, write_private
from .launch_engine.backend import engine_backend
from .launch_engine.plan import MAX_DISCOVERED_CONTEXT, model_context_length
from .placeholders import PLACEHOLDER
from .topology import PROBE, RDMA, TCP, Engine, Machine, host_machine, layout, node_machines

DOCS = "https://athrael-soju.github.io/Narwhal/"
FLEET_PAGE = DOCS + "deploy/NarwhalFleet/"
# The sources `--model` may name for the model stage to fetch.
FETCHED = ("hf://", "s3://")
# The starting values of Getting started.
PREFILL_LENS = (1024, 1300, 2300, 4096, 4300, 8192, 8300, 12300)
DECODE_INPUT_LENS = (512, 4096, 8192)
SHORT_CALIBRATION = 256
# Over ucx_tcp the KV of each prompt crosses TCP before its first token, so the first-token
# deadline grows with the longest calibration length; a fleet over ucx_tcp starts here.
TCP_CONTEXT = 8192
ROUTER_PORT, BALANCER_PORT = 8000, 8080
FLEET_NAME = "first-fleet"
# The Secrets init generates, as the fleet names them.
API_KEY_SECRET = {"name": "engine-key-v1", "key": "key"}
CONTROL_TOKEN_SECRET = {"name": "router-token-v1", "key": "token"}


@dataclass(frozen=True)
class Value:
    """One input init writes: a variable or a fleet field, its value, and where the value came
    from or, for a placeholder, what to set it to."""

    name: str
    value: Any
    source: str

    @property
    def placeholder(self) -> bool:
        return self.value == PLACEHOLDER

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

    def data(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "out": str(self.out),
            "secrets": {"file": str(self.secrets), "names": self.secret_names},
            "values": [value.row() for value in self.values if not value.placeholder],
            "placeholders": [
                {"name": value.name, "set": value.source}
                for value in self.values
                if value.placeholder
            ],
            "notes": self.notes,
            "next": self.next_steps,
        }


# The model.


@dataclass(frozen=True)
class Model:
    """The `--model` argument: the model directory it names, and its configuration when the
    workstation can read it, or the `hf://` or `s3://` source the model stage fetches."""

    directory: str | None
    config: dict[str, Any] | None
    source: str
    fetch: str | None = None

    @classmethod
    def read(cls, argument: str | None) -> Model:
        if not argument:
            return cls(None, None, "")
        if argument.startswith(FETCHED):
            # The revision is the operator's to pin, so a stand-in checks only the source.
            env = {model_fetch.SOURCE_ENV: argument}
            if argument.startswith("hf://"):
                env[model_fetch.REVISION_ENV] = "0" * 40
            try:
                model_fetch.source(env)
            except ValueError as error:
                raise ValueError(f"--model {argument}: {error}") from None
            return cls(None, None, "", fetch=argument)
        path = Path(argument)
        directory = str(path.parent) if path.suffix == ".json" else str(path)
        config_path = path if path.suffix == ".json" else path / "config.json"
        if not config_path.is_file():
            return cls(directory, None, "")
        try:
            config = json.loads(config_path.read_text())
        except (OSError, ValueError) as error:
            raise ValueError(f"--model {argument}: {config_path} is not JSON: {error}") from None
        if not isinstance(config, dict):
            raise ValueError(f"--model {argument}: {config_path} holds no model configuration")
        return cls(directory, config, str(config_path))

    @property
    def name(self) -> str | None:
        """The served model name: the model directory's own name, or the last segment of the
        source to fetch."""
        if self.fetch is not None:
            return self.fetch.split("://", 1)[1].rstrip("/").rsplit("/", 1)[-1] or None
        if self.directory is None:
            return None
        name = Path(self.directory).name
        return name or None


def context_length(
    config: Mapping[str, Any] | None, source: str, transport: str
) -> tuple[int, str]:
    """The engines' context and where it came from: the model's declared context, at most the
    launch cap, and at most TCP_CONTEXT over ucx_tcp."""
    if config is not None:
        declared = model_context_length(dict(config))
        context = min(declared, MAX_DISCOVERED_CONTEXT)
        where = f"{source}: max_position_embeddings {declared}"
        if context < declared:
            where += f", at most {MAX_DISCOVERED_CONTEXT}, the longest the launch discovers"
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
    """Short, middle and longest calibration inputs that leave two output tokens within the
    engines' live context, `shortfall` tokens below `context`."""
    live = context - shortfall
    longest = live - MIN_OUTPUT_TOKENS
    return sorted({length for length in (SHORT_CALIBRATION, context // 2, longest) if length > 0})


def fitting(lengths: Sequence[int], context: int) -> list[int]:
    return [length for length in lengths if length < context]


# Discovery.


def inspect_hosts(
    env: Mapping[str, str], hosts: Sequence[Host], model_dir: str | None, logs: Path
) -> dict[str, dict[str, Any]]:
    """Run the read-only probe on each host and return what it found, by host ID."""
    ssh = SSH(env, logs)
    argument = shlex.quote(json.dumps({"model_dir": model_dir or ""}))
    script = "python3 -c " + shlex.quote(PROBE) + " " + argument

    def probe(host: Host) -> dict[str, Any]:
        found: dict[str, Any] = json.loads(
            ssh.run(host, "discover", "inspect GPUs, interfaces and HCAs for init", script)
        )
        return found

    return {host.id: found for host, found in parallel(ssh, probe, list(hosts), 6)}


def cluster_nodes(env: Mapping[str, str], logs: Path) -> list[dict[str, Any]]:
    """The cluster's Node objects, read with the workstation's kubectl."""
    cluster = kubernetes_target.KubectlCluster(
        {**env, kubernetes_target.NAMESPACE: env.get(kubernetes_target.NAMESPACE) or "default"},
        logs,
    )
    return cluster.list(NODE)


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
    # On SSH hosts: each machine's SSH destination, and the model directory when every host
    # holds the model's config.json there.
    destinations: list[str] = field(default_factory=list)
    model_dir: str | None = None
    # Why the engines use `transport`: --transport, or the rule discover derives it by.
    transport_source: str = ""
    # On Kubernetes, whether --hosts chose the nodes, which the fleet then names.
    chosen: bool = False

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
    node_loss: bool,
    model: Model,
    config: Mapping[str, Any] | None,
    config_source: str,
    backend: str,
    notes: list[str],
    transport: str | None = None,
    lacking: Callable[[Machine], str] = topology.no_hca,
) -> Derivation:
    """The layout `discover` derives from `machines`, and the context the transport allows:
    `transport` from --transport, else the one discover derives, as `lacking` says which
    machine cannot send KV over ucx_rdma."""
    engines, why = layout(machines, node_loss=node_loss)
    reason = "--transport"
    if transport is None:
        transport, reason = topology.transport({}, machines, engines, lacking=lacking)
    context, source = context_length(config, config_source, transport)
    derived = Derivation(machines, engines, why, transport, context, source, backend, model, notes)
    derived.transport_source = reason
    derived.notes.append(
        f"discover derives the engines from the {'nodes' if node_loss else 'hosts'}: {why}; "
        f"they send KV over {transport}: {reason}. Set spec.engines.nodes, or a "
        "NARWHAL_NODE_<n>_ launch entry, only to override a derived value"
    )
    return derived


def derive_kubernetes(
    env: Mapping[str, str],
    hosts: Sequence[str],
    model_argument: str | None,
    logs: Path,
    *,
    transport: str | None = None,
) -> Derivation:
    """Derive a fleet from the cluster's Node objects, read with the workstation's kubectl.
    `transport`, from --transport, replaces the one discover derives. init cannot inspect a
    node's HCAs, so it takes a node that offers an RDMA resource as one with an HCA."""
    model = Model.read(model_argument)
    machines, skipped = node_machines(cluster_nodes(env, logs), _split(hosts))
    notes = [f"Private command logs: {logs}", *(f"Skipped {line}" for line in skipped)]
    derived = _derive(
        machines,
        node_loss=True,
        model=model,
        config=model.config,
        config_source=model.source,
        backend=env.get("NARWHAL_ENGINE_BACKEND", ""),
        notes=notes,
        transport=transport,
        lacking=lambda machine: "" if machine.rdma_resource else "it offers no RDMA resource",
    )
    derived.chosen = bool(_split(hosts))
    if note := kubernetes_target.node_loss_note(derived.nodes()):
        derived.notes.append(note[0].upper() + note[1:])
    if model.fetch:
        derived.notes.append(
            f"The model stage fetches {model.fetch}; a private or gated source also needs "
            "spec.engines.model.fetch.tokenSecret, a Secret that holds its token. init reads no "
            "config.json from a source, so the context is not the model's own"
        )
    return derived


def derive_ssh(
    hosts: Sequence[str],
    model_argument: str | None,
    logs: Path,
    *,
    known_hosts: str,
    jump: str | None = None,
    backend: str = "",
    transport: str | None = None,
) -> Derivation:
    """Derive a fleet from read-only inspection of the SSH hosts, reached through the
    known-hosts file and the optional jump host, as the stages reach them. `transport`, from
    --transport, replaces the one discover derives from the hosts' HCAs."""
    destinations = _split(hosts)
    if not destinations:
        raise ValueError("--hosts: name each engine host's SSH destination, such as deploy@host-a")
    model = Model.read(model_argument)
    probe_env = {"NARWHAL_SSH_KNOWN_HOSTS": known_hosts}
    if jump:
        probe_env["NARWHAL_SSH_JUMP"] = jump
    probe_env.update({f"NARWHAL_NODE_{n}_SSH": d for n, d in enumerate(destinations, start=1)})
    inventory = discovery.derive_hosts(probe_env)
    observations = inspect_hosts(probe_env, inventory, model.directory, logs)
    machines = [host_machine(host.id, observations[host.id], True) for host in inventory]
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
    config, source = model.config, model.source
    found = [observations[host.id].get("model") for host in inventory]
    held = model.directory is not None and all(item is not None for item in found)
    if config is None and held:
        config = found[0]
        source = f"{model.directory}/config.json on {inventory[0].id}"
    derived = _derive(
        machines,
        node_loss=False,
        model=model,
        config=config,
        config_source=source,
        backend=backend,
        notes=notes,
        transport=transport,
    )
    if derived.transport != RDMA:
        for machine, host in zip(machines, inventory, strict=True):
            topology.network(machine, observations[host.id], False)
    derived.destinations = [probe_env[host.ssh_env] for host in inventory]
    derived.model_dir = model.directory if held else None
    if model.fetch:
        derived.notes.append(
            f"The model stage fetches {model.fetch} on the workstation and copies it to "
            "spec.ssh.modelDir on each engine host; a private or gated source also needs "
            "modelToken in the secrets file. init reads no config.json from a source, so the "
            "context is not the model's own"
        )
    return derived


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
        label = "Set" if value == PLACEHOLDER else "From"
        self.note(path, f"{label}: {source}")
        self.values.append(Value(_dotted((*self.prefix, *path)), value, source))

    def todo(self, path: tuple[Any, ...], what: str) -> None:
        self.put(path, PLACEHOLDER, what)

    def launch(self, name: str, value: Any, source: str) -> None:
        """An `engines.launch` entry; its comment and placeholder are its value's."""
        entries = self.root.setdefault("engines", {}).setdefault("launch", [])
        path = ("engines", "launch", len(entries))
        self._place(path, {"name": name, "value": str(value)})
        self.note(path, f"{'Set' if value == PLACEHOLDER else 'From'}: {source}")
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
    """`node` as block YAML, each scalar in its JSON form, which YAML reads unchanged, with
    the comment lines of each path above it."""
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


def fleet_spec(derived: Derivation, *, engine_key: bool, target: str = "kubernetes") -> _Tree:
    """The fleet spec of `derived` for `target`: every derived value with its source, each
    starting value Getting started gives, and a placeholder for each value init cannot derive.
    HAProxy and, on Kubernetes, the narwhal-host image take the release's images. On SSH hosts
    the engines take the default ports, and the `ssh` section, which `ssh_section` writes,
    holds the hosts and credentials."""
    cluster = target == "kubernetes"
    tree = _Tree(("spec",))
    machines, engines = derived.machines, derived.engines
    if cluster:
        tree.todo(("engines", "image"), "the engine image by registry digest")
    else:
        tree.todo(
            ("engines", "image"),
            "the engine image's ID, the same on every engine host, or its registry digest",
        )
    model = derived.model
    if model.name:
        named = "the last segment of the --model source" if model.fetch else None
        tree.put(("engines", "model", "name"), model.name, named or "the --model directory's name")
    else:
        tree.todo(("engines", "model", "name"), "the served model name")
    if model.fetch:
        tree.todo(
            ("engines", "model", "treeSha256"),
            "the model_tree_sha256 of the tree to fetch, which the model stage checks the "
            "fetched tree against and init cannot compute",
        )
        tree.put(
            ("engines", "model", "fetch", "source"),
            model.fetch,
            "--model; the model stage fetches it into the model volume before discover",
        )
        if model.fetch.startswith("hf://"):
            tree.todo(
                ("engines", "model", "fetch", "revision"),
                "the full 40-character commit hash to fetch; a branch or tag can move",
            )
        if cluster:
            tree.todo(
                ("engines", "modelVolume", "persistentVolumeClaim", "claimName"),
                "the PersistentVolumeClaim the model stage fetches the checkpoint into, "
                "writable by the controller's user",
            )
    else:
        tree.todo(
            ("engines", "model", "treeSha256"),
            "the checkpoint's model_tree_sha256, which init cannot compute",
        )
        if cluster:
            tree.todo(
                ("engines", "modelVolume", "persistentVolumeClaim", "claimName"),
                "the PersistentVolumeClaim that serves the staged checkpoint",
            )
    gpu = sorted({machine.gpu_resource for machine in machines if machine.gpu_resource})
    if gpu:
        tree.put(
            ("engines", "resources", "gpu"),
            gpu[0],
            "discovery: the GPU resource of every engine node"
            if len(gpu) == 1
            else f"discovery: the first of the nodes' GPU resources, {', '.join(gpu)}",
        )
    if derived.rdma and cluster:
        offered = {machine.rdma_resource for machine in machines}
        if len(offered) == 1 and "" not in offered:
            tree.put(
                ("engines", "resources", "rdma"),
                offered.pop(),
                "discovery: the RDMA resource every engine node offers; it must hold only the "
                "HCA the engines send KV through",
            )
        else:
            tree.todo(
                ("engines", "resources", "rdma"),
                "the RDMA resource that holds the HCA the engines send KV through on each node",
            )
    if cluster and derived.chosen:
        # The nodes --hosts chose: discover places the engines on these alone.
        tree.note(("engines", "nodes"), "The nodes --hosts chose; discover derives the rest.")
        for index, engine in enumerate(engines):
            machine = machines[engine.machine]
            tree.put(("engines", "nodes", index, "node"), machine.name, f"--hosts: {machine.label}")
    if engine_key and cluster:
        tree.put(("engines", "apiKeySecret"), dict(API_KEY_SECRET), "the Secret init generated")
    if derived.backend:
        tree.launch("NARWHAL_ENGINE_BACKEND", derived.backend, "NARWHAL_ENGINE_BACKEND")
    if derived.transport_source == "--transport":
        tree.launch("NARWHAL_TRANSFER_TRANSPORT", derived.transport, "--transport")
    tree.launch("NARWHAL_CONTEXT_LENGTH", derived.context, derived.context_source)
    _run_settings(tree, derived)
    if cluster:
        tree.put(("controlTokenSecret",), dict(CONTROL_TOKEN_SECRET), "the Secret init generated")
    return tree


def ssh_section(
    tree: _Tree,
    derived: Derivation,
    *,
    known_hosts: str,
    jump: str | None,
    secrets_file: Path,
) -> None:
    """`spec.ssh`: the hosts and their destinations, the routers and their witness in the
    layout that survives the loss of one host, the release and the host paths, which init
    cannot derive."""
    machines = derived.machines
    here = ("ssh",)
    tree.put(
        (*here, "knownHosts"), known_hosts, "--known-hosts, which discovery checked keys against"
    )
    if jump:
        tree.put((*here, "jump"), jump, "--jump, which discovery connected through")
    tree.put((*here, "secretsFile"), str(secrets_file), "the secrets file init wrote, mode 0600")
    for index, (machine, destination) in enumerate(
        zip(machines, derived.destinations, strict=True)
    ):
        tree.put((*here, "hosts", index, "name"), machine.name, "discovery's host ID")
        tree.put((*here, "hosts", index, "destination"), destination, "--hosts")

    def url(machine: Machine, port: int, path: tuple[str, ...], role: str) -> None:
        if machine.route_address:
            tree.put(
                path,
                f"http://{_url_host(machine.route_address)}:{port}",
                f"discovery: the default route's address on {machine.label}, port {port}",
            )
        else:
            tree.todo(path, f"the {role}'s URL on {machine.label}, such as http://<address>:{port}")

    router = machines[0]
    tree.note(
        (*here, "router"), f"From discovery: the router runs on {router.label}, engine 1's host."
    )
    url(router, ROUTER_PORT, (*here, "router", "url"), "router")
    if len(machines) > 1:
        # A router pair on two hosts, so the loss of either leaves a router.
        standby = machines[1]
        tree.put(
            (*here, "standby", "host"),
            standby.name,
            "the second host, so the loss of either host leaves a router",
        )
        url(standby, ROUTER_PORT, (*here, "standby", "url"), "standby router")
        tree.note((*here, "loadBalancer"), f"HAProxy runs on the router's host, {router.label}.")
        url(router, BALANCER_PORT, (*here, "loadBalancer", "url"), "load balancer")
        # The routers elect their primary through narwhal-witness, which survives the loss of
        # either router host only on a third host.
        tree.put(
            (*here, "lease", "kind"),
            "witness",
            "the default lease: narwhal-witness elects the primary router",
        )
        if len(machines) > 2:
            witness = machines[2]
            tree.put(
                (*here, "lease", "witnessHost"),
                witness.name,
                f"{witness.label}, the third host, so the pair survives the loss of either "
                "router host",
            )
        else:
            tree.todo(
                (*here, "lease", "witnessHost"),
                "a third host for narwhal-witness, on port 8470, added to spec.ssh.hosts, where "
                "discover places engines too unless spec.engines.nodes lists the engines; a "
                "witness on either router host survives the loss of neither. Without a third "
                "host, set kind to file and give path, a lease file on NFS both router hosts "
                "mount, and remove witnessHost",
            )
    # The hosts run every step from the release's images, which its manifest pins.
    installed = narwhal.__version__
    if release_manifest.VERSION.fullmatch(installed):
        tree.put(("release", "version"), installed, "the installed Narwhal's version")
    else:
        tree.todo(("release", "version"), "the Narwhal release to deploy, MAJOR.MINOR.PATCH")
    tree.todo(
        ("release", "manifestSha256"),
        f"the SHA-256 of that release's {release_manifest.FILE_NAME}, as sha256sum prints it",
    )
    if derived.model_dir:
        tree.put(
            (*here, "modelDir"),
            derived.model_dir,
            "--model: every engine host holds the model's config.json there",
        )
    elif derived.model.fetch:
        tree.todo(
            (*here, "modelDir"),
            "the directory the model stage copies the checkpoint to on each engine host, whose "
            "parent the SSH user can write",
        )
    else:
        tree.todo((*here, "modelDir"), "the checkpoint's directory on each engine host")
    tree.todo((*here, "runDir"), "an existing directory on each engine host for the engines' runs")
    tree.put((*here, "monitoring", "fleetName"), FLEET_NAME, STARTING)


def _url_host(address: str) -> str:
    return f"[{address}]" if ":" in address else address


def _run_settings(tree: _Tree, derived: Derivation) -> None:
    """The SLO, profiling, calibration and fabric settings."""
    context = derived.context
    tree.todo(("slo", "ttftS"), "the first-token SLO target, in seconds")
    tree.todo(("slo", "tpotS"), "the time-per-output-token SLO target, in seconds")
    tree.put(("slo", "routerOverheadS"), "0.05", STARTING + "; router-start measures it")
    tree.put(("firstTokenMarginS",), "0.1", STARTING)
    lengths = f"the documented starting lengths below the context of {context} tokens"
    tree.put(("profiling", "prefillLens"), fitting(PREFILL_LENS, context), lengths)
    tree.put(("profiling", "decodeInputLens"), fitting(DECODE_INPUT_LENS, context), lengths)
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
    """The fleet file: `header` as comments, then the NarwhalFleet."""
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


def secret_text(namespace: str, secrets: Mapping[str, tuple[str, str]]) -> str:
    """Kubernetes Secret manifests, one for each name, each holding one key and value."""
    documents = []
    for name, (key, value) in secrets.items():
        metadata: dict[str, Any] = {"name": name}
        if namespace:
            metadata["namespace"] = namespace
        manifest = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": metadata,
            "type": "Opaque",
            "data": {key: base64.b64encode(value.encode()).decode()},
        }
        documents.append("\n".join(yaml_lines(manifest, {})))
    return "---\n" + "\n---\n".join(documents) + "\n"


def secrets_path(out: Path) -> Path:
    """Where init writes the Secrets of the fleet at `out`."""
    return out.with_name(f"{out.stem}-secrets{out.suffix or '.yaml'}")


def _check_out(*paths: Path) -> None:
    for path in paths:
        if path.exists() or path.is_symlink():
            raise FileExistsError(f"{path} exists; init never overwrites a file")
        if not path.parent.is_dir():
            raise ValueError(f"{path}: create the directory {path.parent} first")


def kubernetes_init(
    env: Mapping[str, str],
    out: Path,
    hosts: Sequence[str],
    model: str | None,
    *,
    engine_key: bool = False,
    namespace: str | None = None,
    transport: str | None = None,
) -> Written:
    """Derive a fleet from the cluster's nodes and write it at `out`, and its generated
    credentials as Secrets beside it, both at mode 0600."""
    secrets_file = secrets_path(out)
    _check_out(out, secrets_file)
    logs = Path("runs") / f"init-{uuid.uuid4().hex}"
    derived = derive_kubernetes(env, hosts, model, logs, transport=transport)
    tree = fleet_spec(derived, engine_key=engine_key)
    generated = {CONTROL_TOKEN_SECRET["name"]: (CONTROL_TOKEN_SECRET["key"], token_hex(32))}
    if engine_key:
        generated[API_KEY_SECRET["name"]] = (API_KEY_SECRET["key"], token_hex(32))
    else:
        derived.notes.append(
            "The engines run without an API key; give --engine-key to generate one and name "
            "its Secret in spec.engines.apiKeySecret"
        )
    if not namespace:
        derived.notes.append(
            f"metadata.namespace holds {PLACEHOLDER}: set it to the fleet's namespace, or run "
            "init again with --namespace"
        )
    header = [
        "narwhal deploy init wrote this NarwhalFleet from the cluster's Node objects.",
        f"Set each {PLACEHOLDER}, then check it with narwhal deploy plan --target kubernetes "
        f"--fleet {out}.",
        f"Its Secrets are in {secrets_file}. Every field: {FLEET_PAGE}",
    ]
    write_private(secrets_file, secret_text(namespace or "", generated).encode())
    # The fleet file names its namespace; without --namespace that is a placeholder too.
    write_private(out, fleet_text(tree, namespace or PLACEHOLDER, header).encode())
    return Written(
        "kubernetes",
        out,
        secrets_file,
        sorted(generated),
        tree.values,
        derived.notes,
        [
            f"kubectl apply --namespace {namespace or '<namespace>'} -f {secrets_file}",
            f"narwhal deploy plan --target kubernetes --run runs/deploy/first-deploy --fleet {out}",
        ],
    )


# The SSH target's secrets file: the keys `fleet_spec.SECRET_KEYS` reads.
ROUTER_TOKEN_KEY, ENGINE_KEY_KEY = "routerToken", "engineKey"


def ssh_secrets_text(secrets: Mapping[str, str]) -> str:
    """The secrets file `spec.ssh.secretsFile` names, holding each generated secret."""
    lines = [
        "# The secrets of the fleet narwhal deploy init wrote. Keep this file at mode 0600.",
        "# routerToken is the routers' control token; engineKey, when present, the engine API",
        "# key. Add sshPasswords, a map from a host's name to its SSH password, for a host",
        "# that logs in with neither a key nor the SSH agent, and modelToken for a private",
        "# model source.",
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
) -> Written:
    """Derive a fleet from read-only discovery of the SSH hosts and write it at `out`, with
    `spec.ssh`, and the secrets file beside it, both at mode 0600."""
    secrets_file = secrets_path(out)
    _check_out(out, secrets_file)
    if not Path(known_hosts).is_file():
        raise ValueError(
            f"--known-hosts {known_hosts}: write the hosts' keys to this file first; init "
            "accepts only the host keys it holds"
        )
    logs = Path("runs") / f"init-{uuid.uuid4().hex}"
    derived = derive_ssh(
        hosts, model, logs, known_hosts=known_hosts, jump=jump, backend=backend, transport=transport
    )
    tree = fleet_spec(derived, engine_key=engine_key, target="ssh")
    ssh_section(tree, derived, known_hosts=known_hosts, jump=jump, secrets_file=secrets_file)
    generated = {ROUTER_TOKEN_KEY: token_hex(32)}
    if engine_key:
        generated[ENGINE_KEY_KEY] = token_hex(32)
    else:
        derived.notes.append(
            "The engines run without an API key; give --engine-key to generate one in the "
            "secrets file"
        )
    if len(derived.machines) == 1:
        derived.notes.append(
            "One host runs one router with no standby, lease or load balancer: the fleet has "
            "no router failover"
        )
    header = [
        "narwhal deploy init wrote this NarwhalFleet from read-only discovery of the SSH hosts.",
        f"Set each {PLACEHOLDER}, then check it with narwhal deploy plan --fleet {out} "
        "--run runs/deploy/first-deploy.",
        f"Its secrets are in {secrets_file}. Every field: {FLEET_PAGE}",
    ]
    write_private(secrets_file, ssh_secrets_text(generated).encode())
    write_private(out, fleet_text(tree, "", header).encode())
    return Written(
        "ssh",
        out,
        secrets_file,
        sorted(generated),
        tree.values,
        derived.notes,
        [f"narwhal deploy plan --fleet {out} --run runs/deploy/first-deploy"],
    )
