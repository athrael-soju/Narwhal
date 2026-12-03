"""Tests for the listener availability probe and the owner lookup."""

from __future__ import annotations

import json
import socket

import pytest

from narwhal.observability.stack.start.listeners import (
    check_listeners,
    listener_available,
    listener_owner,
)
from narwhal.observability.stack.start.services import Listener, StartupError, configured_services

PROMETHEUS = Listener("127.0.0.1", 9090)
SERVICES = configured_services({})
SS = ["ss", "-H", "-ltnp", "sport = :9090"]
SOCKETS = ["systemctl", "list-sockets", "--all", "--no-legend", "--no-pager"]
USER_SOCKETS = ["systemctl", "--user", "list-sockets", "--all", "--no-legend", "--no-pager"]


def test_a_port_with_a_listener_is_unavailable_and_a_free_port_is_available():
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", 0))
        port = holder.getsockname()[1]
        holder.listen()
        held = listener_available(Listener("127.0.0.1", port))

    assert held is False
    assert listener_available(Listener("127.0.0.1", port)) is True


def test_an_address_this_host_cannot_bind_fails_the_probe():
    with pytest.raises(StartupError, match=r"192\.0\.2\.1:9090"):
        listener_available(Listener("192.0.2.1", 9090))


def missing(process) -> None:
    """Fail a command as a missing program."""
    raise FileNotFoundError(process.args[0])


@pytest.fixture
def no_other_owner(fp):
    """Empty listings of the systemd sockets and the Docker containers."""
    for command in (SOCKETS, USER_SOCKETS, ["docker", "ps", "--quiet"]):
        fp.register(command)


def test_listener_owner_names_the_listening_process(fp):
    fp.register(SS, stdout='LISTEN 0 4096 127.0.0.1:9090 0.0.0.0:* users:(("prom",pid=41,fd=7))')
    fp.register(["ps", "-p", "41", fp.any()], stdout="41 prometheus /bin/prometheus\n")

    assert listener_owner(PROMETHEUS) == "41 prometheus /bin/prometheus"


def test_listener_owner_names_a_systemd_socket_unit(fp):
    fp.register(SS, stdout="LISTEN 0 4096 *:9090 *:*")
    fp.register(SOCKETS, stdout="0.0.0.0:22 ssh.socket\n127.0.0.1:9090 metrics.socket m.service")

    assert listener_owner(PROMETHEUS) == "socket unit metrics.socket"


def test_listener_owner_names_a_host_network_container(fp):
    fp.register(SS)
    fp.register(SOCKETS)
    fp.register(USER_SOCKETS)
    fp.register(["docker", "ps", "--quiet"], stdout="a1\nb2\n")
    inspection = [
        {"HostConfig": {"NetworkMode": "bridge"}, "Config": {}},
        {
            "HostConfig": {"NetworkMode": "host"},
            "Config": {"Image": "prom/prometheus", "Cmd": ["--web.listen-address=127.0.0.1:9090"]},
            "Name": "/old-prometheus",
            "Id": "b2" * 10,
        },
    ]
    fp.register(["docker", "inspect", "a1", "b2"], stdout=json.dumps(inspection))

    assert listener_owner(PROMETHEUS) == "container old-prometheus (prom/prometheus, b2b2b2b2b2b2)"


def test_listener_owner_reports_a_failed_lookup(fp):
    for command in (SS, SOCKETS, USER_SOCKETS, ["docker", "ps", "--quiet"]):
        fp.register(command, callback=missing)

    assert "owner lookup failed" in listener_owner(PROMETHEUS)


def test_check_listeners_accepts_free_listeners(stack):
    check_listeners(SERVICES, stack, available=lambda listener: True, owner=pytest.fail)


def test_check_listeners_accepts_listeners_this_project_holds(stack):
    check_listeners(SERVICES, stack, available=lambda listener: False, owner=pytest.fail)


@pytest.mark.parametrize(
    "change",
    [{"status": "exited"}, {"listener": "0.0.0.0:9090"}, {"restarting": True}, None],
    ids=["stopped", "other-listener", "restarting", "no-container"],
)
def test_check_listeners_rejects_a_listener_held_by_another_owner(stack, make_container, change):
    stack.containers["prometheus"] = [None if change is None else make_container(**change)]

    with pytest.raises(StartupError, match=r"Prometheus listener 127\.0\.0\.1:9090 .* pid 7"):
        check_listeners(
            SERVICES, stack, available=lambda listener: False, owner=lambda listener: "pid 7"
        )
