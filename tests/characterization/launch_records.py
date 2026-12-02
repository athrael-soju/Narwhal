"""Read engine launch records the way the characterization goldens hold them."""

import os
import sys
from pathlib import Path

from narwhal.deployment.launch_engine import plan as launch_plan


def placeholders(root: Path, plan: dict | None = None) -> dict[str, str]:
    values = {
        str(launch_plan.KV_EVENTS_ROOT / f"narwhal-{os.geteuid()}"): "<kv-events-root>",
        str(root.resolve()): "<root>",
        str(root): "<root>",
        sys.executable: "<python>",
    }
    if plan is not None:
        values = {plan["name"]: "<name>", **values}
    return values


def redacted(value):
    if isinstance(value, dict):
        return {
            key: "<sha256>" if key in SOURCE_DIGESTS and value[key] else redacted(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redacted(item) for item in value]
    return value


def env_lines(path: Path) -> list[str]:
    return path.read_text().splitlines()


# File digests change with the source tree, not with launch behaviour.
SOURCE_DIGESTS = {
    "env_sha256",
    "launch_sha256",
    "launcher_sha256",
    "launcher_code_sha256",
    "cache_capture_sha256",
    "cache_capture_code_sha256",
    "plan_sha256",
    "model_sha256",
    # File status holds inode numbers and change times.
    "model_status_sha256",
    # The pod steps change with each Narwhal release.
    "pod_files_sha256",
}
