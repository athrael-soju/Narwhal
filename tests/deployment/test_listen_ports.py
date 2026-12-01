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
BALANCER_HOST = Host("node-3", "NARWHAL_LOAD_BALANCER_SSH", None, ("load-balancer", "witness"))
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

    def test_engine_hosts_with_an_edge_between_them_take_the_fabric_test_port(self):
        env = {**ENV, "NARWHAL_FABRIC_TEST_PORT": "5201"}
        found = listen_ports.wanted(env, [ROUTER_HOST, STANDBY_HOST, BALANCER_HOST])
        for host in ("node-1", "node-2"):
            [port] = [p for p in found[host] if p.number == 5201]
            self.assertEqual(
                (port.what, port.address), ("fabric qualification's test listener", None)
            )
        # A host without an engine runs no sample, and one engine host has no edge to sample.
        self.assertEqual([p for p in found["node-3"] if p.number == 5201], [])
        alone = listen_ports.wanted(env, [ROUTER_HOST])["node-1"]
        self.assertEqual([p for p in alone if p.number == 5201], [])

    def test_a_port_names_the_variable_of_the_address_its_process_binds(self):
        env = {**ENV, "NARWHAL_LOAD_BALANCER_URL": "http://192.0.2.3:8080"}
        env["NARWHAL_WITNESS_URL"] = "http://192.0.2.3:8470"
        found = listen_ports.wanted(env, [ROUTER_HOST, STANDBY_HOST, BALANCER_HOST])
        binds = {p.what: p.binds for ports in found.values() for p in ports if p.binds}
        self.assertEqual(
            binds,
            {
                "the router": "NARWHAL_ROUTER_URL",
                "the standby router": "NARWHAL_STANDBY_ROUTER_URL",
                "the load balancer": "NARWHAL_LOAD_BALANCER_URL",
                "Prometheus": "NARWHAL_PROMETHEUS_LISTEN_ADDRESS",
                "Grafana": "NARWHAL_GRAFANA_BIND_ADDRESS",
            },
        )


class AskedTests(unittest.TestCase):
    IMAGE = "registry.example/engine@sha256:" + "1" * 64

    def asked(self, env: dict[str, str], pulled: Any = ()) -> listen_ports.Asked:
        ports = listen_ports.wanted(env, [ROUTER_HOST])["node-1"]
        return listen_ports.asked(env, ROUTER_HOST, ports, pulled)

    def test_a_host_is_asked_about_names_checkpoints_and_engine_images(self):
        env = {
            "NARWHAL_ROUTER_URL": "http://router.example:8000",
            "NARWHAL_GRAFANA_BIND_ADDRESS": "grafana.example",
            "NARWHAL_MODEL_DIR": "/models/served",
            "NARWHAL_ENGINE_IMAGE": self.IMAGE,
        }
        self.assertEqual(
            self.asked(env),
            listen_ports.Asked(
                ("router.example", "grafana.example"),
                (("/models/served", ("engine-1",)),),
                ((self.IMAGE, ("engine-1",)),),
                project="narwhal-observability-default",
            ),
        )

    def test_what_a_stage_brings_is_not_asked_about(self):
        env = {**ENV, "NARWHAL_MODEL_DIR": "/models/served", "NARWHAL_ENGINE_IMAGE": self.IMAGE}
        # The model stage stages the checkpoint of a fleet that names a source.
        staged = self.asked({**env, "NARWHAL_MODEL_SOURCE": "hf://org/model"})
        self.assertEqual(staged.directories, ())
        # The images stage pulls the release's tested engine image.
        self.assertEqual(self.asked(env, pulled=(self.IMAGE,)).images, ())
        # Without the release manifest, nothing tells which image a stage pulls.
        self.assertEqual(self.asked(env, pulled=None).images, ())
        # Addresses need no resolving.
        self.assertEqual(self.asked(env).names, ())

    def test_the_script_quotes_what_it_asks(self):
        asks = listen_ports.Asked(("a.example",), (("/models/it's", ("engine-1",)),))
        script = listen_ports.script(asks)
        self.assertIn('getent ahosts a.example > "$d/name.0"', script)
        self.assertIn("""[ ! -d '/models/it'"'"'s' ]""", script)
        self.assertEqual(listen_ports.script(listen_ports.Asked()), listen_ports.SCRIPT)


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
                Listener("::", 3000, "process grafana (PID 4242)", 4242),
                Listener("127.0.0.53", 53),
            ],
        )

    def test_a_listening_process_s_control_group_names_its_container(self):
        cid = "a" * 64
        found = listen_ports.parse_cgroups(
            f"11 0::/system.slice/docker-{cid}.scope \n"
            f"12 12:pids:/docker/{cid} 0::/docker/{cid} \n"
            "13 0::/system.slice/sshd.service \n"
            "14 \n"
            "not a line\n"
        )
        # A process whose control group could not be read is left out, not called the host's.
        self.assertEqual(found, {11: cid, 12: cid, 13: ""})

    def test_a_listener_on_an_ipv4_mapped_address_holds_the_ipv4_address(self):
        self.assertTrue(listen_ports._overlaps("192.0.2.1", "::ffff:192.0.2.1"))
        self.assertFalse(listen_ports._overlaps("192.0.2.1", "::ffff:192.0.2.2"))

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

    def test_addresses_come_from_ip_or_from_hostname(self):
        from_ip = (
            "1: lo    inet 127.0.0.1/8 scope host lo\\       valid_lft forever\n"
            "2: eth0    inet 192.0.2.5/24 brd 192.0.2.255 scope global eth0\\ valid_lft forever\n"
            "2: eth0    inet6 fe80::1/64 scope link \\       valid_lft forever\n"
        )
        self.assertEqual(
            {str(a) for a in listen_ports.parse_addresses(from_ip)},
            {"127.0.0.1", "192.0.2.5", "fe80::1"},
        )
        self.assertEqual(
            {str(a) for a in listen_ports.parse_addresses("192.0.2.5 2001:db8::5 \n")},
            {"192.0.2.5", "2001:db8::5"},
        )
        self.assertEqual(listen_ports.parse_addresses(""), set())


ADDRESSES = (
    b"1: lo    inet 127.0.0.1/8 scope host lo\n2: eth0    inet 192.0.2.1/24 scope global eth0\n"
)


class HeldAddressTests(unittest.TestCase):
    """Each address a router, the load balancer, Prometheus or Grafana binds is one the host holds.

    `plan` refuses a bind to any other address, before the last stages of a run.
    """

    def check(self, env: dict[str, str], files: dict[str, bytes]) -> list[str]:
        ports = listen_ports.wanted(env, [ROUTER_HOST])["node-1"]
        asks = listen_ports.asked(env, ROUTER_HOST, ports)
        return listen_ports.inspect_host(FakeSSH(files), ROUTER_HOST, ports, {}, asks).problems  # type: ignore[arg-type]

    def test_an_address_the_host_does_not_hold_is_a_problem(self):
        env = {**ENV, "NARWHAL_ROUTER_URL": "http://192.0.2.9:8000"}
        self.assertEqual(
            self.check(env, {**answer(), "addresses": ADDRESSES}),
            [
                "the router will listen on 192.0.2.9, an address this host does not hold; it "
                "holds 127.0.0.1, 192.0.2.1, so set NARWHAL_ROUTER_URL to one of them"
            ],
        )
        env = {**ENV, "NARWHAL_GRAFANA_BIND_ADDRESS": "192.0.2.77"}
        env["NARWHAL_PROMETHEUS_LISTEN_ADDRESS"] = "192.0.2.78:9090"
        self.assertEqual(
            self.check(env, {**answer(), "addresses": ADDRESSES}),
            [
                "Prometheus will listen on 192.0.2.78, an address this host does not hold; it "
                "holds 127.0.0.1, 192.0.2.1, so set NARWHAL_PROMETHEUS_LISTEN_ADDRESS to one "
                "of them, or to 0.0.0.0 for every address",
                "Grafana will listen on 192.0.2.77, an address this host does not hold; it "
                "holds 127.0.0.1, 192.0.2.1, so set NARWHAL_GRAFANA_BIND_ADDRESS to one of "
                "them, or to 0.0.0.0 for every address",
            ],
        )

    def test_held_loopback_and_every_address_pass(self):
        for grafana in ("192.0.2.1", "127.0.0.2", "0.0.0.0", "::", "[::]"):
            with self.subTest(grafana=grafana):
                env = {**ENV, "NARWHAL_GRAFANA_BIND_ADDRESS": grafana}
                self.assertEqual(self.check(env, {**answer(), "addresses": ADDRESSES}), [])

    def test_a_host_that_lists_no_address_is_not_judged(self):
        env = {**ENV, "NARWHAL_ROUTER_URL": "http://192.0.2.9:8000"}
        self.assertEqual(self.check(env, answer()), [])
        self.assertEqual(self.check(env, {**answer(), "addresses": b""}), [])

    def test_a_name_the_host_cannot_resolve_is_a_problem(self):
        env = {**ENV, "NARWHAL_GRAFANA_BIND_ADDRESS": "grafana.example"}
        files = {**answer(), "addresses": ADDRESSES, "name.0": b"", "name.0.status": b"2\n"}
        self.assertEqual(
            self.check(env, files),
            [
                "Grafana will listen on grafana.example, a name this host cannot resolve; it "
                "holds 127.0.0.1, 192.0.2.1, so set NARWHAL_GRAFANA_BIND_ADDRESS to one of "
                "them, or to 0.0.0.0 for every address, or add the name to the host's "
                "/etc/hosts"
            ],
        )

    def test_a_name_must_resolve_to_an_address_the_host_holds(self):
        env = {**ENV, "NARWHAL_ROUTER_URL": "http://router.example:8000"}
        files = {**answer(), "addresses": ADDRESSES, "name.0.status": b"0\n"}
        other = b"192.0.2.9       STREAM router.example\n192.0.2.9       DGRAM\n"
        self.assertEqual(
            self.check(env, {**files, "name.0": other}),
            [
                "the router will listen on router.example, which this host resolves to "
                "192.0.2.9, no address it holds; it holds 127.0.0.1, 192.0.2.1, so set "
                "NARWHAL_ROUTER_URL to one of them"
            ],
        )
        own = b"192.0.2.1       STREAM router.example\n"
        self.assertEqual(self.check(env, {**files, "name.0": own}), [])
        # A host without getent gives no answer to judge by.
        self.assertEqual(self.check(env, {**files, "name.0": b"", "name.0.status": b"127\n"}), [])


STAGED_ENV = {
    **ENV,
    "NARWHAL_MODEL_DIR": "/models/served",
    "NARWHAL_ENGINE_IMAGE": "sha256:" + "2" * 64,
}


class StagedTests(unittest.TestCase):
    """The checkpoint directory and the engine image that no stage brings are on the host."""

    IMAGE = STAGED_ENV["NARWHAL_ENGINE_IMAGE"]
    HOST = Host("node-1", "NARWHAL_NODE_1_SSH", None, ("engine-1", "engine-2", "router"))

    def check(self, files: dict[str, bytes], env: dict[str, str] | None = None) -> list[str]:
        env = env or STAGED_ENV
        ports = listen_ports.wanted(env, [self.HOST])["node-1"]
        asks = listen_ports.asked(env, self.HOST, ports)
        return listen_ports.inspect_host(FakeSSH(files), self.HOST, ports, {}, asks).problems  # type: ignore[arg-type]

    def test_a_host_that_holds_both_passes(self):
        self.assertEqual(
            self.check({**answer(), "directory.0": b"present\n", "image.0": b"0\n"}), []
        )

    def test_a_missing_or_empty_checkpoint_directory_is_a_problem(self):
        for state, lacks in (("absent", "does not exist"), ("empty", "holds no file")):
            with self.subTest(state=state):
                files = {**answer(), "directory.0": f"{state}\n".encode(), "image.0": b"0\n"}
                self.assertEqual(
                    self.check(files),
                    [
                        "the model directory /models/served, which engine-1 and engine-2 "
                        f"serve, {lacks} on this host, and the fleet names no model source to "
                        "stage it from; stage the checkpoint there, or set NARWHAL_MODEL_SOURCE"
                    ],
                )

    def test_a_fleet_with_a_model_source_may_lack_the_directory(self):
        env = {**STAGED_ENV, "NARWHAL_MODEL_SOURCE": "hf://org/model"}
        self.assertEqual(self.check({**answer(), "image.0": b"0\n"}, env), [])

    def test_an_engine_image_the_host_lacks_is_a_problem(self):
        files = {**answer(), "directory.0": b"present\n", "image.0": b"1\n"}
        self.assertEqual(
            self.check(files),
            [
                f"the engine image {self.IMAGE}, which engine-1 and engine-2 run, is not on "
                "this host, and the release does not pull it; pull or load it there, or set "
                "NARWHAL_ENGINE_IMAGE to an image the host holds"
            ],
        )

    def test_a_docker_daemon_that_gives_no_answer_leaves_the_image_unjudged(self):
        problems = self.check({**answer(docker=1), "directory.0": b"present\n"})
        self.assertEqual(len(problems), 1, problems)
        self.assertTrue(problems[0].startswith("the user cannot reach the Docker daemon"))


class UcxRangeTests(unittest.TestCase):
    """A ucx_tcp engine's UCX TCP port range needs ports no listener or connection takes."""

    HOST = Host("node-1", "NARWHAL_NODE_1_SSH", None, ("engine-1", "engine-2", "router"))

    def problems(self, env: dict[str, str], local: frozenset[int] = frozenset()) -> list[str]:
        ports = listen_ports.wanted(env, [self.HOST])["node-1"]
        return listen_ports.ucx_problems(env, self.HOST, ports, local, ["engine-1", "engine-2"])

    def test_the_default_ranges_hold_no_port_of_the_fleet(self):
        self.assertEqual(self.problems(ENV, listen_ports.local_ports("32768 60999", "")), [])

    def test_a_port_of_the_fleet_in_a_range_is_a_problem(self):
        env = {**ENV, "NARWHAL_NODE_1_UCX_TCP_PORT_RANGE": "7990-8010"}
        self.assertEqual(
            self.problems(env),
            [
                "port 8001, where engine-1's HTTP server will listen, lies in engine-1's UCX TCP "
                "port range 7990-8010, where its UCX listeners take ports; set "
                "NARWHAL_NODE_1_UCX_TCP_PORT_RANGE to a range without it, or give engine-1's "
                "HTTP server another port or address",
                "port 8000, where the router will listen, lies in engine-1's UCX TCP port range "
                "7990-8010, where its UCX listeners take ports; set "
                "NARWHAL_NODE_1_UCX_TCP_PORT_RANGE to a range without it, or give the router "
                "another port or address",
            ],
        )
        # The router listens on another address than the engine's, which leaves the port to UCX.
        [problem] = self.problems({**env, "NARWHAL_NODE_1_IP": "198.51.100.1"})
        self.assertIn("port 8001, where engine-1's HTTP server will listen", problem)

    def test_two_engines_ranges_on_one_host_may_not_overlap(self):
        env = {**ENV, "NARWHAL_NODE_2_UCX_TCP_PORT_RANGE": "20050-20149"}
        self.assertEqual(
            self.problems(env),
            [
                "engine-2's UCX TCP port range 20050-20149 overlaps engine-1's, 20000-20099; set "
                "NARWHAL_NODE_2_UCX_TCP_PORT_RANGE to a range of its own on this host"
            ],
        )

    def test_a_range_outgoing_connections_take_ports_from_is_a_problem_unless_reserved(self):
        local = listen_ports.local_ports("20050 20149", "20120")
        first, second = self.problems(ENV, local)
        self.assertEqual(
            first,
            "engine-1's UCX TCP port range 20000-20099 shares 20050-20099 with the host's "
            "net.ipv4.ip_local_port_range, from which outgoing connections take their source "
            "ports and hold them in TIME-WAIT; set NARWHAL_NODE_1_UCX_TCP_PORT_RANGE to a range "
            "outside it, or reserve the range with net.ipv4.ip_local_reserved_ports",
        )
        self.assertIn("20100-20199 shares 20100-20119, 20121-20149 with", second)
        reserved = listen_ports.local_ports("20050 60999", "20000-20199,22")
        self.assertEqual(self.problems(ENV, reserved), [])
        # A host that gives no range is not judged.
        self.assertEqual(listen_ports.local_ports("", ""), frozenset())

    def test_an_engine_on_ucx_rdma_takes_no_tcp_listener(self):
        env = {**ENV, "NARWHAL_NODE_1_UCX_TCP_PORT_RANGE": "7990-8010"}
        ports = listen_ports.wanted(env, [self.HOST])["node-1"]
        self.assertEqual(
            listen_ports.ucx_problems(env, self.HOST, ports, frozenset(), ["engine-2"]), []
        )


class ClockTests(unittest.TestCase):
    """A router host's clock lies within the witness's signature window of the witness host's."""

    HOSTS = (ROUTER_HOST, STANDBY_HOST, BALANCER_HOST)

    def test_the_offset_is_bounded_by_the_round_trip(self):
        self.assertEqual(listen_ports.clock_offset("1000.500000000\n", 990.0, 991.0), (9.5, 10.5))
        # A `date` without %N gives whole seconds.
        self.assertEqual(listen_ports.clock_offset("1000.N\n", 990.0, 991.0), (9.0, 11.0))
        self.assertIsNone(listen_ports.clock_offset("", 990.0, 991.0))

    def test_a_router_host_past_the_window_is_named(self):
        offsets = {"node-1": (40.0, 41.0), "node-2": (-0.5, 0.5), "node-3": (0.0, 0.5)}
        self.assertEqual(
            listen_ports.clock_problems(self.HOSTS, offsets),
            {
                "node-1": "this host's clock runs at least 39.5s ahead of the clock of node-3, "
                "where the witness runs, which refuses a request signed more than 30s from its "
                "own clock; synchronise the hosts' clocks, as with NTP"
            },
        )
        behind = {**offsets, "node-1": (0.0, 0.5), "node-2": (-35.0, -34.0)}
        [problem] = listen_ports.clock_problems(self.HOSTS, behind).values()
        self.assertIn("runs at least 34.0s behind the clock of node-3", problem)

    def test_a_difference_the_round_trip_may_explain_or_no_time_passes(self):
        # The bounds allow a difference of 30 s.
        offsets = {"node-1": (25.0, 31.0), "node-2": (0.0, 0.1), "node-3": (0.0, 1.0)}
        self.assertEqual(listen_ports.clock_problems(self.HOSTS, offsets), {})
        self.assertEqual(
            listen_ports.clock_problems(self.HOSTS, {"node-1": (99.0, 99.0), "node-3": None}), {}
        )

    def test_the_host_s_clock_comes_with_the_one_round_trip(self):
        times = iter([1000.0, 1002.0])
        files = {**answer(), "clock": b"1100.250000000\n"}
        checked = listen_ports.inspect_host(
            FakeSSH(files),
            ROUTER_HOST,
            [],
            {},
            clock=lambda: next(times),  # type: ignore[arg-type]
        )
        self.assertEqual(checked.offset, (98.25, 100.25))
        self.assertIn("date +%s.%N", listen_ports.script(listen_ports.Asked()))


class CheckHostTests(unittest.TestCase):
    def check(self, files: dict[str, bytes], own: dict[str, set[str]] | None = None) -> list[str]:
        ports = listen_ports.wanted(ENV, [ROUTER_HOST])["node-1"]
        ssh = FakeSSH(files)
        problems = listen_ports.inspect_host(ssh, ROUTER_HOST, ports, own or {}).problems  # type: ignore[arg-type]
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
        # A recorded container that does not run holds nothing. The run reports the holder.
        problems = self.check(answer(listeners, running[1:]), own)
        self.assertEqual(len(problems), 1)
        self.assertTrue(problems[0].startswith("port 8001, where engine-1's HTTP server"))

    def test_a_port_moved_onto_another_process_is_not_the_run_s_own(self):
        # The monitoring stack runs and publishes 9090; the fleet now asks for 9191, which a
        # process of the host holds. The stack's containers do not make that port free.
        env = {**ENV, "NARWHAL_PROMETHEUS_LISTEN_ADDRESS": "127.0.0.1:9191"}
        ports = listen_ports.wanted(env, [ROUTER_HOST])["node-1"]
        stack = {"ID": "f" * 64, "Names": "prometheus", "Ports": "127.0.0.1:9090->9090/tcp"}
        own = {"monitoring": {"f" * 64}}
        exporter = 'users:(("node_exporter",pid=4242,fd=3))'

        def check(files: dict[str, bytes]) -> list[str]:
            return listen_ports.inspect_host(FakeSSH(files), ROUTER_HOST, ports, own).problems  # type: ignore[arg-type]

        files = answer(ss("127.0.0.1:9191", exporter), [stack])
        files["cgroups"] = b"4242 0::/system.slice/node_exporter.service \n"
        problems = check(files)
        self.assertEqual(len(problems), 1, problems)
        self.assertTrue(
            problems[0].startswith(
                "port 9191, where Prometheus will listen, is held by process node_exporter "
                "(PID 4242)"
            )
        )
        # The stack's own process on that port, by its control group, holds it for the run.
        files["cgroups"] = f"4242 0::/system.slice/docker-{'f' * 64}.scope \n".encode()
        self.assertEqual(check(files), [])
        # So does the port the stack publishes, which Docker's proxy listens on.
        files = answer(ss("127.0.0.1:9191", 'users:(("docker-proxy",pid=77,fd=4))'), [stack])
        files["cgroups"] = b"77 0::/system.slice/docker.service \n"
        self.assertEqual(len(check(files)), 1)
        published = {**stack, "Ports": "127.0.0.1:9191->9090/tcp"}
        files = answer(ss("127.0.0.1:9191", 'users:(("docker-proxy",pid=77,fd=4))'), [published])
        files["cgroups"] = b"77 0::/system.slice/docker.service \n"
        self.assertEqual(check(files), [])
        # A listener whose process the SSH user cannot see leaves the run's container the
        # benefit of the doubt, as before.
        self.assertEqual(check(answer(ss("127.0.0.1:9191"), [stack])), [])

    def test_two_of_the_fleet_s_own_processes_on_one_port_are_a_problem(self):
        both = Host("node-1", "NARWHAL_NODE_1_SSH", None, ("engine-1", "engine-2", "router"))
        shared = {
            **ENV,
            "NARWHAL_ENGINE_PORT": "8001",
            "NARWHAL_ROUTER_URL": "http://192.0.2.1:8001",
        }
        shared.pop("NARWHAL_NODE_2_ENGINE_PORT")
        ports = listen_ports.wanted(shared, [both])["node-1"]
        problems = listen_ports.inspect_host(FakeSSH(answer()), both, ports, {}).problems  # type: ignore[arg-type]
        self.assertEqual(
            problems,
            [
                "port 8001: engine-1's HTTP server and engine-2's HTTP server would both listen "
                "on it on this host; give one of them another port or address",
                "port 8001: engine-1's HTTP server and the router would both listen on it on "
                "this host; give one of them another port or address",
                "port 8001: engine-2's HTTP server and the router would both listen on it on "
                "this host; give one of them another port or address",
            ],
        )
        # The same number on two addresses that differ is no clash.
        apart = {
            **ENV,
            "NARWHAL_ROUTER_URL": "http://192.0.2.1:9090",
            "NARWHAL_PROMETHEUS_LISTEN_ADDRESS": "127.0.0.1:9090",
        }
        ports = listen_ports.wanted(apart, [ROUTER_HOST])["node-1"]
        self.assertEqual(listen_ports.clashes(ports), [])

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


class StartedTests(unittest.TestCase):
    """The run's containers that no passed stage recorded, as a failed or interrupted one left."""

    RUN = "a" * 32
    ROUTER = "2" * 64
    ENGINE = "1" * 64
    TOKEN = "3" * 32

    def check(
        self, containers: list[dict[str, Any]], listeners: str, env: dict[str, str] | None = None
    ) -> list[str]:
        ports = listen_ports.wanted(env or ENV, [ROUTER_HOST])["node-1"]
        asks = listen_ports.asked(env or ENV, ROUTER_HOST, ports, run=self.RUN)
        files = answer(listeners, containers)
        files["cgroups"] = (
            f"501 0::/system.slice/docker-{self.ENGINE}.scope \n"
            f"502 0::/system.slice/docker-{self.ROUTER}.scope \n"
        ).encode()
        files["launch.engine-1"] = json.dumps({"label": self.TOKEN}).encode() + b"\n"
        ssh = FakeSSH(files)
        problems = listen_ports.inspect_host(ssh, ROUTER_HOST, ports, {}, asks).problems  # type: ignore[arg-type]
        return [problem.split(";")[0] for problem in problems]

    def router(self, name: str, run: str) -> dict[str, Any]:
        return {"ID": self.ROUTER, "Names": name, "Labels": f"io.narwhal.run={run},x=y"}

    def engine(self, token: str) -> dict[str, Any]:
        return {"ID": self.ENGINE, "Names": "narwhal-engine-1-0123456789ab", "Labels": token}

    def test_the_host_gives_the_ownership_tokens_of_the_run_s_launch_directories(self):
        asks = listen_ports.asked(ENV, ROUTER_HOST, [], run=self.RUN)
        self.assertEqual(asks.launches, ("engine-1",))
        self.assertIn(
            f"cat Narwhal-deploy/{self.RUN}/runs/deploy/{self.RUN}/stages/engine-prepare/engine-1"
            '/attempt-*/launch/docker-owner.json > "$d/launch.engine-1"',
            listen_ports.script(asks),
        )
        # Before its first run, a run has no container to find.
        self.assertEqual(listen_ports.asked(ENV, ROUTER_HOST, []).launches, ())

    def test_the_run_s_unrecorded_containers_hold_their_ports(self):
        listeners = ss("0.0.0.0:8001", 'users:(("vllm",pid=501,fd=3))') + ss(
            "192.0.2.1:8000", 'users:(("narwhal-serve",pid=502,fd=3))'
        )
        containers = [
            self.engine(f"io.narwhal.launch={self.TOKEN}"),
            self.router(f"narwhal-{self.RUN}-router", self.RUN),
        ]
        self.assertEqual(self.check(containers, listeners), [])

    def test_another_run_s_or_a_hand_started_container_holds_the_port(self):
        listeners = ss("0.0.0.0:8001", 'users:(("vllm",pid=501,fd=3))') + ss(
            "192.0.2.1:8000", 'users:(("narwhal-serve",pid=502,fd=3))'
        )
        other = "b" * 32
        held = [
            "port 8001, where engine-1's HTTP server will listen, is held by process vllm "
            "(PID 501)",
            "port 8000, where the router will listen, is held by process narwhal-serve (PID 502)",
        ]
        for router in (
            self.router(f"narwhal-{other}-router", other),
            self.router(f"narwhal-{self.RUN}-router", other),
            {**self.router(f"narwhal-{self.RUN}-router", self.RUN), "Labels": ""},
        ):
            engine = self.engine(f"io.narwhal.launch={'4' * 32}")
            self.assertEqual(self.check([engine, router], listeners), held)

    def test_the_run_s_monitoring_stack_holds_its_ports_once_the_run_reached_it(self):
        ports = listen_ports.wanted(ENV, [ROUTER_HOST])["node-1"]
        listeners = ss("127.0.0.1:9090", 'users:(("docker-proxy",pid=77,fd=4))')

        def check(directory: str, stack: bool) -> list[str]:
            prometheus = {
                "ID": "f" * 64,
                "Names": "fleet-prometheus-1",
                "Labels": f"com.docker.compose.project.working_dir={directory}",
                "Ports": "127.0.0.1:9090->9090/tcp",
            }
            asks = listen_ports.asked(ENV, ROUTER_HOST, ports, run=self.RUN, stack=stack)
            ssh = FakeSSH(answer(listeners, [prometheus]))
            return listen_ports.inspect_host(ssh, ROUTER_HOST, ports, {}, asks).problems  # type: ignore[arg-type]

        own = f"/home/deploy/Narwhal-deploy/{self.RUN}/runs/observability"
        self.assertEqual(check(own, True), [])
        # Before the run reached `monitoring`, a stack started from its directory is not its own,
        # as for `down`. Nor is one started from another run's directory.
        self.assertEqual(len(check(own, False)), 1)
        self.assertEqual(len(check(own.replace(self.RUN, "b" * 32), True)), 1)

    def test_another_stack_under_the_fleet_s_compose_project_is_a_problem(self):
        # Fleets without spec.ssh.monitoring.fleetName take the project of the name `default`.
        # The other stack listens on other addresses, so no port check would see it.
        ports = listen_ports.wanted(ENV, [ROUTER_HOST])["node-1"]
        own = f"/home/deploy/Narwhal-deploy/{self.RUN}/runs/observability"
        other = own.replace(self.RUN, "b" * 32)

        def check(env: dict[str, str], directory: str, host: Host = ROUTER_HOST) -> list[str]:
            grafana = {
                "ID": "f" * 64,
                "Names": "narwhal-observability-default-grafana-1",
                "Labels": f"com.docker.compose.project=narwhal-observability-default,"
                f"com.docker.compose.project.working_dir={directory}",
            }
            asks = listen_ports.asked(env, host, ports, run=self.RUN, stack=True)
            ssh = FakeSSH(answer("", [grafana]))
            problems = listen_ports.inspect_host(ssh, host, ports, {}, asks).problems  # type: ignore[arg-type]
            return [problem.split(";")[0] for problem in problems]

        self.assertEqual(
            check(ENV, other),
            [
                f"the Compose project narwhal-observability-default runs a monitoring stack from "
                f"{other}, which is not this run's, and the monitoring stage would take over its "
                "containers and volumes"
            ],
        )
        # The run's own stack, another fleet name, or a host without the stack pass.
        self.assertEqual(check(ENV, own), [])
        self.assertEqual(check({**ENV, "NARWHAL_FLEET_NAME": "fleet-b"}, other), [])
        self.assertEqual(check(ENV, other, STANDBY_HOST), [])

    def test_a_port_moved_onto_another_of_the_run_s_containers_is_held(self):
        # The router that a failed start left listens on 9191, where the fleet now puts
        # Prometheus.
        env = {**ENV, "NARWHAL_PROMETHEUS_LISTEN_ADDRESS": "127.0.0.1:9191"}
        listeners = ss("127.0.0.1:9191", 'users:(("narwhal-serve",pid=502,fd=3))')
        router = self.router(f"narwhal-{self.RUN}-router", self.RUN)
        self.assertEqual(
            self.check([router], listeners, env),
            ["port 9191, where Prometheus will listen, is held by process narwhal-serve (PID 502)"],
        )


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
