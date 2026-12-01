import contextlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from narwhal.deployment import native_engine, remote, supervision
from narwhal.deployment.supervision import (
    RUN_LABEL,
    STOP_GRACE_SECONDS,
    Containers,
    DockerContainer,
    IdentityMismatch,
    NotRestarted,
    ProcessGroup,
    ProcessGroups,
    ProcessSpec,
    SupervisionError,
    check_docker_host,
    identity_from_record,
    run_local,
    stop_timeout,
)

from .fixtures import process_group_with_worker

RUN = "0123456789abcdef0123456789abcdef"
NAME = f"narwhal-{RUN}-router"
BOOT = "boot-1"


class FakeDocker:
    """A Docker daemon's containers, reached through the `Runner` interface.

    `start` in an argument list creates the container `argv[1]` from the environment file
    `argv[2]`, as `remote.supervised_argv`'s command does. Other commands run on this host.
    """

    def __init__(self) -> None:
        self.containers: dict[str, dict] = {}
        self.calls: list[list[str]] = []
        self.serial = 0
        self.exits_at_once = False

    def create(self, name: str, run: str = RUN, environment: dict | None = None) -> str:
        self.serial += 1
        container_id = f"{self.serial:064x}"
        self.containers.pop(name, None)
        self.containers[name] = {
            "id": container_id,
            "image": "sha256:" + "e" * 64,
            "status": "exited" if self.exits_at_once else "running",
            "restarting": False,
            "started_at": f"2026-11-30T00:00:{self.serial:02d}.000000000Z",
            "restarts": 0,
            "run": run,
            "environment": environment or {},
        }
        return container_id

    def restart(self, name: str, *, by_policy: bool = True) -> None:
        container = self.containers[name]
        self.serial += 1
        container["started_at"] = f"2026-11-30T00:01:{self.serial:02d}.000000000Z"
        container["status"] = "running"
        # Docker counts the policy's restarts. A start by hand sets the count back to 0.
        container["restarts"] = container["restarts"] + 1 if by_policy else 0

    def by_id(self, container_id: str) -> tuple[str, dict] | None:
        for name, container in self.containers.items():
            if container["id"] == container_id or name == container_id:
                return name, container
        return None

    def __call__(self, argv, *, input=None):
        argv = list(argv)
        self.calls.append(argv)
        done = lambda code=0, out="", err="": subprocess.CompletedProcess(argv, code, out, err)
        if argv[0] == "start":
            name, path = argv[1], argv[2]
            environment = dict(
                line.split("=", 1) for line in Path(path).read_text().splitlines() if line
            )
            return done(out=self.create(name, environment=environment) + "\n")
        if argv[0] != "docker":
            return run_local(argv, input=input)
        verb, target = argv[1], argv[-1]
        found = self.by_id(target)
        if verb == "inspect":
            if found is None:
                return done(1, err=f"Error: No such container: {target}")
            _, c = found
            if argv[2] == "--type":
                fields = [
                    c["id"],
                    c["image"],
                    c["status"],
                    str(c["status"] == "running").lower(),
                    str(c["restarting"]).lower(),
                    c["started_at"],
                    str(c["restarts"]),
                    c["run"],
                ]
                return done(out="\n".join(fields) + "\n")
            return done(out=str(c["status"] == "running").lower() + "\n")
        if verb == "stop":
            if found is None:
                return done(1, err=f"Error: No such container: {target}")
            found[1]["status"] = "exited"
            return done(out=target + "\n")
        if verb == "rm":
            if found is None:
                return done(1, err=f"Error: No such container: {target}")
            if found[1]["status"] == "running":
                return done(1, err="cannot remove a running container")
            del self.containers[found[0]]
            return done(out=target + "\n")
        if verb == "info":
            return done(out="[]\n")
        raise AssertionError(f"unexpected docker command {argv}")


class ContainerTests(unittest.TestCase):
    def setUp(self):
        self.docker = FakeDocker()
        self.containers = Containers(RUN, self.docker)
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.directory)], check=False))

    def spec(self, name: str = "router", **environment: str) -> tuple[ProcessSpec, str]:
        path = str(self.directory / f"{name}.env")
        argv = ("start", self.containers.name(name), path)
        spec = ProcessSpec(
            name, argv, self.directory, self.directory / f"{name}.log", environment, 25
        )
        return spec, path

    def start(self, name: str = "router", **environment: str) -> DockerContainer:
        spec, path = self.spec(name, **environment)
        return self.containers.start(spec, environment_file=path)

    def test_start_records_the_container_its_image_and_its_start(self):
        started = self.start()
        container = self.docker.containers[NAME]
        self.assertEqual(
            started,
            DockerContainer(NAME, container["id"], container["image"], container["started_at"], 0),
        )

    def test_the_environment_reaches_the_container_through_a_private_file_it_removes(self):
        modes = []
        real = self.docker.__call__

        def watch(argv, *, input=None):
            if argv[0] == "start":
                modes.append(stat.S_IMODE(os.stat(argv[2]).st_mode))
            return real(argv, input=input)

        self.containers.runner = watch
        spec, path = self.spec(TOKEN="s3cret value")
        self.containers.start(spec, environment_file=path)
        environment = self.docker.containers[NAME]["environment"]
        self.assertEqual(environment["TOKEN"], "s3cret value")
        self.assertEqual(environment[supervision.CONTAINER_ENV], NAME)
        self.assertEqual(modes, [0o600])
        self.assertFalse(Path(path).exists())
        self.assertFalse(any("s3cret" in " ".join(call) for call in self.docker.calls))

    def test_a_failed_start_still_removes_the_environment_file(self):
        def failing(argv, *, input=None):
            if argv[0] == "start":
                return subprocess.CompletedProcess(argv, 125, "", "docker: no such image")
            return self.docker(argv, input=input)

        self.containers.runner = failing
        spec, path = self.spec(TOKEN="x")
        with self.assertRaisesRegex(SupervisionError, "no such image"):
            self.containers.start(spec, environment_file=path)
        self.assertFalse(Path(path).exists())

    def test_start_removes_a_container_that_exits_at_once(self):
        self.docker.exits_at_once = True
        with self.assertRaisesRegex(SupervisionError, f"docker logs {NAME}"):
            self.start()
        self.assertNotIn(NAME, self.docker.containers)

    def test_check_finds_the_recorded_container_running(self):
        started = self.start()
        self.assertEqual(self.containers.check(started).state, "running")

    def test_an_automatic_restart_is_confirmed_only_after_the_functional_check(self):
        started = self.start()
        self.docker.restart(NAME)
        observation = self.containers.check(started)
        self.assertEqual(observation.state, "restarted")
        self.assertIn("1 automatic restarts", observation.detail)
        checked = []
        current = self.containers.confirm(started, checked.append)
        self.assertEqual(checked, [current])
        self.assertEqual(current.restarts, 1)
        self.assertNotEqual(current.started_at, started.started_at)
        self.assertEqual(self.containers.check(current).state, "running")

    def test_a_restart_by_hand_is_adopted_once_its_check_passes(self):
        started = self.start()
        self.docker.restart(NAME, by_policy=False)
        observation = self.containers.check(started)
        self.assertIn("restarted by hand", observation.detail)
        self.assertEqual(self.containers.confirm(started, lambda _: None).restarts, 0)

    def test_a_restart_that_fails_its_check_is_not_recorded(self):
        started = self.start()
        self.docker.restart(NAME)

        def fails(_):
            raise RuntimeError("health 503")

        with self.assertRaisesRegex(RuntimeError, "health 503"):
            self.containers.confirm(started, fails)

    def test_a_restarting_container_is_pending_and_cannot_be_confirmed(self):
        started = self.start()
        self.docker.containers[NAME]["restarting"] = True
        self.assertEqual(self.containers.check(started).state, "pending")
        with self.assertRaises(NotRestarted):
            self.containers.confirm(started, lambda _: None)

    def test_an_exited_container_is_stopped_and_names_its_logs(self):
        started = self.start()
        self.docker.containers[NAME]["status"] = "exited"
        observation = self.containers.check(started)
        self.assertEqual(observation.state, "stopped")
        self.assertIn(f"docker logs {NAME}", observation.detail)

    def test_a_container_started_again_under_the_name_is_a_mismatch_and_stays(self):
        started = self.start()
        self.docker.create(NAME)
        self.assertEqual(self.containers.check(started).state, "mismatch")
        with self.assertRaises(IdentityMismatch):
            self.containers.stop(started)
        self.assertEqual(self.docker.containers[NAME]["status"], "running")

    def test_a_restart_count_below_the_record_without_a_new_start_is_a_mismatch(self):
        started = self.start()
        self.docker.restart(NAME)
        current = self.containers.confirm(started, lambda _: None)
        self.docker.containers[NAME]["restarts"] = 0
        self.assertEqual(self.containers.check(current).state, "mismatch")

    def test_a_restart_by_hand_after_a_recorded_automatic_restart_is_the_same_container(self):
        started = self.start()
        self.docker.restart(NAME)
        current = self.containers.confirm(started, lambda _: None)
        self.docker.restart(NAME, by_policy=False)
        observation = self.containers.check(current)
        self.assertEqual(observation.state, "restarted")
        self.assertIn("restarted by hand", observation.detail)
        again = self.containers.confirm(current, lambda _: None)
        self.assertEqual((again.container_id, again.restarts), (started.container_id, 0))
        self.assertEqual(self.containers.check(again).state, "running")
        # The stop of `down` takes it for the recorded container.
        self.assertTrue(self.containers.stop(current))

    def test_stop_stops_and_removes_the_recorded_container_by_its_id(self):
        started = self.start()
        self.assertTrue(self.containers.stop(started))
        self.assertNotIn(NAME, self.docker.containers)
        stops = [call for call in self.docker.calls if call[:2] == ["docker", "stop"]]
        self.assertEqual(stops, [["docker", "stop", started.container_id]])

    def test_stop_removes_a_container_that_already_exited(self):
        started = self.start()
        self.docker.containers[NAME]["status"] = "exited"
        self.assertFalse(self.containers.stop(started))
        self.assertNotIn(NAME, self.docker.containers)

    def test_stop_of_a_removed_container_does_nothing(self):
        started = self.start()
        del self.docker.containers[NAME]
        self.assertFalse(self.containers.stop(started))

    def test_discard_removes_an_unrecorded_container_of_this_run_only(self):
        self.docker.create(NAME)
        self.assertTrue(self.containers.discard("router"))
        self.assertNotIn(NAME, self.docker.containers)
        self.assertFalse(self.containers.discard("router"))
        self.docker.create(NAME, run="f" * 32)
        self.assertFalse(self.containers.discard("router"))
        self.assertIn(NAME, self.docker.containers)

    def test_a_container_of_another_run_is_refused(self):
        started = self.start()
        other = DockerContainer(
            f"narwhal-{'f' * 32}-router", started.container_id, started.image_id, "t", 0
        )
        with self.assertRaisesRegex(SupervisionError, "does not belong to run"):
            self.containers.check(other)

    def test_names_and_run_ids_fit_a_container_name(self):
        with self.assertRaises(ValueError):
            Containers("not-a-run-id", self.docker)
        with self.assertRaises(ValueError):
            self.containers.name("Router_1")
        self.assertEqual(self.containers.name("sidecar-1"), f"narwhal-{RUN}-sidecar-1")

    def test_a_stop_timeout_covers_the_drain_and_the_grace(self):
        self.assertEqual(stop_timeout(0), STOP_GRACE_SECONDS)
        self.assertEqual(stop_timeout(29.2), 30 + STOP_GRACE_SECONDS)
        for drain in (-1, float("nan"), float("inf")):
            with self.subTest(drain=drain), self.assertRaises(ValueError):
                stop_timeout(drain)


class SupervisedCommandTests(unittest.TestCase):
    def test_the_command_replaces_the_container_and_runs_it_detached_under_the_policy(self):
        container = remote.Container("sha256:" + "e" * 64, "Narwhal-deploy/x")
        argv = remote.supervised_argv(
            container, NAME, RUN, ("narwhal-serve", "--port", "8000"), "/home/u", "/srv/r.env", 25
        )
        script = argv[2]
        self.assertEqual(argv[:2], ("/bin/sh", "-c"))
        self.assertLess(script.index(f"docker stop {NAME}"), script.index("exec docker run"))
        self.assertLess(script.index(f"docker rm --force {NAME}"), script.index("exec docker run"))
        for option in (
            "--detach",
            "--init",
            "--pull never",
            "--restart on-failure",
            "--stop-timeout 25",
            f"--name {NAME}",
            f"--label {RUN_LABEL}={RUN}",
            "--env-file /srv/r.env",
        ):
            self.assertIn(option, script)
        self.assertTrue(script.endswith("sha256:" + "e" * 64 + " narwhal-serve --port 8000"))


class IdentityRecordTests(unittest.TestCase):
    container = DockerContainer(NAME, "a" * 64, "sha256:" + "e" * 64, "2026-11-30T00:00:01Z", 2)

    def test_records_round_trip(self):
        for identity in (ProcessGroup(10, BOOT, 20), self.container):
            self.assertEqual(identity_from_record(identity.record()), identity)

    def test_malformed_records_are_refused(self):
        record = self.container.record()
        for change in (
            {"kind": "systemd-unit"},
            {"container_id": ""},
            {"started_at": ""},
            {"restarts": "1"},
            {"restarts": -1},
        ):
            with self.subTest(change=change), self.assertRaises(SupervisionError):
                identity_from_record({**record, **change})


class DockerHostCheckTests(unittest.TestCase):
    @staticmethod
    def runner(code: int, out: str = "", err: str = ""):
        return lambda argv, *, input=None: subprocess.CompletedProcess(argv, code, out, err)

    def test_a_ready_host_reports_nothing(self):
        self.assertEqual(check_docker_host(self.runner(0, '["name=seccomp,profile=builtin"]')), [])

    def test_each_problem_is_named(self):
        self.assertIn("not installed", check_docker_host(self.runner(127))[0])
        unreachable = check_docker_host(self.runner(1, err="permission denied"))
        self.assertIn("add it to the docker group", unreachable[0])
        rootless = check_docker_host(self.runner(0, '["name=rootless","name=userns"]'))
        self.assertEqual(len(rootless), 2)

    def test_the_local_runner_reports_a_missing_executable_as_a_shell_does(self):
        result = run_local(["narwhal-no-such-command", "--version"])
        self.assertEqual(result.returncode, 127)


class ProcessGroupTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)
        self.supervisor = ProcessGroups(grace_seconds=0.05)

    def spec(self, script, **environment):
        return ProcessSpec(
            name="sidecar-1",
            argv=(sys.executable, "-c", script),
            cwd=self.directory,
            log=self.directory / "sidecar-1.log",
            environment=environment,
        )

    def start(self, script="import time; time.sleep(60)", **environment):
        identity = self.supervisor.start(self.spec(script, **environment))
        self.addCleanup(self.reap, identity)
        return identity

    def reap(self, identity):
        if native_engine.group_members(identity.leader()):
            native_engine.terminate(identity.leader(), grace_seconds=0.05)
        with contextlib.suppress(ChildProcessError):
            os.waitpid(identity.pid, 0)

    def test_start_records_the_native_identity_of_a_detached_group(self):
        identity = self.start()
        self.assertEqual(identity.leader(), native_engine.process_identity(identity.pid))
        self.assertEqual(os.getsid(identity.pid), identity.pid)
        observation = self.supervisor.check(identity)
        self.assertEqual((observation.state, observation.identity), ("running", identity))

    def test_start_runs_in_the_directory_with_the_environment_and_a_fresh_private_log(self):
        script = "import os; print(os.getcwd(), os.environ['NARWHAL_CHECK'], flush=True)"
        log = self.directory / "sidecar-1.log"
        log.write_text("earlier\n")
        identity = self.start(script, NARWHAL_CHECK="value")
        deadline = time.monotonic() + 5
        while "value" not in log.read_text() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(log.read_text(), f"{self.directory} value\n")
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
        self.reap(identity)
        self.assertEqual(self.supervisor.check(identity).state, "stopped")

    def test_start_raises_the_error_of_a_missing_executable(self):
        spec = ProcessSpec(
            "sidecar-1", ("/nonexistent/python",), self.directory, self.directory / "log"
        )
        with self.assertRaises(FileNotFoundError):
            self.supervisor.start(spec)

    def test_start_stops_a_group_whose_identity_cannot_be_read(self):
        started = []
        real = subprocess.Popen

        def popen(*args, **kwargs):
            started.append(real(*args, **kwargs))
            return started[-1]

        with (
            patch("narwhal.deployment.supervision.subprocess.Popen", side_effect=popen),
            patch.object(native_engine, "process_identity", side_effect=ValueError("exited")),
            self.assertRaisesRegex(ValueError, "exited"),
        ):
            self.supervisor.start(self.spec("import time; time.sleep(60)"))
        self.assertIsNotNone(started[0].wait(timeout=5))
        record = json.loads((self.directory / "sidecar-1-spawn.stage.json").read_text())
        self.assertEqual(
            (record["stage"], record["pid"], record["status"]),
            ("sidecar-1", started[0].pid, "cancelled"),
        )
        self.assertEqual(record["cleanup"]["surviving_processes"], {})

    def test_stop_signals_the_matching_group_only_once(self):
        identity = self.start()
        self.assertTrue(self.supervisor.stop(identity))
        self.assertEqual(native_engine.group_members(identity.leader()), {})
        self.assertEqual(self.supervisor.check(identity).state, "stopped")
        self.assertFalse(self.supervisor.stop(identity))

    def test_a_stale_record_leaves_a_reused_pid_alone(self):
        identity = self.start()
        stale = ProcessGroup(identity.pid, identity.boot_id, identity.start_ticks + 1)
        self.assertEqual(self.supervisor.check(stale).state, "stopped")
        self.assertFalse(self.supervisor.stop(stale))
        self.assertTrue(native_engine.owns_process(identity.leader()))
        with self.assertRaisesRegex(SupervisionError, "not running"):
            self.supervisor.confirm(stale, self.fail)

    def test_a_group_that_lost_its_leader_is_refused(self):
        with process_group_with_worker() as (leader, worker):
            identity = ProcessGroup(**native_engine.process_identity(leader.pid))
            leader.terminate()
            leader.wait(timeout=5)
            observation = self.supervisor.check(identity)
            self.assertEqual(observation.state, "mismatch")
            self.assertIn(str(worker), observation.detail)
            with self.assertRaises(IdentityMismatch):
                self.supervisor.stop(identity)
            os.kill(worker, 0)

    def test_confirm_keeps_a_running_group(self):
        identity = self.start()
        self.assertIs(self.supervisor.confirm(identity, self.fail), identity)


if __name__ == "__main__":
    unittest.main()
