"""Package, stamp, check and push the release's controller image and Helm charts.

The release workflow and `make release-dry-run` both run these commands, so the dry run checks
the same packaging and stamping that a release publishes:

- `image-digest <repository>:<tag>` prints the registry digest of an image docker pushed.
- `package --version V --image <repository>@sha256:<hex> --out DIR` packages both charts at
  version and appVersion V, with the narwhal chart's default `images.narwhal` set to the image.
- `verify --version V --image <repository>@sha256:<hex> DIR` checks those packages.
- `push-chart <package> oci://<registry>/<path>` pushes one package and prints its digest.

Every command uses only the standard library, docker and helm.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHARTS = ("narwhal", "narwhal-crds")
VERSION = re.compile(r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)")
# The pattern of `images.narwhal` in the narwhal chart's values.schema.json.
IMAGE = re.compile(r"[^\s@\"]+@sha256:[0-9a-f]{64}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
# The narwhal chart's default image: the line under `images:`, after its comments.
DEFAULT_IMAGE = re.compile(r'(?m)^(images:\n(?:  #[^\n]*\n)*  narwhal: )"([^"\n]*)"$')
CHART_FIELD = r'(?m)^{}: ["\']?([^"\'\s]+)["\']?$'


def checked_version(value: str) -> str:
    if not VERSION.fullmatch(value):
        raise ValueError(f"release version {value!r} is not MAJOR.MINOR.PATCH")
    return value


def checked_image(value: str) -> str:
    if not IMAGE.fullmatch(value):
        raise ValueError(f"image {value!r} is not <repository>@sha256:<64 hex digits>")
    return value


def stamp_values(text: str, image: str) -> str:
    """The narwhal chart's values.yaml with `images.narwhal` set to `image`."""
    checked_image(image)
    if len(DEFAULT_IMAGE.findall(text)) != 1:
        raise ValueError("values.yaml has no single images.narwhal line to stamp")
    return DEFAULT_IMAGE.sub(lambda match: f'{match[1]}"{image}"', text)


def stamped_image(text: str) -> str:
    """The `images.narwhal` default in a narwhal chart's values.yaml."""
    found = DEFAULT_IMAGE.findall(text)
    if len(found) != 1:
        raise ValueError("values.yaml has no single images.narwhal line")
    return found[0][1]


def package(version: str, image: str, out: Path, helm: str = "helm") -> dict[str, Path]:
    """Package both charts at `version`, the narwhal chart naming `image` by default."""
    checked_version(version)
    checked_image(image)
    out.mkdir(parents=True, exist_ok=True)
    packages = {}
    with tempfile.TemporaryDirectory() as staging:
        for name in CHARTS:
            chart = Path(staging) / name
            shutil.copytree(ROOT / "deploy" / "helm" / name, chart)
            if name == "narwhal":
                values = chart / "values.yaml"
                values.write_text(stamp_values(values.read_text(), image))
            subprocess.run(
                [
                    helm,
                    "package",
                    str(chart),
                    "--version",
                    version,
                    "--app-version",
                    version,
                    "--destination",
                    str(out),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            packages[name] = out / f"{name}-{version}.tgz"
            if not packages[name].is_file():
                raise ValueError(f"helm package wrote no {packages[name].name}")
    return packages


def member(archive: Path, name: str) -> str:
    with tarfile.open(archive) as stream:
        found = stream.extractfile(name)
        if found is None:
            raise ValueError(f"{archive.name} holds no {name}")
        return found.read().decode()


def chart_field(text: str, field: str) -> str:
    found = re.findall(CHART_FIELD.format(field), text)
    if len(found) != 1:
        raise ValueError(f"Chart.yaml has no single {field}")
    return found[0]


def verify(directory: Path, version: str, image: str) -> None:
    """Check both packages in `directory`: their versions, and the narwhal chart's image."""
    checked_version(version)
    checked_image(image)
    for name in CHARTS:
        archive = directory / f"{name}-{version}.tgz"
        if not archive.is_file():
            raise ValueError(f"{directory} holds no {archive.name}")
        chart = member(archive, f"{name}/Chart.yaml")
        for field in ("name", "version", "appVersion"):
            expected = name if field == "name" else version
            if chart_field(chart, field) != expected:
                raise ValueError(f"{archive.name} has {field} {chart_field(chart, field)}")
        if name == "narwhal":
            found = stamped_image(member(archive, "narwhal/values.yaml"))
            if found != image:
                raise ValueError(f"{archive.name} names image {found!r}, not {image}")


def repository(reference: str) -> str:
    """`reference` without its tag: the last `:` after the last `/` starts the tag."""
    name, _, tail = reference.rpartition("/")
    if ":" not in tail:
        raise ValueError(f"image {reference!r} has no tag")
    return f"{name}/{tail.split(':', 1)[0]}" if name else tail.split(":", 1)[0]


def image_digest(reference: str, docker: str = "docker") -> str:
    """The registry digest of `reference` after docker pushed it."""
    inspected = subprocess.run(
        [docker, "image", "inspect", "--format", "{{json .RepoDigests}}", reference],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    prefix = f"{repository(reference)}@"
    digests = {
        entry.removeprefix(prefix)
        for entry in json.loads(inspected) or []
        if entry.startswith(prefix)
    }
    if len(digests) != 1 or not DIGEST.fullmatch(next(iter(digests))):
        raise ValueError(f"{reference} has no single registry digest: {sorted(digests)}")
    return digests.pop()


def push_chart(archive: Path, remote: str, helm: str = "helm", plain_http: bool = False) -> str:
    """Push one chart package to an OCI registry and return its manifest digest."""
    if not remote.startswith("oci://"):
        raise ValueError(f"chart remote {remote!r} is not oci://")
    result = subprocess.run(
        [helm, "push", str(archive), remote, *(["--plain-http"] if plain_http else [])],
        check=True,
        capture_output=True,
        text=True,
    )
    found = re.findall(r"(?m)^Digest: (sha256:[0-9a-f]{64})$", result.stdout + result.stderr)
    if len(found) != 1:
        raise ValueError(f"helm push printed no single digest for {archive.name}")
    return found[0]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    commands = parser.add_subparsers(dest="command", required=True)
    digest = commands.add_parser("image-digest", help="print a pushed image's digest")
    digest.add_argument("reference")
    for name in ("package", "verify"):
        command = commands.add_parser(name, help=f"{name} both chart packages")
        command.add_argument("--version", required=True)
        command.add_argument("--image", required=True)
        command.add_argument("--helm", default="helm")
        if name == "package":
            command.add_argument("--out", type=Path, required=True)
        else:
            command.add_argument("directory", type=Path)
    push = commands.add_parser("push-chart", help="push a chart package and print its digest")
    push.add_argument("archive", type=Path)
    push.add_argument("remote")
    push.add_argument("--helm", default="helm")
    push.add_argument("--plain-http", action="store_true")
    args = parser.parse_args()
    try:
        if args.command == "image-digest":
            print(image_digest(args.reference))
        elif args.command == "package":
            for path in package(args.version, args.image, args.out, args.helm).values():
                print(path)
        elif args.command == "verify":
            verify(args.directory, args.version, args.image)
            print(f"both charts are at {args.version} and name {args.image}")
        else:
            print(push_chart(args.archive, args.remote, args.helm, args.plain_http))
    except (ValueError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from error


if __name__ == "__main__":
    main()
