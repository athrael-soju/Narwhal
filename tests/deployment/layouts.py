"""The reference layouts under `deploy/layouts`, one for each getting-started page.

An SSH layout's `fleet.yaml` is the NarwhalFleet `narwhal deploy init` writes for the page's
machines, from faked discovery, with each value that names the site, such as a host's SSH
destination or an address, set back to the placeholder `plan` refuses. init writes no engine
topology, which `discover` derives; `engines` records the layout it derives from the faked
machines. The two-host SSH layout also adds the witness host, and the engines that keep it for
the witness alone, as its page tells the operator to.

A Kubernetes fleet needs no init and no chart values: its page installs the narwhal chart with
its defaults, and its `fleet.yaml` holds only the inputs the controller cannot default, derive
or generate, each a placeholder.

`python -m tests.deployment.layouts` writes the layouts, and `test_reference_layouts` fails
while a file differs from what init and this module write now.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import io
import os
import re
import tempfile
import textwrap
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml

from narwhal.deployment import deploy_init, placeholders, topology
from narwhal.dev import cli

ROOT = Path(__file__).resolve().parents[2]
DIRECTORY = ROOT / "deploy" / "layouts"
PAGES = deploy_init.DOCS + "deploy/getting-started/"
PLACEHOLDER = placeholders.PLACEHOLDER
FLEET = "fleet.yaml"
# The faked discovery's device plugin resources, which the layouts leave to the operator.
GPU_RESOURCE = "gpu.example.com/gpu"
RDMA_RESOURCE = "rdma.example.com/hca"
# Each value the faked discovery holds that names a machine, which no layout may show.
FAKES = (
    "gpu-a",
    "gpu-b",
    "host-a",
    "host-b",
    "192.0.2.",
    "198.51.100.",
    "hca0",
    GPU_RESOURCE,
    RDMA_RESOURCE,
)
WITNESS = "witness"


@dataclass(frozen=True)
class Site:
    """A value init derived that names the site, and what the operator sets it to. `path` is
    under `spec`; a launch entry is `("engines", "launch", <its name>)`."""

    path: tuple[Any, ...]
    what: str


@dataclass(frozen=True)
class Layout:
    """One getting-started layout: its page, the machines the faked discovery finds, each
    engine's machine in the layout discover derives, and the site values the operator sets."""

    name: str
    page: str
    target: str
    title: str
    machines_text: str
    engines: tuple[int, ...]
    site: tuple[Site, ...]
    # Each faked machine's label in init's comments, and what the layout calls it instead.
    labels: Mapping[str, str] = field(default_factory=dict)
    nodes: tuple[Mapping[str, Any], ...] = ()
    hosts: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    witness: bool = False

    @property
    def kubernetes(self) -> bool:
        return self.target == "kubernetes"

    @property
    def out(self) -> str:
        """Where the page has init write the fleet, relative to the workstation's directory."""
        return "config/helm/fleet.yaml" if self.kubernetes else "config/fleet.yaml"

    @property
    def url(self) -> str:
        return f"{PAGES}{self.page}/"


# The faked discovery.


def _node(name: str, gpus: int, rdma: int = 0) -> dict[str, Any]:
    allocatable = {"cpu": "64", GPU_RESOURCE: str(gpus)}
    if rdma:
        allocatable[RDMA_RESOURCE] = str(rdma)
    return {
        "metadata": {"name": name},
        "status": {"allocatable": allocatable, "conditions": [{"type": "Ready", "status": "True"}]},
    }


def _host(public: str, fabric: str = "") -> dict[str, Any]:
    """What init's probe reports for a host with two GPUs, its default route on `public` and,
    with `fabric`, one ACTIVE InfiniBand HCA port on an interface with that address."""
    interfaces = [{"ifname": "eth0", "addr_info": [{"local": public, "scope": "global"}]}]
    hcas = []
    if fabric:
        interfaces.append({"ifname": "ib0", "addr_info": [{"local": fabric, "scope": "global"}]})
        hcas.append(
            {
                "device": "hca0",
                "port": 1,
                "state": "4: ACTIVE",
                "link_layer": "InfiniBand",
                "verbs": "/dev/infiniband/uverbs0",
                "netdevs": ["ib0"],
                "gids": [],
            }
        )
    return {
        "hostname": "synthetic",
        "runtime": None,
        "gpus": [{"id": str(i), "name": "GPU", "device": f"/dev/gpu{i}"} for i in range(2)],
        "gpu_error": None,
        "interfaces": interfaces,
        "routes": [{"dst": "default", "dev": "eth0"}],
        "hcas": hcas,
        "model": None,
    }


GPU = Site(
    ("engines", "resources", "gpu"),
    "the extended resource the nodes' GPU device plugin offers, the same on every engine node",
)
DESTINATION = "the SSH destination of {}, such as deploy@<host>"
# The release a reference layout deploys, which init fills with the installed Narwhal's.
RELEASE = Site(("release", "version"), "the version of the Narwhal release to deploy")

LAYOUTS = (
    Layout(
        name="ssh-one-host",
        page="SSH-One-Host",
        target="ssh",
        title="one SSH host",
        machines_text="one host with two GPUs",
        engines=(0, 0),
        site=(
            RELEASE,
            Site(("ssh", "hosts", 0, "destination"), DESTINATION.format("node-1")),
            Site(
                ("ssh", "router", "url"),
                "the router's URL: port 8000 at the address of node-1's default route, such as "
                "http://<address>:8000",
            ),
        ),
        hosts={"deploy@host-a": _host("192.0.2.10")},
    ),
    Layout(
        name="ssh-two-hosts",
        page="SSH-Two-Hosts",
        target="ssh",
        title="two SSH hosts and a witness",
        machines_text="two hosts with two GPUs and an ACTIVE HCA port each",
        engines=(0, 1),
        site=(
            RELEASE,
            *(
                Site(("ssh", "hosts", n, "destination"), DESTINATION.format(f"node-{n + 1}"))
                for n in (0, 1)
            ),
            Site(
                ("ssh", "router", "url"),
                "the primary router's URL: port 8000 at the address of node-1's default route, "
                "such as http://<address>:8000",
            ),
            Site(
                ("ssh", "standby", "url"),
                "the standby router's URL: port 8000 at the address of node-2's default route",
            ),
            Site(
                ("ssh", "loadBalancer", "url"),
                "the load balancer's URL: port 8080 at the address of node-1's default route, "
                "which clients send requests to",
            ),
        ),
        hosts={
            "deploy@host-a": _host("192.0.2.10", "198.51.100.1"),
            "deploy@host-b": _host("192.0.2.11", "198.51.100.2"),
        },
        witness=True,
    ),
    Layout(
        name="kubernetes-one-node",
        page="Kubernetes-One-Node",
        target="kubernetes",
        title="one Kubernetes node",
        machines_text="a cluster with one GPU node that offers two GPUs",
        engines=(0, 0),
        site=(GPU,),
        labels={"node gpu-a": "the node"},
        nodes=(_node("gpu-a", 2),),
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
        site=(
            GPU,
            Site(
                ("engines", "resources", "rdma"),
                "the RDMA resource every engine node offers, which must hold only the HCA the "
                "engines send KV through",
            ),
        ),
        labels={"node gpu-a": "the first node", "node gpu-b": "the second node"},
        nodes=(_node("gpu-a", 2, rdma=2), _node("gpu-b", 2, rdma=2)),
    ),
)
BY_NAME = {layout.name: layout for layout in LAYOUTS}
KUBERNETES = tuple(layout for layout in LAYOUTS if layout.kubernetes)


# Writing a layout through init.


@dataclass
class Initialized:
    """What init wrote for a layout's faked discovery: its fleet as the tree init built, and
    the file it wrote."""

    tree: Any
    namespace: str
    text: str


def initialize(layout: Layout) -> Initialized:
    """Run `narwhal deploy init` as the layout's page does, against its faked discovery, in a
    directory of its own, and return the fleet it wrote."""
    captured: dict[str, Any] = {}
    real = deploy_init.fleet_text

    if layout.kubernetes:
        raise ValueError(f"{layout.name} is a Kubernetes layout, which init does not write")

    def capture(tree: Any, namespace: str, header: Sequence[str]) -> str:
        captured.update(tree=tree, namespace=namespace)
        return real(tree, namespace, header)

    environ = {key: value for key, value in os.environ.items() if not key.startswith("NARWHAL_")}
    with tempfile.TemporaryDirectory() as folder, contextlib.ExitStack() as stack:
        work = Path(folder)
        stack.enter_context(contextlib.chdir(work))
        stack.enter_context(patch.dict(os.environ, environ, clear=True))
        stack.enter_context(patch.object(deploy_init, "fleet_text", capture))
        Path(layout.out).parent.mkdir(parents=True)
        argv = ["deploy", "init", "--target", layout.target, "--engine-key", "--out", layout.out]
        known = Path("config/ssh.known_hosts")
        known.write_text("")

        def inspect(env: Mapping[str, str], hosts: Sequence[Any], *_: Any) -> dict:
            return {h.id: copy.deepcopy(dict(layout.hosts[env[h.ssh_env]])) for h in hosts}

        stack.enter_context(patch.object(deploy_init, "inspect_hosts", inspect))
        argv += ["--hosts", ",".join(layout.hosts), "--known-hosts", str(known)]
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        if code:
            raise RuntimeError(f"init for {layout.name} exited {code}: {err.getvalue()}")
        text = Path(layout.out).read_text()
    return Initialized(captured["tree"], captured["namespace"], text)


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


def _mask(tree: Any, site: Site) -> None:
    """Set the value at `site.path` back to the placeholder, with the site's Set comment."""
    path = site.path
    if path[:2] == ("engines", "launch") and isinstance(path[2], str):
        entries = tree.root["engines"]["launch"]
        [index] = [i for i, entry in enumerate(entries) if entry["name"] == path[2]]
        node, key, where = entries[index], "value", ("spec", "engines", "launch", index)
    else:
        node = tree.root
        for part in path[:-1]:
            node = node[part]
        key, where = path[-1], ("spec", *path)
    if node[key] == PLACEHOLDER:
        raise ValueError(f"{deploy_init._dotted(where)} is already init's own placeholder")
    node[key] = PLACEHOLDER
    tree.comments[where] = [f"Set: {site.what}"]


def _add_witness(tree: Any, layout: Layout) -> None:
    """The third host that runs narwhal-witness, as the two-host page adds it, and the engines,
    which keep discover from placing one on it."""
    engines = tree.root["engines"]
    engines["nodes"] = [{"node": f"node-{index + 1}"} for index in layout.engines]
    tree.comments[("spec", "engines", "nodes")] = [
        "From: the engines discover derives from the engine hosts, listed so that the witness "
        "host runs none"
    ]
    ssh = tree.root["ssh"]
    index = len(ssh["hosts"])
    ssh["hosts"].append({"name": WITNESS, "destination": PLACEHOLDER})
    here = ("spec", "ssh", "hosts", index)
    tree.comments[(*here, "name")] = [
        "From: the witness host the page adds, a third host that runs narwhal-witness and no engine"
    ]
    tree.comments[(*here, "destination")] = [
        f"Set: {DESTINATION.format('the witness host')}; both router hosts must reach it on "
        "port 8470"
    ]
    if ssh["lease"]["witnessHost"] != PLACEHOLDER:
        raise ValueError("init named a witness host for two hosts")
    ssh["lease"]["witnessHost"] = WITNESS
    tree.comments[("spec", "ssh", "lease", "witnessHost")] = [
        "From: the witness host, so the router pair survives the loss of either router host"
    ]


def _wrap(text: str) -> list[str]:
    return textwrap.wrap(text, 98, break_long_words=False, break_on_hyphens=False)


def header(layout: Layout) -> list[str]:
    if layout.kubernetes:
        return kubernetes_header(layout)
    command = f"narwhal deploy init --target {layout.target} --engine-key"
    secrets = (
        "spec.ssh.secretsFile names the secrets file init writes beside it: write it at "
        "mode 0600 with routerToken and engineKey, each 32 random bytes in hex."
    )
    check = f"narwhal deploy plan --fleet {layout.out} --run runs/deploy/first-deploy"
    paragraphs = [
        f"The reference layout for {layout.title}, which {layout.url} deploys.",
        f"It is the fleet {command} writes for {layout.machines_text}, with every value that "
        f"names your site left as {PLACEHOLDER} under a Set: comment."
        + (
            " It also names the witness host its page adds, a third host that runs no engine."
            if layout.witness
            else ""
        )
        + " Running init on your own hosts fills in what discovery finds.",
        f"Copy it to {layout.out}, set each {PLACEHOLDER}, and check it with {check}.",
        secrets,
        f"Every field: {deploy_init.FLEET_PAGE}",
    ]
    return [line for text in paragraphs for line in _wrap(text)]


def kubernetes_header(layout: Layout) -> list[str]:
    paragraphs = [
        f"The reference layout for {layout.title}, which {layout.url} deploys.",
        f"It holds the inputs a fleet needs for {layout.machines_text}, each left as "
        f"{PLACEHOLDER} under a Set: comment. discover derives the engines from every Ready, "
        "schedulable node that offers the GPU resource, the first discover pins the "
        "checkpoint's tree digest, and the controller generates the router token and engine "
        "key Secrets, which the fleet owns.",
        f"Copy it to {layout.out}, set each {PLACEHOLDER}, including metadata.namespace, and "
        f"check it with narwhal deploy plan --target kubernetes --fleet {layout.out}.",
        f"Every field: {deploy_init.FLEET_PAGE}",
    ]
    return [line for text in paragraphs for line in _wrap(text)]


def kubernetes_tree(layout: Layout) -> Any:
    """A Kubernetes layout's fleet spec: each input the controller cannot default, derive or
    generate, as a placeholder."""
    tree = deploy_init._Tree(("spec",))
    tree.todo(("engines", "image"), "the engine image by registry digest")
    tree.todo(("engines", "model", "name"), "the served model name")
    tree.todo(
        ("engines", "modelVolume", "persistentVolumeClaim", "claimName"),
        "the PersistentVolumeClaim that serves the staged checkpoint",
    )
    for site in layout.site:
        tree.todo(site.path, site.what)
    tree.todo(("slo", "ttftS"), "the first-token SLO target, in seconds")
    tree.todo(("slo", "tpotS"), "the time-per-output-token SLO target, in seconds")
    return tree


def fleet_text(layout: Layout) -> str:
    """The layout's fleet.yaml: for SSH hosts, init's fleet for its faked discovery, with its
    site values masked and its machines named as the layout names them."""
    if layout.kubernetes:
        return deploy_init.fleet_text(kubernetes_tree(layout), PLACEHOLDER, header(layout))
    written = initialize(layout)
    tree = written.tree
    if "nodes" in tree.root["engines"]:
        raise ValueError(f"init wrote {layout.name}'s engines, which discover derives")
    machines = engine_machines(layout)
    if machines != layout.engines:
        raise ValueError(f"discover places {layout.name}'s engines on {machines}")
    for site in layout.site:
        _mask(tree, site)
    if layout.witness:
        _add_witness(tree, layout)
    for path, lines in tree.comments.items():
        for label, name in layout.labels.items():
            lines = [line.replace(label, name) for line in lines]
        tree.comments[path] = lines
    return deploy_init.fleet_text(tree, written.namespace, header(layout))


def texts(layout: Layout) -> dict[str, str]:
    """Each file of the layout, by its name, as init and the page write it now."""
    return {FLEET: fleet_text(layout)}


def document(layout: Layout, name: str = FLEET) -> dict[str, Any]:
    """A shipped file of the layout, parsed."""
    loaded: dict[str, Any] = yaml.safe_load((DIRECTORY / layout.name / name).read_text())
    return loaded


# Setting the placeholders.

_INDEX = re.compile(r"\[\d+\]")


def fill(item: Any, settings: Mapping[str, Any], path: str = "") -> Any:
    """`item` with each placeholder set from `settings`: by its exact path, such as
    `spec.engines.nodes[2].node`, by its path with any index, `spec.engines.nodes[].node`, or,
    for a launch entry, by its variable. A placeholder `settings` does not name is an error."""
    if isinstance(item, dict):
        if set(item) == {"name", "value"} and item["value"] == PLACEHOLDER:
            return {**item, "value": settings[item["name"]]}
        return {k: fill(v, settings, f"{path}.{k}" if path else k) for k, v in item.items()}
    if isinstance(item, list):
        return [fill(v, settings, f"{path}[{i}]") for i, v in enumerate(item)]
    if item == PLACEHOLDER:
        if path in settings:
            return settings[path]
        return settings[_INDEX.sub("[]", path)]
    return item




def synthetic(layout: Layout) -> dict[str, Any]:
    """The settings of a Kubernetes layout for the tests' stub cluster."""
    from tests.deployment import kubernetes_cluster as stub

    return {
        "metadata.namespace": stub.NAMESPACE,
        "spec.engines.image": stub.IMAGE,
        "spec.engines.model.name": "served-model",
        "spec.engines.modelVolume.persistentVolumeClaim.claimName": "model",
        "spec.engines.resources.gpu": stub.GPU,
        "spec.engines.resources.rdma": stub.RDMA,
        "spec.slo.ttftS": "4",
        "spec.slo.tpotS": "0.1",
    }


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
