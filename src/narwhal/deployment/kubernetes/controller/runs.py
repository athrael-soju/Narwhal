"""The run directories the controller keeps in its state volume."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ...pipeline import run_record, stages
from ...pipeline.runner.contract import check_directory
from .log import log

RUNS = "runs"


def run_directory(state: Path, namespace: str, uid: str) -> Path:
    """Return the run directory of fleet `uid` in `namespace`."""
    return state / RUNS / namespace / uid


def read_record(directory: Path) -> dict[str, Any] | None:
    """Return the run record in `directory`, or None when it is missing or unreadable."""
    try:
        return run_record.read(directory) if (directory / run_record.RECORD).is_file() else None
    except (OSError, ValueError) as exc:
        log.warning("cannot read the run record in %s: %s", directory, exc)
        return None


def read_private(path: Path) -> dict[str, Any] | None:
    """Return a JSON object from a regular file this user owns, or None.

    A symbolic link is never followed.
    """
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        log.warning("cannot read %s: %s", path, exc)
        return None
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            log.warning("%s is not a regular file this user owns; ignoring it", path)
            return None
        try:
            found = json.loads(stream.read(1 << 20))
        except ValueError:
            return None
    return found if isinstance(found, dict) else None


WORK_TREES = "deploy"


_UID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def prune_runs(
    state: Path, namespace: str, keep: str, retain: int, source: str | None = None
) -> list[str]:
    """Delete all but the newest `retain` run directories of the namespace and return the uids kept.

    The uids come newest first.
    """
    parent = state / RUNS / namespace
    found = []
    for path in parent.iterdir() if parent.is_dir() else ():
        if path.name in (keep, source) or not _UID.fullmatch(path.name):
            continue
        if path.is_symlink() or not path.is_dir():
            continue
        found.append((path.stat().st_mtime, path.name, path))
    found.sort(reverse=True)
    kept = found[: max(retain - 1, 0)]
    for _, name, path in found[len(kept) :]:
        log.info("pruning the run directory of fleet %s", name)
        record = read_record(path)
        shutil.rmtree(path, ignore_errors=True)
        if record is not None:
            _prune_work_tree(state / WORK_TREES / record["run_id"])
    return [name for _, name, _ in kept]


def _prune_work_tree(tree: Path) -> None:
    if tree.is_symlink() or not tree.is_dir():
        return
    log.info("pruning the work tree %s", tree)
    shutil.rmtree(tree, ignore_errors=True)
    if tree.exists():
        log.warning("the work tree %s is not fully deleted", tree)


def write_private(directory: Path, name: str, document: Mapping[str, Any]) -> None:
    """Replace one of the controller's files in a checked run directory, atomically."""
    check_directory(directory)
    stages.write_evidence(directory / name, dict(document))


def private_dirs(path: Path) -> None:
    """Make `path` and its missing parents, each at mode 0700."""
    missing = []
    while not path.exists():
        missing.append(path)
        path = path.parent
    for directory in reversed(missing):
        with contextlib.suppress(FileExistsError):
            directory.mkdir(mode=0o700)
