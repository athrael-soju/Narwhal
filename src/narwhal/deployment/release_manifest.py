"""The release manifest: every image and chart one Narwhal release pins, by digest.

A release writes `narwhal-release-manifest.json`, a `narwhal.release-manifest` document, and
attaches it with a keyless cosign bundle to its GitHub release. Each image entry holds the
`reference` a host or cluster pulls, its `digest`, and a `manifest` and `image_id` for each
platform. `image_matches` accepts an image ID only if it is the digest or the host platform's
config digest. `engines` holds a tested engine image for each backend when the release names one.

A fleet pins the manifest it deploys in `spec.release`: the version and the SHA-256 of its bytes.
`resolve` reads the manifest from a file or the GitHub release over HTTPS, refuses bytes whose
SHA-256 differs from the pin, and with `signed` checks their bundle with cosign in `verify`.

The upstream images the release names are pinned here and in `services.py`, once.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import contracts
from ..observability.stack.start import services

SCHEMA = "narwhal.release-manifest"
SCHEMA_VERSION = 1
FILE_NAME = "narwhal-release-manifest.json"
# The keyless cosign bundle of the manifest, which `cosign verify-blob --bundle` checks.
BUNDLE_NAME = FILE_NAME + ".sigstore.json"
RELEASES = "https://github.com/athrael-soju/Narwhal/releases/download"
# The largest manifest or bundle a deploy reads: a few kilobytes is the expected size.
MAX_BYTES = 1 << 20
# The certificate of the bundle names the release workflow running on main, as its OIDC
# identity, and GitHub Actions as the issuer of that identity.
CERTIFICATE_IDENTITY_REGEXP = (
    r"^https://github\.com/athrael-soju/Narwhal/\.github/workflows/release\.yml@refs/heads/main$"
)
CERTIFICATE_OIDC_ISSUER = "https://token.actions.githubusercontent.com"
# The page that installs cosign and downloads the manifest with its bundle.
SIGNATURE_PAGE = (
    "https://athrael-soju.github.io/Narwhal/deploy/getting-started/SSH/"
    "#verifying-the-release-manifest"
)
# Seconds cosign may take, which includes a refresh of Sigstore's trusted root.
COSIGN_TIMEOUT = 120.0

NARWHAL = "narwhal"
HOST = "narwhal-host"
# The HAProxy image the shipped deploy/ha/haproxy.cfg is checked with, by takeover_check.
HAPROXY_IMAGE = (
    "haproxy:3.4-alpine@sha256:8aa6458a9d22a8364a2d2ee9ce93de0cc4a2789e3cf63f0b44adc972863724d7"
)
# The third-party images of a release, by tag and registry digest.
UPSTREAM: dict[str, str] = {
    "haproxy": HAPROXY_IMAGE,
    "prometheus": services.PROMETHEUS_IMAGE,
    "grafana": services.GRAFANA_IMAGE,
    "grafana-image-renderer": services.RENDERER_IMAGE,
}
# The images the release builds from its commit, then every image a manifest must name.
BUILT = (NARWHAL, HOST)
IMAGES = (*BUILT, *UPSTREAM)
CHARTS = ("narwhal",)

VERSION = re.compile(r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
SHA256 = re.compile(r"[0-9a-f]{64}")
# <repository>[:<tag>]@sha256:<hex>, with no whitespace or control character.
REFERENCE = re.compile(r"[^\s@\x00-\x1f\x7f-\x9f]+@(sha256:[0-9a-f]{64})")
# oci://<registry>/<path>/<chart>:<version>
CHART_REFERENCE = re.compile(r"oci://[^\s@\x00-\x1f\x7f-\x9f]+/([a-z0-9-]+):([^\s@:/]+)")
PLATFORM = re.compile(r"[a-z0-9]+/[a-z0-9_]+(?:/[a-z0-9]+)?")
BACKEND = re.compile(r"[a-z][a-z0-9-]{0,62}")


class ManifestError(ValueError):
    """A release manifest that is malformed, or that differs from the fleet's pin."""


@dataclass(frozen=True)
class Platform:
    manifest: str
    image_id: str


@dataclass(frozen=True)
class Image:
    reference: str
    digest: str
    platforms: Mapping[str, Platform]

    def matches(self, image_id: str, platform: str) -> bool:
        """Return whether `image_id`, a pulled image's `.Id` on `platform`, is this image.

        The `.Id` is the digest under the containerd image store and the platform's config
        digest under the classic one.
        """
        found = self.platforms.get(platform)
        return image_id == self.digest or (found is not None and image_id == found.image_id)

    def document(self) -> dict[str, Any]:
        return {
            "reference": self.reference,
            "digest": self.digest,
            "platforms": {
                name: {"manifest": entry.manifest, "image_id": entry.image_id}
                for name, entry in sorted(self.platforms.items())
            },
        }


@dataclass(frozen=True)
class Chart:
    reference: str
    digest: str


@dataclass(frozen=True)
class Manifest:
    version: str
    images: Mapping[str, Image]
    charts: Mapping[str, Chart] = field(default_factory=dict)
    engines: Mapping[str, Image] = field(default_factory=dict)

    def document(self) -> dict[str, Any]:
        return contracts.versioned(
            contracts.RELEASE_MANIFEST,
            {
                "version": self.version,
                "images": {name: self.images[name].document() for name in IMAGES},
                "engines": {name: image.document() for name, image in sorted(self.engines.items())},
                "charts": {
                    name: {
                        "reference": self.charts[name].reference,
                        "digest": self.charts[name].digest,
                    }
                    for name in CHARTS
                    if name in self.charts
                },
            },
        )

    def encode(self) -> bytes:
        """Return the manifest's bytes as a release writes them: indented JSON and a newline."""
        return (json.dumps(self.document(), indent=2) + "\n").encode()

    def reference(self, name: str) -> str:
        return self.images[name].reference


def tested_engines() -> dict[str, str]:
    """Return the engine image each backend's release qualification ran, by backend name.

    A release pins it under `engines` and `init` writes it into spec.engines.image.
    """
    from ..backends import load, names

    found = {name: load(name).tested_image for name in names()}
    return {name: image for name, image in sorted(found.items()) if image}


def sha256(data: bytes) -> str:
    """Return the pin of a manifest's bytes, as `spec.release.manifestSha256` holds it."""
    return hashlib.sha256(data).hexdigest()


def _fields(
    value: Any, where: str, required: AbstractSet[str], optional: AbstractSet[str] = frozenset()
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ManifestError(f"{where} must be a JSON object")
    missing = sorted(required - set(value))
    unknown = sorted(set(value) - required - optional)
    if missing:
        raise ManifestError(f"{where} has no {', '.join(missing)}")
    if unknown:
        raise ManifestError(f"{where} has unknown field {', '.join(unknown)}")
    return value


def _digest(value: Any, where: str) -> str:
    if not isinstance(value, str) or not DIGEST.fullmatch(value):
        raise ManifestError(f"{where} must be sha256:<64 hex digits>")
    return value


def image(value: Any, where: str) -> Image:
    """One image entry: its pinned reference, its digest and each platform's digests."""
    entry = _fields(value, where, {"reference", "digest", "platforms"})
    reference = entry["reference"]
    pinned = REFERENCE.fullmatch(reference) if isinstance(reference, str) else None
    if pinned is None:
        raise ManifestError(f"{where}.reference must be <repository>@sha256:<64 hex digits>")
    digest = _digest(entry["digest"], f"{where}.digest")
    if pinned[1] != digest:
        raise ManifestError(f"{where}.reference names {pinned[1]}, not its digest {digest}")
    platforms = entry["platforms"]
    if not isinstance(platforms, dict) or not platforms:
        raise ManifestError(f"{where}.platforms must name at least one platform")
    found = {}
    for name, item in platforms.items():
        if not PLATFORM.fullmatch(name):
            raise ManifestError(f"{where}.platforms: {name!r} is not <os>/<arch>[/<variant>]")
        at = f"{where}.platforms.{name}"
        item = _fields(item, at, {"manifest", "image_id"})
        found[name] = Platform(
            _digest(item["manifest"], f"{at}.manifest"), _digest(item["image_id"], f"{at}.image_id")
        )
    return Image(reference, digest, found)


def parse(data: bytes, *, charts: bool = True) -> Manifest:
    """Return the manifest `data` holds.

    Raise `ManifestError` naming the first problem. With `charts` false, a manifest that names
    no chart yet passes, as the release's chart packaging reads it before the charts exist.
    """
    if len(data) > MAX_BYTES:
        raise ManifestError(f"a release manifest is at most {MAX_BYTES} bytes")
    try:
        document = json.loads(data)
    except (UnicodeDecodeError, ValueError) as error:
        raise ManifestError(f"the release manifest is not JSON: {error}") from None
    try:
        contracts.validate_document(document, contracts.RELEASE_MANIFEST)
    except contracts.ContractVersionError as error:
        raise ManifestError(str(error)) from None
    body = _fields(
        document, "the release manifest", {"schema", "schema_version", "version", "images"},
        {"engines", "charts"},
    )  # fmt: skip
    version = body["version"]
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise ManifestError("version must be MAJOR.MINOR.PATCH")
    images = _fields(body["images"], "images", set(IMAGES))
    engines = body.get("engines", {})
    if not isinstance(engines, dict) or not all(BACKEND.fullmatch(str(k)) for k in engines):
        raise ManifestError("engines must map backend names to images")
    found_charts: dict[str, Chart] = {}
    listed = _fields(
        body.get("charts", {}), "charts", set(CHARTS) if charts else set(), set(CHARTS)
    )
    for name, value in listed.items():
        entry = _fields(value, f"charts.{name}", {"reference", "digest"})
        reference = entry["reference"]
        tagged = CHART_REFERENCE.fullmatch(reference) if isinstance(reference, str) else None
        if tagged is None or tagged[1] != name:
            raise ManifestError(f"charts.{name}.reference must be oci://<registry>/{name}:<tag>")
        if tagged[2] != version:
            raise ManifestError(f"charts.{name} is at {tagged[2]}, not the release's {version}")
        found_charts[name] = Chart(reference, _digest(entry["digest"], f"charts.{name}.digest"))
    return Manifest(
        version,
        {name: image(images[name], f"images.{name}") for name in IMAGES},
        found_charts,
        {name: image(value, f"engines.{name}") for name, value in engines.items()},
    )


def release_url(version: str, name: str = FILE_NAME) -> str:
    if not VERSION.fullmatch(version):
        raise ManifestError(f"release {version!r} is not MAJOR.MINOR.PATCH")
    return f"{RELEASES}/v{version}/{name}"


class _HttpsOnly(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to another HTTPS URL, as GitHub sends release assets."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        if not newurl.startswith("https://"):
            raise ManifestError(f"the release manifest redirected to {newurl}, which is not HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(version: str, *, name: str = FILE_NAME, timeout: float = 30.0) -> bytes:
    """Return the asset `name` of release `version`, the manifest by default, over HTTPS."""
    url = release_url(version, name)
    what = "the release manifest" if name == FILE_NAME else "the release manifest's bundle"
    opener = urllib.request.build_opener(_HttpsOnly())
    try:
        with opener.open(url, timeout=timeout) as response:
            data: bytes = response.read(MAX_BYTES + 1)
    except (urllib.error.URLError, OSError) as error:
        raise ManifestError(f"cannot read {what} {url}: {error}") from None
    return data


def fetch_bundle(version: str) -> bytes:
    """Return the cosign bundle of release `version`'s manifest, from its GitHub release."""
    return fetch(version, name=BUNDLE_NAME)


def _download(version: str) -> str:
    return f"gh release download v{version} --repo athrael-soju/Narwhal --pattern '{FILE_NAME}*'"


def verify(data: bytes, bundle: bytes, version: str) -> None:
    """Check with `cosign verify-blob` that the release workflow signed the manifest `data`.

    `bundle` is the manifest's keyless cosign bundle. cosign checks the bytes the caller holds,
    from a private directory. Raise `ManifestError` naming what is missing or what cosign
    refused, and the command or page that fixes it.
    """
    cosign = shutil.which("cosign")
    if cosign is None:
        raise ManifestError(
            "cosign is not on PATH, and it checks the release manifest's signature. Install "
            f"cosign v3 as {SIGNATURE_PAGE} shows"
        )
    if len(bundle) > MAX_BYTES:
        raise ManifestError(f"a release manifest's bundle is at most {MAX_BYTES} bytes")
    with tempfile.TemporaryDirectory(prefix="narwhal-manifest-") as folder:
        blob, signature = Path(folder) / FILE_NAME, Path(folder) / BUNDLE_NAME
        blob.write_bytes(data)
        signature.write_bytes(bundle)
        command = [
            cosign, "verify-blob", str(blob), "--bundle", str(signature),
            "--certificate-identity-regexp", CERTIFICATE_IDENTITY_REGEXP,
            "--certificate-oidc-issuer", CERTIFICATE_OIDC_ISSUER,
        ]  # fmt: skip
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=COSIGN_TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise ManifestError(
                f"cosign verify-blob did not finish in {COSIGN_TIMEOUT:.0f} s. It reads "
                f"Sigstore's trusted root over HTTPS, as {SIGNATURE_PAGE} describes"
            ) from None
        except OSError as error:
            raise ManifestError(f"cannot run {cosign}: {error}") from None
    if result.returncode != 0:
        lines = [line.strip() for line in result.stderr.splitlines() if line.strip()]
        cause = lines[-1][:300] if lines else f"exit status {result.returncode}"
        raise ManifestError(
            f"cosign refused the release manifest's signature: {cause}. Download the manifest "
            f"and its bundle from the release with {_download(version)}, as {SIGNATURE_PAGE} "
            "shows"
        )


def read_bundle(path: Path | None, version: str, fetcher: Callable[[str], bytes]) -> bytes:
    """Return the bundle beside the manifest file `path`, or release `version`'s."""
    if path is None:
        return fetcher(version)
    beside = path.with_name(path.name + ".sigstore.json")
    try:
        return beside.read_bytes()
    except FileNotFoundError:
        raise ManifestError(
            f"{path} has no bundle {beside}, which holds its signature. Download the manifest "
            f"and its bundle into one directory with {_download(version)}"
        ) from None


def pin(fleet: Mapping[str, Any]) -> tuple[str, str] | None:
    """Return the fleet's `spec.release` as (version, manifestSha256), or None when unset."""
    release = (fleet.get("spec") or {}).get("release")
    if not release:
        return None
    return str(release["version"]), str(release["manifestSha256"])


def resolve(
    fleet: Mapping[str, Any],
    *,
    version: str | None = None,
    path: Path | None = None,
    fetcher: Callable[[str], bytes] = fetch,
    signed: bool = False,
    bundle_fetcher: Callable[[str], bytes] = fetch_bundle,
) -> Manifest | None:
    """Return the release manifest a deploy of `fleet` uses, checked against `spec.release`.

    `path` is `--release-manifest`, a file for an air-gapped or pre-release deploy. `version` is
    `--release`. Without either, the function fetches the fleet's pinned version. A fleet with no
    `spec.release` uses no manifest. It refuses one given on the command line, because nothing
    pins it. With `signed`, `verify` checks the pinned bytes with the bundle beside `path`, or
    the release's bundle.
    """
    pinned = pin(fleet)
    if pinned is None:
        if path is None and version is None:
            return None
        data = path.read_bytes() if path is not None else fetcher(str(version))
        found = parse(data)
        raise ManifestError(
            "spec.release is unset, so nothing pins this release manifest; set "
            f"spec.release.version to {found.version} and spec.release.manifestSha256 to "
            f"{sha256(data)} once the manifest verifies"
        )
    wanted, digest = pinned
    if version is not None and version != wanted:
        raise ManifestError(f"--release {version} differs from spec.release.version {wanted}")
    data = path.read_bytes() if path is not None else fetcher(wanted)
    if sha256(data) != digest:
        raise ManifestError(
            f"the release manifest's SHA-256 is {sha256(data)}, not spec.release.manifestSha256 "
            f"{digest}"
        )
    found = parse(data)
    if found.version != wanted:
        raise ManifestError(
            f"the release manifest is for {found.version}, not spec.release.version {wanted}"
        )
    if signed:
        verify(data, read_bundle(path, wanted, bundle_fetcher), wanted)
    return found


def image_defaults(manifest: Manifest | None) -> dict[str, str]:
    """Return the default image of each `spec.images` field.

    The default is the manifest's, else this build's own pin. `host` has no default without a
    manifest, since only a release builds it.
    """
    if manifest is None:
        return {"haproxy": HAPROXY_IMAGE}
    return {"haproxy": manifest.reference("haproxy"), "host": manifest.reference(HOST)}
