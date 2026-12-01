"""Write the release manifest, and package, stamp, check and push the release's Helm chart.

The release workflow and `make release-dry-run` run these commands.

- `image-digest` prints the registry digest of an image docker pushed.
- `published` prints the digest a tag already names, or nothing, so a retried release never
  moves a tag. `--revision` refuses an image built from another commit.
- `manifest` writes the `narwhal.release-manifest`: the built images, the upstream images
  `release_manifest.UPSTREAM` pins, and the chart once it is pushed.
- `package` and `verify` package the narwhal chart at the manifest's version and check it.
- `push-chart` pushes one package and prints its digest.
- `check-pushed` refuses an image, chart or manifest that an earlier attempt pushed and that
  differs from this run's build, before the sign job signs.

`manifest` needs `narwhal-inference` installed in the Python that runs it. The other commands
need only the standard library, docker with buildx, and helm.
"""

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

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from narwhal import backends
from narwhal.deployment import release_manifest
from narwhal.deployment.release_manifest import Chart, Image, Manifest, Platform

CHARTS = release_manifest.CHARTS
VERSION = release_manifest.VERSION
IMAGE = re.compile(r"[^\s@\"]+@sha256:[0-9a-f]{64}")
DIGEST = release_manifest.DIGEST
CHART_FIELD = r'(?m)^{}: ["\']?([^"\'\s]+)["\']?$'
# The chart files a package must hold as the checkout does: the CRD, which Helm installs from
# crds/, and the dashboard Grafana serves.
EMBEDDED = ("crds/narwhalfleets.yaml", "files/observability/grafana-narwhal.json")
# Each image default of the narwhal chart's values.yaml, and the manifest image it takes.
STAMPS: dict[tuple[str, ...], str] = {
    ("images", "narwhal"): release_manifest.NARWHAL,
    ("images", "host"): release_manifest.HOST,
    ("images", "haproxy"): "haproxy",
    ("monitoring", "prometheus", "image"): "prometheus",
    ("monitoring", "grafana", "image"): "grafana",
}
# The registry's answer for a tag it does not hold. Any other failure is no answer.
ABSENT = re.compile(r"\b(?:not found|manifest unknown|name unknown)\b", re.IGNORECASE)
REVISION = "org.opencontainers.image.revision"
_KEY = re.compile(r"^( *)([A-Za-z][A-Za-z0-9]*):(.*)$")
_INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)


def checked_version(value: str) -> str:
    if not VERSION.fullmatch(value):
        raise ValueError(f"release version {value!r} is not MAJOR.MINOR.PATCH")
    return value


def checked_image(value: str) -> str:
    if not IMAGE.fullmatch(value):
        raise ValueError(f"image {value!r} is not <repository>@sha256:<64 hex digits>")
    return value


def _value_lines(text: str) -> dict[tuple[str, ...], list[int]]:
    """Return the line numbers of each mapping key in `text`, by key path.

    `text` is block-style YAML as in values.yaml: two-space indents, no flow mapping spanning
    lines.
    """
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
    lines = _value_lines(text).get(path, [])
    if len(lines) != 1:
        raise ValueError(f"values.yaml has no single {'.'.join(path)} line")
    return lines[0]


def stamp_values(text: str, images: Mapping[tuple[str, ...], str]) -> str:
    """Return values.yaml with each image default in `images` set, by key path."""
    lines = text.splitlines(keepends=True)
    for path, image in images.items():
        checked_image(image)
        number = _line(text, path)
        match = _KEY.match(lines[number].rstrip("\n"))
        assert match is not None
        lines[number] = f'{match[1]}{match[2]}: "{image}"\n'
    return "".join(lines)


def stamped_image(text: str, path: tuple[str, ...] = ("images", "narwhal")) -> str:
    """Return the image default at `path` in a narwhal chart's values.yaml."""
    match = _KEY.match(text.splitlines()[_line(text, path)])
    assert match is not None
    return match[3].strip().strip('"')


def stamps(manifest: Manifest) -> dict[tuple[str, ...], str]:
    found = {path: manifest.reference(name) for path, name in STAMPS.items()}
    found.update(
        {("images", "engines", name): image.reference for name, image in manifest.engines.items()}
    )
    return found


def package(manifest: Manifest, out: Path, helm: str = "helm") -> dict[str, Path]:
    """Package each chart at the manifest's version.

    Every image default of the narwhal chart names the manifest's image.
    """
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


def verify(directory: Path, manifest: Manifest) -> None:
    """Check each package in `directory`.

    It checks the version, and the narwhal chart's images, CRD and dashboard.
    """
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
            for path, image in stamps(manifest).items():
                found = stamped_image(values, path)
                if found != image:
                    where = ".".join(path)
                    raise ValueError(f"{archive.name} names {where} {found!r}, not {image}")


def repository(reference: str) -> str:
    """Return `reference` without its tag.

    The last `:` after the last `/` starts the tag.
    """
    name, _, tail = reference.rpartition("/")
    if ":" not in tail:
        raise ValueError(f"image {reference!r} has no tag")
    return f"{name}/{tail.split(':', 1)[0]}" if name else tail.split(":", 1)[0]


def image_digest(reference: str, docker: str = "docker") -> str:
    """Return the registry digest of `reference` after docker pushed it."""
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
    """Return the registry digest the tag `reference` names, or "" when the registry holds none.

    `reference` is `<repository>:<tag>`. With `revision`, refuse an image whose revision label
    names another commit, since a retry keeps only what the release's own commit built.
    """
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
        # One image's config, or an index's, by platform.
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
    """Return a reader of a registry's documents through `docker buildx imagetools inspect`.

    It returns the raw manifest or index of a reference, or with `config` true the image config
    docker shows.
    """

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
    platform = entry.get("platform") or {}
    name = f"{platform.get('os', '')}/{platform.get('architecture', '')}"
    return f"{name}/{platform['variant']}" if platform.get("variant") else name


def inspect_image(reference: str, fetch: Callable[[str, bool], dict]) -> Image:
    """Return the manifest entry of `reference`.

    `reference` is `<repository>[:<tag>]@sha256:<hex>`. The entry holds its digest and, for each
    platform, the platform manifest's digest and the config digest.
    """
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
            # Build attestations are listed as unknown/unknown. They are not images.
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
    """Each backend's tested engine image, from the backends the installed package registers.

    A Python that runs this tool from a checkout alone registers no backend. One with an older
    package registers an older set. Either would write a manifest that names too few engine
    images, and a fleet that pins the release would refuse it. Both therefore stop here.
    """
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
    """Return the manifest of release `version`.

    It holds `built`, each built image by name, the upstream pins and each backend's tested
    engine image, all inspected through `fetch`, and `charts`, each chart by
    `oci://<path>:<version>@sha256:<hex>`.
    """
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
    # Parse what is written, so a release never attaches a manifest a deploy refuses.
    return release_manifest.parse(manifest.encode(), charts=bool(charts))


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


def check_pushed(
    version: str,
    data: bytes,
    built: Mapping[str, str],
    charts: Mapping[str, str],
    held: bytes | None = None,
    read: Callable[[str], str] = published,
) -> None:
    """Refuse to sign unless the registry, the manifest and the release hold this run's build.

    `built` and `charts` name each image and chart as `<repository>@sha256:<hex>`, the digests
    the image and charts jobs pass on. `data` is the manifest this run wrote. `held` is the
    manifest the GitHub release already holds, if any. `read` gives the digest a tag names.
    """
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
    return release_manifest.parse(path.read_bytes(), charts=charts)


def _pairs(values: Sequence[str], what: str) -> dict[str, str]:
    found = {}
    for value in values:
        name, separator, reference = value.partition("=")
        if not separator or name in found:
            raise ValueError(f"--{what} {value!r}: give NAME=REFERENCE, once for each name")
        found[name] = reference
    return found


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    commands = parser.add_subparsers(dest="command", required=True)
    digest = commands.add_parser("image-digest", help="print a pushed image's digest")
    digest.add_argument("reference")
    held = commands.add_parser("published", help="print the digest a tag already names")
    held.add_argument("reference")
    held.add_argument("--revision")
    write = commands.add_parser("manifest", help="write the release manifest")
    write.add_argument("--version", required=True)
    write.add_argument("--image", action="append", default=[], metavar="NAME=REFERENCE")
    write.add_argument("--chart", action="append", default=[], metavar="NAME=REFERENCE")
    write.add_argument("--docker", default="docker")
    write.add_argument("--out", type=Path, required=True)
    for name in ("package", "verify"):
        command = commands.add_parser(name, help=f"{name} the chart package")
        command.add_argument("--manifest", type=Path, required=True)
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
    pushed = commands.add_parser(
        "check-pushed", help="refuse a pushed artifact that differs from this run's build"
    )
    pushed.add_argument("--version", required=True)
    pushed.add_argument("--manifest", type=Path, required=True)
    pushed.add_argument("--image", action="append", default=[], metavar="NAME=REFERENCE")
    pushed.add_argument("--chart", action="append", default=[], metavar="NAME=REFERENCE")
    pushed.add_argument("--held", type=Path, metavar="FILE", help="the release's manifest")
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
