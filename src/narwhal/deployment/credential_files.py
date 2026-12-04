"""Credentials that reach a container as files, which its command loads into the environment."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from typing import Any

MOUNT = "/narwhal-credentials"
VOLUME = "narwhal-credentials"
VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# The x after the file keeps the trailing newlines that a command substitution strips.
LOADER = """required=$1
shift
loaded=:
for path in "$0"/*; do
  name=${path##*/}
  case $name in [!A-Za-z_]* | *[!A-Za-z0-9_]*) continue ;; esac
  test -f "$path" || continue
  value=$(cat -- "$path" && printf x) || exit 1
  export "$name=${value%x}"
  test -n "${value%x}" && loaded=$loaded$name:
done
while test -n "$required"; do
  name=${required%%:*}
  case $required in *:*) required=${required#*:} ;; *) required= ;; esac
  case $loaded in *":$name:"*) ;; *)
    echo "credential file $0/$name is missing or empty" >&2
    exit 1 ;;
  esac
done
exec "$@"
"""


def prefix(required: Iterable[str] = ()) -> tuple[str, ...]:
    """Loader command, which exits 1 unless each required variable has a non-empty file."""
    names = sorted(set(required))
    for name in names:
        if not VARIABLE.fullmatch(name):
            raise ValueError(f"credential variable {name!r} is not a variable name")
    return ("/bin/sh", "-c", LOADER, MOUNT, ":".join(names))


def command(argv: Sequence[str], required: Iterable[str] = ()) -> list[str]:
    """Command that loads each file in the credential mount as a variable and then runs argv."""
    return [*prefix(required), *argv]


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
