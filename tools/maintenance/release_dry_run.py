"""Rehearse the release's image, chart and manifest publishing against a loopback registry.

`make release-dry-run` runs this. It builds the narwhal and narwhal-host images from the
working tree, writes the release manifest and packages the narwhal chart with
`release_artifacts.py` as the release workflow does, and pushes the images and the chart to a
`registry:3` container that listens on a loopback port. It generates a cosign key pair in a
temporary directory, writes each image's SBOM with syft, signs both images and the chart,
attaches each SBOM as a signed
attestation, signs the manifest into a bundle, and checks that cosign accepts each signature
with the throwaway key and refuses it with another, and refuses the bundle for changed bytes.
It then pulls the narwhal chart back, checks that every image default names the manifest's
image and that it renders with no values file, its CRD first, and checks that each built
image's local ID is one the manifest accepts.

`--registry localhost:<port>` pushes to a registry that already listens on a loopback port,
such as a forward to a rig host's registry, instead of starting one, and `--keep DIR` copies the
manifest and its bundle there, so a host can pull each image by digest and check its ID.

Nothing reaches a public registry or the Sigstore services. cosign signs with the key, skips
the signing config and the transparency log, and verifies without them, and cosign, syft and helm
run with HTTPS_PROXY and HTTP_PROXY set to a closed loopback port, so a request to any host but
the local registry fails the run. Only docker reads from Docker Hub: the Dockerfile's base image,
`registry:3`, each pinned by digest, and the upstream images' manifests, which the release
manifest records.

The registry container, the image tags, the keys and every other file are removed at the end.
It prints one JSON line per check and fails on the first one that does not hold.
"""

from __future__ import annotations

import argparse
import json
import os
import re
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

from narwhal.deployment import release_manifest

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


def sign_blob_command(cosign: str, key: Path, bundle: Path, blob: Path) -> list[str]:
    return [cosign, "sign-blob", *OFFLINE_SIGN, "--key", str(key), "--bundle", str(bundle),
            str(blob)]  # fmt: skip


def verify_blob_command(cosign: str, key: Path, bundle: Path, blob: Path) -> list[str]:
    return [cosign, "verify-blob", *OFFLINE_VERIFY, "--key", str(key), "--bundle", str(bundle),
            str(blob)]  # fmt: skip


def loopback(address: str) -> str:
    """`address`, `localhost:<port>` or `127.0.0.1:<port>`, or SystemExit for any other."""
    host, _, port = address.rpartition(":")
    if host not in ("localhost", "127.0.0.1") or not port.isdigit() or not 0 < int(port) < 65536:
        raise SystemExit(f"--registry {address}: name a loopback registry, localhost:<port>")
    return address


def host_platform(docker: str) -> str:
    found = run([docker, "version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"]).stdout
    return found.strip()


def dry_run(
    tools: Path,
    version: str,
    docker: str,
    registry: str | None = None,
    keep: Path | None = None,
) -> None:
    cosign, syft, helm = (str(tools / name) for name in ("cosign", "syft", "helm"))
    for tool in (cosign, syft, helm):
        if not os.access(tool, os.X_OK):
            raise SystemExit(f"{tool} is missing: run make release-tools first")
    scratch = Path(tempfile.mkdtemp(prefix="narwhal-release-dry-run-"))
    env = offline_environment(scratch)
    name = f"narwhal-release-dry-run-{uuid.uuid4().hex[:12]}"
    container = ""
    tags: list[str] = []
    try:
        if registry is None:
            container = run(
                [docker, "run", "--detach", "--rm", "--name", name, "--publish",
                 "127.0.0.1::5000", REGISTRY_IMAGE]
            ).stdout.strip()  # fmt: skip
            port = run([docker, "port", container, "5000/tcp"]).stdout.split()[0]
            address = f"localhost:{port.rsplit(':', 1)[1]}"
        else:
            address = loopback(registry)
        wait_for_registry(address)
        report("registry", address=address, image=None if registry else REGISTRY_IMAGE)

        revision = run(["git", "rev-parse", "HEAD"], cwd=ROOT).stdout.strip()
        built = {}
        for image, target in (("narwhal", "narwhal"), ("narwhal-host", "host")):
            tag = f"{address}/{image}:{version}"
            tags.append(tag)
            run(
                [docker, "build", "--target", target,
                 "--label", f"org.opencontainers.image.source={SOURCE}",
                 "--label", f"org.opencontainers.image.revision={revision}",
                 "--label", f"org.opencontainers.image.version={version}", "--tag", tag,
                 str(ROOT)]
            )  # fmt: skip
            run([docker, "push", tag])
            built[image] = f"{address}/{image}@{release_artifacts.image_digest(tag, docker)}"
        report("images", references=built)

        fetch = release_artifacts.registry_fetch(docker)
        images = release_artifacts.write_manifest(version, built, fetch)
        charts = release_artifacts.package(images, scratch / "charts", helm)
        release_artifacts.verify(scratch / "charts", images)
        pushed = {
            chart: release_artifacts.push_chart(
                archive, f"oci://{address}/charts", helm, plain_http=True
            )
            for chart, archive in charts.items()
        }
        report("charts", version=version, digests=pushed)

        manifest = release_artifacts.write_manifest(
            version,
            built,
            fetch,
            {
                chart: f"oci://{address}/charts/{chart}:{version}@{digest}"
                for chart, digest in pushed.items()
            },
        )
        manifest_file = scratch / release_manifest.FILE_NAME
        manifest_file.write_bytes(manifest.encode())
        report(
            "manifest",
            sha256=release_manifest.sha256(manifest.encode()),
            images={image: entry.reference for image, entry in manifest.images.items()},
        )

        keys = scratch / "keys"
        other = scratch / "other"
        for directory in (keys, other):
            directory.mkdir()
            run([cosign, "generate-key-pair", "--output-key-prefix", "cosign"], env, directory)
        key, public, wrong = keys / "cosign.key", keys / "cosign.pub", other / "cosign.pub"

        sboms = {}
        for image, reference in built.items():
            sbom = scratch / f"{image}.spdx.json"
            run([syft, "scan", f"registry:{reference}", "--quiet", "--output",
                 f"spdx-json={sbom}"], env)  # fmt: skip
            sboms[reference] = sbom
            if not json.loads(sbom.read_text()).get("packages"):
                raise SystemExit(f"syft found no packages in {image}")
        report("sbom", images=sorted(built))

        signed = [*built.values(), *(f"{address}/charts/{c}@{d}" for c, d in pushed.items())]
        for reference in signed:
            run(sign_command(cosign, key, reference), env)
        for reference, sbom in sboms.items():
            run(attest_command(cosign, key, sbom, reference), env)
        for reference in signed:
            run(verify_command(cosign, public, reference), env)
            if not refused(verify_command(cosign, wrong, reference), env):
                raise SystemExit(f"cosign verify accepted {reference} with another key")
        for reference in sboms:
            run(verify_command(cosign, public, reference, attestation=True), env)
            if not refused(verify_command(cosign, wrong, reference, attestation=True), env):
                raise SystemExit("cosign verify-attestation accepted an SBOM with another key")
        bundle = scratch / release_manifest.BUNDLE_NAME
        run(sign_blob_command(cosign, key, bundle, manifest_file), env)
        run(verify_blob_command(cosign, public, bundle, manifest_file), env)
        if not refused(verify_blob_command(cosign, wrong, bundle, manifest_file), env):
            raise SystemExit("cosign verify-blob accepted the manifest with another key")
        changed = scratch / "changed.json"
        changed.write_bytes(manifest.encode().replace(b'"version"', b'"version" ', 1))
        if not refused(verify_blob_command(cosign, public, bundle, changed), env):
            raise SystemExit("cosign verify-blob accepted changed manifest bytes")
        report("signatures", verified=signed, sbom_attestations=sorted(sboms), manifest=True)

        pulled = scratch / "pulled"
        pulled.mkdir()
        for chart in pushed:
            run(
                [helm, "pull", f"oci://{address}/charts/{chart}", "--version", version,
                 "--plain-http", "--destination", str(pulled)],
                env,
            )  # fmt: skip
        release_artifacts.verify(pulled, manifest)
        report("stamp", chart="narwhal", version=version, images=sorted(release_artifacts.STAMPS))
        # The released chart installs with no values file: its defaults and stamps render it.
        rendered = run(
            [helm, "template", "narwhal", str(pulled / f"narwhal-{version}.tgz"),
             "--namespace", "narwhal", "--include-crds"],
            env,
        ).stdout  # fmt: skip
        kinds = re.findall(r'(?m)^kind: "?([A-Za-z]+)"?$', rendered)
        if not kinds or kinds[0] != "CustomResourceDefinition":
            raise SystemExit("the pulled chart does not render its CRD first with no values")
        report("defaults", chart="narwhal", version=version, objects=len(kinds))

        platform = host_platform(docker)
        for image, tag in zip(built, tags, strict=True):
            found = run([docker, "image", "inspect", "--format", "{{.Id}}", tag]).stdout.strip()
            if not manifest.images[image].matches(found, platform):
                raise SystemExit(f"{tag} has image ID {found}, which the manifest does not name")
        report("image_ids", platform=platform, images=sorted(built))
        if keep is not None:
            keep.mkdir(parents=True, exist_ok=True)
            shutil.copy(manifest_file, keep / manifest_file.name)
            shutil.copy(bundle, keep / bundle.name)
            shutil.copy(public, keep / "cosign.pub")
            report("kept", directory=str(keep))
    finally:
        if container:
            subprocess.run([docker, "rm", "--force", container], capture_output=True)
        for tag in tags:
            subprocess.run([docker, "image", "rm", tag], capture_output=True)
        shutil.rmtree(scratch, ignore_errors=True)
    report("cleanup", container=name if container else None, tags=tags, removed=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--tools", type=Path, required=True, help="directory of cosign, syft, helm")
    parser.add_argument("--version", default=None, help="chart version (pyproject.toml's)")
    parser.add_argument("--docker", default="docker")
    parser.add_argument(
        "--registry", metavar="ADDRESS", help="push to this loopback registry, localhost:<port>"
    )
    parser.add_argument(
        "--keep", type=Path, metavar="DIR", help="copy the manifest, its bundle and key here"
    )
    args = parser.parse_args()
    version = release_artifacts.checked_version(args.version or project_version())
    dry_run(args.tools.resolve(), version, args.docker, args.registry, args.keep)


if __name__ == "__main__":
    main()
