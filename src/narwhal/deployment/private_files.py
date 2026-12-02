"""Owner-only file writes that refuse to follow a symbolic link."""

from __future__ import annotations

import os
import secrets
from pathlib import Path


def write_private(path: Path, data: bytes) -> None:
    """Write `data` to a new file at `path` that only its owner can read.

    An existing file or symbolic link at `path` is refused.
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)


def replace_private(path: Path, data: bytes) -> None:
    """Write `data` to `path` as `write_private` does, replacing any file already there.

    A symbolic link at `path` is replaced, never followed.
    """
    pending = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}")
    write_private(pending, data)
    try:
        os.replace(pending, path)
    except BaseException:
        pending.unlink(missing_ok=True)
        raise
