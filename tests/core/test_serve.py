"""Tests for the exit status of `narwhal-serve` on bad arguments, a port in use and a bad fleet."""

from __future__ import annotations

import logging
import resource
import socket
import sys

import pytest

from narwhal.cli import MAX_OPEN_FILES, raise_open_file_limit, serve


@pytest.mark.parametrize(
    ("options", "named"),
    [
        (["--port", "65536"], "--port"),
        (["--max-concurrent", "0"], "--max-concurrent"),
        (["--max-concurrent", "5"], "max_connections"),
        (["--graceful-timeout", "-1"], "--graceful-timeout"),
        (["--shutdown-drain", "nan"], "--shutdown-drain"),
        (["--standby-probe-interval", "inf"], "--standby-probe-interval"),
        (["--standby-probe-interval", "0"], "--standby-probe-interval"),
        (["--standby-takeover-after", "0"], "--standby-takeover-after"),
        (["--standby-max-handoff-age", "0"], "--standby-max-handoff-age"),
        (["--lease-path", "lease.json", "--lease-ttl", "1.5"], "--lease-ttl"),
        (["--standby-of", "http://primary:8000"], "--standby-of"),
        (["--first-start-primary"], "--first-start-primary"),
    ],
    ids=lambda value: " ".join(value) if isinstance(value, list) else None,
)
def test_an_invalid_argument_exits_with_status_2_naming_it(
    fleet_file, router_token, capsys, options, named
):
    with pytest.raises(SystemExit) as excinfo:
        serve(["--fleet", str(fleet_file), "--port", "0", *options])

    assert excinfo.value.code == 2
    assert named in capsys.readouterr().err


def test_a_port_in_use_exits_with_status_1_before_the_fleet_loads(tmp_path, capsys):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]

        status = serve(["--fleet", str(tmp_path / "missing.json"), "--port", str(port)])

    assert status == 1
    assert f"narwhal-serve: bind 127.0.0.1:{port}" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("fleet", "token", "named"),
    [
        ("missing", "", "load fleet"),
        ("{}", "", "load fleet"),
        (None, "", "NARWHAL_ROUTER_TOKEN"),
        (None, "abc123", "NARWHAL_ROUTER_TOKEN"),
    ],
    ids=["missing-fleet", "invalid-fleet", "no-token", "short-token"],
)
def test_a_bad_fleet_or_router_token_exits_with_status_2_naming_it(
    fleet_file, monkeypatch, capsys, fleet, token, named
):
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", token)
    if fleet == "missing":
        fleet_file.unlink()
    elif fleet is not None:
        fleet_file.write_text(fleet)

    status = serve(["--fleet", str(fleet_file), "--port", "0"])

    assert status == 2
    assert named in capsys.readouterr().err


@pytest.fixture
def limits(monkeypatch):
    """Fake open file limits, as a [soft, hard] list that setrlimit updates."""
    current = [1024, 524288]

    def setrlimit(kind: int, values: tuple[int, int]) -> None:
        assert kind == resource.RLIMIT_NOFILE
        current[:] = values

    monkeypatch.setattr(resource, "getrlimit", lambda kind: tuple(current))
    monkeypatch.setattr(resource, "setrlimit", setrlimit)
    return current


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ([1024, 524288], [524288, 524288]),
        ([1024, resource.RLIM_INFINITY], [MAX_OPEN_FILES, resource.RLIM_INFINITY]),
        ([4096, 4096], [4096, 4096]),
        ([resource.RLIM_INFINITY] * 2, [resource.RLIM_INFINITY] * 2),
    ],
    ids=["finite-hard", "unlimited-hard", "already-raised", "unlimited"],
)
def test_the_router_raises_its_open_file_limit_to_the_hard_limit(limits, caplog, before, after):
    limits[:] = before

    with caplog.at_level(logging.INFO, logger="narwhal.server"):
        raised = raise_open_file_limit()

    assert (limits, raised) == (after, after[0])
    assert "open file limit" in caplog.text


def test_a_refused_raise_keeps_the_limit_and_warns(limits, monkeypatch, caplog):
    def refuse(kind: int, values: tuple[int, int]) -> None:
        raise ValueError("not allowed")

    monkeypatch.setattr(resource, "setrlimit", refuse)

    with caplog.at_level(logging.INFO, logger="narwhal.server"):
        assert raise_open_file_limit() == 1024

    assert "could not raise the open file limit from 1024 to 524288" in caplog.text


def test_a_platform_without_resource_limits_is_left_alone(monkeypatch):
    monkeypatch.setitem(sys.modules, "resource", None)

    assert raise_open_file_limit() is None


def test_serve_raises_the_open_file_limit_before_it_starts(limits, tmp_path):
    serve(["--fleet", str(tmp_path / "missing.json"), "--port", "0"])

    assert limits == [524288, 524288]
