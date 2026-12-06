"""Tests for private file writes and file digests."""

from __future__ import annotations

import hashlib
import os
import stat

import pytest

from narwhal.files import digest, regular_file_digest, replace_private, write_once, write_private


def mode(path):
    """Permission bits of a file."""
    return stat.S_IMODE(path.stat().st_mode)


@pytest.mark.parametrize("data", [b"\x00bytes", "text"], ids=["bytes", "text"])
def test_write_private_creates_a_file_only_its_owner_can_read(tmp_path, data):
    path = tmp_path / "secret"

    write_private(path, data)

    assert path.read_bytes() == (data.encode() if isinstance(data, str) else data)
    assert mode(path) == 0o600


@pytest.mark.parametrize("link", [False, True], ids=["file", "symbolic-link"])
def test_write_private_refuses_an_existing_file_or_link_and_leaves_its_target(tmp_path, link):
    target = tmp_path / "target"
    target.write_text("old")
    path = tmp_path / "link" if link else target
    if link:
        path.symlink_to(target)

    with pytest.raises(FileExistsError):
        write_private(path, "new")
    assert target.read_text() == "old"


def test_a_failed_private_write_leaves_no_file(tmp_path):
    path = tmp_path / "secret"

    with pytest.raises(UnicodeEncodeError):
        write_private(path, "\ud800")
    assert not path.exists()


def test_write_once_accepts_a_file_that_already_holds_the_data(tmp_path):
    path = tmp_path / "record"
    write_once(path, "same", "differs")

    write_once(path, b"same", "differs")

    assert path.read_text() == "same"


def test_write_once_refuses_a_file_with_other_contents(tmp_path):
    path = tmp_path / "record"
    write_once(path, "first", "differs")

    with pytest.raises(ValueError, match="record differs"):
        write_once(path, "second", "record differs")


def test_replace_private_syncs_the_file_and_then_its_directory(tmp_path, monkeypatch):
    synced = []
    monkeypatch.setattr(os, "fsync", lambda descriptor: synced.append(os.fstat(descriptor)))
    path = tmp_path / "state.json"

    replace_private(path, "new")

    [written, directory] = synced
    assert (written.st_ino, written.st_size) == (path.stat().st_ino, 3)
    assert directory.st_ino == tmp_path.stat().st_ino


def test_replace_private_replaces_a_file_and_a_link_and_leaves_no_temporary_file(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("old")
    path.chmod(0o644)
    target = tmp_path / "target"
    target.write_text("untouched")
    link = tmp_path / "link"
    link.symlink_to(target)

    replace_private(path, "new")
    replace_private(link, b"replaced")

    assert (path.read_text(), mode(path)) == ("new", 0o600)
    assert not link.is_symlink()
    assert link.read_text() == "replaced"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["link", "state.json", "target"]


def test_both_digests_are_the_sha256_of_a_regular_file(tmp_path):
    path = tmp_path / "blob"
    path.write_bytes(b"narwhal")
    expected = hashlib.sha256(b"narwhal").hexdigest()

    assert digest(path) == regular_file_digest(path) == expected


@pytest.mark.parametrize(
    ("kind", "error"), [("link", OSError), ("fifo", ValueError)], ids=["symbolic-link", "fifo"]
)
def test_regular_file_digest_refuses_a_file_that_is_not_regular(tmp_path, kind, error):
    path = tmp_path / kind
    if kind == "link":
        path.symlink_to(tmp_path)
    else:
        os.mkfifo(path)

    with pytest.raises(error, match=str(path)):
        regular_file_digest(path)
