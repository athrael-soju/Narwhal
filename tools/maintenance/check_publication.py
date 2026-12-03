"""Check that the git index holds no private file, ignored path or private key."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

PRIVATE_KEY = re.compile(rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")


def git(*args: str) -> bytes:
    """Output of a git command that must succeed."""
    return subprocess.run(["git", *args], check=True, capture_output=True).stdout


def private_path(name: str) -> bool:
    """Whether a path is reserved for deployment data, credentials or run outputs."""
    path = PurePosixPath(name)
    return (
        path.name.startswith(".env")
        or path.name == "engine.env"
        or name == "config/fleet.json"
        or name == "config/ssh.known_hosts"
        or name == "config/deployment.env"
        or name.startswith(("runs/", "profiles/"))
        or (
            name.startswith("config/engine-launch.")
            and name.endswith(".json")
            and name != "config/engine-launch.example.json"
        )
        or (
            name.startswith("config/hosts.")
            and name.endswith(".json")
            and name != "config/hosts.example.json"
        )
        or (name.startswith("config/fleet-control.") and name.endswith(".json"))
        or (
            name.startswith("config/fleet.")
            and name.endswith((".json", ".yaml"))
            and name not in ("config/fleet.example.json", "config/fleet.example.yaml")
        )
        or (name.startswith("config/") and name.endswith(".secrets"))
        or (
            name.startswith("config/")
            and "-secrets." in path.name
            and name != "config/fleet-secrets.example.yaml"
        )
    )


def ignored_paths() -> set[str]:
    """Tracked paths that .gitignore ignores."""
    listed = git("ls-files", "--cached", "--ignored", "--exclude-standard", "-z", "--full-name")
    return {name.decode(errors="surrogateescape") for name in listed.split(b"\0") if name}


def main() -> int:
    """Report each index entry that must stay unpublished and return 1 when there are any."""
    root = Path(git("rev-parse", "--show-toplevel").decode().strip())
    ignored = ignored_paths()
    failed = False
    for entry in git("ls-files", "--stage", "-z", "--full-name").split(b"\0"):
        if not entry:
            continue
        metadata, raw_name = entry.split(b"\t", 1)
        mode, oid, stage = metadata.split()
        name = raw_name.decode(errors="surrogateescape")
        reasons = []
        if stage != b"0":
            reasons.append("unmerged index entry")
        if private_path(name):
            reasons.append("private file path")
        if name in ignored:
            reasons.append("path .gitignore ignores")
        # Mode 160000 is a submodule entry, which has no blob.
        if mode != b"160000":
            content = git("cat-file", "blob", oid.decode())
            if PRIVATE_KEY.search(content):
                reasons.append("private key material")
        if reasons:
            print(f"{name!r}: {', '.join(reasons)}", file=sys.stderr)
            failed = True
    if failed:
        print("publication check failed; remove private content from the index", file=sys.stderr)
    else:
        print(f"publication check passed for {root.name}")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
