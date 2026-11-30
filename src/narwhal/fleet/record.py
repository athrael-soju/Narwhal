"""The action log: one JSON line per `narwhal fleet` action, in the run directory."""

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
    return run / DIRECTORY / ACTIONS


def append(run: Path, document: Mapping[str, Any]) -> Path:
    """Append `document` as one line to `<run>/fleet/actions.jsonl`.

    The file has mode 0600 in a directory at mode 0700. A link, or a file another user owns or
    may read, is refused.
    """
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
