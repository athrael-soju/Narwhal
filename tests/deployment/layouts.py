"""The reference layouts under `deploy/layouts`, one for each getting-started page.

Each layout's `fleet.yaml` is the NarwhalFleet `narwhal deploy init` writes for the page's
machines, from faked discovery, with each value that names the site, such as a node's name, an
address or an interface, set back to the placeholder `plan` refuses. The two-host SSH layout
also adds the witness host, as its page tells the operator to. A Kubernetes layout's
`values.yaml` holds the narwhal chart's values its page installs the controller with.

`python -m tests.deployment.layouts` writes the layouts, and `test_reference_layouts` fails
while a file differs from what init writes now. `python -m tests.deployment.layouts --filled DIR`
writes each Kubernetes layout's chart values with its fleet, every placeholder set to a
synthetic value, for `make chart-check` to render.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import io
import json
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

from narwhal.deployment import deploy_init, placeholders
from narwhal.dev import cli
from narwhal.observability.stack.chart_dashboard import chart_dashboard

ROOT = Path(__file__).resolve().parents[2]
DIRECTORY = ROOT / "deploy" / "layouts"
PAGES = deploy_init.DOCS + "deploy/getting-started/"
PLACEHOLDER = placeholders.PLACEHOLDER
FLEET, VALUES = "fleet.yaml", "values.yaml"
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
    engine's machine in init's layout, and the site values the operator sets."""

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
    def files(self) -> tuple[str, ...]:
        return (FLEET, VALUES) if self.kubernetes else (FLEET,)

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


def _engine_nodes(count: int, first: str, second: str = "") -> tuple[Site, ...]:
    which = [first, second or first]
    return tuple(
        Site(("engines", "nodes", index, "node"), which[index % 2]) for index in range(count)
    )


def _interfaces(count: int, what: str) -> tuple[Site, ...]:
    return tuple(Site(("engines", "nodes", i, "fabricInterface"), what) for i in range(count))


GPU = Site(
    ("engines", "resources", "gpu"),
    "the extended resource the nodes' GPU device plugin offers, the same on every engine node",
)
DESTINATION = "the SSH destination of {}, such as deploy@<host>"

LAYOUTS = (
    Layout(
        name="ssh-one-host",
        page="SSH-One-Host",
        target="ssh",
        title="one SSH host",
        machines_text="one host with two GPUs",
        engines=(0, 0),
        site=(
            *_interfaces(
                2, "the interface of node-1's default route, which carries KV between its engines"
            ),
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
            *(
                site
                for n in (0, 1)
                for site in (
                    Site(
                        ("engines", "nodes", n, "fabricInterface"),
                        f"the interface of node-{n + 1}'s HCA port, which carries KV",
                    ),
                    Site(("engines", "nodes", n, "rdma", "gidIndex"), "the HCA port's GID index"),
                    Site(
                        ("engines", "nodes", n, "rdma", "roceMode"),
                        "v2, v1 or infiniband, the HCA port's link",
                    ),
                )
            ),
            Site(
                ("engines", "launch", "NARWHAL_TRANSFER_NET_DEVICES"),
                "the HCA and port the engines send KV through, such as <hca>:1, the same on "
                "every engine host; give each engine its own NARWHAL_NODE_<n>_TRANSFER_NET_DEVICES "
                "when they differ",
            ),
            Site(
                ("engines", "launch", "NARWHAL_TRANSFER_DEVICES"),
                'that HCA\'s verbs device, as a JSON list such as ["/dev/infiniband/uverbs0"]',
            ),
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
        site=(GPU, *_engine_nodes(2, "the GPU node's name, the same for both engines")),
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
            *_engine_nodes(4, "the first GPU node's name", "the second GPU node's name"),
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
        if layout.kubernetes:
            nodes = [copy.deepcopy(dict(node)) for node in layout.nodes]
            stack.enter_context(patch.object(deploy_init, "cluster_nodes", lambda env, logs: nodes))
        else:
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


def _engine_machines(layout: Layout, spec: Mapping[str, Any]) -> tuple[int, ...]:
    """Each engine's machine in `spec`, by the machine's order in discovery."""
    names = (
        [str(node["metadata"]["name"]) for node in layout.nodes]
        if layout.kubernetes
        else [f"node-{n}" for n in range(1, len(layout.hosts) + 1)]
    )
    return tuple(names.index(entry["node"]) for entry in spec["engines"]["nodes"])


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


def _add_witness(tree: Any) -> None:
    """The third host that runs narwhal-witness, as the two-host page adds it."""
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
    command = f"narwhal deploy init --target {layout.target} --engine-key"
    if layout.kubernetes:
        secrets = (
            "The fleet names the Secrets router-token-v1, key token, and engine-key-v1, key key, "
            "which init writes beside it: create each with 32 random bytes in hex."
        )
        check = f"narwhal deploy plan --target kubernetes --fleet {layout.out}"
    else:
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
        + f" Running init on your own {'cluster' if layout.kubernetes else 'hosts'} fills in "
        "what discovery finds.",
        f"Copy it to {layout.out}, set each {PLACEHOLDER}"
        + (", including metadata.namespace" if layout.kubernetes else "")
        + f", and check it with {check}.",
        secrets,
        f"Every field: {deploy_init.FLEET_PAGE}",
    ]
    return [line for text in paragraphs for line in _wrap(text)]


def fleet_text(layout: Layout) -> str:
    """The layout's fleet.yaml: init's fleet for its faked discovery, with its site values
    masked and its machines named as the layout names them."""
    written = initialize(layout)
    tree = written.tree
    machines = _engine_machines(layout, tree.root)
    if machines != layout.engines:
        raise ValueError(f"init placed {layout.name}'s engines on {machines}")
    for site in layout.site:
        _mask(tree, site)
    if layout.witness:
        _add_witness(tree)
    for path, lines in tree.comments.items():
        for label, name in layout.labels.items():
            lines = [line.replace(label, name) for line in lines]
        tree.comments[path] = lines
    return deploy_init.fleet_text(tree, written.namespace, header(layout))


# The narwhal chart's values of a Kubernetes layout, as its page writes controller.yaml.

CHART_VALUES: dict[str, Any] = {
    "state": {"storageClassName": PLACEHOLDER, "size": "200Gi"},
    "monitoring": {
        "enabled": True,
        "prometheus": {"image": PLACEHOLDER},
        "grafana": {
            "image": PLACEHOLDER,
            "admin": {"secretName": "grafana-admin", "userKey": "user", "passwordKey": "password"},
        },
    },
}
CHART_COMMENTS = {
    ("state",): ["The volume of the controller's run directories, profiles and calibration."],
    ("state", "storageClassName"): ["Set: a ReadWriteMany storage class"],
    ("monitoring", "prometheus", "image"): ["Set: the Prometheus image by registry digest"],
    ("monitoring", "grafana", "image"): ["Set: the Grafana image by registry digest"],
    ("monitoring", "grafana", "admin"): [
        "The Secret of Grafana's admin login, which the page creates."
    ],
}


def values_text(layout: Layout) -> str:
    paragraphs = [
        f"The narwhal chart's values for {layout.title}, which {layout.url} installs the "
        "controller with. They hold no fleet, so the controller waits for the fleet in "
        "fleet.yaml.",
        f"Copy them to config/helm/controller.yaml and set each {PLACEHOLDER}. Where the nodes' "
        "default container runtime exposes no GPUs, also add runtimeClassNames with the GPU "
        "RuntimeClass, and set it in the fleet's spec.engines.resources.runtimeClassName.",
        "Every value: deploy/helm/narwhal/values.yaml.",
    ]
    lines = [f"# {line}" for text in paragraphs for line in _wrap(text)]
    return "\n".join([*lines, "", *deploy_init.yaml_lines(CHART_VALUES, CHART_COMMENTS)]) + "\n"


def texts(layout: Layout) -> dict[str, str]:
    """Each file of the layout, by its name, as init and the page write it now."""
    found = {FLEET: fleet_text(layout)}
    if layout.kubernetes:
        found[VALUES] = values_text(layout)
    return found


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


def machine_settings(layout: Layout, machines: Sequence[str]) -> dict[str, str]:
    """Each engine's node, from the machine names `machines` in discovery's order."""
    return {
        f"spec.engines.nodes[{index}].node": machines[machine]
        for index, machine in enumerate(layout.engines)
    }


def filled_values(layout: Layout, settings: Mapping[str, Any]) -> dict[str, Any]:
    """The layout's chart values with its fleet, as one release, every placeholder set: the
    chart's own synthetic images and storage, and the fleet filled from `settings`."""
    from tests.deployment import chart_fixtures, kubernetes_cluster

    values = fill(
        document(layout, VALUES),
        {
            "state.storageClassName": "shared",
            "monitoring.prometheus.image": chart_fixtures.PROMETHEUS_IMAGE,
            "monitoring.grafana.image": chart_fixtures.GRAFANA_IMAGE,
        },
    )
    fleet = fill(document(layout), settings)
    # The release stamps images.narwhal, and the page gives the dashboard with --set-file.
    values["images"] = {"narwhal": kubernetes_cluster.NARWHAL_IMAGE}
    values["monitoring"]["grafana"]["dashboard"] = chart_dashboard()
    values["fleet"] = fleet["spec"]
    return values


def synthetic(layout: Layout) -> dict[str, Any]:
    """The settings of a Kubernetes layout for the tests' stub cluster."""
    from tests.deployment import kubernetes_cluster as stub

    return {
        "metadata.namespace": stub.NAMESPACE,
        "spec.images.haproxy": stub.HAPROXY_IMAGE,
        "spec.images.fabric": stub.FABRIC_IMAGE,
        "spec.engines.image": stub.IMAGE,
        "spec.engines.model.name": "served-model",
        "spec.engines.model.treeSha256": stub.TREE,
        "spec.engines.modelVolume.persistentVolumeClaim.claimName": "model",
        "spec.engines.resources.gpu": stub.GPU,
        "spec.engines.resources.rdma": stub.RDMA,
        "spec.engines.nodes[].fabricInterface": "fabric0",
        "spec.engines.nodes[].rdma.gidIndex": 0,
        "spec.engines.nodes[].rdma.roceMode": "infiniband",
        "spec.slo.ttftS": "4",
        "spec.slo.tpotS": "0.1",
        "NARWHAL_TRANSFER_NET_DEVICES": "hca0:1",
        "NARWHAL_TRANSFER_DEVICES": '["/dev/infiniband/uverbs0"]',
        **machine_settings(layout, list(stub.NODES.values())),
    }


def write(directory: Path = DIRECTORY) -> None:
    for layout in LAYOUTS:
        (directory / layout.name).mkdir(parents=True, exist_ok=True)
        for name, text in texts(layout).items():
            (directory / layout.name / name).write_text(text)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--filled",
        type=Path,
        metavar="DIR",
        help="write each Kubernetes layout's filled chart values to DIR/layout-<name>.json",
    )
    args = parser.parse_args(argv)
    if args.filled is None:
        write()
        return 0
    for layout in KUBERNETES:
        values = filled_values(layout, synthetic(layout))
        path = args.filled / f"layout-{layout.name}.json"
        path.write_text(json.dumps(values, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
