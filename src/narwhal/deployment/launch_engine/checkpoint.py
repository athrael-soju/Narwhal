"""Checkpoint manifest and file digests of a model directory."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from pathlib import Path

EXCLUDED_PATHS = ("README.md", ".cache/huggingface/**")
FAILURE = "Checkpoint inspection failed: "


def json_digest(value: object) -> str:
    """SHA-256 of a value in canonical JSON."""
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def file_status(relative: str, info: os.stat_result) -> list:
    """Size, inode and timestamps that identify one version of a file."""
    return [relative, info.st_size, info.st_ino, info.st_mtime_ns, info.st_ctime_ns]


def _files(root: Path, *, contained: bool) -> list[tuple[str, Path]]:
    root = root.resolve(strict=True)
    if not root.is_dir() or not (root / "config.json").is_file():
        raise ValueError("checkpoint directory needs config.json")
    files = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if relative == Path("README.md") or relative.parts[:2] == (".cache", "huggingface"):
            continue
        if path.is_dir() and not path.is_symlink():
            continue
        if not path.is_file():
            raise ValueError(f"checkpoint entry is not a regular file: {relative}")
        if contained and not path.resolve().is_relative_to(root):
            raise ValueError(f"checkpoint entry resolves outside the model directory: {relative}")
        if contained and path.is_symlink() and os.path.isabs(os.readlink(path)):
            raise ValueError(f"checkpoint entry links to an absolute path: {relative}")
        if contained and not _inside_mount(root, relative.parts):
            raise ValueError(
                f"checkpoint entry links outside the model directory as a mount sees it: {relative}"
            )
        files.append((relative.as_posix(), path))
    if not files:
        raise ValueError("checkpoint directory contains no files")
    return files


def _inside_mount(root: Path, parts: tuple[str, ...]) -> bool:
    pending = list(parts)
    resolved: list[str] = []
    links = 0
    while pending:
        part = pending.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            if not resolved:
                return False
            resolved.pop()
            continue
        resolved.append(part)
        path = root.joinpath(*resolved)
        if path.is_symlink():
            links += 1
            target = os.readlink(path)
            # Linux follows at most 40 symbolic links in one path.
            if links > 40 or os.path.isabs(target):
                return False
            resolved.pop()
            pending[:0] = target.split("/")
    return True


def hash_regular_file(path: Path, relative: str) -> tuple[str, list]:
    """SHA-256 and status of a file that stayed unchanged while it was read."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        before = os.fstat(source.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError(f"model entry is not a regular file: {relative}")
        digest = hashlib.sha256()
        for chunk in iter(lambda: source.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
        after = os.fstat(source.fileno())
    status = file_status(relative, after)
    if file_status(relative, before) != status or file_status(relative, path.stat()) != status:
        raise ValueError(f"model file changed during inspection: {relative}")
    return digest.hexdigest(), status


def inspect_checkpoint(root: Path, *, contained: bool = True) -> dict:
    """Manifest of a model directory with the digest of every file."""
    files = []
    statuses = []
    for relative, path in _files(root, contained=contained):
        sha256, status = hash_regular_file(path, relative)
        files.append({"path": relative, "size": status[1], "sha256": sha256})
        statuses.append(status)
    return {
        "manifest_version": 2,
        "excluded_paths": list(EXCLUDED_PATHS),
        "model_tree_sha256": json_digest(files),
        "status_sha256": json_digest(statuses),
        "files": files,
        "file_count": len(files),
        "bytes_verified": sum(row["size"] for row in files),
    }


def checkpoint_status(root: Path, *, contained: bool = True) -> str:
    """Digest of the file statuses of a model directory."""
    return json_digest(
        [file_status(relative, path.stat()) for relative, path in _files(root, contained=contained)]
    )


def main() -> int:
    """Print the checkpoint manifest of the model directory named on standard input."""
    try:
        inputs = json.load(sys.stdin)
        result = inspect_checkpoint(
            Path(inputs["model_dir"]), contained=not inputs.get("follow_links", False)
        )
        del result["status_sha256"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"{FAILURE}{error}", file=sys.stderr)
        return 1
    json.dump(result, sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
