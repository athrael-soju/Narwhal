"""Owner-only file writes for the router benchmark."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TextIO

from narwhal.files import replace_private


def owner_only(path: str | os.PathLike[str], flags: int) -> int:
    """Opener that creates a file readable and writable by its owner only."""
    return os.open(path, flags, 0o600)


def open_private(path: Path) -> TextIO:
    """Open a new owner-only text file for writing."""
    return open(path, "x", opener=owner_only)


def write_private(path: Path, value: object) -> None:
    """Write a value as JSON to an owner-only file, replacing any earlier one."""
    replace_private(path, json.dumps(value, indent=2, allow_nan=False) + "\n")


def publish_text(path: Path, text: str) -> None:
    """Write text to a new owner-only file and print it."""
    with open_private(path) as stream:
        stream.write(text)
    print(text, end="", flush=True)
