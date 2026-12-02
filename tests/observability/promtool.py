"""Run promtool rule tests from the pinned Prometheus image or a promtool of its major version."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
import uuid
from collections.abc import Mapping
from pathlib import Path

from narwhal.observability.stack import artifacts
from narwhal.observability.stack.start.services import PROMETHEUS_IMAGE, PROMETHEUS_VERSION
from tests.tools import required

MAJOR = PROMETHEUS_VERSION.split(".")[0]
CHECK_TIMEOUT_S = 30
RUN_TIMEOUT_S = 120
UNAVAILABLE = f"the {PROMETHEUS_IMAGE} image and a promtool {MAJOR}.x are unavailable"
STALLED = (
    f"Docker did not check {PROMETHEUS_IMAGE} within {CHECK_TIMEOUT_S} seconds "
    f"or run promtool within {RUN_TIMEOUT_S} seconds"
)

# The shipped alert rules, as the rule tests that load them name them.
ALERT_FILES = {"alerts.yml": artifacts.BASE / "prometheus-alerts.yml"}

FOUND: dict[str, str | None] = {}
# Set when Docker fails to check the image or run promtool in time, so each later case fails.
STALL: dict[str, bool] = {"stalled": False}


def _docker_image() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        found = subprocess.run(
            ["docker", "image", "inspect", PROMETHEUS_IMAGE],
            capture_output=True,
            check=False,
            timeout=CHECK_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        STALL["stalled"] = True
        return False
    return found.returncode == 0


def _local_promtool() -> str | None:
    local = shutil.which("promtool")
    if local is None:
        return None
    try:
        version = subprocess.run(
            [local, "--version"], capture_output=True, text=True, check=False, timeout=30
        )
    except subprocess.TimeoutExpired:
        return None
    found = re.search(r"version (\d+)\.", version.stdout + version.stderr)
    return local if found and found[1] == MAJOR else None


def _source() -> str | None:
    if "promtool" not in FOUND:
        if _docker_image():
            FOUND["promtool"] = "docker"
        else:
            FOUND["promtool"] = None if STALL["stalled"] else _local_promtool()
    return FOUND["promtool"]


def command(folder: Path) -> list[str] | None:
    """Return the promtool command that can read `folder`, or None when none is present."""
    # The pinned image runs promtool when it is already present. The test never pulls it. The
    # container runs as this user so it can read the private test folder.
    source = _source()
    if source == "docker":
        return [
            "docker",
            "run",
            "--rm",
            "--name",
            f"narwhal-promtool-{uuid.uuid4().hex[:12]}",
            "--network",
            "none",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--volume",
            f"{folder}:{folder}:ro",
            "--entrypoint",
            "promtool",
            PROMETHEUS_IMAGE,
        ]
    return [source] if source is not None else None


def check_rules(
    case: unittest.TestCase, test: str, files: Mapping[str, Path] | None = None
) -> None:
    """Pass `case` when promtool passes the rule test file `test`, beside copies of `files`.

    The case skips when no promtool is present, unless `NARWHAL_REQUIRE_TOOLS` names promtool.
    It fails when Docker does not check the image or run promtool in time, and so does each
    later case.
    """
    if STALL["stalled"]:
        case.fail(STALLED)
    with tempfile.TemporaryDirectory() as folder:
        found = command(Path(folder))
        if STALL["stalled"]:
            case.fail(STALLED)
        if found is None:
            if required("promtool"):
                case.fail(UNAVAILABLE)
            case.skipTest(UNAVAILABLE)
        for name, source in (files or {}).items():
            shutil.copy(source, Path(folder) / name)
        path = Path(folder) / "rules_test.yml"
        path.write_text(test)
        try:
            result = subprocess.run(
                [*found, "test", "rules", str(path)],
                capture_output=True,
                text=True,
                check=False,
                timeout=RUN_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired:
            if found[0] != "docker":
                raise
            STALL["stalled"] = True
            case.fail(STALLED)
    case.assertEqual(result.returncode, 0, result.stdout + result.stderr)
