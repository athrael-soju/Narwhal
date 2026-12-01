"""Host steps, uploads, the SSH supervision runner and the host HTTP checks of `narwhal deploy`."""

import base64
import gzip
import hashlib
import http.server
import io
import json
import os
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import ClassVar
from unittest.mock import AsyncMock, patch

import httpx
import uvicorn

from narwhal.deployment import host_http, remote
from narwhal.deployment.hosts import HOST_CAUSE, Host, RemoteError
from narwhal.deployment.role_env import write_environment
from narwhal.runtime.lifecycle.records import ValidationOutcome
from narwhal.runtime.witness import SIGNATURE_HEADER
from narwhal.serving import app as serving_app
from narwhal.serving.control_token import ROUTER_TOKEN_ENV
from tests import CONTROL_HEADERS
from tests.fixtures import fleet

HOST = Host("node-1", "NARWHAL_NODE_1_SSH", None, ("engine-1",))


class LocalSSH:
    """Run host scripts in a local home directory, as `SSH.run` runs them on a host."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.logs = home / "logs"
        self.logs.mkdir()

    def log(self, host: Host) -> Path:
        return self.logs / f"{host.id}.log"

    def run(self, host, stage, operation, script, payload=None, reason=None):
        with payload.open("rb") if payload else open(os.devnull, "rb") as stream:
            result = subprocess.run(
                ["sh", "-c", script],
                cwd=self.home,
                stdin=stream,
                capture_output=True,
                env={"PATH": os.environ["PATH"], "HOME": str(self.home)},
                timeout=60,
            )
        if result.returncode:
            causes = [
                line.removeprefix(HOST_CAUSE)
                for line in result.stderr.decode().splitlines()
                if line.startswith(HOST_CAUSE)
            ]
            raise RemoteError(host.id, stage, operation, self.log(host), f": {causes[-1:]}")
        return result.stdout.decode().strip()


class StepTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.ssh = LocalSSH(self.home)
        deployment = self.home / "Narwhal-deploy" / "x"
        (deployment / "runs/deployment").mkdir(parents=True)
        write_environment(deployment / "runs/deployment/.env.engine-1", {"ROLE_VALUE": "a b"})
        self.out = self.home / "attempt"
        self.out.mkdir()

    def step(self, command, **fields):
        return remote.Step(
            HOST, "engine-probe", "probe", "Narwhal-deploy/x", "engine-1", command, **fields
        )

    def test_a_step_runs_in_the_role_environment_and_returns_its_files(self):
        command = (
            'mkdir -p work/probe && printf %s "$ROLE_VALUE" > work/probe/value.txt && echo done'
        )
        output = remote.run(
            self.ssh,
            self.step(command, workdir="runs/deploy/r/work", returns={"probe/": "work/probe"}),
            self.out,
        )
        self.assertEqual(output, "done")
        self.assertEqual((self.out / "probe/value.txt").read_text(), "a b")
        self.assertEqual(oct((self.out / "probe/value.txt").stat().st_mode & 0o777), "0o600")
        self.assertTrue((self.home / "Narwhal-deploy/x/runs/deploy/r/work").is_dir())

    def test_a_step_of_the_host_image_runs_in_its_container(self):
        # A stand-in Docker daemon: the socket, and a `docker` that records each command and
        # runs the step's script as the container would.
        server = socket.socket(socket.AF_UNIX)
        server.bind(str(self.home / "docker.sock"))
        self.addCleanup(server.close)
        tools = self.home / "bin"
        tools.mkdir()
        (tools / "docker").write_text(
            f"""#!/bin/sh
printf '%s\\n' "$1" >> {self.home / "docker.log"}
test "$1" = run || exit 0
while test "$1" != sh; do shift; done
shift
exec sh "$@"
"""
        )
        (tools / "docker").chmod(0o700)
        container = remote.Container("sha256:" + "e" * 64, "Narwhal-deploy/x")
        with (
            patch.object(remote, "DOCKER_SOCKET", str(self.home / "docker.sock")),
            patch.dict(os.environ, {"PATH": f"{tools}:{os.environ['PATH']}"}),
        ):
            output = remote.run(
                self.ssh,
                self.step(
                    'printf %s "$ROLE_VALUE" > value.txt && echo done',
                    returns={"value.txt": "value.txt"},
                    container=container,
                ),
                self.out,
            )
        self.assertEqual(output, "done")
        self.assertEqual((self.out / "value.txt").read_text(), "a b")
        self.assertEqual((self.home / "docker.log").read_text().split(), ["run"])

    def test_a_failed_step_names_its_last_line_and_keeps_its_evidence(self):
        command = "{ echo evidence > kept.json; echo first; echo 'the probe failed'; exit 3; }"
        with self.assertRaises(remote.StepFailed) as caught:
            remote.run(
                self.ssh,
                self.step(
                    command,
                    returns={"kept.json": "kept.json", "absent.json": "nope"},
                    on_failure="echo cleaned > cleanup.txt",
                ),
                self.out,
            )
        self.assertIn("probe exited 3: the probe failed", str(caught.exception))
        self.assertEqual((self.out / "kept.json").read_text(), "evidence\n")
        self.assertFalse((self.out / "absent.json").exists())
        self.assertTrue((self.home / "Narwhal-deploy/x/cleanup.txt").exists())

    def test_a_failed_step_names_its_error_line_before_later_progress(self):
        command = "{ echo 'narwhal-profile: the fit failed' >&2; echo progress; exit 1; }"
        with self.assertRaises(remote.StepFailed) as caught:
            remote.run(self.ssh, self.step(command), self.out)
        self.assertIn("probe exited 1: narwhal-profile: the fit failed;", str(caught.exception))

    def test_a_step_refuses_an_existing_working_directory(self):
        (self.home / "Narwhal-deploy/x/runs/deploy/r/work").mkdir(parents=True)
        with self.assertRaises(RemoteError):
            remote.run(self.ssh, self.step("true", workdir="runs/deploy/r/work"), self.out)

    def test_returned_files_with_unsafe_names_are_refused(self):
        data = base64.b64encode(b"x").decode()
        for name in ("../escape", "/absolute", "a/../../b"):
            with self.assertRaisesRegex(ValueError, "unsafe name"):
                remote.files(f"narwhal-file {name} {data}")

    def test_an_upload_arrives_checked_and_refuses_an_existing_file(self):
        source = self.home / "fleet.json"
        source.write_text("{}")
        remote.upload(self.ssh, HOST, "profile", source, "dir/sub/fleet.json")
        self.assertEqual((self.home / "dir/sub/fleet.json").read_text(), "{}")
        with self.assertRaises(RemoteError):
            remote.upload(self.ssh, HOST, "profile", source, "dir/sub/fleet.json")

    def test_a_replacement_arrives_checked_over_the_file_before(self):
        source = self.home / "status.json"
        for text in ("{}", '{"run": 2}'):
            source.write_text(text)
            remote.replace(self.ssh, HOST, "deployment-status", source, "dir/status.json")
            self.assertEqual((self.home / "dir/status.json").read_text(), text)
        self.assertEqual(sorted(p.name for p in (self.home / "dir").iterdir()), ["status.json"])


class ContainerTests(unittest.TestCase):
    def test_auto_passes_the_accelerators_the_host_has(self):
        container = remote.Container("sha256:" + "e" * 64, "Narwhal-deploy/x", gpus="auto")
        text = remote.options(container)
        self.assertIn("if test -e /dev/kfd; then", text)
        self.assertIn('--device "$device"', text)
        self.assertIn('elif test -e /dev/nvidiactl; then set -- "$@" --gpus all; fi', text)

    def test_the_host_dev_number_comes_from_a_stat_format_every_coreutils_prints(self):
        text = remote.options(remote.Container("sha256:" + "e" * 64, "Narwhal-deploy/x"))
        self.assertIn('NARWHAL_HOST_DEV="$(stat -c %d /dev', text)
        self.assertNotIn("%Hd", text)

    def test_an_unknown_accelerator_kind_is_refused(self):
        with self.assertRaisesRegex(ValueError, "gpus must be one of cuda, rocm, auto"):
            remote.Container("sha256:" + "e" * 64, "Narwhal-deploy/x", gpus="tpu")

    def test_the_image_shell_stops_the_commands_in_flight_through_its_ssh(self):
        cancelled = []

        class Stopping:
            def cancel(self) -> None:
                cancelled.append(True)

        remote.ImageShell(Stopping(), lambda host: None).cancel()  # type: ignore[arg-type]
        self.assertEqual(cancelled, [True])


class SSHRunnerTests(unittest.TestCase):
    def setUp(self):
        self.runner = remote.SSHRunner(LocalSSH(Path(tempfile.mkdtemp())), HOST, "sidecar-start")

    def test_status_output_and_input_come_back_as_from_a_local_run(self):
        result = self.runner(["sh", "-c", "cat; echo out; echo err >&2; exit 4"], input="in\n")
        self.assertEqual(
            (result.returncode, result.stdout, result.stderr), (4, "in\nout\n", "err\n")
        )

    def test_a_missing_executable_exits_127(self):
        self.assertEqual(self.runner(["narwhal-no-such-command"]).returncode, 127)

    def test_the_input_never_follows_a_link_planted_at_its_file(self):
        # The input can hold a unit's credentials. The step creates its file new.
        # It refuses a link or file already at that path instead of writing through it.
        root = Path(tempfile.mkdtemp())
        folder = root / "input-folder"
        folder.mkdir(mode=0o700)
        elsewhere = root / "elsewhere"
        elsewhere.write_text("")
        (folder / "input").symlink_to(elsewhere)

        class Planted:
            def __init__(self, **kwargs):
                pass

            def __enter__(self):
                return str(folder)

            def __exit__(self, *exc):
                return False

        with (
            patch.object(remote.tempfile, "TemporaryDirectory", Planted),
            self.assertRaises(FileExistsError),
        ):
            self.runner(["sh", "-c", "cat"], input="credential\n")
        self.assertEqual(elsewhere.read_text(), "")


class _Router(http.server.BaseHTTPRequestHandler):
    states: ClassVar[dict[str, str]] = {}
    readmitted: ClassVar[list] = []
    bodies: ClassVar[list] = []

    def log_message(self, *args):
        pass

    def _send(self, status, body):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/lease":
            # A signature header with a character outside ASCII.
            self.send_response(200)
            self.send_header(SIGNATURE_HEADER, "\u00e9" * 64)
            self.send_header("content-length", "2")
            self.end_headers()
            self.wfile.write(b"{}")
        elif self.path == "/narwhal/lifecycle":
            self._send(200, {"engines": {k: {"state": v} for k, v in self.states.items()}})
        elif self.path == "/ready":
            self._send(503, {"status": "not_ready"})
        else:
            self._send(200, {"status": "ok"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        self.bodies.append((self.path, body))
        if self.path == "/narwhal/lifecycle/readmit":
            self.readmitted.append(body["engines"])
            for engine in body["engines"]:
                self.states[engine] = "active"
        self._send(200, {"ok": True})


class HostHTTPTests(unittest.TestCase):
    def setUp(self):
        _Router.states = {"n1": "active", "n2": "ejected"}
        _Router.readmitted = []
        _Router.bodies = []
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Router)
        threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        ).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def call(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = host_http.main(list(argv))
        return code, remote.files(out.getvalue()), err.getvalue()

    def test_witness_refuses_a_lease_whose_signature_is_not_ascii(self):
        with patch.dict(os.environ, {ROUTER_TOKEN_ENV: "a" * 64}):
            code, _, err = self.call("witness", self.base)
        self.assertEqual(code, 1)
        self.assertIn("without the witness's signature", err)

    def test_wait_passes_on_http_200_and_names_the_route_that_never_answers(self):
        self.assertEqual(self.call("wait", self.base + "/health", "2")[0], 0)
        code, _, err = self.call("wait", self.base + "/ready", "0.6")
        self.assertEqual(code, 1)
        self.assertIn(f"{HOST_CAUSE}{self.base}/ready did not answer HTTP 200", err)

    def test_responses_keep_every_route_and_fail_on_a_router_that_is_not_ready(self):
        code, files, err = self.call("responses", self.base, "--completion", '{"prompt": "x"}')
        self.assertEqual(code, 1)
        self.assertEqual(
            set(files),
            {
                "health.json",
                "ready.json",
                "state.json",
                "metrics.txt",
                "lifecycle.json",
                "completion.json",
            },
        )
        self.assertIn("/ready answered HTTP 503", err)
        self.assertEqual(_Router.bodies, [("/v1/completions", {"prompt": "x"})])


class RealRouter:
    """The router's FastAPI app on a loopback port, for readmission against its own lifecycle.

    The engines are not real, so the test replaces the readmission validation that probes them.
    The lifecycle states, the readmit route's rules and the lifecycle document are the router's.
    """

    def __init__(self, test: unittest.TestCase) -> None:
        folder = tempfile.TemporaryDirectory()
        test.addCleanup(folder.cleanup)
        root = Path(folder.name)
        cfg = fleet(root)
        cfg.state_path = root / "handoff.json"
        app = serving_app.create_app(cfg)
        self.router = app.state.router
        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=0, lifespan="off", log_level="error")
        )
        thread = threading.Thread(target=self.server.run, daemon=True)
        thread.start()
        test.addCleanup(thread.join, 10)
        test.addCleanup(setattr, self.server, "should_exit", True)
        deadline = time.monotonic() + 10
        while not self.server.started:
            if time.monotonic() > deadline:
                raise RuntimeError("the router did not start")
            time.sleep(0.05)
        port = self.server.servers[0].sockets[0].getsockname()[1]
        self.base = f"http://127.0.0.1:{port}"

    def drain(self, engines):
        with patch.object(
            serving_app,
            "capture_process_identities",
            new=AsyncMock(return_value=(dict.fromkeys(engines, 100.0), {})),
        ):
            response = httpx.post(
                self.base + "/narwhal/lifecycle/drain",
                json={"engines": engines},
                headers=CONTROL_HEADERS,
                timeout=10,
            )
        assert response.status_code == 200, response.text

    def drain_wave(self):
        engines = sorted(httpx.get(self.base + "/narwhal/lifecycle", timeout=10).json()["engines"])
        with patch.object(
            serving_app,
            "capture_process_identities",
            new=AsyncMock(return_value=(dict.fromkeys(engines, 100.0), {})),
        ):
            response = httpx.post(
                self.base + "/narwhal/lifecycle/drain",
                json={"wave": True},
                headers=CONTROL_HEADERS,
                timeout=10,
            )
        assert response.status_code == 200, response.text
        return engines


class ReadmissionTests(unittest.TestCase):
    def setUp(self):
        self.router = RealRouter(self)

    def readmit(self, *engines, seconds="3", validation=None):
        out, err = io.StringIO(), io.StringIO()
        validate = AsyncMock(side_effect=validation or self.passing)
        with (
            patch.object(serving_app, "validate_readmission", validate),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = host_http.main(["readmit", self.router.base, seconds, *engines])
        return code, remote.files(out.getvalue()), err.getvalue(), validate

    @staticmethod
    async def passing(router, engines, **kwargs):
        return ValidationOutcome(starts=dict.fromkeys(engines, 101.0))

    def test_a_held_engine_is_readmitted_alone_beside_one_recovery_returned(self):
        # Outside a wave the router holds one engine at a time.
        # Recovery already validated e3's restart and recorded its new process start.
        self.router.router.lifecycle.process_starts["e3"] = 101.0
        self.router.drain(["e0"])
        code, files, err, validate = self.readmit("e0=100.0", "e3=100.0")
        self.assertEqual(code, 0, err)
        self.assertEqual([call.args[1] for call in validate.call_args_list], [["e0"]])
        record = json.loads(files["readmission.json"])
        self.assertEqual([r["status"] for r in record["requests"]], [200])
        engines = record["lifecycle_after"]["engines"]
        self.assertTrue(all(engines[iid]["state"] == "active" for iid in ("e0", "e3")))
        self.assertEqual(self.router.router.lifecycle.process_starts, {"e0": 101.0, "e3": 101.0})

    def test_a_refused_readmission_fails_with_the_routers_reason(self):
        self.router.drain(["e0"])

        async def failing(router, engines, **kwargs):
            return ValidationOutcome(failures={"e0": ["fabric produce to e3 failed"]})

        code, files, err, _ = self.readmit("e0=100.0", validation=failing)
        self.assertEqual(code, 1)
        self.assertIn("the router refused to readmit e0 with HTTP 409", err)
        self.assertIn("readmission validation failed; fabric produce to e3 failed", err)
        self.assertEqual(json.loads(files["readmission.json"])["requests"][0]["status"], 409)

    def test_a_held_wave_the_run_restarted_whole_returns_as_one_set(self):
        engines = self.router.drain_wave()
        code, files, err, validate = self.readmit(*(f"{iid}=100.0" for iid in engines))
        self.assertEqual(code, 0, err)
        # One readmission for the whole wave.
        self.assertEqual([call.args[1] for call in validate.call_args_list], [engines])
        record = json.loads(files["readmission.json"])
        self.assertEqual([(r["wave"], r["status"]) for r in record["requests"]], [(engines, 200)])
        after = record["lifecycle_after"]
        self.assertFalse(after["wave"]["active"])
        self.assertTrue(all(after["engines"][iid]["state"] == "active" for iid in engines))

    def test_a_held_wave_waits_for_every_member_to_restart(self):
        first, *others = self.router.drain_wave()
        code, _, err, validate = self.readmit(*(f"{iid}=100.0" for iid in others))
        self.assertEqual(code, 1)
        self.assertIn(f"whose members {first} this run did not restart", err)
        validate.assert_not_awaited()

    def test_an_engine_the_router_has_not_seen_restart_is_not_counted_back(self):
        # Without a drain the router reports the engine active until its liveness sweep sees
        # the new process. It then holds the engine out of placement until recovery validates it.
        self.router.router.lifecycle.process_starts["e0"] = 100.0
        code, _, err, validate = self.readmit("e0=100.0", seconds="1")
        self.assertEqual(code, 1)
        self.assertIn("e0: the router has not yet seen its restarted process", err)
        self.router.router.scheduler.eject("e0", "process_identity")
        self.router.router.lifecycle.process_starts["e0"] = 101.0
        code, _, err, _ = self.readmit("e0=100.0", seconds="1")
        self.assertEqual(code, 1)
        self.assertIn("e0: active, out of placement", err)
        validate.assert_not_awaited()

    def test_an_engine_recovery_returned_on_its_new_process_is_back(self):
        self.router.router.lifecycle.process_starts["e0"] = 101.0
        code, _, err, validate = self.readmit("e0=100.0")
        self.assertEqual(code, 0, err)
        validate.assert_not_awaited()


class ReturnedFileTests(unittest.TestCase):
    def test_a_returned_file_is_private_from_its_creation(self):
        # Under a umask that leaves new files readable by others, the file must still never
        # be readable by them, not even before a later chmod.
        directory = Path(tempfile.mkdtemp())
        previous = os.umask(0o022)
        try:
            with patch.object(Path, "chmod", lambda *args, **kwargs: None):
                remote.write(directory, {"logs/host.log": b"engine output"})
        finally:
            os.umask(previous)
        path = directory / "logs/host.log"
        self.assertEqual(path.read_bytes(), b"engine output")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_a_returned_file_refuses_a_link_at_its_path(self):
        directory = Path(tempfile.mkdtemp())
        elsewhere = directory / "elsewhere"
        elsewhere.write_text("")
        (directory / "returned.json").symlink_to(elsewhere)
        with self.assertRaises(FileExistsError):
            remote.write(directory, {"returned.json": b"{}"})
        self.assertEqual(elsewhere.read_text(), "")


class DigestTests(unittest.TestCase):
    def test_returned_files_round_trip(self):
        data = os.urandom(64)
        line = f"narwhal-file a/b.bin {base64.b64encode(data).decode()}"
        self.assertEqual(
            hashlib.sha256(remote.files(line)["a/b.bin"]).digest(), hashlib.sha256(data).digest()
        )

    def test_a_compressed_file_arrives_whole_and_bounded(self):
        data = b"calibration attempt\n" * 50_000
        packed = base64.b64encode(gzip.compress(data, mtime=0)).decode()
        self.assertEqual(remote.files(f"{remote.FILE_GZ}c.json {packed}"), {"c.json": data})
        # The step refuses a stream that expands past the limit or carries more after it.
        with (
            patch.object(remote, "FILE_GZ_LIMIT", len(data) - 1),
            self.assertRaisesRegex(ValueError, "c.json in an unreadable form"),
        ):
            remote.files(f"{remote.FILE_GZ}c.json {packed}")
        trailing = base64.b64encode(gzip.compress(data) + b"x").decode()
        with self.assertRaisesRegex(ValueError, "unreadable form"):
            remote.files(f"{remote.FILE_GZ}c.json {trailing}")
        cut = base64.b64encode(gzip.compress(data)[:-8]).decode()
        with self.assertRaisesRegex(ValueError, "unreadable form"):
            remote.files(f"{remote.FILE_GZ}c.json {cut}")


if __name__ == "__main__":
    unittest.main()
