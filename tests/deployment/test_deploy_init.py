"""`narwhal deploy init`: the derivation from discovery and the model's configuration, the
NarwhalFleet and the secrets it writes, and `plan` on the result for each getting-started
layout, on SSH hosts and on Kubernetes."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import re
import stat
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml

from narwhal.deployment import deploy, deploy_init, kubernetes_cli, placeholders
from narwhal.deployment.deploy import InputError
from narwhal.deployment.deploy_init import Machine, Model, layout
from narwhal.deployment.hosts import Host
from narwhal.dev import cli
from narwhal.serving.control_token import token_problem
from tests.deployment import fleet_files, test_deploy
from tests.deployment.kubernetes_cluster import (
    FABRIC_IMAGE,
    GPU,
    HAPROXY_IMAGE,
    IMAGE,
    NAMESPACE,
    NODES,
    RDMA,
    TREE,
)
from tests.deployment.test_kubernetes_cli import WorkstationTest

PLACEHOLDER = placeholders.PLACEHOLDER


def node(name: str, gpus: int, *, rdma: int = 0, ready: bool = True) -> dict[str, Any]:
    allocatable = {"cpu": "64", GPU: str(gpus), **({RDMA: str(rdma)} if rdma else {})}
    status = {"type": "Ready", "status": "True" if ready else "Unknown"}
    return {
        "metadata": {"name": name},
        "status": {"allocatable": allocatable, "conditions": [status]},
    }


def model_dir(root: Path, context: int = 32768, name: str = "served-model") -> Path:
    """A small dense model's configuration, 48 KiB of KV per token over every layer."""
    directory = root / name
    directory.mkdir()
    config = {
        "hidden_size": 2048,
        "num_hidden_layers": 24,
        "num_attention_heads": 16,
        "num_key_value_heads": 4,
        "intermediate_size": 5632,
        "vocab_size": 32000,
        "max_position_embeddings": context,
        "torch_dtype": "bfloat16",
    }
    (directory / "config.json").write_text(json.dumps(config))
    return directory


def machine(name: str, gpus: int) -> Machine:
    return Machine(name, f"node {name}", [str(i) for i in range(gpus)], gpu_resource=GPU)


class LayoutTests(unittest.TestCase):
    def test_one_machine_runs_two_engines_each_with_half_its_gpus(self):
        engines, why = layout([machine("a", 4)], node_loss=True)
        self.assertEqual(
            [(e.machine, e.slot, e.gpu_ids) for e in engines],
            [(0, 0, ("0", "1")), (0, 1, ("2", "3"))],
        )
        self.assertIn("two engines on node a", why)

    def test_one_machine_with_one_gpu_is_refused(self):
        with self.assertRaisesRegex(ValueError, "node a has 1 GPU"):
            layout([machine("a", 1)], node_loss=True)

    def test_two_nodes_with_two_gpus_each_take_the_node_loss_layout(self):
        engines, why = layout([machine("a", 2), machine("b", 2)], node_loss=True)
        # Engines alternate between the nodes, so engine-1 and engine-2 sit apart.
        self.assertEqual(
            [(e.n, e.machine, e.slot) for e in engines],
            [(1, 0, 0), (2, 1, 0), (3, 0, 1), (4, 1, 1)],
        )
        self.assertIn("through the loss of either node", why)

    def test_two_hosts_run_one_engine_each_with_every_gpu(self):
        engines, _ = layout([machine("a", 2), machine("b", 2)], node_loss=False)
        # Each engine names its GPUs, so plan's estimate prices its prefill on all of them.
        self.assertEqual([e.gpu_ids for e in engines], [("0", "1"), ("0", "1")])

    def test_three_nodes_run_one_engine_each_and_survive_a_node_loss(self):
        engines, why = layout([machine(n, 1) for n in "abc"], node_loss=True)
        self.assertEqual(len(engines), 3)
        self.assertIn("loss of any one node", why)

    def test_nodes_with_different_gpu_counts_give_each_engine_the_same_share(self):
        engines, _ = layout([machine("a", 4), machine("b", 2), machine("c", 2)], node_loss=True)
        self.assertEqual([e.gpu_ids for e in engines], [("0", "1"), ("0", "1"), ("0", "1")])


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())

    def test_context_and_calibration_come_from_the_model_and_the_transport(self):
        model = Model.read(str(model_dir(self.root)))
        context, source = deploy_init.context_length(model.config, model.source, "ucx_rdma")
        self.assertEqual(context, 16384)
        self.assertIn("max_position_embeddings 32768", source)
        self.assertEqual(deploy_init.calibration_lengths(context), [256, 8192, 16382])
        context, source = deploy_init.context_length(model.config, model.source, "ucx_tcp")
        self.assertEqual(context, 8192)
        self.assertIn("over ucx_tcp", source)
        self.assertEqual(deploy_init.calibration_lengths(context), [256, 4096, 8190])
        self.assertEqual(deploy_init.calibration_lengths(context, 6), [256, 4096, 8184])

    def test_a_short_model_context_is_kept(self):
        model = Model.read(str(model_dir(self.root, context=4096) / "config.json"))
        self.assertEqual(model.name, "served-model")
        context, _ = deploy_init.context_length(model.config, model.source, "ucx_tcp")
        self.assertEqual(context, 4096)
        self.assertEqual(deploy_init.fitting(deploy_init.PREFILL_LENS, context), [1024, 1300, 2300])

    def test_without_a_model_the_launch_cap_is_the_context(self):
        context, source = deploy_init.context_length(None, "", "ucx_rdma")
        self.assertEqual(context, 16384)
        self.assertIn("give --model", source)


def observation(hcas: list[dict] | None = None, interface: str = "fabric0") -> dict:
    return {
        "hostname": "synthetic",
        "runtime": "cuda",
        "gpus": [{"id": str(i), "name": "test GPU", "device": f"/dev/nvidia{i}"} for i in range(2)],
        "gpu_error": None,
        "interfaces": [
            {"ifname": "eth0", "addr_info": [{"local": "192.0.2.10", "scope": "global"}]},
            {"ifname": interface, "addr_info": [{"local": "10.0.0.1", "scope": "global"}]},
        ],
        "routes": [{"dst": "default", "dev": "eth0"}],
        "hcas": hcas or [],
        "model": None,
    }


def hca(device: str, *, link: str = "InfiniBand", state: str = "4: ACTIVE", verbs: bool = True):
    return {
        "device": device,
        "port": 1,
        "state": state,
        "link_layer": link,
        "verbs": f"/dev/infiniband/uverbs{device[-1]}" if verbs else None,
        "netdevs": ["fabric0"],
        "gids": [{"index": 3, "type": "RoCE v2", "ndev": "fabric0"}],
    }


class SshDerivationTests(unittest.TestCase):
    """The SSH target's derivation; its fleet file follows the fleet spec's ssh section."""

    def derive(
        self, observations: dict[str, dict], transport: str | None = None
    ) -> deploy_init.Derivation:
        def inspect(env: dict, hosts: list[Host], model: str | None, logs: Path) -> dict:
            return {host.id: observations[env[host.ssh_env]] for host in hosts}

        known = Path(tempfile.mkdtemp()) / "known_hosts"
        known.write_text("h1 ssh-ed25519 AAAA\n")
        with patch.object(deploy_init, "inspect_hosts", inspect):
            return deploy_init.derive_ssh(
                list(observations),
                None,
                Path("logs"),
                known_hosts=str(known),
                transport=transport,
            )

    def test_two_hosts_send_kv_over_the_active_hca_with_its_interface(self):
        derived = self.derive(
            {
                "deploy@h1": observation([hca("mlx5_0", verbs=False), hca("mlx5_1")]),
                "deploy@h2": observation([hca("mlx5_1")]),
            }
        )
        self.assertEqual(derived.transport, "ucx_rdma")
        first = derived.machines[0]
        self.assertEqual(first.hca["device"], "mlx5_1")
        self.assertEqual((first.interface, first.address), ("fabric0", "10.0.0.1"))
        self.assertEqual(deploy_init.roce(first.hca, first.interface), ("infiniband", 0))
        ethernet = hca("mlx5_2", link="Ethernet")
        self.assertEqual(deploy_init.roce(ethernet, "fabric0"), ("v2", 3))
        self.assertIsNone(deploy_init.roce(ethernet, "other0"))

    def test_one_host_sends_kv_over_tcp_through_its_default_route(self):
        derived = self.derive({"deploy@h1": observation()})
        self.assertEqual(derived.transport, "ucx_tcp")
        self.assertEqual(derived.machines[0].interface, "eth0")
        self.assertEqual([e.gpu_ids for e in derived.engines], [("0",), ("1",)])

    def test_a_dual_stack_interface_gives_the_address_of_the_default_routes_family(self):
        v6 = [
            {"family": "inet6", "local": "2001:db8::10", "scope": "global"},
            {"family": "inet6", "local": "fe80::1", "scope": "link"},
        ]
        found = observation([hca("mlx5_0")])
        for interface in found["interfaces"]:
            interface["addr_info"] = interface["addr_info"] + v6
        found["routes"] = [{"dst": "default", "gateway": "192.0.2.1", "dev": "eth0"}]
        tcp = self.derive({"deploy@h1": found}, transport="ucx_tcp").machines[0]
        self.assertEqual((tcp.interface, tcp.address), ("eth0", "192.0.2.10"))
        self.assertEqual(tcp.route_address, "192.0.2.10")
        rdma = self.derive({"deploy@h1": found}, transport="ucx_rdma").machines[0]
        self.assertEqual((rdma.interface, rdma.address), ("fabric0", "10.0.0.1"))
        # The route's source address wins, and an IPv6 default route takes the IPv6 address.
        sourced = [{"dst": "default", "gateway": "192.0.2.1", "dev": "eth0"}]
        sourced[0]["prefsrc"] = "192.0.2.10"
        found["interfaces"][0]["addr_info"].append({"local": "192.0.2.11", "scope": "global"})
        for routes, address in (
            (sourced, "192.0.2.10"),
            ([{"dst": "default", "gateway": "fe80::ff", "dev": "eth0"}], "2001:db8::10"),
        ):
            with self.subTest(routes=routes):
                machine = self.derive({"deploy@h1": {**found, "routes": routes}}).machines[0]
                self.assertEqual((machine.interface, machine.route_address), ("eth0", address))

    def test_two_hosts_without_an_hca_send_kv_over_tcp(self):
        derived = self.derive(
            {"deploy@h1": observation([hca("mlx5_0")]), "deploy@h2": observation()}
        )
        self.assertEqual(derived.transport, "ucx_tcp")
        self.assertEqual(derived.context, 8192)
        self.assertTrue(any("node-2 has no ACTIVE HCA port" in note for note in derived.notes))

    def test_transport_replaces_the_layouts_own(self):
        both = {
            "deploy@h1": observation([hca("mlx5_0")]),
            "deploy@h2": observation([hca("mlx5_0")]),
        }
        derived = self.derive(both, transport="ucx_tcp")
        self.assertEqual((derived.transport, derived.context), ("ucx_tcp", 8192))
        self.assertEqual(derived.transport_source, "--transport")
        self.assertEqual([m.hca for m in derived.machines], [None, None])
        one = self.derive({"deploy@h1": observation([hca("mlx5_0")])}, transport="ucx_rdma")
        self.assertEqual(one.transport, "ucx_rdma")
        with self.assertRaisesRegex(ValueError, "--transport ucx_rdma: node-2 has no ACTIVE HCA"):
            self.derive(
                {"deploy@h1": observation([hca("mlx5_0")]), "deploy@h2": observation()},
                transport="ucx_rdma",
            )

    def test_a_host_without_gpus_is_named(self):
        missing = {**observation(), "gpus": [], "gpu_error": "Inspection failed: nvidia-smi"}
        with self.assertRaisesRegex(ValueError, "node-1: GPU inspection found no GPU"):
            self.derive({"deploy@h1": missing})


def fill(document: Any, values: dict[str, Any], path: str = "") -> Any:
    """`document` with each placeholder replaced by `values[path]`, or by the value of its
    launch entry's name."""
    if isinstance(document, dict):
        if set(document) == {"name", "value"} and document["value"] == PLACEHOLDER:
            return {**document, "value": values[document["name"]]}
        return {k: fill(v, values, f"{path}.{k}" if path else k) for k, v in document.items()}
    if isinstance(document, list):
        return [fill(v, values, f"{path}[{i}]") for i, v in enumerate(document)]
    if document == PLACEHOLDER:
        return values[re.sub(r"\[\d+\]", "[]", path)]
    return document


# What an operator sets in each layout's fleet for the stub cluster.
SETTINGS = {
    "spec.images.haproxy": HAPROXY_IMAGE,
    "spec.images.fabric": FABRIC_IMAGE,
    "spec.engines.image": IMAGE,
    "spec.engines.model.treeSha256": TREE,
    "spec.engines.modelVolume.persistentVolumeClaim.claimName": "model",
    "spec.engines.nodes[].fabricInterface": "fabric0",
    "spec.engines.nodes[].rdma.gidIndex": 0,
    "spec.engines.nodes[].rdma.roceMode": "infiniband",
    "spec.slo.ttftS": "4",
    "spec.slo.tpotS": "0.1",
    "spec.engines.model.fetch.revision": "a" * 40,
    "NARWHAL_TRANSFER_NET_DEVICES": "mlx5_0:1",
    "NARWHAL_TRANSFER_DEVICES": '["/dev/infiniband/uverbs0"]',
}


class InitRig(WorkstationTest):
    """init against faked Node objects, then plan against the stub API server."""

    def setUp(self):
        super().setUp()
        self.work = self.root / "workstation"
        self.work.mkdir(exist_ok=True)
        cwd = os.getcwd()
        os.chdir(self.work)
        self.addCleanup(os.chdir, cwd)
        self.model = model_dir(self.work)
        self.nodes: list[dict] = []
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(
            patch.object(deploy_init, "cluster_nodes", lambda env, logs: self.nodes)
        )

    def init(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        argv = ["deploy", "init", "--target", "kubernetes", "--model", str(self.model), *args]
        argv += ["--namespace", NAMESPACE]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def plan_file(self, path: Path) -> tuple[int, dict, str]:
        return self.deploy("plan", "--fleet", str(path))

    def layout(self, nodes: list[dict], *args: str) -> tuple[Path, dict, str]:
        self.nodes = nodes
        out = self.work / "fleet.yaml"
        code, stdout, err = self.init("--out", str(out), *args)
        self.assertEqual(code, 0, err)
        return out, yaml.safe_load(out.read_text()), stdout

    def filled(self, document: dict) -> Path:
        path = self.work / "filled.yaml"
        path.write_text(yaml.safe_dump(fill(document, SETTINGS)))
        return path


class InitTests(InitRig):
    def test_one_node_init_then_plan_passes(self):
        _, document, stdout = self.layout([node(NODES["engine-1"], 2), node("cpu-only", 0)])
        spec = document["spec"]
        self.assertEqual([n["node"] for n in spec["engines"]["nodes"]], [NODES["engine-1"]] * 2)
        self.assertEqual(spec["engines"]["nodes"][1]["ports"]["engine"], 8002)
        self.assertNotIn("rdma", spec["engines"]["resources"])
        launch = {entry["name"]: entry["value"] for entry in spec["engines"]["launch"]}
        self.assertEqual(launch["NARWHAL_TRANSFER_TRANSPORT"], "ucx_tcp")
        self.assertEqual(launch["NARWHAL_CONTEXT_LENGTH"], "8192")
        self.assertEqual(
            (launch["NARWHAL_NODE_1_GPU_IDS"], launch["NARWHAL_NODE_2_GPU_IDS"]), ("0", "1")
        )
        self.assertEqual(spec["calibration"]["inputTokens"], [256, 4096, 8190])
        self.assertEqual(spec["profiling"]["prefillLens"], [1024, 1300, 2300, 4096, 4300])
        self.assertIn("Skipped node cpu-only offers no GPU resource", stdout)
        self.assertIn("a node loss can stop serving", stdout.lower())
        code, result, err = self.plan_file(self.filled(document))
        self.assertEqual(code, 0, (result, err))
        self.assertIsNone(self.live())

    def test_two_node_init_then_plan_passes(self):
        nodes = [node(NODES["engine-1"], 1, rdma=4), node(NODES["engine-2"], 1, rdma=4)]
        _, document, _ = self.layout(nodes)
        spec = document["spec"]
        self.assertEqual(spec["engines"]["resources"], {"gpu": GPU, "rdma": RDMA})
        self.assertEqual([n["node"] for n in spec["engines"]["nodes"]], list(NODES.values()))
        launch = {entry["name"]: entry["value"] for entry in spec["engines"]["launch"]}
        self.assertEqual(launch["NARWHAL_TRANSFER_TRANSPORT"], "ucx_rdma")
        self.assertEqual(launch["NARWHAL_TRANSFER_NET_DEVICES"], PLACEHOLDER)
        self.assertEqual(spec["calibration"]["inputTokens"], [256, 8192, 16382])
        code, result, err = self.plan_file(self.filled(document))
        self.assertEqual(code, 0, (result, err))

    def test_two_nodes_with_two_gpus_each_take_the_node_loss_layout_and_plan_passes(self):
        nodes = [node(NODES["engine-1"], 2, rdma=4), node(NODES["engine-2"], 2, rdma=4)]
        _, document, stdout = self.layout(nodes)
        self.assertEqual(len(document["spec"]["engines"]["nodes"]), 4)
        self.assertNotIn("node loss can stop", stdout)
        code, result, err = self.plan_file(self.filled(document))
        self.assertEqual(code, 0, (result, err))
        self.assertFalse([note for note in result["data"]["notes"] if "node loss" in note])

    def test_two_nodes_over_tcp_name_no_rdma_field_and_plan_passes(self):
        nodes = [node(NODES["engine-1"], 2, rdma=4), node(NODES["engine-2"], 2, rdma=4)]
        out, document, stdout = self.layout(nodes, "--transport", "ucx_tcp")
        spec = document["spec"]
        self.assertEqual(len(spec["engines"]["nodes"]), 4)
        self.assertEqual(spec["engines"]["resources"], {"gpu": GPU})
        self.assertFalse([n for n in spec["engines"]["nodes"] if "rdma" in n])
        launch = {entry["name"]: entry["value"] for entry in spec["engines"]["launch"]}
        self.assertEqual(launch["NARWHAL_TRANSFER_TRANSPORT"], "ucx_tcp")
        self.assertNotIn("NARWHAL_TRANSFER_NET_DEVICES", launch)
        self.assertNotIn("NARWHAL_TRANSFER_DEVICES", launch)
        self.assertEqual(launch["NARWHAL_CONTEXT_LENGTH"], "8192")
        self.assertEqual(spec["calibration"]["inputTokens"], [256, 4096, 8190])
        self.assertIn('NARWHAL_TRANSFER_TRANSPORT: "ucx_tcp", from --transport', stdout)
        self.assertNotIn("rdma", out.read_text().replace("ucx_rdma", ""))
        code, result, err = self.plan_file(self.filled(document))
        self.assertEqual(code, 0, (result, err))

    def test_plan_refuses_each_placeholder_by_its_field(self):
        out, document, _ = self.layout([node(NODES["engine-1"], 2)])
        unset = fill(document, SETTINGS)
        unset["spec"]["slo"]["ttftS"] = PLACEHOLDER
        path = self.work / "unset.yaml"
        path.write_text(yaml.safe_dump(unset))
        code, result, _ = self.plan_file(path)
        self.assertEqual((code, result["status"]), (2, "invalid_input"))
        [error] = result["errors"]
        self.assertIn("spec.slo.ttftS still holds CHANGE-ME", error["message"])
        code, result, _ = self.plan_file(out)
        messages = [error["message"] for error in result["errors"]]
        self.assertTrue(any("spec.images.haproxy" in m for m in messages), messages)
        self.assertTrue(any("spec.engines.nodes[1].fabricInterface" in m for m in messages))

    def test_init_writes_private_files_never_overwrites_and_prints_no_secret(self):
        out, _, stdout = self.layout([node(NODES["engine-1"], 2)], "--engine-key")
        secrets = self.work / "fleet-secrets.yaml"
        for path in (out, secrets):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        manifests = list(yaml.safe_load_all(secrets.read_text()))
        self.assertEqual(
            {m["metadata"]["name"] for m in manifests}, {"router-token-v1", "engine-key-v1"}
        )
        values = [base64.b64decode(next(iter(m["data"].values()))).decode() for m in manifests]
        for value in values:
            self.assertIsNone(token_problem(value))
            self.assertNotIn(value, stdout)
            self.assertNotIn(value, out.read_text())
        spec = yaml.safe_load(out.read_text())["spec"]
        self.assertEqual(spec["engines"]["apiKeySecret"], {"name": "engine-key-v1", "key": "key"})
        self.assertIn("spec.engines.resources.gpu", stdout)
        self.assertIn("from discovery", stdout)
        before = (out.read_bytes(), secrets.read_bytes())
        code, _, err = self.init("--out", str(out))
        self.assertEqual(code, 2)
        self.assertIn("never overwrites", err)
        out.unlink()
        code, _, err = self.init("--out", str(out))
        self.assertEqual(code, 2)
        self.assertFalse(out.exists())
        self.assertEqual(secrets.read_bytes(), before[1])

    def test_without_engine_key_the_fleet_names_no_key(self):
        _, document, stdout = self.layout([node(NODES["engine-1"], 2)])
        self.assertNotIn("apiKeySecret", document["spec"]["engines"])
        self.assertIn("--engine-key", stdout)

    def test_hosts_choose_the_nodes_and_a_node_not_ready_is_named(self):
        self.nodes = [node("gpu-a", 2), node("gpu-b", 2, ready=False)]
        code, _, err = self.init("--out", str(self.work / "x.yaml"), "--hosts", "gpu-b")
        self.assertEqual(code, 2)
        self.assertIn("node gpu-b is Ready Unknown", err)
        self.assertFalse((self.work / "x.yaml").exists())

    def test_an_sglang_fleet_names_its_backend_and_calibrates_below_its_live_context(self):
        self.nodes = [node(NODES["engine-1"], 2)]
        out = self.work / "sglang.yaml"
        code, _, err = self.init("--out", str(out), "--backend", "sglang")
        self.assertEqual(code, 0, err)
        spec = yaml.safe_load(out.read_text())["spec"]
        launch = {entry["name"]: entry["value"] for entry in spec["engines"]["launch"]}
        self.assertEqual(launch["NARWHAL_ENGINE_BACKEND"], "sglang")
        self.assertEqual(spec["calibration"]["inputTokens"], [256, 4096, 8184])

    def test_a_hub_model_is_fetched_at_a_revision_the_operator_pins(self):
        _, document, stdout = self.layout(
            [node(NODES["engine-1"], 2)], "--model", "hf://example-org/served-model"
        )
        model = document["spec"]["engines"]["model"]
        self.assertEqual(model["name"], "served-model")
        self.assertEqual(
            model["fetch"], {"source": "hf://example-org/served-model", "revision": PLACEHOLDER}
        )
        self.assertIn("tokenSecret", stdout)
        code, result, err = self.plan_file(self.filled(document))
        self.assertEqual(code, 0, (result, err))
        unpinned = fill(document, {**SETTINGS, "spec.engines.model.fetch.revision": PLACEHOLDER})
        path = self.work / "unpinned.yaml"
        path.write_text(yaml.safe_dump(unpinned))
        code, result, _ = self.plan_file(path)
        self.assertEqual(code, 2)
        self.assertIn("spec.engines.model.fetch.revision", result["errors"][0]["message"])

    def test_an_object_store_model_names_only_its_source(self):
        _, document, _ = self.layout(
            [node(NODES["engine-1"], 2)], "--model", "s3://models-bucket/team/served-model/"
        )
        model = document["spec"]["engines"]["model"]
        self.assertEqual(model["fetch"], {"source": "s3://models-bucket/team/served-model/"})
        self.assertEqual(model["name"], "served-model")
        code, result, err = self.plan_file(self.filled(document))
        self.assertEqual(code, 0, (result, err))

    def test_a_source_the_model_stage_cannot_fetch_is_refused(self):
        self.nodes = [node(NODES["engine-1"], 2)]
        code, _, err = self.init("--out", str(self.work / "bad.yaml"), "--model", "hf://-bad/")
        self.assertEqual(code, 2)
        self.assertIn("--model hf://-bad/", err)
        self.assertFalse((self.work / "bad.yaml").exists())

    def test_json_result_lists_values_and_placeholders(self):
        self.nodes = [node(NODES["engine-1"], 2)]
        out = io.StringIO()
        argv = [
            "deploy",
            "init",
            "--target",
            "kubernetes",
            "--out",
            str(self.work / "j.yaml"),
            "--format",
            "json",
        ]
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(argv), 0)
        data = json.loads(out.getvalue())["data"]
        names = {row["name"] for row in data["placeholders"]}
        self.assertIn("spec.slo.ttftS", names)
        self.assertIn("spec.engines.model.name", names)
        self.assertEqual(data["secrets"]["names"], ["router-token-v1"])


def host(fabric: str, public: str, hcas: list[dict] | None = None, model: Any = None) -> dict:
    """What the probe reports for one SSH host: two GPUs, its default route's address `public`
    and its fabric interface's `fabric`."""
    found = observation(hcas)
    found["interfaces"] = [
        {"ifname": "eth0", "addr_info": [{"local": public, "scope": "global"}]},
        {"ifname": "fabric0", "addr_info": [{"local": fabric, "scope": "global"}]},
    ]
    found["model"] = model
    return found


class SshInitTests(unittest.TestCase):
    """init on SSH hosts against faked discovery, then plan on the filled fleet against the
    deployment tests' faked hosts."""

    deploy = test_deploy.DeployTests.deploy

    def setUp(self):
        test_deploy.DeployTests.setUp(self)
        self.known = self.env["NARWHAL_SSH_KNOWN_HOSTS"]
        self.config = json.loads((model_dir(self.root) / "config.json").read_text())
        self.observations: dict[str, dict] = {}
        self.workstation = self.root / "workstation"
        self.workstation.mkdir()

        def inspect(env: dict, hosts: list[Host], model: str | None, logs: Path) -> dict:
            self.probed = (env, model)
            return {item.id: self.observations[env[item.ssh_env]] for item in hosts}

        patcher = patch.object(deploy_init, "inspect_hosts", inspect)
        patcher.start()
        self.addCleanup(patcher.stop)

    def init(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        argv = ["deploy", "init", "--target", "ssh", "--known-hosts", self.known, *args]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = fleet_files.main(argv)
        return code, out.getvalue(), err.getvalue()

    def layout(self, observations: dict[str, dict], *args: str) -> tuple[Path, dict, str]:
        self.observations = observations
        out = self.root / "fleet.yaml"
        hosts = ",".join(observations)
        code, stdout, err = self.init("--hosts", hosts, "--out", str(out), *args)
        self.assertEqual(code, 0, err)
        return out, yaml.safe_load(out.read_text()), stdout

    def settings(self) -> dict[str, Any]:
        """What an operator sets for the deployment tests' hosts."""
        return {
            "spec.engines.image": self.env["NARWHAL_ENGINE_IMAGE"],
            "spec.engines.model.treeSha256": self.env["NARWHAL_MODEL_TREE_SHA256"],
            "spec.ssh.package.wheel": self.env["NARWHAL_WHEEL"],
            "spec.ssh.package.wheelSha256": self.env["NARWHAL_WHEEL_SHA256"],
            "spec.ssh.package.requirements": self.env["NARWHAL_REQUIREMENTS"],
            "spec.ssh.package.requirementsSha256": self.env["NARWHAL_REQUIREMENTS_SHA256"],
            "spec.ssh.modelDir": self.env["NARWHAL_MODEL_DIR"],
            "spec.ssh.runDir": self.env["NARWHAL_RUN_DIR"],
            "spec.ssh.lease.witnessHost": "witness",
            "spec.slo.ttftS": "4",
            "spec.slo.tpotS": "0.1",
        }

    def plan(self, document: dict) -> tuple[int, dict]:
        filled = fill(document, self.settings())
        if filled["spec"]["ssh"].get("lease", {}).get("witnessHost") == "witness":
            # The third host the operator adds for the witness.
            filled["spec"]["ssh"]["hosts"].append({"name": "witness", "destination": "deploy@h3"})
        path = self.root / "filled.yaml"
        path.write_text(yaml.safe_dump(filled))
        return self.deploy("plan", "--fleet", str(path))

    def test_one_host_init_then_plan_passes(self):
        out, document, stdout = self.layout(
            {"deploy@h1": host("10.0.0.1", "192.0.2.10", model=self.config)},
            "--model",
            "/models/checkpoint",
        )
        spec = document["spec"]
        self.assertEqual(self.probed[1], "/models/checkpoint")
        self.assertEqual(self.probed[0]["NARWHAL_SSH_KNOWN_HOSTS"], self.known)
        self.assertEqual([n["node"] for n in spec["engines"]["nodes"]], ["node-1", "node-1"])
        self.assertNotIn("ports", spec["engines"])
        self.assertNotIn("images", spec)
        self.assertNotIn("controlTokenSecret", spec)
        launch = {entry["name"]: entry["value"] for entry in spec["engines"]["launch"]}
        self.assertEqual(launch["NARWHAL_TRANSFER_TRANSPORT"], "ucx_tcp")
        self.assertEqual(launch["NARWHAL_CONTEXT_LENGTH"], "8192")
        self.assertEqual(spec["calibration"]["inputTokens"], [256, 4096, 8190])
        ssh = spec["ssh"]
        self.assertEqual(ssh["hosts"], [{"name": "node-1", "destination": "deploy@h1"}])
        self.assertEqual(ssh["router"], {"url": "http://192.0.2.10:8000"})
        for role in ("standby", "loadBalancer", "lease"):
            self.assertNotIn(role, ssh)
        self.assertEqual(ssh["modelDir"], "/models/checkpoint")
        self.assertEqual(ssh["knownHosts"], self.known)
        self.assertEqual(ssh["secretsFile"], str(self.root / "fleet-secrets.yaml"))
        self.assertIn("no router failover", stdout)
        code, result = self.deploy("plan", "--fleet", str(out))
        self.assertEqual(code, 2, result)
        messages = [error["message"] for error in result["errors"]]
        self.assertTrue(any("spec.ssh.package.wheelSha256 still holds" in m for m in messages))
        code, result = self.plan(document)
        self.assertEqual(code, 0, (result, self.stderr.getvalue()))

    def test_two_hosts_init_a_router_pair_over_rdma_and_plan_passes(self):
        _, document, stdout = self.layout(
            {
                "deploy@h1": host("10.0.0.1", "192.0.2.10", [hca("mlx5_0")]),
                "deploy@h2": host("10.0.0.2", "192.0.2.11", [hca("mlx5_0")]),
            },
            "--model",
            str(model_dir(self.workstation, name="checkpoint")),
            "--backend",
            "sglang",
        )
        spec = document["spec"]
        self.assertEqual([n["node"] for n in spec["engines"]["nodes"]], ["node-1", "node-2"])
        self.assertEqual(
            [n["fabricInterface"] for n in spec["engines"]["nodes"]], ["fabric0", "fabric0"]
        )
        self.assertEqual(
            spec["engines"]["nodes"][0]["rdma"], {"gidIndex": 0, "roceMode": "infiniband"}
        )
        launch = {entry["name"]: entry["value"] for entry in spec["engines"]["launch"]}
        self.assertEqual(launch["NARWHAL_TRANSFER_TRANSPORT"], "ucx_rdma")
        self.assertEqual(launch["NARWHAL_TRANSFER_NET_DEVICES"], "mlx5_0:1")
        self.assertEqual(launch["NARWHAL_ENGINE_BACKEND"], "sglang")
        self.assertEqual(spec["calibration"]["inputTokens"], [256, 8192, 16376])
        ssh = spec["ssh"]
        self.assertEqual(ssh["router"], {"url": "http://192.0.2.10:8000"})
        self.assertEqual(ssh["standby"], {"host": "node-2", "url": "http://192.0.2.11:8000"})
        self.assertEqual(ssh["loadBalancer"], {"url": "http://192.0.2.10:8080"})
        self.assertEqual(ssh["lease"], {"kind": "witness", "witnessHost": PLACEHOLDER})
        self.assertIn("survives the loss of neither", stdout)
        self.assertEqual(ssh["modelDir"], PLACEHOLDER)
        self.assertNotIn("no router failover", stdout)
        code, result = self.plan(document)
        self.assertEqual(code, 0, (result, self.stderr.getvalue()))

    def test_two_hosts_may_fall_back_to_a_lease_file(self):
        _, document, _ = self.layout(
            {
                "deploy@h1": host("10.0.0.1", "192.0.2.10", [hca("mlx5_0")]),
                "deploy@h2": host("10.0.0.2", "192.0.2.11", [hca("mlx5_0")]),
            }
        )
        document["spec"]["ssh"]["lease"] = {"kind": "file", "path": self.env["NARWHAL_LEASE_PATH"]}
        document["spec"]["engines"]["model"]["name"] = "served-model"
        code, result = self.plan(document)
        self.assertEqual(code, 0, (result, self.stderr.getvalue()))

    def test_three_hosts_run_the_witness_on_the_third(self):
        _, document, _ = self.layout(
            {
                "deploy@h1": host("10.0.0.1", "192.0.2.10", [hca("mlx5_0")]),
                "deploy@h2": host("10.0.0.2", "192.0.2.11", [hca("mlx5_0")]),
                "deploy@h3": host("10.0.0.3", "192.0.2.12", [hca("mlx5_0")]),
            },
            "--model",
            str(model_dir(self.workstation, name="checkpoint")),
        )
        ssh = document["spec"]["ssh"]
        self.assertEqual(ssh["lease"], {"kind": "witness", "witnessHost": "node-3"})
        self.assertEqual(ssh["standby"]["host"], "node-2")
        self.assertEqual(len(document["spec"]["engines"]["nodes"]), 3)
        code, result = self.plan(document)
        self.assertEqual(code, 0, (result, self.stderr.getvalue()))

    def test_init_writes_a_private_secrets_file_never_overwrites_and_prints_no_secret(self):
        out, _, stdout = self.layout(
            {"deploy@h1": host("10.0.0.1", "192.0.2.10")}, "--engine-key", "--format", "json"
        )
        secrets_file = self.root / "fleet-secrets.yaml"
        for path in (out, secrets_file):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        secrets = yaml.safe_load(secrets_file.read_text())
        self.assertEqual(set(secrets), {"routerToken", "engineKey"})
        for value in secrets.values():
            self.assertIsNone(token_problem(value))
            self.assertNotIn(value, stdout)
            self.assertNotIn(value, out.read_text())
        data = json.loads(stdout)["data"]
        self.assertEqual(data["target"], "ssh")
        self.assertEqual(data["secrets"]["names"], ["engineKey", "routerToken"])
        self.assertIn("spec.ssh.runDir", {row["name"] for row in data["placeholders"]})
        before = (out.read_bytes(), secrets_file.read_bytes())
        code, _, err = self.init("--hosts", "deploy@h1", "--out", str(out))
        self.assertEqual(code, 2)
        self.assertIn("never overwrites", err)
        self.assertEqual((out.read_bytes(), secrets_file.read_bytes()), before)

    def test_without_engine_key_the_secrets_file_holds_only_the_router_token(self):
        _, _, stdout = self.layout({"deploy@h1": host("10.0.0.1", "192.0.2.10")})
        secrets = yaml.safe_load((self.root / "fleet-secrets.yaml").read_text())
        self.assertEqual(set(secrets), {"routerToken"})
        self.assertIn("--engine-key", stdout)

    def test_a_hub_model_is_fetched_and_copied_to_the_hosts(self):
        _, document, _ = self.layout(
            {"deploy@h1": host("10.0.0.1", "192.0.2.10")}, "--model", "hf://owner/served-model"
        )
        model = document["spec"]["engines"]["model"]
        self.assertEqual(model["fetch"]["source"], "hf://owner/served-model")
        self.assertEqual(model["fetch"]["revision"], PLACEHOLDER)
        self.assertNotIn("modelVolume", document["spec"]["engines"])
        self.assertEqual(document["spec"]["ssh"]["modelDir"], PLACEHOLDER)

    def test_init_needs_the_hosts_and_their_keys(self):
        out = str(self.root / "fleet.yaml")
        for args, named in (
            (["--out", out], "--hosts"),
            (["--hosts", "deploy@h1", "--out", out, "--namespace", "n"], "--namespace"),
        ):
            code, _, err = self.init(*args)
            self.assertEqual(code, 2)
            self.assertIn(named, err)
        code, _, err = self.init(
            "--hosts", "deploy@h1", "--out", out, "--known-hosts", str(self.root / "missing")
        )
        self.assertEqual(code, 2)
        self.assertIn("write the hosts' keys to this file first", err)
        self.assertFalse(Path(out).exists())


class EnvironmentPlaceholderTests(unittest.TestCase):
    def test_the_inputs_name_a_variable_that_holds_the_placeholder_once(self):
        env = {"NARWHAL_TTFT_S": PLACEHOLDER, "NARWHAL_NODE_1_SSH": "deploy@h1"}
        with self.assertRaises(InputError) as caught:
            deploy.inputs(env)
        problems = caught.exception.problems
        self.assertEqual(problems[0], placeholders.problems(env)[0])
        self.assertFalse([p for p in problems[1:] if "NARWHAL_TTFT_S" in p], problems)

    def test_a_workstation_fleet_refuses_the_placeholder(self):
        with self.assertRaises(InputError) as caught:
            kubernetes_cli.build(
                {"NARWHAL_KUBERNETES_NAMESPACE": NAMESPACE, "NARWHAL_TTFT_S": PLACEHOLDER}
            )
        self.assertIn("NARWHAL_TTFT_S still holds CHANGE-ME", caught.exception.problems[0])


if __name__ == "__main__":
    unittest.main()
