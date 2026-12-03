"""Salt files, keyed digests and code digests of a launch directory."""

from __future__ import annotations

import ast
import contextlib
import hashlib
import hmac
import os
import secrets
import stat
from pathlib import Path

SALT_BYTES = 32
KEYED = "hmac-sha256:"


def salt_file(path: Path, *, create: bool = True) -> bytes | None:
    """Salt held in a private file, created when absent."""
    if create and not path.exists() and not path.is_symlink():
        temporary = path.with_name(f".{path.name}-{secrets.token_hex(16)}")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        descriptor = os.open(temporary, flags, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(secrets.token_bytes(SALT_BYTES))
                stream.flush()
                os.fsync(stream.fileno())
            with contextlib.suppress(FileExistsError):
                os.link(temporary, path)
        finally:
            temporary.unlink()
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if create:
            raise
        return None
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        value = stream.read(SALT_BYTES + 1)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o077
        or len(value) != SALT_BYTES
    ):
        raise ValueError(
            f"{path} must be a regular file of {SALT_BYTES} bytes that this user owns at mode 0600"
        )
    return value


def keyed_digest(secret: bytes, digest: str) -> str:
    """Digest keyed with a secret salt."""
    return KEYED + hmac.new(secret, digest.encode(), hashlib.sha256).hexdigest()


def code_digest(path: Path) -> str:
    """Digest of the code in a Python file, with its docstrings left out."""
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(getattr(first.value, "value", None), str):
                node.body = node.body[1:] or [ast.Pass()]
    return hashlib.sha256(ast.dump(tree).encode()).hexdigest()
