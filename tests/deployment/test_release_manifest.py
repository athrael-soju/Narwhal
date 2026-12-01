"""The release manifest: its format, the image ID rule, and the pin a fleet holds."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from narwhal.deployment import fleet_resource, release_manifest
from narwhal.deployment.release_manifest import ManifestError
from narwhal.dev import cli

INDEX = "sha256:" + "a" * 64
PLATFORM_MANIFEST = "sha256:" + "b" * 64
CONFIG = "sha256:" + "c" * 64
CHART = "sha256:" + "d" * 64


def entry(reference: str) -> dict:
    digest = reference.rsplit("@", 1)[1]
    return {
        "reference": reference,
        "digest": digest,
        "platforms": {"linux/amd64": {"manifest": PLATFORM_MANIFEST, "image_id": CONFIG}},
    }


def document(version: str = "1.2.3") -> dict:
    references = {
        "narwhal": f"ghcr.io/athrael-soju/narwhal@{INDEX}",
        "narwhal-host": f"ghcr.io/athrael-soju/narwhal-host@{INDEX}",
        **release_manifest.UPSTREAM,
    }
    return {
        "schema": "narwhal.release-manifest",
        "schema_version": 1,
        "version": version,
        "images": {name: entry(reference) for name, reference in references.items()},
        "engines": {},
        "charts": {
            name: {
                "reference": f"oci://ghcr.io/athrael-soju/charts/{name}:{version}",
                "digest": CHART,
            }
            for name in release_manifest.CHARTS
        },
    }


def encode(value: dict) -> bytes:
    return (json.dumps(value, indent=2) + "\n").encode()


# A cosign that logs each call and its blob and bundle, then exits with the status that the
# file `status` beside it holds, writing `stderr` from beside it.
FAKE_COSIGN = """#!{python} -I
import json, sys
from pathlib import Path
here = Path(__file__).parent
args = sys.argv[1:]
call = {{
    "args": args,
    "blob": Path(args[1]).read_text(),
    "bundle": Path(args[args.index("--bundle") + 1]).read_text(),
}}
with open(here / "calls.jsonl", "a") as log:
    log.write(json.dumps(call) + "\\n")
sys.stderr.write((here / "stderr").read_text())
sys.exit(int((here / "status").read_text()))
"""


def fake_cosign(directory: Path, status: int = 0, stderr: str = "") -> Path:
    """Write a fake `cosign` into `directory` and return the directory, to put on PATH."""
    directory.mkdir(parents=True, exist_ok=True)
    cosign = directory / "cosign"
    cosign.write_text(FAKE_COSIGN.format(python=sys.executable))
    cosign.chmod(0o755)
    (directory / "status").write_text(str(status))
    (directory / "stderr").write_text(stderr)
    return directory


def cosign_calls(directory: Path) -> list[dict]:
    log = directory / "calls.jsonl"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


def fleet(data: bytes | None = None, version: str = "1.2.3") -> dict:
    spec: dict = {}
    if data is not None:
        spec["release"] = {"version": version, "manifestSha256": release_manifest.sha256(data)}
    return {"spec": spec}


class FormatTests(unittest.TestCase):
    def test_a_manifest_round_trips_byte_for_byte(self) -> None:
        data = encode(document())
        found = release_manifest.parse(data)
        self.assertEqual(found.version, "1.2.3")
        self.assertEqual(set(found.images), set(release_manifest.IMAGES))
        self.assertEqual(found.encode(), data)
        self.assertEqual(found.charts["narwhal"].digest, CHART)

    def test_the_schema_and_version_are_checked(self) -> None:
        for change, message in (
            ({"schema": "narwhal.fleet"}, "schema"),
            ({"schema_version": 2}, "newer than this build"),
            ({"version": "v1.2.3"}, "MAJOR.MINOR.PATCH"),
            ({"extra": 1}, "unknown field extra"),
        ):
            with self.subTest(change=change), self.assertRaisesRegex(ManifestError, message):
                release_manifest.parse(encode({**document(), **change}))

    def test_every_image_is_required_by_digest(self) -> None:
        broken = document()
        del broken["images"]["narwhal-host"]
        with self.assertRaisesRegex(ManifestError, "images has no narwhal-host"):
            release_manifest.parse(encode(broken))
        for field, value, message in (
            ("reference", "ghcr.io/athrael-soju/narwhal:1.2.3", "<repository>@sha256"),
            ("digest", "sha256:" + "e" * 64, "not its digest"),
            ("digest", "sha256:abc", "64 hex digits"),
            ("platforms", {}, "at least one platform"),
            ("platforms", {"amd64": {}}, "is not <os>/<arch>"),
            (
                "platforms",
                {"linux/amd64": {"manifest": PLATFORM_MANIFEST, "image_id": "abc"}},
                "image_id must be sha256",
            ),
        ):
            broken = document()
            broken["images"]["narwhal"][field] = value
            with (
                self.subTest(field=field, value=value),
                self.assertRaisesRegex(ManifestError, message),
            ):
                release_manifest.parse(encode(broken))

    def test_each_chart_is_the_release_s_by_name_and_tag(self) -> None:
        for reference, message in (
            ("oci://ghcr.io/athrael-soju/charts/narwhal:1.2.4", "not the release's 1.2.3"),
            ("oci://ghcr.io/athrael-soju/charts/other:1.2.3", "oci://<registry>/narwhal:<tag>"),
            ("https://ghcr.io/athrael-soju/charts/narwhal:1.2.3", "oci://"),
        ):
            broken = document()
            broken["charts"]["narwhal"]["reference"] = reference
            with self.subTest(reference=reference), self.assertRaisesRegex(ManifestError, message):
                release_manifest.parse(encode(broken))
        broken = document()
        del broken["charts"]["narwhal"]
        with self.assertRaisesRegex(ManifestError, "charts has no narwhal"):
            release_manifest.parse(encode(broken))
        # Chart packaging reads the manifest before the charts exist.
        broken["charts"] = {}
        self.assertEqual(release_manifest.parse(encode(broken), charts=False).charts, {})

    def test_an_engine_image_takes_the_image_shape(self) -> None:
        found = document()
        found["engines"] = {"vllm": entry("registry.example/engine@" + INDEX)}
        self.assertEqual(release_manifest.parse(encode(found)).engines["vllm"].digest, INDEX)
        found["engines"] = {"Bad Name": entry("registry.example/engine@" + INDEX)}
        with self.assertRaisesRegex(ManifestError, "backend names"):
            release_manifest.parse(encode(found))

    def test_a_large_or_non_json_manifest_is_refused(self) -> None:
        with self.assertRaisesRegex(ManifestError, "at most"):
            release_manifest.parse(b" " * (release_manifest.MAX_BYTES + 1))
        with self.assertRaisesRegex(ManifestError, "not JSON"):
            release_manifest.parse(b"{")


class ImageIdTests(unittest.TestCase):
    def setUp(self) -> None:
        self.image = release_manifest.parse(encode(document())).images["narwhal"]

    def test_both_image_stores_ids_match(self) -> None:
        # The containerd store's .Id is the index digest.
        # The classic store's .Id is the config digest.
        self.assertTrue(self.image.matches(INDEX, "linux/amd64"))
        self.assertTrue(self.image.matches(CONFIG, "linux/amd64"))

    def test_any_other_id_is_refused(self) -> None:
        self.assertFalse(self.image.matches(PLATFORM_MANIFEST, "linux/amd64"))
        self.assertFalse(self.image.matches("sha256:" + "0" * 64, "linux/amd64"))
        # Another platform's config digest is not this host's image.
        self.assertFalse(self.image.matches(CONFIG, "linux/arm64"))


class ResolveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.data = encode(document())
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / release_manifest.FILE_NAME
        self.path.write_bytes(self.data)
        self.fetched: list[str] = []

    def fetch(self, version: str) -> bytes:
        self.fetched.append(version)
        return self.data

    def test_a_fleet_without_a_release_uses_no_manifest(self) -> None:
        self.assertIsNone(release_manifest.resolve(fleet(), fetcher=self.fetch))
        self.assertEqual(self.fetched, [])

    def test_a_manifest_for_an_unpinned_fleet_is_refused_with_the_pin_to_set(self) -> None:
        for options in ({"path": self.path}, {"version": "1.2.3"}):
            with self.subTest(options=options):
                with self.assertRaisesRegex(ManifestError, "spec.release is unset") as caught:
                    release_manifest.resolve(fleet(), fetcher=self.fetch, **options)
                self.assertIn(release_manifest.sha256(self.data), str(caught.exception))

    def test_a_pinned_fleet_reads_its_version_or_the_file(self) -> None:
        found = release_manifest.resolve(fleet(self.data), fetcher=self.fetch)
        assert found is not None
        self.assertEqual(found.version, "1.2.3")
        self.assertEqual(self.fetched, ["1.2.3"])
        found = release_manifest.resolve(fleet(self.data), path=self.path, fetcher=self.fetch)
        self.assertEqual(self.fetched, ["1.2.3"])

    def test_bytes_that_differ_from_the_pin_are_refused(self) -> None:
        # The same manifest, re-indented: equal as JSON, but not the pinned bytes.
        self.path.write_bytes(json.dumps(document()).encode())
        with self.assertRaisesRegex(ManifestError, "not spec.release.manifestSha256"):
            release_manifest.resolve(fleet(self.data), path=self.path)

    def test_the_release_must_match_the_pinned_version(self) -> None:
        with self.assertRaisesRegex(ManifestError, "--release 1.2.4 differs"):
            release_manifest.resolve(fleet(self.data), version="1.2.4", fetcher=self.fetch)
        other = encode(document("1.2.4"))
        self.path.write_bytes(other)
        with self.assertRaisesRegex(ManifestError, "is for 1.2.4, not spec.release.version"):
            release_manifest.resolve(fleet(other, "1.2.3"), path=self.path)

    def test_the_image_defaults_come_from_the_manifest_or_this_build(self) -> None:
        found = release_manifest.parse(self.data)
        self.assertEqual(
            release_manifest.image_defaults(found),
            {
                "haproxy": release_manifest.HAPROXY_IMAGE,
                "host": f"ghcr.io/athrael-soju/narwhal-host@{INDEX}",
            },
        )
        self.assertEqual(
            release_manifest.image_defaults(None), {"haproxy": release_manifest.HAPROXY_IMAGE}
        )


class SignatureTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.data = encode(document())
        self.path = self.root / release_manifest.FILE_NAME
        self.path.write_bytes(self.data)
        self.bundle = self.root / release_manifest.BUNDLE_NAME
        self.bundle.write_text('{"mediaType": "synthetic bundle"}')
        self.bin = self.root / "bin"

    def cosign(self, status: int = 0, stderr: str = "") -> None:
        fake_cosign(self.bin, status, stderr)
        path = patch.dict(os.environ, {"PATH": str(self.bin)})
        path.start()
        self.addCleanup(path.stop)

    def resolve(self, **options: Any) -> release_manifest.Manifest | None:
        return release_manifest.resolve(fleet(self.data), signed=True, **options)

    def test_cosign_checks_the_pinned_bytes_with_the_bundle_beside_the_file(self) -> None:
        self.cosign()
        found = self.resolve(path=self.path)
        assert found is not None
        self.assertEqual(found.version, "1.2.3")
        [call] = cosign_calls(self.bin)
        blob, bundle = call["args"][1], call["args"][3]
        self.assertEqual(
            call["args"],
            [
                "verify-blob", blob, "--bundle", bundle,
                "--certificate-identity-regexp",
                r"^https://github\.com/athrael-soju/Narwhal/\.github/workflows/release\.yml"
                r"@refs/heads/main$",
                "--certificate-oidc-issuer", "https://token.actions.githubusercontent.com",
            ],
        )  # fmt: skip
        self.assertEqual(call["blob"].encode(), self.data)
        self.assertEqual(call["bundle"], self.bundle.read_text())
        # cosign reads a private copy of the pinned bytes, which is gone once it returns.
        self.assertNotEqual(Path(blob), self.path)
        self.assertFalse(Path(blob).exists())

    def test_a_fetched_manifest_is_checked_with_its_release_s_bundle(self) -> None:
        self.cosign()
        asked: list[str] = []

        def bundle(version: str) -> bytes:
            asked.append(version)
            return b'{"mediaType": "release bundle"}'

        self.resolve(fetcher=lambda version: self.data, bundle_fetcher=bundle)
        self.assertEqual(asked, ["1.2.3"])
        [call] = cosign_calls(self.bin)
        self.assertEqual(call["bundle"], '{"mediaType": "release bundle"}')

    def test_a_refused_signature_names_cosign_s_reason_and_the_download(self) -> None:
        self.cosign(1, "Error: none of the expected identities matched\nmain.go:74: error\n")
        with self.assertRaises(ManifestError) as caught:
            self.resolve(path=self.path)
        message = str(caught.exception)
        self.assertIn("cosign refused the release manifest's signature: main.go:74: error", message)
        self.assertIn(
            "gh release download v1.2.3 --repo athrael-soju/Narwhal "
            "--pattern 'narwhal-release-manifest.json*'",
            message,
        )
        self.assertIn(release_manifest.SIGNATURE_PAGE, message)

    def test_without_cosign_on_path_the_check_names_the_install_page(self) -> None:
        self.bin.mkdir()
        with (
            patch.dict(os.environ, {"PATH": str(self.bin)}),
            self.assertRaises(ManifestError) as caught,
        ):
            self.resolve(path=self.path)
        self.assertEqual(
            str(caught.exception),
            "cosign is not on PATH, and it checks the release manifest's signature. Install "
            f"cosign v3 as {release_manifest.SIGNATURE_PAGE} shows",
        )

    def test_a_file_without_its_bundle_names_the_bundle_and_the_download(self) -> None:
        self.cosign()
        self.bundle.unlink()
        with self.assertRaises(ManifestError) as caught:
            self.resolve(path=self.path)
        self.assertEqual(
            str(caught.exception),
            f"{self.path} has no bundle {self.bundle}, which holds its signature. Download the "
            "manifest and its bundle into one directory with gh release download v1.2.3 --repo "
            "athrael-soju/Narwhal --pattern 'narwhal-release-manifest.json*'",
        )
        self.assertEqual(cosign_calls(self.bin), [])

    def test_an_unsigned_resolve_runs_no_cosign(self) -> None:
        self.cosign(1)
        release_manifest.resolve(fleet(self.data), path=self.path)
        self.assertEqual(cosign_calls(self.bin), [])

    def test_the_pin_is_checked_before_the_signature(self) -> None:
        self.cosign()
        self.path.write_bytes(self.data + b"\n")
        with self.assertRaisesRegex(ManifestError, "not spec.release.manifestSha256"):
            self.resolve(path=self.path)
        self.assertEqual(cosign_calls(self.bin), [])


class FetchTests(unittest.TestCase):
    def test_the_release_url_is_the_github_release_asset(self) -> None:
        self.assertEqual(
            release_manifest.release_url("1.2.3"),
            "https://github.com/athrael-soju/Narwhal/releases/download/v1.2.3/"
            "narwhal-release-manifest.json",
        )
        self.assertEqual(
            release_manifest.release_url("1.2.3", release_manifest.BUNDLE_NAME),
            "https://github.com/athrael-soju/Narwhal/releases/download/v1.2.3/"
            "narwhal-release-manifest.json.sigstore.json",
        )
        with self.assertRaisesRegex(ManifestError, "MAJOR.MINOR.PATCH"):
            release_manifest.release_url("main")

    def test_a_redirect_away_from_https_is_refused(self) -> None:
        handler = release_manifest._HttpsOnly()
        with self.assertRaisesRegex(ManifestError, "not HTTPS"):
            handler.redirect_request(None, None, 302, "Found", {}, "http://example.com/x")

    def test_a_network_failure_names_the_url(self) -> None:
        with (
            patch.object(
                release_manifest.urllib.request.OpenerDirector, "open", side_effect=OSError("down")
            ),
            self.assertRaisesRegex(ManifestError, "releases/download/v1.2.3/.*down"),
        ):
            release_manifest.fetch("1.2.3")

    def test_the_bundle_comes_from_the_same_release(self) -> None:
        with (
            patch.object(
                release_manifest.urllib.request.OpenerDirector, "open", side_effect=OSError("down")
            ),
            self.assertRaisesRegex(
                ManifestError,
                "the release manifest's bundle .*/v1.2.3/narwhal-release-manifest.json.sigstore",
            ),
        ):
            release_manifest.fetch_bundle("1.2.3")


class FleetFieldTests(unittest.TestCase):
    def test_spec_release_requires_both_fields(self) -> None:
        release = fleet_resource.SCHEMA["properties"]["spec"]["properties"]["release"]
        self.assertEqual(set(release["required"]), {"version", "manifestSha256"})
        self.assertEqual(release["properties"]["manifestSha256"]["pattern"], "^[0-9a-f]{64}$")

    def test_the_crd_has_no_haproxy_default_of_its_own(self) -> None:
        images = fleet_resource.SCHEMA["properties"]["spec"]["properties"]["images"]
        self.assertNotIn("default", images["properties"]["haproxy"])
        self.assertEqual(set(images["properties"]), {"haproxy", "host"})


class CommandTests(unittest.TestCase):
    def run_cli(self, words: list[str]) -> tuple[int, str]:
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            try:
                code = cli.main(words)
            except SystemExit as error:
                code = int(error.code or 0)
        return code, err.getvalue()

    def test_the_two_release_options_exclude_each_other(self) -> None:
        code, err = self.run_cli(
            ["deploy", "plan", "--release", "1.2.3", "--release-manifest", "m.json",
             "--run", "runs/x", "--fleet", "f.yaml"]
        )  # fmt: skip
        self.assertEqual(code, 2)
        self.assertIn("not allowed with argument --release", err)

    def test_a_local_fleet_takes_no_release(self) -> None:
        for option in (
            ["--release", "1.2.3"],
            ["--release-manifest", "m.json"],
            ["--skip-signature-check"],
        ):
            code, err = self.run_cli(["deploy", "plan", "--target", "local", *option])
            self.assertEqual(code, 2, option)
            self.assertIn(f"{option[0]} does not apply to --target local", err)


if __name__ == "__main__":
    unittest.main()
