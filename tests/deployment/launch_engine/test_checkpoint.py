"""Tests for the checkpoint manifest and its handling of links."""

from __future__ import annotations

import io
import json
import os

import pytest

from narwhal.deployment.launch_engine.checkpoint import (
    FAILURE,
    checkpoint_status,
    inspect_checkpoint,
    json_digest,
    main,
)


def test_inspect_checkpoint_lists_each_served_file_with_its_size_and_sha256(model_dir):
    (model_dir / "README.md").write_text("notes")
    (model_dir / ".cache/huggingface").mkdir(parents=True)
    (model_dir / ".cache/huggingface/lock").write_text("x")
    (model_dir / "sub").mkdir()
    (model_dir / "sub/extra.bin").write_bytes(b"12345")

    manifest = inspect_checkpoint(model_dir)

    paths = [row["path"] for row in manifest["files"]]
    assert paths == ["config.json", "sub/extra.bin", "tokenizer_config.json", "weights.safetensors"]
    assert manifest["file_count"] == 4
    assert manifest["bytes_verified"] == sum(row["size"] for row in manifest["files"])
    assert manifest["model_tree_sha256"] == json_digest(manifest["files"])


def test_the_tree_digest_follows_content_and_the_status_follows_rewrites(model_dir):
    before = inspect_checkpoint(model_dir)
    status = checkpoint_status(model_dir)
    os.utime(model_dir / "weights.safetensors", ns=(0, 0))

    after = inspect_checkpoint(model_dir)

    assert after["model_tree_sha256"] == before["model_tree_sha256"]
    assert status == before["status_sha256"] != checkpoint_status(model_dir)


@pytest.mark.parametrize(
    ("target", "cause"),
    [
        ("outside", "resolves outside"),
        ("absolute", "absolute path"),
        ("climbing", "as a mount sees it"),
    ],
)
def test_a_contained_checkpoint_refuses_a_link_a_mount_cannot_serve(model_dir, target, cause):
    (model_dir.parent / "outside.bin").write_bytes(b"x")
    link = {
        "outside": "../outside.bin",
        "absolute": str(model_dir / "weights.safetensors"),
        "climbing": f"../{model_dir.name}/weights.safetensors",
    }[target]
    (model_dir / "link.bin").symlink_to(link)

    with pytest.raises(ValueError, match=cause):
        inspect_checkpoint(model_dir)


def test_an_uncontained_checkpoint_follows_links_out_of_the_directory(model_dir):
    (model_dir.parent / "blob").write_bytes(b"x")
    (model_dir / "link.bin").symlink_to(model_dir.parent / "blob")

    manifest = inspect_checkpoint(model_dir, contained=False)

    assert "link.bin" in [row["path"] for row in manifest["files"]]


def test_a_relative_link_inside_the_directory_is_served(model_dir):
    (model_dir / "alias.bin").symlink_to("weights.safetensors")

    assert inspect_checkpoint(model_dir)["file_count"] == 4


@pytest.mark.parametrize(
    ("layout", "cause"),
    [("no-config", "config.json"), ("fifo", "not a regular file")],
)
def test_inspect_checkpoint_refuses_a_directory_it_cannot_hash(model_dir, layout, cause):
    if layout == "no-config":
        (model_dir / "config.json").unlink()
    else:
        os.mkfifo(model_dir / "pipe")

    with pytest.raises(ValueError, match=cause):
        inspect_checkpoint(model_dir)


def test_main_prints_the_manifest_without_host_file_status(model_dir, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"model_dir": str(model_dir)})))

    status = main()

    result = json.loads(capsys.readouterr().out)
    assert status == 0
    assert result["model_tree_sha256"] == inspect_checkpoint(model_dir)["model_tree_sha256"]
    assert "status_sha256" not in result


def test_main_follows_links_on_request(model_dir, monkeypatch, capsys):
    (model_dir / "link.bin").symlink_to(model_dir / "weights.safetensors")
    request = {"model_dir": str(model_dir), "follow_links": True}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(request)))

    assert main() == 0
    assert json.loads(capsys.readouterr().out)["file_count"] == 4


@pytest.mark.parametrize("request_text", ["{}", '{"model_dir": "/nonexistent-model"}', "[]"])
def test_main_reports_a_failed_inspection_on_stderr_with_status_1(
    monkeypatch, capsys, request_text
):
    monkeypatch.setattr("sys.stdin", io.StringIO(request_text))

    status = main()

    out, err = capsys.readouterr()
    assert (status, out) == (1, "")
    assert err.startswith(FAILURE)
