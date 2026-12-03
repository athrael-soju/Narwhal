"""Rehearsal of the release publishing steps against a loopback registry, with no network access."""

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

DESCRIPTION = (
    "Rehearse the image, chart and manifest publishing of a release against a loopback registry "
    "with no network access. Print one JSON line for each check."
)

ROOT = Path(__file__).resolve().parents[2]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from narwhal.deployment.spec import release_manifest
from tools.maintenance import release_artifacts

REGISTRY_IMAGE = (
    "registry:3.1.2@sha256:82f6ff4a7f982960c8aa51617fea3aabc485df6e55cce80d22deb1de36f1bc3c"
)
SOURCE = "https://github.com/athrael-soju/Narwhal"
# Port 9 is the discard service, so a request through this proxy fails.
DEAD_PROXY = "http://127.0.0.1:9"
OFFLINE_SIGN = (
    "--yes", "--tlog-upload=false", "--use-signing-config=false", "--new-bundle-format=true"
)  # fmt: skip
OFFLINE_VERIFY = ("--insecure-ignore-tlog=true", "--new-bundle-format=true")


def report(check: str, **fields: object) -> None:
    """Print the result of one check as a JSON line."""
    print(json.dumps({"check": check, **fields}), flush=True)


def offline_environment(scratch: Path) -> dict[str, str]:
    """Environment that keeps the release tools in a scratch home and off the network."""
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
    """Cosign command that signs an image or chart in the local registry."""
    return [cosign, "sign", *OFFLINE_SIGN, "--allow-http-registry", "--key", str(key), reference]


def attest_command(cosign: str, key: Path, predicate: Path, reference: str) -> list[str]:
    """Cosign command that attaches an SBOM attestation to an image."""
    return [
        cosign, "attest", *OFFLINE_SIGN, "--allow-http-registry", "--key", str(key),
        "--type", "spdxjson", "--predicate", str(predicate), reference,
    ]  # fmt: skip


def verify_command(cosign: str, key: Path, reference: str, attestation: bool = False) -> list[str]:
    """Cosign command that verifies the signature or the SBOM attestation of a reference."""
    action = ["verify-attestation", "--type", "spdxjson"] if attestation else ["verify"]
    return [
        cosign, *action, *OFFLINE_VERIFY, "--allow-http-registry", "--key", str(key),
        "--output", "json", reference,
    ]  # fmt: skip


def run(
    args: Sequence[str], env: dict[str, str] | None = None, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a command and exit with its output when it fails."""
    result = subprocess.run(list(args), env=env, cwd=cwd, capture_output=True, text=True)
    if result.returncode != 0:
        raise SystemExit(
            f"{Path(args[0]).name} {args[1]} exited {result.returncode}:\n"
            f"{result.stdout}{result.stderr}"
        )
    return result


def refused(args: Sequence[str], env: dict[str, str]) -> bool:
    """Whether a command fails."""
    return subprocess.run(list(args), env=env, capture_output=True, text=True).returncode != 0


def wait_for_registry(address: str, timeout: float = 30.0) -> None:
    """Wait until the local registry answers."""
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
    """Version of the package in pyproject.toml."""
    return tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]


def sign_blob_command(cosign: str, key: Path, bundle: Path, blob: Path) -> list[str]:
    """Cosign command that signs a file into a bundle."""
    return [cosign, "sign-blob", *OFFLINE_SIGN, "--key", str(key), "--bundle", str(bundle),
            str(blob)]  # fmt: skip


def verify_blob_command(cosign: str, key: Path, bundle: Path, blob: Path) -> list[str]:
    """Cosign command that verifies a file against its bundle."""
    return [cosign, "verify-blob", *OFFLINE_VERIFY, "--key", str(key), "--bundle", str(bundle),
            str(blob)]  # fmt: skip


def loopback(address: str) -> str:
    """Registry address, checked to be a loopback address with a port."""
    host, _, port = address.rpartition(":")
    if host not in ("localhost", "127.0.0.1") or not port.isdigit() or not 0 < int(port) < 65536:
        raise SystemExit(f"--registry {address}: name a loopback registry, localhost:<port>")
    return address


def host_platform(docker: str) -> str:
    """Platform of the Docker server, as os/architecture."""
    found = run([docker, "version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"]).stdout
    return found.strip()


def dry_run(
    tools: Path,
    version: str,
    docker: str,
    registry: str | None = None,
    keep: Path | None = None,
) -> None:
    """Build, push, sign and verify the images, charts and manifest against a local registry."""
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
        charted = {chart: f"{address}/charts/{chart}@{digest}" for chart, digest in pushed.items()}
        release_artifacts.check_pushed(version, manifest.encode(), built, charted)
        swapped = dict(built, narwhal=f"{address}/narwhal@{built['narwhal-host'].split('@')[1]}")
        try:
            release_artifacts.check_pushed(version, manifest.encode(), swapped, charted)
        except ValueError:
            pass
        else:
            raise SystemExit("check-pushed accepted an image digest this run did not build")
        report("pushed", images=sorted(built), charts=sorted(charted))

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
    """Run the release rehearsal."""
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument(
        "--tools", type=Path, required=True, help="directory that holds cosign, syft and helm"
    )
    parser.add_argument(
        "--version",
        default=None,
        help="version of the images and charts (default: the version in pyproject.toml)",
    )
    parser.add_argument(
        "--docker",
        default="docker",
        help="Docker command (default: %(default)s)",
    )
    parser.add_argument(
        "--registry",
        metavar="ADDRESS",
        help="loopback registry address, as localhost:<port> or 127.0.0.1:<port> (default: a "
        "registry container that the rehearsal starts)",
    )
    parser.add_argument(
        "--keep",
        type=Path,
        metavar="DIR",
        help="directory that receives a copy of the manifest, its signature bundle and the public "
        "key",
    )
    args = parser.parse_args()
    version = release_artifacts.checked_version(args.version or project_version())
    dry_run(args.tools.resolve(), version, args.docker, args.registry, args.keep)


if __name__ == "__main__":
    main()
