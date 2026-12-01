"""Refuse a container whose checks would not hold, then run the command.

Run the container with `--userns host` where the daemon remaps, and mount `/dev` read-only.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from pathlib import Path

HOST_DEV_ENV = "NARWHAL_HOST_DEV"
# The identity map of all 2^32 IDs, as the initial user namespace shows it.
IDENTITY = ("0", "0", "4294967295")


def identity_map(text: str) -> bool:
    """Whether `text`, a `uid_map` or `gid_map`, maps every ID to itself."""
    rows = [line.split() for line in text.splitlines() if line.strip()]
    return rows == [list(IDENTITY)]


def device_number(value: str) -> str:
    """Return `value`, a device number in decimal or as `<major>:<minor>`, as `<major>:<minor>`."""
    if value.isdigit():
        number = int(value)
        try:
            return f"{os.major(number)}:{os.minor(number)}"
        except OverflowError:
            return value
    return value


def host_dev(mountinfo: str, host_device: str = "") -> bool:
    """Return whether `mountinfo` mounts the host's /dev read-only.

    The last mount at /dev hides any earlier one.
    """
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
    """Return the messages that say what keeps this container from running a host step."""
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
        if not host_dev(mountinfo, device_number(os.environ.get(HOST_DEV_ENV, ""))):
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
