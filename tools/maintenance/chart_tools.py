"""Install the pinned helm and kubeconform that `make chart-check` runs.

`python tools/maintenance/chart_tools.py <directory>` downloads each tool's release archive for
this machine, checks it against the SHA-256 pinned here, and writes the binary into the
directory. A binary already there is kept only while its own SHA-256 equals the pinned one.
With `--e2e` it also installs the kind, kubectl and istioctl that `make chart-e2e` runs, and
with `--release` the cosign and syft that `make release-dry-run` and the release workflow run.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import platform
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

# Each tool: its version, its archive URL and member, and by machine the SHA-256 of the archive
# and of the binary in it.
TOOLS = {
    "helm": {
        "version": "v3.22.1",
        "url": "https://get.helm.sh/helm-{version}-linux-{arch}.tar.gz",
        "member": "linux-{arch}/helm",
        "sha256": {
            "amd64": "896cf63684a42a723d61c980369d6e588330927deb13676ca0d85006dd6da0ea",
            "arm64": "4c29e286b279d170fa048ddfc3e4e83dcd069ca9c52102766ba672d7149e694d",
        },
        "binary_sha256": {
            "amd64": "46aeab5e043f62d01f7c168823b392cabc1cea3807b67906296290483791be43",
            "arm64": "2bd1b649ef89175bc0ae1e0fa7de7e0583a5b0401de9896b644b8acbcae1ba64",
        },
    },
    "kubeconform": {
        "version": "v0.8.0",
        "url": "https://github.com/yannh/kubeconform/releases/download/{version}/"
        "kubeconform-linux-{arch}.tar.gz",
        "member": "kubeconform",
        "sha256": {
            "amd64": "9bc2bffbf71f261128533edaf912153948b7ff238f9a531ae6d34466ec287883",
            "arm64": "1f53fc8e81258197a35e8603054162a5af1de8c5af13746c71ab680d9534ed87",
        },
        "binary_sha256": {
            "amd64": "457722b36e98d7bdbc91525e594951ef5d7ea3a29da2d13b9b28a2fb8a5097b7",
            "arm64": "7e77b104b3ae696389f91971c60fd58c72f1f3dc218f139df67a1b070959c012",
        },
    },
}
# The tools of `make chart-e2e`: kind and kubectl are released as plain binaries, so the download
# is the binary, and istioctl as an archive.
E2E_TOOLS = {
    "kind": {
        "version": "v0.33.0",
        "url": "https://github.com/kubernetes-sigs/kind/releases/download/{version}/"
        "kind-linux-{arch}",
        "member": None,
        "binary_sha256": {
            "amd64": "aee6151561422756b764a4ae28e7f44cda5af5a9eead3cc9985112b1de8d8e0d",
            "arm64": "20022bee6cfcd5086cb7234d218e3454e6090022f2a8f55d1fa7fcf42c3867a2",
        },
    },
    "kubectl": {
        "version": "v1.37.0",
        "url": "https://dl.k8s.io/release/{version}/bin/linux/{arch}/kubectl",
        "member": None,
        "binary_sha256": {
            "amd64": "6129359f4e1f3848a5572ccb0b26cf28b8ca08cef38c95a765b2f64a2c961a2f",
            "arm64": "922df28df248cc00a9e025f947704f1d1482de64ece54cfe57e61f19eaf1eef3",
        },
    },
    # Installs Istio, the Gateway implementation of the gateway checks.
    "istioctl": {
        "version": "1.32.0",
        "url": "https://github.com/istio/istio/releases/download/{version}/"
        "istioctl-{version}-linux-{arch}.tar.gz",
        "member": "istioctl",
        "sha256": {
            "amd64": "4771175dec92527cd90ddc7edb3b3abcb32ca2f3bc32b31aa31e0b12ad36f897",
            "arm64": "6ddfad272f4faa34ef5177e568b7473de2b17ac0464668aea93bf8a450fbbc8a",
        },
        "binary_sha256": {
            "amd64": "b9c08a274c4ea60dd2e3ba4634f131347687d31b8a27d21e7ceed4a513b1352e",
            "arm64": "7b18345df0c6d83a206df7b22c821fc008fdb6269ec871eb1589889d0f123bde",
        },
    },
}
# The signing and SBOM tools of the release workflow and `make release-dry-run`. cosign is
# released as a plain binary, syft as an archive.
RELEASE_TOOLS = {
    "cosign": {
        "version": "v3.1.4",
        "url": "https://github.com/sigstore/cosign/releases/download/{version}/cosign-linux-{arch}",
        "member": None,
        "binary_sha256": {
            "amd64": "424e2c97d0b45fd7a6b608a87f090f35633f4c23ece5f092d48bba11aaf4bbfa",
            "arm64": "ade83b7aac62e131cacfe96d958948b2150cc9efec46a570a2649b8e27dedad2",
        },
    },
    "syft": {
        "version": "v1.57.0",
        "url": "https://github.com/anchore/syft/releases/download/{version}/"
        "syft_1.57.0_linux_{arch}.tar.gz",
        "member": "syft",
        "sha256": {
            "amd64": "9c077a7d43029b3b13e98a8db720661e700c4d58db6352153a06395ae4a2a704",
            "arm64": "410cbfa0ae0f63246bc0057843760b1de2833cd23919e025e368fd7681308cdb",
        },
        "binary_sha256": {
            "amd64": "103469021520fc36c94fe5d2139bb45506f520a8043c61b8dcb161053933ba9e",
            "arm64": "16681d296eb9d4c89ffb9556609a8e4b31e370b3b7b4027829338c4190b254e5",
        },
    },
}
ARCHES = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def installed(path: Path, pinned: str) -> bool:
    """Whether `path` is a regular file whose content is the pinned binary."""
    return path.is_file() and not path.is_symlink() and sha256(path.read_bytes()) == pinned


def install(directory: Path, e2e: bool = False, release: bool = False) -> None:
    if sys.platform != "linux":
        raise SystemExit(
            "chart_tools installs Linux binaries; install helm and kubeconform yourself"
        )
    arch = ARCHES.get(platform.machine())
    if arch is None:
        raise SystemExit(f"no pinned chart tools for {platform.machine()}")
    directory.mkdir(parents=True, exist_ok=True)
    tools: dict[str, dict] = {
        **TOOLS,
        **(E2E_TOOLS if e2e else {}),
        **(RELEASE_TOOLS if release else {}),
    }
    for name, tool in tools.items():
        target = directory / name
        if installed(target, tool["binary_sha256"][arch]):
            continue
        url = tool["url"].format(version=tool["version"], arch=arch)
        with urllib.request.urlopen(url, timeout=120) as response:
            data = response.read()
        if tool["member"] is None:
            binary = data
        else:
            observed = sha256(data)
            if observed != tool["sha256"][arch]:
                raise SystemExit(f"{url} has SHA-256 {observed}, not the pinned one")
            member = tool["member"].format(arch=arch)
            with tarfile.open(fileobj=io.BytesIO(data)) as archive:
                stream = archive.extractfile(member)
                if stream is None:
                    raise SystemExit(f"{url} holds no {member}")
                binary = stream.read()
        if sha256(binary) != tool["binary_sha256"][arch]:
            raise SystemExit(f"{url} differs from the pinned binary")
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as pending:
            pending.write(binary)
        os.chmod(pending.name, 0o755)
        os.replace(pending.name, target)
        print(f"installed {name} {tool['version']} in {target}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "directory", type=Path, help="directory for the helm and kubeconform binaries"
    )
    parser.add_argument(
        "--e2e", action="store_true", help="also install the kind and kubectl of make chart-e2e"
    )
    parser.add_argument(
        "--release",
        action="store_true",
        help="also install the cosign and syft of the release workflow and make release-dry-run",
    )
    args = parser.parse_args()
    install(args.directory, args.e2e, args.release)


if __name__ == "__main__":
    main()
