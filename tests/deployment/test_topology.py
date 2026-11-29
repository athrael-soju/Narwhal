"""The topology `discover` derives: one layout rule for any number of hosts or nodes, the
override precedence of the fleet's own values, the node probe's parsing, and the derivation
over the discovery fixtures."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from narwhal.deployment import discovery, topology
from narwhal.deployment.role_env import read_environment
from narwhal.deployment.topology import Machine, layout, per_machine, placement
from tests.deployment import test_discovery


def machine(name: str, gpus: int, *, hca: bool = False) -> Machine:
    found = Machine(name, f"node {name}", [str(i) for i in range(gpus)])
    if hca:
        found.hca = {"device": "mlx5_0", "port": 1, "verbs": "/dev/infiniband/uverbs0"}
    return found


def hca_port(interface: str = "fabric0", link: str = "Ethernet") -> dict:
    return {
        "device": "mlx5_0",
        "port": 1,
        "state": "4: ACTIVE",
        "link_layer": link,
        "verbs": "/dev/infiniband/uverbs0",
        "netdevs": [interface],
        "gids": [
            {"index": 1, "type": "IB/RoCE v1", "ndev": interface},
            {"index": 3, "type": "RoCE v2", "ndev": interface},
        ],
    }


def network(address: str, hcas: list[dict] | None = None) -> dict:
    return {
        "interfaces": [
            {"ifname": "eth0", "addr_info": [{"local": "192.0.2.10", "scope": "global"}]},
            {"ifname": "fabric0", "addr_info": [{"local": address, "scope": "global"}]},
        ],
        "routes": [{"dst": "default", "dev": "eth0"}],
        "hcas": hcas or [],
    }


class LayoutTests(unittest.TestCase):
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
        self.assertEqual(
            first["gids"],
            [
                {"index": 3, "type": "RoCE v2", "ndev": "fabric0"},
                {"index": 0, "type": "IB/RoCE v1", "ndev": ""},
            ],
        )
        self.assertEqual((second["verbs"], second["netdevs"], second["state"]), (None, [], ""))
        self.assertEqual(topology.choose_hca(found)[0]["device"], "mlx5_0")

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


if __name__ == "__main__":
    unittest.main()
