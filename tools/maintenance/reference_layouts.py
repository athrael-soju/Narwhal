"""Generator of the reference fleet files in deploy/layouts."""

from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import io
import json
import os
import sys
import tempfile
import textwrap
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml

DESCRIPTION = "Write the reference fleet files of every layout in deploy/layouts."

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import narwhal
from narwhal import command
from narwhal.deployment.spec import deploy_init, release_manifest, topology
from tools.maintenance import fake_cluster, fake_release

ROOT = Path(__file__).resolve().parents[2]
DIRECTORY = ROOT / "deploy" / "layouts"
PAGES = deploy_init.DOCS + "get-started/"
FLEET = "fleet.yaml"
VERSION = "1.0.0"
ENGINE = "ghcr.io/example/engine@sha256:" + "3" * 64
TREE = hashlib.sha256(b"the example checkpoint").hexdigest()
HOME = "/home/deploy"
MODEL = "/srv/models/served-model"


@dataclass(frozen=True)
class Example:
    """Example value of one fleet field, with the text of its Set: comment."""

    path: tuple[Any, ...]
    value: Any
    what: str


@dataclass(frozen=True)
class Layout:
    """Reference fleet layout with the machines that it is written for."""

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
        """Whether the layout targets a Kubernetes cluster."""
        return self.target == "kubernetes"

    @property
    def url(self) -> str:
        """URL of the deploy page of the layout."""
        return f"{PAGES}{self.page}/"


GPU_RESOURCE = "nvidia.com/gpu"
RDMA_RESOURCE = "rdma/hca"


def _node(name: str, gpus: int, rdma: int = 0) -> dict[str, Any]:
    """Ready Kubernetes node with GPUs and, on request, RDMA devices."""
    allocatable = {"cpu": "64", GPU_RESOURCE: str(gpus)}
    if rdma:
        allocatable[RDMA_RESOURCE] = str(rdma)
    return {
        "metadata": {"name": name},
        "status": {"allocatable": allocatable, "conditions": [{"type": "Ready", "status": "True"}]},
    }


def _config() -> dict[str, Any]:
    """Model configuration reported by a synthetic host."""
    return {
        "hidden_size": 2048,
        "num_hidden_layers": 24,
        "num_attention_heads": 16,
        "num_key_value_heads": 4,
        "max_position_embeddings": 32768,
        "torch_dtype": "bfloat16",
    }


def _host(public: str, fabric: str) -> dict[str, Any]:
    """Discovery result of a synthetic SSH host with two GPUs and one active HCA port."""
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
LAYOUTS = (
    Layout(
        name="ssh",
        page="ssh-quick-start",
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
        name="kubernetes",
        page="kubernetes-quick-start",
        target="kubernetes",
        title="a Kubernetes cluster",
        machines_text="a cluster of GPU nodes, written for two nodes with two GPUs each",
        engines=(0, 1, 0, 1),
        nodes=(_node("gpu-a", 2), _node("gpu-b", 2)),
        examples=(NAMESPACE, MODEL_NAME, CLAIM),
    ),
)
BY_NAME = {layout.name: layout for layout in LAYOUTS}
KUBERNETES = tuple(layout for layout in LAYOUTS if layout.kubernetes)


def release() -> deploy_init.Release:
    """Synthetic release with one tested image for both engine backends."""
    document = fake_release.document(VERSION)
    tested = fake_release.entry(ENGINE)
    document["engines"] = {"vllm": tested, "sglang": tested}
    data = fake_release.encode(document)
    found = release_manifest.parse(data)
    return deploy_init.Release(found, release_manifest.sha256(data), "the release manifest")


def initialize(layout: Layout) -> str:
    """Fleet file written by narwhal deploy init for the synthetic hosts of an SSH layout."""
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
            code = command.main(argv)
        if code:
            raise RuntimeError(f"init for {layout.name} exited {code}: {err.getvalue()}")
        return (work / deploy_init.FLEET_FILE).read_text()


def engine_machines(layout: Layout) -> tuple[int, ...]:
    """Machine index of each engine placed by discovery on the machines of a layout."""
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
    """Comment lines at the top of the fleet file of a layout."""
    if layout.kubernetes:
        paragraphs = [
            f"The reference layout for {layout.title}, which {layout.url} deploys.",
            f"It holds the inputs a fleet needs for {layout.machines_text}. Each input has an "
            "example value under a Set: comment.",
            "discover derives the engines from every Ready, schedulable node that offers the GPU "
            "resource. The first discover pins the checkpoint's tree digest. fleet-limits "
            "derives the SLO targets. The controller generates the router token and engine key "
            "Secrets, which the fleet owns.",
            "Copy it to narwhal-fleet.yaml, set each value to your cluster's, and check it with "
            "narwhal deploy plan --target kubernetes.",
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
    """Fleet file of a Kubernetes layout, with each example value under a Set: comment."""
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
    """Fleet file of a layout under its header."""
    if layout.kubernetes:
        return kubernetes_text(layout)
    machines = engine_machines(layout)
    if machines != layout.engines:
        raise ValueError(f"discover places {layout.name}'s engines on {machines}")
    written = initialize(layout)
    body = written[written.index("\napiVersion:") + 1 :]
    return "".join(f"# {line}\n" for line in header(layout)) + "\n" + body


def texts(layout: Layout) -> dict[str, str]:
    """Content of each file of a layout, by file name."""
    return {FLEET: fleet_text(layout)}


def document(layout: Layout, name: str = FLEET) -> dict[str, Any]:
    """Parsed file of a layout as committed in deploy/layouts."""
    loaded: dict[str, Any] = yaml.safe_load((DIRECTORY / layout.name / name).read_text())
    return loaded


def replace(item: dict[str, Any], settings: Mapping[str, Any]) -> dict[str, Any]:
    """Copy of a document with the values at the given dotted paths replaced."""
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
    """Fake cluster values for the fields that a Kubernetes layout leaves to the operator."""
    values = {
        "metadata.namespace": fake_cluster.NAMESPACE,
        "spec.engines.image": fake_cluster.IMAGE,
        "spec.engines.modelVolume.persistentVolumeClaim.claimName": "model",
    }
    if any(example.path == ("engines", "resources", "rdma") for example in layout.examples):
        values["spec.engines.resources.rdma"] = fake_cluster.RDMA
    return values


def write(directory: Path = DIRECTORY) -> None:
    """Write the files of every layout."""
    for layout in LAYOUTS:
        (directory / layout.name).mkdir(parents=True, exist_ok=True)
        for name, text in texts(layout).items():
            (directory / layout.name / name).write_text(text)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the layout generator."""
    argparse.ArgumentParser(description=DESCRIPTION).parse_args(argv)
    write()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
