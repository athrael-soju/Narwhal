"""The reference engine hook against a stubbed container runtime."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from narwhal.fleet_control import engine_hook

CID = "c" * 64
ENDPOINT = "http://engine.invalid:8000"

# Records each call, and fails the subcommand that DOCKER_FAIL names.
FAKE_DOCKER = """#!{python}
import os, sys
with open(os.environ["DOCKER_CALLS"], "a") as calls:
    calls.write(" ".join(sys.argv[1:]) + "\\n")
if sys.argv[1] == os.environ.get("DOCKER_FAIL"):
    print("stub daemon refused", file=sys.stderr)
    sys.exit(1)
"""


class EngineHookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        docker = bin_dir / "docker"
        docker.write_text(FAKE_DOCKER.format(python=sys.executable))
        docker.chmod(0o755)
        self.calls = self.root / "calls"
        self.env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "DOCKER_CALLS": str(self.calls),
            "NARWHAL_CONTROL_ENGINE": "n1",
        }
        self.dirs = self.root / "launch-dirs.json"
        self.launch("n1", {"endpoint": ENDPOINT})

    def launch(self, iid: str, plan: dict, *, container: str | None = CID) -> Path:
        run = self.root / f"engine-launch-{iid}"
        run.mkdir()
        (run / "launch.json").write_text(json.dumps(plan))
        if container is not None:
            (run / "container.id").write_text(container + "\n")
        dirs = json.loads(self.dirs.read_text()) if self.dirs.exists() else {}
        self.dirs.write_text(json.dumps({**dirs, iid: str(run)}))
        return run

    def hook(self, *args: str, **env: str) -> tuple[int, str]:
        err = io.StringIO()
        with (
            patch.dict(os.environ, {**self.env, **env}),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(err),
        ):
            code = engine_hook.main(["--launch-dirs", str(self.dirs), *args])
        return code, err.getvalue()

    def docker_calls(self) -> list[str]:
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def test_each_action_runs_the_runtime_command_on_the_recorded_container(self) -> None:
        for action, command in (("pause", "pause"), ("resume", "unpause")):
            with self.subTest(action=action):
                self.calls.unlink(missing_ok=True)
                code, err = self.hook(action, NARWHAL_CONTROL_ACTION=action)
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(self.docker_calls(), [f"{command} {CID}"])

    def test_stop_and_start_are_refused_with_the_deploy_route(self) -> None:
        # A container started again fails its attestation, so the hook no longer runs either.
        (self.root / "engine-launch-n1" / "container-start.json").write_text("{}\n")
        for action in ("stop", "start"):
            with self.subTest(action=action):
                code, err = self.hook(action, NARWHAL_CONTROL_ACTION=action)
                self.assertEqual(code, 2)
                self.assertIn("no longer stops or starts an engine", err)
                self.assertIn("narwhal deploy run", err)
        self.assertEqual(self.docker_calls(), [])

    def test_a_runtime_failure_fails_the_action(self) -> None:
        code, err = self.hook("pause", DOCKER_FAIL="pause")
        self.assertEqual(code, 1)
        self.assertIn("docker pause exited 1: stub daemon refused", err)

    def test_refusals_run_no_runtime_command(self) -> None:
        self.launch("n2", {"endpoint": ENDPOINT, "backend": "native"})
        self.launch("n3", {"endpoint": ENDPOINT}, container=None)
        self.launch("n4", {"endpoint": ENDPOINT}, container="not-a-container-id")
        dirs = json.loads(self.dirs.read_text())
        self.dirs.write_text(json.dumps({**dirs, "n5": "relative/engine-launch-n5"}))
        cases = [
            ({"NARWHAL_CONTROL_ENGINE": "n9"}, "has no launch directory for engine 'n9'"),
            ({"NARWHAL_CONTROL_ENGINE": "n2"}, "is a native launch"),
            ({"NARWHAL_CONTROL_ENGINE": "n3"}, "records no container"),
            ({"NARWHAL_CONTROL_ENGINE": "n4"}, "does not hold a container ID"),
            ({"NARWHAL_CONTROL_ENGINE": "n5"}, "must be an absolute path"),
            ({"NARWHAL_CONTROL_ENGINE": ""}, "NARWHAL_CONTROL_ENGINE is not set"),
            ({"NARWHAL_CONTROL_ACTION": "resume"}, "requested 'resume'"),
        ]
        for env, reason in cases:
            with self.subTest(reason=reason):
                code, err = self.hook("pause", **env)
                self.assertEqual(code, 2)
                self.assertIn(reason, err)
        self.assertEqual(self.docker_calls(), [])

    def test_an_unreadable_map_refuses(self) -> None:
        self.dirs.write_text("[]")
        code, err = self.hook("pause")
        self.assertEqual(code, 2)
        self.assertIn("must map engine IDs to launch directory paths", err)


if __name__ == "__main__":
    unittest.main()
