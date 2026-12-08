"""Tests for the supervision of Docker containers and process groups."""

from __future__ import annotations

import math
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from narwhal.deployment.pipeline.supervision import (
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

RUN_ID = "f" * 32
NAME = f"narwhal-{RUN_ID}-router"


def done(code=0, stdout="", stderr=""):
    """Completed process with an exit code and output."""
    return subprocess.CompletedProcess([], code, stdout, stderr)


class Docker:
    """Fake Docker command runner over a table of containers."""

    def __init__(self):
        self.containers = {}
        self.calls = []
        self.refused = set()
        self.inputs = []
        self.started = {}

    def add(self, name, **state):
        """Add a running container of this run, with the given state changes."""
        self.containers[name] = {
            "id": "c" * 64,
            "image": "sha256:image",
            "status": "running",
            "running": True,
            "restarting": False,
            "started": "2026-01-01T00:00:00Z",
            "restarts": 0,
            "run": RUN_ID,
            **state,
        }

    def find(self, target):
        """Container with a name or an ID."""
        found = self.containers.get(target)
        return found or next((c for c in self.containers.values() if c["id"] == target), None)

    def __call__(self, argv, *, input=None):
        """Answer a Docker command from the table of containers."""
        argv = list(argv)
        self.calls.append(argv)
        if input is not None:
            self.inputs.append(input)
        verb = argv[1] if argv[0] == "docker" else argv[0]
        if verb in self.refused:
            return done(1, stderr=f"{verb} refused")
        if verb == "inspect":
            found = self.find(argv[-1])
            if found is None:
                return done(1, stderr="Error: No such container")
            if "--type" not in argv:
                return done(0, "true" if found["running"] else "false")
            fields = ("id", "image", "status", "running", "restarting", "started", "restarts")
            values = [
                str(found[name]).lower() if name in ("running", "restarting") else str(found[name])
                for name in fields
            ]
            return done(0, "\n".join([*values, found["run"]]) + "\n")
        if verb == "stop":
            self.find(argv[-1]).update(running=False, status="exited")
        if verb == "start":
            self.find(argv[-1]).update(running=True, status="running", started="resumed")
        if verb == "rm" and argv[1] == "rm":
            name = next(n for n, c in self.containers.items() if c["id"] == argv[-1])
            del self.containers[name]
        if verb == "run":
            name = argv[argv.index("--name") + 1]
            self.add(name, **self.started)
            return done(0, self.containers[name]["id"] + "\n")
        return done()


@pytest.fixture
def docker():
    """Fake Docker with no containers."""
    return Docker()


@pytest.fixture
def containers(docker):
    """Container supervisor of the test run over the fake Docker."""
    return Containers(RUN_ID, runner=docker)


@pytest.fixture
def recorded():
    """Recorded identity of the router container with one restart."""
    return DockerContainer(NAME, "c" * 64, "sha256:image", "2026-01-01T00:00:00Z", 1)


def spec(tmp_path, **fields):
    """Process spec of the router container."""
    values = {
        "name": "router",
        "argv": ("docker", "run", "-d", "--name", NAME, "image"),
        "cwd": tmp_path,
        "log": tmp_path / "router.log",
        **fields,
    }
    return ProcessSpec(**values)


@pytest.mark.parametrize(("drain", "seconds"), [(0, STOP_GRACE_SECONDS), (2.5, 13)])
def test_stop_timeout_adds_the_whole_drain_to_the_grace(drain, seconds):
    assert stop_timeout(drain) == seconds


@pytest.mark.parametrize("drain", [-1.0, math.nan, math.inf])
def test_stop_timeout_refuses_a_drain_that_is_negative_or_infinite(drain):
    with pytest.raises(ValueError, match="finite and nonnegative"):
        stop_timeout(drain)


@pytest.mark.parametrize(
    ("fields", "match"),
    [
        ({"name": "Router"}, "process name 'Router'"),
        ({"argv": ()}, "command is empty"),
        ({"cwd": Path("relative")}, "need absolute paths"),
        ({"environment": {"1KEY": "v"}}, "invalid environment variable name"),
        ({"environment": {"KEY": "a\nb"}}, "must fit one line"),
        ({"stop_timeout_s": 0}, "stop timeout must be whole seconds"),
        ({"stop_timeout_s": 1.5}, "stop timeout must be whole seconds"),
    ],
)
def test_process_spec_refuses_an_invalid_field(tmp_path, fields, match):
    with pytest.raises(ValueError, match=match):
        spec(tmp_path, **fields)


@pytest.mark.parametrize(
    "identity",
    [ProcessGroup(42, "boot", 7), DockerContainer(NAME, "c" * 64, "sha256:i", "t", 0)],
    ids=["group", "container"],
)
def test_identity_from_record_reads_what_record_wrote(identity):
    assert identity_from_record(identity.record()) == identity


@pytest.mark.parametrize(
    ("record", "match"),
    [
        ({"kind": "vm"}, "unknown supervised process kind 'vm'"),
        ({"kind": "process-group", "pid": 0, "boot_id": "b", "start_ticks": 1}, "pid >= 1"),
        ({"kind": "process-group", "pid": 1, "boot_id": " ", "start_ticks": 1}, "boot_id"),
        ({"kind": "container", "container": "n"}, "container_id"),
    ],
)
def test_identity_from_record_refuses_missing_or_mistyped_fields(record, match):
    with pytest.raises(SupervisionError, match=match):
        identity_from_record(record)


def test_containers_refuse_a_run_id_that_is_not_32_hex_characters():
    with pytest.raises(ValueError, match="run ID"):
        Containers("run-1")


def test_containers_name_each_process_after_the_run(containers):
    assert containers.name("router") == NAME


def test_containers_refuse_an_invalid_process_name(containers):
    with pytest.raises(ValueError, match="process name 'Router'"):
        containers.name("Router")


def test_start_returns_the_identity_of_the_container_it_started(tmp_path, containers):
    identity = containers.start(spec(tmp_path))

    assert identity == DockerContainer(NAME, "c" * 64, "sha256:image", "2026-01-01T00:00:00Z", 0)


def test_start_writes_and_removes_a_private_environment_file(tmp_path, docker, containers):
    containers.start(spec(tmp_path, environment={"TOKEN": "t"}), environment_file="/env/router")

    assert docker.inputs == [f"NARWHAL_SUPERVISOR_CONTAINER={NAME}\nTOKEN=t\n"]
    assert docker.calls[-2] == ["rm", "-f", "--", "/env/router"]


def test_start_keeps_credentials_out_of_the_environment_file_and_writes_each_to_a_file(
    tmp_path, docker, containers
):
    process = spec(tmp_path, environment={"PORT": "8000"}, credentials={"ROUTER_TOKEN": "t"})

    containers.start(process, environment_file="/env/router", credential_directory="/creds")

    assert docker.inputs == ["t", f"NARWHAL_SUPERVISOR_CONTAINER={NAME}\nPORT=8000\n"]
    assert docker.calls[0][-1] == "/creds"
    assert docker.calls[1][-1] == "/creds/ROUTER_TOKEN"
    assert docker.calls[-2] == ["rm", "-f", "--", "/env/router"]
    assert ["rm", "-f", "--", "/creds/ROUTER_TOKEN"] not in docker.calls


def test_start_refuses_credentials_without_their_directory(tmp_path, containers):
    with pytest.raises(SupervisionError, match="directory of its credentials"):
        containers.start(spec(tmp_path, credentials={"ROUTER_TOKEN": "t"}))


def test_start_keeps_the_container_whose_logs_its_error_names(tmp_path, docker, containers):
    docker.started = {"status": "restarting", "restarting": True, "restarts": 1}

    with pytest.raises(SupervisionError, match=f"docker logs {NAME} holds its output"):
        containers.start(spec(tmp_path))
    assert not docker.containers[NAME]["running"]


def test_start_refuses_a_container_that_another_start_replaced(tmp_path, docker, containers):
    docker.add(NAME, id="d" * 64)

    with pytest.raises(SupervisionError, match="not the container this start created"):
        containers.start(spec(tmp_path, argv=("docker", "create", "image")))


def test_start_reports_a_refused_environment_file(tmp_path, docker, containers):
    docker.refused.add("sh")

    with pytest.raises(SupervisionError, match="could not create /env/router: sh refused"):
        containers.start(spec(tmp_path), environment_file="/env/router")


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        pytest.param(None, "stopped", id="missing"),
        pytest.param({"id": "d" * 64}, "mismatch", id="other-container"),
        pytest.param({"run": "e" * 32}, "mismatch", id="other-run"),
        pytest.param({"restarts": 0, "started": "2026-01-01T00:00:00Z"}, "mismatch", id="fewer"),
        pytest.param({"restarting": True, "restarts": 1}, "pending", id="restarting"),
        pytest.param({"running": False, "restarts": 1, "status": "exited"}, "stopped", id="exited"),
        pytest.param({"restarts": 1}, "running", id="running"),
        pytest.param({"restarts": 3, "started": "later"}, "restarted", id="restarted"),
        pytest.param({"restarts": 0, "started": "later"}, "restarted", id="by-hand"),
    ],
)
def test_check_compares_the_recorded_container_with_what_runs(
    docker, containers, recorded, state, expected
):
    if state is not None:
        docker.add(NAME, **state)

    assert containers.check(recorded).state == expected


def test_check_of_a_restarted_container_returns_its_new_identity(docker, containers, recorded):
    docker.add(NAME, restarts=3, started="later")

    observation = containers.check(recorded)

    assert observation.identity == replace(recorded, started_at="later", restarts=3)
    assert "2 automatic restarts" in observation.detail


def test_check_refuses_a_container_of_another_run(containers, recorded):
    with pytest.raises(SupervisionError, match="does not belong to run"):
        containers.check(replace(recorded, container="narwhal-other-router"))


@pytest.mark.parametrize(
    ("answer", "match"),
    [
        pytest.param(done(1, stderr="permission denied"), "could not read", id="refused"),
        pytest.param(
            done(1, stderr="dial unix /var/run/docker.sock: connect: no such file or directory"),
            "could not read",
            id="no-socket",
        ),
        pytest.param(done(0, "a\nb\n"), "in 2 fields, not 8", id="fields"),
        pytest.param(done(0, "a\nb\nc\nd\ne\nf\nmany\nr\n"), "with invalid literal", id="count"),
    ],
)
def test_check_refuses_an_unreadable_inspection(recorded, answer, match):
    containers = Containers(RUN_ID, runner=lambda argv, input=None: answer)

    with pytest.raises(SupervisionError, match=match):
        containers.check(recorded)


@pytest.mark.parametrize(("running", "stopped"), [(True, True), (False, False)])
def test_stop_removes_the_container_and_says_whether_it_ran(
    docker, containers, recorded, running, stopped
):
    docker.add(NAME, restarts=1, running=running, status="running" if running else "exited")

    assert containers.stop(recorded) is stopped
    assert docker.containers == {}


def test_stop_refuses_a_container_that_another_start_replaced(docker, containers, recorded):
    docker.add(NAME, id="d" * 64)

    with pytest.raises(IdentityMismatch):
        containers.stop(recorded)
    assert NAME in docker.containers


def test_stop_reports_a_container_docker_could_not_stop(docker, containers, recorded):
    docker.add(NAME, restarts=1)
    docker.refused.add("stop")

    with pytest.raises(SupervisionError, match="could not stop"):
        containers.stop(recorded)


def test_confirm_returns_the_recorded_identity_of_a_running_container(docker, containers, recorded):
    docker.add(NAME, restarts=1)

    assert containers.confirm(recorded, verify=print) == recorded


def test_confirm_returns_the_new_identity_after_its_check_passes(docker, containers, recorded):
    docker.add(NAME, restarts=2, started="later")
    verified = []

    identity = containers.confirm(recorded, verify=verified.append)

    assert verified == [identity]
    assert identity.started_at == "later"


def test_confirm_refuses_a_container_that_stopped_during_its_check(docker, containers, recorded):
    docker.add(NAME, restarts=2, started="later")

    def stop(identity):
        docker.containers[NAME].update(running=False, status="exited")

    with pytest.raises(SupervisionError, match="after its check"):
        containers.confirm(recorded, verify=stop)


def test_confirm_reports_a_gone_container(containers, recorded):
    with pytest.raises(NotRestarted) as raised:
        containers.confirm(recorded, verify=print)

    assert raised.value.gone


@pytest.mark.parametrize(("run", "discarded"), [(RUN_ID, True), ("e" * 32, False)])
def test_discard_removes_only_a_container_of_this_run(docker, containers, run, discarded):
    docker.add(NAME, run=run)

    assert containers.discard("router") is discarded
    assert (NAME in docker.containers) is not discarded


def test_halt_keeps_the_container_that_resume_starts_again(docker, containers):
    docker.add(NAME)

    halted = containers.halt("router")

    assert halted == "c" * 64
    assert not containers.running("router")
    assert containers.resume("router", halted)
    assert containers.running("router")
    assert docker.containers[NAME]["started"] == "resumed"


def test_halt_leaves_a_container_of_another_run(docker, containers):
    docker.add(NAME, run="e" * 32)

    assert containers.halt("router") is None
    assert docker.containers[NAME]["running"]


def test_resume_and_remove_leave_a_container_started_after_the_halt(docker, containers):
    docker.add(NAME)
    halted = containers.halt("router")
    assert halted is not None
    docker.containers[NAME].update(id="d" * 64, running=True, status="running")

    assert not containers.resume("router", halted)
    assert not containers.remove("router", halted)
    assert docker.containers[NAME]["id"] == "d" * 64


def test_remove_deletes_the_halted_container(docker, containers):
    docker.add(NAME)
    halted = containers.halt("router")
    assert halted is not None

    assert containers.remove("router", halted)
    assert NAME not in docker.containers


@pytest.mark.parametrize(
    ("answer", "problems"),
    [
        pytest.param(done(127), ["docker is not installed"], id="missing"),
        pytest.param(done(1, stderr="denied"), ["the user cannot reach"], id="denied"),
        pytest.param(done(0, '["name=rootless"]'), ["Docker runs rootless"], id="rootless"),
        pytest.param(done(0, '["name=userns"]'), ["Docker remaps user namespaces"], id="userns"),
        pytest.param(done(0, '["name=seccomp"]'), [], id="ready"),
    ],
)
def test_check_docker_host_names_what_keeps_it_from_supervising(answer, problems):
    found = check_docker_host(lambda argv, input=None: answer)

    assert len(found) == len(problems)
    assert [
        problem[: len(expected)] for problem, expected in zip(found, problems, strict=True)
    ] == problems


def test_run_local_reports_a_missing_executable_as_exit_127():
    assert run_local(["narwhal-no-such-command"]).returncode == 127


def test_process_groups_find_a_recorded_group_gone():
    assert ProcessGroups().check(ProcessGroup(2**22 + 1, "earlier-boot", 1)).state == "stopped"


@pytest.mark.slow
def test_process_groups_start_check_and_stop_a_detached_group(tmp_path):
    groups = ProcessGroups(grace_seconds=2)
    process = spec(tmp_path, argv=(sys.executable, "-c", "import time; time.sleep(30)"))

    identity = groups.start(process)

    assert groups.check(identity).state == "running"
    assert groups.stop(identity) is True
    assert groups.check(identity).state == "stopped"
