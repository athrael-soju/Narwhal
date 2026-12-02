import hashlib
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from narwhal import files


class Unwritable:
    """A stream whose write fails, as a full disk would."""

    def __init__(self, descriptor: int, mode: str) -> None:
        os.close(descriptor)

    def __enter__(self) -> "Unwritable":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def write(self, data: bytes) -> int:
        raise OSError(28, "No space left on device")


class PrivateFileTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def mode(self, path: Path) -> int:
        return stat.S_IMODE(path.lstat().st_mode)

    def test_a_private_file_is_owner_only_whatever_the_umask(self) -> None:
        previous = os.umask(0)
        try:
            files.write_private(self.root / "text", "text")
            files.write_private(self.root / "bytes", b"bytes")
        finally:
            os.umask(previous)
        self.assertEqual((self.root / "text").read_text(), "text")
        self.assertEqual((self.root / "bytes").read_bytes(), b"bytes")
        self.assertEqual(self.mode(self.root / "text"), 0o600)

    def test_an_existing_file_or_link_is_refused_and_left_alone(self) -> None:
        target = self.root / "target"
        target.write_text("kept")
        link = self.root / "link"
        link.symlink_to(target)
        for path in (target, link):
            with self.subTest(path=path.name), self.assertRaises(FileExistsError):
                files.write_private(path, "new")
        self.assertEqual(target.read_text(), "kept")

    def test_a_failed_write_removes_the_file_it_created(self) -> None:
        path = self.root / "partial"
        with patch.object(files.os, "fdopen", Unwritable), self.assertRaises(OSError):
            files.write_private(path, "data")
        self.assertFalse(path.exists())

    def test_a_write_once_file_accepts_the_same_contents_only(self) -> None:
        path = self.root / "once"
        files.write_once(path, "same", "differs")
        files.write_once(path, "same", "differs")
        with self.assertRaisesRegex(ValueError, "^differs$"):
            files.write_once(path, "other", "differs")

    def test_a_replacement_replaces_a_link_without_writing_through_it(self) -> None:
        target = self.root / "target"
        target.write_text("kept")
        path = self.root / "record"
        path.symlink_to(target)
        files.replace_private(path, "new")
        self.assertFalse(path.is_symlink())
        self.assertEqual(path.read_text(), "new")
        self.assertEqual(self.mode(path), 0o600)
        self.assertEqual(target.read_text(), "kept")
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["record", "target"])

    def test_a_failed_replacement_keeps_the_old_file_and_no_pending_file(self) -> None:
        path = self.root / "record"
        path.write_text("old")
        with patch.object(files.os, "fdopen", Unwritable), self.assertRaises(OSError):
            files.replace_private(path, "new")
        self.assertEqual(path.read_text(), "old")
        self.assertEqual([p.name for p in self.root.iterdir()], ["record"])


class DigestTests(unittest.TestCase):
    def test_a_digest_is_the_sha256_of_the_contents(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "file"
            path.write_bytes(b"contents")
            expected = hashlib.sha256(b"contents").hexdigest()
            self.assertEqual(files.digest(path), expected)
            self.assertEqual(files.regular_file_digest(path), expected)

    def test_a_regular_file_digest_refuses_a_link_and_a_fifo(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "file").write_bytes(b"contents")
            (root / "link").symlink_to(root / "file")
            os.mkfifo(root / "fifo")
            with self.assertRaises(OSError):
                files.regular_file_digest(root / "link")
            with self.assertRaisesRegex(ValueError, "not a regular file"):
                files.regular_file_digest(root / "fifo")
