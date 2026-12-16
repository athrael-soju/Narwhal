"""Tests for the command that starts the monitoring stack."""

from __future__ import annotations

import subprocess

import pytest

from narwhal.observability.stack.make_targets import (
    ALERTMANAGER_ENV,
    ENGINE_GPUS_ENV,
    FLEET_ENV,
    ROUTER_URL_ENV,
    SIDECAR_URLS_ENV,
    TARGETS_URL_ENV,
    WITNESS_URL_ENV,
)
from narwhal.observability.stack.start import cli
from narwhal.observability.stack.start.cli import main, start
from narwhal.observability.tools import METRICS_URL_ENV

COMPOSE_VERSION = ["docker", "compose", "version"]
R = "http://10.0.0.1:8000"
VARIABLES = (ROUTER_URL_ENV, TARGETS_URL_ENV, SIDECAR_URLS_ENV, WITNESS_URL_ENV, FLEET_ENV)
VARIABLES += (ALERTMANAGER_ENV, METRICS_URL_ENV, "NARWHAL_PROMETHEUS_LISTEN_ADDRESS")
VARIABLES += ("NARWHAL_GRAFANA_BIND_ADDRESS", ENGINE_GPUS_ENV)
TOKEN = "ab" * 32


def test_start_stages_the_targets_launches_the_stack_and_reports_each_service(
    stack, fake_get, healthy_services, collection, single_router, capsys
):
    staged = []

    launched = start(
        {METRICS_URL_ENV: "http://127.0.0.1:18030", "NARWHAL_ROUTER_TOKEN": TOKEN},
        stack,
        single_router,
        get=fake_get(healthy_services | collection),
        target_writer=lambda contract, tools, token: staged.append((contract, tools, token)),
    )

    assert stack.calls == ["retire_others", "up"]
    assert staged == [(single_router, "127.0.0.1:18030", TOKEN)]
    assert set(launched) == {"prometheus", "grafana"}
    out = capsys.readouterr().out
    assert "Prometheus ready at http://127.0.0.1:9090" in out
    assert "Grafana ready at http://127.0.0.1:3000" in out


def test_start_prints_each_collection_warning_with_its_output(
    stack, fake_get, healthy_services, collection, single_router, capsys, monkeypatch
):
    monkeypatch.setattr(cli, "wait_collection", lambda *args, **kwargs: ["engine e0 is down"])

    start(
        {"NARWHAL_ROUTER_TOKEN": TOKEN},
        stack,
        single_router,
        get=fake_get(healthy_services | collection),
        target_writer=lambda contract, tools, token: None,
    )

    assert "warning: engine e0 is down" in capsys.readouterr().out


@pytest.fixture
def environment(monkeypatch, tmp_path):
    """Test directory as the working directory, with the control token and no stack variable."""
    for name in VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", TOKEN)
    monkeypatch.chdir(tmp_path)


@pytest.mark.parametrize(
    ("argv", "cause"),
    [
        ([], ROUTER_URL_ENV),
        (["--router-url", R, "--ready-timeout", "0"], "--ready-timeout"),
    ],
    ids=["no-router", "zero-timeout"],
)
def test_an_argument_error_exits_with_status_2(environment, capsys, argv, cause):
    with pytest.raises(SystemExit) as excinfo:
        main(argv)

    assert excinfo.value.code == 2
    assert cause in capsys.readouterr().err


@pytest.mark.parametrize(
    ("argv", "cause"),
    [
        (["--router-url", "https://10.0.0.1:8000"], "requires http"),
        (["--router-url", R, "--fleet-name", "Prod"], FLEET_ENV),
        (["--router-url", f"{R},http://10.0.0.2:8000"], TARGETS_URL_ENV),
        (["--router-url", R, "--engine-gpu", "n1=0@http://10.0.1.1:9400"], "IID=UUID@ORIGIN"),
    ],
    ids=["https-router", "fleet-name", "pair-without-targets", "gpu-index"],
)
def test_an_invalid_deployment_fails_with_status_1(environment, capsys, argv, cause):
    assert main(argv) == 1
    assert cause in capsys.readouterr().err


def test_the_router_url_variable_supplies_the_router(environment, monkeypatch, fp, capsys):
    monkeypatch.setenv(ROUTER_URL_ENV, f"{R},http://10.0.0.2:8000")

    assert main([]) == 1
    assert TARGETS_URL_ENV in capsys.readouterr().err


def test_the_engine_gpus_variable_supplies_the_gpus(environment, monkeypatch, capsys):
    monkeypatch.setenv(ENGINE_GPUS_ENV, "n1=0@http://10.0.1.1:9400")

    assert main(["--router-url", R]) == 1
    assert "IID=UUID@ORIGIN" in capsys.readouterr().err


def test_a_stack_without_the_control_token_fails_with_status_1(
    environment, monkeypatch, fp, capsys
):
    monkeypatch.delenv("NARWHAL_ROUTER_TOKEN")
    fp.register(COMPOSE_VERSION)

    assert main(["--router-url", R]) == 1
    assert "NARWHAL_ROUTER_TOKEN" in capsys.readouterr().err


def test_a_host_without_docker_compose_fails_with_status_1(environment, fp, capsys):
    fp.register(COMPOSE_VERSION, returncode=1, stderr="unknown command: docker compose")

    assert main(["--router-url", R]) == 1
    assert "docker-compose-plugin" in capsys.readouterr().err


def timeout(process) -> None:
    """Fail a command with a timeout of 10 s."""
    raise subprocess.TimeoutExpired(process.args, 10)


@pytest.mark.parametrize(
    ("answer", "cause"),
    [
        ({"returncode": 1, "stderr": "permission denied\n"}, "failed: permission denied"),
        ({"callback": timeout}, "exceeded 10s: docker ps"),
    ],
    ids=["docker-error", "docker-timeout"],
)
def test_a_failed_docker_command_fails_with_status_1(environment, fp, capsys, answer, cause):
    fp.register(COMPOSE_VERSION)
    fp.register(["docker", "ps", fp.any()], **answer)

    assert main(["--router-url", R]) == 1
    assert cause in capsys.readouterr().err
