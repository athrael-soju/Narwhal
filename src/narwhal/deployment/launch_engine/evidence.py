"""Evidence directories of the engine validation commands, and the failure of a check."""

from __future__ import annotations

import errno
import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from narwhal.files import write_private


class CheckFailed(ValueError):
    """An inspected host or a probed engine failed a check that its evidence records."""


def evidence_directory(out: Path, names: Iterable[str]) -> Path:
    """Create `out` at mode 0700 when absent, and refuse it when it holds any of `names`."""
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in names:
        path = out / name
        if path.exists() or path.is_symlink():
            raise FileExistsError(errno.EEXIST, "evidence already exists", str(path))
    return out.resolve()


def write_json(path: Path, document: Any) -> None:
    write_private(path, json.dumps(document, indent=2) + "\n")
