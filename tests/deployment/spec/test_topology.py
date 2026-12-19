"""Tests for the machines, engine layout, transport and derived settings of a fleet."""

from __future__ import annotations

import inspect
import os
import subprocess
from typing import Any

import pytest

from narwhal.deployment.launch_engine.accelerators import hca_inventory
from narwhal.deployment.spec import topology
from narwhal.deployment.spec.topology import RDMA, TCP, Machine


@pytest.fixture
def machines(observation):
    """Function that builds machines from host observations."""

    def build(*hosts, rdma=True):
        return [
            topology.host_machine(
                name,
                observation(address, gpus=gpus, hca=hca, fabric=f"192.168.0.{n}"),
                rdma,
            )
            for n, (name, address, gpus, hca) in enumerate(hosts, start=1)
        ]

    return build


def gpus(count):
    """GPU IDs of a machine with a given GPU count."""
    return [str(n) for n in range(count)]


PROBE_OUTPUT = """\
narwhal-interfaces [{"ifname": "ib0",
  "addr_info": []}]
narwhal-routes [{"dev": "eth0"}]
narwhal-hca-port mlx5_0 1 /dev/infiniband/uverbs0 ib0,ib1 Ethernet 4: ACTIVE
narwhal-hca-gid mlx5_0 1 10 ib0 fe80::1 RoCE v2
narwhal-hca-gid mlx5_0 1 2 - - IB/RoCE v1
narwhal-hca-gid mlx5_9 1 0 ib0 - RoCE v2
narwhal-hca-gid mlx5_0 x 0 ib0 - RoCE v2
narwhal-hca-port mlx5_1 1 - - - -
narwhal-hca-port broken line
narwhal-hca mlx5_0:1 12345
narwhal-topology-done
"""


def test_node_observation_reads_interfaces_routes_and_hca_ports():
    found = topology.node_observation(PROBE_OUTPUT.replace("\n  ", " "))

    assert found["interfaces"] == [{"ifname": "ib0", "addr_info": []}]
    assert found["routes"] == [{"dev": "eth0"}]
    assert found["hcas"] == [
        {
            "device": "mlx5_0",
            "port": 1,
            "state": "4: ACTIVE",
            "link_layer": "Ethernet",
            "verbs": "/dev/infiniband/uverbs0",
            "netdevs": ["ib0", "ib1"],
            "gids": [
                {"index": 2, "type": "IB/RoCE v1", "ndev": "", "gid": ""},
                {"index": 10, "type": "RoCE v2", "ndev": "ib0", "gid": "fe80::1"},
            ],
        },
        {
            "device": "mlx5_1",
            "port": 1,
            "state": "",
            "link_layer": "",
            "verbs": None,
            "netdevs": [],
            "gids": [],
        },
    ]


@pytest.mark.parametrize(
    ("output", "cause"),
    [
        ("narwhal-interfaces []\n", "ended before"),
        ("narwhal-routes {bad\nnarwhal-topology-done\n", "routes are no JSON"),
    ],
)
def test_node_observation_refuses_output_it_cannot_read(output, cause):
    with pytest.raises(ValueError, match=cause):
        topology.node_observation(output)


def test_host_machine_takes_the_hca_interface_for_rdma_and_the_route_address(machines):
    [machine] = machines(("node-1", "10.0.0.1", 2, True))

    assert machine.gpus == ["0", "1"]
    assert machine.product == "H100"
    assert (machine.interface, machine.address) == ("ib0", "192.168.0.1")
    assert machine.route_address == "10.0.0.1"
    assert machine.port("mlx5_0:1")["device"] == "mlx5_0"
    assert machine.port("mlx5_0:2") is None


def test_host_machine_takes_the_default_route_interface_without_rdma(machines):
    [machine] = machines(("node-1", "10.0.0.1", 2, True), rdma=False)

    assert (machine.interface, machine.address) == ("eth0", "10.0.0.1")
    assert machine.hca is not None


@pytest.mark.parametrize(
    ("changes", "cause"),
    [
        ({"gpus": [], "gpu_error": "nvidia-smi failed"}, "nvidia-smi failed"),
        ({"gpus": [], "gpu_devices": False}, "no GPU device node"),
        ({"gpus": []}, "found no GPU: no GPU"),
    ],
)
def test_host_machine_refuses_a_host_whose_inspection_found_no_gpu(observation, changes, cause):
    with pytest.raises(ValueError, match=f"node-1: GPU inspection .*{cause}"):
        topology.host_machine("node-1", {**observation(), **changes}, True)


def test_without_gpus_holds_for_a_host_with_no_gpu_device_node(observation):
    assert topology.without_gpus(observation(gpus=0))
    assert not topology.without_gpus(observation())


def test_network_finds_nothing_on_a_host_without_a_global_address(observation):
    found = observation()
    found["interfaces"] = [{"ifname": "eth0", "addr_info": [{"local": "fe80::1", "scope": "link"}]}]

    machine = topology.network(Machine("m", "m", ["0"]), found, False)

    assert (machine.interface, machine.address, machine.route_address) == ("", "", "")
    assert topology.no_hca(machine) == "no ACTIVE HCA port with a verbs device"


@pytest.mark.parametrize(
    ("addresses", "route", "expected"),
    [
        (["10.0.0.1", "2001:db8::1"], {"dev": "eth0", "gateway": "2001:db8::fe"}, "2001:db8::1"),
        (["10.0.0.1", "2001:db8::1"], {"dev": "eth0", "gateway": "10.0.0.254"}, "10.0.0.1"),
        (["10.0.0.1", "10.0.0.2"], {"dev": "eth0"}, ""),
        (["bogus", "127.0.0.1", "10.0.0.2"], {"dev": "eth0"}, "10.0.0.2"),
    ],
    ids=["dual-stack-v6-route", "dual-stack-v4-route", "ambiguous", "skips-invalid-and-loopback"],
)
def test_interface_address_picks_the_global_address_of_the_route_ip_version(
    observation, addresses, route, expected
):
    found = observation()
    found["interfaces"][0]["addr_info"] = [{"local": a, "scope": "global"} for a in addresses]
    found["routes"] = [route]

    assert topology.interface_address(found, "eth0") == expected


@pytest.fixture
def infiniband(tmp_path, monkeypatch):
    """HCA port directory and fake `ip` command."""
    port = tmp_path / "infiniband/mlx5_0/ports/1"
    for name, value in {
        "state": "4: ACTIVE",
        "link_layer": "Ethernet",
        "gids/3": "0000:0000:0000:0000:0000:ffff:c0a8:0001",
        "gid_attrs/types/3": "RoCE v2",
        "gid_attrs/ndevs/3": "ib0",
    }.items():
        (port / name).parent.mkdir(parents=True, exist_ok=True)
        (port / name).write_text(f"{value}\n")
    command = tmp_path / "bin/ip"
    command.parent.mkdir()
    command.write_text("#!/bin/sh\necho []\n")
    command.chmod(0o755)
    monkeypatch.setenv("PATH", f"{command.parent}:{os.environ['PATH']}")
    return tmp_path / "infiniband"


def test_both_probes_read_the_gid_of_an_hca_port(infiniband):
    root = "/sys/class/infiniband"
    script = topology.NODE_PROBE.replace(root, str(infiniband))
    shell = subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=True)
    inventory: dict[str, Any] = {}
    exec(inspect.getsource(hca_inventory).replace(root, str(infiniband)), inventory)

    [node] = topology.node_observation(shell.stdout)["hcas"]
    [host] = inventory["hca_inventory"]()

    assert topology.roce(node, "ib0", "192.168.0.1") == ("v2", 3)
    assert topology.roce(host, "ib0", "192.168.0.1") == ("v2", 3)


@pytest.mark.parametrize(
    ("interface", "address", "mode"),
    [
        pytest.param("ib0", "192.168.0.1", ("v2", 3), id="ipv4"),
        pytest.param("ib0", "fd00::1", ("v2", 4), id="ipv6"),
        pytest.param("ib1", "192.168.0.1", None, id="other-interface"),
        pytest.param("ib0", "192.168.0.2", None, id="other-address"),
    ],
)
def test_roce_selects_the_v2_gid_of_the_fabric_address(gid_table, interface, address, mode):
    port = {"link_layer": "Ethernet", "gids": gid_table("192.168.0.1")}
    port["gids"].append({"index": 4, "type": "RoCE v2", "ndev": "ib0", "gid": "fd00:0::1"})

    assert topology.roce(port, interface, address) == mode


def test_roce_gives_the_first_gid_of_an_infiniband_port():
    assert topology.roce({"link_layer": "InfiniBand"}, "ib0", "") == ("infiniband", 0)


def test_choose_hca_prefers_an_active_port_with_an_addressed_interface(observation):
    found = observation(hca=True, fabric="192.168.0.1")
    unaddressed = {**found["hcas"][0], "device": "mlx5_9", "netdevs": ["ib9"]}
    found["hcas"].insert(0, unaddressed)

    port, why = topology.choose_hca(found)

    assert port["device"] == "mlx5_0"
    assert why.endswith("with an addressed interface")


@pytest.mark.parametrize(
    ("hosts", "node_loss", "placed", "why"),
    [
        ([4], False, [(0, ("0", "1")), (0, ("2", "3"))], "2 engines on each of 1 host"),
        ([2, 2], False, [(0, ("0", "1")), (1, ("0", "1"))], "1 engine on each of 2 hosts"),
        (
            [2, 2],
            True,
            [(0, ("0",)), (1, ("0",)), (0, ("1",)), (1, ("1",))],
            "through the loss of any one node",
        ),
    ],
    ids=["one-host", "two-hosts", "node-loss"],
)
def test_layout_spreads_the_engines_over_the_machines(hosts, node_loss, placed, why):
    found = [Machine(f"m{n}", f"m{n}", gpus(count)) for n, count in enumerate(hosts)]

    engines, reason = topology.layout(found, node_loss=node_loss)

    assert [(engine.machine, engine.gpu_ids) for engine in engines] == placed
    assert [engine.n for engine in engines] == list(range(1, len(placed) + 1))
    assert why in reason


def test_layout_refuses_a_machine_with_fewer_gpus_than_engines():
    with pytest.raises(ValueError, match="m0 has 1 GPUs for 2 engines"):
        topology.layout([Machine("m0", "m0", ["0"])], node_loss=False)


def test_layout_by_gpus_runs_as_many_engines_as_each_machine_holds():
    found = [Machine("a", "a", gpus(4)), Machine("b", "b", gpus(2))]

    engines, why = topology.layout_by_gpus(found, 2)

    assert [(engine.machine, engine.slot, engine.gpu_ids) for engine in engines] == [
        (0, 0, ("0", "1")),
        (1, 0, ("0", "1")),
        (0, 1, ("2", "3")),
    ]
    assert why == "3 engines, each with 2 GPUs: 2 on a, 1 on b"


@pytest.mark.parametrize(
    ("counts", "per_engine", "cause"),
    [
        ([2], 0, "one GPU at least"),
        ([4, 3], 2, "b has 3 GPUs, which 2 does not divide"),
        ([2], 2, "leaves 1 engine on a; a fleet needs 2"),
    ],
)
def test_layout_by_gpus_refuses_a_share_the_machines_cannot_hold(counts, per_engine, cause):
    found = [Machine(name, name, gpus(count)) for name, count in zip("ab", counts, strict=False)]

    with pytest.raises(ValueError, match=cause):
        topology.layout_by_gpus(found, per_engine)


def test_assign_refuses_more_gpus_than_a_machine_holds_for_gpus_per_engine():
    with pytest.raises(ValueError, match=r"places 2 engines there with .*gpusPerEngine 2 each"):
        topology.assign([Machine("a", "a", gpus(3))], [0, 0], per_engine=2)


@pytest.mark.parametrize(
    ("count", "node_loss", "places"),
    [(0, False, []), (1, False, [0, 0]), (3, False, [0, 1, 2]), (1, True, [0, 0])],
)
def test_placement_gives_the_machine_of_each_engine(count, node_loss, places):
    assert topology.placement(count, node_loss=node_loss) == places


def test_survives_holds_when_any_one_machine_can_be_lost():
    two = [topology.Engine(n, n - 1, 0, ()) for n in (1, 2)]
    four = [topology.Engine(n, n % 2, 0, ()) for n in (1, 2, 3, 4)]

    assert not topology.survives(two)
    assert topology.survives(four)


def test_transport_follows_the_fleet_then_the_machines(machines):
    rdma = machines(("a", "10.0.0.1", 1, True), ("b", "10.0.0.2", 1, True))
    tcp = machines(("a", "10.0.0.1", 1, True), ("b", "10.0.0.2", 1, False))
    spread = [topology.Engine(1, 0, 0, ()), topology.Engine(2, 1, 0, ())]
    shared = [topology.Engine(1, 0, 0, ()), topology.Engine(2, 0, 1, ())]

    assert topology.transport({}, rdma, spread)[0] == RDMA
    assert topology.transport({}, rdma, shared) == (TCP, topology.transport({}, rdma, shared)[1])
    assert "share one machine" in topology.transport({}, rdma, shared)[1]
    assert topology.transport({}, tcp, spread)[1].startswith("ucx_rdma needs an HCA")
    assert topology.transport({"NARWHAL_TRANSFER_TRANSPORT": TCP}, rdma, spread) == (
        TCP,
        "the fleet",
    )


def nvlinked(peers: dict[str, list[str]]) -> Machine:
    """Machine whose probe lists the NVLink peers of each GPU."""
    machine = Machine("a", "a", sorted(peers))
    machine.observed = {
        "gpus": [
            {"id": gpu, "uuid": f"GPU-{gpu}", "nvlink": linked} for gpu, linked in peers.items()
        ]
    }
    return machine


MESH = {"0": ["1", "2", "3"], "1": ["0", "2", "3"], "2": ["0", "1", "3"], "3": ["0", "1", "2"]}
PAIRS = [topology.Engine(1, 0, 0, ("0", "1")), topology.Engine(2, 0, 1, ("2", "3"))]
SINGLES = [topology.Engine(n, 0, n, (str(n),)) for n in (0, 1)]


@pytest.mark.parametrize(
    ("found", "engines", "linked"),
    [
        ([nvlinked(MESH)], PAIRS, True),
        ([nvlinked({**MESH, "1": ["0", "2"]})], PAIRS, False),
        ([nvlinked({**MESH, "1": ["0"]})], SINGLES, True),
        ([nvlinked(MESH), nvlinked(MESH)], [PAIRS[0], topology.Engine(2, 1, 0, ("2", "3"))], False),
        ([Machine("a", "a", ["0", "1", "2", "3"])], PAIRS, False),
    ],
    ids=["mesh", "one-gpu-short", "only-pair-linked", "two-machines", "unprobed"],
)
def test_nvlink_mesh_needs_one_machine_and_nvlink_between_every_engine(found, engines, linked):
    assert topology.nvlink_mesh(found, engines) is linked


def test_nvlink_mesh_reads_the_gpu_ids_that_the_fleet_names():
    found = [nvlinked({**MESH, "1": ["0"]})]
    named = {"NARWHAL_NODE_1_GPU_IDS": "0", "NARWHAL_NODE_2_GPU_IDS": "GPU-2"}

    assert not topology.nvlink_mesh(found, PAIRS)
    assert topology.nvlink_mesh(found, PAIRS, named)
    assert not topology.nvlink_mesh(
        found, PAIRS, {"NARWHAL_NODE_1_GPU_IDS": "2", "NARWHAL_NODE_2_GPU_IDS": "GPU-1"}
    )


def test_derive_gives_each_engine_its_gpus_ports_and_hca_over_rdma(machines):
    found = machines(("a", "10.0.0.1", 2, True), ("b", "10.0.0.2", 2, True))
    engines, _ = topology.layout(found, node_loss=False)

    derived = topology.derive({}, found, engines)

    assert derived.values["NARWHAL_TRANSFER_TRANSPORT"] == RDMA
    assert derived.values["NARWHAL_NODE_2_GPU_IDS"] == "0,1"
    assert derived.values["NARWHAL_NODE_2_IP"] == "192.168.0.2"
    assert derived.values["NARWHAL_NODE_1_TRANSFER_NET_DEVICES"] == "mlx5_0:1"
    assert derived.values["NARWHAL_NODE_1_TRANSFER_DEVICES"] == '["/dev/infiniband/uverbs0"]'
    assert (
        derived.values["NARWHAL_NODE_1_RDMA_ROCE_MODE"],
        derived.values["NARWHAL_NODE_1_RDMA_GID_INDEX"],
    ) == ("v2", "3")
    assert derived.engines[1] | {"role": "engine-2", "machine": "b"} == derived.engines[1]
    assert derived.engines[1]["engine_port"] == "8002"
    assert derived.product() == {
        "engines": derived.engines,
        "derived": dict(sorted(derived.values.items())),
    }


def test_derive_keeps_every_value_the_fleet_sets(machines):
    found = machines(("a", "10.0.0.1", 2, True), ("b", "10.0.0.2", 2, True))
    engines, _ = topology.layout(found, node_loss=False)
    env = {
        "NARWHAL_NODE_1_GPU_IDS": "1",
        "NARWHAL_ENGINE_PORT": "7000",
        "NARWHAL_NODE_2_RDMA_GID_INDEX": "5",
    }

    derived = topology.derive(env, found, engines)

    assert "NARWHAL_NODE_1_GPU_IDS" not in derived.values
    assert "NARWHAL_NODE_1_ENGINE_PORT" not in derived.values
    assert derived.fallback == {"NARWHAL_NODE_2_RDMA_GID_INDEX": "3"}
    assert derived.written()["NARWHAL_NODE_2_RDMA_GID_INDEX"] == "3"
    assert derived.engines[1]["rdma_gid_index"] == "5"


def test_derive_leaves_the_transport_to_an_engine_transport_the_fleet_sets(machines):
    found = machines(("a", "10.0.0.1", 2, True), ("b", "10.0.0.2", 2, True))
    engines, _ = topology.layout(found, node_loss=False)

    derived = topology.derive({"NARWHAL_NODE_1_TRANSFER_TRANSPORT": RDMA}, found, engines)

    assert "NARWHAL_TRANSFER_TRANSPORT" not in derived.values
    assert derived.values["NARWHAL_NODE_1_TRANSFER_NET_DEVICES"] == "mlx5_0:1"
    assert "NARWHAL_NODE_2_TRANSFER_NET_DEVICES" not in derived.values


def test_derive_uses_the_hca_port_and_interface_the_fleet_names(machines, observation):
    found = machines(("a", "10.0.0.1", 2, True), ("b", "10.0.0.2", 2, True))
    second = {**found[0].observed["hcas"][0], "device": "mlx5_1", "netdevs": ["eth0"]}
    for machine in found:
        machine.observed["hcas"].append(second)
    engines, _ = topology.layout(found, node_loss=False)

    by_interface = topology.derive({"NARWHAL_FABRIC_INTERFACE": "eth0"}, found, engines)
    by_port = topology.derive({"NARWHAL_NODE_1_TRANSFER_NET_DEVICES": "mlx5_9:1"}, found, engines)

    assert by_interface.values["NARWHAL_NODE_1_TRANSFER_NET_DEVICES"] == "mlx5_1:1"
    assert by_interface.values["NARWHAL_NODE_1_IP"] == "10.0.0.1"
    assert "NARWHAL_NODE_1_FABRIC_INTERFACE" not in by_port.values
    assert "NARWHAL_NODE_1_RDMA_GID_INDEX" not in by_port.values


def test_derive_names_the_kubernetes_node_of_each_engine_and_no_address(machines):
    found = machines(("a", "10.0.0.1", 1, False), ("b", "10.0.0.2", 1, False), rdma=False)
    engines, _ = topology.layout(found, node_loss=False)

    derived = topology.derive({}, found, engines, node_variable="KUBERNETES_NODE")

    assert derived.values["NARWHAL_NODE_2_KUBERNETES_NODE"] == "b"
    assert derived.values["NARWHAL_TRANSFER_TRANSPORT"] == TCP
    assert "NARWHAL_NODE_1_IP" not in derived.values


def test_overlay_keeps_the_gid_index_and_roce_mode_the_fleet_sets():
    env = {"NARWHAL_RDMA_ROCE_MODE": "v1", "NARWHAL_NODE_1_RDMA_GID_INDEX": "7", "A": "1"}
    derived = {
        "NARWHAL_NODE_1_RDMA_GID_INDEX": "3",
        "NARWHAL_NODE_1_RDMA_ROCE_MODE": "v2",
        "NARWHAL_NODE_1_GPU_IDS": "0",
    }

    assert topology.overlay(env, derived) == {
        "NARWHAL_RDMA_ROCE_MODE": "v1",
        "NARWHAL_NODE_1_RDMA_GID_INDEX": "7",
        "A": "1",
        "NARWHAL_NODE_1_GPU_IDS": "0",
    }


@pytest.mark.parametrize(("value", "result"), [(None, None), ("4", 4)], ids=["unset", "set"])
def test_gpus_per_engine_reads_the_fleet_value(value, result):
    env = {} if value is None else {topology.GPUS_PER_ENGINE: value}

    assert topology.gpus_per_engine(env) == result


@pytest.mark.parametrize("value", ["0", "two", "-1"])
def test_gpus_per_engine_refuses_a_value_below_one(value):
    with pytest.raises(ValueError, match=r"spec\.engines\.gpusPerEngine"):
        topology.gpus_per_engine({topology.GPUS_PER_ENGINE: value})


def node(name, *, ready="True", gpu=2, rdma=0, cordoned=False, taints=(), since=None):
    """Kubernetes node with a Ready condition and allocatable GPUs."""
    condition = {"type": "Ready", "status": ready} | (
        {"lastTransitionTime": since} if since else {}
    )
    allocatable = {"cpu": "8", "memory": "1Gi", "example.com/gpu": str(gpu), "rdma/hca": str(rdma)}
    return {
        "metadata": {"name": name},
        "spec": {"unschedulable": cordoned, "taints": list(taints)},
        "status": {"conditions": [condition], "allocatable": allocatable},
    }


GPU_TAINT = {"key": "gpu", "value": "yes", "effect": "NoSchedule"}


def test_node_machines_takes_the_ready_schedulable_gpu_nodes_and_names_the_others():
    nodes = [
        node("a", rdma=1),
        node("b", ready="False", since="2026-01-01T00:00:00Z"),
        node("c", cordoned=True),
        node("d", gpu=0),
        node("e", taints=[GPU_TAINT, {"key": "soft", "effect": "PreferNoSchedule"}]),
        node("f", taints=[{"key": "example.com/gpu", "effect": "NoSchedule"}]),
    ]

    found, skipped = topology.node_machines(nodes, [])

    assert [(m.name, m.gpus, m.gpu_resource, m.rdma_resource) for m in found] == [
        ("a", ["0", "1"], "example.com/gpu", "rdma/hca"),
        ("f", ["0", "1"], "example.com/gpu", ""),
    ]
    assert skipped == [
        "node b is Ready False since 2026-01-01T00:00:00Z",
        "node c is cordoned",
        "node d offers no GPU resource",
        "node e carries the taint gpu=yes:NoSchedule, which the engine pods do not tolerate",
    ]


def test_node_machines_admits_a_tainted_node_the_tolerations_match():
    tolerations = [{"key": "gpu", "operator": "Exists"}]

    found, _ = topology.node_machines([node("e", taints=[GPU_TAINT])], [], "", tolerations)

    assert [machine.name for machine in found] == ["e"]


@pytest.mark.parametrize(
    ("nodes", "chosen", "resource", "cause"),
    [
        ([node("a")], ["z"], "", "the cluster has no node z"),
        ([node("a", cordoned=True)], ["a"], "", "node a is cordoned"),
        ([node("a")], [], "other.com/gpu", "no Ready, schedulable node"),
    ],
)
def test_node_machines_refuses_chosen_nodes_that_cannot_run_engines(nodes, chosen, resource, cause):
    with pytest.raises(ValueError, match=cause):
        topology.node_machines(nodes, chosen, resource)


@pytest.mark.parametrize(
    ("found", "why"),
    [
        (None, topology.GONE),
        (node("a"), ""),
        (node("a", ready="Unknown"), "is Ready Unknown"),
        ({"status": {"conditions": [{"type": "MemoryPressure"}]}}, "reports no Ready condition"),
    ],
)
def test_node_not_ready_says_why_a_node_is_not_ready(found, why):
    assert topology.node_not_ready(found) == why


@pytest.mark.parametrize(
    ("toleration", "matches"),
    [
        ({"operator": "Exists"}, True),
        ({"key": "gpu", "value": "yes"}, True),
        ({"key": "gpu", "value": "no"}, False),
        ({"key": "gpu", "operator": "Exists", "effect": "NoExecute"}, False),
        ({"key": "other", "operator": "Exists"}, False),
    ],
)
def test_tolerates_matches_a_taint_as_the_scheduler_does(toleration, matches):
    assert topology.tolerates(toleration, GPU_TAINT) is matches


def test_tainted_names_one_taint_or_several():
    assert topology.tainted(["a:NoSchedule"]).startswith("carries the taint a:NoSchedule,")
    assert topology.tainted(["a:NoSchedule", "b:NoExecute"]).startswith("carries the taints a")


def shared(observation, address, uuids):
    """Machine whose GPUs carry the given UUIDs, as a host sharing another's GPUs reports."""
    found = observation(address, gpus=len(uuids))
    for gpu, uuid in zip(found["gpus"], uuids, strict=True):
        gpu["uuid"] = uuid
    return topology.host_machine(address, found, False)


def test_check_distinct_gpus_refuses_two_hosts_that_report_one_gpu(observation):
    machines = [
        shared(observation, "10.0.0.1", ["GPU-a", "GPU-b"]),
        shared(observation, "10.0.0.2", ["GPU-b"]),
    ]
    cause = (
        r"10\.0\.0\.1 and 10\.0\.0\.2 report the same GPU, GPU-b "
        r"\(GPU 1 of 10\.0\.0\.1, GPU 0 of 10\.0\.0\.2\).*; fix it"
    )
    with pytest.raises(ValueError, match=cause):
        topology.check_distinct_gpus(machines, None, "fix it")


def test_check_distinct_gpus_allows_a_shared_gpu_that_one_host_leaves_unused(observation):
    machines = [
        shared(observation, "10.0.0.1", ["GPU-a", "GPU-b"]),
        shared(observation, "10.0.0.2", ["GPU-b"]),
    ]
    engines = [topology.Engine(1, 0, 0, ("0",)), topology.Engine(2, 1, 0, ("0",))]
    topology.check_distinct_gpus(machines, engines, "fix it")
    with pytest.raises(ValueError, match="report the same GPU, GPU-b"):
        topology.check_distinct_gpus(machines, engines, "fix it", {"NARWHAL_NODE_1_GPU_IDS": "1"})


def test_check_distinct_gpus_allows_hosts_without_gpu_uuids(observation):
    machines = [topology.host_machine(a, observation(a), False) for a in ("10.0.0.1", "10.0.0.2")]
    topology.check_distinct_gpus(machines, None, "fix it")
