"""Owner-only file writes that never follow a symbolic link, and SHA-256 file digests."""

from __future__ import annotations

import hashlib
import os
import secrets
import stat
from pathlib import Path

FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW


def _encoded(data: bytes | str) -> bytes:
    return data.encode() if isinstance(data, str) else data


def write_private(path: Path, data: bytes | str) -> None:
    """Write `data` to a new file at `path` that only its owner can read.

    An existing file or symbolic link at `path` raises FileExistsError. A failed write removes
    the file it created.
    """
    descriptor = os.open(path, FLAGS, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(_encoded(data))
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def write_once(path: Path, data: bytes | str, mismatch: str) -> None:
    """Write `data` as `write_private` does; an existing file must already hold `data`.

    A file with other contents raises ValueError(`mismatch`).
    """
    try:
        write_private(path, data)
    except FileExistsError:
        if path.read_bytes() != _encoded(data):
            raise ValueError(mismatch) from None


def replace_private(path: Path, data: bytes | str) -> None:
    """Replace `path` with an owner-only file holding `data`, durably and atomically.

    A crash leaves the old file or the new one whole. A symbolic link at `path` is replaced,
    never followed.
    """
    pending = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}")
    try:
        descriptor = os.open(pending, FLAGS, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(_encoded(data))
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
    """Return the SHA-256 hex digest of the file at `path`."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def regular_file_digest(path: Path) -> str:
    """Hash a regular file without following a symbolic link in its last path component."""
    # O_NONBLOCK keeps a FIFO from blocking the open; regular files ignore it.
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"{path} is not a regular file")
        return hashlib.file_digest(stream, "sha256").hexdigest()
