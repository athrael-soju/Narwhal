"""Credentials that reach a container as files, which its command loads into the environment."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

MOUNT = "/narwhal-credentials"
VOLUME = "narwhal-credentials"
# The x after the file keeps the trailing newlines that a command substitution strips.
LOADER = """for path in "$0"/*; do
  name=${path##*/}
  case $name in [!A-Za-z_]* | *[!A-Za-z0-9_]*) continue ;; esac
  test -f "$path" || continue
  value=$(cat -- "$path" && printf x) || exit 1
  export "$name=${value%x}"
done
exec "$@"
"""
PREFIX = ("/bin/sh", "-c", LOADER, MOUNT)


def command(argv: Sequence[str]) -> list[str]:
    """Command that loads each file in the credential mount as a variable and then runs argv."""
    return [*PREFIX, *argv]


def secret_volume(name: str, files: Sequence[tuple[str, str, str]]) -> dict[str, Any]:
    """Projected volume of Secret keys, each a file named after its variable."""
    return {
        "name": name,
        "projected": {
            "defaultMode": 0o444,
            "sources": [
                {"secret": {"name": secret, "items": [{"key": key, "path": variable}]}}
                for variable, secret, key in files
            ],
        },
    }


def mount(volume: str = VOLUME) -> dict[str, Any]:
    """Read-only mount of a credential volume at the credential mount."""
    return {"name": volume, "mountPath": MOUNT, "readOnly": True}
