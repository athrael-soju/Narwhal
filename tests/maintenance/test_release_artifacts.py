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

from tools.maintenance import chart_tools, release_artifacts, release_dry_run

ROOT = Path(__file__).resolve().parents[2]
VALUES = ROOT / "deploy" / "helm" / "narwhal" / "values.yaml"
IMAGE = "ghcr.io/athrael-soju/narwhal@sha256:" + "a" * 64
OTHER = "ghcr.io/athrael-soju/narwhal@sha256:" + "b" * 64


def helm() -> str | None:
    found = os.environ.get("HELM") or str(ROOT / "local" / "bin" / "helm")
    return found if os.access(found, os.X_OK) else shutil.which("helm")


def write_package(directory: Path, name: str, version: str, values: str | None = None) -> None:
    files = {f"{name}/Chart.yaml": f"apiVersion: v2\nname: {name}\nversion: {version}\n"
             f"appVersion: {version}\n"}  # fmt: skip
    if values is not None:
        files[f"{name}/values.yaml"] = values
    with tarfile.open(directory / f"{name}-{version}.tgz", "w:gz") as archive:
        for member, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(member)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))


class StampTests(unittest.TestCase):
    def test_the_stamp_sets_only_the_default_image(self) -> None:
        text = VALUES.read_text()
        stamped = release_artifacts.stamp_values(text, IMAGE)
        before, after = yaml.safe_load(text), yaml.safe_load(stamped)
        self.assertEqual(before["images"]["narwhal"], "")
        self.assertEqual(after["images"]["narwhal"], IMAGE)
        after["images"]["narwhal"] = ""
        self.assertEqual(after, before)
        self.assertEqual(release_artifacts.stamped_image(stamped), IMAGE)
        self.assertEqual(len(stamped.splitlines()), len(text.splitlines()))

    def test_the_stamp_takes_only_an_image_by_digest(self) -> None:
        text = VALUES.read_text()
        for image in ("ghcr.io/athrael-soju/narwhal:0.13.0", "narwhal@sha256:abc", 'x"@sha256:'):
            with self.assertRaises(ValueError, msg=image):
                release_artifacts.stamp_values(text, image)

    def test_the_stamp_refuses_values_without_one_image_line(self) -> None:
        with self.assertRaisesRegex(ValueError, "no single"):
            release_artifacts.stamp_values("images:\n  haproxy: x\n", IMAGE)

    def test_the_stamped_image_satisfies_the_chart_schema(self) -> None:
        schema = json.loads((VALUES.parent / "values.schema.json").read_text())
        pattern = schema["properties"]["images"]["properties"]["narwhal"]["pattern"]
        self.assertIsNotNone(re.match(pattern, IMAGE))
        self.assertIsNone(re.match(pattern, ""))


class VerifyTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)
        self.values = release_artifacts.stamp_values(VALUES.read_text(), IMAGE)

    def packages(self, version: str = "1.2.3", values: str | None = None) -> None:
        write_package(self.directory, "narwhal", version, values or self.values)
        write_package(self.directory, "narwhal-crds", version)

    def test_matching_packages_pass(self) -> None:
        self.packages()
        release_artifacts.verify(self.directory, "1.2.3", IMAGE)

    def test_another_image_digest_fails(self) -> None:
        self.packages()
        with self.assertRaisesRegex(ValueError, "names image"):
            release_artifacts.verify(self.directory, "1.2.3", OTHER)

    def test_an_unstamped_chart_fails(self) -> None:
        self.packages(values=VALUES.read_text())
        with self.assertRaisesRegex(ValueError, "names image ''"):
            release_artifacts.verify(self.directory, "1.2.3", IMAGE)

    def test_another_version_fails(self) -> None:
        self.packages(version="1.2.3")
        with self.assertRaisesRegex(ValueError, "holds no narwhal-1.2.4.tgz"):
            release_artifacts.verify(self.directory, "1.2.4", IMAGE)
        write_package(self.directory, "narwhal-crds", "1.2.3")
        os.replace(
            self.directory / "narwhal-crds-1.2.3.tgz", self.directory / "narwhal-crds-1.2.5.tgz"
        )
        write_package(self.directory, "narwhal", "1.2.5", self.values)
        with self.assertRaisesRegex(ValueError, "narwhal-crds-1.2.5.tgz has version 1.2.3"):
            release_artifacts.verify(self.directory, "1.2.5", IMAGE)

    def test_a_version_must_be_major_minor_patch(self) -> None:
        for version in ("v1.2.3", "1.2", "1.2.3-rc1", "01.2.3"):
            with self.assertRaises(ValueError, msg=version):
                release_artifacts.verify(self.directory, version, IMAGE)

    @unittest.skipUnless(helm(), "no helm: run make chart-tools")
    def test_helm_packages_both_charts_at_the_release_version(self) -> None:
        packages = release_artifacts.package("9.8.7", IMAGE, self.directory, str(helm()))
        self.assertEqual(set(packages), {"narwhal", "narwhal-crds"})
        release_artifacts.verify(self.directory, "9.8.7", IMAGE)
        shown = subprocess.run(
            [str(helm()), "show", "values", str(packages["narwhal"])],
            check=True, capture_output=True, text=True,
        ).stdout  # fmt: skip
        self.assertEqual(yaml.safe_load(shown)["images"]["narwhal"], IMAGE)
        # The source chart keeps its empty default.
        self.assertEqual(yaml.safe_load(VALUES.read_text())["images"]["narwhal"], "")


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

    def test_the_registry_listens_on_loopback_only(self) -> None:
        source = Path(release_dry_run.__file__).read_text()
        self.assertIn('"--publish", "127.0.0.1::5000"', source)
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
