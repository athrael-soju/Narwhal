"""Tests for the host scripts and the steps run over SSH."""

from __future__ import annotations

import base64
import gzip
import shlex
import shutil
import subprocess

import pytest

from narwhal.deployment import credential_files, remote
from narwhal.deployment.remote import Container, Step
from narwhal.deployment.spec.hosts import Host
from narwhal.deployment.ssh.target.deployment import host_http

IMAGE = "sha256:" + "c" * 64
HOST = Host("engine-1", "NARWHAL_HOST_1", None, ("engine-1",))
CREDENTIALS = "/home/u/narwhal/runs/deployment/credentials"
ENVIRONMENTS = "/home/u/narwhal/runs/deployment/env"
LAUNCHES = "/home/u/narwhal/runs/deploy/run-7/stages/engine-prepare"


@pytest.mark.parametrize(
    ("fields", "named"),
    [
        ({"image": "narwhal-host:latest"}, "image ID"),
        ({"gpus": "metal"}, "metal"),
        ({"paths": ("relative",)}, "relative"),
        ({"writable": ("/a:/b",)}, "/a:/b"),
        ({"paths": ("/a,b",)}, "/a,b"),
    ],
    ids=["tag", "gpus", "relative", "colon", "comma"],
)
def test_container_rejects_a_field_docker_cannot_take_safely(fields, named):
    with pytest.raises(ValueError, match=named):
        Container(**{"image": IMAGE, "remote_dir": "narwhal", **fields})


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"gpus": "cuda"}, "--gpus all"),
        ({"gpus": "rocm"}, "/dev/kfd"),
        ({"gpus": "auto"}, "/dev/nvidiactl"),
        ({"rdma": True}, "--cap-add IPC_LOCK"),
        ({"pid_host": True}, "--pid host"),
        ({"events": True}, "/tmp/narwhal-"),
        ({"passed": ("HF_TOKEN",)}, "-e HF_TOKEN"),
        ({"paths": ("/models",)}, "-v /models:/models:ro"),
        ({"writable": ("/cache",)}, "-v /cache:/cache;"),
    ],
    ids=["cuda", "rocm", "auto", "rdma", "pid-host", "events", "passed", "read-only", "writable"],
)
def test_options_give_docker_the_access_each_field_asks_for(fields, expected):
    text = remote.options(Container(IMAGE, "narwhal", **fields))

    assert expected in text
    assert "--userns host" in text


def test_detached_starts_the_argv_in_a_named_container():
    text = remote.detached(Container(IMAGE, "narwhal"), "narwhal-fabric-1", ["iperf3", "-s"])

    assert f'--name narwhal-fabric-1 -w "$root" "$@" {IMAGE} iperf3 -s' in text


def test_detached_refuses_a_name_outside_narwhal():
    with pytest.raises(ValueError, match="other"):
        remote.detached(Container(IMAGE, "narwhal"), "other", ["true"])


def supervised(argv: list[str], exposed: tuple[str, ...] = ()) -> tuple[str, ...]:
    """Supervised start of a router container with its credentials in the run's directory."""
    return remote.supervised_argv(
        Container(IMAGE, "narwhal"),
        "narwhal-router",
        "run-7",
        argv,
        "/home/u",
        "/e.env",
        30,
        (ENVIRONMENTS, CREDENTIALS, LAUNCHES),
        CREDENTIALS + "/router",
        ["NARWHAL_ROUTER_TOKEN"],
        exposed,
    )


def test_supervised_argv_labels_the_container_with_the_run():
    argv = supervised(["serve"])

    assert argv[:2] == ("/bin/sh", "-c")
    assert "=run-7 --env-file /e.env" in argv[2]
    assert "--stop-timeout 30 --name narwhal-router" in argv[2]


def test_supervised_argv_mounts_the_credentials_read_only_and_loads_them_before_the_command():
    script = supervised(["narwhal-serve", "--port", "8000"])[2]

    run = shlex.split(script.rsplit("exec docker run ", 1)[1])
    assert run[run.index("-v") + 1] == f"{CREDENTIALS}/router:/narwhal-credentials:ro"
    assert run[run.index(IMAGE) + 1 :] == credential_files.command(
        ["narwhal-serve", "--port", "8000"], ["NARWHAL_ROUTER_TOKEN"]
    )


def test_supervised_argv_hides_the_environment_credential_and_launch_directories():
    script = supervised(["narwhal-serve"])[2]

    run = shlex.split(script.rsplit("exec docker run ", 1)[1])
    hidden = [run[index + 1] for index, word in enumerate(run) if word == "--tmpfs"]
    assert hidden == [f"{ENVIRONMENTS}:ro", f"{CREDENTIALS}:ro", f"{LAUNCHES}:ro"]


def test_supervised_argv_binds_an_exposed_directory_that_docker_does_not_create():
    launch = f"{LAUNCHES}/engine-1/attempt-1/launch"
    script = supervised(["serve"], (launch,))[2]

    run = shlex.split(script.rsplit("exec docker run ", 1)[1])
    bind = f"type=bind,src={launch},dst={launch}"
    assert run[run.index(bind) - 1] == "--mount"
    assert run.index(bind) > run.index(f"{LAUNCHES}:ro")
    assert f"{launch}:{launch}" not in run


def test_the_mount_layout_follows_the_mounts_and_not_the_command(monkeypatch):
    before = remote.mount_layout()

    monkeypatch.setattr(
        credential_files, "command", lambda argv, credentials: ["narwhal-other", *argv]
    )
    assert remote.mount_layout() == before

    monkeypatch.setattr(
        remote, "hidden_directories", lambda root, run_id: (f"{root}/runs/deployment/env",)
    )
    assert remote.mount_layout() != before


def test_the_mount_layout_follows_the_events_directory(monkeypatch):
    before = remote.mount_layout()

    monkeypatch.setattr(remote, "EVENTS_ROOT", "/run/narwhal-events-")

    assert remote.mount_layout() != before


def test_the_mount_layout_follows_the_mount_of_a_read_only_host_path(monkeypatch):
    before = remote.mount_layout()
    options = remote.options

    def writable_paths(container, **kwargs):
        return options(container, **kwargs).replace(":ro; fi", "; fi")

    monkeypatch.setattr(remote, "options", writable_paths)

    assert remote.mount_layout() != before


def test_mount_options_read_each_spelling_without_the_shell_separator():
    script = (
        "set -- -v /a:/a --volume /b:/b --volume=/c:/c --tmpfs=/d:ro\n"
        'if test -e /e; then set -- "$@" -v /e:/e:ro; fi\n'
        "exec docker run --mount type=bind,src=/f,dst=/f "
        "--mount=type=bind,src=/g,dst=/g -e A=1 image"
    )

    assert remote.mount_options(script) == [
        ["-v", "/a:/a"],
        ["-v", "/b:/b"],
        ["-v", "/c:/c"],
        ["--tmpfs", "/d:ro"],
        ["-v", "/e:/e:ro"],
        ["--mount", "type=bind,src=/f,dst=/f"],
        ["--mount", "type=bind,src=/g,dst=/g"],
    ]


def test_the_hidden_directories_cover_the_environment_credential_and_launch_directories():
    assert remote.hidden_directories("/home/u/narwhal", "run-7") == (
        ENVIRONMENTS,
        CREDENTIALS,
        LAUNCHES,
    )


@pytest.mark.parametrize("home", ["/home/a,b", "/home/a:b"])
def test_supervised_argv_refuses_a_path_that_docker_cannot_mount(home):
    root = f"{home}/narwhal"

    with pytest.raises(ValueError, match=f"Docker cannot mount {root}/runs"):
        remote.supervised_argv(
            Container(IMAGE, "narwhal"),
            "narwhal-sidecar-1",
            "run-7",
            ["serve"],
            home,
            "/e.env",
            30,
            (f"{root}/runs/deployment/env",),
            f"{root}/runs/deployment/credentials/sidecar-1",
            [],
            (f"{root}/runs/deploy/run-7/stages/engine-prepare/engine-1/attempt-1/launch",),
        )


def test_shell_script_loads_the_role_environment_in_the_image():
    text = remote.shell_script(Container(IMAGE, "narwhal"), "engine-2")

    assert (
        shlex.quote(f"set +x; {remote.source_env('engine-2')} && exec bash --noprofile --norc -i")
        in text
    )
    assert IMAGE in text


def line(prefix: str, name: str, data: bytes) -> str:
    """Host output line that returns a file."""
    return f"{prefix}{name} {base64.b64encode(data).decode()}"


def test_files_decodes_plain_and_gzip_lines_and_skips_other_output():
    output = "\n".join(
        [
            "progress",
            line(remote.FILE, "a/b.json", b"{}"),
            line(remote.FILE_GZ, "c.txt", gzip.compress(b"text")),
        ]
    )

    assert remote.files(output) == {"a/b.json": b"{}", "c.txt": b"text"}


@pytest.mark.parametrize(
    ("output", "named"),
    [
        (line(remote.FILE, "../x", b""), "unsafe name"),
        (line(remote.FILE, "/etc/x", b""), "unsafe name"),
        (f"{remote.FILE}a.json !!", "unreadable"),
        (line(remote.FILE_GZ, "a.gz", b"plain"), "unreadable"),
        (line(remote.FILE_GZ, "a.gz", gzip.compress(b"x") + b"tail"), "unreadable"),
        (line(remote.FILE_GZ, "a.gz", gzip.compress(b"x")[:-4]), "unreadable"),
    ],
    ids=["climbing", "absolute", "base64", "not-gzip", "trailing", "short"],
)
def test_files_refuses_an_unsafe_or_unreadable_file(output, named):
    with pytest.raises(ValueError, match=named):
        remote.files(output)


def step(tmp_path, command: str, role: str | None = None, **fields) -> Step:
    """Step that runs a command in a deployment directory under the test directory."""
    (tmp_path / "deploy").mkdir(exist_ok=True)
    return Step(HOST, "roles", "check", str(tmp_path / "deploy"), role, command, **fields)


def test_run_returns_the_output_and_writes_the_returned_files(local_host, tmp_path):
    returns = {"result.json": "out.json", "tree/": "tree", "absent": "none"}
    command = "echo hello; echo '{}' > out.json; mkdir -p tree/x; echo y > tree/x/y"
    target = tmp_path / "attempt"

    output = remote.run(local_host, step(tmp_path, command, returns=returns), target)

    assert output == "hello"
    assert (target / "result.json").read_text() == "{}\n"
    assert (target / "tree/x/y").read_text() == "y\n"
    assert not (target / "absent").exists()


def test_run_creates_the_working_directory(local_host, tmp_path):
    remote.run(local_host, step(tmp_path, "pwd", workdir="steps/one"), tmp_path / "attempt")

    assert (tmp_path / "deploy/steps/one").is_dir()


def test_run_loads_the_role_environment(local_host, tmp_path):
    env = tmp_path / "deploy/runs/deployment/env/.env.router"
    env.parent.mkdir(parents=True)
    env.write_text("ROLE_VALUE=router-1\n")

    output = remote.run(
        local_host, step(tmp_path, 'echo "$ROLE_VALUE"', role="router"), tmp_path / "a"
    )

    assert output == "router-1"


def test_run_names_the_missing_role_environment_and_the_stage_that_writes_it(local_host, tmp_path):
    missing = "runs/deployment/env/.env.router is missing; run the roles stage again"

    with pytest.raises(RuntimeError, match=f"exited 4: narwhal-host: {missing}$"):
        remote.run(local_host, step(tmp_path, "true", role="router"), tmp_path / "a")


@pytest.mark.skipif(shutil.which("dash") is None, reason="dash is not installed")
def test_host_http_names_the_missing_role_environment_under_dash(tmp_path):
    command = host_http(str(tmp_path), "status", "http://127.0.0.1:1/ready", role="router")

    found = subprocess.run(["dash", "-c", command], capture_output=True, text=True, check=False)

    assert found.returncode == 4
    assert found.stderr == (
        "narwhal-host: runs/deployment/env/.env.router is missing; run the roles stage again\n"
    )


def test_run_raises_with_the_last_error_line_after_writing_the_files(local_host, tmp_path):
    command = "sh -c 'echo kept > f; echo first >&2; echo disk full >&2; exit 3'"
    failing = step(tmp_path, command, returns={"f": "f"}, on_failure="echo cleanup > g")

    with pytest.raises(remote.StepFailed, match="check exited 3: disk full") as excinfo:
        remote.run(local_host, failing, tmp_path / "attempt")

    assert excinfo.value.context["exit_status"] == 3
    assert (tmp_path / "attempt/f").read_text() == "kept\n"
    assert (tmp_path / "deploy/g").is_file()


def test_run_wraps_a_container_step_in_the_host_image(local_host, tmp_path):
    local_host.run = lambda host, stage, operation, script, **_: (
        local_host.scripts.append(script) or ""
    )

    remote.run(local_host, step(tmp_path, "true", container=Container(IMAGE, "n")), tmp_path)

    assert "docker run" in local_host.scripts[0]
    assert IMAGE in local_host.scripts[0]


def test_upload_writes_a_new_file_and_refuses_to_overwrite_it(local_host, tmp_path):
    source, target = tmp_path / "bundle.tar", tmp_path / "host/dir/bundle.tar"
    source.write_bytes(b"payload")

    remote.upload(local_host, HOST, "install", source, str(target))
    with pytest.raises(RuntimeError, match="already exists"):
        remote.upload(local_host, HOST, "install", source, str(target))

    assert target.read_bytes() == b"payload"


def test_replace_copies_over_an_existing_file(local_host, tmp_path):
    source, target = tmp_path / "fleet.json", tmp_path / "host/fleet.json"
    target.parent.mkdir()
    target.write_text("old")
    source.write_text("new")

    remote.replace(local_host, HOST, "install", source, str(target))

    assert target.read_text() == "new"


def test_ssh_runner_returns_the_status_and_streams_of_a_command(local_host):
    runner = remote.SSHRunner(local_host, HOST, "serve")

    done = runner(["sh", "-c", "cat; echo err >&2; exit 5"], input="secret-env")

    assert (done.returncode, done.stdout, done.stderr) == (5, "secret-env", "err\n")
    assert "secret-env" not in local_host.scripts[0]


def test_image_shell_runs_each_script_in_the_host_image(local_host):
    local_host.run = lambda host, stage, operation, script, **_: script
    shell = remote.ImageShell(local_host, lambda host: Container(IMAGE, "narwhal"))

    script = shell.run(HOST, "roles", "check", "echo inner")

    assert "docker run --rm -i" in script
    assert "echo inner" in script
    assert shell.log(HOST) == local_host.log(HOST)
