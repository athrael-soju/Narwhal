"""Evidence directory and JSON writer of the engine host checks."""

from __future__ import annotations

import errno
import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from narwhal.files import write_private


class CheckFailed(ValueError):
    """Failure of a check in a host inspection or an engine probe."""

    pass


def evidence_directory(out: Path, names: Iterable[str]) -> Path:
    """Create the evidence directory and refuse one that holds earlier evidence."""
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in names:
        path = out / name
        if path.exists() or path.is_symlink():
            raise FileExistsError(errno.EEXIST, "evidence already exists", str(path))
    return out.resolve()


def write_json(path: Path, document: Any) -> None:
    """Write a JSON document to a private file."""
    write_private(path, json.dumps(document, indent=2) + "\n")
