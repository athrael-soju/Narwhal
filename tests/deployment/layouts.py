"""The reference layouts under `deploy/layouts`, one for each getting-started page.

The SSH layout's `fleet.yaml` is the NarwhalFleet `narwhal deploy init` writes for two faked
hosts, word for word: an example to read, since init writes each value from the operator's own
hosts. init writes no engine topology, which `discover` derives; `engines` records the layout
it derives from the faked machines.

A Kubernetes fleet needs no init and no chart values: its page installs the narwhal chart with
its defaults, and its `fleet.yaml` holds only the inputs the controller cannot default, derive
or generate, each with an example value under a Set: comment.

`python -m tests.deployment.layouts` writes the layouts, and `test_reference_layouts` fails
while a file differs from what init and this module write now.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import io
import json
import os
import tempfile
import textwrap
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml

import narwhal
from narwhal.deployment import deploy_init, release_manifest, topology
from narwhal.dev import cli
from tests.deployment import test_release_manifest

ROOT = Path(__file__).resolve().parents[2]
DIRECTORY = ROOT / "deploy" / "layouts"
PAGES = deploy_init.DOCS + "deploy/getting-started/"
FLEET = "fleet.yaml"
# The release the SSH layout pins, and its tested engine image.
VERSION = "1.0.0"
ENGINE = "ghcr.io/example/engine@sha256:" + "3" * 64
TREE = hashlib.sha256(b"the example checkpoint").hexdigest()
HOME = "/home/deploy"
MODEL = "/srv/models/served-model"


@dataclass(frozen=True)
class Example:
    """An input of a Kubernetes layout: its path under `spec`, or `metadata.namespace`, its
    example value, and what the operator sets it to."""

    path: tuple[Any, ...]
    value: Any
    what: str


@dataclass(frozen=True)
class Layout:
    """One getting-started layout: its page, the machines the faked discovery finds and each
    engine's machine in the layout discover derives."""

    name: str
    page: str
    target: str
    title: str
    machines_text: str
    engines: tuple[int, ...]
    nodes: tuple[Mapping[str, Any], ...] = ()
    hosts: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    examples: tuple[Example, ...] = ()

    @property
    def kubernetes(self) -> bool:
        return self.target == "kubernetes"

    @property
    def url(self) -> str:
        return f"{PAGES}{self.page}/"


# The faked discovery.

GPU_RESOURCE = "nvidia.com/gpu"
RDMA_RESOURCE = "rdma/hca"


def _node(name: str, gpus: int, rdma: int = 0) -> dict[str, Any]:
    allocatable = {"cpu": "64", GPU_RESOURCE: str(gpus)}
    if rdma:
        allocatable[RDMA_RESOURCE] = str(rdma)
    return {
        "metadata": {"name": name},
        "status": {"allocatable": allocatable, "conditions": [{"type": "Ready", "status": "True"}]},
    }


def _config() -> dict[str, Any]:
    return {
        "hidden_size": 2048,
        "num_hidden_layers": 24,
        "num_attention_heads": 16,
        "num_key_value_heads": 4,
        "max_position_embeddings": 32768,
        "torch_dtype": "bfloat16",
    }


def _host(public: str, fabric: str) -> dict[str, Any]:
    """What init's probe reports for a host with two GPUs, its default route on `public`, one
    ACTIVE InfiniBand HCA port on an interface at `fabric`, and the model's config.json."""
    return {
        "hostname": "synthetic",
        "runtime": None,
        "gpus": [{"id": str(i), "name": "GPU", "device": f"/dev/gpu{i}"} for i in range(2)],
        "gpu_error": None,
        "interfaces": [
            {"ifname": "eth0", "addr_info": [{"local": public, "scope": "global"}]},
            {"ifname": "ib0", "addr_info": [{"local": fabric, "scope": "global"}]},
        ],
        "routes": [{"dst": "default", "dev": "eth0"}],
        "hcas": [
            {
                "device": "hca0",
                "port": 1,
                "state": "4: ACTIVE",
                "link_layer": "InfiniBand",
                "verbs": "/dev/infiniband/uverbs0",
                "netdevs": ["ib0"],
                "gids": [],
            }
        ],
        "model": _config(),
    }


NAMESPACE = Example(
    ("metadata", "namespace"), "narwhal", "the namespace the fleet runs in, where the chart runs"
)
MODEL_NAME = Example(("engines", "model", "name"), "served-model", "the served model name")
CLAIM = Example(
    ("engines", "modelVolume", "persistentVolumeClaim", "claimName"),
    "models",
    "the PersistentVolumeClaim that serves the staged checkpoint",
)
GPU = Example(
    ("engines", "resources", "gpu"),
    GPU_RESOURCE,
    "the extended resource the nodes' GPU device plugin offers, the same on every engine node",
)

LAYOUTS = (
    Layout(
        name="ssh",
        page="SSH",
        target="ssh",
        title="SSH hosts",
        machines_text="two hosts with two GPUs and an ACTIVE HCA port each",
        engines=(0, 1),
        hosts={
            "deploy@host-a": _host("192.0.2.10", "198.51.100.1"),
            "deploy@host-b": _host("192.0.2.11", "198.51.100.2"),
        },
    ),
    Layout(
        name="kubernetes-one-node",
        page="Kubernetes-One-Node",
        target="kubernetes",
        title="one Kubernetes node",
        machines_text="a cluster with one GPU node that offers two GPUs",
        engines=(0, 0),
        nodes=(_node("gpu-a", 2),),
        examples=(NAMESPACE, MODEL_NAME, CLAIM, GPU),
    ),
    Layout(
        name="kubernetes-two-nodes",
        page="Kubernetes-Two-Nodes",
        target="kubernetes",
        title="two Kubernetes nodes that survive the loss of one",
        machines_text=(
            "a cluster with two GPU nodes that offer two GPUs and an RDMA resource each"
        ),
        engines=(0, 1, 0, 1),
        nodes=(_node("gpu-a", 2, rdma=2), _node("gpu-b", 2, rdma=2)),
        examples=(
            NAMESPACE,
            MODEL_NAME,
            CLAIM,
            GPU,
            Example(
                ("engines", "resources", "rdma"),
                RDMA_RESOURCE,
                "the RDMA resource every engine node offers, which must hold only the HCA the "
                "engines send KV through",
            ),
        ),
    ),
)
BY_NAME = {layout.name: layout for layout in LAYOUTS}
KUBERNETES = tuple(layout for layout in LAYOUTS if layout.kubernetes)


# Writing the SSH layout through init.


def release() -> deploy_init.Release:
    """The release the SSH layout pins, with a tested engine image for each backend."""
    document = test_release_manifest.document(VERSION)
    tested = test_release_manifest.entry(ENGINE)
    document["engines"] = {"vllm": tested, "sglang": tested}
    data = test_release_manifest.encode(document)
    found = release_manifest.parse(data)
    return deploy_init.Release(found, release_manifest.sha256(data), "the release manifest")


def initialize(layout: Layout) -> str:
    """Run `narwhal deploy init` as the SSH page does, against the layout's faked hosts, in a
    directory of its own, and return the fleet it wrote."""
    if layout.kubernetes:
        raise ValueError(f"{layout.name} is a Kubernetes layout, which init does not write")

    def inspect(env: Mapping[str, str], hosts: Sequence[Any], model: Any, *_: Any) -> dict:
        found = {}
        for host in hosts:
            observed = copy.deepcopy(dict(layout.hosts[env[host.ssh_env]]))
            manifest = {"model_tree_sha256": TREE, "files": []}
            found[host.id] = deploy_init.Inspected(observed, HOME, manifest)
        return found

    environ = {key: value for key, value in os.environ.items() if not key.startswith("NARWHAL_")}
    with tempfile.TemporaryDirectory() as folder, contextlib.ExitStack() as stack:
        work = Path(folder)
        stack.enter_context(contextlib.chdir(work))
        stack.enter_context(patch.dict(os.environ, environ, clear=True))
        stack.enter_context(patch.object(deploy_init, "inspect_hosts", inspect))
        stack.enter_context(
            patch.object(deploy_init, "resolve_release", lambda *_, **__: release())
        )
        stack.enter_context(patch.object(narwhal, "__version__", VERSION))
        known = Path("ssh.known_hosts")
        known.write_text("")
        argv = ["deploy", "init", "--hosts", ",".join(layout.hosts), "--known-hosts", str(known)]
        argv += ["--model", MODEL, "--engine-key"]
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        if code:
            raise RuntimeError(f"init for {layout.name} exited {code}: {err.getvalue()}")
        return (work / deploy_init.FLEET_FILE).read_text()


def engine_machines(layout: Layout) -> tuple[int, ...]:
    """Each engine's machine in the layout discover derives from the faked machines, by the
    machine's order in discovery."""
    if layout.kubernetes:
        machines, _ = topology.node_machines(layout.nodes, ())
    else:
        machines = [
            topology.host_machine(f"node-{n}", dict(found), True)
            for n, found in enumerate(layout.hosts.values(), start=1)
        ]
    engines, _ = topology.layout(machines, node_loss=layout.kubernetes)
    return tuple(engine.machine for engine in engines)


def _wrap(text: str) -> list[str]:
    return textwrap.wrap(text, 98, break_long_words=False, break_on_hyphens=False)


def header(layout: Layout) -> list[str]:
    if layout.kubernetes:
        paragraphs = [
            f"The reference layout for {layout.title}, which {layout.url} deploys.",
            f"It holds the inputs a fleet needs for {layout.machines_text}, each under a Set: "
            "comment with an example value. discover derives the engines from every Ready, "
            "schedulable node that offers the GPU resource, the first discover pins the "
            "checkpoint's tree digest, fleet-limits derives the SLO targets, and the controller "
            "generates the router token and engine key Secrets, which the fleet owns.",
            "Copy it, set each value to your cluster's, and check it with narwhal deploy plan "
            "--target kubernetes --fleet FILE.",
            f"Every field: {deploy_init.FLEET_PAGE}",
        ]
    else:
        paragraphs = [
            f"The reference layout for {layout.title}, which {layout.url} deploys.",
            "It is the fleet narwhal deploy init --engine-key writes for "
            f"{layout.machines_text}, word for word. Run init on your own hosts rather than "
            "copying it: init reads every value here from them and the release.",
            f"Every field: {deploy_init.FLEET_PAGE}",
        ]
    return [line for text in paragraphs for line in _wrap(text)]


def kubernetes_text(layout: Layout) -> str:
    """A Kubernetes layout's fleet.yaml: each input the controller cannot default, derive or
    generate, with its example value."""
    tree = deploy_init._Tree(("spec",))
    namespace = ""
    for example in layout.examples:
        if example.path == NAMESPACE.path:
            namespace = example.value
            continue
        tree._place(example.path, example.value)
        tree.note(example.path, f"Set: {example.what}")
    return deploy_init.fleet_text(tree, namespace, header(layout))


def fleet_text(layout: Layout) -> str:
    """The layout's fleet.yaml as init and this module write it now."""
    if layout.kubernetes:
        return kubernetes_text(layout)
    machines = engine_machines(layout)
    if machines != layout.engines:
        raise ValueError(f"discover places {layout.name}'s engines on {machines}")
    written = initialize(layout)
    body = written[written.index("\napiVersion:") + 1 :]
    return "".join(f"# {line}\n" for line in header(layout)) + "\n" + body


def texts(layout: Layout) -> dict[str, str]:
    """Each file of the layout, by its name, as init and the page write it now."""
    return {FLEET: fleet_text(layout)}


def document(layout: Layout, name: str = FLEET) -> dict[str, Any]:
    """A shipped file of the layout, parsed."""
    loaded: dict[str, Any] = yaml.safe_load((DIRECTORY / layout.name / name).read_text())
    return loaded


def replace(item: dict[str, Any], settings: Mapping[str, Any]) -> dict[str, Any]:
    """`item` with the value at each dotted path of `settings` replaced, such as
    `spec.ssh.hosts[0].destination` or `metadata.namespace`."""
    found = json.loads(json.dumps(item))
    for dotted, value in settings.items():
        parts: list[Any] = []
        for part in dotted.split("."):
            name, _, index = part.partition("[")
            parts.append(name)
            if index:
                parts.append(int(index.rstrip("]")))
        node = found
        for part in parts[:-1]:
            node = node[part]
        node[parts[-1]] = value
    return found


def synthetic(layout: Layout) -> dict[str, Any]:
    """The values of a Kubernetes layout for the tests' stub cluster."""
    from tests.deployment import kubernetes_cluster as stub

    values = {
        "metadata.namespace": stub.NAMESPACE,
        "spec.engines.image": stub.IMAGE,
        "spec.engines.modelVolume.persistentVolumeClaim.claimName": "model",
        "spec.engines.resources.gpu": stub.GPU,
    }
    if any(example.path == ("engines", "resources", "rdma") for example in layout.examples):
        values["spec.engines.resources.rdma"] = stub.RDMA
    return values


def write(directory: Path = DIRECTORY) -> None:
    for layout in LAYOUTS:
        (directory / layout.name).mkdir(parents=True, exist_ok=True)
        for name, text in texts(layout).items():
            (directory / layout.name / name).write_text(text)


def main(argv: Sequence[str] | None = None) -> int:
    argparse.ArgumentParser(description=__doc__).parse_args(argv)
    write()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
