"""Release packaging stamps the image digest, and the dry run stays off public services."""

import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from narwhal.deployment import release_manifest
from narwhal.deployment.release_manifest import Chart, Image, Manifest, Platform
from narwhal.observability.stack.start import services
from tools.maintenance import chart_tools, release_artifacts, release_dry_run

ROOT = Path(__file__).resolve().parents[2]
VALUES = ROOT / "deploy" / "helm" / "narwhal" / "values.yaml"
IMAGE = "ghcr.io/athrael-soju/narwhal@sha256:" + "a" * 64
OTHER = "ghcr.io/athrael-soju/narwhal@sha256:" + "b" * 64
HOST = "ghcr.io/athrael-soju/narwhal-host@sha256:" + "e" * 64


def helm() -> str | None:
    found = os.environ.get("HELM") or str(ROOT / "local" / "bin" / "helm")
    return found if os.access(found, os.X_OK) else shutil.which("helm")


def write_package(directory: Path, name: str, version: str, values: str | None = None) -> None:
    files = {f"{name}/Chart.yaml": f"apiVersion: v2\nname: {name}\nversion: {version}\n"
             f"appVersion: {version}\n"}  # fmt: skip
    if values is not None:
        files[f"{name}/values.yaml"] = values
        for path in release_artifacts.EMBEDDED:
            files[f"{name}/{path}"] = (VALUES.parent / path).read_text()
    with tarfile.open(directory / f"{name}-{version}.tgz", "w:gz") as archive:
        for member, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(member)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))


def entry(reference: str) -> Image:
    digest = reference.rsplit("@", 1)[1]
    return Image(reference, digest, {"linux/amd64": Platform(digest, "sha256:" + "f" * 64)})


def manifest(narwhal: str = IMAGE, version: str = "1.2.3") -> Manifest:
    """Return a manifest naming `narwhal`, a host image and the upstream pins, with no charts."""
    built = {"narwhal": narwhal, "narwhal-host": HOST}
    references = {**built, **release_manifest.UPSTREAM}
    return Manifest(version, {name: entry(references[name]) for name in release_manifest.IMAGES})


class StampTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text = VALUES.read_text()
        self.manifest = manifest()

    def test_the_stamp_sets_only_the_image_defaults(self) -> None:
        stamped = release_artifacts.stamp_values(self.text, release_artifacts.stamps(self.manifest))
        before, after = yaml.safe_load(self.text), yaml.safe_load(stamped)
        self.assertEqual(before["images"]["narwhal"], "")
        self.assertEqual(before["images"]["host"], "")
        self.assertEqual(after["images"]["narwhal"], IMAGE)
        self.assertEqual(after["images"]["host"], HOST)
        self.assertEqual(after["images"]["haproxy"], release_manifest.HAPROXY_IMAGE)
        self.assertEqual(after["monitoring"]["prometheus"]["image"], services.PROMETHEUS_IMAGE)
        self.assertEqual(after["monitoring"]["grafana"]["image"], services.GRAFANA_IMAGE)
        for path in release_artifacts.STAMPS:
            self.assertEqual(
                release_artifacts.stamped_image(stamped, path),
                self.manifest.reference(release_artifacts.STAMPS[path]),
            )

        after["images"]["narwhal"] = after["images"]["host"] = ""
        self.assertEqual(after, before)
        self.assertEqual(len(stamped.splitlines()), len(self.text.splitlines()))

    def test_the_chart_defaults_each_engine_image_to_the_pin_and_the_stamp_to_the_manifest(self):
        before = yaml.safe_load(self.text)
        self.assertEqual(before["images"]["engines"], release_manifest.tested_engines())
        other = "registry.example.com/vllm@sha256:" + "e" * 64
        pinned = Manifest(
            self.manifest.version, self.manifest.images, engines={"vllm": entry(other)}
        )
        stamped = release_artifacts.stamp_values(self.text, release_artifacts.stamps(pinned))
        self.assertEqual(yaml.safe_load(stamped)["images"]["engines"]["vllm"], other)

    def test_the_source_chart_defaults_the_upstream_images_to_the_release_pins(self) -> None:
        # Packaging re-stamps them from the manifest, which takes them from the same pins.
        for path, name in release_artifacts.STAMPS.items():
            if name in release_manifest.UPSTREAM:
                self.assertEqual(
                    release_artifacts.stamped_image(self.text, path),
                    release_manifest.UPSTREAM[name],
                    path,
                )

    def test_the_stamp_takes_only_an_image_by_digest(self) -> None:
        for image in ("ghcr.io/athrael-soju/narwhal:0.13.0", "narwhal@sha256:abc", 'x"@sha256:'):
            with self.assertRaises(ValueError, msg=image):
                release_artifacts.stamp_values(self.text, {("images", "narwhal"): image})

    def test_the_stamp_refuses_values_without_one_image_line(self) -> None:
        with self.assertRaisesRegex(ValueError, "no single images.narwhal"):
            release_artifacts.stamp_values(
                "images:\n  haproxy: x\n", {("images", "narwhal"): IMAGE}
            )
        twice = "images:\n  narwhal: x\nimages:\n  narwhal: y\n"
        with self.assertRaisesRegex(ValueError, "no single images.narwhal"):
            release_artifacts.stamp_values(twice, {("images", "narwhal"): IMAGE})

    def test_the_stamp_follows_the_key_path_not_the_key(self) -> None:
        text = "monitoring:\n  prometheus:\n    image: a\n  grafana:\n    image: b\n"
        stamped = release_artifacts.stamp_values(text, {("monitoring", "grafana", "image"): IMAGE})
        self.assertEqual(
            yaml.safe_load(stamped),
            {"monitoring": {"prometheus": {"image": "a"}, "grafana": {"image": IMAGE}}},
        )

    def test_the_stamped_images_satisfy_the_chart_schema(self) -> None:
        schema = json.loads((VALUES.parent / "values.schema.json").read_text())
        images = schema["properties"]["images"]
        self.assertEqual(set(images["required"]), {"narwhal", "haproxy"})
        for name in ("narwhal", "host", "haproxy"):
            pattern = images["properties"][name]["pattern"]
            self.assertIsNotNone(re.match(pattern, IMAGE), name)
            self.assertIsNone(re.match(pattern, "narwhal:1.2.3"), name)
        self.assertIsNone(re.match(images["properties"]["narwhal"]["pattern"], ""))
        self.assertIsNotNone(re.match(images["properties"]["host"]["pattern"], ""))


class VerifyTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)
        self.manifest = manifest()
        self.values = release_artifacts.stamp_values(
            VALUES.read_text(), release_artifacts.stamps(self.manifest)
        )

    def packages(self, version: str = "1.2.3", values: str | None = None) -> None:
        write_package(self.directory, "narwhal", version, values or self.values)

    def test_matching_packages_pass(self) -> None:
        self.packages()
        release_artifacts.verify(self.directory, self.manifest)

    def test_another_image_digest_fails(self) -> None:
        self.packages()
        with self.assertRaisesRegex(ValueError, "names images.narwhal"):
            release_artifacts.verify(self.directory, manifest(OTHER))

    def test_an_unstamped_chart_fails(self) -> None:
        self.packages(values=VALUES.read_text())
        with self.assertRaisesRegex(ValueError, "names images.narwhal ''"):
            release_artifacts.verify(self.directory, self.manifest)

    def test_an_upstream_image_the_manifest_does_not_name_fails(self) -> None:
        values = self.values.replace(services.GRAFANA_IMAGE, "grafana/grafana@sha256:" + "0" * 64)
        self.packages(values=values)
        with self.assertRaisesRegex(ValueError, "names monitoring.grafana.image"):
            release_artifacts.verify(self.directory, self.manifest)

    def test_another_version_fails(self) -> None:
        self.packages(version="1.2.3")
        with self.assertRaisesRegex(ValueError, "holds no narwhal-1.2.4.tgz"):
            release_artifacts.verify(self.directory, manifest(version="1.2.4"))
        self.packages(version="1.2.3")
        os.replace(self.directory / "narwhal-1.2.3.tgz", self.directory / "narwhal-1.2.5.tgz")
        with self.assertRaisesRegex(ValueError, "narwhal-1.2.5.tgz has version 1.2.3"):
            release_artifacts.verify(self.directory, manifest(version="1.2.5"))

    def test_a_package_without_the_charts_crd_or_dashboard_fails(self) -> None:
        for path in release_artifacts.EMBEDDED:
            with self.subTest(path):
                self.packages()
                with tarfile.open(self.directory / "narwhal-1.2.3.tgz") as archive:
                    members = {
                        m.name: archive.extractfile(m).read()  # type: ignore[union-attr]
                        for m in archive.getmembers()
                        if m.name != f"narwhal/{path}"
                    }
                members[f"narwhal/{path}"] = b"{}\n"
                with tarfile.open(self.directory / "narwhal-1.2.3.tgz", "w:gz") as archive:
                    for name, data in members.items():
                        info = tarfile.TarInfo(name)
                        info.size = len(data)
                        archive.addfile(info, io.BytesIO(data))
                with self.assertRaisesRegex(ValueError, f"holds another {path}"):
                    release_artifacts.verify(self.directory, self.manifest)

    def test_a_version_must_be_major_minor_patch(self) -> None:
        for version in ("v1.2.3", "1.2", "1.2.3-rc1", "01.2.3"):
            with self.assertRaises(ValueError, msg=version):
                release_artifacts.verify(self.directory, manifest(version=version))

    @unittest.skipUnless(helm(), "no helm: run make chart-tools")
    def test_helm_packages_the_chart_at_the_release_version(self) -> None:
        found = manifest(version="9.8.7")
        packages = release_artifacts.package(found, self.directory, str(helm()))
        self.assertEqual(set(packages), {"narwhal"})
        release_artifacts.verify(self.directory, found)
        shown = subprocess.run(
            [str(helm()), "show", "values", str(packages["narwhal"])],
            check=True, capture_output=True, text=True,
        ).stdout  # fmt: skip
        self.assertEqual(yaml.safe_load(shown)["images"]["narwhal"], IMAGE)
        self.assertEqual(yaml.safe_load(shown)["images"]["host"], HOST)
        # The source chart keeps its empty defaults.
        self.assertEqual(yaml.safe_load(VALUES.read_text())["images"]["narwhal"], "")


class ManifestWriterTests(unittest.TestCase):
    """`write_manifest` reads each image's platforms from the registry."""

    def registry(self, single: bool = False) -> tuple[dict, list[str]]:
        calls: list[str] = []
        documents: dict = {}

        def fetch(reference: str, config: bool) -> dict:
            calls.append(reference)
            digest = reference.rsplit("@", 1)[1]
            if config:
                return {"os": "linux", "architecture": "amd64"}
            if digest in documents:
                return documents[digest]
            if single:
                return {
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "config": {"digest": "sha256:" + digest[-64:-1][::-1] + "9"},
                }
            amd64 = {"os": "linux", "architecture": "amd64"}
            arm64 = {"os": "linux", "architecture": "arm64", "variant": "v8"}
            unknown = {"os": "unknown", "architecture": "unknown"}
            return {
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "manifests": [
                    {"digest": "sha256:" + number * 64, "platform": platform}
                    for number, platform in (("1", amd64), ("2", arm64), ("3", unknown))
                ],
            }

        for number in "12":
            documents["sha256:" + number * 64] = {
                "config": {"digest": "sha256:" + number * 63 + "c"}
            }
        return {"fetch": fetch}, calls

    def test_an_index_gives_each_platform_and_skips_attestations(self) -> None:
        stub, calls = self.registry()
        found = release_artifacts.write_manifest(
            "1.2.3", {"narwhal": IMAGE, "narwhal-host": HOST}, stub["fetch"]
        )
        entry = found.images["narwhal"]
        self.assertEqual(entry.digest, IMAGE.rsplit("@", 1)[1])
        self.assertEqual(set(entry.platforms), {"linux/amd64", "linux/arm64/v8"})
        self.assertEqual(entry.platforms["linux/amd64"].image_id, "sha256:" + "1" * 63 + "c")
        self.assertEqual(set(found.images), set(release_manifest.IMAGES))
        self.assertEqual(found.images["haproxy"].reference, release_manifest.HAPROXY_IMAGE)
        # The platform manifests are read from the image's own repository.
        self.assertIn("ghcr.io/athrael-soju/narwhal@sha256:" + "1" * 64, calls)
        self.assertIn("haproxy@sha256:" + "1" * 64, calls)

    def test_a_single_manifest_gives_its_config_s_platform(self) -> None:
        stub, _ = self.registry(single=True)
        found = release_artifacts.write_manifest(
            "1.2.3", {"narwhal": IMAGE, "narwhal-host": HOST}, stub["fetch"]
        )
        entry = found.images["narwhal-host"]
        self.assertEqual(list(entry.platforms), ["linux/amd64"])
        self.assertEqual(entry.platforms["linux/amd64"].manifest, entry.digest)

    def test_the_written_manifest_parses_and_names_the_charts(self) -> None:
        stub, _ = self.registry()
        digest = "sha256:" + "d" * 64
        charts = {
            name: f"oci://ghcr.io/athrael-soju/charts/{name}:1.2.3@{digest}"
            for name in release_manifest.CHARTS
        }
        found = release_artifacts.write_manifest(
            "1.2.3", {"narwhal": IMAGE, "narwhal-host": HOST}, stub["fetch"], charts
        )
        again = release_manifest.parse(found.encode())
        self.assertEqual(again, found)
        self.assertEqual(again.charts["narwhal"].digest, digest)

    def test_the_manifest_pins_each_backend_s_tested_engine_image(self) -> None:
        stub, _ = self.registry()
        found = release_artifacts.write_manifest(
            "1.2.3", {"narwhal": IMAGE, "narwhal-host": HOST}, stub["fetch"]
        )
        self.assertEqual(sorted(found.engines), sorted(release_manifest.tested_engines()))
        for name, reference in release_manifest.tested_engines().items():
            self.assertEqual(found.engines[name].reference, reference)
        # init writes the default backend's into the fleet, so the release must name it.
        self.assertIn("vllm", found.engines)

    def test_a_python_without_the_package_writes_no_manifest(self) -> None:
        # The tool run from the checkout alone registers no backend and writes a manifest whose
        # engines are empty.
        stub, _ = self.registry()
        with (
            patch.object(release_artifacts.backends, "names", return_value=[]),
            self.assertRaisesRegex(ValueError, "registers no engine backend .*vllm.*pip install"),
        ):
            release_artifacts.write_manifest(
                "1.2.3", {"narwhal": IMAGE, "narwhal-host": HOST}, stub["fetch"]
            )

    def test_an_older_package_that_lacks_a_backend_writes_no_manifest(self) -> None:
        stub, _ = self.registry()
        registered = [name for name in release_artifacts.backends.names() if name != "sglang"]
        with (
            patch.object(release_artifacts.backends, "names", return_value=registered),
            self.assertRaisesRegex(ValueError, "registers no engine backend sglang,"),
        ):
            release_artifacts.write_manifest(
                "1.2.3", {"narwhal": IMAGE, "narwhal-host": HOST}, stub["fetch"]
            )

    def test_a_release_with_no_tested_engine_image_writes_no_manifest(self) -> None:
        stub, _ = self.registry()
        with (
            patch.object(release_manifest, "tested_engines", return_value={}),
            self.assertRaisesRegex(ValueError, "no engine backend names a tested engine image"),
        ):
            release_artifacts.write_manifest(
                "1.2.3", {"narwhal": IMAGE, "narwhal-host": HOST}, stub["fetch"]
            )

    def test_both_built_images_are_required(self) -> None:
        stub, _ = self.registry()
        with self.assertRaisesRegex(ValueError, "name the built images"):
            release_artifacts.write_manifest("1.2.3", {"narwhal": IMAGE}, stub["fetch"])


class RegistryOutputTests(unittest.TestCase):
    def test_the_repository_drops_only_the_tag(self) -> None:
        for reference, expected in (
            ("localhost:5000/narwhal:0.13.0", "localhost:5000/narwhal"),
            ("ghcr.io/athrael-soju/narwhal:0.13.0", "ghcr.io/athrael-soju/narwhal"),
            ("narwhal:0.13.0", "narwhal"),
        ):
            self.assertEqual(release_artifacts.repository(reference), expected)
        for reference in ("localhost:5000/narwhal", "narwhal"):
            with self.assertRaises(ValueError, msg=reference):
                release_artifacts.repository(reference)

    def inspected(self, digests: str) -> str:
        result = subprocess.CompletedProcess([], 0, stdout=digests, stderr="")
        with patch.object(release_artifacts.subprocess, "run", return_value=result):
            return release_artifacts.image_digest("localhost:5000/narwhal:0.13.0")

    def test_the_image_digest_is_the_pushed_repository_s(self) -> None:
        digest = "sha256:" + "c" * 64
        found = self.inspected(
            f'["other.example/narwhal@sha256:{"d" * 64}", "localhost:5000/narwhal@{digest}"]'
        )
        self.assertEqual(found, digest)

    def test_no_or_several_digests_fail(self) -> None:
        two = [f"localhost:5000/narwhal@sha256:{letter * 64}" for letter in "cd"]
        for digests in ("null", "[]", json.dumps(two)):
            with self.assertRaisesRegex(ValueError, "no single registry digest"):
                self.inspected(digests)

    def held(self, *results: subprocess.CompletedProcess, revision: str | None = None) -> str:
        with patch.object(release_artifacts.subprocess, "run", side_effect=results):
            return release_artifacts.published("ghcr.io/o/narwhal:1.2.3", revision)

    def test_a_tag_the_registry_holds_gives_its_digest(self) -> None:
        digest = "sha256:" + "a" * 64
        manifest = subprocess.CompletedProcess([], 0, stdout=json.dumps({"digest": digest}))
        self.assertEqual(self.held(manifest), digest)
        labels = {"config": {"Labels": {release_artifacts.REVISION: "abc"}}}
        for image in (labels, {"linux/amd64": labels, "linux/arm64": labels}):
            config = subprocess.CompletedProcess([], 0, stdout=json.dumps(image))
            self.assertEqual(self.held(manifest, config, revision="abc"), digest)
            # A tag an earlier attempt pushed from another commit is never moved.
            with self.assertRaisesRegex(ValueError, "built from abc, not def"):
                self.held(manifest, config, revision="def")

    def test_only_a_missing_tag_reads_as_absent(self) -> None:
        for stderr in (
            "ERROR: ghcr.io/o/narwhal:1.2.3: not found",
            "MANIFEST_UNKNOWN: manifest unknown",
        ):
            missing = subprocess.CompletedProcess([], 1, stdout="", stderr=stderr)
            self.assertEqual(self.held(missing), "")
        denied = subprocess.CompletedProcess([], 1, stdout="", stderr="ERROR: denied")
        with self.assertRaisesRegex(ValueError, "cannot read ghcr.io/o/narwhal:1.2.3"):
            self.held(denied)

    def test_helm_push_output_gives_the_chart_digest(self) -> None:
        digest = "sha256:" + "e" * 64
        output = f"Pushed: localhost:5000/charts/narwhal:1.2.3\nDigest: {digest}\n"
        result = subprocess.CompletedProcess([], 0, stdout="", stderr=output)
        with patch.object(release_artifacts.subprocess, "run", return_value=result) as run:
            found = release_artifacts.push_chart(
                Path("narwhal-1.2.3.tgz"), "oci://localhost:5000/charts", plain_http=True
            )
        self.assertEqual(found, digest)
        self.assertIn("--plain-http", run.call_args.args[0])
        with self.assertRaisesRegex(ValueError, "not oci://"):
            release_artifacts.push_chart(Path("x.tgz"), "https://localhost:5000/charts")


class PushedCheckTests(unittest.TestCase):
    """`check_pushed` lets the sign job sign only the images, chart and manifest of its run."""

    CHART = "ghcr.io/athrael-soju/charts/narwhal@sha256:" + "d" * 64

    def setUp(self) -> None:
        written = manifest()
        chart = Chart("oci://ghcr.io/athrael-soju/charts/narwhal:1.2.3", "sha256:" + "d" * 64)
        self.data = Manifest(written.version, written.images, {"narwhal": chart}).encode()
        self.built = {"narwhal": IMAGE, "narwhal-host": HOST}
        self.charts = {"narwhal": self.CHART}
        self.registry = {
            reference.split("@")[0] + ":1.2.3": reference.split("@")[1]
            for reference in (IMAGE, HOST, self.CHART)
        }

    def check(self, **changes: object) -> None:
        arguments: dict = {
            "version": "1.2.3",
            "data": self.data,
            "built": self.built,
            "charts": self.charts,
            "held": None,
            "read": lambda tag: self.registry.get(tag, ""),
        }
        arguments.update(changes)
        release_artifacts.check_pushed(**arguments)

    def test_this_run_s_build_passes(self) -> None:
        self.check()
        self.check(held=self.data)

    def test_a_tag_that_names_another_digest_fails_naming_the_artifact(self) -> None:
        for tag in self.registry:
            with self.subTest(tag=tag):
                registry = dict(self.registry, **{tag: "sha256:" + "0" * 64})
                with self.assertRaisesRegex(
                    ValueError, rf"the (image|chart) {re.escape(tag)} names sha256:0{{64}} in "
                ):
                    self.check(read=registry.get)

    def test_a_missing_tag_fails(self) -> None:
        with self.assertRaisesRegex(
            ValueError, "the chart ghcr.io/athrael-soju/charts/narwhal:1.2.3 names nothing"
        ):
            self.check(read=lambda tag: "" if "charts" in tag else self.registry[tag])

    def test_a_manifest_that_names_another_build_fails(self) -> None:
        with self.assertRaisesRegex(ValueError, "the release manifest names the image narwhal "):
            self.check(built=dict(self.built, narwhal=OTHER), read=lambda tag: OTHER[-71:])
        other = self.CHART.replace("d" * 64, "c" * 64)
        with self.assertRaisesRegex(ValueError, "the release manifest names the chart narwhal "):
            self.check(charts={"narwhal": other}, read=lambda tag: other[-71:])
        with self.assertRaisesRegex(ValueError, "the release manifest is for 1.2.3, not 1.2.4"):
            self.check(version="1.2.4", read=lambda tag: "")

    def test_a_release_that_holds_another_manifest_fails(self) -> None:
        with self.assertRaisesRegex(ValueError, "the GitHub release v1.2.3 holds another"):
            self.check(held=self.data.replace(b"1.2.3", b"1.2.3 ", 1))

    def test_every_built_image_and_chart_is_named(self) -> None:
        with self.assertRaisesRegex(ValueError, "name the built images"):
            self.check(built={"narwhal": IMAGE})
        with self.assertRaisesRegex(ValueError, "and the charts narwhal"):
            self.check(charts={})


class DryRunOfflineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.key = Path("cosign.key")

    def test_signing_uses_the_key_and_no_transparency_log_or_signing_config(self) -> None:
        commands = (
            release_dry_run.sign_command("cosign", self.key, IMAGE),
            release_dry_run.attest_command("cosign", self.key, Path("sbom.json"), IMAGE),
        )
        for command in commands:
            self.assertIn("--tlog-upload=false", command)
            self.assertIn("--use-signing-config=false", command)
            self.assertIn("--new-bundle-format=true", command)
            self.assertEqual(command[command.index("--key") + 1], "cosign.key")
            self.assertNotIn("--identity-token", command)

    def test_verifying_uses_the_key_and_ignores_the_transparency_log(self) -> None:
        for attestation in (False, True):
            command = release_dry_run.verify_command(
                "cosign", Path("cosign.pub"), IMAGE, attestation
            )
            self.assertIn("--insecure-ignore-tlog=true", command)
            self.assertIn("--new-bundle-format=true", command)
            self.assertIn("--key", command)
            self.assertNotIn("--certificate-identity-regexp", command)

    def test_every_tool_runs_behind_a_closed_loopback_proxy(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            env = release_dry_run.offline_environment(Path(scratch))
            for name in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
                self.assertEqual(env[name], "http://127.0.0.1:9", name)
            self.assertEqual(env["NO_PROXY"], "localhost,127.0.0.1")
            for name in ("HOME", "DOCKER_CONFIG", "TUF_ROOT", "XDG_CONFIG_HOME"):
                self.assertTrue(env[name].startswith(scratch), name)
            self.assertNotIn("GITHUB_TOKEN", env)
            self.assertNotIn("ACTIONS_ID_TOKEN_REQUEST_URL", env)

    def test_blob_signing_uses_the_key_and_no_transparency_log(self) -> None:
        bundle, blob = Path("manifest.sigstore.json"), Path("manifest.json")
        sign = release_dry_run.sign_blob_command("cosign", self.key, bundle, blob)
        verify = release_dry_run.verify_blob_command("cosign", Path("cosign.pub"), bundle, blob)
        self.assertIn("--tlog-upload=false", sign)
        self.assertIn("--use-signing-config=false", sign)
        self.assertIn("--insecure-ignore-tlog=true", verify)
        for command in (sign, verify):
            self.assertEqual(command[command.index("--bundle") + 1], str(bundle))
            self.assertEqual(command[-1], str(blob))

    def test_an_existing_registry_must_be_on_loopback(self) -> None:
        for address in ("localhost:5000", "127.0.0.1:41000"):
            self.assertEqual(release_dry_run.loopback(address), address)
        for address in ("ghcr.io", "registry.example:5000", "10.0.0.1:5000", "localhost:0"):
            with self.assertRaises(SystemExit, msg=address):
                release_dry_run.loopback(address)

    def test_the_registry_listens_on_loopback_only(self) -> None:
        source = Path(release_dry_run.__file__).read_text()
        self.assertIn('"127.0.0.1::5000"', source)
        self.assertRegex(
            release_dry_run.REGISTRY_IMAGE, r"^registry:3\.\d+\.\d+@sha256:[0-9a-f]{64}$"
        )


class ReleaseToolPinTests(unittest.TestCase):
    def test_cosign_and_syft_install_only_with_release(self) -> None:
        self.assertEqual(set(chart_tools.RELEASE_TOOLS), {"cosign", "syft"})
        self.assertFalse(set(chart_tools.RELEASE_TOOLS) & set(chart_tools.TOOLS))
        for name, tool in chart_tools.RELEASE_TOOLS.items():
            url = tool["url"].format(version=tool["version"], arch="amd64")
            self.assertIn(tool["version"].removeprefix("v"), url, name)
            self.assertEqual(set(tool["binary_sha256"]), {"amd64", "arm64"}, name)
            if tool["member"] is not None:
                self.assertEqual(set(tool["sha256"]), {"amd64", "arm64"}, name)
            for digest in tool["binary_sha256"].values():
                self.assertRegex(digest, r"^[0-9a-f]{64}$")


if __name__ == "__main__":
    unittest.main()
