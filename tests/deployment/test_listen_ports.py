"""plan's check of the ports a fleet on SSH hosts listens on."""

from __future__ import annotations

import base64
import json
import unittest
from typing import Any

from narwhal.deployment import listen_ports, remote
from narwhal.deployment.hosts import Host
from narwhal.deployment.listen_ports import Listener

ROUTER_HOST = Host("node-1", "NARWHAL_NODE_1_SSH", None, ("engine-1", "router"))
STANDBY_HOST = Host("node-2", "NARWHAL_NODE_2_SSH", None, ("engine-2", "standby-router"))
ENV = {
    "NARWHAL_ROUTER_URL": "http://192.0.2.1:8000",
    "NARWHAL_STANDBY_ROUTER_URL": "http://192.0.2.2:8000",
    "NARWHAL_NODE_2_ENGINE_PORT": "8102",
}
OLD_PROMETHEUS = {
    "Id": "a" * 64,
    "Name": "/observability-prometheus-1",
    "Config": {
        "Image": "prom/prometheus:v3.0.0",
        "Cmd": ["--config.file=/etc/prometheus/prometheus.yml", "--web.listen-address=:9090"],
        "Env": ["PATH=/bin"],
    },
}
OLD_GRAFANA = {
    "Id": "b" * 64,
    "Name": "/observability-grafana-1",
    "Config": {"Image": "grafana/grafana:12.0.0", "Cmd": [], "Env": ["GF_SERVER_HTTP_ADDR=::"]},
}


class FakeSSH:
    """Answers the port check's one script with the files a host would return."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.scripts: list[tuple[str, str]] = []

    def run(self, host: Host, stage: str, operation: str, script: str, **_: Any) -> str:
        self.scripts.append((host.id, operation))
        return "\n".join(
            f"{remote.FILE}{name} {base64.b64encode(data).decode()}"
            for name, data in self.files.items()
        )


def answer(
    listeners: str = "",
    containers: list[dict[str, Any]] | None = None,
    inspected: list[dict[str, Any]] | None = None,
    *,
    docker: int = 0,
) -> dict[str, bytes]:
    return {
        "info": b'["name=seccomp,profile=builtin"]' if docker == 0 else b"",
        "info.err": b"" if docker == 0 else b"permission denied",
        "info.status": f"{docker}\n".encode(),
        "listeners": listeners.encode(),
        "containers": "".join(json.dumps(c) + "\n" for c in containers or []).encode(),
        "inspect": json.dumps(inspected or []).encode(),
    }


def ss(address: str, users: str = "") -> str:
    return f"LISTEN 0 4096 {address} 0.0.0.0:* {users}\n"


class WantedTests(unittest.TestCase):
    def test_each_role_listens_on_its_ports(self):
        found = listen_ports.wanted(ENV, [ROUTER_HOST, STANDBY_HOST])
        self.assertEqual(
            {(p.number, p.process, p.address) for p in found["node-1"]},
            {
                # Engine 1 takes the default ports where the fleet names none.
                (8001, "engine-1", None),
                (5601, "engine-1", None),
                (9001, "sidecar-1", None),
                (8000, "router", "192.0.2.1"),
                (9090, "monitoring", "127.0.0.1"),
                (3000, "monitoring", "127.0.0.1"),
                (8081, "monitoring", "127.0.0.1"),
            },
        )
        self.assertEqual(
            {(p.number, p.process) for p in found["node-2"]},
            {(8102, "engine-2"), (5602, "engine-2"), (9002, "sidecar-2"), (8000, "router")},
        )

    def test_the_monitoring_stack_takes_the_fleet_s_listeners(self):
        env = {
            **ENV,
            "NARWHAL_GRAFANA_BIND_ADDRESS": "0.0.0.0",
            "NARWHAL_PROMETHEUS_LISTEN_ADDRESS": "127.0.0.2:19090",
        }
        found = listen_ports.wanted(env, [ROUTER_HOST])["node-1"]
        monitoring = {(p.what, p.number, p.address) for p in found if p.process == "monitoring"}
        self.assertEqual(
            monitoring,
            {
                ("Prometheus", 19090, "127.0.0.2"),
                ("Grafana", 3000, "0.0.0.0"),
                # The renderer listens on loopback beside a Grafana on every address.
                ("Grafana's image renderer", 8081, "127.0.0.1"),
            },
        )
        env["NARWHAL_GRAFANA_BIND_ADDRESS"] = "::"
        [renderer] = [
            p for p in listen_ports.wanted(env, [ROUTER_HOST])["node-1"] if p.number == 8081
        ]
        self.assertEqual(renderer.address, "::1")


class ParseTests(unittest.TestCase):
    def test_ss_names_the_process_it_can_see(self):
        found = listen_ports.parse_ss(
            ss("127.0.0.1:9090")
            + ss("[::]:3000", 'users:(("grafana",pid=4242,fd=8))')
            + ss("127.0.0.53%lo:53")
            + "ESTAB 0 0 192.0.2.1:22 198.51.100.7:50000\n"
        )
        self.assertEqual(
            found,
            [
                Listener("127.0.0.1", 9090),
                Listener("::", 3000, "process grafana (PID 4242)"),
                Listener("127.0.0.53", 53),
            ],
        )

    def test_proc_net_tcp_gives_listeners_without_processes(self):
        text = (
            "  sl  local_address rem_address   st tx_queue rx_queue\n"
            "   0: 0100007F:2382 00000000:0000 0A 00000000:00000000 00:00000000\n"
            "   1: 0100007F:0016 0200A8C0:C350 01 00000000:00000000 00:00000000\n"
            "   0: 00000000000000000000000000000000:0BB8 00000000000000000000000000000000:0000 "
            "0A 00000000:00000000\n"
        )
        self.assertEqual(
            listen_ports.parse_proc(text), [Listener("127.0.0.1", 9090), Listener("::", 3000)]
        )


class CheckHostTests(unittest.TestCase):
    def check(self, files: dict[str, bytes], own: dict[str, set[str]] | None = None) -> list[str]:
        ports = listen_ports.wanted(ENV, [ROUTER_HOST])["node-1"]
        ssh = FakeSSH(files)
        problems = listen_ports.check_host(ssh, ROUTER_HOST, ports, own or {})  # type: ignore[arg-type]
        # Docker and the ports are read in one round trip.
        self.assertEqual(ssh.scripts, [("node-1", listen_ports.OPERATION)])
        return problems

    def test_free_ports_pass(self):
        # Another address of the router's port, and an unrelated port, hold nothing.
        self.assertEqual(self.check(answer(ss("192.0.2.9:8000") + ss("0.0.0.0:22"))), [])

    def test_an_older_monitoring_stack_is_named(self):
        listeners = ss("127.0.0.1:9090") + ss("[::]:3000")
        problems = self.check(answer(listeners, inspected=[OLD_PROMETHEUS, OLD_GRAFANA]))
        self.assertEqual(
            problems,
            [
                "port 9090, where Prometheus will listen, is held by container "
                "observability-prometheus-1 (prom/prometheus:v3.0.0); stop it, or give "
                "Prometheus another port or address",
                "port 3000, where Grafana will listen, is held by container "
                "observability-grafana-1 (grafana/grafana:12.0.0); stop it, or give Grafana "
                "another address; Grafana's port is 3000 and the renderer's 8081",
            ],
        )

    def test_a_process_ss_names_and_a_published_port_are_named(self):
        listeners = ss("0.0.0.0:8001", 'users:(("python3",pid=777,fd=3))') + ss("0.0.0.0:9001")
        published = {
            "ID": "c" * 64,
            "Names": "web",
            "Image": "nginx",
            "Ports": "0.0.0.0:9001->80/tcp",
        }
        problems = self.check(answer(listeners, [published]))
        self.assertEqual(
            [problem.split(";")[0] for problem in problems],
            [
                "port 8001, where engine-1's HTTP server will listen, is held by process python3 "
                "(PID 777)",
                "port 9001, where engine 1's attestation sidecar will listen, is held by "
                "container web (nginx)",
            ],
        )

    def test_the_run_s_own_containers_hold_their_ports(self):
        listeners = ss("0.0.0.0:8001") + ss("192.0.2.1:8000") + ss("127.0.0.1:9090")
        running = [{"ID": "d" * 64}, {"ID": "e" * 64}, {"ID": "f" * 64}]
        own = {"engine-1": {"d" * 64}, "router": {"e" * 64}, "monitoring": {"f" * 12}}
        self.assertEqual(self.check(answer(listeners, running), own), [])
        # A recorded container that no longer runs holds nothing; the run reports the holder.
        problems = self.check(answer(listeners, running[1:]), own)
        self.assertEqual(len(problems), 1)
        self.assertTrue(problems[0].startswith("port 8001, where engine-1's HTTP server"))

    def test_an_unnamed_holder_lists_the_other_host_network_containers(self):
        mystery = {"Id": "9" * 64, "Name": "/cache", "Config": {"Image": "cache:1", "Cmd": []}}
        problems = self.check(answer(ss("*:8000"), inspected=[mystery]))
        self.assertIn(
            "held by a process the SSH user cannot name, perhaps one of the host-network "
            "containers container cache (cache:1)",
            problems[0],
        )
        problems = self.check(answer(ss("*:8000")))
        self.assertIn("run ss -ltnp as root on the host", problems[0])

    def test_docker_problems_come_first(self):
        problems = self.check(answer(ss("*:8000"), docker=1))
        self.assertTrue(problems[0].startswith("the user cannot reach the Docker daemon"))
        self.assertTrue(problems[1].startswith("port 8000, where the router will listen"))


class RecordedTests(unittest.TestCase):
    def test_passed_stages_name_their_containers(self):
        record = {
            "stages": {
                "router-start[node-1]": {
                    "status": "passed",
                    "processes": [{"name": "router", "host": "node-1", "container_id": "e1"}],
                    "products": {},
                },
                "engine-start[engine-1]": {
                    "status": "failed",
                    "processes": [{"name": "engine-1", "host": "node-1", "container_id": "x"}],
                    "products": {},
                },
                "monitoring": {
                    "status": "passed",
                    "processes": [],
                    "products": {
                        "monitoring_identity": {
                            "host": "node-1",
                            "containers": {"grafana": "g1", "prometheus": "p1"},
                        }
                    },
                },
            }
        }
        self.assertEqual(
            listen_ports.recorded(record),
            {"node-1": {"router": {"e1"}, "monitoring": {"g1", "p1"}}},
        )


if __name__ == "__main__":
    unittest.main()
