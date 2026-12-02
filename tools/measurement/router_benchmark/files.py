"""Private output files readable by their owner only."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TextIO

from narwhal.files import replace_private


def owner_only(path: str | os.PathLike[str], flags: int) -> int:
    return os.open(path, flags, 0o600)


def open_private(path: Path) -> TextIO:
    """Create a private text file that must not exist yet."""
    return open(path, "x", opener=owner_only)


def write_private(path: Path, value: object) -> None:
    """Replace a private JSON file atomically."""
    replace_private(path, json.dumps(value, indent=2, allow_nan=False) + "\n")


def publish_text(path: Path, text: str) -> None:
    """Write `text` to a new private file at `path`, and print it."""
    with open_private(path) as stream:
        stream.write(text)
    print(text, end="", flush=True)
