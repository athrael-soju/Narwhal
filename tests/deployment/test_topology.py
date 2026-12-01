"""Tests for the topology `discover` derives.

They cover the layout rule for any number of hosts or nodes, the override precedence of the
fleet's own values, the node probe's parsing, and the derivation over the discovery fixtures.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from narwhal.deployment import deploy, discovery, fabric, kubernetes_target, topology
from narwhal.deployment.role_env import read_environment, write_environment
from narwhal.deployment.topology import Machine, layout, per_machine, placement
from tests.deployment import test_discovery


def machine(name: str, gpus: int, *, hca: bool = False) -> Machine:
    found = Machine(name, f"node {name}", [str(i) for i in range(gpus)])
    if hca:
        found.hca = {"device": "mlx5_0", "port": 1, "verbs": "/dev/infiniband/uverbs0"}
    return found


def hca_port(
    interface: str = "fabric0", link: str = "Ethernet", device: str = "mlx5_0", gid: int = 3
) -> dict:
    return {
        "device": device,
        "port": 1,
        "state": "4: ACTIVE",
        "link_layer": link,
        "verbs": f"/dev/infiniband/uverbs{device[-1]}",
        "netdevs": [interface],
        "gids": [
            {"index": 1, "type": "IB/RoCE v1", "ndev": interface},
            {"index": gid, "type": "RoCE v2", "ndev": interface},
        ],
    }


def network(address: str, hcas: list[dict] | None = None) -> dict:
    return {
        "interfaces": [
            {"ifname": "eth0", "addr_info": [{"local": "192.0.2.10", "scope": "global"}]},
            {"ifname": "fabric0", "addr_info": [{"local": address, "scope": "global"}]},
            {
                "ifname": "fabric1",
                "addr_info": [{"local": "10.1." + address[5:], "scope": "global"}],
            },
        ],
        "routes": [{"dst": "default", "dev": "eth0"}],
        "hcas": hcas or [],
    }


class LayoutTests(unittest.TestCase):
    def test_engines_that_take_a_number_of_gpus_fill_each_host(self):
        engines, why = topology.layout_by_gpus([machine("a", 8)], 1)
        self.assertEqual(
            [(e.n, e.machine, e.gpu_ids) for e in engines][:2], [(1, 0, ("0",)), (2, 0, ("1",))]
        )
        self.assertEqual(len(engines), 8)
        self.assertEqual(why, "8 engines, each with 1 GPU: 8 on node a")
        engines, why = topology.layout_by_gpus([machine("a", 8), machine("b", 4)], 2)
        # The first engine of every host before any second one.
        self.assertEqual([e.machine for e in engines], [0, 1, 0, 1, 0, 0])
        self.assertTrue(all(len(e.gpu_ids) == 2 for e in engines))
        self.assertEqual(why, "6 engines, each with 2 GPUs: 4 on node a, 2 on node b")

    def test_a_gpu_count_that_does_not_divide_a_hosts_gpus_is_refused(self):
        with self.assertRaisesRegex(ValueError, "node a has 8 GPUs, which 3 does not divide"):
            topology.layout_by_gpus([machine("a", 8)], 3)
        with self.assertRaisesRegex(ValueError, "leaves 1 engine on node a; a fleet needs 2"):
            topology.layout_by_gpus([machine("a", 8)], 8)
        with self.assertRaisesRegex(ValueError, "one GPU at least"):
            topology.layout_by_gpus([machine("a", 8)], 0)

    """One rule lays out every inventory: the fewest engines on each machine that give the
    fleet two, and on Kubernetes that keep two through a node loss where the GPUs allow."""

    def shape(self, engines: list[topology.Engine]) -> list[tuple[int, int, tuple[str, ...]]]:
        return [(e.machine, e.slot, e.gpu_ids) for e in engines]

    def test_hosts_one_two_and_three(self):
        for count, expected in (
            (1, [(0, 0, ("0", "1")), (0, 1, ("2", "3"))]),
            (2, [(0, 0, ("0", "1", "2", "3")), (1, 0, ("0", "1", "2", "3"))]),
            (3, [(index, 0, ("0", "1", "2", "3")) for index in range(3)]),
        ):
            with self.subTest(hosts=count):
                machines = [machine(str(i), 4) for i in range(count)]
                engines, why = layout(machines, node_loss=False)
                self.assertEqual(self.shape(engines), expected)
                self.assertNotIn("loss", why)
                # The placement before inspection is the layout's.
                self.assertEqual(placement(count), [e.machine for e in engines])

    def test_nodes_one_two_and_three(self):
        for count, expected, survives in (
            (1, [(0, 0, ("0", "1")), (0, 1, ("2", "3"))], False),
            (
                2,
                [(0, 0, ("0", "1")), (1, 0, ("0", "1")), (0, 1, ("2", "3")), (1, 1, ("2", "3"))],
                True,
            ),
            (3, [(index, 0, ("0", "1", "2", "3")) for index in range(3)], True),
        ):
            with self.subTest(nodes=count):
                machines = [machine(str(i), 4) for i in range(count)]
                engines, why = layout(machines, node_loss=True)
                self.assertEqual(self.shape(engines), expected)
                self.assertEqual(topology.survives(engines), survives)
                self.assertEqual("loss of any one node" in why, survives)

    def test_nodes_with_one_gpu_each_take_the_fewest_engines_their_gpus_allow(self):
        engines, why = layout([machine("a", 1), machine("b", 1)], node_loss=True)
        self.assertEqual(self.shape(engines), [(0, 0, ("0",)), (1, 0, ("0",))])
        self.assertNotIn("loss", why)

    def test_a_machine_with_fewer_gpus_than_engines_is_refused(self):
        with self.assertRaisesRegex(ValueError, "node a has 1 GPUs for 2 engines"):
            layout([machine("a", 1)], node_loss=False)

    def test_machines_with_different_gpu_counts_give_each_engine_the_same_share(self):
        engines, _ = layout([machine("a", 4), machine("b", 2), machine("c", 2)], node_loss=True)
        self.assertEqual([e.gpu_ids for e in engines], [("0", "1")] * 3)

    def test_the_rule_holds_for_any_count(self):
        for count in range(1, 9):
            for node_loss in (False, True):
                with self.subTest(count=count, node_loss=node_loss):
                    per = per_machine(count, node_loss=node_loss, gpus=8)
                    self.assertGreaterEqual(per * count, topology.SERVING_ENGINES)
                    if node_loss and count > 1:
                        self.assertGreaterEqual(per * (count - 1), topology.SERVING_ENGINES)

    def test_assign_keeps_the_places_the_fleet_names(self):
        engines = topology.assign([machine("a", 4), machine("b", 4)], [1, 1, 0])
        self.assertEqual(
            self.shape(engines), [(1, 0, ("0", "1")), (1, 1, ("2", "3")), (0, 0, ("0", "1"))]
        )

    def test_gpus_per_engine_sets_each_engines_gpus_in_place_of_the_share(self):
        engines = topology.assign([machine("a", 8), machine("b", 4)], [0, 1, 0], per_engine=2)
        self.assertEqual(
            self.shape(engines), [(0, 0, ("0", "1")), (1, 0, ("0", "1")), (0, 1, ("2", "3"))]
        )

    def test_a_machine_short_of_gpus_per_engine_names_both_fields(self):
        with self.assertRaises(ValueError) as caught:
            topology.assign([machine("a", 4), machine("b", 4)], [0, 0, 1], per_engine=3)
        self.assertEqual(
            str(caught.exception),
            "node a has 4 GPUs, and spec.engines.nodes places 2 engines there with "
            "spec.engines.gpusPerEngine 3 each, 6 GPUs",
        )

    def test_gpus_per_engine_comes_from_its_variable(self):
        self.assertIsNone(topology.gpus_per_engine({}))
        self.assertEqual(topology.gpus_per_engine({topology.GPUS_PER_ENGINE: "2"}), 2)
        for value in ("0", "two", "-1"):
            with self.subTest(value), self.assertRaisesRegex(ValueError, "gpusPerEngine"):
                topology.gpus_per_engine({topology.GPUS_PER_ENGINE: value})


class DerivationTests(unittest.TestCase):
    def machines(self) -> list[Machine]:
        found = []
        for index, address in enumerate(("10.0.0.1", "10.0.0.2")):
            gpus = [{"id": str(gpu), "name": "G"} for gpu in range(2)]
            observed = {**network(address, [hca_port()]), "gpus": gpus}
            found.append(topology.host_machine(f"node-{index + 1}", observed, True))
        return found

    def test_engines_across_machines_with_hcas_take_rdma_through_the_hca(self):
        machines = self.machines()
        engines = topology.assign(machines, [0, 1])
        found = topology.derive({}, machines, engines)
        self.assertEqual(found.values["NARWHAL_TRANSFER_TRANSPORT"], topology.RDMA)
        self.assertEqual(found.values["NARWHAL_NODE_2_FABRIC_INTERFACE"], "fabric0")
        self.assertEqual(found.values["NARWHAL_NODE_1_TRANSFER_NET_DEVICES"], "mlx5_0:1")
        self.assertEqual(
            found.values["NARWHAL_NODE_1_TRANSFER_DEVICES"], '["/dev/infiniband/uverbs0"]'
        )
        self.assertEqual(found.values["NARWHAL_NODE_1_RDMA_ROCE_MODE"], "v2")
        self.assertEqual(found.values["NARWHAL_NODE_1_RDMA_GID_INDEX"], "3")
        self.assertEqual(found.values["NARWHAL_NODE_2_ENGINE_PORT"], "8002")
        self.assertEqual(found.values["NARWHAL_NODE_2_UCX_TCP_PORT_RANGE"], "20100-20199")
        self.assertIn("discovery:", found.sources["NARWHAL_NODE_1_FABRIC_INTERFACE"])
        self.assertEqual([e["role"] for e in found.record()["engines"]], ["engine-1", "engine-2"])

    def test_engines_on_one_machine_take_tcp(self):
        machines = self.machines()[:1]
        found = topology.derive({}, machines, topology.assign(machines, [0, 0]))
        self.assertEqual(found.values["NARWHAL_TRANSFER_TRANSPORT"], topology.TCP)
        self.assertNotIn("NARWHAL_NODE_1_TRANSFER_NET_DEVICES", found.values)

    def test_a_machine_without_an_hca_sends_every_engine_over_tcp(self):
        machines = [*self.machines()[:1], machine("c", 1)]
        kind, why = topology.transport({}, machines, topology.assign(machines, [0, 1]))
        self.assertEqual(kind, topology.TCP)
        self.assertIn("node c: no HCA port was inspected", why)

    def test_the_fleets_values_take_precedence(self):
        machines = self.machines()
        engines = topology.assign(machines, [0, 1])
        env = {
            # A fleet-wide field and one engine's own override the derived values.
            "NARWHAL_FABRIC_INTERFACE": "eth9",
            "NARWHAL_NODE_2_GPU_IDS": "0",
            "NARWHAL_NODE_1_ENGINE_PORT": "8100",
            "NARWHAL_NODE_1_TRANSFER_NET_DEVICES": "mlx5_9:1",
            "NARWHAL_RDMA_ROCE_MODE": "infiniband",
            "NARWHAL_TRANSFER_TRANSPORT": topology.RDMA,
        }
        found = topology.derive(env, machines, engines)
        for name in (
            "NARWHAL_TRANSFER_TRANSPORT",
            "NARWHAL_NODE_1_FABRIC_INTERFACE",
            "NARWHAL_NODE_2_FABRIC_INTERFACE",
            "NARWHAL_NODE_2_GPU_IDS",
            "NARWHAL_NODE_1_ENGINE_PORT",
            "NARWHAL_NODE_1_TRANSFER_NET_DEVICES",
            "NARWHAL_NODE_1_RDMA_ROCE_MODE",
        ):
            self.assertNotIn(name, found.values)
        self.assertEqual(found.values["NARWHAL_NODE_1_GPU_IDS"], "0,1")
        self.assertEqual(found.values["NARWHAL_NODE_2_TRANSFER_NET_DEVICES"], "mlx5_0:1")
        # The GID follows the fleet's interface, which has no RoCE v2 GID here.
        self.assertNotIn("NARWHAL_NODE_1_RDMA_GID_INDEX", found.values)
        record = found.record()["engines"]
        self.assertEqual(record[0]["fabric_interface"], "eth9")
        self.assertEqual(record[0]["engine_port"], "8100")

    def test_a_named_hca_port_gives_the_engine_its_device_interface_and_gid(self):
        # Two HCAs on each host. Discovery chooses mlx5_0 on fabric0. The fleet names mlx5_1.
        machines = []
        for index, address in enumerate(("10.0.0.1", "10.0.0.2")):
            hcas = [hca_port(), hca_port("fabric1", device="mlx5_1", gid=5)]
            observed = {**network(address, hcas), "gpus": [{"id": "0", "name": "G"}]}
            machines.append(topology.host_machine(f"node-{index + 1}", observed, True))
        env = {"NARWHAL_NODE_1_TRANSFER_NET_DEVICES": "mlx5_1:1"}
        found = topology.derive(env, machines, topology.assign(machines, [0, 1])).values
        self.assertNotIn("NARWHAL_NODE_1_TRANSFER_NET_DEVICES", found)
        self.assertEqual(found["NARWHAL_NODE_1_TRANSFER_DEVICES"], '["/dev/infiniband/uverbs1"]')
        self.assertEqual(found["NARWHAL_NODE_1_FABRIC_INTERFACE"], "fabric1")
        self.assertEqual(found["NARWHAL_NODE_1_RDMA_GID_INDEX"], "5")
        # Engine 2 keeps the HCA discovery chose.
        self.assertEqual(found["NARWHAL_NODE_2_TRANSFER_NET_DEVICES"], "mlx5_0:1")
        self.assertEqual(found["NARWHAL_NODE_2_FABRIC_INTERFACE"], "fabric0")
        self.assertEqual(found["NARWHAL_NODE_2_RDMA_GID_INDEX"], "3")
        # A port the inspection does not list gives no HCA value at all.
        env = {"NARWHAL_TRANSFER_NET_DEVICES": "mlx5_7:1"}
        found = topology.derive(env, machines, topology.assign(machines, [0, 1])).values
        for name in ("TRANSFER_DEVICES", "FABRIC_INTERFACE", "RDMA_GID_INDEX", "RDMA_ROCE_MODE"):
            self.assertNotIn(f"NARWHAL_NODE_1_{name}", found)

    def two_hca_machines(self) -> list[Machine]:
        """Two hosts with mlx5_0 on fabric0, which discovery chooses, and mlx5_1 on fabric1."""
        machines = []
        for index, address in enumerate(("10.0.0.1", "10.0.0.2")):
            hcas = [hca_port(), hca_port("fabric1", device="mlx5_1", gid=5)]
            observed = {**network(address, hcas), "gpus": [{"id": "0", "name": "G"}]}
            machines.append(topology.host_machine(f"node-{index + 1}", observed, True))
        return machines

    def test_the_fabric_interface_the_fleet_names_chooses_its_hca_port(self):
        machines = self.two_hca_machines()
        env = {"NARWHAL_NODE_1_FABRIC_INTERFACE": "fabric1"}
        found = topology.derive(env, machines, topology.assign(machines, [0, 1]))
        values = found.values
        self.assertEqual(values["NARWHAL_NODE_1_TRANSFER_NET_DEVICES"], "mlx5_1:1")
        self.assertEqual(values["NARWHAL_NODE_1_TRANSFER_DEVICES"], '["/dev/infiniband/uverbs1"]')
        self.assertEqual(values["NARWHAL_NODE_1_RDMA_GID_INDEX"], "5")
        self.assertIn(
            "fabric1, the interface the fleet names",
            found.sources["NARWHAL_NODE_1_TRANSFER_NET_DEVICES"],
        )
        # Engine 2 keeps the HCA discovery chose.
        self.assertEqual(values["NARWHAL_NODE_2_TRANSFER_NET_DEVICES"], "mlx5_0:1")
        self.assertEqual(values["NARWHAL_NODE_2_RDMA_GID_INDEX"], "3")

    def test_a_gid_index_and_roce_mode_the_fleet_sets_keep_the_derived_ones_beside(self):
        machines = self.machines()
        env = {"NARWHAL_NODE_1_RDMA_GID_INDEX": "7", "NARWHAL_RDMA_ROCE_MODE": "v1"}
        found = topology.derive(env, machines, topology.assign(machines, [0, 1]))
        self.assertNotIn("NARWHAL_NODE_1_RDMA_GID_INDEX", found.values)
        written = found.written()
        self.assertEqual(written["NARWHAL_NODE_1_RDMA_GID_INDEX"], "3")
        self.assertEqual(written["NARWHAL_NODE_1_RDMA_ROCE_MODE"], "v2")
        self.assertEqual(found.product(), topology.product(found.record()))
        self.assertNotIn("NARWHAL_NODE_1_RDMA_GID_INDEX", found.product()["derived"])
        # The fleet's values hold while it sets them, and the derived ones once it does not.
        kept = topology.overlay(env, written)
        self.assertEqual(kept["NARWHAL_NODE_1_RDMA_GID_INDEX"], "7")
        self.assertEqual(kept["NARWHAL_RDMA_ROCE_MODE"], "v1")
        self.assertNotIn("NARWHAL_NODE_1_RDMA_ROCE_MODE", kept)
        removed = topology.overlay({}, written)
        rdma = fabric.rdma_input(removed, "engine-1", "mlx5_0:1")
        self.assertEqual((rdma.gid_index, rdma.mode), (3, "v2"))

    def test_the_product_digest_ignores_the_sources(self):
        def product(state: str) -> tuple[dict, dict]:
            hcas = [hca_port(), {**hca_port(device="mlx5_2"), "state": state, "port": 2}]
            machines = []
            for index, address in enumerate(("10.0.0.1", "10.0.0.2")):
                observed = {**network(address, hcas), "gpus": [{"id": "0", "name": "G"}]}
                machines.append(topology.host_machine(f"node-{index + 1}", observed, True))
            found = topology.derive({}, machines, topology.assign(machines, [0, 1]))
            return found.product(), found.record()

        # An unused port that goes down changes a source's prose, not a value.
        (up, up_record), (down, down_record) = product("4: ACTIVE"), product("1: DOWN")
        self.assertNotEqual(up_record["sources"], down_record["sources"])
        self.assertEqual(up, down)
        self.assertNotIn("sources", up)
        self.assertEqual(up["derived"]["NARWHAL_NODE_1_RDMA_GID_INDEX"], "3")
        self.assertEqual(topology.product(up_record), up)

    def test_an_engine_that_names_its_own_transport_keeps_the_fleet_transport_unset(self):
        machines = self.machines()
        env = {"NARWHAL_NODE_1_TRANSFER_TRANSPORT": topology.TCP}
        found = topology.derive(env, machines, topology.assign(machines, [0, 1]))
        self.assertNotIn("NARWHAL_TRANSFER_TRANSPORT", found.values)

    def test_a_kubernetes_derivation_places_each_engine_on_its_node(self):
        machines = self.machines()
        found = topology.derive(
            {}, machines, topology.assign(machines, [0, 1]), node_variable="KUBERNETES_NODE"
        )
        self.assertEqual(found.values["NARWHAL_NODE_2_KUBERNETES_NODE"], "node-2")


class NodeProbeTests(unittest.TestCase):
    def test_the_probe_output_reads_as_the_ssh_inspection(self):
        output = "\n".join(
            [
                'narwhal-interfaces [{"ifname": "fabric0"}]',
                'narwhal-routes [{"dst": "default", "dev": "eth0"}]',
                "narwhal-hca-port mlx5_0 1 /dev/infiniband/uverbs0 fabric0,fabric1 Ethernet "
                "4: ACTIVE",
                "narwhal-hca-gid mlx5_0 1 3 fabric0 RoCE v2",
                "narwhal-hca-gid mlx5_0 1 0 - IB/RoCE v1",
                "narwhal-hca-port mlx5_1 1 - - - -",
                "narwhal-hca mlx5_0:1 12",
                topology.NODE_PROBE_DONE,
            ]
        )
        found = topology.node_observation(output)
        self.assertEqual(found["interfaces"], [{"ifname": "fabric0"}])
        self.assertEqual(found["routes"][0]["dev"], "eth0")
        first, second = found["hcas"]
        self.assertEqual(first["state"], "4: ACTIVE")
        self.assertEqual(first["netdevs"], ["fabric0", "fabric1"])
        # Sorted by index, as the SSH inspection lists them.
        self.assertEqual(
            first["gids"],
            [
                {"index": 0, "type": "IB/RoCE v1", "ndev": ""},
                {"index": 3, "type": "RoCE v2", "ndev": "fabric0"},
            ],
        )
        self.assertEqual((second["verbs"], second["netdevs"], second["state"]), (None, [], ""))
        self.assertEqual(topology.choose_hca(found)[0]["device"], "mlx5_0")

    def test_the_first_roce_v2_gid_is_the_lowest_index_on_both_targets(self):
        # The shell's glob lists 10 before 2.
        lines = ["narwhal-hca-port mlx5_0 1 /dev/infiniband/uverbs0 fabric0 Ethernet 4: ACTIVE"]
        lines += [f"narwhal-hca-gid mlx5_0 1 {i} fabric0 RoCE v2" for i in (0, 1, 10, 11, 2, 3)]
        found = topology.node_observation("\n".join([*lines, topology.NODE_PROBE_DONE]))
        [port] = found["hcas"]
        self.assertEqual([gid["index"] for gid in port["gids"]], [0, 1, 2, 3, 10, 11])
        self.assertEqual(topology.roce(port, "fabric0"), ("v2", 0))

    @unittest.skipUnless(shutil.which("ip"), "the probe runs ip")
    def test_the_probe_names_only_the_verbs_devices_the_pod_holds(self):
        # A node that runs as a container lists every HCA of its machine in sysfs, and its pod
        # holds the device node of the one the RDMA resource gave it.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for device, verbs in (("mlx5_0", "uverbs0"), ("mlx5_4", "uverbs4")):
                hca = root / "sys" / device
                (hca / "device" / "infiniband_verbs" / verbs).mkdir(parents=True)
                (hca / "device" / "net").mkdir()
                (hca / "ports" / "1").mkdir(parents=True)
                (hca / "ports" / "1" / "state").write_text("4: ACTIVE\n")
                (hca / "ports" / "1" / "link_layer").write_text("InfiniBand\n")
            (root / "dev").mkdir()
            (root / "dev" / "uverbs4").touch()
            script = topology.NODE_PROBE.replace(
                "/sys/class/infiniband", str(root / "sys")
            ).replace("/dev/infiniband", str(root / "dev"))
            ran = subprocess.run(
                ["/bin/sh", "-c", "set -eu\n" + script],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
        if ran.returncode:
            self.skipTest(f"ip could not list this host's interfaces: {ran.stderr.strip()}")
        found = topology.node_observation(ran.stdout)
        verbs = {port["device"]: port["verbs"] for port in found["hcas"]}
        self.assertEqual(verbs, {"mlx5_0": None, "mlx5_4": f"{root}/dev/uverbs4"})
        chosen, _ = topology.choose_hca(found)
        assert chosen is not None
        self.assertEqual(chosen["device"], "mlx5_4")

    def test_a_probe_that_ends_early_is_refused(self):
        with self.assertRaisesRegex(ValueError, "ended before"):
            topology.node_observation("narwhal-interfaces []\n")

    @unittest.skipUnless(shutil.which("ip"), "the probe runs ip")
    def test_the_script_runs_on_this_host(self):
        ran = subprocess.run(
            ["/bin/sh", "-c", "set -eu\n" + topology.NODE_PROBE],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if ran.returncode:
            self.skipTest(f"ip could not list this host's interfaces: {ran.stderr.strip()}")
        found = topology.node_observation(ran.stdout)
        self.assertIsInstance(found["interfaces"], list)


def gpu_node(name: str, *taints: dict, resource: str = "nvidia.com/gpu") -> dict:
    return {
        "metadata": {"name": name},
        "spec": {"taints": list(taints)},
        "status": {
            "allocatable": {resource: "2"},
            "conditions": [{"type": "Ready", "status": "True"}],
        },
    }


class NodeSelectionTests(unittest.TestCase):
    """The nodes a fleet that names none takes are those the engine pods can be scheduled on."""

    def test_a_node_whose_taint_keeps_the_engine_pods_off_is_skipped(self):
        # A discovery Job names its node. It can run on a tainted node that the scheduler
        # refuses for the engine pod, and the fleet then fails at engine-start.
        nodes = [
            gpu_node("gpu-a"),
            gpu_node("gpu-b", {"key": "dedicated", "value": "training", "effect": "NoSchedule"}),
            gpu_node(
                "cp-1", {"key": "node-role.kubernetes.io/control-plane", "effect": "NoSchedule"}
            ),
            gpu_node("gpu-d", {"key": "maintenance", "effect": "NoExecute"}),
        ]
        machines, skipped = topology.node_machines(nodes, (), "nvidia.com/gpu")
        self.assertEqual([m.name for m in machines], ["gpu-a"])
        self.assertEqual(
            skipped,
            [
                "node cp-1 carries the taint node-role.kubernetes.io/control-plane:NoSchedule, "
                "which the engine pods do not tolerate",
                "node gpu-b carries the taint dedicated=training:NoSchedule, which the engine "
                "pods do not tolerate",
                "node gpu-d carries the taint maintenance:NoExecute, which the engine pods do "
                "not tolerate",
            ],
        )

    def test_a_taint_that_only_prefers_or_names_the_gpu_resource_keeps_the_node(self):
        nodes = [
            # A soft taint: the scheduler still places a pod there.
            gpu_node("gpu-a", {"key": "spot", "effect": "PreferNoSchedule"}),
            # The taint of a GPU node pool by its resource name, whose toleration the cluster
            # adds to each pod that requests the resource.
            gpu_node(
                "gpu-b", {"key": "nvidia.com/gpu", "value": "present", "effect": "NoSchedule"}
            ),
        ]
        machines, skipped = topology.node_machines(nodes, (), "nvidia.com/gpu")
        self.assertEqual([m.name for m in machines], ["gpu-a", "gpu-b"])
        self.assertEqual(skipped, [])
        # Another resource's taint is not one the engine pods' request answers.
        other = gpu_node("gpu-c", {"key": "amd.com/gpu", "effect": "NoSchedule"})
        _, skipped = topology.node_machines([*nodes, other], (), "nvidia.com/gpu")
        self.assertEqual(len(skipped), 1)

    def test_a_taint_the_fleet_tolerates_keeps_the_node(self):
        dedicated = {"key": "dedicated", "value": "inference", "effect": "NoSchedule"}
        nodes = [
            gpu_node("gpu-a", dedicated),
            gpu_node("gpu-b", {"key": "maintenance", "effect": "NoExecute"}),
        ]
        tolerations = [{"key": "dedicated", "operator": "Equal", "value": "inference"}]
        machines, skipped = topology.node_machines(nodes, (), "nvidia.com/gpu", tolerations)
        self.assertEqual([m.name for m in machines], ["gpu-a"])
        self.assertEqual(len(skipped), 1)
        self.assertIn("node gpu-b carries the taint maintenance:NoExecute", skipped[0])

    def test_a_toleration_matches_a_taint_as_the_scheduler_does(self):
        taint = {"key": "dedicated", "value": "inference", "effect": "NoSchedule"}
        for toleration, matches in (
            ({"key": "dedicated", "operator": "Equal", "value": "inference"}, True),
            # Equal is the default operator.
            ({"key": "dedicated", "value": "inference", "effect": "NoSchedule"}, True),
            ({"key": "dedicated", "operator": "Exists"}, True),
            ({"operator": "Exists"}, True),
            ({"operator": "Exists", "effect": "NoSchedule"}, True),
            ({"key": "dedicated", "value": "training"}, False),
            ({"key": "dedicated", "operator": "Exists", "effect": "NoExecute"}, False),
            ({"key": "other", "operator": "Exists"}, False),
            ({"operator": "Exists", "effect": "NoExecute"}, False),
        ):
            with self.subTest(toleration):
                self.assertEqual(topology.tolerates(toleration, taint), matches)
                node = gpu_node("gpu-a", taint)
                found = topology.untolerated(node, (), [toleration])
                self.assertEqual(found, [] if matches else ["dedicated=inference:NoSchedule"])

    def test_every_gpu_node_tainted_names_no_node(self):
        nodes = [gpu_node("gpu-a", {"key": "dedicated", "effect": "NoSchedule"})]
        with self.assertRaisesRegex(ValueError, "no Ready, schedulable node with a GPU resource"):
            topology.node_machines(nodes, (), "nvidia.com/gpu")

    def test_several_taints_are_all_named(self):
        node = gpu_node(
            "gpu-a",
            {"key": "a", "effect": "NoSchedule"},
            {"key": "b", "value": "c", "effect": "NoExecute"},
        )
        self.assertEqual(topology.untolerated(node), ["a:NoSchedule", "b=c:NoExecute"])
        self.assertEqual(
            topology.tainted(topology.untolerated(node)),
            "carries the taints a:NoSchedule, b=c:NoExecute, which the engine pods do not tolerate",
        )


class DiscoveryFixtureTests(unittest.TestCase):
    """The derivation over the discovery fixtures of `test_discovery`."""

    def discover(self, env: dict, hcas: tuple = ()) -> tuple[dict, dict]:
        class Inspection(test_discovery.FakeInspectionSSH):
            def run(self, host, stage, operation, script, payload=None, reason=None):
                result = super().run(host, stage, operation, script, payload)
                if operation == "inspect GPUs, interfaces and HCAs":
                    return json.dumps(test_discovery.topology_observation(host.id, hcas))
                return result

        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        env = {**test_discovery.environment(root), **env}
        out = root / "discovery"
        with patch.object(discovery, "SSH", Inspection):
            derived = discovery.discover(env, out)
        record = json.loads((out / "topology.json").read_text())
        return read_environment(derived), record

    def test_two_hosts_without_hcas_take_tcp_and_every_gpu(self):
        derived, record = self.discover({})
        self.assertEqual(derived["NARWHAL_TRANSFER_TRANSPORT"], "ucx_tcp")
        self.assertEqual(derived["NARWHAL_NODE_1_GPU_IDS"], ",".join(map(str, range(8))))
        # The fleet's fabric interface wins over the derived one.
        self.assertNotIn("NARWHAL_NODE_1_FABRIC_INTERFACE", derived)
        self.assertEqual([e["machine"] for e in record["engines"]], ["node-1", "node-2"])

    def test_hosts_with_hcas_take_rdma_and_record_each_port(self):
        derived, record = self.discover({}, (hca_port(),))
        self.assertEqual(derived["NARWHAL_TRANSFER_TRANSPORT"], "ucx_rdma")
        self.assertEqual(derived["NARWHAL_NODE_2_TRANSFER_NET_DEVICES"], "mlx5_0:1")
        self.assertEqual(derived["NARWHAL_NODE_2_RDMA_GID_INDEX"], "3")
        self.assertEqual(record["engines"][1]["rdma_roce_mode"], "v2")

    def test_two_engines_on_one_host_split_its_gpus(self):
        env = {"NARWHAL_NODE_2_SSH": "test@host1.invalid"}
        derived, _ = self.discover(env)
        self.assertEqual(derived["NARWHAL_NODE_1_GPU_IDS"], "0,1,2,3")
        self.assertEqual(derived["NARWHAL_NODE_2_GPU_IDS"], "4,5,6,7")

    def test_gpus_per_engine_gives_each_engine_that_many_gpus(self):
        env = {"NARWHAL_NODE_2_SSH": "test@host1.invalid", topology.GPUS_PER_ENGINE: "2"}
        derived, _ = self.discover(env)
        self.assertEqual(derived["NARWHAL_NODE_1_GPU_IDS"], "0,1")
        self.assertEqual(derived["NARWHAL_NODE_2_GPU_IDS"], "2,3")

    def test_gpus_per_engine_beyond_a_hosts_gpus_is_refused(self):
        env = {"NARWHAL_NODE_2_SSH": "test@host1.invalid", topology.GPUS_PER_ENGINE: "5"}
        with self.assertRaisesRegex(
            ValueError,
            "has 8 GPUs, and spec.engines.nodes places 2 engines there with "
            "spec.engines.gpusPerEngine 5 each, 10 GPUs",
        ):
            self.discover(env)


# What a passed `discover` wrote to deployment.env for engine 1.
DERIVED = {
    "NARWHAL_NODE_1_RDMA_GID_INDEX": "1",
    "NARWHAL_NODE_1_RDMA_ROCE_MODE": "v2",
    "NARWHAL_NODE_1_FABRIC_INTERFACE": "fabric0",
}


class OverrideTests(unittest.TestCase):
    """A GID index or RoCE mode the fleet sets after a `discover` outranks the one it derived.

    The change reruns `fabric-edge` alone, which measures the fleet's value.
    """

    def test_the_fleets_value_outranks_the_derived_one(self):
        for fleet, index, mode in (
            ({}, 1, "v2"),
            ({"NARWHAL_NODE_1_RDMA_GID_INDEX": "3"}, 3, "v2"),
            # The fleet-wide value, which the derived per-engine name would shadow.
            ({"NARWHAL_RDMA_GID_INDEX": "3", "NARWHAL_RDMA_ROCE_MODE": "v1"}, 3, "v1"),
        ):
            with self.subTest(fleet=fleet):
                env = topology.overlay(fleet, DERIVED)
                rdma = fabric.rdma_input(env, "engine-1", "mlx5_0:1")
                self.assertEqual((rdma.gid_index, rdma.mode), (index, mode))
                self.assertEqual(env["NARWHAL_NODE_1_FABRIC_INTERFACE"], "fabric0")
        # Every other derived value stays over the fleet's, as discover wrote it.
        env = topology.overlay({"NARWHAL_NODE_1_FABRIC_INTERFACE": "eth9"}, DERIVED)
        self.assertEqual(env["NARWHAL_NODE_1_FABRIC_INTERFACE"], "fabric0")

    def test_an_ssh_rerun_of_fabric_edge_reads_the_fleets_value(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        (root / "config").mkdir()
        write_environment(root / "config" / "deployment.env", DERIVED)
        fleet = {"NARWHAL_NODE_1_RDMA_GID_INDEX": "3", "NARWHAL_RDMA_ROCE_MODE": "v1"}
        env = deploy.Deployment(root / "run", fleet).stage_env(root)
        rdma = fabric.rdma_input(env, "engine-1", "mlx5_0:1")
        self.assertEqual((rdma.gid_index, rdma.mode), (3, "v1"))

    def test_a_kubernetes_rerun_of_fabric_edge_reads_the_fleets_value(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        (root / "config").mkdir()
        for name in ("deployment.env", kubernetes_target.TOPOLOGY_ENV):
            write_environment(root / "config" / name, DERIVED)
        fleet = {"NARWHAL_RDMA_GID_INDEX": "3"}
        deployment = kubernetes_target.KubernetesDeployment(root / "run", fleet)
        with patch.object(deployment, "recorded", return_value=root):
            for env in (deployment.stage_env(), deployment.topology_env()):
                rdma = fabric.rdma_input(env, "engine-1", "mlx5_0:1")
                self.assertEqual(rdma.gid_index, 3)


if __name__ == "__main__":
    unittest.main()
