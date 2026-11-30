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
- `/dev` is the host's, mounted read-only, as `-v /dev:/dev:ro` mounts it: a read-only bind
  of the root of a devtmpfs, or of the filesystem whose device number the host step passes
  in `NARWHAL_HOST_DEV`, `<major>:<minor>` of the host's own `/dev`. A host that is itself a
  container, such as an LXD instance, has a tmpfs for `/dev`; a bind of it keeps its device
  number, which no tmpfs Docker makes shares. `inspect-host` reads each device node's mode,
  owner and POSIX ACL there. Docker's own `/dev`, and any tmpfs such as
  `--tmpfs /dev:ro,dev`, holds fresh nodes that `--device` adds with no ACL, so a device the
  host refuses would pass. A writable bind of the host's `/dev` would let the container change
  the host's devices. `--device` still gives the container's device cgroup access to a device
  beside the read-only mount.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from pathlib import Path

# The device number of the host's /dev, `<major>:<minor>`, which the host step passes in.
HOST_DEV_ENV = "NARWHAL_HOST_DEV"
# The identity map of all 2^32 IDs, as the initial user namespace shows it.
IDENTITY = ("0", "0", "4294967295")


def identity_map(text: str) -> bool:
    """Whether `text`, a `uid_map` or `gid_map`, maps every ID to itself."""
    rows = [line.split() for line in text.splitlines() if line.strip()]
    return rows == [list(IDENTITY)]


def host_dev(mountinfo: str, host_device: str = "") -> bool:
    """Whether `mountinfo` mounts the host's /dev read-only: the last mount at /dev, which
    hides any earlier one, has the `ro` mount option, and binds the root of a devtmpfs, or of
    the filesystem with device number `host_device`, the host's own /dev."""
    found = False
    for line in mountinfo.splitlines():
        head, separator, tail = line.partition(" - ")
        fields, source = head.split(), tail.split()
        if len(fields) >= 6 and fields[4] == "/dev":
            found = (
                bool(separator)
                and fields[3] == "/"
                and "ro" in fields[5].split(",")
                and (source[:1] == ["devtmpfs"] or (bool(host_device) and fields[2] == host_device))
            )
    return found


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
        if not host_dev(mountinfo, os.environ.get(HOST_DEV_ENV, "")):
            found.append(
                "/dev is not the host's /dev mounted read-only, so inspect-host would read "
                "device nodes the container was given, which carry no ACL, or could change the "
                f"host's; mount the host's with -v /dev:/dev:ro, and on a host whose /dev is no "
                f"devtmpfs pass its device number in {HOST_DEV_ENV}"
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
