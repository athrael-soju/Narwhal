"""Tests for the host inventory and for commands, tunnels and forwards over SSH."""

from __future__ import annotations

import itertools
import json
import os
import signal
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from narwhal.deployment.pipeline.commands import (
    CommandCancelled,
    Interruption,
    RemoteError,
    RemoteTimeout,
    interruptible,
)
from narwhal.deployment.spec import hosts
from narwhal.deployment.spec.hosts import SSH, Host

ENGINE = Host("node-1", "NODE_SSH", None, ("router", "engine-1"))


@pytest.fixture(autouse=True)
def mock_group_signals(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests with fake SSH processes from signalling real process groups."""
    monkeypatch.setattr(hosts.os, "killpg", lambda pgid, sig: None)


@pytest.fixture
def env(known_hosts):
    """Environment with a known-hosts file, one destination and its password."""
    return {
        "NARWHAL_SSH_KNOWN_HOSTS": str(known_hosts),
        "NODE_SSH": "deploy@10.0.0.1",
        "NODE_SSH_PASSWORD": "secret",
    }


@pytest.fixture
def ssh(env, tmp_path):
    """SSH client that logs to the test directory."""
    return SSH(env, tmp_path / "logs")


def command(fp, destination="deploy@10.0.0.1"):
    """Pattern of the ssh command sent to a destination."""
    return ["ssh", fp.any(), destination, fp.any(min=0, max=1)]


@pytest.mark.parametrize("value", ["", "-oProxyCommand=x", "user@host name"])
def test_destination_refuses_a_value_openssh_reads_as_options(value):
    with pytest.raises(ValueError, match="NODE_SSH must be an SSH alias or user@host"):
        hosts.destination(value, "NODE_SSH")


def write_inventory(tmp_path, entries):
    """Write an inventory file with the given host entries."""
    path = tmp_path / "hosts.json"
    path.write_text(json.dumps({"hosts": entries}))
    return path


def entry(host_id, ssh_env, *roles, password_env=None):
    """Inventory entry of a host."""
    return {"id": host_id, "ssh_env": ssh_env, "password_env": password_env, "roles": list(roles)}


def test_load_hosts_reads_each_host_with_its_roles(tmp_path, env):
    path = write_inventory(
        tmp_path,
        [entry("node-1", "NODE_SSH", "router", "engine-1", password_env="NODE_SSH_PASSWORD")],
    )

    assert hosts.load_hosts(path, env) == [
        Host("node-1", "NODE_SSH", "NODE_SSH_PASSWORD", ("router", "engine-1"))
    ]


@pytest.mark.parametrize(
    ("entries", "cause"),
    [
        ([entry("Node", "NODE_SSH", "router", "engine-1")], "unique lowercase names"),
        ([entry("a", "NODE_SSH")], "assign at least one role"),
        ([entry("a", "node_ssh", "router", "engine-1")], "use environment variable names"),
        ([entry("a", "UNSET_SSH", "router", "engine-1")], "UNSET_SSH is unset or empty"),
        (
            [entry("a", "NODE_SSH", "router"), entry("b", "NODE_SSH", "engine-1")],
            "combine roles that use the same management destination",
        ),
        ([entry("a", "NODE_SSH", "router", "router")], "needs one owner"),
        ([entry("a", "NODE_SSH", "router", "gpu-1")], "needs one owner"),
        ([entry("a", "NODE_SSH", "engine-1")], "needs a router and at least one engine role"),
    ],
    ids=[
        "id",
        "no-role",
        "variable-name",
        "unset",
        "same-destination",
        "twice",
        "unknown",
        "no-router",
    ],
)
def test_load_hosts_refuses_an_inventory_it_cannot_resolve(tmp_path, env, entries, cause):
    with pytest.raises(ValueError, match=cause):
        hosts.load_hosts(write_inventory(tmp_path, entries), env)


def test_trust_options_accept_only_the_keys_of_the_known_hosts_file(known_hosts):
    options = dict(pair.split("=", 1) for pair in hosts.trust_options(known_hosts)[1::2])

    assert options["StrictHostKeyChecking"] == "yes"
    assert options["UserKnownHostsFile"] == str(known_hosts)
    assert options["GlobalKnownHostsFile"] == "/dev/null"
    assert options["ProxyCommand"] == "none"


@pytest.mark.parametrize(
    ("name", "cause"),
    [("missing", "must name the supplied known-hosts file"), ("has space", "whitespace or %")],
)
def test_ssh_refuses_a_known_hosts_file_it_cannot_pass_to_openssh(tmp_path, name, cause):
    path = tmp_path / name
    if name != "missing":
        path.write_text("")

    with pytest.raises(ValueError, match=cause):
        SSH({"NARWHAL_SSH_KNOWN_HOSTS": str(path)}, tmp_path / "logs")


def test_ssh_reaches_the_hosts_through_the_jump_host(env, tmp_path):
    ssh = SSH({**env, "NARWHAL_SSH_JUMP": "bastion"}, tmp_path / "logs")

    [proxy] = [option for option in ssh.options if option.startswith("ProxyCommand=")]
    assert "-W '[%h]:%p' bastion" in proxy


def test_run_returns_the_output_of_the_command_and_logs_it(ssh, fp):
    fp.register(command(fp), stdout="  found\n")

    output = ssh.run(ENGINE, "discover", "inspect the host", "echo found")

    assert output == "found"
    [call] = fp.calls
    assert call[-2:-1] == ["deploy@10.0.0.1"]
    assert "BatchMode=yes" in call
    assert "timeout -k" in call[-1]
    log = ssh.log(ENGINE).read_text()
    assert "[discover: inspect the host]" in log
    assert "echo found" in log
    assert "exit=0" in log


def test_run_tells_the_watcher_of_each_command_it_starts(ssh, fp):
    heard = []
    fp.register(command(fp))
    hosts.watch(lambda host, heading: heard.append((host, heading)))
    try:
        ssh.run(ENGINE, "discover", "inspect the host", "true")
    finally:
        hosts.watch(None)

    assert heard == [("node-1", "discover: inspect the host")]


@pytest.mark.parametrize(
    ("stderr", "reason", "cause"),
    [
        (f"noise\n{hosts.HOST_CAUSE}the disk is full\n", None, ": the disk is full;"),
        ("Checkpoint failed: no config.json\n", "Checkpoint failed: ", ": no config.json;"),
        ("plain failure\n", None, "blocked at inspect the host; inspect"),
    ],
    ids=["host-cause", "reason", "no-cause"],
)
def test_run_names_the_cause_the_host_reports_when_the_command_fails(
    ssh, fp, stderr, reason, cause
):
    fp.register(command(fp), stderr=stderr, returncode=4)

    with pytest.raises(RemoteError, match=cause) as raised:
        ssh.run(ENGINE, "discover", "inspect the host", "false", reason=reason)

    assert raised.value.context["log"] == str(ssh.log(ENGINE))


@pytest.mark.parametrize(
    ("stderr", "cause"),
    [
        ("Host key verification failed.\n", "the host key differs from the spec.ssh.knownHosts"),
        ("deploy@10.0.0.1: Permission denied (publickey).\n", "blocked at inspect the host; "),
    ],
)
def test_run_refuses_a_rejected_connection_without_a_retry(ssh, fp, stderr, cause):
    fp.register(command(fp), stderr=stderr, returncode=hosts.SSH_FAILED)

    with pytest.raises(RemoteError, match=cause):
        ssh.run(ENGINE, "discover", "inspect the host", "true")

    assert len(fp.calls) == 1


def test_run_raises_a_timeout_when_the_host_stops_the_command_at_its_limit(
    env, tmp_path, fp, monkeypatch
):
    ssh = SSH({**env, "NARWHAL_STAGE_DISCOVER_TIMEOUT_SECONDS": "0.5"}, tmp_path / "logs")
    fp.register(command(fp), returncode=124)
    clock = itertools.count()
    monkeypatch.setattr(time, "monotonic", lambda: float(next(clock)))

    with pytest.raises(RemoteTimeout):
        ssh.run(ENGINE, "discover", "inspect the host", "sleep 1")

    assert "the host stopped the command" in ssh.log(ENGINE).read_text()


def test_run_logs_in_to_a_password_host_with_a_private_askpass_helper(ssh, fp, tmp_path):
    host = Host("node-1", "NODE_SSH", "NODE_SSH_PASSWORD", ("engine-1",))
    payload = tmp_path / "payload.json"
    payload.write_text("{}")
    fp.register(command(fp))

    ssh.run(host, "discover", "inspect the host", "cat", payload=payload)

    [call] = fp.calls
    assert "PreferredAuthentications=password" in call
    assert "BatchMode=yes" not in call
    assert [path.name for path in ssh.logs.iterdir()] == ["node-1.log"]


@pytest.mark.parametrize(("returncode", "fails"), [(0, False), (1, True)])
def test_shell_runs_an_interactive_script_and_fails_with_ssh(ssh, fp, returncode, fails):
    fp.register(command(fp), returncode=returncode)

    if fails:
        with pytest.raises(RemoteError, match="role shell"):
            ssh.shell(ENGINE, "sh")
    else:
        ssh.shell(ENGINE, "sh")

    assert "-t" in fp.calls[0]


@pytest.mark.parametrize(("returncode", "fails"), [(0, False), (255, True)])
def test_tunnel_holds_the_forwards_until_ssh_exits(ssh, fp, returncode, fails):
    fp.register(["ssh", fp.any(), "deploy@10.0.0.1"], returncode=returncode)

    if fails:
        with pytest.raises(RemoteError, match="service tunnel"):
            ssh.tunnel(ENGINE, ["3000:localhost:3000"])
    else:
        ssh.tunnel(ENGINE, ["3000:localhost:3000"])

    assert "3000:localhost:3000" in fp.calls[0]


def test_stop_logs_what_the_host_reports(ssh, fp):
    fp.register(command(fp), stdout="no command is running\n")

    ssh.stop(ENGINE, "discover", "inspect the host", "token")

    logged = ssh.log(ENGINE).read_text()
    assert "exit=0" in logged
    assert "no command is running" in logged


def test_stop_continues_when_signalling_is_not_permitted(ssh, fp, monkeypatch):
    def refused(pgid, sig):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(hosts.os, "killpg", refused)
    fp.register(command(fp), stdout="no command is running\n")

    ssh.stop(ENGINE, "discover", "inspect the host", "token")

    assert "exit=0" in ssh.log(ENGINE).read_text()


@pytest.mark.parametrize("error", [None, ProcessLookupError, PermissionError])
def test_kill_group_mocks_process_group_signalling(monkeypatch, error):
    calls = []

    def killpg(pgid, sig):
        calls.append((pgid, sig))
        if error is not None:
            raise error()

    monkeypatch.setattr(hosts.os, "killpg", killpg)
    hosts._kill_group(SimpleNamespace(pid=12345))

    assert calls == [(12345, signal.SIGKILL)]


def test_parallel_yields_each_result_in_the_order_of_the_items():
    assert list(hosts.parallel(None, lambda n: n * n, [3, 1, 2], 2)) == [(3, 9), (1, 1), (2, 4)]


def test_parallel_cancels_the_commands_in_flight_when_one_call_fails():
    cancelled = threading.Event()
    release = threading.Event()
    started = threading.Event()

    class Runner:
        def cancel(self):
            cancelled.set()
            release.set()

    def call(item):
        if item == "bad":
            started.wait(1)
            raise ValueError("bad host")
        started.set()
        release.wait(1)
        return item

    with pytest.raises(ValueError, match="bad host"):
        list(hosts.parallel(Runner(), call, ["bad", "slow"], 2))

    assert cancelled.is_set()


@pytest.fixture
def host_shell(tmp_path):
    """Function that runs a script in a local shell with the test directory as home."""

    def run(script):
        environ = {"HOME": str(tmp_path), "PATH": os.environ["PATH"]}
        return subprocess.run(
            ["sh", "-c", script], env=environ, capture_output=True, text=True, check=False
        )

    return run


def test_bounded_runs_the_script_and_returns_its_status(host_shell, tmp_path):
    result = host_shell(hosts.bounded("echo hello; exit 3", 5, "t1"))

    assert result.returncode == 3
    assert result.stdout.splitlines() == [f"{hosts.START_REPORT}t1", "hello"]
    assert list((tmp_path / hosts.COMMANDS_DIRECTORY).iterdir()) == []


def test_bounded_stops_a_script_at_its_limit(host_shell):
    result = host_shell(hosts.bounded("sleep 5", 0.2, "t2"))

    assert result.returncode in hosts.TIMEOUT_STATUSES


def test_bounded_refuses_a_record_directory_other_users_may_write(host_shell, tmp_path):
    directory = tmp_path / hosts.COMMANDS_DIRECTORY
    directory.mkdir(parents=True)
    directory.chmod(0o777)

    result = host_shell(hosts.bounded("echo ran", 5, "t3"))

    assert result.returncode == 125
    assert "writable by other users" in result.stderr
    assert "ran" not in result.stdout


def test_stop_script_reports_when_no_command_runs(host_shell):
    result = host_shell(hosts.stop_script("t4"))

    assert (result.returncode, result.stdout.strip()) == (0, "no command is running")


def test_run_retries_a_connection_that_failed_before_the_command_started(ssh, fp, monkeypatch):
    fp.register(
        command(fp), stderr="Connection refused\n", returncode=hosts.SSH_FAILED, occurrences=5
    )
    clock = itertools.count(step=2)
    monkeypatch.setattr(time, "monotonic", lambda: float(next(clock)))

    with pytest.raises(RemoteError, match="failed before the command started, on each of"):
        ssh.run(ENGINE, "discover", "inspect the host", "true")

    assert len(fp.calls) > 1
    assert "retry 1 of 4" in ssh.log(ENGINE).read_text()


def test_run_refuses_a_command_interrupted_before_it_started(ssh, fp):
    interruption = Interruption()
    interruption.interrupt()

    with interruptible(interruption), pytest.raises(CommandCancelled, match="before it started"):
        ssh.run(ENGINE, "discover", "inspect the host", "true")

    assert not fp.calls


def test_forward_fails_when_ssh_exits_before_the_sockets_listen(ssh, fp):
    fp.register(["ssh", fp.any(), "deploy@10.0.0.1"], returncode=255)

    with (
        pytest.raises(RemoteError, match="ssh exited 255"),
        ssh.forward(ENGINE, "trial", {"prometheus": ("::1", 9090)}),
    ):
        pass

    assert any(argument.endswith(":[::1]:9090") for argument in fp.calls[0])
