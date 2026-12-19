"""Tests for the host checks of ports, addresses, clocks and Docker."""

from __future__ import annotations

import json
from ipaddress import ip_address

import pytest

from narwhal.deployment.pipeline.commands import RemoteError
from narwhal.deployment.provision.discovery import derive_hosts
from narwhal.deployment.spec.hosts import SSH
from narwhal.deployment.ssh.listen_ports import (
    Listener,
    Port,
    asked,
    clashes,
    clock_offset,
    clock_problems,
    inspect_host,
    local_ports,
    parse_addresses,
    parse_cgroups,
    parse_proc,
    parse_ss,
    recorded_in,
    run_in,
    script,
    shared_project,
    ucx_problems,
    wanted,
)

CONTAINER = "f" * 64


def node(env, name):
    """Host of the fleet with the given ID."""
    return next(host for host in derive_hosts(env) if host.id == name)


@pytest.fixture
def check(env, tmp_path, answer, round_trip):
    """Function that inspects a host from the files returned by its check script."""

    def inspect(files=None, *, host="node-1", fleet=None, own=None, asks=None):
        fleet = fleet or env
        answer(round_trip(files))
        target = node(fleet, host)
        ports = wanted(fleet, derive_hosts(fleet))[host]
        ssh = SSH(fleet, tmp_path / "logs")
        times = iter([999.0, 1001.0])
        return inspect_host(ssh, target, ports, own or {}, asks, clock=lambda: next(times))

    return inspect


def test_parse_ss_reads_each_listener_with_the_process_ss_names():
    text = (
        'LISTEN 0 4096 0.0.0.0:8000 0.0.0.0:* users:(("python3",pid=812,fd=7))\n'
        "LISTEN 0 4096 [::]:9090 [::]:*\n"
        "LISTEN 0 128 [fe80::1%eth0]:22 [::]:*\n"
        "ESTAB 0 0 192.0.2.10:22 192.0.2.1:5000\n"
    )

    assert parse_ss(text) == [
        Listener("0.0.0.0", 8000, "process python3 (PID 812)", 812),
        Listener("::", 9090),
        Listener("fe80::1", 22),
    ]


def test_parse_proc_reads_the_listening_sockets_of_both_address_families():
    text = (
        "  sl  local_address rem_address   st\n"
        "   0: 0100007F:1F40 00000000:0000 0A 00000000\n"
        "   1: 0A0200C0:0016 010200C0:D431 01 00000000\n"
        "   0: 00000000000000000000000000000000:2382 00000000000000000000000000000000:0000 0A\n"
        "   2: ZZ:1F40 00000000:0000 0A 00000000\n"
    )

    assert parse_proc(text) == [Listener("127.0.0.1", 8000), Listener("::", 9090)]


def test_parse_cgroups_maps_each_pid_to_its_container():
    text = f"812 0::/system.slice/docker-{CONTAINER}.scope\n900 0::/user.slice/session-1.scope\n"

    assert parse_cgroups(text) == {812: CONTAINER, 900: ""}


@pytest.mark.parametrize(
    "text",
    [
        "1: lo inet 127.0.0.1/8 scope host lo\n2: eth0 inet6 2001:db8::10/64 scope global\n",
        "127.0.0.1 2001:db8::10 not-an-address\n",
    ],
    ids=["ip-addr", "hostname-i"],
)
def test_parse_addresses_reads_each_address_the_host_holds(text):
    assert parse_addresses(text) == {ip_address("127.0.0.1"), ip_address("2001:db8::10")}


@pytest.mark.parametrize(
    ("span", "reserved", "expected"),
    [
        ("100 105", "", {100, 101, 102, 103, 104, 105}),
        ("100 105", "101-102,104", {100, 103, 105}),
        ("100", "", set()),
        ("a b", "", set()),
    ],
    ids=["range", "reserved", "one-bound", "not-numbers"],
)
def test_local_ports_leave_out_the_reserved_ports(span, reserved, expected):
    assert local_ports(span, reserved) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [("1000.5", (-1.5, 1.5)), ("1000", (-2.0, 2.0)), ("", None), ("later", None)],
    ids=["fraction", "whole-seconds", "empty", "no-time"],
)
def test_clock_offset_bounds_the_host_clock_by_the_round_trip(text, expected):
    assert clock_offset(text, sent=999.0, answered=1002.0) == expected


def test_clock_problems_name_a_router_host_whose_clock_runs_far_ahead_of_the_witness(paired_env):
    hosts = derive_hosts(paired_env)

    found = clock_problems(hosts, {"node-1": (0.0, 1.0), "node-3": (40.0, 41.0)})

    assert list(found) == ["node-3"]
    assert "39.0s ahead of the clock of node-1" in found["node-3"]


@pytest.mark.parametrize(
    "offsets",
    [{"node-1": (0.0, 1.0), "node-3": (20.0, 21.0)}, {"node-1": None, "node-3": (90.0, 91.0)}],
    ids=["within-window", "witness-unread"],
)
def test_clock_problems_judge_no_host_within_the_window_or_without_a_witness_time(
    paired_env, offsets
):
    assert clock_problems(derive_hosts(paired_env), offsets) == {}


def test_wanted_lists_each_hosts_ports(env):
    found = wanted(env, derive_hosts(env))

    assert [port.number for port in found["node-1"]] == [
        5201,
        8001,
        5601,
        9001,
        8000,
        9090,
        3000,
        8081,
    ]
    assert [port.number for port in found["node-2"]] == [5201, 8002, 5602, 9002]
    assert found["node-1"][4] == Port(
        8000, "the router", "router", "192.0.2.10", binds="NARWHAL_ROUTER_URL"
    )


def test_one_engine_host_listens_on_no_fabric_test_port(env):
    env["NARWHAL_NODE_2_SSH"] = "deploy@host-a"

    ports = wanted(env, derive_hosts(env))["node-1"]

    assert 5201 not in [port.number for port in ports]


def test_a_paired_fleet_adds_the_balancer_witness_and_standby_ports(paired_env):
    found = wanted(paired_env, derive_hosts(paired_env))

    assert {(p.number, p.process) for p in found["node-1"]} >= {
        (8080, "load-balancer"),
        (8090, "witness"),
    }
    assert [(p.number, p.process) for p in found["node-3"]] == [(8000, "router")]


def test_clashes_name_a_port_two_of_the_fleets_processes_take(env):
    env["NARWHAL_NODE_1_ENGINE_PORT"] = "8000"

    found = clashes(wanted(env, derive_hosts(env))["node-1"])

    assert len(found) == 1
    assert found[0].startswith("port 8000: engine-1's HTTP server and the router")


def test_wanted_lists_the_nccl_port_of_each_sglang_engine(env):
    env["NARWHAL_ENGINE_BACKEND"] = "sglang"
    env["NARWHAL_NODE_2_NCCL_PORT"] = "5712"

    found = wanted(env, derive_hosts(env))

    assert Port(5701, "engine-1's NCCL rendezvous", "engine-1") in found["node-1"]
    assert Port(5712, "engine-2's NCCL rendezvous", "engine-2") in found["node-2"]


def test_clashes_name_an_nccl_port_two_sglang_engines_on_one_host_take(env):
    env["NARWHAL_ENGINE_BACKEND"] = "sglang"
    env["NARWHAL_NODE_2_SSH"] = "deploy@host-a"
    env["NARWHAL_ENGINE_ARGS"] = json.dumps(["--nccl-port", "29000"])

    found = clashes(wanted(env, derive_hosts(env))["node-1"])

    assert len(found) == 1
    assert found[0].startswith(
        "port 29000: engine-1's NCCL rendezvous and engine-2's NCCL rendezvous"
    )


def test_ucx_problems_name_a_port_inside_an_engines_ucx_range(env):
    env["NARWHAL_NODE_1_ATTEST_PORT"] = "20050"
    host = node(env, "node-1")

    found = ucx_problems(env, host, wanted(env, [host])["node-1"], frozenset(), ["engine-1"])

    assert len(found) == 1
    assert "port 20050" in found[0]
    assert "NARWHAL_NODE_1_UCX_TCP_PORT_RANGE" in found[0]


def test_ucx_problems_name_overlapping_ranges_and_ephemeral_ports(env):
    env["NARWHAL_NODE_2_SSH"] = "deploy@host-a"
    env["NARWHAL_NODE_2_UCX_TCP_PORT_RANGE"] = "20050-20149"
    host = node(env, "node-1")

    found = ucx_problems(env, host, [], frozenset(range(20140, 20200)), ["engine-1", "engine-2"])

    assert len(found) == 2
    assert "engine-2's UCX TCP port range 20050-20149 overlaps engine-1's" in found[0]
    assert "shares 20140-20149 with the host's net.ipv4.ip_local_port_range" in found[1]


def test_ucx_problems_skip_an_engine_on_another_transport(env):
    env["NARWHAL_NODE_1_ATTEST_PORT"] = "20050"
    host = node(env, "node-1")

    assert ucx_problems(env, host, wanted(env, [host])["node-1"], frozenset(), []) == []


def test_asked_lists_the_names_directories_images_and_launches_to_read(env, run_id):
    env["NARWHAL_ROUTER_URL"] = "http://router.example:8000"
    host = node(env, "node-1")
    ports = wanted(env, [host])["node-1"]

    found = asked(env, host, ports, pulled=(), run=run_id, stack=True)

    assert found.names == ("router.example",)
    assert found.directories == (("/srv/models/served-model", ("engine-1",)),)
    assert found.images == ((env["NARWHAL_ENGINE_IMAGE"], ("engine-1",)),)
    assert (found.launches, found.stack) == (("engine-1",), True)
    assert found.project == "narwhal-observability-first-fleet"


def test_asked_skips_a_staged_model_and_an_image_the_release_pulls(env):
    env["NARWHAL_MODEL_SOURCE"] = "/srv/source"
    host = node(env, "node-2")

    found = asked(env, host, [], pulled=(env["NARWHAL_ENGINE_IMAGE"],), stack=True)

    assert (found.directories, found.images, found.launches, found.stack) == ((), (), (), False)
    assert found.project == ""


def test_the_script_asks_each_name_directory_image_and_launch(env, run_id):
    env["NARWHAL_ROUTER_URL"] = "http://router.example:8000"
    host = node(env, "node-1")

    text = script(asked(env, host, wanted(env, [host])["node-1"], run=run_id))

    assert "getent ahosts router.example" in text
    assert "/srv/models/served-model" in text
    assert "docker image inspect" in text
    assert "docker-owner.json" in text


def test_shared_project_names_another_runs_monitoring_stack(run_id):
    labels = "com.docker.compose.project=narwhal-observability-first-fleet"
    containers = [
        {"Labels": f"{labels},com.docker.compose.project.working_dir=/home/d/other/runs"},
    ]

    found = shared_project(containers, "narwhal-observability-first-fleet", run_id)

    assert len(found) == 1
    assert "/home/d/other/runs" in found[0]


def test_shared_project_accepts_this_runs_own_monitoring_stack(run_id):
    where = f"/home/d/Narwhal-deploy/{run_id}/runs/observability"
    labels = f"com.docker.compose.project=p,com.docker.compose.project.working_dir={where}"

    assert shared_project([{"Labels": labels}, {"Labels": ""}], "p", run_id) == []


def test_inspect_host_passes_a_host_that_holds_nothing_the_fleet_needs(check):
    found = check()

    assert found.problems == []
    assert found.docker is True
    assert len(found.local) == 60999 - 32768 + 1
    assert found.offset == (-0.5, 1.5)


@pytest.mark.parametrize(
    ("files", "named"),
    [
        (
            {"info.status": "1\n", "info.err": "permission denied\n"},
            "cannot reach the Docker daemon",
        ),
        ({"info.status": "127\n"}, "docker is not installed"),
        ({"info": '["name=rootless"]'}, "Docker runs rootless"),
    ],
    ids=["unreachable", "missing", "rootless"],
)
def test_inspect_host_refuses_a_docker_daemon_that_runs_no_containers(check, files, named):
    found = check(files)

    assert found.docker is False
    assert any(named in problem for problem in found.problems)


PUBLISHER = {"ID": "1" * 64, "Names": "nginx", "Image": "nginx:1", "Ports": "0.0.0.0:8000->80/tcp"}
HOST_NETWORK = {"Id": "2" * 64, "Name": "/proxy", "Config": {"Image": "envoy:1", "Cmd": ["run"]}}


@pytest.mark.parametrize(
    ("files", "holder"),
    [
        (
            {"listeners": 'LISTEN 0 1 0.0.0.0:8000 0.0.0.0:* users:(("nginx",pid=7,fd=3))\n'},
            "process nginx (PID 7)",
        ),
        (
            {
                "listeners": "LISTEN 0 1 0.0.0.0:8000 0.0.0.0:*\n",
                "containers": json.dumps(PUBLISHER) + "\n",
            },
            "container nginx (nginx:1)",
        ),
        (
            {
                "listeners": "LISTEN 0 1 192.0.2.10:8000 0.0.0.0:*\n",
                "inspect": json.dumps(
                    [HOST_NETWORK, {**HOST_NETWORK, "Name": "/api", "Config": {"Env": ["P=8000"]}}]
                ),
            },
            "container api",
        ),
        (
            {
                "listeners": None,
                "proc": "0: 00000000:1F40 00000000:0000 0A\n",
                "inspect": json.dumps([HOST_NETWORK]),
            },
            "perhaps one of the host-network containers container proxy (envoy:1)",
        ),
        (
            {"listeners": "LISTEN 0 1 [::]:8000 [::]:*\n"},
            "run ss -ltnp as root",
        ),
    ],
    ids=["ss-process", "published", "named-in-environment", "host-network", "unnamed"],
)
def test_inspect_host_names_what_holds_a_fleet_port(check, files, holder):
    found = check(files)

    assert len(found.problems) == 1
    assert found.problems[0].startswith("port 8000, where the router will listen, is held by")
    assert holder in found.problems[0]


def test_inspect_host_passes_a_port_the_runs_recorded_container_holds(check):
    files = {
        "listeners": 'LISTEN 0 1 0.0.0.0:8000 0.0.0.0:* users:(("narwhal",pid=7,fd=3))\n',
        "cgroups": f"7 0::/system.slice/docker-{CONTAINER}.scope\n",
        "containers": json.dumps({"ID": CONTAINER, "Ports": ""}) + "\n",
    }

    assert check(files, own={"router": {CONTAINER[:12]}}).problems == []


def test_inspect_host_passes_a_port_an_unrecorded_container_of_the_run_holds(env, check, run_id):
    container = {
        "ID": CONTAINER,
        "Names": f"narwhal-{run_id}-router",
        "Labels": f"io.narwhal.run={run_id}",
        "Ports": "",
    }
    files = {
        "listeners": "LISTEN 0 1 0.0.0.0:8000 0.0.0.0:*\n",
        "containers": json.dumps(container) + "\n",
    }

    assert check(files, asks=asked(env, node(env, "node-1"), [], run=run_id)).problems == []


@pytest.mark.parametrize(
    ("url", "files", "named"),
    [
        ("http://192.0.2.9:8000", {}, "192.0.2.9, an address this host does not hold"),
        (
            "http://router.example:8000",
            {"name.0.status": "2\n", "name.0": ""},
            "router.example, a name this host cannot resolve",
        ),
        (
            "http://router.example:8000",
            {"name.0.status": "0\n", "name.0": "198.51.100.1 STREAM router.example\n"},
            "which this host resolves to 198.51.100.1",
        ),
    ],
    ids=["unheld-address", "unresolved-name", "name-elsewhere"],
)
def test_inspect_host_refuses_a_router_address_the_host_does_not_hold(
    env, check, url, files, named
):
    env["NARWHAL_ROUTER_URL"] = url
    asks = asked(env, node(env, "node-1"), wanted(env, derive_hosts(env))["node-1"])

    found = check(files, asks=asks)

    assert len(found.problems) == 1
    assert named in found.problems[0]
    assert "it holds 192.0.2.10" in found.problems[0]


@pytest.mark.parametrize(
    ("url", "files"),
    [
        ("http://127.0.0.5:8000", {}),
        ("http://router.example:8000", {"name.0.status": "0\n", "name.0": "192.0.2.10 STREAM\n"}),
        ("http://router.example:8000", {"name.0.status": "127\n"}),
    ],
    ids=["loopback-range", "name-held", "no-getent"],
)
def test_inspect_host_accepts_a_router_address_it_holds_or_cannot_judge(env, check, url, files):
    env["NARWHAL_ROUTER_URL"] = url
    asks = asked(env, node(env, "node-1"), wanted(env, derive_hosts(env))["node-1"])

    assert check(files, asks=asks).problems == []


@pytest.mark.parametrize(
    ("files", "named"),
    [
        ({"directory.0": "absent\n"}, "/srv/models/served-model, which engine-2 serves, does not"),
        ({"directory.0": "empty\n"}, "holds no file"),
        ({"directory.0": "present\n", "image.0": "1\n"}, "the engine image"),
    ],
    ids=["absent", "empty", "image"],
)
def test_inspect_host_refuses_a_missing_checkpoint_or_engine_image(env, check, files, named):
    asks = asked(env, node(env, "node-2"), [], pulled=())

    found = check(files, host="node-2", asks=asks)

    assert len(found.problems) == 1
    assert named in found.problems[0]


def test_inspect_host_fails_with_the_cause_the_host_names(check, answer):
    answer(stderr="narwhal-host: the host lacks the coreutils timeout command\n", returncode=127)

    with pytest.raises(RemoteError, match=r"node-1: .*lacks the coreutils timeout"):
        check()


def test_run_in_reads_the_run_id_and_whether_it_reached_monitoring(
    tmp_path, write_record, entry, run_id
):
    run = write_record(entry("access", "node-1"), entry("monitoring"))

    assert run_in(run) == (run_id, True)
    assert run_in(tmp_path / "none") == ("", False)


def test_recorded_in_maps_each_hosts_passed_containers_by_process(tmp_path, write_record, entry):
    router = {"name": "router", "host": "node-1", "container_id": "c1"}
    stack = {"host": "node-1", "containers": {"prometheus": "c2", "grafana": "c3"}}
    run = write_record(
        entry("router-start", "node-1", scope="router", processes=[router]),
        entry("monitoring", products={"monitoring_identity": stack}),
        entry("sidecar-start", "engine-1", status="failed", processes=[{**router, "name": "s"}]),
    )

    assert recorded_in(run) == {"node-1": {"router": {"c1"}, "monitoring": {"c2", "c3"}}}
    assert recorded_in(tmp_path / "none") == {}


def test_a_tls_listener_adds_its_port_to_the_load_balancer_host(paired_env):
    paired_env["NARWHAL_LOAD_BALANCER_TLS_URL"] = "https://192.0.2.10:8443"

    found = wanted(paired_env, derive_hosts(paired_env))

    assert (8443, "load-balancer") in {(p.number, p.process) for p in found["node-1"]}
