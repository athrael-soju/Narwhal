"""Release manifest that pins the images and charts of a Narwhal release."""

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

from ... import contracts
from ...observability.stack.start import services

SCHEMA = "narwhal.release-manifest"
SCHEMA_VERSION = 1
FILE_NAME = "narwhal-release-manifest.json"
BUNDLE_NAME = FILE_NAME + ".sigstore.json"
RELEASES = "https://github.com/narwhal-inference/Narwhal/releases/download"
MAX_BYTES = 1 << 20
# Releases up to the repository's move to narwhal-inference were signed under athrael-soju.
CERTIFICATE_IDENTITY_REGEXP = (
    r"^https://github\.com/(?:athrael-soju|narwhal-inference)/Narwhal/"
    r"\.github/workflows/release\.yml@refs/heads/main$"
)
CERTIFICATE_OIDC_ISSUER = "https://token.actions.githubusercontent.com"
RELEASE_PAGE = "https://docs.narwhal-inference.com/deploy/release/"
PREREQUISITES = RELEASE_PAGE + "#prerequisites"
SIGNATURE_PAGE = RELEASE_PAGE + "#verify-the-manifest"
DOWNLOAD_PAGE = RELEASE_PAGE + "#download-the-manifest-and-its-bundle"
COSIGN_TIMEOUT = 120.0

NARWHAL = "narwhal"
HOST = "narwhal-host"
HAPROXY_IMAGE = (
    "haproxy:3.4-alpine@sha256:6e95fb84d945cac83ce618e2223dee6ce2fca126f87c20e5186cd131c773d642"
)
UPSTREAM: dict[str, str] = {
    "haproxy": HAPROXY_IMAGE,
    "prometheus": services.PROMETHEUS_IMAGE,
    "grafana": services.GRAFANA_IMAGE,
    "grafana-image-renderer": services.RENDERER_IMAGE,
}
BUILT = (NARWHAL, HOST)
IMAGES = (*BUILT, *UPSTREAM)
CHARTS = ("narwhal",)

VERSION = re.compile(r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
SHA256 = re.compile(r"[0-9a-f]{64}")
REFERENCE = re.compile(r"[^\s@\x00-\x1f\x7f-\x9f]+@(sha256:[0-9a-f]{64})")
CHART_REFERENCE = re.compile(r"oci://[^\s@\x00-\x1f\x7f-\x9f]+/([a-z0-9-]+):([^\s@:/]+)")
PLATFORM = re.compile(r"[a-z0-9]+/[a-z0-9_]+(?:/[a-z0-9]+)?")
BACKEND = re.compile(r"[a-z][a-z0-9-]{0,62}")


class ManifestError(ValueError):
    """Release manifest that is unreadable, invalid or unverified."""

    pass


@dataclass(frozen=True)
class Platform:
    """Manifest digest and image ID of an image on one platform."""

    manifest: str
    image_id: str


@dataclass(frozen=True)
class Image:
    """Pinned image with its digest and its platforms."""

    reference: str
    digest: str
    platforms: Mapping[str, Platform]

    def matches(self, image_id: str, platform: str) -> bool:
        """Whether an image ID on a platform is one recorded for the image."""
        found = self.platforms.get(platform)
        return image_id == self.digest or (found is not None and image_id == found.image_id)

    def document(self) -> dict[str, Any]:
        """Manifest entry of the image."""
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
    """Pinned chart reference with its digest."""

    reference: str
    digest: str


@dataclass(frozen=True)
class Manifest:
    """Images, engine images and charts pinned by one release."""

    version: str
    images: Mapping[str, Image]
    charts: Mapping[str, Chart] = field(default_factory=dict)
    engines: Mapping[str, Image] = field(default_factory=dict)

    def document(self) -> dict[str, Any]:
        """Versioned manifest document."""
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
        """Content of the manifest file."""
        return (json.dumps(self.document(), indent=2) + "\n").encode()

    def reference(self, name: str) -> str:
        """Pinned reference of a named image."""
        return self.images[name].reference


def tested_engines() -> dict[str, str]:
    """Tested engine image of each backend that names one."""
    from ...backends import load, names

    found = {name: load(name).tested_image for name in names()}
    return {name: image for name, image in sorted(found.items()) if image}


def sha256(data: bytes) -> str:
    """SHA-256 hex digest of bytes."""
    return hashlib.sha256(data).hexdigest()


def _fields(
    value: Any, where: str, required: AbstractSet[str], optional: AbstractSet[str] = frozenset()
) -> dict[str, Any]:
    """JSON object checked for its required and known fields."""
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
    """Image parsed from a manifest entry."""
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
    """Manifest parsed and validated from the content of a manifest file."""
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
    """URL of a file on the GitHub release of a version."""
    if not VERSION.fullmatch(version):
        raise ManifestError(f"release {version!r} is not MAJOR.MINOR.PATCH")
    return f"{RELEASES}/v{version}/{name}"


class _HttpsOnly(urllib.request.HTTPRedirectHandler):
    """Redirect handler that refuses a redirect away from HTTPS."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        """Follow a redirect to an HTTPS URL and refuse any other."""
        if not newurl.startswith("https://"):
            raise ManifestError(f"the release manifest redirected to {newurl}, which is not HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(version: str, *, name: str = FILE_NAME, timeout: float = 30.0) -> bytes:
    """Release manifest of a version, downloaded from its GitHub release."""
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
    """Signature bundle of a release manifest, downloaded from its GitHub release."""
    return fetch(version, name=BUNDLE_NAME)


def _download(version: str) -> str:
    """Command that downloads the manifest and its bundle from a release."""
    return (
        f"gh release download v{version} --repo narwhal-inference/Narwhal --pattern '{FILE_NAME}*'"
    )


def verify(data: bytes, bundle: bytes, version: str) -> None:
    """Check the signature of a release manifest with cosign."""
    cosign = shutil.which("cosign")
    if cosign is None:
        raise ManifestError(
            "cosign is not on PATH, and it checks the release manifest's signature. Install "
            f"cosign v3; see {PREREQUISITES}"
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
            f"and its bundle from the release with {_download(version)}, as {DOWNLOAD_PAGE} "
            "shows"
        )


def read_bundle(path: Path | None, version: str, fetcher: Callable[[str], bytes]) -> bytes:
    """Signature bundle of a manifest, read beside its file or fetched."""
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
    """Release version and manifest digest pinned by a fleet, when it pins a release."""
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
    """Release manifest pinned by a fleet, checked against its digest, version and signature."""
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
    """Default images of a fleet, taken from the release manifest when one is given."""
    if manifest is None:
        return {"haproxy": HAPROXY_IMAGE}
    return {"haproxy": manifest.reference("haproxy"), "host": manifest.reference(HOST)}
