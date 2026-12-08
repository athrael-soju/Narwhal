"""Tests for staging a checkpoint tree on a host."""

from __future__ import annotations

import io
import json
import os
import sys
import tarfile
from pathlib import Path

import pytest

from narwhal.deployment import model_fetch, model_host
from narwhal.deployment.launch_engine import checkpoint

from .conftest import FILES


def tar_of(files: dict[str, bytes], link: str | None = None) -> io.BytesIO:
    """Tar stream of files, with an optional symbolic link."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        if link:
            info = tarfile.TarInfo(link)
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            tar.addfile(info)
    stream.seek(0)
    return stream


@pytest.mark.parametrize(
    "name", ["", "/abs", "a/../b", "./a", "a//b", "a\\b", "a\nb", ".."], ids=repr
)
def test_safe_name_refuses_a_path_that_could_leave_the_tree(name):
    with pytest.raises(ValueError, match="unsafe path"):
        model_host.safe_name(name)


def test_stage_copies_a_source_tree_and_marks_it_staged(make_tree, tree_digest, tmp_path):
    target = tmp_path / "models" / "m"

    result = model_host.stage(checkpoint, target, tree_digest(), source=make_tree())

    assert result["action"] == "staged"
    assert (target / "weights/model.bin").read_bytes() == FILES["weights/model.bin"]
    assert (target / model_host.MARKER).is_file()
    assert sorted(p.name for p in target.parent.iterdir()) == [".m.narwhal-lock", "m"]


def test_stage_keeps_a_target_that_already_holds_the_tree(make_tree, tree_digest, tmp_path):
    target, expected = tmp_path / "m", tree_digest()
    staged = model_host.stage(checkpoint, target, expected, source=make_tree())

    kept = model_host.stage(checkpoint, target, expected, source=tmp_path / "absent")

    assert kept == {**staged, "action": "kept"}


def test_stage_replaces_a_target_holding_another_tree(make_tree, tree_digest, tmp_path):
    target = make_tree("m", {"config.json": b"{}", "stale.bin": b"old"})

    model_host.stage(checkpoint, target, tree_digest(), source=make_tree())

    assert not (target / "stale.bin").exists()
    assert (target / "config.json").read_bytes() == FILES["config.json"]


def test_stage_refuses_a_tree_whose_digest_differs_and_leaves_nothing(make_tree, tmp_path):
    target = tmp_path / "models" / "m"

    with pytest.raises(ValueError, match="NARWHAL_MODEL_TREE_SHA256"):
        model_host.stage(checkpoint, target, "0" * 64, source=make_tree())

    assert [p.name for p in target.parent.iterdir()] == [".m.narwhal-lock"]


def test_stage_receives_a_tar_stream(tree_digest, tmp_path):
    target = tmp_path / "m"

    model_host.stage(checkpoint, target, tree_digest(), stream=tar_of(FILES))

    assert checkpoint.inspect_checkpoint(target)["model_tree_sha256"] == tree_digest()


def test_stage_receives_the_stream_that_send_tree_writes(make_tree, tree_digest, tmp_path):
    root = make_tree()
    manifest = checkpoint.inspect_checkpoint(root)
    stream = io.BytesIO()
    model_fetch.send_tree(root, manifest, stream)
    stream.seek(0)

    result = model_host.stage(checkpoint, tmp_path / "m", tree_digest(), stream=stream)

    assert result["tree_sha256"] == manifest["model_tree_sha256"]


@pytest.mark.parametrize(
    ("stream", "cause"),
    [
        pytest.param(lambda: tar_of(FILES, link="weights/link"), "not a regular file", id="link"),
        pytest.param(lambda: tar_of({"../escape": b"x"}), "unsafe path", id="climbing-name"),
        pytest.param(lambda: io.BytesIO(tar_of(FILES).read()[:1500]), None, id="truncated"),
    ],
)
def test_stage_refuses_a_stream_with_an_unsafe_or_partial_entry(tmp_path, stream, cause):
    with pytest.raises((ValueError, tarfile.TarError), match=cause):
        model_host.stage(checkpoint, tmp_path / "m", "0" * 64, stream=stream())

    assert not (tmp_path / "m").exists()


def test_stage_refuses_a_source_holding_a_symbolic_link(make_tree, tmp_path):
    source = make_tree()
    (source / "link").symlink_to(source / "config.json")

    with pytest.raises(ValueError, match="link"):
        model_host.stage(checkpoint, tmp_path / "m", "0" * 64, source=source)


@pytest.mark.parametrize(
    ("make_target", "cause"),
    [
        pytest.param(lambda tmp: tmp.relative_to(tmp.anchor), "absolute", id="relative"),
        pytest.param(lambda tmp: (tmp / "f").touch() or tmp / "f", "not a directory", id="file"),
        pytest.param(
            lambda tmp: (tmp / "l").symlink_to(tmp) or tmp / "l", "symbolic link", id="link"
        ),
    ],
)
def test_stage_refuses_a_model_directory_it_cannot_own(tmp_path, make_target, cause):
    with pytest.raises(ValueError, match=cause):
        model_host.stage(checkpoint, make_target(tmp_path), "0" * 64, stream=io.BytesIO())


def test_stage_needs_a_stream_or_a_source(tmp_path):
    with pytest.raises(ValueError, match="tar stream or a source"):
        model_host.stage(checkpoint, tmp_path / "m", "0" * 64)


def test_stage_clears_what_an_interrupted_stage_left(make_tree, tree_digest, tmp_path):
    leftover = tmp_path / f".m.narwhal-{'a' * 32}"
    leftover.mkdir()

    model_host.stage(checkpoint, tmp_path / "m", tree_digest(), source=make_tree())

    assert not leftover.exists()


def test_status_fingerprints_a_tree_and_gives_none_without_one(make_tree, tmp_path):
    root = make_tree()

    assert model_host.status(checkpoint, root) == checkpoint.checkpoint_status(root)
    assert model_host.status(checkpoint, tmp_path / "empty") is None


def test_promote_makes_a_mount_hold_exactly_the_fetched_tree(make_tree, tree_digest, tmp_path):
    tree = make_tree()
    manifest = checkpoint.inspect_checkpoint(tree)
    root = make_tree("mount", {"config.json": b"{}", "weights": b"file", "old/x.bin": b"x"})

    model_host.promote(checkpoint, tree, manifest, root)
    status = model_host.mark(checkpoint, root, manifest["model_tree_sha256"])

    found = checkpoint.inspect_checkpoint(root)
    assert found["model_tree_sha256"] == manifest["model_tree_sha256"]
    assert not (root / "old").exists()
    assert model_host.staged(checkpoint, root, tree_digest()) == status


def test_promote_keeps_a_directory_that_it_cannot_list(make_tree, tmp_path, monkeypatch):
    tree = make_tree()
    root = tmp_path / "mount"
    lost = root / "lost+found"
    lost.mkdir(parents=True)
    listed = Path.iterdir

    def iterdir(path):
        if path == lost:
            raise PermissionError(13, "Permission denied", str(path))
        return listed(path)

    monkeypatch.setattr(Path, "iterdir", iterdir)

    model_host.promote(checkpoint, tree, checkpoint.inspect_checkpoint(tree), root)

    assert lost.is_dir()
    assert (root / "config.json").is_file()


@pytest.mark.parametrize(
    ("owner", "before", "after"), [(0, 0o660, 0o664), (0, 0o600, 0o644), (1, 0o600, 0o600)]
)
def test_share_adds_read_permission_to_the_files_of_its_user(
    make_tree, monkeypatch, owner, before, after
):
    root = make_tree()
    user = os.geteuid() + owner
    monkeypatch.setattr(model_host.os, "geteuid", lambda: user)
    (root / "config.json").chmod(before)

    model_host.share(root)

    assert (root / "config.json").stat().st_mode & 0o777 == after


def test_staged_rehashes_a_tree_without_a_marker_and_refuses_another_digest(make_tree):
    root = make_tree()
    expected = checkpoint.inspect_checkpoint(root)["model_tree_sha256"]

    assert model_host.staged(checkpoint, root, "0" * 64) is None
    assert model_host.staged(checkpoint, root, expected) == checkpoint.checkpoint_status(root)


def run_main(monkeypatch, capsys, request: bytes, payload: bytes = b"") -> tuple[int, str, str]:
    """Run the host script on a request and return its status and output."""
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(request + payload)))
    status = model_host.main()
    out, err = capsys.readouterr()
    return status, out, err


def test_main_receives_a_tree_after_its_request_line(monkeypatch, capsys, tree_digest, tmp_path):
    request = model_fetch.request("receive", str(tmp_path / "m"), tree_digest())

    status, out, _ = run_main(monkeypatch, capsys, request, tar_of(FILES).read())

    assert status == 0
    assert json.loads(out)["action"] == "staged"


@pytest.mark.parametrize("action", ["status", "check", "copy"])
def test_main_answers_each_action_for_a_staged_tree(
    monkeypatch, capsys, make_tree, tree_digest, tmp_path, action
):
    target = tmp_path / "m"
    model_host.stage(checkpoint, target, tree_digest(), source=make_tree())
    request = model_fetch.request(action, str(target), tree_digest(), source=str(make_tree("s")))

    status, out, _ = run_main(monkeypatch, capsys, request)

    assert status == 0
    assert json.loads(out)["status_sha256"] == checkpoint.checkpoint_status(target)


def test_main_fails_with_a_host_cause_for_an_unknown_action(monkeypatch, capsys, tmp_path):
    request = model_fetch.request("explode", str(tmp_path), "0" * 64)

    status, out, err = run_main(monkeypatch, capsys, request)

    assert (status, out) == (1, "")
    assert err.startswith(model_host.FAILURE)
    assert "explode" in err
