"""Private file writes and SHA-256 file digests."""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import secrets
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO

FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW


def _encoded(data: bytes | str) -> bytes:
    return data.encode() if isinstance(data, str) else data


def write_private(path: Path, data: bytes | str) -> None:
    """Create a file that only its owner can read, and fail when the path exists."""
    descriptor = os.open(path, FLAGS, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(_encoded(data))
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def write_once(path: Path, data: bytes | str, mismatch: str) -> None:
    """Create a private file, or accept an existing file with the same content."""
    try:
        write_private(path, data)
    except FileExistsError:
        if path.read_bytes() != _encoded(data):
            raise ValueError(mismatch) from None


def pending_names(name: str) -> re.Pattern[str]:
    """Filename pattern for temporary files created by `private_replacement`."""
    return re.compile(rf"\.{re.escape(name)}\.\d+\.[0-9a-f]{{16}}")


def replace_private(path: Path, data: bytes | str) -> None:
    """Replace a file atomically with private content that is synced to disk."""
    with private_replacement(path) as stream:
        stream.write(_encoded(data))


@contextlib.contextmanager
def private_replacement(path: Path) -> Iterator[BinaryIO]:
    """Stream whose private content replaces a file atomically when the block ends without error."""
    pending = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}")
    try:
        descriptor = os.open(pending, FLAGS, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        pending.unlink(missing_ok=True)


def digest(path: Path) -> str:
    """SHA-256 hex digest of a file."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def regular_file_digest(path: Path) -> str:
    """SHA-256 hex digest of a regular file, opened without following a symlink."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"{path} is not a regular file")
        return hashlib.file_digest(stream, "sha256").hexdigest()
