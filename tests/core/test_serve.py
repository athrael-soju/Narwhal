"""Tests for the exit status of `narwhal-serve` on bad arguments, a port in use and a bad fleet."""

from __future__ import annotations

import socket

import pytest

from narwhal.cli import serve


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
