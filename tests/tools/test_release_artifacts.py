"""Tests for the chart package, image digests and release manifest of a release."""

from __future__ import annotations

import hashlib
import json
import shutil
import tarfile
from pathlib import Path

import pytest

from narwhal.deployment.spec import release_manifest
from narwhal.deployment.spec.release_manifest import IMAGES, Image, Manifest, Platform
from tools.maintenance import release_artifacts
from tools.maintenance.release_artifacts import (
    ROOT,
    check_pushed,
    stamp_values,
    stamped_image,
    stamps,
)

CHART = ROOT / "deploy" / "helm" / "narwhal"
VERSION = release_artifacts.chart_field((CHART / "Chart.yaml").read_text(), "version")
VALUES = (
    'images:\n  narwhal: ""\n  engines:\n    vllm: "old"\nmonitoring:\n  grafana:\n    image: "g"\n'
)
INSPECT = ["docker", "buildx", "imagetools", "inspect"]


def digest(seed: object) -> str:
    """SHA-256 digest of a seed, in registry form."""
    return "sha256:" + hashlib.sha256(str(seed).encode()).hexdigest()


def image(repository: str) -> Image:
    """Single-platform amd64 image of a repository."""
    found = digest(repository)
    return Image(f"{repository}@{found}", found, {"linux/amd64": Platform(digest(1), digest(2))})


@pytest.fixture
def manifest() -> Manifest:
    """Release manifest at the chart version with the built images and the tested engines."""
    engines = {name: image(f"example/{name}") for name in release_manifest.tested_engines()}
    return Manifest(VERSION, {name: image(f"ghcr.io/x/{name}") for name in IMAGES}, {}, engines)


@pytest.fixture
def chart_package(tmp_path, manifest):
    """Function that packages the chart with the manifest images and the given file overrides."""

    def write(files: dict[str, str] | None = None) -> Path:
        staged = tmp_path / "staged" / "narwhal"
        shutil.copytree(CHART, staged)
        values = staged / "values.yaml"
        values.write_text(stamp_values(values.read_text(), stamps(manifest)))
        for name, text in (files or {}).items():
            (staged / name).write_text(text)
        archive = tmp_path / "out" / f"narwhal-{VERSION}.tgz"
        archive.parent.mkdir(exist_ok=True)
        with tarfile.open(archive, "w:gz") as stream:
            stream.add(staged, "narwhal")
        return archive

    return write


def test_stamp_values_sets_each_image_by_key_path():
    images = {
        ("images", "narwhal"): f"ghcr.io/x/narwhal@{digest(1)}",
        ("images", "engines", "vllm"): f"vllm@{digest(2)}",
        ("monitoring", "grafana", "image"): f"grafana@{digest(3)}",
    }

    stamped = stamp_values(VALUES, images)

    assert {path: stamped_image(stamped, path) for path in images} == images
    assert stamped.count("\n") == VALUES.count("\n")


@pytest.mark.parametrize(
    ("path", "reference", "match"),
    [
        (("images", "narwhal"), "ghcr.io/x/narwhal:1.0", "is not <repository>@sha256"),
        (("images", "missing"), f"x@{digest(1)}", "images.missing"),
        (("engines",), f"x@{digest(1)}", "engines"),
    ],
    ids=["tag-only", "missing-key", "nested-key-at-top"],
)
def test_stamp_values_rejects_a_bad_image_or_key_path(path, reference, match):
    with pytest.raises(ValueError, match=match):
        stamp_values(VALUES, {path: reference})


def test_verify_accepts_a_package_of_the_manifest_images(chart_package, manifest):
    release_artifacts.verify(chart_package().parent, manifest)


@pytest.mark.parametrize(
    ("files", "match"),
    [
        ({"Chart.yaml": "name: narwhal\nversion: 9.9.9\nappVersion: 9.9.9\n"}, "version 9.9.9"),
        ({"Chart.yaml": f"name: other\nversion: {VERSION}\nappVersion: {VERSION}\n"}, "name other"),
        ({"Chart.yaml": f"name: narwhal\nversion: {VERSION}\n"}, "no single appVersion"),
        ({"crds/narwhalfleets.yaml": "changed"}, "crds/narwhalfleets.yaml"),
        ({"values.yaml": 'images:\n  narwhal: "other"\n'}, "images.narwhal 'other'"),
    ],
    ids=["version", "name", "no-app-version", "crd", "image"],
)
def test_verify_refuses_a_package_that_differs(chart_package, manifest, files, match):
    archive = chart_package(files)

    with pytest.raises(ValueError, match=match):
        release_artifacts.verify(archive.parent, manifest)


def test_verify_refuses_a_directory_without_the_package(manifest, tmp_path):
    with pytest.raises(ValueError, match=f"narwhal-{VERSION}.tgz"):
        release_artifacts.verify(tmp_path, manifest)


def helm_package(process) -> None:
    """Write the chart archive in place of `helm package`."""
    destination = process.args[process.args.index("--destination") + 1]
    with tarfile.open(f"{destination}/narwhal-{VERSION}.tgz", "w:gz") as stream:
        stream.add(process.args[2], "narwhal")


def test_package_stamps_the_values_and_packages_at_the_manifest_version(fp, manifest, tmp_path):
    fp.register(
        ["helm", "package", fp.any(min=1, max=1), "--version", VERSION, fp.any()],
        callback=helm_package,
    )

    packages = release_artifacts.package(manifest, tmp_path / "out")

    assert packages == {"narwhal": tmp_path / "out" / f"narwhal-{VERSION}.tgz"}
    release_artifacts.verify(tmp_path / "out", manifest)


def test_package_refuses_when_helm_writes_no_archive(fp, manifest, tmp_path):
    fp.register(["helm", "package", fp.any()])

    with pytest.raises(ValueError, match=f"narwhal-{VERSION}.tgz"):
        release_artifacts.package(manifest, tmp_path)


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        ("ghcr.io/x/narwhal:1.0", "ghcr.io/x/narwhal"),
        ("localhost:5000/narwhal:1.0", "localhost:5000/narwhal"),
        ("narwhal:1.0", "narwhal"),
    ],
)
def test_repository_drops_the_tag(reference, expected):
    assert release_artifacts.repository(reference) == expected


def test_repository_rejects_a_reference_without_a_tag():
    with pytest.raises(ValueError, match="localhost:5000/narwhal"):
        release_artifacts.repository("localhost:5000/narwhal")


@pytest.mark.parametrize(
    ("digests", "expected"),
    [
        ([f"ghcr.io/x/n@{digest(1)}", f"other/n@{digest(2)}"], digest(1)),
        ([f"other/n@{digest(2)}"], None),
        ([f"ghcr.io/x/n@{digest(1)}", f"ghcr.io/x/n@{digest(3)}"], None),
        (None, None),
    ],
    ids=["one", "other-repository", "two", "none"],
)
def test_image_digest_returns_the_single_digest_of_the_repository(fp, digests, expected):
    fp.register(["docker", "image", "inspect", fp.any()], stdout=json.dumps(digests))

    if expected is None:
        with pytest.raises(ValueError, match="no single registry digest"):
            release_artifacts.image_digest("ghcr.io/x/n:1.0")
    else:
        assert release_artifacts.image_digest("ghcr.io/x/n:1.0") == expected


@pytest.fixture
def registry(fp):
    """Function that fakes the registry answers to the manifest and image inspection of a tag."""

    def answer(manifest: str, image: object = None, returncode: int = 0, stderr: str = "") -> None:
        fp.register(
            [*INSPECT, fp.any(min=1, max=1), "--format", "{{json .Manifest}}"],
            stdout=manifest,
            returncode=returncode,
            stderr=stderr,
        )
        fp.register(
            [*INSPECT, fp.any(min=1, max=1), "--format", "{{json .Image}}"],
            stdout=json.dumps(image),
        )

    return answer


def test_published_returns_the_digest_the_tag_names(registry):
    registry(json.dumps({"digest": digest(1)}))

    assert release_artifacts.published("ghcr.io/x/n:1.0") == digest(1)


@pytest.mark.parametrize("stderr", ["ERROR: ghcr.io/x/n:1.0: not found", "manifest unknown"])
def test_published_returns_nothing_for_a_tag_the_registry_lacks(registry, stderr):
    registry("", returncode=1, stderr=stderr)

    assert release_artifacts.published("ghcr.io/x/n:1.0") == ""


@pytest.mark.parametrize(
    ("answer", "match"),
    [
        ({"manifest": "", "returncode": 1, "stderr": "denied"}, "denied"),
        ({"manifest": "{}"}, "no digest"),
    ],
    ids=["registry-error", "no-digest"],
)
def test_published_refuses_an_unreadable_tag(registry, answer, match):
    registry(**answer)

    with pytest.raises(ValueError, match=match):
        release_artifacts.published("ghcr.io/x/n:1.0")


def labelled(revision: str) -> dict:
    """Image config with a revision label."""
    return {"config": {"Labels": {release_artifacts.REVISION: revision}}}


@pytest.mark.parametrize(
    "image",
    [labelled("abc"), {"linux/amd64": labelled("abc"), "linux/arm64": labelled("abc")}],
    ids=["single", "per-platform"],
)
def test_published_accepts_an_image_of_the_revision(registry, image):
    registry(json.dumps({"digest": digest(1)}), image)

    assert release_artifacts.published("ghcr.io/x/n:1.0", "abc") == digest(1)


@pytest.mark.parametrize(
    "image",
    [labelled("old"), {"linux/amd64": labelled("abc"), "linux/arm64": {"config": {}}}],
    ids=["other-revision", "unlabelled-platform"],
)
def test_published_refuses_an_image_of_another_revision(registry, image):
    registry(json.dumps({"digest": digest(1)}), image)

    with pytest.raises(ValueError, match="not abc"):
        release_artifacts.published("ghcr.io/x/n:1.0", "abc")


@pytest.mark.parametrize(
    ("config", "suffix"), [(True, ["--format", "{{json .Image}}"]), (False, ["--raw"])]
)
def test_registry_fetch_reads_the_raw_manifest_or_the_config(fp, config, suffix):
    fp.register([*INSPECT, "x@sha256:1", *suffix], stdout='{"ok": 1}')

    assert release_artifacts.registry_fetch()("x@sha256:1", config) == {"ok": 1}


def test_registry_fetch_refuses_a_document_other_than_an_object(fp):
    fp.register([*INSPECT, fp.any()], stdout="[]")

    with pytest.raises(ValueError, match="no JSON object"):
        release_artifacts.registry_fetch("docker")("x@sha256:1", False)


def single(reference: str, config: bool) -> dict:
    """Registry document of a single-platform arm64 image."""
    if config:
        return {"os": "linux", "architecture": "arm64", "variant": "v8"}
    return {
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {"digest": digest(reference)},
    }


def test_inspect_image_reads_a_single_platform_image():
    reference = f"ghcr.io/x/n:1.0@{digest(1)}"

    found = release_artifacts.inspect_image(reference, single)

    assert found == Image(
        reference, digest(1), {"linux/arm64/v8": Platform(digest(1), digest(reference))}
    )


def test_inspect_image_reads_each_platform_of_an_index_and_skips_attestations():
    index = {
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": [
            {"digest": digest(2), "platform": {"os": "linux", "architecture": "amd64"}},
            {"digest": digest(3), "platform": {"os": "unknown", "architecture": "unknown"}},
        ],
    }
    fetched = []

    def fetch(reference: str, config: bool) -> dict:
        fetched.append(reference)
        return index if reference.endswith(digest(1)) else single(reference, config)

    found = release_artifacts.inspect_image(f"ghcr.io/x/n:1.0@{digest(1)}", fetch)

    assert found.platforms == {
        "linux/amd64": Platform(digest(2), digest(f"ghcr.io/x/n@{digest(2)}"))
    }
    assert fetched == [f"ghcr.io/x/n:1.0@{digest(1)}", f"ghcr.io/x/n@{digest(2)}"]


def test_inspect_image_refuses_an_index_without_a_platform_image():
    empty = {"manifests": [{"digest": digest(2), "platform": {"os": "unknown"}}]}

    with pytest.raises(ValueError, match="no image for any platform"):
        release_artifacts.inspect_image(f"n@{digest(1)}", lambda reference, config: empty)


def test_write_manifest_names_the_built_upstream_and_engine_images_and_the_chart():
    built = {name: f"ghcr.io/x/{name}@{digest(name)}" for name in release_manifest.BUILT}
    chart = f"oci://ghcr.io/x/charts/narwhal:1.2.3@{digest('chart')}"

    found = release_artifacts.write_manifest("1.2.3", built, single, {"narwhal": chart})

    assert found.images["narwhal"].reference == built["narwhal"]
    assert found.reference("haproxy") == release_manifest.UPSTREAM["haproxy"]
    assert set(found.engines) == set(release_manifest.tested_engines())
    assert found.charts["narwhal"].digest == digest("chart")


@pytest.mark.parametrize(
    ("version", "built", "match"),
    [("1.2", {}, "MAJOR.MINOR.PATCH"), ("1.2.3", {"narwhal": f"n@{digest(1)}"}, "narwhal-host")],
    ids=["version", "missing-built-image"],
)
def test_write_manifest_refuses_a_bad_version_or_image_set(version, built, match):
    with pytest.raises(ValueError, match=match):
        release_artifacts.write_manifest(version, built, single)


@pytest.mark.parametrize("plain_http", [False, True])
def test_push_chart_returns_the_digest_helm_prints(fp, tmp_path, plain_http):
    flags = ["--plain-http"] if plain_http else []
    fp.register(
        ["helm", "push", fp.any(min=1, max=1), "oci://r/charts", *flags],
        stdout=f"Pushed: r\nDigest: {digest(1)}\n",
    )

    assert release_artifacts.push_chart(
        tmp_path / "c.tgz", "oci://r/charts", plain_http=plain_http
    ) == digest(1)


@pytest.mark.parametrize(
    ("remote", "output", "match"),
    [("r/charts", "", "not oci://"), ("oci://r/charts", "Pushed: r\n", "no single digest")],
    ids=["no-scheme", "no-digest"],
)
def test_push_chart_refuses_a_bad_remote_or_output(fp, tmp_path, remote, output, match):
    fp.register(["helm", "push", fp.any()], stdout=output)

    with pytest.raises(ValueError, match=match):
        release_artifacts.push_chart(tmp_path / "c.tgz", remote)


@pytest.fixture
def pushed():
    """Version, manifest, image and chart references and registry tags of one consistent build."""
    built = {name: f"ghcr.io/x/{name}@{digest(name)}" for name in release_manifest.BUILT}
    charts = {"narwhal": f"ghcr.io/x/charts/narwhal@{digest('chart')}"}
    chart = f"oci://ghcr.io/x/charts/narwhal:1.2.3@{digest('chart')}"
    data = release_artifacts.write_manifest("1.2.3", built, single, {"narwhal": chart}).encode()
    tags = {f"ghcr.io/x/{name}:1.2.3": digest(name) for name in built}
    tags["ghcr.io/x/charts/narwhal:1.2.3"] = digest("chart")
    return "1.2.3", data, built, charts, tags


def test_check_pushed_accepts_a_consistent_build(pushed):
    version, data, built, charts, tags = pushed

    check_pushed(version, data, built, charts, data, tags.get)


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ("registry", "names nothing in its registry"),
        ("image", "release manifest names the image narwhal"),
        ("chart", "release manifest names the chart narwhal"),
        ("held", "holds another narwhal-release-manifest.json"),
        ("version", "manifest is for 1.2.3, not 1.2.4"),
    ],
)
def test_check_pushed_names_each_artifact_that_differs(pushed, change, problem):
    version, data, built, charts, tags = pushed
    held = data
    if change == "registry":
        del tags["ghcr.io/x/narwhal-host:1.2.3"]
    elif change == "image":
        built = built | {"narwhal": f"ghcr.io/x/narwhal@{digest('other')}"}
        tags["ghcr.io/x/narwhal:1.2.3"] = digest("other")
    elif change == "chart":
        charts = {"narwhal": f"ghcr.io/x/charts/narwhal@{digest('other')}"}
        tags["ghcr.io/x/charts/narwhal:1.2.3"] = digest("other")
    elif change == "held":
        held = b"{}"
    else:
        version = "1.2.4"
        tags = {tag.replace("1.2.3", "1.2.4"): value for tag, value in tags.items()}

    with pytest.raises(ValueError, match="signs nothing") as error:
        check_pushed(version, data, built, charts, held, tags.get)

    assert problem in str(error.value)


@pytest.mark.parametrize(
    ("built", "charts", "match"),
    [
        ({"narwhal": "x"}, {"narwhal": "y"}, "name the built images"),
        (None, {"narwhal": "ghcr.io/x/charts/narwhal@sha256:short"}, "chart"),
    ],
    ids=["missing-image", "bad-digest"],
)
def test_check_pushed_refuses_a_bad_argument(pushed, built, charts, match):
    version, data, all_built, _, tags = pushed

    with pytest.raises(ValueError, match=match):
        check_pushed(version, data, built or all_built, charts, None, tags.get)


def test_main_writes_the_manifest_from_the_registry(fp, argv, tmp_path, capsys):
    fp.register(
        [*INSPECT, fp.any(min=1, max=1), "--raw"],
        stdout=json.dumps(single("x", False)),
        occurrences=20,
    )
    fp.register(
        [*INSPECT, fp.any(min=1, max=1), "--format", fp.any()],
        stdout=json.dumps(single("x", True)),
        occurrences=20,
    )
    images = [f"--image={name}=ghcr.io/x/{name}@{digest(name)}" for name in release_manifest.BUILT]
    argv("manifest", "--version", "1.2.3", *images, "--out", str(tmp_path / "m.json"))

    release_artifacts.main()

    found = release_manifest.parse((tmp_path / "m.json").read_bytes(), charts=False)
    assert found.version == "1.2.3"
    assert release_manifest.sha256((tmp_path / "m.json").read_bytes()) in capsys.readouterr().out


@pytest.mark.parametrize(
    "arguments",
    [["--image", "narwhal"], ["--image", "narwhal=a", "--image", "narwhal=b"]],
    ids=["no-separator", "repeated-name"],
)
def test_main_check_pushed_exits_on_a_bad_name_reference_pair(argv, tmp_path, arguments):
    (tmp_path / "m.json").write_text("{}")
    argv("check-pushed", "--version", "1.2.3", "--manifest", str(tmp_path / "m.json"), *arguments)

    with pytest.raises(SystemExit, match="--image"):
        release_artifacts.main()


def test_main_verify_exits_naming_a_missing_manifest(argv, tmp_path):
    argv("verify", "--manifest", str(tmp_path / "m.json"), str(tmp_path))

    with pytest.raises(SystemExit, match=r"m\.json"):
        release_artifacts.main()


REGISTRY_COMMANDS = {
    "image-digest": (["docker", "image", "inspect"], json.dumps([f"ghcr.io/x/n@{digest(1)}"])),
    "published": (INSPECT, json.dumps({"digest": digest(1)})),
    "push-chart": (["helm", "push"], f"Digest: {digest(1)}\n"),
}


@pytest.mark.parametrize(
    "arguments",
    [
        ["image-digest", "ghcr.io/x/n:1.0"],
        ["published", "ghcr.io/x/n:1.0"],
        ["push-chart", "c.tgz", "oci://r"],
    ],
    ids=["image-digest", "published", "push-chart"],
)
def test_main_prints_the_digest_a_registry_command_finds(fp, argv, capsys, arguments):
    command, stdout = REGISTRY_COMMANDS[arguments[0]]
    fp.register([*command, fp.any()], stdout=stdout)
    argv(*arguments)

    release_artifacts.main()

    assert capsys.readouterr().out == f"{digest(1)}\n"


def test_main_packages_and_verifies_the_chart_of_a_manifest_file(
    fp, argv, manifest, tmp_path, capsys
):
    path = tmp_path / "images.json"
    path.write_bytes(manifest.encode())
    fp.register(["helm", "package", fp.any()], callback=helm_package)
    argv("package", "--manifest", str(path), "--out", str(tmp_path / "charts"))
    release_artifacts.main()
    argv("verify", "--manifest", str(path), str(tmp_path / "charts"))

    release_artifacts.main()

    assert VERSION in capsys.readouterr().out.splitlines()[-1]
