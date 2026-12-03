"""Tests for the listeners, pinned images and services of the monitoring stack."""

from __future__ import annotations

import re

import pytest

from narwhal.observability.stack.artifacts import BASE
from narwhal.observability.stack.start.services import (
    GRAFANA_IMAGE,
    PROMETHEUS_IMAGE,
    RENDERER_IMAGE,
    Listener,
    StartupError,
    configured_listener,
    configured_services,
    grafana_bind_host,
    parse_prometheus_listener,
)


def test_every_pinned_image_matches_the_compose_project():
    images = re.findall(r"image: (\S+)", (BASE / "compose.yml").read_text())

    assert images == [PROMETHEUS_IMAGE, GRAFANA_IMAGE, RENDERER_IMAGE]


@pytest.mark.parametrize(
    ("value", "listener"),
    [
        ("127.0.0.1:9090", Listener("127.0.0.1", 9090)),
        (" 0.0.0.0:9091 ", Listener("0.0.0.0", 9091)),
        ("[::1]:9090", Listener("::1", 9090)),
        ("prometheus.internal:65535", Listener("prometheus.internal", 65535)),
    ],
    ids=["ipv4", "wildcard", "ipv6", "host-name"],
)
def test_parse_prometheus_listener_reads_the_address_and_port(value, listener):
    assert parse_prometheus_listener(value) == listener


REJECTED_LISTENERS = {
    "no-host": "9090",
    "empty-host": ":9090",
    "port-zero": "127.0.0.1:0",
    "port-too-high": "127.0.0.1:65536",
    "named-port": "127.0.0.1:http",
    "no-colon": "[::1]9090",
    "unclosed-bracket": "[::1",
    "invalid-host": "bad_host!:9090",
}


@pytest.mark.parametrize("value", REJECTED_LISTENERS.values(), ids=REJECTED_LISTENERS.keys())
def test_parse_prometheus_listener_rejects_an_unusable_address(value):
    with pytest.raises(StartupError, match="Prometheus listener"):
        parse_prometheus_listener(value)


@pytest.mark.parametrize(
    "value",
    ["", "127.0.0.1:3000", "[::1]:3000", "bad host"],
    ids=["empty", "port", "bracketed-port", "invalid-host"],
)
def test_grafana_bind_host_rejects_an_unusable_address(value):
    with pytest.raises(StartupError, match="NARWHAL_GRAFANA_BIND_ADDRESS"):
        grafana_bind_host(value)


@pytest.mark.parametrize(
    ("env", "prometheus", "grafana"),
    [
        ({}, Listener("127.0.0.1", 9090), Listener("127.0.0.1", 3000)),
        (
            {
                "NARWHAL_PROMETHEUS_LISTEN_ADDRESS": "[::]:19090",
                "NARWHAL_GRAFANA_BIND_ADDRESS": "::",
            },
            Listener("::", 19090),
            Listener("::", 3000),
        ),
    ],
    ids=["default", "configured"],
)
def test_configured_services_listen_where_the_operator_says(env, prometheus, grafana):
    services = configured_services(env)

    assert [service.listener for service in services] == [prometheus, grafana]
    assert [service.image for service in services] == [PROMETHEUS_IMAGE, GRAFANA_IMAGE]


PROMETHEUS_COMMAND = {"Cmd": ["--config.file=x", "--web.listen-address=[::1]:9090"]}
GRAFANA_ENV = {"Env": ["GF_SERVER_HTTP_ADDR=::", "GF_SERVER_HTTP_PORT=3001", "X"]}


@pytest.mark.parametrize(
    ("config", "service", "listener"),
    [
        pytest.param(PROMETHEUS_COMMAND, "prometheus", "[::1]:9090", id="prometheus"),
        pytest.param({"Cmd": ["--x"]}, "prometheus", "", id="prometheus-default"),
        pytest.param({"Cmd": None}, "prometheus", "", id="prometheus-no-command"),
        pytest.param(GRAFANA_ENV, "grafana", "[::]:3001", id="grafana"),
        pytest.param({}, "grafana", "127.0.0.1:3000", id="grafana-default"),
        pytest.param({"Env": ["GF_SERVER_HTTP_PORT=x"]}, "grafana", "", id="grafana-bad-port"),
    ],
)
def test_configured_listener_reads_a_container_configuration(config, service, listener):
    assert configured_listener(config, service) == listener
