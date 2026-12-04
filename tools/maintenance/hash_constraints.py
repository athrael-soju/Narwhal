"""Write the SHA-256 of every PyPI file of each pin in `constraints-dev.txt`.

`python tools/maintenance/hash_constraints.py` reads each `name==version` pin, asks PyPI's JSON
API for that release's files and rewrites the pin with one `--hash` per wheel and source archive.
Add a pin as a bare `name==version` line, with an optional `; marker`, then run it.
`--check` rewrites nothing and fails when a pin's hashes differ from PyPI's.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.maintenance import install_pinned

PYPI = "https://pypi.org/pypi/{name}/{version}/json"


def pypi_hashes(name: str, version: str) -> tuple[str, ...]:
    """Sorted SHA-256 of every file PyPI holds for `name==version`."""
    with urllib.request.urlopen(PYPI.format(name=name, version=version), timeout=30) as response:
        files = json.load(response)["urls"]
    if not files:
        raise SystemExit(f"PyPI holds no file for {name}=={version}")
    return tuple(sorted(item["digests"]["sha256"] for item in files))


def rehash(
    text: str, hashes: Callable[[str, str], tuple[str, ...]] = pypi_hashes
) -> tuple[str, list[str]]:
    """Constraints text with PyPI's hashes, and each pin whose hashes changed."""
    pins, changed = [], []
    for pin in install_pinned.parse(text):
        fresh = tuple(sorted(hashes(pin.name, pin.version)))
        if fresh != tuple(sorted(pin.hashes)):
            changed.append(pin.requirement())
        pins.append(install_pinned.Pin(pin.name, pin.version, pin.marker, fresh))
    return install_pinned.render(install_pinned.header(text), pins), changed


def main(argv: Sequence[str] | None = None) -> None:
    """Parse the command line, then rewrite the hashes or check them."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--constraints", type=Path, default=install_pinned.CONSTRAINTS)
    parser.add_argument("--check", action="store_true", help="fail on a stale hash; write nothing")
    arguments = parser.parse_args(argv)
    text = arguments.constraints.read_text()
    updated, changed = rehash(text)
    if arguments.check:
        if changed:
            raise SystemExit(f"stale hashes in {arguments.constraints.name}: {', '.join(changed)}")
        return
    arguments.constraints.write_text(updated)
    for requirement in changed:
        print(f"hashed {requirement}")


if __name__ == "__main__":
    main()
