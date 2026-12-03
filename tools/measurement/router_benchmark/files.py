from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TextIO

from narwhal.files import replace_private


def owner_only(path: str | os.PathLike[str], flags: int) -> int:
    return os.open(path, flags, 0o600)


def open_private(path: Path) -> TextIO:
    return open(path, "x", opener=owner_only)


def write_private(path: Path, value: object) -> None:
    replace_private(path, json.dumps(value, indent=2, allow_nan=False) + "\n")


def publish_text(path: Path, text: str) -> None:
    with open_private(path) as stream:
        stream.write(text)
    print(text, end="", flush=True)
