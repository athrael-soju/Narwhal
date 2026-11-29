"""The narwhal-host image's entry point: refuse a container whose checks would not hold, then
run the command.

`python -m narwhal.deployment.host_image <command> [args...]` runs `command` in place of
itself after two checks:

- The container's user namespace is the host's: `/proc/self/uid_map` and `gid_map` each hold
  the identity map of every ID. Under a remapped daemon (`userns-remap`) or rootless Docker,
  the engine image and this container share one remapped map, so `inspect-host`'s user check
  would compare equal maps and its device access check would grant namespaced root access
  the engine cannot use. Run the container with `--userns host` where the daemon remaps;
  rootless Docker is not supported.
- `/dev` is mounted read-only, as `-v /dev:/dev:ro` mounts the host's. `inspect-host` reads
  each device node's mode, owner and POSIX ACL there; Docker's own `/dev`, which `--device`
  adds fresh nodes to, holds no ACL, so a device the host refuses would pass. A writable bind
  of the host's `/dev` would let the container change the host's devices. `--device` still
  gives the container's device cgroup access to a device beside the read-only mount.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from pathlib import Path

# The identity map of all 2^32 IDs, as the initial user namespace shows it.
IDENTITY = ("0", "0", "4294967295")


def identity_map(text: str) -> bool:
    """Whether `text`, a `uid_map` or `gid_map`, maps every ID to itself."""
    rows = [line.split() for line in text.splitlines() if line.strip()]
    return rows == [list(IDENTITY)]


def read_only_dev(mountinfo: str) -> bool:
    """Whether `mountinfo` mounts /dev read-only: the last mount at /dev, which hides any
    earlier one, has the `ro` mount option."""
    found = None
    for line in mountinfo.splitlines():
        fields = line.partition(" - ")[0].split()
        if len(fields) >= 6 and fields[4] == "/dev":
            found = "ro" in fields[5].split(",")
    return bool(found)


def problems(proc: Path = Path("/proc/self")) -> list[str]:
    """What keeps this container from running a host step, as messages."""
    found = []
    for name in ("uid_map", "gid_map"):
        try:
            text = (proc / name).read_text()
        except OSError as error:
            found.append(f"cannot read {proc / name}: {error}")
            continue
        if not identity_map(text):
            found.append(
                f"{proc / name} is not the host's identity map, so the container runs in a "
                "remapped user namespace and inspect-host's user and device checks would not "
                "hold; run it with --userns host (rootless Docker is not supported)"
            )
    try:
        mountinfo = (proc / "mountinfo").read_text()
    except OSError as error:
        found.append(f"cannot read {proc / 'mountinfo'}: {error}")
    else:
        if not read_only_dev(mountinfo):
            found.append(
                "/dev is writable, so inspect-host would read Docker's own device nodes, "
                "which carry no ACL; mount the host's with -v /dev:/dev:ro"
            )
    return found


def main(argv: Sequence[str] | None = None) -> int:
    command = list(sys.argv[1:] if argv is None else argv)
    if not command:
        print("narwhal-host: name the command to run", file=sys.stderr)
        return 2
    refused = problems()
    if refused:
        for problem in refused:
            print(f"narwhal-host: {problem}", file=sys.stderr)
        return 1
    try:
        os.execvp(command[0], command)
    except OSError as error:
        print(f"narwhal-host: cannot run {command[0]}: {error}", file=sys.stderr)
        return 127
    return 0  # pragma: no cover - execvp does not return


if __name__ == "__main__":
    raise SystemExit(main())
