"""Pause or resume the engine container that narwhal-engine launched.

The hook no longer stops or starts an engine. A container that Docker starts again has a new
start time, so its attestation sidecar refuses it and `narwhal-engine` will not attest it
again; `narwhal deploy run` relaunches a stopped engine from a fresh, attested launch.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

RUNTIME_COMMANDS = {"pause": "pause", "resume": "unpause"}
# The actions this hook ran before it was retired for them, and what replaces them.
RETIRED_ACTIONS = ("stop", "start")
RETIRED = (
    "the reference engine hook no longer stops or starts an engine: a container started "
    "again fails its attestation; bring a stopped engine back with narwhal deploy run"
)
CONTAINER_ID = re.compile(r"[0-9a-f]{64}")


class Refused(Exception):
    pass


class Failed(Exception):
    pass


def launch_dir(dirs_path: Path, engine: str) -> Path:
    try:
        dirs = json.loads(dirs_path.read_text())
    except (OSError, ValueError) as exc:
        raise Refused(f"cannot read the launch-directory map {dirs_path}: {exc}") from exc
    if not isinstance(dirs, dict) or not all(isinstance(v, str) for v in dirs.values()):
        raise Refused(f"{dirs_path} must map engine IDs to launch directory paths")
    if engine not in dirs:
        raise Refused(f"{dirs_path} has no launch directory for engine {engine!r}")
    run = Path(dirs[engine])
    if not run.is_absolute():
        raise Refused(f"launch directory {run} for engine {engine!r} must be an absolute path")
    return run


def recorded_container(run: Path) -> str:
    try:
        plan = json.loads((run / "launch.json").read_text())
    except (OSError, ValueError) as exc:
        raise Refused(f"cannot read the launch plan in {run}: {exc}") from exc
    if plan.get("backend") == "native":
        raise Refused(f"{run} is a native launch; this hook controls container launches")
    try:
        cid = (run / "container.id").read_text().strip()
    except OSError as exc:
        raise Refused(f"{run} records no container: {exc}") from exc
    if not CONTAINER_ID.fullmatch(cid):
        raise Refused(f"{run / 'container.id'} does not hold a container ID")
    return cid


def runtime(*args: str) -> str:
    try:
        result = subprocess.run(["docker", *args], capture_output=True, text=True)
    except OSError as exc:
        raise Failed(f"docker {args[0]} could not run: {exc}") from exc
    if result.returncode:
        raise Failed(f"docker {args[0]} exited {result.returncode}: {result.stderr.strip()}")
    return result.stdout.strip()


def act(action: str, engine: str, run: Path) -> None:
    cid = recorded_container(run)
    runtime(RUNTIME_COMMANDS[action], cid)
    print(f"{action} {engine}: docker {RUNTIME_COMMANDS[action]} {cid[:12]}", flush=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--launch-dirs",
        type=Path,
        required=True,
        help="JSON file mapping each engine ID to its narwhal-engine launch directory",
    )
    parser.add_argument("action", choices=sorted((*RUNTIME_COMMANDS, *RETIRED_ACTIONS)))
    args = parser.parse_args(argv)
    try:
        if args.action in RETIRED_ACTIONS:
            raise Refused(RETIRED)
        engine = os.environ.get("NARWHAL_CONTROL_ENGINE", "")
        if not engine:
            raise Refused("NARWHAL_CONTROL_ENGINE is not set")
        requested = os.environ.get("NARWHAL_CONTROL_ACTION", args.action)
        if requested != args.action:
            raise Refused(
                f"the service requested {requested!r}, but this hook runs {args.action!r}"
            )
        act(args.action, engine, launch_dir(args.launch_dirs, engine))
    except Refused as exc:
        print(f"engine hook refused: {exc}", file=sys.stderr)
        return 2
    except Failed as exc:
        print(f"engine hook failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
