"""Build fleet documents, secrets files and release manifests for the spec tests."""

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
    """Build the `sha256:<hex>` digest of `seed`."""
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


def image(name: str) -> release_manifest.Image:
    """Build a linux/amd64 manifest image entry for `name`."""
    pinned = digest(name)
    platform = release_manifest.Platform(digest(name + "-manifest"), digest(name + "-id"))
    return release_manifest.Image(f"example.org/{name}@{pinned}", pinned, {"linux/amd64": platform})


def manifest(version: str = narwhal.__version__) -> release_manifest.Manifest:
    """Build the release manifest of `version` with every image and two engines."""
    chart = release_manifest.Chart(f"oci://example.org/charts/narwhal:{version}", digest("chart"))
    return release_manifest.Manifest(
        version,
        {name: image(name) for name in release_manifest.IMAGES},
        {"narwhal": chart},
        {"vllm": image("vllm"), "sglang": image("sglang")},
    )


def edited(document: Mapping[str, Any], settings: Mapping[str, object]) -> Document:
    """Copy `document` with dotted keys set and None keys removed."""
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
    """Copy a document with dotted key settings."""
    return edited


@pytest.fixture
def release() -> release_manifest.Manifest:
    """Release manifest of the installed Narwhal."""
    return manifest()


@pytest.fixture
def release_of() -> Callable[[str], release_manifest.Manifest]:
    """Build the release manifest of a version."""
    return manifest


@pytest.fixture
def manifest_file(tmp_path: Path, release: release_manifest.Manifest) -> Path:
    """Release manifest file of the installed Narwhal."""
    path = tmp_path / release_manifest.FILE_NAME
    path.write_bytes(release.encode())
    return path


@pytest.fixture
def known_hosts(tmp_path: Path) -> Path:
    """Known-hosts file for the SSH runner."""
    path = tmp_path / "known_hosts"
    path.write_text("host-a ssh-ed25519 AAAA\n")
    return path


@pytest.fixture
def write_secrets(tmp_path: Path) -> Callable[..., Path]:
    """Write a secrets file at mode 0600 or the given mode."""

    def write(secrets: object, mode: int = 0o600, name: str = "secrets.yaml") -> Path:
        path = tmp_path / name
        path.write_text(secrets if isinstance(secrets, str) else yaml.safe_dump(secrets))
        path.chmod(mode)
        return path

    return write


@pytest.fixture
def secrets_file(write_secrets: Callable[..., Path]) -> Path:
    """Secrets file with a router token."""
    return write_secrets({"routerToken": "r" * 64})


@pytest.fixture
def ssh_fleet(
    release: release_manifest.Manifest, secrets_file: Path, known_hosts: Path
) -> Document:
    """SSH fleet document with two engine hosts and one router."""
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
    """Kubernetes fleet document with a model claim."""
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
    """Write a document, text or bytes to a new fleet file."""
    count = iter(range(1_000_000))

    def write(document: object) -> Path:
        path = tmp_path / f"fleet-{next(count)}.yaml"
        if isinstance(document, bytes):
            path.write_bytes(document)
        else:
            path.write_text(document if isinstance(document, str) else yaml.safe_dump(document))
        return path

    return write


def observed(
    address: str = "10.0.0.1",
    *,
    gpus: int = 2,
    product: str = "H100",
    hca: bool = False,
    fabric: str = "",
    model: dict[str, Any] | None = None,
) -> Document:
    """Build a host inspection with GPUs, eth0 and an optional HCA on ib0."""
    interfaces = [{"ifname": "eth0", "addr_info": [{"local": address, "scope": "global"}]}]
    found: Document = {
        "hostname": address,
        "gpus": [{"id": str(n), "name": product} for n in range(gpus)],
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
                "gids": [{"index": 3, "type": "RoCE v2", "ndev": "ib0"}],
            }
        ]
    return found


@pytest.fixture
def observation() -> Callable[..., Document]:
    """Build a host inspection."""
    return observed
