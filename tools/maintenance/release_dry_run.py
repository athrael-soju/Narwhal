"""Rehearse the release's image and chart publishing against a throwaway local registry.

`make release-dry-run` runs this. It builds the controller image from the working tree,
packages both charts with `release_artifacts.py` as the release workflow does, and pushes all
three to a `registry:3` container that listens on a loopback port. It generates a cosign key
pair in a temporary directory, writes the image's SBOM with syft, signs the image and both
charts, attaches the SBOM as a signed attestation, and checks that `cosign verify` accepts each
signature with the throwaway key and refuses it with another. It then pulls the narwhal chart
back from the registry and checks that its default `images.narwhal` names the pushed digest.

Nothing reaches a public registry or the Sigstore services. cosign signs with the key, skips
the signing config and the transparency log, and verifies without them, and cosign, syft and helm
run with HTTPS_PROXY and HTTP_PROXY set to a closed loopback port, so a request to any host but
the local registry fails the run. Only docker reads from Docker Hub: the Dockerfile's base image
and `registry:3`, each pinned by digest, when they are not cached.

The registry container, the image tag, the keys and every file are removed at the end. It
prints one JSON line per check and fails on the first one that does not hold.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
import uuid
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "maintenance"))

import release_artifacts

REGISTRY_IMAGE = (
    "registry:3.1.2@sha256:82f6ff4a7f982960c8aa51617fea3aabc485df6e55cce80d22deb1de36f1bc3c"
)
SOURCE = "https://github.com/athrael-soju/Narwhal"
# A closed loopback port: a proxied request fails at once. Go programs never proxy loopback.
DEAD_PROXY = "http://127.0.0.1:9"
# Sign with the key alone: no signing config, no Fulcio, no transparency log upload. The
# signature is a Sigstore bundle stored as an OCI referrer, as the release workflow's are.
OFFLINE_SIGN = (
    "--yes", "--tlog-upload=false", "--use-signing-config=false", "--new-bundle-format=true"
)  # fmt: skip
# Verify with the key alone, without a transparency log entry.
OFFLINE_VERIFY = ("--insecure-ignore-tlog=true", "--new-bundle-format=true")


def report(check: str, **fields: object) -> None:
    print(json.dumps({"check": check, **fields}), flush=True)


def offline_environment(scratch: Path) -> dict[str, str]:
    """The environment of cosign, syft and helm: a private home and a closed proxy."""
    home = scratch / "home"
    home.mkdir(exist_ok=True)
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "DOCKER_CONFIG": str(home / ".docker"),
        "TUF_ROOT": str(home / ".sigstore" / "root"),
        "HTTPS_PROXY": DEAD_PROXY,
        "HTTP_PROXY": DEAD_PROXY,
        "https_proxy": DEAD_PROXY,
        "http_proxy": DEAD_PROXY,
        "NO_PROXY": "localhost,127.0.0.1",
        "no_proxy": "localhost,127.0.0.1",
        "COSIGN_PASSWORD": "",
        "SYFT_CHECK_FOR_APP_UPDATE": "false",
        "SYFT_REGISTRY_INSECURE_USE_HTTP": "true",
    }


def sign_command(cosign: str, key: Path, reference: str) -> list[str]:
    return [cosign, "sign", *OFFLINE_SIGN, "--allow-http-registry", "--key", str(key), reference]


def attest_command(cosign: str, key: Path, predicate: Path, reference: str) -> list[str]:
    return [
        cosign, "attest", *OFFLINE_SIGN, "--allow-http-registry", "--key", str(key),
        "--type", "spdxjson", "--predicate", str(predicate), reference,
    ]  # fmt: skip


def verify_command(cosign: str, key: Path, reference: str, attestation: bool = False) -> list[str]:
    action = ["verify-attestation", "--type", "spdxjson"] if attestation else ["verify"]
    return [
        cosign, *action, *OFFLINE_VERIFY, "--allow-http-registry", "--key", str(key),
        "--output", "json", reference,
    ]  # fmt: skip


def run(
    args: Sequence[str], env: dict[str, str] | None = None, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(list(args), env=env, cwd=cwd, capture_output=True, text=True)
    if result.returncode != 0:
        raise SystemExit(
            f"{Path(args[0]).name} {args[1]} exited {result.returncode}:\n"
            f"{result.stdout}{result.stderr}"
        )
    return result


def refused(args: Sequence[str], env: dict[str, str]) -> bool:
    return subprocess.run(list(args), env=env, capture_output=True, text=True).returncode != 0


def wait_for_registry(address: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    while True:
        try:
            with opener.open(f"http://{address}/v2/", timeout=2) as response:
                if response.status == 200:
                    return
        except (urllib.error.URLError, OSError):
            pass
        if time.monotonic() > deadline:
            raise SystemExit(f"the local registry at {address} did not start")
        time.sleep(0.5)


def project_version() -> str:
    return tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]


def dry_run(tools: Path, version: str, docker: str) -> None:
    cosign, syft, helm = (str(tools / name) for name in ("cosign", "syft", "helm"))
    for tool in (cosign, syft, helm):
        if not os.access(tool, os.X_OK):
            raise SystemExit(f"{tool} is missing: run make release-tools first")
    scratch = Path(tempfile.mkdtemp(prefix="narwhal-release-dry-run-"))
    env = offline_environment(scratch)
    name = f"narwhal-release-dry-run-{uuid.uuid4().hex[:12]}"
    container = ""
    tag = ""
    try:
        container = run(
            [docker, "run", "--detach", "--rm", "--name", name, "--publish", "127.0.0.1::5000",
             REGISTRY_IMAGE]
        ).stdout.strip()  # fmt: skip
        port = run([docker, "port", container, "5000/tcp"]).stdout.split()[0].rsplit(":", 1)[1]
        address = f"localhost:{port}"
        wait_for_registry(address)
        report("registry", address=address, image=REGISTRY_IMAGE)

        image = f"{address}/narwhal"
        tag = f"{image}:{version}"
        revision = run(["git", "rev-parse", "HEAD"], cwd=ROOT).stdout.strip()
        run(
            [docker, "build", "--label", f"org.opencontainers.image.source={SOURCE}",
             "--label", f"org.opencontainers.image.revision={revision}",
             "--label", f"org.opencontainers.image.version={version}", "--tag", tag, str(ROOT)]
        )  # fmt: skip
        run([docker, "push", tag])
        digest = release_artifacts.image_digest(tag, docker)
        pinned = f"{image}@{digest}"
        report("image", reference=pinned)

        charts = release_artifacts.package(version, pinned, scratch / "charts", helm)
        release_artifacts.verify(scratch / "charts", version, pinned)
        pushed = {
            chart: release_artifacts.push_chart(
                archive, f"oci://{address}/charts", helm, plain_http=True
            )
            for chart, archive in charts.items()
        }
        report("charts", version=version, digests=pushed)

        keys = scratch / "keys"
        other = scratch / "other"
        for directory in (keys, other):
            directory.mkdir()
            run([cosign, "generate-key-pair", "--output-key-prefix", "cosign"], env, directory)
        key, public, wrong = keys / "cosign.key", keys / "cosign.pub", other / "cosign.pub"

        sbom = scratch / "sbom.spdx.json"
        run([syft, "scan", f"registry:{pinned}", "--quiet", "--output", f"spdx-json={sbom}"], env)
        packages = len(json.loads(sbom.read_text()).get("packages", []))
        if packages == 0:
            raise SystemExit("syft found no packages in the image")
        report("sbom", packages=packages)

        signed = [pinned, *(f"{address}/charts/{chart}@{d}" for chart, d in pushed.items())]
        for reference in signed:
            run(sign_command(cosign, key, reference), env)
        run(attest_command(cosign, key, sbom, pinned), env)
        for reference in signed:
            run(verify_command(cosign, public, reference), env)
            if not refused(verify_command(cosign, wrong, reference), env):
                raise SystemExit(f"cosign verify accepted {reference} with another key")
        run(verify_command(cosign, public, pinned, attestation=True), env)
        if not refused(verify_command(cosign, wrong, pinned, attestation=True), env):
            raise SystemExit("cosign verify-attestation accepted the SBOM with another key")
        report("signatures", verified=signed, sbom_attestation=pinned)

        pulled = scratch / "pulled"
        pulled.mkdir()
        for chart in pushed:
            run(
                [helm, "pull", f"oci://{address}/charts/{chart}", "--version", version,
                 "--plain-http", "--destination", str(pulled)],
                env,
            )  # fmt: skip
        release_artifacts.verify(pulled, version, pinned)
        report("stamp", chart="narwhal", version=version, image=pinned)
    finally:
        if container:
            subprocess.run([docker, "rm", "--force", container], capture_output=True)
        if tag:
            subprocess.run([docker, "image", "rm", tag], capture_output=True)
        shutil.rmtree(scratch, ignore_errors=True)
    report("cleanup", container=name, removed=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--tools", type=Path, required=True, help="directory of cosign, syft, helm")
    parser.add_argument("--version", default=None, help="chart version (pyproject.toml's)")
    parser.add_argument("--docker", default="docker")
    args = parser.parse_args()
    version = release_artifacts.checked_version(args.version or project_version())
    dry_run(args.tools.resolve(), version, args.docker)


if __name__ == "__main__":
    main()
