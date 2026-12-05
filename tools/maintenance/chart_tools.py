"""Pinned helm, kubeconform, cluster and release tool binaries for the chart and release checks."""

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

DESCRIPTION = (
    "Install the pinned helm and kubeconform binaries that make chart-check runs. Download each "
    "tool for this machine, check it against the pinned SHA-256 and write the binary into the "
    "directory. Keep a binary in the directory when its SHA-256 equals the pinned one."
)

TOOLS = {
    "helm": {
        "version": "v4.3.2",
        "url": "https://get.helm.sh/helm-{version}-linux-{arch}.tar.gz",
        "member": "linux-{arch}/helm",
        "sha256": {
            "amd64": "d1c0278d46beab79582d7e50f5b3dc206944ba8e577cde618513fd07daa53983",
            "arm64": "df31cb61680ef728f82c770e5280dd565617bee6b039d37e85c677288be4bbb0",
        },
        "binary_sha256": {
            "amd64": "876242ea89b1fc07692e179d9abdc47028979fb64b20d85448e85193c8b04931",
            "arm64": "0a070741409d3ec702ae2732f15d2e148984fd48b9b5287b5143781f414e231f",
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
E2E_TOOLS: dict[str, dict] = {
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
        "version": "v1.37.3",
        "url": "https://dl.k8s.io/release/{version}/bin/linux/{arch}/kubectl",
        "member": None,
        "binary_sha256": {
            "amd64": "9a1b55af2795b25dd288dbef62387db9b5530087ab918d28c6ad067f2e3cb07c",
            "arm64": "da160b41491cc5c5e575d78bb665810fb900f70fad666d834094b24ec56d304f",
        },
    },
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
RELEASE_TOOLS: dict[str, dict] = {
    "cosign": {
        "version": "v3.1.6",
        "url": "https://github.com/sigstore/cosign/releases/download/{version}/cosign-linux-{arch}",
        "member": None,
        "binary_sha256": {
            "amd64": "318a99ade4156a0c4113aa983b46c0a0830fa7896a096c63121ee47b610a94c6",
            "arm64": "bbb2ebc765f483cf9fac42da8763dddc2b55b350ee12ea0c44a520a6d6d52334",
        },
    },
    "syft": {
        "version": "v1.57.2",
        "url": "https://github.com/anchore/syft/releases/download/{version}/"
        "syft_1.57.2_linux_{arch}.tar.gz",
        "member": "syft",
        "sha256": {
            "amd64": "ad92bd3ec1b94a3df01d4d0aec199afa9c42b72e86da436ff5f837914d32706b",
            "arm64": "8efe605309c98798e1ee0cffdcf8c05ca26819b4cd44c0b03650f1e963e9bdb6",
        },
        "binary_sha256": {
            "amd64": "17cc40c1e40dbfdeb8c84b6d9928909bceb793f22e8a8023ef408625f1d96ec5",
            "arm64": "2bbe674996bbe831dcc68fa50b0c5e68acd728c5d9da7cc68d88713a9ef6b748",
        },
    },
}
ENVTEST_TOOLS: dict[str, dict] = {
    "kube-apiserver": {
        "version": "v1.37.0",
        "url": "https://github.com/kubernetes-sigs/controller-tools/releases/download/"
        "envtest-{version}/envtest-{version}-linux-{arch}.tar.gz",
        "member": "controller-tools/envtest/kube-apiserver",
        "sha256": {
            "amd64": "f03faedfc68d2a78cee5cb02618bb44e7f67044f4c5fc957f72d3307fda61a9c",
            "arm64": "ff2a0cdcadd0a6b3181faa4758e28fc63b774d2e40f29f62645dd7fa0b881a2c",
        },
        "binary_sha256": {
            "amd64": "6207beb6d74effa86ccfdbd624c1699477755993d6056e41f90b65e6341b7f78",
            "arm64": "f1229806480c919ab835f7cf1a00358203ae7578bb09950caa3334a648c77e53",
        },
    },
    "etcd": {
        "version": "v1.37.0",
        "url": "https://github.com/kubernetes-sigs/controller-tools/releases/download/"
        "envtest-{version}/envtest-{version}-linux-{arch}.tar.gz",
        "member": "controller-tools/envtest/etcd",
        "sha256": {
            "amd64": "f03faedfc68d2a78cee5cb02618bb44e7f67044f4c5fc957f72d3307fda61a9c",
            "arm64": "ff2a0cdcadd0a6b3181faa4758e28fc63b774d2e40f29f62645dd7fa0b881a2c",
        },
        "binary_sha256": {
            "amd64": "6f27ae12fec11d33dafbce9ca8dff02bd15447355dac90b311270896e72513fa",
            "arm64": "015d5c5d3e8f287a04bad70123469f605eb53d544c76390e55c46feb966d1d40",
        },
    },
}
ARCHES = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


def sha256(data: bytes) -> str:
    """SHA-256 of the data as hex."""
    return hashlib.sha256(data).hexdigest()


def installed(path: Path, pinned: str) -> bool:
    """Whether the path holds a regular file with the pinned SHA-256."""
    return path.is_file() and not path.is_symlink() and sha256(path.read_bytes()) == pinned


def install(
    directory: Path, e2e: bool = False, release: bool = False, envtest: bool = False
) -> None:
    """Download each pinned tool that the directory lacks and write its verified binary there."""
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
        **(ENVTEST_TOOLS if envtest else {}),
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
    """Install the pinned tools in the directory given on the command line."""
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument("directory", type=Path, help="directory that receives the binaries")
    parser.add_argument(
        "--e2e",
        action="store_true",
        help="also install the kind, kubectl and istioctl that make chart-e2e runs",
    )
    parser.add_argument(
        "--release",
        action="store_true",
        help="also install the cosign and syft that the release workflow and make "
        "release-dry-run run",
    )
    parser.add_argument(
        "--envtest",
        action="store_true",
        help="also install the kube-apiserver and etcd that the API server tests run",
    )
    args = parser.parse_args()
    install(args.directory, args.e2e, args.release, args.envtest)


if __name__ == "__main__":
    main()
