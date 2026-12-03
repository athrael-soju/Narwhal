"""Release manifest writing, and packaging, stamping, checking and pushing of the Helm charts."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

DESCRIPTION = (
    "Write the release manifest, and package, verify and push the Helm charts of a release."
)

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from narwhal import backends
from narwhal.deployment.spec import release_manifest
from narwhal.deployment.spec.release_manifest import Chart, Image, Manifest, Platform

CHARTS = release_manifest.CHARTS
VERSION = release_manifest.VERSION
IMAGE = re.compile(r"[^\s@\"]+@sha256:[0-9a-f]{64}")
DIGEST = release_manifest.DIGEST
CHART_FIELD = r'(?m)^{}: ["\']?([^"\'\s]+)["\']?$'
EMBEDDED = ("crds/narwhalfleets.yaml", "files/observability/grafana-narwhal.json")
STAMPS: dict[tuple[str, ...], str] = {
    ("images", "narwhal"): release_manifest.NARWHAL,
    ("images", "host"): release_manifest.HOST,
    ("images", "haproxy"): "haproxy",
    ("monitoring", "prometheus", "image"): "prometheus",
    ("monitoring", "grafana", "image"): "grafana",
}
ABSENT = re.compile(r"\b(?:not found|manifest unknown|name unknown)\b", re.IGNORECASE)
REVISION = "org.opencontainers.image.revision"
_KEY = re.compile(r"^( *)([A-Za-z][A-Za-z0-9]*):(.*)$")
_INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)


def checked_version(value: str) -> str:
    """Release version, checked to be MAJOR.MINOR.PATCH."""
    if not VERSION.fullmatch(value):
        raise ValueError(f"release version {value!r} is not MAJOR.MINOR.PATCH")
    return value


def checked_image(value: str) -> str:
    """Image reference, checked to be pinned by digest."""
    if not IMAGE.fullmatch(value):
        raise ValueError(f"image {value!r} is not <repository>@sha256:<64 hex digits>")
    return value


def _value_lines(text: str) -> dict[tuple[str, ...], list[int]]:
    """Line numbers of each key path in a values.yaml text."""
    found: dict[tuple[str, ...], list[int]] = {}
    stack: list[tuple[int, str]] = []
    for number, line in enumerate(text.splitlines()):
        match = _KEY.match(line)
        if match is None:
            continue
        indent = len(match[1])
        while stack and stack[-1][0] >= indent:
            stack.pop()
        stack.append((indent, match[2]))
        found.setdefault(tuple(key for _, key in stack), []).append(number)
    return found


def _line(text: str, path: tuple[str, ...]) -> int:
    """Line number of the only occurrence of a key path in a values.yaml text."""
    lines = _value_lines(text).get(path, [])
    if len(lines) != 1:
        raise ValueError(f"values.yaml has no single {'.'.join(path)} line")
    return lines[0]


def stamp_values(text: str, images: Mapping[tuple[str, ...], str]) -> str:
    """Text of a values.yaml with the given image references written at their key paths."""
    lines = text.splitlines(keepends=True)
    for path, image in images.items():
        checked_image(image)
        number = _line(text, path)
        match = _KEY.match(lines[number].rstrip("\n"))
        assert match is not None
        lines[number] = f'{match[1]}{match[2]}: "{image}"\n'
    return "".join(lines)


def stamped_image(text: str, path: tuple[str, ...] = ("images", "narwhal")) -> str:
    """Image reference at a key path of a values.yaml text."""
    match = _KEY.match(text.splitlines()[_line(text, path)])
    assert match is not None
    return match[3].strip().strip('"')


def stamps(manifest: Manifest) -> dict[tuple[str, ...], str]:
    """Image reference of the manifest for each key path of the chart's values.yaml."""
    found = {path: manifest.reference(name) for path, name in STAMPS.items()}
    found.update(
        {("images", "engines", name): image.reference for name, image in manifest.engines.items()}
    )
    return found


def package(manifest: Manifest, out: Path, helm: str = "helm") -> dict[str, Path]:
    """Package each chart at the version of the manifest, with its images stamped in the values."""
    version = checked_version(manifest.version)
    out.mkdir(parents=True, exist_ok=True)
    packages = {}
    with tempfile.TemporaryDirectory() as staging:
        for name in CHARTS:
            chart = Path(staging) / name
            shutil.copytree(ROOT / "deploy" / "helm" / name, chart)
            if name == "narwhal":
                values = chart / "values.yaml"
                values.write_text(stamp_values(values.read_text(), stamps(manifest)))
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
    """Text of one file in a chart archive."""
    with tarfile.open(archive) as stream:
        found = stream.extractfile(name)
        if found is None:
            raise ValueError(f"{archive.name} holds no {name}")
        return found.read().decode()


def chart_field(text: str, field: str) -> str:
    """Value of a top-level field of a Chart.yaml text."""
    found = re.findall(CHART_FIELD.format(field), text)
    if len(found) != 1:
        raise ValueError(f"Chart.yaml has no single {field}")
    return found[0]


def verify(directory: Path, manifest: Manifest) -> None:
    """Check that the chart archives carry the version, the images and the generated files."""
    version = checked_version(manifest.version)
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
            for path in EMBEDDED:
                if (
                    member(archive, f"narwhal/{path}")
                    != (ROOT / "deploy/helm/narwhal" / path).read_text()
                ):
                    raise ValueError(f"{archive.name} holds another {path} than the chart's")
            values = member(archive, "narwhal/values.yaml")
            for key, image in stamps(manifest).items():
                found = stamped_image(values, key)
                if found != image:
                    where = ".".join(key)
                    raise ValueError(f"{archive.name} names {where} {found!r}, not {image}")


def repository(reference: str) -> str:
    """Repository of a tagged image reference."""
    name, _, tail = reference.rpartition("/")
    if ":" not in tail:
        raise ValueError(f"image {reference!r} has no tag")
    return f"{name}/{tail.split(':', 1)[0]}" if name else tail.split(":", 1)[0]


def image_digest(reference: str, docker: str = "docker") -> str:
    """Registry digest of a pushed image in the local Docker store."""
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


def published(reference: str, revision: str | None = None, docker: str = "docker") -> str:
    """Digest already named by a tag in its registry, or an empty string when the tag is absent."""
    repository(reference)
    command = [docker, "buildx", "imagetools", "inspect", reference, "--format"]
    found = subprocess.run([*command, "{{json .Manifest}}"], capture_output=True, text=True)
    if found.returncode:
        if ABSENT.search(found.stderr):
            return ""
        raise ValueError(f"cannot read {reference} from its registry: {found.stderr.strip()}")
    digest = json.loads(found.stdout).get("digest", "")
    if not DIGEST.fullmatch(digest):
        raise ValueError(f"the registry gives {reference} no digest")
    if revision is not None:
        image = json.loads(
            subprocess.run(
                [*command, "{{json .Image}}"], check=True, capture_output=True, text=True
            ).stdout
        )
        configs = [image] if "config" in image else [v for v in image.values() if v]
        labels = {
            ((config.get("config") or {}).get("Labels") or {}).get(REVISION) for config in configs
        }
        if labels != {revision}:
            named = ", ".join(sorted(str(label) for label in labels))
            raise ValueError(
                f"{reference} already names {digest}, built from {named}, not {revision}; "
                "a release never moves a tag, so delete that version by hand first"
            )
    return digest


def registry_fetch(docker: str = "docker") -> Callable[[str, bool], dict]:
    """Function that reads the manifest or the configuration of an image from its registry."""

    def fetch(reference: str, config: bool) -> dict:
        command = [docker, "buildx", "imagetools", "inspect", reference]
        command += ["--format", "{{json .Image}}"] if config else ["--raw"]
        result = subprocess.run(command, check=True, capture_output=True, text=True)
        found = json.loads(result.stdout)
        if not isinstance(found, dict):
            raise ValueError(f"{reference}: the registry returned no JSON object")
        return found

    return fetch


def _platform(entry: Mapping) -> str:
    """Platform name of an image index entry."""
    platform = entry.get("platform") or {}
    name = f"{platform.get('os', '')}/{platform.get('architecture', '')}"
    return f"{name}/{platform['variant']}" if platform.get("variant") else name


def inspect_image(reference: str, fetch: Callable[[str, bool], dict]) -> Image:
    """Manifest entry of an image, with the manifest and configuration digests of each platform."""
    checked_image(reference)
    repo = reference.split("@", 1)[0]
    if ":" in repo.rsplit("/", 1)[-1]:
        repo = repo.rsplit(":", 1)[0]
    digest = reference.split("@", 1)[1]
    top = fetch(reference, False)
    platforms: dict[str, Platform] = {}
    if top.get("mediaType") in _INDEX_TYPES or "manifests" in top:
        for entry in top.get("manifests") or []:
            name = _platform(entry)
            if name.startswith("unknown/") or not release_manifest.PLATFORM.fullmatch(name):
                continue
            found = fetch(f"{repo}@{entry['digest']}", False)
            platforms[name] = Platform(entry["digest"], found["config"]["digest"])
    else:
        config = fetch(reference, True)
        name = f"{config.get('os', '')}/{config.get('architecture', '')}"
        if config.get("variant"):
            name += f"/{config['variant']}"
        platforms[name] = Platform(digest, top["config"]["digest"])
    if not platforms:
        raise ValueError(f"{reference} holds no image for any platform")
    return Image(reference, digest, platforms)


def tested_engines() -> dict[str, str]:
    """Tested engine image of each engine backend declared in pyproject.toml."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    declared = set(project["entry-points"][backends.GROUP])
    missing = sorted(declared - set(backends.names()))
    if missing:
        raise ValueError(
            f"the Python that runs this registers no engine backend {', '.join(missing)}, so "
            "the manifest would name too few engine images: install the release's package "
            "first, with pip install ."
        )
    engines = release_manifest.tested_engines()
    if not engines:
        raise ValueError("no engine backend names a tested engine image for the manifest")
    return engines


def write_manifest(
    version: str,
    built: Mapping[str, str],
    fetch: Callable[[str, bool], dict],
    charts: Mapping[str, str] | None = None,
) -> Manifest:
    """Release manifest of the built, upstream and tested engine images and the pushed charts."""
    checked_version(version)
    if set(built) != set(release_manifest.BUILT):
        raise ValueError(f"name the built images {', '.join(release_manifest.BUILT)}, each once")
    references = {**built, **release_manifest.UPSTREAM}
    images = {name: inspect_image(references[name], fetch) for name in release_manifest.IMAGES}
    found: dict[str, Chart] = {}
    for name, value in (charts or {}).items():
        reference, _, digest = value.rpartition("@")
        found[name] = Chart(reference, digest)
    engines = {
        name: inspect_image(reference, fetch) for name, reference in tested_engines().items()
    }
    manifest = Manifest(version, images, found, engines)
    return release_manifest.parse(manifest.encode(), charts=bool(charts))


def push_chart(archive: Path, remote: str, helm: str = "helm", plain_http: bool = False) -> str:
    """Push a chart archive to an OCI registry and return its digest."""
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


def check_pushed(
    version: str,
    data: bytes,
    built: Mapping[str, str],
    charts: Mapping[str, str],
    held: bytes | None = None,
    read: Callable[[str], str] = published,
) -> None:
    """Check that the registry, the manifest and the GitHub release hold the build of this run."""
    if set(built) != set(release_manifest.BUILT) or set(charts) != set(CHARTS):
        raise ValueError(
            f"name the built images {', '.join(release_manifest.BUILT)} and the charts "
            f"{', '.join(CHARTS)}, each once"
        )
    manifest = release_manifest.parse(data)
    problems = []
    if manifest.version != checked_version(version):
        problems.append(f"the release manifest is for {manifest.version}, not {version}")
    for kind, artifacts in (("image", built), ("chart", charts)):
        for name, reference in sorted(artifacts.items()):
            repository, _, digest = reference.partition("@")
            if not DIGEST.fullmatch(digest):
                raise ValueError(f"{kind} {reference!r} is not <repository>@sha256:<hex>")
            tag = f"{repository}:{version}"
            pushed = read(tag)
            if pushed != digest:
                problems.append(
                    f"the {kind} {tag} names {pushed or 'nothing'} in its registry, not "
                    f"{digest}, which this run built"
                )
            if kind == "image":
                entry = manifest.images.get(name)
                written = entry.reference if entry else "nothing"
            else:
                chart = manifest.charts.get(name)
                written = f"{chart.reference}@{chart.digest}" if chart else "nothing"
                reference = f"oci://{tag}@{digest}"
            if written != reference:
                problems.append(
                    f"the release manifest names the {kind} {name} {written}, not {reference}, "
                    "which this run built"
                )
    if held is not None and held != data:
        problems.append(
            f"the GitHub release v{version} holds another {release_manifest.FILE_NAME} than "
            "the one this run wrote, and a release never replaces it"
        )
    if problems:
        raise ValueError(
            "A pushed artifact differs from this run's build, so the release signs nothing:\n"
            + "\n".join(f"- {problem}" for problem in problems)
        )


def read_manifest(path: Path, *, charts: bool = False) -> Manifest:
    """Release manifest parsed from a file."""
    return release_manifest.parse(path.read_bytes(), charts=charts)


def _pairs(values: Sequence[str], what: str) -> dict[str, str]:
    """References by name from repeated NAME=REFERENCE options."""
    found = {}
    for value in values:
        name, separator, reference = value.partition("=")
        if not separator or name in found:
            raise ValueError(f"--{what} {value!r}: give NAME=REFERENCE, once for each name")
        found[name] = reference
    return found


def main() -> None:
    """Run one release artifact command."""
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    commands = parser.add_subparsers(dest="command", required=True)
    described = "Print the registry digest of a pushed image in the local Docker store."
    digest = commands.add_parser("image-digest", help=described, description=described)
    digest.add_argument(
        "reference",
        help="tagged reference of the image",
    )
    described = (
        "Print the digest that a tag names in its registry, or an empty line when the tag is "
        "absent."
    )
    held = commands.add_parser("published", help=described, description=described)
    held.add_argument(
        "reference",
        help="tagged reference to read from its registry",
    )
    held.add_argument(
        "--revision",
        help="revision label that an image under the tag must carry. The command "
        "fails when the label differs",
    )
    described = (
        "Write the release manifest of the built, upstream and tested engine images and the "
        "pushed charts."
    )
    write = commands.add_parser("manifest", help=described, description=described)
    write.add_argument(
        "--version",
        required=True,
        help="release version, as MAJOR.MINOR.PATCH",
    )
    write.add_argument(
        "--image",
        action="append",
        default=[],
        metavar="NAME=REFERENCE",
        help="name and reference of one built image. Repeat it for each built image",
    )
    write.add_argument(
        "--chart",
        action="append",
        default=[],
        metavar="NAME=REFERENCE",
        help="name of one pushed chart and its reference, as <reference>@<digest>. "
        "Repeat it for each chart",
    )
    write.add_argument(
        "--docker",
        default="docker",
        help="Docker command that reads the images from their registries (default: %(default)s)",
    )
    write.add_argument(
        "--out",
        type=Path,
        required=True,
        help="file that receives the manifest",
    )
    chart_commands = {
        "package": "Package each chart at the version of the manifest, with the images of the "
        "manifest stamped in its values, and print the path of each archive.",
        "verify": "Check that the chart archives in a directory carry the version, the images and "
        "the generated files of the manifest.",
    }
    for name, described in chart_commands.items():
        command = commands.add_parser(name, help=described, description=described)
        command.add_argument(
            "--manifest",
            type=Path,
            required=True,
            help="release manifest file",
        )
        if name == "package":
            command.add_argument(
                "--helm",
                default="helm",
                help="helm command (default: %(default)s)",
            )
            command.add_argument(
                "--out",
                type=Path,
                required=True,
                help="directory that receives the chart archives",
            )
        else:
            command.add_argument(
                "directory",
                type=Path,
                help="directory of the chart archives",
            )
    described = "Push a chart archive to an OCI registry and print its digest."
    push = commands.add_parser("push-chart", help=described, description=described)
    push.add_argument(
        "archive",
        type=Path,
        help="chart archive to push",
    )
    push.add_argument(
        "remote",
        help="registry location that receives the chart, as oci://<registry>/<path>",
    )
    push.add_argument(
        "--helm",
        default="helm",
        help="helm command (default: %(default)s)",
    )
    push.add_argument(
        "--plain-http",
        action="store_true",
        help="push over plain HTTP",
    )
    described = (
        "Check that the registry, the manifest and the GitHub release hold the build of this run."
    )
    pushed = commands.add_parser("check-pushed", help=described, description=described)
    pushed.add_argument(
        "--version",
        required=True,
        help="release version, as MAJOR.MINOR.PATCH",
    )
    pushed.add_argument(
        "--manifest",
        type=Path,
        required=True,
        help="release manifest file that this run wrote",
    )
    pushed.add_argument(
        "--image",
        action="append",
        default=[],
        metavar="NAME=REFERENCE",
        help="name of one built image and its reference, as "
        "<repository>@sha256:<hex>. Repeat it for each built image",
    )
    pushed.add_argument(
        "--chart",
        action="append",
        default=[],
        metavar="NAME=REFERENCE",
        help="name of one chart and its reference, as <repository>@sha256:<hex>. "
        "Repeat it for each chart",
    )
    pushed.add_argument(
        "--held",
        type=Path,
        metavar="FILE",
        help="copy of the release manifest that the GitHub release holds",
    )
    args = parser.parse_args()
    try:
        if args.command == "image-digest":
            print(image_digest(args.reference))
        elif args.command == "published":
            print(published(args.reference, args.revision))
        elif args.command == "manifest":
            manifest = write_manifest(
                args.version,
                _pairs(args.image, "image"),
                registry_fetch(args.docker),
                _pairs(args.chart, "chart"),
            )
            args.out.write_bytes(manifest.encode())
            print(f"{args.out} sha256 {release_manifest.sha256(manifest.encode())}")
        elif args.command == "package":
            for path in package(read_manifest(args.manifest), args.out, args.helm).values():
                print(path)
        elif args.command == "verify":
            manifest = read_manifest(args.manifest)
            verify(args.directory, manifest)
            print(f"the chart is at {manifest.version} and names the manifest's images")
        elif args.command == "check-pushed":
            check_pushed(
                args.version,
                args.manifest.read_bytes(),
                _pairs(args.image, "image"),
                _pairs(args.chart, "chart"),
                args.held.read_bytes() if args.held else None,
            )
            print("the registry, the manifest and the release hold this run's build")
        else:
            print(push_chart(args.archive, args.remote, args.helm, args.plain_http))
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from error


if __name__ == "__main__":
    main()
