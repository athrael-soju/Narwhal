"""Tests for the installation of the pinned chart tools."""

from __future__ import annotations

import hashlib
import io
import os
import tarfile

import pytest

from tools.maintenance import chart_tools

BINARY = b"#!/bin/sh\necho pinned\n"
URL = "https://example.com/{version}/{arch}"


def archive(member: str, content: bytes, kind: bytes = tarfile.REGTYPE) -> bytes:
    """Gzipped tar archive with one member."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as stream:
        info = tarfile.TarInfo(member)
        info.type = kind
        info.size = len(content) if kind == tarfile.REGTYPE else 0
        stream.addfile(info, io.BytesIO(content))
    return data.getvalue()


def pins(name: str, data: bytes, member: str | None = None) -> dict[str, dict]:
    """Pin table of one tool, with an archive digest when the download is an archive."""
    tool = {
        "version": "v1",
        "url": URL + f"/{name}",
        "member": member,
        "binary_sha256": {"amd64": hashlib.sha256(BINARY).hexdigest()},
    }
    if member is not None:
        tool["sha256"] = {"amd64": hashlib.sha256(data).hexdigest()}
    return {name: tool}


@pytest.fixture
def pinned(monkeypatch, web):
    """Fake web that serves the pinned helm, kind and cosign downloads to an amd64 machine."""
    monkeypatch.setattr(chart_tools.platform, "machine", lambda: "x86_64")
    packed = archive("linux-amd64/helm", BINARY)
    monkeypatch.setattr(chart_tools, "TOOLS", pins("helm", packed, "linux-{arch}/helm"))
    monkeypatch.setattr(chart_tools, "E2E_TOOLS", pins("kind", BINARY))
    monkeypatch.setattr(chart_tools, "RELEASE_TOOLS", pins("cosign", BINARY))
    for name, data in (("helm", packed), ("kind", BINARY), ("cosign", BINARY)):
        web.serve(f"https://example.com/v1/amd64/{name}", data)
    return web


@pytest.mark.parametrize(
    ("options", "names"),
    [([], {"helm"}), (["--e2e"], {"helm", "kind"}), (["--release"], {"helm", "cosign"})],
    ids=["chart", "e2e", "release"],
)
def test_main_installs_each_pinned_tool_as_an_executable(
    pinned, argv, tmp_path, capsys, options, names
):
    argv(str(tmp_path / "bin"), *options)

    chart_tools.main()

    assert {path.name for path in (tmp_path / "bin").iterdir()} == names
    for name in names:
        assert (tmp_path / "bin" / name).read_bytes() == BINARY
        assert os.access(tmp_path / "bin" / name, os.X_OK)
    assert "installed helm v1" in capsys.readouterr().out


def test_install_keeps_a_binary_that_matches_its_pin(pinned, tmp_path):
    (tmp_path / "helm").write_bytes(BINARY)

    chart_tools.install(tmp_path)

    assert pinned.requested == []


@pytest.mark.parametrize("existing", ["stale", "symlink"])
def test_install_replaces_a_stale_binary_or_symlink(pinned, tmp_path, existing):
    if existing == "stale":
        (tmp_path / "helm").write_bytes(b"old")
    else:
        (tmp_path / "real").write_bytes(BINARY)
        (tmp_path / "helm").symlink_to(tmp_path / "real")

    chart_tools.install(tmp_path)

    assert not (tmp_path / "helm").is_symlink()
    assert (tmp_path / "helm").read_bytes() == BINARY


@pytest.mark.parametrize(
    ("name", "served", "match"),
    [
        ("helm", b"tampered", "has SHA-256"),
        ("helm", archive("linux-amd64/helm", b"", tarfile.DIRTYPE), "holds no linux-amd64/helm"),
        ("helm", archive("linux-amd64/helm", b"changed"), "differs from the pinned binary"),
        ("kind", b"changed", "differs from the pinned binary"),
    ],
    ids=["archive-digest", "directory-member", "archived-binary", "raw-binary"],
)
def test_install_refuses_a_download_that_differs_from_its_pin(
    pinned, monkeypatch, tmp_path, name, served, match
):
    pinned.serve(f"https://example.com/v1/amd64/{name}", served)
    if name == "helm" and match != "has SHA-256":
        monkeypatch.setattr(chart_tools, "TOOLS", pins("helm", served, "linux-{arch}/helm"))

    with pytest.raises(SystemExit, match=match):
        chart_tools.install(tmp_path, e2e=True)

    assert not (tmp_path / name).exists()


def test_install_refuses_a_machine_without_pins(pinned, monkeypatch, tmp_path):
    monkeypatch.setattr(chart_tools.platform, "machine", lambda: "riscv64")

    with pytest.raises(SystemExit, match="riscv64"):
        chart_tools.install(tmp_path)


def test_install_refuses_a_platform_other_than_linux(monkeypatch, tmp_path):
    monkeypatch.setattr(chart_tools.sys, "platform", "darwin")

    with pytest.raises(SystemExit, match="Linux binaries"):
        chart_tools.install(tmp_path)
