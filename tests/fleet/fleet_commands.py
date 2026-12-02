"""Run narwhal fleet commands against a stubbed router pair."""

from __future__ import annotations

import contextlib
import functools
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import yaml

from narwhal import command
from narwhal.deployment.pipeline import run_record
from narwhal.deployment.spec.role_env import write_environment
from narwhal.files import write_private
from narwhal.fleet import cli as fleet_cli
from narwhal.fleet import record
from narwhal.fleet.routers import RouterClient
from tests.fleet.fakes import ROUTER_A, ROUTER_B, TOKEN, Fleet, ForwardingSSH, Pair, entry


class FleetCommandTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.engines = [entry("e0", "prefill"), entry("e1"), entry("e2")]
        self.fleet = Fleet(self.engines)
        self.pair = Pair(self.fleet)
        self.run_dir = self.root / "run"
        ssh_run(self.run_dir, [ROUTER_A, ROUTER_B], self.engines)
        transport = httpx.MockTransport(self.pair.handle)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(
            patch.object(
                fleet_cli,
                "RouterClient",
                functools.partial(RouterClient, transport=transport, retry_s=0.01),
            )
        )
        self.reached: list[Path] = []

        @contextlib.contextmanager
        def forwarded(env: dict[str, str], logs: Path):
            self.reached.append(logs)
            yield fleet_cli.Reach({}, [])

        stack.enter_context(patch.object(fleet_cli, "forwarded", forwarded))
        self.fleet_file = fleet_file(self.root)
        stack.enter_context(patch.dict(os.environ, {"NARWHAL_ROUTER_TOKEN": ""}))
        stack.enter_context(patch("narwhal.fleet.actions.POLL_SECONDS", 0.01))

    def with_fleet(self, argv: tuple[str, ...]) -> list[str]:
        if "--run" in argv and "--fleet" not in argv:
            return [*argv, "--fleet", str(self.fleet_file)]
        return list(argv)

    def fleet_command(self, *argv: str) -> tuple[int, dict[str, Any], str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = command.main(["fleet", *self.with_fleet(argv), "--format", "json"])
        result = json.loads(out.getvalue())
        self.assertEqual(result["exit_code"], code)
        return code, result, err.getvalue()

    def text(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = command.main(["fleet", *self.with_fleet(argv)])
        return code, out.getvalue(), err.getvalue()

    def _bare(self, *argv: str) -> tuple[int, dict[str, Any], str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = command.main(["fleet", *argv, "--format", "json"])
        return code, json.loads(out.getvalue()), err.getvalue()

    def logged(self) -> list[dict[str, Any]]:
        path = record.path(self.run_dir)
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]


class ForwardedFleetTest(FleetCommandTest):
    """Reach the routers through `narwhal fleet`'s own SSH forwards, never by their address."""

    def setUp(self) -> None:
        super().setUp()
        self.ssh = ForwardingSSH(self.pair.handle, self.root)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(fleet_cli, "forwarded", FORWARDED))
        stack.enter_context(
            patch.object(fleet_cli, "RouterClient", functools.partial(RouterClient, retry_s=0.01))
        )
        stack.enter_context(patch("narwhal.deployment.spec.hosts.SSH", self.ssh))
        self.tcp = stack.enter_context(
            patch("httpcore._backends.auto.AutoBackend.connect_tcp", new_callable=AsyncMock)
        )
        self.tcp.side_effect = AssertionError("a router's address was connected to")


FORWARDED = fleet_cli.forwarded


def ssh_run(
    directory: Path,
    routers: list[str],
    engines: list[dict[str, Any]],
    discovered: dict[str, str] | None = None,
) -> None:
    directory.mkdir(mode=0o700)
    stages: dict[str, Any] = {}

    def stage(name: str, instance: str, files: dict[str, Any]) -> None:
        folder = f"stages/{name}/{instance + '/' if instance else ''}attempt-1"
        (directory / folder).mkdir(parents=True)
        for file, document in files.items():
            (directory / folder / file).write_text(json.dumps(document))
        stages[run_record.key(name, instance)] = {
            "stage": name,
            "scope": "host" if instance else "fleet",
            "instance": instance,
            "status": run_record.PASSED,
            "attempt": 1,
            "directory": folder,
            "definition": "sha256:" + "0" * 64,
            "input_digests": {},
            "outputs": [],
            "live_outputs": [],
            "products": {},
            "processes": [],
            "command": None,
            "started_at": 1.0,
            "ended_at": 2.0,
            "failure": None,
            "invalidation": None,
            "reused": None,
            "jobs": [],
            "job_uids": {},
            "stale_jobs": [],
            "reasons": ["no attempt yet"],
            "observed_at": {},
        }

    stage("fleet-limits", "", {"fleet.json": {"model": "m", "engines": engines}})
    if discovered is not None:
        stage("discover", "", {})
        config = directory / "stages/discover/attempt-1/config"
        config.mkdir()
        write_environment(config / "deployment.env", discovered)
    for number, url in enumerate(routers, 1):
        stage("router-start", f"router-{number}", {"router.json": {"url": url}})
    run_record.write(
        directory,
        {
            "run_id": "0123456789abcdef" * 2,
            "target": "ssh",
            "narwhal_version": "0.13.0",
            "revision": "test",
            "graph_sha256": "sha256:" + "0" * 64,
            "created_at": 1.0,
            "updated_at": 2.0,
            "lock": None,
            "stale_locks": [],
            "inputs": {},
            "until": None,
            "stages": stages,
        },
    )


def fleet_file(directory: Path) -> Path:
    document = yaml.safe_load((ROOT / "config/fleet.example.yaml").read_text())
    ssh = document["spec"]["ssh"]
    secrets = directory / "fleet-secrets.yaml"
    write_private(secrets, f'routerToken: "{TOKEN}"\n'.encode())
    ssh["secretsFile"] = str(secrets)
    ssh["router"]["url"] = ROUTER_A
    ssh["standby"]["url"] = ROUTER_B
    path = directory / "fleet.yaml"
    path.write_text(yaml.safe_dump(document))
    return path


ROOT = Path(__file__).resolve().parents[2]
