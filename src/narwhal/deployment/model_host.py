"""Stage a checkpoint tree in a model directory, with the Python standard library only.

The `model` stage runs this module's source on each engine host with `python3 -c`, as discovery
runs `launch_engine/checkpoint.py`, before Narwhal is installed there. The workstation sends one
JSON line on standard input first: the action, the model directory, the expected tree digest
and the source of `checkpoint.py`, which hashes the tree as discovery does. `receive` then reads
a tar stream of the tree from the rest of standard input; `copy` copies a directory on the host.

Either action builds the tree in a hidden directory beside the model directory, hashes it, and
renames it into place only when its digest is the expected one, so the model directory holds
the old tree or the whole new one and never a partial tree. An interrupted stage leaves the
hidden directory behind; the next stage of that directory removes it. A lock beside the model
directory keeps two hosts that share it through a network mount from staging it at once.

The Kubernetes model Job imports the same functions from the installed package.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import stat
import sys
import tarfile
import types
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import IO, Any

# The record of a staged tree, inside the directory the tree digest leaves out.
MARKER = ".cache/huggingface/narwhal-staged.json"
# The prefix of a failure line, as every host script of `narwhal deploy` writes it.
FAILURE = "narwhal-host: "
# Hidden siblings of a model directory: the tree being built, the tree being replaced, the lock.
_PART = re.compile(r"\.(?P<name>.+)\.narwhal-(?:old-)?[0-9a-f]{32}")
_CHUNK = 8 * 1024 * 1024


def load_checkpoint(source: str) -> types.ModuleType:
    """`checkpoint.py` as a module, from its source, without running its `main`."""
    module = types.ModuleType("narwhal_checkpoint")
    exec(compile(source, "checkpoint.py", "exec"), module.__dict__)
    return module


def _excluded(relative: PurePosixPath) -> bool:
    """Whether the tree digest leaves `relative` out: the cache metadata of `hf download`."""
    return relative.parts[:2] == (".cache", "huggingface")


def safe_name(name: str) -> PurePosixPath:
    """A tree entry's relative path, refusing an absolute path, `..`, `.` or an empty part."""
    path = PurePosixPath(name)
    if (
        not name
        or name.startswith("/")
        or "\\" in name
        or any(part in ("", ".", "..") for part in name.split("/"))
        or any(ord(c) < 32 for c in name)
    ):
        raise ValueError(f"the tree holds the unsafe path {name!r}")
    return path


def staged(checkpoint: Any, root: Path, expected: str) -> str | None:
    """The file status fingerprint of `root` when it holds the tree with digest `expected`.

    The marker a stage wrote names the digest and the status of the tree it staged, and a
    matching status shows that no file changed since, without reading one. A directory with no
    marker, such as one staged by hand, is hashed once and marked when it matches.
    """
    if root.is_symlink() or not (root / "config.json").is_file():
        return None
    try:
        status = checkpoint.checkpoint_status(root)
    except (OSError, ValueError):
        return None
    try:
        marker = json.loads((root / MARKER).read_text())
    except (OSError, ValueError):
        marker = None
    if (
        isinstance(marker, dict)
        and marker.get("tree_sha256") == expected
        and marker.get("status_sha256") == status
    ):
        return status
    try:
        manifest = checkpoint.inspect_checkpoint(root)
    except (OSError, ValueError):
        return None
    if manifest["model_tree_sha256"] != expected:
        return None
    _mark(root, expected, manifest["status_sha256"])
    return str(manifest["status_sha256"])


def _mark(root: Path, tree: str, status: str) -> None:
    marker = root / MARKER
    marker.parent.mkdir(parents=True, exist_ok=True)
    temporary = marker.with_name(f".{marker.name}-{uuid.uuid4().hex}")
    temporary.write_text(json.dumps({"tree_sha256": tree, "status_sha256": status}) + "\n")
    temporary.replace(marker)


@contextmanager
def locked(target: Path) -> Iterator[None]:
    """Hold the lock of model directory `target`, which a POSIX lock keeps over NFS too."""
    target.parent.mkdir(parents=True, exist_ok=True)
    lock = target.parent / f".{target.name}.narwhal-lock"
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.lockf(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _clear(target: Path) -> None:
    """Remove what an interrupted stage of `target` left beside it."""
    for path in target.parent.iterdir():
        found = _PART.fullmatch(path.name)
        if found and found["name"] == target.name and path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)


def _check_target(target: Path) -> None:
    if not target.is_absolute() or target.parent == target:
        raise ValueError(f"the model directory {target} must be an absolute path below /")
    if target.is_symlink():
        raise ValueError(
            f"the model directory {target} is a symbolic link; name the directory itself"
        )
    if target.exists() and not target.is_dir():
        raise ValueError(f"the model directory {target} is not a directory")


def _write(path: Path, source: IO[bytes], size: int | None = None) -> None:
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    written = 0
    with os.fdopen(fd, "wb") as output:
        for chunk in iter(lambda: source.read(_CHUNK), b""):
            output.write(chunk)
            written += len(chunk)
        output.flush()
        os.fsync(output.fileno())
    if size is not None and written != size:
        raise ValueError(f"the tree ended inside {path.name}")


def _extract(stream: IO[bytes], into: Path) -> None:
    """Write the regular files of a tar stream under `into`, refusing any other entry."""
    with tarfile.open(fileobj=stream, mode="r|") as tar:
        for member in tar:
            relative = safe_name(member.name.removeprefix("./").rstrip("/"))
            if member.isdir():
                (into / relative).mkdir(mode=0o755, parents=True, exist_ok=True)
                continue
            if not member.isfile():
                raise ValueError(f"the tree entry {member.name!r} is not a regular file")
            source = tar.extractfile(member)
            assert source is not None
            _write(into.joinpath(*relative.parts), source, member.size)


def _copy(source: Path, into: Path) -> None:
    """Copy the regular files under `source` into `into`, refusing a link or special file."""
    if not source.is_dir() or source.is_symlink():
        raise ValueError(f"the source {source} is not a directory")
    for path in sorted(source.rglob("*")):
        relative = PurePosixPath(path.relative_to(source).as_posix())
        if _excluded(relative):
            continue
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            (into / relative).mkdir(mode=0o755, parents=True, exist_ok=True)
        elif stat.S_ISREG(info.st_mode):
            with path.open("rb") as stream:
                _write(into.joinpath(*relative.parts), stream, info.st_size)
        else:
            raise ValueError(f"the source entry {relative} is not a regular file or directory")


def _replace(temporary: Path, target: Path) -> None:
    """Put the tree in `temporary` at `target`, so `target` holds one whole tree throughout."""
    old = target.parent / f".{target.name}.narwhal-old-{uuid.uuid4().hex}"
    if target.exists():
        os.rename(target, old)
    os.rename(temporary, target)
    directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    if old.exists():
        shutil.rmtree(old)


def stage(
    checkpoint: Any,
    target: Path,
    expected: str,
    *,
    stream: IO[bytes] | None = None,
    source: Path | None = None,
) -> dict[str, str]:
    """Stage the tree from `stream`, a tar, or from directory `source` at `target`.

    Returns the tree digest, its status fingerprint and whether the stage `kept` a tree that
    already matched or `staged` a new one. A tree whose digest differs is removed and refused.
    """
    _check_target(target)
    with locked(target):
        _clear(target)
        if (status := staged(checkpoint, target, expected)) is not None:
            return {"tree_sha256": expected, "status_sha256": status, "action": "kept"}
        temporary = target.parent / f".{target.name}.narwhal-{uuid.uuid4().hex}"
        temporary.mkdir(mode=0o755)
        try:
            if stream is not None:
                _extract(stream, temporary)
            elif source is not None:
                _copy(source, temporary)
            else:
                raise ValueError("name a tar stream or a source directory")
            os.sync()
            manifest = checkpoint.inspect_checkpoint(temporary)
            if manifest["model_tree_sha256"] != expected:
                raise ValueError(
                    f"the tree's digest {manifest['model_tree_sha256']} differs from "
                    f"NARWHAL_MODEL_TREE_SHA256 {expected}"
                )
            _mark(temporary, expected, manifest["status_sha256"])
            _replace(temporary, target)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
    return {"tree_sha256": expected, "status_sha256": manifest["status_sha256"], "action": "staged"}


def promote(checkpoint: Any, tree: Path, manifest: dict[str, Any], root: Path) -> str:
    """Make `root` hold exactly the files of `tree`, whose `manifest` matched, and mark it.

    `root` is a mount point, as a Kubernetes model volume is, so it cannot be renamed. Each
    file is hard-linked beside its place and renamed over it, or copied where the volume
    refuses links; then every file the tree lacks goes. Until the marker is written last, the
    tree at `root` is the old one, a mix that fails the digest check, or the new one. A stage
    that stops part way links the same files again on its next run.
    """
    wanted = [str(row["path"]) for row in manifest["files"]]
    scratch = root / ".cache" / "huggingface"
    scratch.mkdir(parents=True, exist_ok=True)
    linked = True
    for name in wanted:
        relative = safe_name(name)
        source = tree.joinpath(*relative.parts)
        target = root.joinpath(*relative.parts)
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        if target.is_file() and not target.is_symlink() and os.path.samefile(source, target):
            continue
        for parent in reversed(relative.parents[:-1]):
            place = root.joinpath(*parent.parts)
            if place.is_symlink() or (place.exists() and not place.is_dir()):
                place.unlink()
            place.mkdir(mode=0o755, exist_ok=True)
        temporary = scratch / f".link-{uuid.uuid4().hex}"
        try:
            os.link(source, temporary)
        except OSError:
            linked = False
            shutil.copyfile(source, temporary)
            temporary.chmod(0o644)
        os.replace(temporary, target)
    keep = set(wanted)
    for path in sorted(root.rglob("*"), reverse=True):
        relative = PurePosixPath(path.relative_to(root).as_posix())
        if _excluded(relative) or relative == PurePosixPath(".cache"):
            continue
        if path.is_dir() and not path.is_symlink():
            if not any(path.iterdir()):
                path.rmdir()
        elif relative.as_posix() not in keep:
            path.unlink()
    os.sync()
    if linked and all(os.path.samefile(tree / name, root / name) for name in wanted):
        # Every file is the very file whose digest matched, and no other file is left.
        status_sha256 = str(checkpoint.checkpoint_status(root))
    else:
        found = checkpoint.inspect_checkpoint(root)
        if found["model_tree_sha256"] != manifest["model_tree_sha256"]:
            raise ValueError("the tree in place differs from the one fetched")
        status_sha256 = str(found["status_sha256"])
    _mark(root, str(manifest["model_tree_sha256"]), status_sha256)
    return status_sha256


def status(checkpoint: Any, target: Path) -> str | None:
    """The status fingerprint of the tree at `target`, or None when it holds none."""
    try:
        return str(checkpoint.checkpoint_status(target))
    except (OSError, ValueError):
        return None


def main() -> int:
    stdin = sys.stdin.buffer
    try:
        request = json.loads(stdin.readline())
        checkpoint = load_checkpoint(request["checkpoint"])
        target = Path(request["model_dir"])
        action = request["action"]
        if action == "status":
            result: dict[str, Any] = {"status_sha256": status(checkpoint, target)}
        elif action == "check":
            _check_target(target)
            result = {"status_sha256": staged(checkpoint, target, request["tree_sha256"])}
        elif action == "receive":
            result = stage(checkpoint, target, request["tree_sha256"], stream=stdin)
        elif action == "copy":
            result = stage(
                checkpoint, target, request["tree_sha256"], source=Path(request["source"])
            )
        else:
            raise ValueError(f"unknown action {action!r}")
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError) as error:
        print(f"{FAILURE}{error}", file=sys.stderr)
        return 1
    json.dump(result, sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
