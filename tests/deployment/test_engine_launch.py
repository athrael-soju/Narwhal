import copy
import unittest

from narwhal.backends.sglang.plan import INTRA_HOST_ENV
from narwhal.deployment.provision.engine_launch import (
    expose_colocated_gpus,
    select_intra_host_transport,
    selected_launch,
)
from tests.deployment.fixtures import cuda_engine, launch_document, runtime


class EngineLaunchTests(unittest.TestCase):
    def test_selected_record_resolves_transport(self):
        record = selected_launch(
            launch_document(), "engine-1", {"NARWHAL_FABRIC_INTERFACE": "fabric0"}
        )
        self.assertEqual(
            record["environment"], {"ROCR_VISIBLE_DEVICES": "0,1", "UCX_NET_DEVICES": "fabric0"}
        )
        self.assertEqual(record["tensor_parallel_size"], 2)
        self.assertEqual(record["transfer"]["devices"], [])
        self.assertEqual(record["transfer"]["gpu_tls"], "rocm")

    def test_gpu_transport_matches_runtime(self):
        document = launch_document()
        document["engines"]["engine-1"]["transfer"]["gpu_tls"] = "cuda_copy"
        with self.assertRaisesRegex(ValueError, "gpu_tls is incompatible"):
            selected_launch(document, "engine-1", {"NARWHAL_FABRIC_INTERFACE": "fabric0"})

    def test_allocation_rejects_duplicate_devices_and_tp_overallocation(self):
        for changes in (
            {"gpu_ids": ["0", "0"]},
            {"tensor_parallel_size": 3},
            {"accelerator": "<accelerator-model>"},
        ):
            document = launch_document()
            document["engines"]["engine-1"].update(changes)
            with self.assertRaises(ValueError):
                selected_launch(document, "engine-1", {"NARWHAL_FABRIC_INTERFACE": "fabric0"})

    def test_rdma_requires_its_character_device_mappings(self):
        document = launch_document()
        transfer = document["engines"]["engine-1"]["transfer"]
        transfer.update(transport="ucx_rdma", net_devices="mlx5_0:1")
        with self.assertRaisesRegex(ValueError, "RDMA device mappings"):
            selected_launch(document, "engine-1", {})
        transfer["devices"] = ["/dev/infiniband/rdma_cm", "/dev/infiniband/uverbs0"]
        self.assertEqual(
            selected_launch(document, "engine-1", {})["transfer"],
            {**transfer, "gpu_tls": "rocm_copy"},
        )

    def test_management_variable_cannot_be_resolved_into_launch_record(self):
        document = launch_document()
        document["engines"]["engine-1"]["transfer"]["net_devices"] = (
            "${NARWHAL_NODE_1_SSH_PASSWORD}"
        )
        with self.assertRaisesRegex(ValueError, "FABRIC_INTERFACE"):
            selected_launch(
                document, "engine-1", {"NARWHAL_NODE_1_SSH_PASSWORD": "synthetic-secret"}
            )

    def test_each_engine_gets_an_independent_record(self):
        document = launch_document()
        document["engines"]["engine-2"] = copy.deepcopy(document["engines"]["engine-1"])
        one = selected_launch(document, "engine-1", {"NARWHAL_FABRIC_INTERFACE": "fabric0"})
        two = selected_launch(document, "engine-2", {"NARWHAL_FABRIC_INTERFACE": "fabric1"})
        self.assertEqual(one["transfer"]["net_devices"], "fabric0")
        self.assertEqual(two["transfer"]["net_devices"], "fabric1")
        self.assertEqual(
            document["engines"]["engine-1"]["transfer"]["net_devices"],
            "${NARWHAL_FABRIC_INTERFACE}",
        )

    def cuda_engines(self, count, **changes):
        document = launch_document()
        base = cuda_engine(document["engines"]["engine-1"])
        base.update(changes)
        env = {"NARWHAL_FABRIC_INTERFACE": "fabric0"}
        launches = {}
        for n in range(1, count + 1):
            entry = copy.deepcopy(base)
            entry["gpu_ids"] = [str(n - 1)]
            document["engines"][f"engine-{n}"] = entry
            launches[f"engine-{n}"] = selected_launch(document, f"engine-{n}", env)
        return launches

    def sglang_engines(self, count):
        launches = self.cuda_engines(count)
        gpus = [str(n) for n in range(count)]
        for record in launches.values():
            record.setdefault("runtime", {})["backend"] = "sglang"
            record["nvlink_peers"] = [gpu for gpu in gpus if gpu not in record["gpu_ids"]]
        return launches

    def test_sglang_engines_on_one_nvlink_host_move_kv_over_nvlink(self):
        launches = self.sglang_engines(2)
        select_intra_host_transport(launches, [["router", "engine-1", "engine-2"]])
        for record in launches.values():
            self.assertLessEqual(INTRA_HOST_ENV.items(), record["environment"].items())

    def test_sglang_engines_keep_their_default_transport_unless_all_share_nvlink(self):
        def shared(launches):
            launches["engine-2"]["shared_device"] = {"group": "node-1:GPU-test"}

        cases = {
            "two hosts": ([["engine-1"], ["engine-2"]], None),
            "cuda_copy": (None, lambda ls: ls["engine-2"]["transfer"].update(gpu_tls="cuda_copy")),
            "shared device": (None, shared),
            "no NVLink matrix": (None, lambda ls: ls["engine-1"].pop("nvlink_peers")),
            "a peer off NVLink": (None, lambda ls: ls["engine-3"]["nvlink_peers"].remove("0")),
        }
        for name, (hosts, change) in cases.items():
            with self.subTest(name):
                launches = self.sglang_engines(3)
                if change:
                    change(launches)
                select_intra_host_transport(launches, hosts or [list(launches)])
                for record in launches.values():
                    self.assertNotIn("MOONCAKE_PROTOCOL", record["environment"])

    def test_one_engine_that_sets_a_mooncake_variable_keeps_every_engine_on_the_default(self):
        launches = self.sglang_engines(2)
        launches["engine-1"]["runtime"]["environment"] = {"MC_INTRANODE_NVLINK": "0"}
        select_intra_host_transport(launches, [["engine-1", "engine-2"]])
        for record in launches.values():
            self.assertNotIn("MOONCAKE_PROTOCOL", record["environment"])

    def test_other_backends_add_nothing_on_one_nvlink_host(self):
        launches = self.sglang_engines(2)
        for record in launches.values():
            record["runtime"]["backend"] = "vllm"
        before = {role: dict(record["environment"]) for role, record in launches.items()}
        select_intra_host_transport(launches, [["engine-1", "engine-2"]])
        self.assertEqual({role: r["environment"] for role, r in launches.items()}, before)

    def test_colocated_cuda_engines_see_peer_gpus_after_their_own(self):
        launches = self.cuda_engines(3)
        expose_colocated_gpus(launches, [["engine-1", "engine-2", "engine-3"]])
        visible = {role: r["environment"]["CUDA_VISIBLE_DEVICES"] for role, r in launches.items()}
        self.assertEqual(visible, {"engine-1": "0,1,2", "engine-2": "1,0,2", "engine-3": "2,0,1"})

    def test_shared_device_engine_keeps_its_gpu_out_of_peer_lists(self):
        document = launch_document()
        base = document["engines"]["engine-1"]
        for n in range(1, 4):
            document["engines"][f"engine-{n}"] = cuda_engine(copy.deepcopy(base), gpu=str(n - 1))
        shared = document["engines"]["engine-2"]
        shared["runtime"] = runtime()
        shared["runtime"]["extra_args"] += ["--gpu-memory-utilization", "0.4"]
        shared["shared_device"] = {
            "group": "node-1:GPU-test",
            "gpu_uuid": "GPU-test",
            "device_allowance": 0.5,
            "gpu_memory_utilization": 0.4,
        }
        env = {"NARWHAL_FABRIC_INTERFACE": "fabric0"}
        launches = {role: selected_launch(document, role, env) for role in document["engines"]}
        expose_colocated_gpus(launches, [["engine-1", "engine-2", "engine-3"]])
        visible = {role: r["environment"]["CUDA_VISIBLE_DEVICES"] for role, r in launches.items()}
        self.assertEqual(visible, {"engine-1": "0,2", "engine-2": "1", "engine-3": "2,0"})

    def test_colocated_engines_without_cuda_ipc_keep_their_own_gpus(self):
        launches = self.cuda_engines(2)
        for launch in launches.values():
            launch["transfer"]["gpu_tls"] = "cuda_copy"
        expose_colocated_gpus(launches, [["engine-1", "engine-2"]])
        self.assertEqual(launches["engine-1"]["environment"]["CUDA_VISIBLE_DEVICES"], "0")
        self.assertEqual(launches["engine-2"]["environment"]["CUDA_VISIBLE_DEVICES"], "1")

    def test_engines_on_separate_hosts_keep_their_own_gpus(self):
        launches = self.cuda_engines(2)
        expose_colocated_gpus(launches, [["engine-1"], ["engine-2"]])
        self.assertEqual(launches["engine-1"]["environment"]["CUDA_VISIBLE_DEVICES"], "0")
        self.assertEqual(launches["engine-2"]["environment"]["CUDA_VISIBLE_DEVICES"], "1")

    def test_rocm_engines_keep_their_own_gpus(self):
        document = launch_document()
        document["engines"]["engine-2"] = copy.deepcopy(document["engines"]["engine-1"])
        document["engines"]["engine-2"]["gpu_ids"] = ["2", "3"]
        env = {"NARWHAL_FABRIC_INTERFACE": "fabric0"}
        launches = {role: selected_launch(document, role, env) for role in ("engine-1", "engine-2")}
        expose_colocated_gpus(launches, [["engine-1", "engine-2"]])
        self.assertEqual(launches["engine-1"]["environment"]["ROCR_VISIBLE_DEVICES"], "0,1")
        self.assertNotIn("CUDA_VISIBLE_DEVICES", launches["engine-1"]["environment"])
