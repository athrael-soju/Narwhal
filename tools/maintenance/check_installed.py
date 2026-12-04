"""Checks of the installed package: entry points, package data, commands and HTTP contracts."""

import argparse
import asyncio
import importlib.metadata
import importlib.resources
import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

import narwhal
from narwhal.config import SLO, EngineSpec, FleetConfig
from narwhal.serving.app import create_app

DESCRIPTION = (
    "Check the entry points, package data, commands and HTTP contracts of the narwhal-inference "
    "package installed outside the checkout."
)


async def check_http() -> None:
    """Check the model, state, lifecycle and metrics routes of an installed router."""
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        cfg = FleetConfig(
            model="package-smoke",
            engines=[EngineSpec("e", "http://127.0.0.1:1")],
            slo=SLO(1, 1),
            profiles_path=root / "profiles.json",
        )
        token = "5e" * 32
        app = create_app(cfg, journal_path=root / "journal.jsonl", control_token=token)
        sent = {"Authorization": f"Bearer {token}"}
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://installed"
            ) as client:
                models = await client.get("/v1/models")
                assert models.status_code == 200
                assert models.json()["data"][0]["id"] == "package-smoke"
                assert (await client.get("/narwhal/state")).status_code == 401
                state = await client.get("/narwhal/state", headers=sent)
                assert state.status_code == 200
                assert state.json()["schema"] == "narwhal.state"
                drain = await client.post("/narwhal/lifecycle/drain", json={"engines": ["e"]})
                assert drain.status_code == 401
                metrics = await client.get("/metrics", headers=sent)
                assert metrics.status_code == 200
                assert "narwhal_" in metrics.text
        finally:
            await app.state.router.engines.aclose()


def check_offline_config() -> None:
    """Check that narwhal config reads a fleet file with no engine running and writes no file."""
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        fleet = root / "fleet.json"
        fleet.write_text(
            json.dumps(
                {
                    "schema": "narwhal.fleet",
                    "schema_version": 2,
                    "model": "installed-offline",
                    "engines": [{"iid": "e", "url": "${NARWHAL_INSTALLED_ENGINE_URL}"}],
                    "slo": {"ttft_s": 1, "tpot_s": 1},
                    "engine": {"engine_api_key_env": "NARWHAL_INSTALLED_CONFIG_KEY"},
                }
            )
        )
        env = os.environ.copy()
        env.pop("NARWHAL_INSTALLED_CONFIG_KEY", None)
        env["NARWHAL_INSTALLED_ENGINE_URL"] = "http://127.0.0.1:1/"
        for action in ("validate", "inspect"):
            subprocess.run(
                ["narwhal", "config", action, "--help"],
                check=True,
                timeout=30,
                capture_output=True,
                cwd=root,
                env=env,
            )
            output = subprocess.run(
                ["narwhal", "config", action, "--fleet", str(fleet), "--format", "json"],
                check=True,
                timeout=30,
                capture_output=True,
                text=True,
                cwd=root,
                env=env,
            )
            result = json.loads(output.stdout)
            assert output.stderr == "", output.stderr
            assert result["schema"] == "narwhal.command-result"
            assert result["operation"] == f"config {action}"
            data = result["data"]
            assert data["schema"] == "narwhal.effective-config"
            assert data["schema_version"] == 2
            assert data["settings"]["engines"][0]["url"] == "http://127.0.0.1:1"
            assert data["settings"]["engine"]["control_connections"] == 4
            assert data["artifact_paths"]["profiles"] == str(root / "runs/profiles.json")
        assert list(root.iterdir()) == [fleet]


def check_command_results() -> None:
    """Check the JSON result and the exit code of installed commands."""
    from narwhal.contracts import COMMAND_RESULT, validate_document

    cases = [
        (["narwhal-check", "--print-contract-versions"], 0, "success"),
        (["narwhal-check", "--unknown-option"], 2, "invalid_input"),
        (["narwhal-profile"], 2, "invalid_input"),
        (["narwhal-engine", "check", "--run", "missing-instance"], 2, "invalid_input"),
        (["narwhal", "dev", "ask", "--run", "missing-run", "hello"], 2, "invalid_input"),
        (["narwhal", "dev", "up"], 2, "invalid_input"),
    ]
    for argv, code, status in cases:
        completed = subprocess.run(
            [*argv, "--format", "json"], capture_output=True, text=True, timeout=30
        )
        document = json.loads(completed.stdout)
        validate_document(document, COMMAND_RESULT)
        assert document["status"] == status, document
        assert document["exit_code"] == completed.returncode == code, document
        assert "Traceback" not in completed.stderr, completed.stderr


def check_diagnostics() -> None:
    """Check the redacted bundle of diagnostics collect for a healthy and a degraded router."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            status = 503 if self.path == "/partial/ready" else 200
            body = json.dumps(
                {
                    "phase": "degraded" if status == 503 else "ready",
                    "api_key": "fixture-secret",
                    "prompt": "fixture-request-content",
                }
            ).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                environment = {**os.environ, "NARWHAL_ROUTER_TOKEN": "ab" * 32}
                for case, exit_code, status in (
                    ("healthy", 0, "success"),
                    ("partial", 3, "degraded"),
                ):
                    output = root / case
                    result = subprocess.run(
                        [
                            "narwhal",
                            "diagnostics",
                            "collect",
                            "--router",
                            f"http://127.0.0.1:{server.server_port}/{case}",
                            "--out",
                            str(output),
                            "--format",
                            "json",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=30,
                        cwd=root,
                        env=environment,
                    )
                    document = json.loads(result.stdout)
                    assert result.returncode == document["exit_code"] == exit_code, result
                    assert document["status"] == status, document
                    assert document["operation"] == "diagnostics collect", document
                    assert document["artifacts"][0]["state"] == "created", document
                    assert result.stderr == "", result.stderr
                    manifest = json.loads((output / "manifest.json").read_text())
                    assert manifest["schema"] == "narwhal.diagnostic-bundle", manifest
                    assert len(manifest["sources"]) == 5, manifest
                    if case == "partial":
                        assert manifest["sources"][1]["http_status"] == 503, manifest
                    for path in output.iterdir():
                        assert "fixture-secret" not in path.read_text(), path
                        assert "fixture-request-content" not in path.read_text(), path
                existing = subprocess.run(
                    [
                        "narwhal",
                        "diagnostics",
                        "collect",
                        "--router",
                        f"http://127.0.0.1:{server.server_port}",
                        "--out",
                        str(root / "healthy"),
                        "--format",
                        "json",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    cwd=root,
                    env=environment,
                )
                assert existing.returncode == 2, existing
                assert json.loads(existing.stdout)["errors"][0]["code"] == "output_exists"
        finally:
            server.shutdown()
            worker.join(timeout=5)


def check_stage_supervisor() -> None:
    """Check that the stage supervisor runs a command and stops one that exceeds its timeout."""
    from narwhal.deployment.pipeline import stages

    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        completed = stages.run(
            [sys.executable, "-c", "print('installed helper')"],
            stage="installed-completion",
            log=root / "completion.log",
            timeout=5,
        )
        assert completed.returncode == 0, completed
        assert completed.stdout.strip() == "installed helper", completed
        try:
            stages.run(
                [sys.executable, "-c", "import time; time.sleep(2)"],
                stage="installed-timeout",
                log=root / "timeout.log",
                timeout=0.2,
            )
        except stages.StageTimeout as error:
            record = json.loads(Path(error.context["evidence"]).read_text())
            assert record["supervisor"] is True, record
            assert record["status"] == "timeout", record
            assert record["cleanup"]["surviving_processes"] == {}, record
        else:
            raise AssertionError("installed helper must exhaust its execution budget")


def check_cli_failures() -> None:
    """Check that each command reports a bad input on stderr with its exit code and no traceback."""
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        missing = root / "missing.json"
        malformed = root / "malformed.json"
        malformed.write_text("{")
        array = root / "array.json"
        array.write_text("[]")
        key = root / "attestation.key"
        key.write_text("ab" * 32 + "\n")
        cases: list[tuple[list[str], int, str, list[str]]] = []
        for name in ("narwhal-serve", "narwhal-check", "narwhal-profile"):
            extra = ["--port", "0"] if name == "narwhal-serve" else []
            cases.extend(
                ([name, "--fleet", str(path), *extra], 2, "", [str(path)])
                for path in (missing, malformed, array)
            )
        cases.extend(
            (
                ["narwhal-serve", "--fleet", str(missing), "--port", str(port)],
                2,
                "",
                ["--port", str(port)],
            )
            for port in (-1, 65536)
        )
        cases.extend(
            [
                (
                    [
                        "narwhal-attest",
                        "--document",
                        str(missing),
                        "--engine-base",
                        "http://127.0.0.1:1",
                        "--key-file",
                        str(key),
                        "--attestation-url",
                        "http://127.0.0.1:2/v1/attestation",
                    ],
                    2,
                    "",
                    [str(missing)],
                ),
                (
                    ["narwhal-engine", "check", "--run", str(root / "missing")],
                    2,
                    "",
                    [str(root / "missing" / "launch.json"), "check"],
                ),
                (
                    [
                        "narwhal-engine",
                        "start-shared",
                        "--run",
                        str(root / "missing"),
                        "--ready-seconds",
                        "-1",
                    ],
                    2,
                    "",
                    ["--ready-seconds", "-1"],
                ),
            ]
        )
        with socket.socket() as endpoint:
            endpoint.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{endpoint.getsockname()[1]}"
            fleet = root / "fleet.json"
            FleetConfig(
                model="cli-failure-smoke",
                engines=[EngineSpec("e", url)],
                slo=SLO(1, 1),
                profiles_path=root / "profiles.json",
            ).save(fleet)
            cases.append(
                (
                    ["narwhal-profile", "--fleet", str(fleet)],
                    1,
                    "profiling 1 instance(s) against model cli-failure-smoke\n",
                    [str(fleet), url, "profile fleet"],
                )
            )
            for command, status, stdout, details in cases:
                result = subprocess.run(command, capture_output=True, text=True, timeout=30)
                assert result.returncode == status, (command, result)
                assert result.stdout == stdout, (command, result.stdout)
                assert command[0] in result.stderr, (command, result.stderr)
                assert "Traceback" not in result.stderr, (command, result.stderr)
                for detail in details:
                    assert detail in result.stderr, (command, detail, result.stderr)


def main(argv: Sequence[str] | None = None) -> int:
    """Run every check against the installed package."""
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument(
        "--expected-version",
        required=True,
        help="version that the installed distribution must have",
    )
    parser.add_argument(
        "--source-root",
        type=Path,
        required=True,
        help="root of the checkout. The installed package must be outside its src "
        "directory and hold the same packaged data files",
    )
    args = parser.parse_args(argv)
    installed = Path(narwhal.__file__).resolve()
    assert not installed.is_relative_to((args.source_root / "src").resolve()), installed
    distribution = importlib.metadata.distribution("narwhal-inference")
    assert distribution.version == args.expected_version
    resources = importlib.resources.files("narwhal")
    for name in ("py.typed", "fleet.example.json"):
        assert resources.joinpath(name).is_file(), name
    assert (
        resources.joinpath("fleet.example.json").read_bytes()
        == (args.source_root / "config/fleet.example.json").read_bytes()
    )
    entries = sorted(
        (entry for entry in distribution.entry_points if entry.group == "console_scripts"),
        key=lambda entry: entry.name,
    )
    expected_entries = {
        "narwhal",
        "narwhal-attest",
        "narwhal-check",
        "narwhal-engine",
        "narwhal-profile",
        "narwhal-serve",
        "narwhal-witness",
    }
    assert {entry.name for entry in entries} == expected_entries
    for entry in entries:
        help_result = subprocess.run(
            [entry.name, "--help"], check=True, timeout=30, capture_output=True, text=True
        )
        assert "--version" in help_result.stdout, entry.name
        if entry.name == "narwhal":
            inventory = help_result.stdout.split("Installed commands:\n", 1)[1]
            purposes = dict(line.strip().split(maxsplit=1) for line in inventory.splitlines())
            assert set(purposes) == expected_entries, purposes
            assert all(purposes.values()), purposes
        version_result = subprocess.run(
            [entry.name, "--version"], check=True, timeout=30, capture_output=True, text=True
        )
        assert version_result.stdout == f"narwhal-inference {distribution.version}\n", entry.name
        assert version_result.stderr == "", (entry.name, version_result.stderr)
    for name in (
        "small-cuda-v1.json",
        "small-cuda-sglang-v1.json",
        "reference-v1.json",
        "direct-qwen35-08b-v1.json",
        "direct-ernie45-03b-v1.json",
    ):
        packaged = importlib.resources.files("narwhal.dev").joinpath(name)
        assert packaged.read_bytes() == (args.source_root / "src/narwhal/dev" / name).read_bytes()
    for command in (["dev", "ask"], ["dev", "watch"], ["dev", "demo"], ["deploy", "run"]):
        subprocess.run(["narwhal", *command, "--help"], check=True, timeout=30, capture_output=True)
    with tempfile.TemporaryDirectory() as folder:
        result = subprocess.run(
            ["narwhal", "dev", "ask", "--run", str(Path(folder) / "missing"), "hello"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 2 and "no fleet here" in result.stderr
        result = subprocess.run(
            ["narwhal", "deploy", "status", "--target", "local", "--run", folder],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0 and "stopped" in result.stdout
    for module in ("narwhal.benchmarking", "narwhal.diagnostics.qualification"):
        assert importlib.util.find_spec(module) is None, module
    check_offline_config()
    check_command_results()
    check_diagnostics()
    check_stage_supervisor()
    asyncio.run(check_http())
    check_cli_failures()
    print(f"Installed package passed: {len(entries)} commands, package data and HTTP contracts")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
