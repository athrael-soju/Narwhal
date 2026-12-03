"""Test parsing, pinning and signature checks of a release manifest."""

from __future__ import annotations

import json

import pytest

from narwhal.deployment.spec import release_manifest
from narwhal.deployment.spec.release_manifest import ManifestError

HEX = "f" * 64


@pytest.fixture
def document(release):
    """Release manifest as a JSON document."""
    return json.loads(release.encode())


@pytest.fixture
def cosign(tmp_path, monkeypatch, fp):
    """Fake `cosign` on PATH, answered by the `fp` fixture."""
    folder = tmp_path / "bin"
    folder.mkdir()
    path = folder / "cosign"
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    monkeypatch.setenv("PATH", str(folder))
    return str(path)


def test_parse_reads_the_manifest_a_release_writes(release):
    assert release_manifest.parse(release.encode()) == release


def test_parse_accepts_a_manifest_without_charts_when_charts_are_optional(document):
    del document["charts"]

    found = release_manifest.parse(json.dumps(document).encode(), charts=False)

    assert found.charts == {}


def change(document, dotted, value):
    """Change one dotted key of `document` and encode it."""
    *parents, key = dotted.split(".")
    node = document
    for part in parents:
        node = node[part]
    if value is None:
        del node[key]
    else:
        node[key] = value
    return json.dumps(document).encode()


@pytest.mark.parametrize(
    ("dotted", "value", "cause"),
    [
        ("schema", "other", "schema is 'other'"),
        ("version", "1.2", "version must be MAJOR.MINOR.PATCH"),
        ("mystery", 1, "the release manifest has unknown field mystery"),
        ("images.haproxy", None, "images has no haproxy"),
        ("images.grafana", [], "images.grafana must be a JSON object"),
        ("images.grafana.reference", "grafana:latest", "images.grafana.reference must be"),
        ("images.grafana.digest", f"sha256:{HEX}", "names sha256:.*, not its digest"),
        ("images.grafana.platforms", {}, "must name at least one platform"),
        ("images.grafana.platforms.linux", {}, "'linux' is not <os>/<arch>"),
        ("images.grafana.platforms.linux/amd64.manifest", "sha256:x", r"manifest must be sha256"),
        ("engines", {"Bad Name": {}}, "engines must map backend names to images"),
        ("charts", {}, "charts has no narwhal"),
        ("charts.narwhal.reference", "oci://example.org/other:1.0.0", "must be oci://"),
        ("charts.narwhal.reference", "oci://example.org/narwhal:9.9.9", "is at 9.9.9, not"),
    ],
)
def test_parse_refuses_a_malformed_manifest_naming_the_field(document, dotted, value, cause):
    with pytest.raises(ManifestError, match=cause):
        release_manifest.parse(change(document, dotted, value))


@pytest.mark.parametrize(
    ("data", "cause"),
    [
        (b"x" * (release_manifest.MAX_BYTES + 1), "at most"),
        (b"{not json", "is not JSON"),
        (b"\xff", "is not JSON"),
    ],
)
def test_parse_refuses_data_that_is_no_manifest(data, cause):
    with pytest.raises(ManifestError, match=cause):
        release_manifest.parse(data)


def test_image_matches_its_digest_or_the_image_id_of_its_platform(release):
    found = release.images["narwhal-host"]
    platform = found.platforms["linux/amd64"]

    assert found.matches(found.digest, "linux/arm64")
    assert found.matches(platform.image_id, "linux/amd64")
    assert not found.matches(platform.image_id, "linux/arm64")


def test_resolve_returns_the_manifest_the_fleet_pins(ssh_fleet, manifest_file, release):
    assert release_manifest.resolve(ssh_fleet, path=manifest_file) == release


def test_resolve_fetches_the_pinned_release_without_a_file(ssh_fleet, release):
    asked = []

    def fetcher(version):
        asked.append(version)
        return release.encode()

    assert release_manifest.resolve(ssh_fleet, fetcher=fetcher) == release
    assert asked == [release.version]


def test_resolve_returns_none_for_a_fleet_without_a_pin_or_a_manifest(ssh_fleet, edit):
    assert release_manifest.resolve(edit(ssh_fleet, {"spec.release": None})) is None


def test_resolve_names_the_pin_to_write_for_a_manifest_the_fleet_does_not_pin(
    ssh_fleet, edit, manifest_file, release
):
    digest = release_manifest.sha256(manifest_file.read_bytes())

    with pytest.raises(ManifestError, match=f"spec.release.version to {release.version}.*{digest}"):
        release_manifest.resolve(edit(ssh_fleet, {"spec.release": None}), path=manifest_file)


@pytest.mark.parametrize(
    ("settings", "options", "cause"),
    [
        ({}, {"version": "9.9.9"}, "--release 9.9.9 differs from spec.release.version"),
        ({"spec.release.manifestSha256": HEX}, {}, f"not spec.release.manifestSha256 {HEX}"),
    ],
)
def test_resolve_refuses_a_manifest_that_differs_from_the_pin(
    ssh_fleet, edit, manifest_file, settings, options, cause
):
    with pytest.raises(ManifestError, match=cause):
        release_manifest.resolve(edit(ssh_fleet, settings), path=manifest_file, **options)


def test_resolve_refuses_a_manifest_of_another_release_than_the_pin(
    ssh_fleet, edit, tmp_path, release_of
):
    path = tmp_path / "other.json"
    path.write_bytes(release_of("0.0.1").encode())
    fleet = edit(
        ssh_fleet, {"spec.release.manifestSha256": release_manifest.sha256(path.read_bytes())}
    )

    with pytest.raises(ManifestError, match=r"is for 0\.0\.1, not spec\.release\.version"):
        release_manifest.resolve(fleet, path=path)


def test_resolve_checks_the_signature_with_the_bundle_beside_the_file(
    ssh_fleet, manifest_file, cosign, fp
):
    manifest_file.with_name(release_manifest.BUNDLE_NAME).write_text("{}")
    fp.register([cosign, "verify-blob", fp.any()])

    release_manifest.resolve(ssh_fleet, path=manifest_file, signed=True)

    assert fp.call_count([cosign, "verify-blob", fp.any()]) == 1


def test_resolve_refuses_a_signed_check_without_the_bundle(ssh_fleet, manifest_file):
    with pytest.raises(ManifestError, match=r"has no bundle .*sigstore\.json"):
        release_manifest.resolve(ssh_fleet, path=manifest_file, signed=True)


def test_verify_reports_the_last_line_cosign_writes_when_it_refuses(release, cosign, fp):
    fp.register(
        [cosign, "verify-blob", fp.any()],
        stderr="detail\nnone of the certificates match\n",
        returncode=1,
    )

    with pytest.raises(ManifestError, match=r"cosign refused .*: none of the certificates match"):
        release_manifest.verify(release.encode(), b"{}", release.version)


def test_verify_refuses_without_cosign_on_the_path(release, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))

    with pytest.raises(ManifestError, match="cosign is not on PATH"):
        release_manifest.verify(release.encode(), b"{}", release.version)


def test_verify_refuses_an_oversized_bundle(release, cosign):
    with pytest.raises(ManifestError, match="bundle is at most"):
        release_manifest.verify(b"{}", b"x" * (release_manifest.MAX_BYTES + 1), release.version)


def test_read_bundle_fetches_the_release_bundle_without_a_file():
    assert release_manifest.read_bundle(None, "1.0.0", lambda version: version.encode()) == b"1.0.0"


@pytest.mark.parametrize("version", ["v1.0.0", "1.0", "01.0.0"])
def test_fetch_refuses_a_version_that_is_no_release_before_any_request(version):
    with pytest.raises(ManifestError, match=r"is not MAJOR\.MINOR\.PATCH"):
        release_manifest.fetch(version)


def test_release_url_names_the_asset_of_a_github_release():
    assert release_manifest.release_url("1.2.3") == (
        f"{release_manifest.RELEASES}/v1.2.3/{release_manifest.FILE_NAME}"
    )


def test_image_defaults_take_the_release_images_or_the_pinned_haproxy(release):
    assert release_manifest.image_defaults(None) == {"haproxy": release_manifest.HAPROXY_IMAGE}
    assert release_manifest.image_defaults(release) == {
        "haproxy": release.reference("haproxy"),
        "host": release.reference("narwhal-host"),
    }


def test_tested_engines_names_a_pinned_image_for_each_qualified_backend():
    found = release_manifest.tested_engines()

    assert "vllm" in found
    assert all(release_manifest.REFERENCE.fullmatch(image) for image in found.values())
