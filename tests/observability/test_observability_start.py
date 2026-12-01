"""Regression tests for checked observability startup."""

from __future__ import annotations

import base64
import io
import json
import os
import re
import socket
import stat
import tempfile
import unittest
import urllib.error
import urllib.parse
from collections.abc import Callable
from contextlib import redirect_stderr
from email.message import Message
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
from unittest import mock

import yaml

from narwhal.observability.stack.make_targets import TargetContract
from narwhal.observability.stack.start import cli as observe_cli
from narwhal.observability.stack.start import listeners as observe_listeners
from narwhal.observability.stack.start import readiness as observe_readiness
from narwhal.observability.stack.start import services as observe_services
from narwhal.observability.stack.start import stack as observe_stack


def _container(
    cid: str,
    image: str,
    *,
    status: str = "running",
    restarting: bool = False,
    listener: str | None = None,
) -> observe_services.Container:
    if listener is None:
        listener = "127.0.0.1:9090" if image.startswith("prom/") else "127.0.0.1:3000"
    return observe_services.Container(cid, image, status, restarting, listener)


class FakeStack:
    """Return scripted container states for each Compose service."""

    def __init__(self, states: dict[str, list[observe_services.Container | None]]) -> None:
        self.states = {name: list(values) for name, values in states.items()}
        self.up_calls = 0
        self.retired = 0
        self.protected = 0

    def retire_others(self) -> None:
        self.retired += 1

    def up(self) -> None:
        self.up_calls += 1

    def protect_grafana(self) -> None:
        self.protected += 1

    def grafana_headers(self) -> dict[str, str]:
        return {"Authorization": f"Basic login-{self.protected}"}

    def container(self, service: str) -> observe_services.Container | None:
        values = self.states.get(service, [None])
        if len(values) > 1:
            return values.pop(0)
        return values[0]


def _healthy_get(url: str, timeout_s: float, *, headers: object = None) -> tuple[int, str]:
    del timeout_s, headers
    if url.endswith("/-/ready"):
        return 200, "Prometheus Server is Ready."
    if url.endswith("/api/v1/status/buildinfo"):
        return 200, json.dumps({"data": {"version": observe_services.PROMETHEUS_VERSION}})
    if url.endswith("/api/health"):
        return 200, json.dumps({"database": "ok", "version": observe_services.GRAFANA_VERSION})
    if url.endswith("/api/datasources/name/Prometheus"):
        return 200, json.dumps({"type": "prometheus", "url": "http://127.0.0.1:9090"})
    if url.endswith(observe_readiness.DASHBOARD_PATH):
        return 200, json.dumps(_dashboard())
    if url == "http://127.0.0.1:8081/healthz":
        return 200, "OK"
    raise AssertionError(url)


def _dashboard() -> dict[str, object]:
    return {
        "apiVersion": "dashboard.grafana.app/v2beta1",
        "metadata": {"name": "narwhal-router"},
        "spec": {
            "variables": [
                {
                    "kind": "QueryVariable",
                    "spec": {
                        "name": "router",
                        "includeAll": True,
                        "allValue": ".*",
                        "current": {"text": "All", "value": "$__all"},
                    },
                }
            ],
            "elements": {
                "panel-1": {
                    "spec": {
                        "data": {
                            "spec": {
                                "queries": [
                                    {
                                        "spec": {
                                            "query": {
                                                "spec": {
                                                    "expr": (
                                                        "rate(narwhal_offered_total"
                                                        '{instance=~"$router"}[1m])'
                                                    )
                                                }
                                            }
                                        }
                                    }
                                ]
                            }
                        }
                    }
                }
            },
        },
    }


class ListenerTests(unittest.TestCase):
    def test_prometheus_listener_parses_ipv4_and_ipv6(self) -> None:
        self.assertEqual(
            observe_services.parse_prometheus_listener("127.0.0.2:19090"),
            observe_services.Listener("127.0.0.2", 19090),
        )
        self.assertEqual(
            observe_services.parse_prometheus_listener("[::1]:19090"),
            observe_services.Listener("::1", 19090),
        )

    def test_invalid_prometheus_listener_reports_the_value(self) -> None:
        with self.assertRaisesRegex(observe_services.StartupError, "requires address:port"):
            observe_services.parse_prometheus_listener("127.0.0.1")

    def test_grafana_bind_address_takes_no_port(self) -> None:
        for address in ("127.0.0.1:13000", "[::1]:3000"):
            with (
                self.subTest(address=address),
                self.assertRaisesRegex(observe_services.StartupError, "listens on port 3000"),
            ):
                observe_services.configured_services({"NARWHAL_GRAFANA_BIND_ADDRESS": address})
        for address, host in (("192.0.2.10", "192.0.2.10"), ("::", "::"), ("[::1]", "::1")):
            with self.subTest(address=address):
                _, grafana = observe_services.configured_services(
                    {"NARWHAL_GRAFANA_BIND_ADDRESS": address}
                )
                self.assertEqual(grafana.listener, observe_services.Listener(host, 3000))

    def test_expected_running_project_may_reuse_its_listener(self) -> None:
        service = observe_services.Service(
            "grafana",
            "Grafana",
            observe_services.Listener("127.0.0.1", 3000),
            observe_services.GRAFANA_IMAGE,
            observe_services.GRAFANA_VERSION,
        )
        stack = FakeStack({"grafana": [_container("g" * 64, observe_services.GRAFANA_IMAGE)]})
        observe_listeners.check_listeners([service], stack, available=lambda listener: False)

    def test_current_project_image_upgrade_may_reuse_its_listener(self) -> None:
        service = observe_services.Service(
            "grafana",
            "Grafana",
            observe_services.Listener("127.0.0.1", 3000),
            observe_services.GRAFANA_IMAGE,
            observe_services.GRAFANA_VERSION,
        )
        stack = FakeStack({"grafana": [_container("g" * 64, "grafana/grafana:12.0.0")]})
        observe_listeners.check_listeners([service], stack, available=lambda listener: False)

    def test_current_project_on_another_address_cannot_claim_the_listener(self) -> None:
        service = observe_services.Service(
            "grafana",
            "Grafana",
            observe_services.Listener("127.0.0.2", 3000),
            observe_services.GRAFANA_IMAGE,
            observe_services.GRAFANA_VERSION,
        )
        stack = FakeStack(
            {
                "grafana": [
                    _container(
                        "g" * 64,
                        observe_services.GRAFANA_IMAGE,
                        listener="127.0.0.1:3000",
                    )
                ]
            }
        )
        with self.assertRaisesRegex(observe_services.StartupError, "occupied by external process"):
            observe_listeners.check_listeners(
                [service],
                stack,
                available=lambda listener: False,
                owner=lambda listener: "external process",
            )

    def test_owner_falls_back_to_user_socket_unit(self) -> None:
        def runner(command: list[str], **kwargs: object) -> CompletedProcess[str]:
            del kwargs
            if command[:2] == ["ss", "-H"]:
                output = "LISTEN 0 4096 127.0.0.1:3000 0.0.0.0:*\n"
            elif command[:2] == ["systemctl", "--user"]:
                output = "127.0.0.1:3000 narwhal-grafana.socket narwhal-grafana.service\n"
            else:
                output = ""
            return CompletedProcess(command, 0, output, "")

        owner = observe_listeners.listener_owner(
            observe_services.Listener("127.0.0.1", 3000), runner
        )
        self.assertEqual(owner, "socket unit narwhal-grafana.socket")

    def test_owner_uses_the_complete_listener_address(self) -> None:
        def runner(command: list[str], **kwargs: object) -> CompletedProcess[str]:
            self.assertEqual(kwargs["timeout"], observe_services.COMMAND_TIMEOUT_S)
            if command[:2] == ["ss", "-H"]:
                output = (
                    'LISTEN 0 4096 127.0.0.2:3000 0.0.0.0:* users:(("wrong",pid=111))\n'
                    'LISTEN 0 4096 127.0.0.1:3000 0.0.0.0:* users:(("right",pid=222))\n'
                )
            elif command[:2] == ["ps", "-p"]:
                output = "222 right right --listener 127.0.0.1:3000\n"
            else:
                output = ""
            return CompletedProcess(command, 0, output, "")

        owner = observe_listeners.listener_owner(
            observe_services.Listener("127.0.0.1", 3000), runner
        )
        self.assertEqual(owner, "222 right right --listener 127.0.0.1:3000")

    def test_a_port_with_only_closed_connections_is_available(self) -> None:
        """A connection the listener closed first leaves its address in TIME-WAIT."""
        server = socket.create_server(("127.0.0.1", 0))
        port = server.getsockname()[1]
        client = socket.create_connection(("127.0.0.1", port))
        accepted, _ = server.accept()
        server.close()
        accepted.close()
        client.recv(1)
        client.close()
        listener = observe_services.Listener("127.0.0.1", port)
        self.assertTrue(observe_listeners.listener_available(listener))
        with socket.create_server(("127.0.0.1", port)):
            self.assertFalse(observe_listeners.listener_available(listener))

    def test_owner_lists_only_sockets_in_listen_state(self) -> None:
        def runner(command: list[str], **kwargs: object) -> CompletedProcess[str]:
            del kwargs
            if command[:2] == ["ss", "-H"]:
                output = (
                    "TIME-WAIT 0 0 127.0.0.1:9090 127.0.0.1:51234\n"
                    "TIME-WAIT 0 0 127.0.0.1:9090 127.0.0.1:51236\n"
                )
            else:
                output = ""
            return CompletedProcess(command, 0, output, "")

        listener = observe_services.Listener("127.0.0.1", 9090)
        owner = observe_listeners.listener_owner(listener, runner)
        self.assertEqual(owner, "owner unavailable from ss")

    def test_socket_unit_match_rejects_a_port_prefix(self) -> None:
        listener = observe_services.Listener("127.0.0.1", 3000)
        self.assertFalse(
            observe_listeners._line_mentions_listener("127.0.0.1:30000 other.socket", listener)
        )
        self.assertTrue(
            observe_listeners._line_mentions_listener("127.0.0.1:3000 owner.socket", listener)
        )

    def test_owner_falls_back_to_host_network_container(self) -> None:
        document = {
            "Id": "abc123" * 11,
            "Name": "/observability-prometheus-1",
            "Config": {
                "Image": observe_services.PROMETHEUS_IMAGE,
                "Cmd": ["--web.listen-address=127.0.0.1:9090"],
                "Env": [],
            },
            "HostConfig": {"NetworkMode": "host"},
        }

        def runner(command: list[str], **kwargs: object) -> CompletedProcess[str]:
            del kwargs
            if command[:2] == ["ss", "-H"]:
                output = "LISTEN 0 4096 127.0.0.1:9090 0.0.0.0:*\n"
            elif command[:2] == ["docker", "ps"]:
                output = "abc123\n"
            elif command[:2] == ["docker", "inspect"]:
                output = json.dumps([document])
            else:
                output = ""
            return CompletedProcess(command, 0, output, "")

        owner = observe_listeners.listener_owner(
            observe_services.Listener("127.0.0.1", 9090), runner
        )
        self.assertEqual(
            owner,
            "container observability-prometheus-1 "
            f"({observe_services.PROMETHEUS_IMAGE}, abc123abc123)",
        )


class ReadinessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.services = observe_services.configured_services({})
        self.prometheus = _container("p" * 64, observe_services.PROMETHEUS_IMAGE)
        self.grafana = _container("g" * 64, observe_services.GRAFANA_IMAGE)
        self.contract = TargetContract(("router:8000",), "router:8000")

    def _collection_get(
        self,
        *,
        router_health: str = "up",
        engine_health: str = "up",
        readiness: list[dict[str, object]] | None = None,
        routers: tuple[str, ...] = ("router:8000",),
        targets: str = "router:8000",
        down: tuple[str, ...] = (),
    ) -> Callable[[str, float], tuple[int, str]]:
        self.queries: list[str] = []

        def health(router: str) -> str:
            return "down" if router in down else router_health

        def get(url: str, timeout_s: float) -> tuple[int, str]:
            del timeout_s
            if url.endswith("/api/v1/targets"):
                active = [
                    *(
                        {
                            "scrapePool": "narwhal-router",
                            "scrapeUrl": f"http://{router}/metrics",
                            "health": health(router),
                            "lastError": "router scrape failed" if health(router) != "up" else "",
                        }
                        for router in routers
                    ),
                    {
                        "scrapePool": "engines",
                        "scrapeUrl": "http://engine-a:8002/metrics",
                        "health": engine_health,
                        "lastError": "engine scrape failed" if engine_health != "up" else "",
                        "labels": {"iid": "e0"},
                    },
                    {
                        "scrapePool": "engines",
                        "scrapeUrl": "http://engine-b:8002/metrics",
                        "health": engine_health,
                        "lastError": "engine scrape failed" if engine_health != "up" else "",
                        "labels": {"iid": "e1"},
                    },
                ]
                return 200, json.dumps({"data": {"activeTargets": active}})
            if url == f"http://{targets}/narwhal/targets":
                groups = [
                    {"targets": ["engine-a:8002"], "labels": {"iid": "e0"}},
                    {"targets": ["engine-b:8002"], "labels": {"iid": "e1"}},
                ]
                return 200, json.dumps(groups)
            if "/api/v1/query?" in url:
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["query"][0]
                self.queries.append(query)
                result = (
                    readiness
                    if readiness is not None
                    else [
                        {"value": [123.0, "1" if i == 0 else "0"], "metric": {"instance": router}}
                        for i, router in enumerate(routers)
                    ]
                )
                return 200, json.dumps({"data": {"result": result}})
            raise AssertionError(url)

        return get

    def test_versioned_health_accepts_the_launched_containers(self) -> None:
        stack = FakeStack(
            {
                "prometheus": [self.prometheus],
                "grafana": [self.grafana],
            }
        )
        launched = observe_readiness.wait_ready(self.services, stack, get=_healthy_get)
        self.assertEqual(launched["prometheus"].cid, self.prometheus.cid)
        self.assertEqual(launched["grafana"].cid, self.grafana.cid)

    def test_grafana_reads_sign_in_once_its_admin_password_is_set(self) -> None:
        """Health needs no login. The datasource and dashboard reads sign in as admin."""
        stack = FakeStack({"prometheus": [self.prometheus], "grafana": [self.grafana]})
        sent: dict[str, object] = {}

        def get(url: str, timeout_s: float, *, headers: object = None) -> tuple[int, str]:
            if ":3000" in url:
                sent[url.rpartition(":3000")[2]] = headers
            return _healthy_get(url, timeout_s)

        observe_readiness.wait_ready(self.services, stack, get=get)
        self.assertEqual(stack.protected, 1)
        login = {"Authorization": "Basic login-1"}
        self.assertEqual(
            sent,
            {
                "/api/health": None,
                "/api/datasources/name/Prometheus": login,
                observe_readiness.DASHBOARD_PATH: login,
            },
        )

    def test_grafana_is_ready_once_its_image_renderer_answers(self) -> None:
        stack = FakeStack({"prometheus": [self.prometheus], "grafana": [self.grafana]})
        answers = [(503, "starting"), (200, "OK")]
        asked: list[str] = []

        def get(url: str, timeout_s: float, *, headers: object = None) -> tuple[int, str]:
            if url.endswith("/healthz"):
                asked.append(url)
                return answers.pop(0)
            return _healthy_get(url, timeout_s)

        observe_readiness.wait_ready(self.services, stack, get=get, sleep=lambda _: None)
        self.assertEqual(asked, ["http://127.0.0.1:8081/healthz"] * 2)

    def test_a_renderer_that_never_answers_fails_readiness(self) -> None:
        stack = FakeStack({"prometheus": [self.prometheus], "grafana": [self.grafana]})
        ticks = iter(range(100))

        def get(url: str, timeout_s: float, *, headers: object = None) -> tuple[int, str]:
            if url.endswith("/healthz"):
                raise urllib.error.URLError("connection refused")
            return _healthy_get(url, timeout_s)

        with self.assertRaisesRegex(
            observe_services.StartupError, "Grafana: <urlopen error connection refused>"
        ):
            observe_readiness.wait_ready(
                self.services,
                stack,
                get=get,
                timeout_s=3,
                clock=lambda: float(next(ticks)),
                sleep=lambda _: None,
            )

    def test_expected_image_is_required(self) -> None:
        stack = FakeStack(
            {
                "prometheus": [_container("p" * 64, "prom/prometheus:latest")],
                "grafana": [self.grafana],
            }
        )
        with self.assertRaisesRegex(
            observe_services.StartupError, "expected prom/prometheus:v3.16.0"
        ):
            observe_readiness.wait_ready(self.services, stack, get=_healthy_get)

    def test_collection_requires_the_complete_healthy_target_set(self) -> None:
        observe_readiness._verify_targets(self.services[0], self.contract, self._collection_get())

    def test_collection_requires_the_engines_the_router_lists(self) -> None:
        collection = self._collection_get()

        def get(url: str, timeout_s: float) -> tuple[int, str]:
            if url == "http://router:8000/narwhal/targets":
                return 200, json.dumps([{"targets": ["engine-a:8002"], "labels": {"iid": "e0"}}])
            return collection(url, timeout_s)

        with self.assertRaisesRegex(
            observe_services.StartupError, re.escape("expected {'e0': 'engine-a:8002'}")
        ):
            observe_readiness._verify_targets(self.services[0], self.contract, get)

    def test_collection_names_a_standby_routers_refusal(self) -> None:
        collection = self._collection_get()
        refusal = {
            "error": {
                "message": "this router does not control the fleet",
                "type": "standby",
                "code": "standby",
                "reason": "shadowing",
            }
        }
        expected = (
            "Router engine targets returned HTTP 503: "
            "this router does not control the fleet (shadowing)"
        )

        def returned(url: str, timeout_s: float) -> tuple[int, str]:
            if url == "http://router:8000/narwhal/targets":
                return 503, json.dumps(refusal)
            return collection(url, timeout_s)

        def raised(url: str, timeout_s: float) -> tuple[int, str]:
            if url == "http://router:8000/narwhal/targets":
                raise urllib.error.HTTPError(
                    url,
                    503,
                    "Service Unavailable",
                    Message(),
                    io.BytesIO(json.dumps(refusal).encode()),
                )
            return collection(url, timeout_s)

        for get in (returned, raised):
            with (
                self.subTest(get=get.__name__),
                self.assertRaisesRegex(observe_services.StartupError, re.escape(expected)),
            ):
                observe_readiness._verify_targets(self.services[0], self.contract, get)

    def test_collection_rejects_a_failed_engine_scrape(self) -> None:
        with self.assertRaisesRegex(
            observe_services.StartupError, "e0 reports down: engine scrape failed"
        ):
            observe_readiness._verify_targets(
                self.services[0],
                self.contract,
                self._collection_get(engine_health="down"),
            )

    def test_collection_rejects_a_missing_router_metric(self) -> None:
        with self.assertRaisesRegex(observe_services.StartupError, "returned 0 series"):
            observe_readiness._verify_targets(
                self.services[0],
                self.contract,
                self._collection_get(readiness=[]),
            )

    def test_collection_accepts_a_router_pair_with_one_ready_router(self) -> None:
        pair = ("router-a:8000", "router-b:8000")
        contract = TargetContract(pair, "balancer:8000")
        get = self._collection_get(routers=pair, targets="balancer:8000")
        observe_readiness._verify_targets(self.services[0], contract, get)

    def test_collection_requires_a_target_for_each_router_of_a_pair(self) -> None:
        contract = TargetContract(("router-a:8000", "router-b:8000"), "balancer:8000")
        get = self._collection_get(routers=("router-a:8000",), targets="balancer:8000")
        with self.assertRaisesRegex(observe_services.StartupError, "router targets use"):
            observe_readiness._verify_targets(self.services[0], contract, get)

    def test_collection_rejects_a_pair_with_every_router_down(self) -> None:
        pair = ("router-a:8000", "router-b:8000")
        contract = TargetContract(pair, "balancer:8000")
        get = self._collection_get(routers=pair, targets="balancer:8000", router_health="down")
        with self.assertRaisesRegex(
            observe_services.StartupError,
            "every router target is down: .*router-a:8000 reports down: router scrape failed",
        ):
            observe_readiness._verify_targets(self.services[0], contract, get)

    def test_collection_warns_of_a_down_router_while_the_other_serves(self) -> None:
        pair = ("router-a:8000", "router-b:8000")
        contract = TargetContract(pair, "balancer:8000")
        readiness: list[dict[str, object]] = [
            {"value": [123.0, "1"], "metric": {"instance": "router-a:8000"}},
            # The stopped router's last sample stays in the 5-minute lookback.
            {"value": [123.0, "1"], "metric": {"instance": "router-b:8000"}},
        ]
        get = self._collection_get(
            routers=pair, targets="balancer:8000", down=("router-b:8000",), readiness=readiness
        )
        warnings = observe_readiness._verify_targets(self.services[0], contract, get)
        self.assertEqual(
            warnings,
            ["Prometheus router target router-b:8000 reports down: router scrape failed"],
        )
        self.assertEqual(self.queries, ['narwhal_router_ready{job="narwhal-router"}'])

    def test_a_single_router_must_answer_its_scrape(self) -> None:
        get = self._collection_get(down=("router:8000",))
        with self.assertRaisesRegex(observe_services.StartupError, "router:8000 reports down"):
            observe_readiness._verify_targets(self.services[0], self.contract, get)

    def test_collection_ignores_the_readiness_of_a_router_no_longer_configured(self) -> None:
        """A recreated Prometheus still answers the previous origin's samples for 5 minutes."""
        readiness: list[dict[str, object]] = [
            {"value": [123.0, "1"], "metric": {"instance": "router:8000"}},
            {"value": [123.0, "1"], "metric": {"instance": "old-router:8000"}},
        ]
        get = self._collection_get(readiness=readiness)
        warnings = observe_readiness._verify_targets(self.services[0], self.contract, get)
        self.assertEqual(warnings, [])

    def test_collection_requires_exactly_one_ready_router_of_a_pair(self) -> None:
        pair = ("router-a:8000", "router-b:8000")
        contract = TargetContract(pair, "balancer:8000")
        for values, message in (
            (("0", "0"), "0 routers report narwhal_router_ready 1; expected exactly 1$"),
            (
                ("1", "1"),
                "2 routers report narwhal_router_ready 1; expected exactly 1: "
                "router-a:8000, router-b:8000",
            ),
            (("1",), "returned 1 series; expected one for each of"),
        ):
            with self.subTest(values=values):
                readiness: list[dict[str, object]] = [
                    {"value": [123.0, value], "metric": {"instance": router}}
                    for router, value in zip(pair, values, strict=False)
                ]
                get = self._collection_get(
                    routers=pair, targets="balancer:8000", readiness=readiness
                )
                with self.assertRaisesRegex(observe_services.StartupError, message):
                    observe_readiness._verify_targets(self.services[0], contract, get)

    def test_dashboard_rejects_an_empty_router_selection(self) -> None:
        document = _dashboard()
        router = document["spec"]["variables"][0]["spec"]  # type: ignore[index]
        router["includeAll"] = False
        router["current"] = {"text": "", "value": ""}
        with self.assertRaisesRegex(
            observe_services.StartupError, "default to every configured target"
        ):
            observe_readiness.verify_dashboard_contract(document)

    def test_shipped_dashboard_passes_the_readiness_contract(self) -> None:
        dashboard = json.loads((observe_stack.BASE / "grafana-narwhal.json").read_text())
        observe_readiness.verify_dashboard_contract(
            {"metadata": dashboard["metadata"], "spec": dashboard["spec"]}
        )

    def test_shipped_dashboard_defaults_to_the_discovered_router(self) -> None:
        dashboard = json.loads((observe_stack.BASE / "grafana-narwhal.json").read_text())
        variables = dashboard["spec"]["variables"]
        router = next(
            variable["spec"] for variable in variables if variable["spec"]["name"] == "router"
        )
        self.assertTrue(router["includeAll"])
        self.assertEqual(router["allValue"], ".*")
        self.assertEqual(router["current"], {"text": "All", "value": "$__all"})
        expressions = observe_readiness._expressions(dashboard)
        self.assertFalse(any('instance="$router"' in expression for expression in expressions))
        self.assertTrue(any('instance=~"$router"' in expression for expression in expressions))

    def test_shipped_prometheus_config_discovers_both_target_groups(self) -> None:
        config = (observe_stack.BASE / "prometheus.yml").read_text()
        self.assertIn("/etc/prometheus/targets/router.json", config)
        self.assertIn("url: http://<<targets>>/narwhal/targets", config)
        # The only static list is the Alertmanager's; every scrape target is discovered.
        self.assertEqual(config.count("static_configs:"), 1)
        self.assertIn("        - targets: [<<alertmanagers>>]", config)

    def test_start_writes_targets_after_listener_ownership_check(self) -> None:
        calls: list[str] = []
        stack = mock.Mock(spec=observe_stack.Stack)
        stack.up.side_effect = lambda: calls.append("up")
        stack.retire_others.side_effect = lambda: calls.append("retire")
        launched = {"prometheus": self.prometheus, "grafana": self.grafana}
        with (
            mock.patch.object(
                observe_cli,
                "check_listeners",
                side_effect=lambda services, candidate: calls.append("listeners"),
            ),
            mock.patch.object(observe_cli, "wait_ready", return_value=launched),
            mock.patch.object(observe_cli, "wait_collection"),
        ):
            observe_cli.start(
                {},
                stack,
                self.contract,
                target_writer=lambda contract, tools: calls.append(f"targets {tools}"),
            )
        # The same stack under another project gives up its listeners before they are checked.
        self.assertEqual(calls, ["retire", "listeners", "targets None", "up"])

    def test_start_stages_the_tool_target_from_the_environment(self) -> None:
        stack = mock.Mock(spec=observe_stack.Stack)
        writer = mock.Mock()
        launched = {"prometheus": self.prometheus, "grafana": self.grafana}
        with (
            mock.patch.object(observe_cli, "check_listeners"),
            mock.patch.object(observe_cli, "wait_ready", return_value=launched),
            mock.patch.object(observe_cli, "wait_collection"),
        ):
            observe_cli.start(
                {"NARWHAL_TOOL_METRICS_URL": "http://127.0.0.1:18030"},
                stack,
                self.contract,
                target_writer=writer,
            )
        writer.assert_called_once_with(self.contract, "127.0.0.1:18030")

    def test_start_reports_a_down_router_of_a_pair_as_a_warning(self) -> None:
        stack = mock.Mock(spec=observe_stack.Stack)
        launched = {"prometheus": self.prometheus, "grafana": self.grafana}
        stderr = io.StringIO()
        with (
            mock.patch.object(observe_cli, "check_listeners"),
            mock.patch.object(observe_cli, "wait_ready", return_value=launched),
            mock.patch.object(observe_cli, "wait_collection", return_value=["b reports down"]),
            redirect_stderr(stderr),
        ):
            observe_cli.start({}, stack, self.contract, target_writer=mock.Mock())
        self.assertEqual(stderr.getvalue(), "warning: b reports down\n")

    def test_start_refuses_an_unsafe_tool_url_before_any_change(self) -> None:
        stack = mock.Mock(spec=observe_stack.Stack)
        writer = mock.Mock()
        with (
            mock.patch.object(observe_cli, "check_listeners") as listeners,
            self.assertRaisesRegex(ValueError, "NARWHAL_TOOL_METRICS_URL"),
        ):
            observe_cli.start(
                {"NARWHAL_TOOL_METRICS_URL": "javascript:alert(1)"},
                stack,
                self.contract,
                target_writer=writer,
            )
        listeners.assert_not_called()
        writer.assert_not_called()
        stack.up.assert_not_called()

    def test_grafana_datasource_must_follow_the_prometheus_listener(self) -> None:
        stack = FakeStack(
            {
                "prometheus": [self.prometheus],
                "grafana": [self.grafana],
            }
        )

        def wrong_datasource(url: str, timeout_s: float, **_: object) -> tuple[int, str]:
            if url.endswith("/api/datasources/name/Prometheus"):
                return 200, json.dumps({"type": "prometheus", "url": "http://127.0.0.9:9090"})
            return _healthy_get(url, timeout_s)

        now = 0.0

        def clock() -> float:
            return now

        def sleep(seconds: float) -> None:
            nonlocal now
            now += seconds

        with self.assertRaisesRegex(observe_services.StartupError, "Grafana datasource uses"):
            observe_readiness.wait_ready(
                self.services,
                stack,
                get=wrong_datasource,
                timeout_s=1.0,
                poll_s=1.0,
                clock=clock,
                sleep=sleep,
            )

    def test_provisioning_binds_grafana_to_the_selected_prometheus_listener(self) -> None:
        compose = (observe_stack.BASE / "compose.yml").read_text()
        datasource = (
            observe_stack.BASE / "grafana/provisioning/datasources/prometheus.yml"
        ).read_text()
        self.assertIn(f"image: {observe_services.PROMETHEUS_IMAGE}", compose)
        self.assertIn(f"image: {observe_services.GRAFANA_IMAGE}", compose)
        self.assertIn(f"image: {observe_services.RENDERER_IMAGE}", compose)
        self.assertIn('GF_RENDERING_CALLBACK_URL: "${NARWHAL_GRAFANA_URL', compose)
        self.assertIn(
            'NARWHAL_PROMETHEUS_URL: "${NARWHAL_PROMETHEUS_URL',
            compose,
        )
        self.assertIn("url: $NARWHAL_PROMETHEUS_URL", datasource)

    def test_wildcard_prometheus_bind_uses_loopback_for_grafana(self) -> None:
        for bind, expected in (
            ("0.0.0.0:9090", "http://127.0.0.1:9090"),
            ("[::]:9090", "http://[::1]:9090"),
        ):
            with self.subTest(bind=bind):
                calls: list[dict[str, str]] = []

                def runner(
                    command: list[str], *, calls: list[dict[str, str]] = calls, **kwargs: object
                ) -> CompletedProcess[str]:
                    passed_env = kwargs.get("env")
                    assert isinstance(passed_env, dict)
                    calls.append(passed_env)
                    return CompletedProcess(command, 0, "", "")

                env = {"NARWHAL_PROMETHEUS_LISTEN_ADDRESS": bind}
                observe_stack.ComposeStack(runner, env, self._token()).up()
                self.assertEqual(calls[0]["NARWHAL_PROMETHEUS_URL"], expected)
                self.assertEqual(calls[0]["NARWHAL_PROMETHEUS_LISTEN_ADDRESS"], bind)

                def get(
                    url: str, timeout_s: float, *, expected: str = expected, **_: object
                ) -> tuple[int, str]:
                    if url.endswith("/api/datasources/name/Prometheus"):
                        return 200, json.dumps({"type": "prometheus", "url": expected})
                    return _healthy_get(url, timeout_s)

                stack = FakeStack({"prometheus": [self.prometheus], "grafana": [self.grafana]})
                observe_readiness.wait_ready(
                    observe_services.configured_services(env), stack, get=get
                )

    def _token(self) -> Path:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Path(directory.name) / "observability" / "renderer-token"

    def test_renderer_token_is_private_and_stable(self) -> None:
        path = self._token()
        calls: list[dict[str, str]] = []

        def runner(command: list[str], **kwargs: object) -> CompletedProcess[str]:
            passed_env = kwargs.get("env")
            assert isinstance(passed_env, dict)
            calls.append(passed_env)
            return CompletedProcess(command, 0, "", "")

        observe_stack.ComposeStack(runner, {}, path).up()
        observe_stack.ComposeStack(runner, {}, path).up()
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(len(calls[0]["NARWHAL_RENDERER_TOKEN"]), 64)
        self.assertEqual(calls[0]["NARWHAL_RENDERER_TOKEN"], calls[1]["NARWHAL_RENDERER_TOKEN"])

    def test_grafana_admin_password_is_random_private_and_never_on_a_command_line(self) -> None:
        token = self._token()
        calls: list[tuple[list[str], dict[str, object]]] = []

        def runner(command: list[str], **kwargs: object) -> CompletedProcess[str]:
            calls.append((command, kwargs))
            return CompletedProcess(command, 0, "", "")

        stack = observe_stack.ComposeStack(runner, {}, token)
        stack.up()
        stack.up()
        stack.protect_grafana()
        private = token.parent / "grafana-admin-password"
        mounted = token.parent / "mounts" / "grafana-secrets" / "grafana-admin-password"
        password = private.read_text()
        self.assertRegex(password, r"^[0-9a-f]{64}$")
        self.assertNotEqual(password, "admin")
        self.assertEqual(stat.S_IMODE(private.stat().st_mode), 0o600)
        # The Grafana user reads the copy. The mounts directory keeps other host users out.
        self.assertEqual(mounted.read_text(), password)
        self.assertEqual(stat.S_IMODE(mounted.stat().st_mode), 0o644)
        self.assertEqual(stat.S_IMODE((token.parent / "mounts").stat().st_mode), 0o700)
        command, kwargs = calls[-1]
        reset = ["exec", "-T", "grafana", "grafana", "cli", "admin", "reset-admin-password"]
        self.assertEqual(command[-8:], [*reset, "--password-from-stdin"])
        self.assertEqual(kwargs["input"], password + "\n")
        for command, kwargs in calls:
            self.assertNotIn(password, " ".join(command))
            self.assertNotIn(password, json.dumps(kwargs.get("env") or {}))

    def test_the_rendered_compose_gives_grafana_the_password_file_and_no_default_anonymous(
        self,
    ) -> None:
        compose = yaml.safe_load(observe_stack.COMPOSE_FILE.read_text())
        grafana = compose["services"]["grafana"]
        environment = grafana["environment"]
        self.assertEqual(
            environment["GF_SECURITY_ADMIN_PASSWORD__FILE"],
            "/run/secrets/narwhal/grafana-admin-password",
        )
        self.assertNotIn("GF_SECURITY_ADMIN_PASSWORD", environment)
        self.assertIn("./mounts/grafana-secrets:/run/secrets/narwhal:ro", grafana["volumes"])
        self.assertEqual(
            (environment["GF_AUTH_ANONYMOUS_ENABLED"], environment["GF_AUTH_ANONYMOUS_ORG_ROLE"]),
            ("${NARWHAL_GRAFANA_ANONYMOUS:-false}", "Viewer"),
        )

    def test_grafana_grants_anonymous_viewers_only_on_a_loopback_listener(self) -> None:
        for bind, anonymous in (
            ("127.0.0.1", "true"),
            ("127.0.0.2", "true"),
            ("::1", "true"),
            ("localhost", "true"),
            ("0.0.0.0", "false"),
            ("::", "false"),
            ("198.51.100.7", "false"),
            ("monitor.example", "false"),
        ):
            with self.subTest(bind=bind):
                calls: list[dict[str, str]] = []

                def runner(
                    command: list[str], *, calls: list[dict[str, str]] = calls, **kwargs: object
                ) -> CompletedProcess[str]:
                    passed_env = kwargs.get("env")
                    assert isinstance(passed_env, dict)
                    calls.append(passed_env)
                    return CompletedProcess(command, 0, "", "")

                env = {"NARWHAL_GRAFANA_BIND_ADDRESS": bind, "NARWHAL_GRAFANA_ANONYMOUS": "true"}
                observe_stack.ComposeStack(runner, env, self._token()).up()
                self.assertEqual(calls[0]["NARWHAL_GRAFANA_ANONYMOUS"], anonymous)

    def test_grafana_headers_sign_in_as_admin_with_the_private_password(self) -> None:
        path = self._token()
        stack = observe_stack.ComposeStack(mock.Mock(), {}, path)
        password = observe_stack.admin_password(path.parent / observe_stack.ADMIN_PASSWORD)
        login = base64.b64encode(f"admin:{password}".encode()).decode()
        self.assertEqual(stack.grafana_headers(), {"Authorization": f"Basic {login}"})

    def test_a_changed_prometheus_config_or_rule_file_changes_the_compose_digest(self) -> None:
        config = self._token().parent / "prometheus.yml"
        rules = config.parent / "prometheus-alerts.yml"
        calls: list[dict[str, str]] = []

        def runner(command: list[str], **kwargs: object) -> CompletedProcess[str]:
            passed_env = kwargs.get("env")
            assert isinstance(passed_env, dict)
            calls.append(dict(passed_env))
            return CompletedProcess(command, 0, "", "")

        stack = observe_stack.ComposeStack(runner, {}, self._token(), (config, rules))
        stack.up()
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text("router: a\n")
        rules.write_text("groups: []\n")
        stack.up()
        stack.up()
        config.write_text("router: b\n")
        stack.up()
        rules.write_text("groups: [x]\n")
        stack.up()
        digests = [call["NARWHAL_PROMETHEUS_CONFIG_DIGEST"] for call in calls]
        self.assertEqual(digests[0], "")
        self.assertEqual(len(digests[1]), 64)
        self.assertEqual(digests[1], digests[2])
        self.assertEqual(len(set(digests[2:])), 3)
        compose = observe_stack.COMPOSE_FILE.read_text()
        self.assertIn(
            'narwhal.prometheus-config-digest: "${NARWHAL_PROMETHEUS_CONFIG_DIGEST:-}"', compose
        )

    def test_the_digest_covers_every_file_prometheus_reads_at_start(self) -> None:
        shipped = (observe_stack.BASE / "prometheus.yml").read_text()
        staged = {path.name for path in observe_stack.PROMETHEUS_CONFIG}
        self.assertIn("prometheus.yml", staged)
        for line in shipped.splitlines():
            if line.strip().startswith("- /etc/prometheus/") and line.strip().endswith(".yml"):
                self.assertIn(line.strip()[len("- /etc/prometheus/") :], staged)

    def test_compose_queries_before_up_carry_the_renderer_token(self) -> None:
        path = self._token()
        calls: list[tuple[list[str], dict[str, str]]] = []

        def runner(command: list[str], **kwargs: object) -> CompletedProcess[str]:
            passed_env = kwargs.get("env")
            assert isinstance(passed_env, dict)
            calls.append((command, dict(passed_env)))
            return CompletedProcess(command, 0, "", "")

        self.assertIsNone(observe_stack.ComposeStack(runner, {}, path).container("prometheus"))
        command, env = calls[0]
        self.assertEqual(command[-4:], ["ps", "--all", "--quiet", "prometheus"])
        self.assertIn("NARWHAL_RENDERER_TOKEN", env)
        self.assertEqual(env["NARWHAL_RENDERER_TOKEN"], path.read_text().strip())

    def test_wildcard_grafana_bind_uses_loopback_for_render_callback(self) -> None:
        for bind, expected, renderer in (
            ("0.0.0.0", "http://127.0.0.1:3000", "127.0.0.1:8081"),
            ("[::]", "http://[::1]:3000", "[::1]:8081"),
            ("127.0.0.2", "http://127.0.0.2:3000", "127.0.0.2:8081"),
        ):
            with self.subTest(bind=bind):
                calls: list[dict[str, str]] = []

                def runner(
                    command: list[str], *, calls: list[dict[str, str]] = calls, **kwargs: object
                ) -> CompletedProcess[str]:
                    passed_env = kwargs.get("env")
                    assert isinstance(passed_env, dict)
                    calls.append(passed_env)
                    return CompletedProcess(command, 0, "", "")

                observe_stack.ComposeStack(
                    runner, {"NARWHAL_GRAFANA_BIND_ADDRESS": bind}, self._token()
                ).up()
                self.assertEqual(calls[0]["NARWHAL_GRAFANA_URL"], expected)
                self.assertEqual(calls[0]["NARWHAL_RENDERER_ADDRESS"], renderer)

    def test_container_change_rejects_an_unrelated_response(self) -> None:
        replacement = _container("x" * 64, observe_services.GRAFANA_IMAGE)
        stack = FakeStack(
            {
                "prometheus": [self.prometheus],
                "grafana": [self.grafana, replacement],
            }
        )
        with self.assertRaisesRegex(observe_services.StartupError, "container changed"):
            observe_readiness.wait_ready(self.services, stack, get=_healthy_get)

    def test_stopped_container_ends_readiness_before_timeout(self) -> None:
        exited = _container("g" * 64, observe_services.GRAFANA_IMAGE, status="exited")
        stack = FakeStack(
            {
                "prometheus": [self.prometheus],
                "grafana": [self.grafana, self.grafana, exited],
            }
        )
        calls = 0

        def starting_get(url: str, timeout_s: float, **_: object) -> tuple[int, str]:
            nonlocal calls
            if url.endswith("/api/health"):
                calls += 1
                raise urllib.error.URLError("starting")
            return _healthy_get(url, timeout_s)

        now = 0.0

        def clock() -> float:
            return now

        def sleep(seconds: float) -> None:
            nonlocal now
            now += seconds

        with self.assertRaisesRegex(observe_services.StartupError, "entered exited"):
            observe_readiness.wait_ready(
                self.services,
                stack,
                get=starting_get,
                timeout_s=30.0,
                poll_s=1.0,
                clock=clock,
                sleep=sleep,
            )
        self.assertEqual(calls, 1)
        self.assertEqual(now, 1.0)

    def test_main_reports_startup_failure(self) -> None:
        stderr = io.StringIO()
        with (
            mock.patch.object(observe_cli, "load_contract", return_value=self.contract),
            mock.patch.object(observe_cli, "ComposeStack"),
            mock.patch.object(observe_cli, "compose_problem", return_value=None),
            mock.patch.object(
                observe_cli, "start", side_effect=observe_services.StartupError("occupied")
            ),
            redirect_stderr(stderr),
        ):
            code = observe_cli.main(["--router-url", "http://router:8000"])
        self.assertEqual(code, 1)
        self.assertIn("observability startup failed: occupied", stderr.getvalue())

    def test_a_host_without_compose_v2_is_named_before_the_stack_starts(self) -> None:
        def missing(command: list[str]) -> CompletedProcess[str]:
            return CompletedProcess(command, 1, "", "docker: unknown command: docker compose\n")

        problem = observe_stack.compose_problem(missing)
        self.assertIn("docker: unknown command: docker compose", problem or "")
        self.assertIn("docker-compose-plugin", problem or "")
        self.assertIsNone(
            observe_stack.compose_problem(lambda command: CompletedProcess(command, 0, "", ""))
        )
        stderr = io.StringIO()
        with (
            mock.patch.object(observe_cli, "compose_problem", return_value="no compose"),
            mock.patch.object(observe_cli, "start") as started,
            redirect_stderr(stderr),
        ):
            code = observe_cli.main(["--router-url", "http://router:8000"])
        self.assertEqual(code, 1)
        started.assert_not_called()
        self.assertIn("observability startup failed: no compose", stderr.getvalue())

    def test_compose_commands_have_explicit_deadlines(self) -> None:
        calls: list[tuple[list[str], object]] = []

        def runner(command: list[str], **kwargs: object) -> CompletedProcess[str]:
            calls.append((command, kwargs.get("timeout")))
            return CompletedProcess(command, 0, "", "")

        stack = observe_stack.ComposeStack(runner, token_path=self._token())
        stack.up()
        self.assertIsNone(stack.container("prometheus"))
        self.assertEqual(calls[0][1], observe_stack.COMPOSE_UP_TIMEOUT_S)
        self.assertEqual(calls[1][1], observe_services.COMMAND_TIMEOUT_S)

    def test_the_project_is_named_after_the_fleet_in_composes_alphabet(self) -> None:
        compose_rule = re.compile(r"[a-z0-9][a-z0-9_-]*")
        self.assertEqual(
            observe_stack.project_name("first-fleet"), "narwhal-observability-first-fleet"
        )
        names = {fleet: observe_stack.project_name(fleet) for fleet in ("a.b", "a-b", "a_b")}
        for name in names.values():
            self.assertRegex(name, compose_rule)
        # A `.` that Compose does not take never makes two fleets one project.
        self.assertEqual(len(set(names.values())), 3)

    def test_stacks_of_two_fleets_run_every_compose_command_in_their_own_project(self) -> None:
        commands: list[list[str]] = []

        def runner(command: list[str], **kwargs: object) -> CompletedProcess[str]:
            commands.append(command)
            return CompletedProcess(command, 0, "", "")

        for fleet in ("blue", "green"):
            stack = observe_stack.ComposeStack(runner, {}, self._token(), fleet=fleet)
            stack.up()
            stack.container("prometheus")
            stack.protect_grafana()
        projects = [
            command[command.index("--project-name") + 1]
            for command in commands
            if command[:2] == ["docker", "compose"]
        ]
        self.assertEqual(
            projects,
            ["narwhal-observability-blue"] * 3 + ["narwhal-observability-green"] * 3,
        )

    @staticmethod
    def _docker(containers: dict[str, dict[str, str]], commands: list[list[str]]) -> Callable:
        """Return a runner that answers `docker ps` from the containers' labels as Docker does."""

        def runner(command: list[str], **kwargs: object) -> CompletedProcess[str]:
            commands.append(command)
            if command[:2] != ["docker", "ps"]:
                return CompletedProcess(command, 0, "", "")
            wanted = [
                command[index + 1].removeprefix("label=").partition("=")
                for index, word in enumerate(command)
                if word == "--filter"
            ]
            template = command[command.index("--format") + 1]
            lines = []
            for cid, labels in containers.items():
                if all(
                    key in labels and (not sep or labels[key] == value)
                    for key, sep, value in wanted
                ):
                    line = template.replace("{{.ID}}", cid)
                    line = re.sub(
                        r'\{\{\.Label "([^"]+)"\}\}',
                        lambda match, labels=labels: labels.get(match.group(1), ""),
                        line,
                    )
                    lines.append(line + "\n")
            return CompletedProcess(command, 0, "".join(lines), "")

        return runner

    @staticmethod
    def _labels(project: str, working_dir: str) -> dict[str, str]:
        return {
            "com.docker.compose.project": project,
            "com.docker.compose.project.working_dir": working_dir,
            "com.docker.compose.project.config_files": f"{working_dir}/compose.yml",
            "com.docker.compose.service": "prometheus",
        }

    def test_retire_removes_other_projects_that_ran_from_this_state_directory(self) -> None:
        commands: list[list[str]] = []
        state = str(observe_stack.STATE.resolve())
        stack_project = observe_stack.project_name("blue")
        containers = {
            "old2": self._labels("narwhal-observability-renamed", state),
            "own1": self._labels(stack_project, state),
            "other": self._labels("narwhal-observability-other", "/srv/elsewhere/runs/x"),
        }
        stack = observe_stack.ComposeStack(
            self._docker(containers, commands), {}, self._token(), fleet="blue"
        )
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            stack.retire_others()
        self.assertEqual(commands[1], ["docker", "rm", "--force", "old2"])
        self.assertEqual(len(commands), 2)
        self.assertIn("Compose project narwhal-observability-renamed", stderr.getvalue())
        self.assertIn("Its volumes stay.", stderr.getvalue())

    def test_retire_removes_the_release_0_13_stack_started_from_its_checkout(self) -> None:
        commands: list[list[str]] = []
        # Release 0.13.0 ran `docker compose --project-directory <checkout>/tools/observability`
        # without a project name, so Compose named the project after that directory.
        checkout = "/home/operator/narwhal-0.13.0/tools/observability"
        containers = {
            f"old-{service}": {
                **self._labels("observability", checkout),
                "com.docker.compose.service": service,
            }
            for service in ("prometheus", "grafana", "renderer")
        }
        containers["unrelated"] = self._labels("observability", "/srv/observability")
        stack = observe_stack.ComposeStack(
            self._docker(containers, commands), {}, self._token(), fleet="blue"
        )
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            stack.retire_others()
        self.assertEqual(
            commands[1],
            ["docker", "rm", "--force", "old-prometheus", "old-grafana", "old-renderer"],
        )
        self.assertIn(
            f"Compose project observability, which ran this stack from {checkout}",
            stderr.getvalue(),
        )

    def test_retire_leaves_the_host_alone_when_only_this_project_ran_here(self) -> None:
        commands: list[list[str]] = []
        state = str(observe_stack.STATE.resolve())
        containers = {"own1": self._labels(observe_stack.project_name("blue"), state)}
        stack = observe_stack.ComposeStack(
            self._docker(containers, commands), {}, self._token(), fleet="blue"
        )
        stack.retire_others()
        self.assertEqual(len(commands), 1)

    def test_main_names_the_project_after_the_fleet_name(self) -> None:
        with (
            mock.patch.dict(os.environ, {"NARWHAL_FLEET_NAME": "env-fleet"}, clear=True),
            mock.patch.object(observe_cli, "ComposeStack") as stack,
            mock.patch.object(observe_cli, "compose_problem", return_value=None),
            mock.patch.object(observe_cli, "start"),
        ):
            argv = ["--router-url", "http://a:8000"]
            self.assertEqual(observe_cli.main(argv), 0)
            self.assertEqual(stack.call_args.kwargs["fleet"], "env-fleet")
            self.assertEqual(observe_cli.main([*argv, "--fleet-name", "flag-fleet"]), 0)
            self.assertEqual(stack.call_args.kwargs["fleet"], "flag-fleet")

    def test_main_reads_every_router_of_a_pair_and_the_targets_origin(self) -> None:
        cases = (
            (["--router-url", "http://a:8000", "--router-url", "http://b:8000"], {}),
            ([], {"NARWHAL_ROUTER_URL": "http://a:8000,http://b:8000"}),
        )
        for argv, env in cases:
            with (
                self.subTest(argv=argv),
                mock.patch.dict(
                    os.environ, {**env, "NARWHAL_TARGETS_URL": "http://lb:8000"}, clear=True
                ),
                mock.patch.object(observe_cli, "ComposeStack"),
                mock.patch.object(observe_cli, "compose_problem", return_value=None),
                mock.patch.object(observe_cli, "start") as start,
            ):
                self.assertEqual(observe_cli.main(argv), 0)
            contract = start.call_args.args[2]
            self.assertEqual(contract, TargetContract(("a:8000", "b:8000"), "lb:8000"))

    def test_main_refuses_a_pair_without_the_targets_origin(self) -> None:
        stderr = io.StringIO()
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(observe_cli, "start") as start,
            redirect_stderr(stderr),
        ):
            code = observe_cli.main(["--router-url", "http://a:8000,http://b:8000"])
        self.assertEqual(code, 1)
        self.assertIn("a router pair requires --targets-url", stderr.getvalue())
        start.assert_not_called()

    def test_main_reports_command_timeout(self) -> None:
        stderr = io.StringIO()
        timeout = TimeoutExpired(["docker", "compose", "up", "-d"], 300.0)
        with (
            mock.patch.object(observe_cli, "load_contract", return_value=self.contract),
            mock.patch.object(observe_cli, "ComposeStack"),
            mock.patch.object(observe_cli, "compose_problem", return_value=None),
            mock.patch.object(observe_cli, "start", side_effect=timeout),
            redirect_stderr(stderr),
        ):
            code = observe_cli.main(["--router-url", "http://router:8000"])
        self.assertEqual(code, 1)
        self.assertIn(
            "command exceeded 300s: docker compose up -d",
            stderr.getvalue(),
        )
