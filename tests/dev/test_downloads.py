"""Tests for the downloads of pinned engine builds and model files."""

from __future__ import annotations

import http.client
import platform
import re

import pytest

from narwhal.dev import downloads

from .conftest import engine_archive, sha256


def test_templates_lists_the_direct_templates_by_model_with_the_default_first():
    found = downloads.templates()

    assert list(found) == ["ernie-4.5-0.3b", "qwen3.5-0.8b"]
    assert next(iter(found.values()))["setup_default"] is True


def test_fetch_refuses_a_url_without_https(tmp_path):
    with pytest.raises(ValueError, match="https only"):
        downloads.fetch("http://downloads.invalid/model.gguf", tmp_path / "model.gguf")


def test_direct_model_downloads_the_pinned_file_once(tmp_path, direct_template, get, model_bytes):
    path, fetched = downloads.direct_model(direct_template, tmp_path, get)
    again = downloads.direct_model(direct_template, tmp_path, get)

    assert (path.read_bytes(), fetched, again) == (model_bytes, ["tiny.gguf"], (path, []))
    assert get.urls == ["https://huggingface.co/test/model/resolve/r1/tiny.gguf"]


def test_a_download_that_differs_from_its_pin_is_removed(tmp_path, direct_template):
    def corrupt(url, path):
        path.write_bytes(b"other bytes")

    with pytest.raises(ValueError, match=re.escape("tiny.gguf SHA-256")):
        downloads.direct_model(direct_template, tmp_path, corrupt)

    assert not (tmp_path / "tiny.gguf").exists()


def test_a_broken_connection_fails_the_download_naming_the_file(tmp_path, direct_template):
    def broken(url, path):
        raise http.client.IncompleteRead(b"")

    with pytest.raises(OSError, match=re.escape("download of tiny.gguf failed")):
        downloads.direct_model(direct_template, tmp_path, broken)


def test_direct_engine_unpacks_the_build_and_links_its_libraries_beside_the_binary(
    tmp_path, direct_template, get
):
    build, binary, fetched = downloads.direct_engine(direct_template, None, tmp_path, get)

    assert (build, fetched) == ("none", ["engine.tar.gz"])
    assert binary == tmp_path / "engine-none" / "build" / "bin" / "llama-server"
    library = binary.parent / "libggml.so"
    assert library.resolve() == tmp_path / "engine-none" / "build" / "lib" / "libggml.so"


def test_direct_engine_reuses_an_unpacked_build(tmp_path, direct_template, get):
    first = downloads.direct_engine(direct_template, "none", tmp_path, get)

    assert downloads.direct_engine(direct_template, "none", tmp_path, get) == (*first[:2], [])


def test_auto_selects_the_build_whose_device_the_host_has(tmp_path, direct_template, get):
    device = tmp_path / "device"
    device.write_text("")
    direct_template["engine"]["builds"]["gpu"]["detect"] = [str(device)]

    assert downloads.direct_engine(direct_template, "auto", tmp_path, get)[0] == "gpu"


@pytest.mark.parametrize(
    ("accelerator", "machine", "named"),
    [
        ("tpu", platform.machine(), "pins no tpu engine build; it pins gpu, none"),
        ("none", "other-machine", f"pins no none engine build for {platform.machine()}"),
    ],
    ids=["unknown-build", "other-machine"],
)
def test_direct_engine_refuses_a_build_the_template_does_not_pin(
    tmp_path, direct_template, get, accelerator, machine, named
):
    builds = direct_template["engine"]["builds"]
    builds["none"] = {machine: builds["none"][platform.machine()]}

    with pytest.raises(ValueError, match=named):
        downloads.direct_engine(direct_template, accelerator, tmp_path, get)


@pytest.mark.parametrize(
    ("archive", "named"),
    [
        (engine_archive({"a/llama-server": b"", "b/llama-server": b""}), "holds 2 files"),
        (b"no archive", "cannot be unpacked"),
    ],
    ids=["two-binaries", "corrupt"],
)
def test_direct_engine_refuses_a_build_without_one_server_binary(
    tmp_path, direct_template, archive, named
):
    direct_template["engine"]["builds"]["none"][platform.machine()][0]["sha256"] = sha256(archive)

    with pytest.raises(ValueError, match=named):
        downloads.direct_engine(
            direct_template, "none", tmp_path, lambda url, path: path.write_bytes(archive)
        )


def test_pinned_tree_takes_the_hugging_face_cache_when_it_holds_every_file(tmp_path, get):
    cached = downloads.hub_snapshot("org/model", "r1")
    cached.mkdir(parents=True)
    (cached / "config.json").write_bytes(b"{}")

    found = downloads.pinned_tree("org/model", "r1", {"config.json": sha256(b"{}")}, tmp_path, get)

    assert found == (cached, [])
    assert get.urls == []


def test_the_installed_templates_pin_a_metal_build_for_apple_silicon():
    for document in downloads.templates().values():
        metal = document["engine"]["builds"]["metal"]

        assert metal["detect"] == ["/System/Library/Frameworks/Metal.framework"]
        assert [archive["name"] for archive in metal["arm64"]] == [
            "llama-b12365-bin-macos-arm64.tar.gz"
        ]


@pytest.mark.parametrize("host", ["linux", "darwin"])
def test_direct_engine_runs_on_linux_and_macos(monkeypatch, tmp_path, direct_template, get, host):
    monkeypatch.setattr(downloads.sys, "platform", host)

    assert downloads.direct_engine(direct_template, "none", tmp_path, get)[0] == "none"


def test_direct_engine_refuses_another_platform(monkeypatch, tmp_path, direct_template, get):
    monkeypatch.setattr(downloads.sys, "platform", "freebsd14")

    with pytest.raises(ValueError, match="runs on Linux, macOS"):
        downloads.direct_engine(direct_template, "none", tmp_path, get)


def test_direct_engine_links_macos_libraries_beside_the_binary(tmp_path, direct_template, get):
    archive = engine_archive(
        {"build/bin/llama-server": b"#!/bin/sh\n", "build/lib/libggml.dylib": b""}
    )
    direct_template["engine"]["builds"]["none"][platform.machine()][0]["sha256"] = sha256(archive)

    def fetch(url, path):
        path.write_bytes(archive)

    binary = downloads.direct_engine(direct_template, "none", tmp_path, fetch)[1]

    library = binary.parent / "libggml.dylib"
    assert library.resolve() == tmp_path / "engine-none" / "build" / "lib" / "libggml.dylib"
