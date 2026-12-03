"""Action log of the `narwhal fleet` commands in a run directory."""

from __future__ import annotations

import contextlib
import json
import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

DIRECTORY = "fleet"
ACTIONS = "actions.jsonl"


def path(run: Path) -> Path:
    """Path of the action log of a run directory."""
    return run / DIRECTORY / ACTIONS


def append(run: Path, document: Mapping[str, Any]) -> Path:
    """Append one action document to the private action log and return its path."""
    directory = run / DIRECTORY
    with contextlib.suppress(FileExistsError):
        directory.mkdir(mode=0o700)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError(f"{directory} must be a directory this user owns")
    target = directory / ACTIONS
    line = json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    descriptor = os.open(
        target, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
    )
    try:
        found = os.fstat(descriptor)
        if not stat.S_ISREG(found.st_mode) or found.st_uid != os.getuid():
            raise ValueError(f"{target} must be a regular file this user owns")
        if stat.S_IMODE(found.st_mode) & 0o077:
            raise ValueError(
                f"{target} has mode {stat.S_IMODE(found.st_mode):04o}; run chmod 600 on it"
            )
        data = line.encode()
        while data:
            data = data[os.write(descriptor, data) :]
    finally:
        os.close(descriptor)
    return target
