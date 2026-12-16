"""Fixtures for the spec tests: release manifests, fleet documents, secrets and observations."""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml

import narwhal
from narwhal.deployment.spec import release_manifest
from narwhal.deployment.spec.fleet_resource.identity import API_VERSION, KIND, NAME

Document = dict[str, Any]


def digest(seed: str) -> str:
    """SHA-256 digest of a seed, in the sha256: form."""
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


def image(name: str) -> release_manifest.Image:
    """Pinned image of example.org with one linux/amd64 platform."""
    pinned = digest(name)
    platform = release_manifest.Platform(digest(name + "-manifest"), digest(name + "-id"))
    return release_manifest.Image(f"example.org/{name}@{pinned}", pinned, {"linux/amd64": platform})


def manifest(version: str = narwhal.__version__) -> release_manifest.Manifest:
    """Release manifest of a version with every image, one chart and two engine images."""
    chart = release_manifest.Chart(f"oci://example.org/charts/narwhal:{version}", digest("chart"))
    return release_manifest.Manifest(
        version,
        {name: image(name) for name in release_manifest.IMAGES},
        {"narwhal": chart},
        {"vllm": image("vllm"), "sglang": image("sglang")},
    )


def edited(document: Mapping[str, Any], settings: Mapping[str, object]) -> Document:
    """Copy of a document with dotted paths set, appended or deleted."""
    found = copy.deepcopy(dict(document))
    for dotted, value in settings.items():
        *parents, key = dotted.split(".")
        node: Any = found
        for part in parents:
            node = node[int(part)] if isinstance(node, list) else node.setdefault(part, {})
        index: Any = int(key) if isinstance(node, list) else key
        if value is None:
            del node[index]
        elif isinstance(node, list) and index == len(node):
            node.append(copy.deepcopy(value))
        else:
            node[index] = copy.deepcopy(value)
    return found


@pytest.fixture
def edit() -> Callable[[Mapping[str, Any], Mapping[str, object]], Document]:
    """Function that edits a copy of a document by dotted paths."""
    return edited


@pytest.fixture
def release() -> release_manifest.Manifest:
    """Release manifest of the installed Narwhal version."""
    return manifest()


@pytest.fixture
def release_of() -> Callable[[str], release_manifest.Manifest]:
    """Function that makes the release manifest of a version."""
    return manifest


@pytest.fixture
def manifest_file(tmp_path: Path, release: release_manifest.Manifest) -> Path:
    """Release manifest file in the test directory."""
    path = tmp_path / release_manifest.FILE_NAME
    path.write_bytes(release.encode())
    return path


@pytest.fixture
def known_hosts(tmp_path: Path) -> Path:
    """Known-hosts file with one host key."""
    path = tmp_path / "known_hosts"
    path.write_text("host-a ssh-ed25519 AAAA\n")
    return path


@pytest.fixture
def write_secrets(tmp_path: Path) -> Callable[..., Path]:
    """Function that writes a secrets file with a given mode."""

    def write(secrets: object, mode: int = 0o600, name: str = "secrets.yaml") -> Path:
        path = tmp_path / name
        path.write_text(secrets if isinstance(secrets, str) else yaml.safe_dump(secrets))
        path.chmod(mode)
        return path

    return write


@pytest.fixture
def secrets_file(write_secrets: Callable[..., Path]) -> Path:
    """Private secrets file with a router token."""
    return write_secrets({"routerToken": "r" * 64})


@pytest.fixture
def ssh_fleet(
    release: release_manifest.Manifest, secrets_file: Path, known_hosts: Path
) -> Document:
    """Complete fleet document for two SSH hosts."""
    return {
        "apiVersion": API_VERSION,
        "kind": KIND,
        "metadata": {"name": NAME},
        "spec": {
            "release": {
                "version": release.version,
                "manifestSha256": release_manifest.sha256(release.encode()),
            },
            "engines": {
                "image": digest("engine"),
                "model": {"name": "test-model", "treeSha256": "a" * 64},
            },
            "ssh": {
                "knownHosts": str(known_hosts),
                "secretsFile": str(secrets_file),
                "hosts": [
                    {"name": "node-1", "destination": "deploy@10.0.0.1"},
                    {"name": "node-2", "destination": "deploy@10.0.0.2"},
                ],
                "router": {"url": "http://10.0.0.1:8000"},
                "modelDir": "/models/test-model",
                "runDir": "/srv/runs",
            },
        },
    }


@pytest.fixture
def kubernetes_fleet() -> Document:
    """Smallest fleet document for Kubernetes."""
    return {
        "apiVersion": API_VERSION,
        "kind": KIND,
        "metadata": {"name": NAME, "namespace": "inference"},
        "spec": {
            "engines": {
                "model": {"name": "test-model"},
                "modelVolume": {"persistentVolumeClaim": {"claimName": "models"}},
            },
        },
    }


@pytest.fixture
def write_yaml(tmp_path: Path) -> Callable[[object], Path]:
    """Function that writes a document to a new YAML file."""
    count = iter(range(1_000_000))

    def write(document: object) -> Path:
        path = tmp_path / f"fleet-{next(count)}.yaml"
        if isinstance(document, bytes):
            path.write_bytes(document)
        else:
            path.write_text(document if isinstance(document, str) else yaml.safe_dump(document))
        return path

    return write


def roce_gids(address: str, interface: str = "ib0") -> list[dict[str, Any]]:
    """GID table of a RoCE port."""
    gids = ("fe80::1", "fe80::1", f"::ffff:{address}", f"::ffff:{address}")
    types = ("IB/RoCE v1", "RoCE v2") * 2
    return [
        {"index": index, "type": kind, "ndev": interface, "gid": gid}
        for index, (kind, gid) in enumerate(zip(types, gids, strict=True))
    ]


def observed(
    address: str = "10.0.0.1",
    *,
    gpus: int = 2,
    product: str = "H100",
    hca: bool = False,
    fabric: str = "",
    model: dict[str, Any] | None = None,
    nvlink: bool = False,
) -> Document:
    """Probe observation of a host with GPUs, a default route and, on request, an HCA or NVLink."""
    interfaces = [{"ifname": "eth0", "addr_info": [{"local": address, "scope": "global"}]}]
    found: Document = {
        "hostname": address,
        "gpus": [
            {
                "id": str(n),
                "name": product,
                **({"nvlink": [str(m) for m in range(gpus) if m != n]} if nvlink else {}),
            }
            for n in range(gpus)
        ],
        "gpu_error": None,
        "gpu_devices": gpus > 0,
        "interfaces": interfaces,
        "routes": [{"dev": "eth0", "gateway": "10.0.0.254"}],
        "hcas": [],
        "bridges": [],
        "model": model,
    }
    if hca:
        interfaces.append({"ifname": "ib0", "addr_info": [{"local": fabric, "scope": "global"}]})
        found["hcas"] = [
            {
                "device": "mlx5_0",
                "port": 1,
                "state": "4: ACTIVE",
                "link_layer": "Ethernet",
                "verbs": "/dev/infiniband/uverbs0",
                "netdevs": ["ib0"],
                "gids": roce_gids(fabric),
            }
        ]
    return found


@pytest.fixture
def gid_table() -> Callable[..., list[dict[str, Any]]]:
    """Factory for RoCE GID tables."""
    return roce_gids


@pytest.fixture
def observation() -> Callable[..., Document]:
    """Function that makes the probe observation of a host."""
    return observed
