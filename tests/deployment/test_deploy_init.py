"""Tests for `narwhal deploy init`.

They cover the release it pins, the derivation from the hosts it inspects, the NarwhalFleet and
the secrets it writes on SSH hosts, and `plan` on that fleet as written. A Kubernetes fleet needs
no init.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import PropertyMock, patch

import yaml

import narwhal
from narwhal.deployment import cli as deploy_cli
from narwhal.deployment import deploy_init, fleet_resource, release_manifest, run_record, topology
from narwhal.deployment.deploy_init import Model
from narwhal.deployment.hosts import Host, RemoteError
from narwhal.dev import cli
from narwhal.serving.control_token import token_problem
from tests.deployment import deploy_hosts, fleet_files, test_deploy, test_release_manifest
from tests.deployment.kubernetes_cluster import GPU, RDMA
from tests.deployment.test_release_manifest import document as test_manifest

# The release the tests pin: the deployment tests' own, with a tested engine image for each
# backend, and the version init takes for the installed Narwhal's.
VERSION = "1.2.3"
ENGINE = "ghcr.io/example/engine@sha256:" + "3" * 64
TREE = "f" * 64
HOME = "/home/deploy"


# The real manifest read, which the init tests replace with the deployment tests' manifest.
RESOLVE_RELEASE = deploy_init.resolve_release


def release() -> deploy_init.Release:
    base = deploy_hosts.manifest()
    tested = release_manifest.Image(ENGINE, ENGINE.rsplit("@", 1)[1], {})
    manifest = release_manifest.Manifest(
        base.version, base.images, engines={"vllm": tested, "sglang": tested}
    )
    return deploy_init.Release(manifest, deploy_hosts.MANIFEST_SHA256, "the test manifest")


def node(name: str, gpus: int, *, rdma: int = 0, ready: bool = True) -> dict[str, Any]:
    allocatable = {"cpu": "64", GPU: str(gpus), **({RDMA: str(rdma)} if rdma else {})}
    status = {"type": "Ready", "status": "True" if ready else "Unknown"}
    return {
        "metadata": {"name": name},
        "status": {"allocatable": allocatable, "conditions": [status]},
    }


def model_dir(root: Path, context: int = 32768, name: str = "served-model") -> Path:
    """Return a small dense model's configuration, 48 KiB of KV per token over every layer."""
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


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.config = json.loads((model_dir(self.root) / "config.json").read_text())

    def test_context_and_calibration_come_from_the_model_and_the_transport(self):
        context, source = deploy_init.context_length(self.config, "config.json", "ucx_rdma")
        self.assertEqual(context, 16384)
        self.assertIn("max_position_embeddings 32768", source)
        self.assertEqual(deploy_init.calibration_lengths(context), [256, 8192, 16382])
        context, source = deploy_init.context_length(self.config, "config.json", "ucx_tcp")
        self.assertEqual(context, 8192)
        self.assertIn("over ucx_tcp", source)
        self.assertEqual(deploy_init.calibration_lengths(context), [256, 4096, 8190])
        self.assertEqual(deploy_init.calibration_lengths(context, 6), [256, 4096, 8184])

    def test_a_short_model_context_is_kept(self):
        short = {**self.config, "max_position_embeddings": 4096}
        context, _ = deploy_init.context_length(short, "config.json", "ucx_tcp")
        self.assertEqual(context, 4096)
        self.assertEqual(deploy_init.fitting(deploy_init.PREFILL_LENS, context), [1024, 1300, 2300])

    def test_a_context_below_every_starting_length_takes_half_of_it(self):
        self.assertEqual(deploy_init.fitting(deploy_init.PREFILL_LENS, 1024), [512])

    def test_without_a_model_config_the_launch_cap_is_the_context(self):
        context, _ = deploy_init.context_length(None, "", "ucx_rdma")
        self.assertEqual(context, 16384)

    def test_the_model_is_a_host_directory_or_a_source(self):
        self.assertEqual(
            Model.read("/models/served-model/config.json").directory, "/models/served-model"
        )
        self.assertEqual(Model.read("/models/served-model").name, "served-model")
        hub = Model.read("hf://owner/served-model")
        self.assertEqual((hub.fetch, hub.name), ("hf://owner/served-model", "served-model"))
        for argument, message in (
            (None, "name the checkpoint directory"),
            ("models/relative", "absolute path"),
            ("/models/a,b", "without"),
        ):
            with self.subTest(argument=argument), self.assertRaisesRegex(ValueError, message):
                Model.read(argument)


class ReleaseTests(unittest.TestCase):
    def test_init_pins_the_installed_narwhals_release(self):
        data = (json.dumps(test_manifest(narwhal.__version__)) + "\n").encode()
        asked = []

        def fetch(version: str) -> bytes:
            asked.append(version)
            return data

        found = deploy_init.resolve_release(None, None, fetcher=fetch)
        self.assertEqual(asked, [narwhal.__version__])
        self.assertEqual(found.sha256, release_manifest.sha256(data))
        self.assertEqual(found.manifest.version, narwhal.__version__)
        path = Path(tempfile.mkdtemp()) / release_manifest.FILE_NAME
        path.write_bytes(data)
        self.assertEqual(deploy_init.resolve_release(None, path).sha256, found.sha256)

    def test_another_release_is_refused(self):
        data = (json.dumps(test_manifest("9.9.9")) + "\n").encode()
        with self.assertRaisesRegex(ValueError, "is for 9.9.9, but this Narwhal is"):
            deploy_init.resolve_release("9.9.9", None, fetcher=lambda version: data)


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
    """The SSH target's derivation. Its fleet file follows the fleet spec's ssh section."""

    def derive(
        self, observations: dict[str, dict], transport: str | None = None
    ) -> deploy_init.Derivation:
        def inspect(env: dict, hosts: list[Host], model: str | None, *_: Any) -> dict:
            return {
                host.id: deploy_init.Inspected(observations[env[host.ssh_env]], HOME, None)
                for host in hosts
            }

        known = Path(tempfile.mkdtemp()) / "known_hosts"
        known.write_text("h1 ssh-ed25519 AAAA\n")
        fetched = (TREE, "a" * 40, None)
        with (
            patch.object(deploy_init, "inspect_hosts", inspect),
            patch.object(deploy_init, "fetch_model", lambda *_, **__: fetched),
        ):
            return deploy_init.derive_ssh(
                list(observations),
                "hf://owner/served-model",
                Path("logs"),
                known_hosts=str(known),
                release=release(),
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
        self.assertEqual(topology.roce(first.hca, first.interface), ("infiniband", 0))
        ethernet = hca("mlx5_2", link="Ethernet")
        self.assertEqual(topology.roce(ethernet, "fabric0"), ("v2", 3))
        self.assertIsNone(topology.roce(ethernet, "other0"))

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
        self.assertTrue(any("node-2: no ACTIVE HCA port" in note for note in derived.notes))

    def test_transport_replaces_the_layouts_own(self):
        both = {
            "deploy@h1": observation([hca("mlx5_0")]),
            "deploy@h2": observation([hca("mlx5_0")]),
        }
        derived = self.derive(both, transport="ucx_tcp")
        self.assertEqual((derived.transport, derived.context), ("ucx_tcp", 8192))
        self.assertEqual(derived.transport_source, "--transport")
        # Over ucx_tcp each engine's KV takes the default route's interface.
        self.assertEqual([m.interface for m in derived.machines], ["eth0", "eth0"])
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


class InspectHostsTests(unittest.TestCase):
    """The host steps init runs.

    They are the host image's pull and the home over SSH, then the probe and the checkpoint
    digest in the image.
    """

    def setUp(self):
        self.calls: list[tuple[str, str, str]] = []
        self.host_id = release().manifest.images[release_manifest.HOST].digest
        test = self

        class FakeSSH:
            def __init__(self, env: Any, logs: Path) -> None:
                pass

            def cancel(self) -> None:
                pass

            def log(self, host: Host) -> Path:
                return Path("log")

            def run(self, host: Host, stage: str, operation: str, script: str, **_: Any) -> str:
                test.calls.append((host.id, operation, script))
                if operation.startswith("pull"):
                    return (
                        f"narwhal-platform {deploy_hosts.PLATFORM}\n"
                        f"narwhal-image narwhal-host {test.host_id}\n"
                        f"narwhal-home {HOME}\n"
                    )
                if operation.startswith("inspect"):
                    return json.dumps(host_observation())
                return json.dumps(checkpoint())

        patcher = patch.object(deploy_init, "SSH", FakeSSH)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.logs = Path(tempfile.mkdtemp())

    def inspect(self, model: str | None) -> dict:
        hosts = [Host("node-1", "NARWHAL_NODE_1_SSH", None, ("engine-1",))]
        env = {"NARWHAL_NODE_1_SSH": "deploy@h1", "NARWHAL_SSH_KNOWN_HOSTS": "known"}
        return deploy_init.inspect_hosts(env, hosts, model, self.logs, release())

    def test_init_pulls_the_host_image_then_inspects_and_hashes_from_it(self):
        found = self.inspect("/models/checkpoint")["node-1"]
        self.assertEqual(found.home, HOME)
        self.assertEqual(found.checkpoint["model_tree_sha256"], TREE)
        operations = [operation for _, operation, _ in self.calls]
        self.assertEqual(operations[0], "pull the release's host image")
        pull = self.calls[0][2]
        reference = release().manifest.reference(release_manifest.HOST)
        self.assertIn(reference, pull)
        self.assertIn("mkdir -p narwhal/runs", pull)
        for _, operation, script in self.calls[1:]:
            with self.subTest(operation=operation):
                # Each later step runs in the pulled image by ID, with the model read-only.
                self.assertIn("--pull never --name", script)
                self.assertIn(self.host_id, script)
                self.assertIn("-v /models/checkpoint:/models/checkpoint:ro", script)
                self.assertIn("--gpus all", script)
        self.assertEqual(
            operations[1:],
            ["inspect GPUs, interfaces and HCAs for init", "hash the checkpoint files"],
        )

    def test_a_fetched_model_is_hashed_on_no_host(self):
        found = self.inspect(None)["node-1"]
        self.assertIsNone(found.checkpoint)
        self.assertEqual(len(self.calls), 2)

    def test_a_host_image_of_another_release_is_refused(self):
        self.host_id = "sha256:" + "9" * 64
        with self.assertRaisesRegex(ValueError, "the release manifest does not record"):
            self.inspect(None)


def host_observation() -> dict:
    found = observation()
    found["model"] = {"max_position_embeddings": 4096}
    return found


class KubernetesInitTests(unittest.TestCase):
    def test_init_writes_no_kubernetes_fleet(self):
        # The controller derives the nodes, defaults the images and generates the Secrets.
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as caught:
            cli.main(["deploy", "init", "--target", "kubernetes", "--out", "fleet.yaml"])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("invalid choice: 'kubernetes'", err.getvalue())
        for name in ("kubernetes_init", "derive_kubernetes", "secret_text", "cluster_nodes"):
            self.assertFalse(hasattr(deploy_init, name), name)


def host(fabric: str, public: str, hcas: list[dict] | None = None, model: Any = None) -> dict:
    """Return what the probe reports for one SSH host.

    The host has two GPUs, its default route's address `public` and its fabric interface's `fabric`.
    """
    found = observation(hcas)
    found["interfaces"] = [
        {"ifname": "eth0", "addr_info": [{"local": public, "scope": "global"}]},
        {"ifname": "fabric0", "addr_info": [{"local": fabric, "scope": "global"}]},
    ]
    found["model"] = model
    return found


def checkpoint(tree: str = TREE, weights: str = "1" * 64) -> dict:
    """Return the checkpoint manifest a host's tree gives."""
    return {
        "model_tree_sha256": tree,
        "files": [{"path": "model.safetensors", "sha256": weights}],
    }


class SshInitTests(unittest.TestCase):
    """Init on SSH hosts against faked inspection, then plan on the fleet as init wrote it.

    Plan runs against the deployment tests' faked hosts.
    """

    deploy = test_deploy.DeployTests.deploy

    def setUp(self):
        test_deploy.DeployTests.setUp(self)
        self.known = self.env["NARWHAL_SSH_KNOWN_HOSTS"]
        self.config = json.loads((model_dir(self.root) / "config.json").read_text())
        self.observations: dict[str, dict] = {}
        self.checkpoints: dict[str, dict | None] = {}
        self.homes: dict[str, str] = {}
        self.fetched: list[tuple] = []

        def inspect(env: dict, hosts: list[Host], model: str | None, logs: Path, found, *_) -> dict:
            self.probed = (env, model, found)
            return {
                item.id: deploy_init.Inspected(
                    self.observations[env[item.ssh_env]],
                    self.homes.get(env[item.ssh_env], HOME),
                    self.checkpoints.get(env[item.ssh_env], checkpoint())
                    if model and self.observations[env[item.ssh_env]].get("model")
                    else None,
                )
                for item in hosts
            }

        def fetch(model, token, cache, **_: Any):
            self.fetched.append((model.fetch, token))
            return TREE, "a" * 40, self.config

        for target, name, value in (
            (deploy_init, "inspect_hosts", inspect),
            (deploy_init, "fetch_model", fetch),
            (deploy_init, "resolve_release", lambda *_, **__: release()),
            (narwhal, "__version__", VERSION),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def init(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        argv = ["deploy", "init", "--known-hosts", self.known, *args]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = fleet_files.main(argv)
        return code, out.getvalue(), err.getvalue()

    def layout(
        self, observations: dict[str, dict], *args: str, model: str = "/models/checkpoint"
    ) -> tuple[Path, dict, str]:
        self.observations = observations
        out = self.root / "fleet.yaml"
        hosts = ",".join(observations)
        code, stdout, err = self.init("--hosts", hosts, "--out", str(out), "--model", model, *args)
        self.assertEqual(code, 0, err)
        return out, yaml.safe_load(out.read_text()), stdout

    def test_init_then_plan_passes_with_no_value_to_set(self):
        for count in (1, 2, 3):
            with self.subTest(hosts=count):
                observations = {
                    f"deploy@h{n}": host(f"10.0.0.{n}", f"192.0.2.{9 + n}", model=self.config)
                    for n in range(1, count + 1)
                }
                out, document, _ = self.layout(observations)
                spec = document["spec"]
                self.assertEqual(self.probed[1], "/models/checkpoint")
                self.assertEqual(self.probed[0]["NARWHAL_SSH_KNOWN_HOSTS"], self.known)
                for field in ("nodes", "ports", "fabricInterface"):
                    self.assertNotIn(field, spec["engines"])
                self.assertEqual(spec["engines"]["image"], ENGINE)
                self.assertEqual(
                    spec["engines"]["model"], {"name": "checkpoint", "treeSha256": TREE}
                )
                self.assertEqual(
                    spec["release"],
                    {"version": VERSION, "manifestSha256": deploy_hosts.MANIFEST_SHA256},
                )
                # fleet-limits derives the SLO targets.
                self.assertEqual(spec["slo"], {"routerOverheadS": "0.05"})
                ssh = spec["ssh"]
                self.assertEqual(
                    ssh["hosts"],
                    [
                        {"name": f"node-{n}", "destination": f"deploy@h{n}"}
                        for n in range(1, count + 1)
                    ],
                )
                # One router, on engine 1's host, whatever the count.
                self.assertEqual(ssh["router"], {"url": "http://192.0.2.10:8000"})
                for role in ("standby", "loadBalancer", "lease"):
                    self.assertNotIn(role, ssh)
                self.assertEqual(ssh["modelDir"], "/models/checkpoint")
                self.assertEqual(ssh["runDir"], f"{HOME}/narwhal/runs")
                self.assertEqual(ssh["secretsFile"], str(self.root / "fleet-secrets.yaml"))
                self.assertNotIn("CHANGE-ME", out.read_text())
                code, result = self.deploy("plan", "--fleet", str(out))
                self.assertEqual(code, 0, (result, self.stderr.getvalue()))
                out.unlink()
                (self.root / "fleet-secrets.yaml").unlink()

    def test_gpus_per_engine_names_each_engine_and_refuses_a_number_that_does_not_divide(self):
        observed = host("10.0.0.1", "192.0.2.10", model=self.config)
        observed["gpus"] = [
            {"id": str(i), "name": "test GPU", "device": f"/dev/nvidia{i}"} for i in range(4)
        ]
        out, document, stdout = self.layout({"deploy@h1": observed}, "--gpus-per-engine", "1")
        self.assertEqual(document["spec"]["engines"]["nodes"], [{"node": "node-1"}] * 4)
        # The fleet keeps the GPUs of each engine, which discover then gives each one.
        self.assertEqual(document["spec"]["engines"]["gpusPerEngine"], 1)
        self.assertIn("spec.engines.nodes places 4 engines, each with 1 GPU: 4 on node-1", stdout)
        self.assertIn("engine-3 takes 1 of the 4 GPUs of node-1", out.read_text())
        code, result = self.deploy("plan", "--fleet", str(out))
        self.assertEqual(code, 0, (result, self.stderr.getvalue()))
        out.unlink()
        (self.root / "fleet-secrets.yaml").unlink()
        code, _, err = self.init(
            "--hosts", "deploy@h1", "--out", str(out), "--model", "/models/checkpoint",
            "--gpus-per-engine", "3",
        )  # fmt: skip
        self.assertEqual(code, 2)
        self.assertIn("--gpus-per-engine 3: node-1 has 4 GPUs, which 3 does not divide", err)
        self.assertFalse(out.exists())

    def test_a_router_on_a_public_address_is_warned_of(self):
        observations = {"deploy@h1": host("10.0.0.1", "192.0.2.10", model=self.config)}
        out, _, _ = self.layout(observations)
        out.unlink()
        (self.root / "fleet-secrets.yaml").unlink()
        self.observations = observations
        # The documentation addresses the tests use are not public ones.
        public = PropertyMock(return_value=True)
        with patch.object(deploy_init.ipaddress.IPv4Address, "is_global", public):
            code, _, err = self.init(
                "--hosts", "deploy@h1", "--out", str(out), "--model", "/models/checkpoint"
            )
        self.assertEqual(code, 0, err)
        self.assertIn("warning: the router will serve on 192.0.2.10, a public address", err)
        self.assertIn("it is the default route's on node-1", err)
        self.assertIn("write them again with --interface and the interface's name", err)

    def test_interface_serves_the_routers_engines_and_sidecars_on_its_address(self):
        observations = {
            f"deploy@h{n}": host(f"198.51.100.{n}", f"192.0.2.{9 + n}", model=self.config)
            for n in range(1, 4)
        }
        out, document, stdout = self.layout(observations, "--router-pair", "--interface", "fabric0")
        spec = document["spec"]
        # discover gives each engine and its sidecar the address of fabric0 on its host.
        self.assertEqual(spec["engines"]["fabricInterface"], "fabric0")
        machines = [
            topology.host_machine(f"node-{n}", found, False)
            for n, found in enumerate(observations.values(), start=1)
        ]
        env = {"NARWHAL_FABRIC_INTERFACE": spec["engines"]["fabricInterface"]}
        derived = topology.derive(env, machines, topology.assign(machines, [0, 1, 2])).values
        self.assertEqual(
            [derived[f"NARWHAL_NODE_{n}_IP"] for n in (1, 2, 3)],
            ["198.51.100.1", "198.51.100.2", "198.51.100.3"],
        )
        ssh = spec["ssh"]
        self.assertEqual(ssh["router"], {"url": "http://198.51.100.1:8000"})
        self.assertEqual(ssh["standby"]["url"], "http://198.51.100.2:8000")
        self.assertEqual(ssh["loadBalancer"]["url"], "http://198.51.100.3:8080")
        self.assertIn(
            'url: "http://198.51.100.1:8000", from --interface: the address of fabric0 on node-1, '
            "port 8000",
            stdout,
        )
        self.assertIn("From: --interface: discover gives each engine", out.read_text())
        code, result = self.deploy("plan", "--fleet", str(out))
        self.assertEqual(code, 0, (result, self.stderr.getvalue()))

    def test_interface_is_refused_where_a_host_cannot_serve_on_it(self):
        two = host("198.51.100.2", "192.0.2.11", model=self.config)
        two["interfaces"][1]["addr_info"].append({"local": "198.51.100.9", "scope": "global"})
        three = host("198.51.100.3", "192.0.2.12", model=self.config)
        three["interfaces"][1]["ifname"] = "other0"
        rdma = {
            f"deploy@h{n}": host(
                f"198.51.100.{n}", f"192.0.2.{9 + n}", [hca("mlx5_0")], self.config
            )
            for n in (1, 2)
        }
        out = self.root / "fleet.yaml"
        cases = (
            (
                {
                    "deploy@h1": host("198.51.100.1", "192.0.2.10", model=self.config),
                    "deploy@h2": two,
                    "deploy@h3": three,
                },
                "fabric0",
                "--interface fabric0: fabric0 on node-2 holds no global address, or several of "
                "one IP version; node-3 has no interface fabric0",
            ),
            (
                rdma,
                "eth0",
                "--interface eth0: eth0 on node-1 has no ACTIVE HCA port with a verbs device, "
                "which the engines' KV over ucx_rdma takes",
            ),
        )
        for observations, interface, said in cases:
            with self.subTest(said):
                self.observations = observations
                code, _, err = self.init(
                    "--hosts", ",".join(observations), "--out", str(out),
                    "--model", "/models/checkpoint", "--interface", interface,
                )  # fmt: skip
                self.assertEqual(code, 2)
                self.assertIn(said, err)
                self.assertFalse(out.exists())
        # Over ucx_rdma, the interface of the engines' HCA port serves.
        _, document, _ = self.layout(rdma, "--interface", "fabric0")
        self.assertEqual(document["spec"]["ssh"]["router"], {"url": "http://198.51.100.1:8000"})

    def test_a_router_on_a_public_interface_that_interface_names_is_warned_of(self):
        self.observations = {"deploy@h1": host("198.51.100.1", "192.0.2.10", model=self.config)}
        out = self.root / "fleet.yaml"
        public = PropertyMock(return_value=True)
        with patch.object(deploy_init.ipaddress.IPv4Address, "is_global", public):
            code, _, err = self.init(
                "--hosts", "deploy@h1", "--out", str(out), "--model", "/models/checkpoint",
                "--interface", "fabric0",
            )  # fmt: skip
        self.assertEqual(code, 0, err)
        self.assertIn(
            "the router will serve on 198.51.100.1, a public address: it is fabric0's on node-1, "
            "which --interface names",
            err,
        )

    def first_run(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = fleet_files.main(["deploy", "run", "--run", str(self.run), *args])
        return code, out.getvalue(), err.getvalue()

    def test_run_writes_the_fleet_of_a_first_run_and_refuses_its_options_with_one(self):
        self.observations = {"deploy@h1": host("10.0.0.1", "192.0.2.10", model=self.config)}
        fleet = self.root / "first" / deploy_init.FLEET_FILE
        fleet.parent.mkdir()
        options = ("--fleet", str(fleet), "--hosts", "deploy@h1", "--known-hosts", self.known)
        # Without the model, nothing is written.
        code, _, err = self.first_run(*options)
        self.assertEqual(code, 2)
        self.assertIn("--model: name the checkpoint directory", err)
        self.assertFalse(fleet.exists())
        code, out, err = self.first_run(
            *options, "--model", "/models/checkpoint", "--until", "access"
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(fleet.is_file())
        self.assertTrue((fleet.parent / "narwhal-fleet-secrets.yaml").is_file())
        self.assertIn(f"Wrote {fleet}:", out)
        self.assertIn("reached access", out)
        # With the file there, run deploys it and takes none of init's options.
        code, _, err = self.first_run(*options, "--model", "/models/checkpoint")
        self.assertEqual(code, 2)
        self.assertIn(
            f"--hosts, --known-hosts, --model: {fleet} exists, and run deploys it as written", err
        )

    def test_the_fleet_name_says_whether_it_came_from_name(self):
        observations = {"deploy@h1": host("10.0.0.1", "192.0.2.10", model=self.config)}
        out, document, stdout = self.layout(observations)
        self.assertEqual(document["spec"]["ssh"]["monitoring"]["fleetName"], "first-fleet")
        self.assertIn("from init's default without --name, first-fleet:", stdout)
        self.assertNotIn("from --name", stdout)
        out.unlink()
        (self.root / "fleet-secrets.yaml").unlink()
        out, document, stdout = self.layout(observations, "--name", "fleet-b")
        self.assertEqual(document["spec"]["ssh"]["monitoring"]["fleetName"], "fleet-b")
        self.assertIn('fleetName: "fleet-b", from --name:', stdout)

    def test_a_router_pair_puts_the_witness_and_haproxy_on_the_third_host(self):
        observations = {
            f"deploy@h{n}": host(f"10.0.0.{n}", f"192.0.2.{9 + n}", model=self.config)
            for n in range(1, 4)
        }
        out, document, _ = self.layout(observations, "--router-pair")
        # Three engines, one on each host: a router host's loss leaves two, and the loss of
        # node-3 takes HAProxy and the witness.
        self.assertIn(
            "From --router-pair: the standby router runs on node-2, and HAProxy and the witness "
            "on node-3. The fleet keeps serving through the loss of node-1 or node-2. The loss "
            "of node-3 stops HAProxy and the witness.",
            " ".join(out.read_text().replace("#", " ").split()),
        )
        ssh = document["spec"]["ssh"]
        self.assertEqual(ssh["router"], {"url": "http://192.0.2.10:8000"})
        self.assertEqual(ssh["standby"], {"host": "node-2", "url": "http://192.0.2.11:8000"})
        self.assertEqual(ssh["loadBalancer"], {"host": "node-3", "url": "http://192.0.2.12:8080"})
        self.assertEqual(ssh["lease"], {"witnessHost": "node-3"})
        code, result = self.deploy("plan", "--fleet", str(out))
        self.assertEqual(code, 0, (result, self.stderr.getvalue()))
        planned = {row["stage"] for row in result["data"]["stages"]}
        self.assertLessEqual({"witness-start", "load-balancer"}, planned)
        # The pair survives the loss of any one host.
        [survival] = [note for note in result["data"]["notes"] if "router pair" in note]
        self.assertIn(
            "keeps serving through the loss of node-1 (primary router) or node-2 (standby "
            "router), and stops when node-3 (load balancer, witness) is lost",
            survival,
        )

    def test_a_host_without_gpus_that_takes_no_role_is_refused(self):
        def small(n: int) -> dict:
            found = host(f"10.0.0.{n}", f"192.0.2.{9 + n}")
            found.update(gpus=[], gpu_devices=False)
            return found

        gpus = {
            f"deploy@h{n}": host(f"10.0.0.{n}", f"192.0.2.{9 + n}", model=self.config)
            for n in (1, 2)
        }
        out = self.root / "fleet.yaml"
        cases = (
            # Without a router pair, a host without GPUs runs nothing.
            ({**gpus, "deploy@h3": small(3)}, (), "node-3 has no GPU and takes no role: with"),
            # A router pair uses one such host.
            (
                {**gpus, "deploy@h3": small(3), "deploy@h4": small(4)},
                ("--router-pair",),
                "node-4 has no GPU and takes no role: one host without GPUs runs HAProxy",
            ),
            (
                {"deploy@h1": gpus["deploy@h1"], "deploy@h3": small(3), "deploy@h4": small(4)},
                (),
                "node-2 and node-3 have no GPU and take no role",
            ),
        )
        for observations, options, said in cases:
            with self.subTest(said):
                self.observations = observations
                hosts = ",".join(observations)
                code, _, err = self.init(
                    "--hosts", hosts, "--out", str(out), "--model", "/models/checkpoint", *options
                )
                self.assertEqual(code, 2)
                self.assertIn(said, err)
                self.assertIn("leave out of --hosts a host the fleet does not use", err)
                # Nothing is written that plan would then refuse.
                self.assertFalse(out.exists())
                self.assertFalse((self.root / "fleet-secrets.yaml").exists())

    def test_a_host_without_gpus_runs_no_engine_and_takes_haproxy_and_the_witness(self):
        small = host("10.0.0.3", "192.0.2.12")
        small.update(gpus=[], gpu_devices=False)
        observations = {
            "deploy@h3": small,
            **{
                f"deploy@h{n}": host(f"10.0.0.{n}", f"192.0.2.{9 + n}", model=self.config)
                for n in (1, 2)
            },
        }
        # The host without GPUs comes first, and holds no checkpoint.
        out, document, stdout = self.layout(observations, "--router-pair")
        ssh = document["spec"]["ssh"]
        self.assertEqual(
            ssh["hosts"],
            [
                {"name": "node-1", "destination": "deploy@h3", "engines": False},
                {"name": "node-2", "destination": "deploy@h1"},
                {"name": "node-3", "destination": "deploy@h2"},
            ],
        )
        # The primary router runs on engine 1's host, the first with GPUs.
        self.assertEqual(ssh["router"], {"url": "http://192.0.2.10:8000"})
        self.assertEqual(ssh["standby"], {"host": "node-3", "url": "http://192.0.2.11:8000"})
        self.assertEqual(ssh["loadBalancer"], {"host": "node-1", "url": "http://192.0.2.12:8080"})
        self.assertEqual(ssh["lease"], {"witnessHost": "node-1"})
        self.assertIn("node-1 has no GPU, so it runs no engine", stdout)
        self.assertIn("the host has no GPU, so it runs no engine", out.read_text())
        # Two engines, one on each engine host: no single host's loss leaves the fleet serving.
        self.assertIn(
            "The fleet keeps serving through the loss of no single host. The loss of node-2 or "
            "node-3 leaves fewer than 2 engines. The loss of node-1 stops HAProxy and the witness.",
            " ".join(out.read_text().replace("#", " ").split()),
        )
        code, result = self.deploy("plan", "--fleet", str(out))
        self.assertEqual(code, 0, (result, self.stderr.getvalue()))

    def test_hosts_without_any_gpu_are_refused(self):
        small = host("10.0.0.1", "192.0.2.10")
        small.update(gpus=[], gpu_devices=False)
        self.observations = {"deploy@h1": small}
        code, _, err = self.init("--hosts", "deploy@h1", "--model", "/models/checkpoint")
        self.assertEqual(code, 2)
        self.assertIn("none of --hosts has a GPU for an engine: node-1 show no GPU device", err)

    def signed_manifest(self, status: int) -> Path:
        """Write this Narwhal's manifest beside its bundle, and put a cosign exiting `status` first.

        Init then reads the manifest for real. Return the manifest file.
        """
        manifest = self.root / "release" / release_manifest.FILE_NAME
        manifest.parent.mkdir()
        document = test_manifest(VERSION)
        document["engines"] = {name: test_release_manifest.entry(ENGINE) for name in ("vllm",)}
        manifest.write_bytes(test_release_manifest.encode(document))
        manifest.with_name(release_manifest.BUNDLE_NAME).write_text("{}")
        cosign = test_release_manifest.fake_cosign(
            self.root / "bin", status, "Error: none of the expected identities matched\n"
        )
        for patcher in (
            patch.dict(os.environ, {"PATH": str(cosign)}),
            patch.object(deploy_init, "resolve_release", RESOLVE_RELEASE),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        return manifest

    def test_init_and_a_first_run_refuse_a_refused_signature_before_any_host(self):
        manifest = self.signed_manifest(1)
        self.observations = {"deploy@h1": host("10.0.0.1", "192.0.2.10", model=self.config)}
        self.probed = None
        out = self.root / "narwhal-fleet.yaml"
        given = ["--hosts", "deploy@h1", "--model", "/models/checkpoint"]
        code, _, err = self.init(*given, "--out", str(out), "--release-manifest", str(manifest))
        self.assertEqual(code, 2, err)
        self.assertIn("cosign refused the release manifest's signature: Error: none of", err)
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = fleet_files.main(
                [
                    "deploy", "run", *given, "--known-hosts", self.known, "--fleet", str(out),
                    "--run", str(self.run), "--release-manifest", str(manifest),
                ]
            )  # fmt: skip
        self.assertEqual(code, 2, stderr.getvalue())
        self.assertIn("cosign refused the release manifest's signature", stderr.getvalue())
        self.assertEqual(len(test_release_manifest.cosign_calls(self.root / "bin")), 2)
        self.assertIsNone(self.probed)
        self.assertEqual(sum(self.fleet.calls.values()), 0)
        self.assertFalse(out.exists())
        self.assertFalse(self.run.exists())

    def test_a_first_run_checks_the_signature_once_in_init(self):
        manifest = self.signed_manifest(0)
        self.observations = {"deploy@h1": host("10.0.0.1", "192.0.2.10", model=self.config)}
        signed: list[bool] = []

        def resolve(document: dict, **options: Any) -> release_manifest.Manifest:
            signed.append(options["signed"])
            return self.fleet.release

        out = self.root / "narwhal-fleet.yaml"
        stdout = io.StringIO()
        with (
            patch.object(release_manifest, "resolve", resolve),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stdout),
        ):
            fleet_files.main(
                [
                    "deploy", "run", "--hosts", "deploy@h1", "--model", "/models/checkpoint",
                    "--known-hosts", self.known, "--fleet", str(out), "--run", str(self.run),
                    "--release-manifest", str(manifest), "--until", "access",
                ]
            )  # fmt: skip
        self.assertTrue(out.exists(), stdout.getvalue())
        self.assertEqual(len(test_release_manifest.cosign_calls(self.root / "bin")), 1)
        self.assertEqual(signed, [False])

    def test_init_skips_the_check_with_a_note_and_names_the_plan_that_skips_it(self):
        manifest = self.signed_manifest(1)
        observed = {"deploy@h1": host("10.0.0.1", "192.0.2.10", model=self.config)}
        out, _, stdout = self.layout(
            observed, "--release-manifest", str(manifest), "--skip-signature-check"
        )
        note = (
            f"Note: --skip-signature-check: the release manifest {manifest} deploys without a "
            "check of its signature, as a manifest built locally"
        )
        self.assertEqual(stdout.count(note), 1, stdout)
        self.assertIn(
            f"narwhal deploy plan --fleet {out} --release-manifest {manifest} "
            "--skip-signature-check",
            stdout,
        )
        self.assertEqual(test_release_manifest.cosign_calls(self.root / "bin"), [])
        out.unlink()
        (self.root / "fleet-secrets.yaml").unlink()
        code, _, err = self.init(
            "--hosts", "deploy@h1", "--model", "/models/checkpoint", "--skip-signature-check"
        )
        self.assertEqual(code, 2)
        self.assertIn("--skip-signature-check needs --release-manifest FILE", err)

    def test_a_router_pair_on_fewer_than_three_hosts_is_refused_before_any_host(self):
        self.observations = {"deploy@h1": host("10.0.0.1", "192.0.2.10", model=self.config)}
        self.probed = None
        code, _, err = self.init(
            "--hosts", "deploy@h1,deploy@h2", "--model", "/models/checkpoint", "--router-pair"
        )
        self.assertEqual(code, 2)
        self.assertIn("--router-pair needs 3 hosts or more, not 2", err)
        self.assertIsNone(self.probed)
        self.assertFalse((self.root / "narwhal-fleet.yaml").exists())

    def test_the_context_comes_from_the_hosts_config_json(self):
        _, document, stdout = self.layout(
            {"deploy@h1": host("10.0.0.1", "192.0.2.10", model=self.config)},
            "--backend",
            "sglang",
        )
        spec = document["spec"]
        launch = {entry["name"]: entry["value"] for entry in spec["engines"]["launch"]}
        self.assertEqual(
            sorted(launch),
            [
                "NARWHAL_CONTEXT_LENGTH",
                "NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB",
                "NARWHAL_ENGINE_BACKEND",
            ],
        )
        self.assertEqual(launch["NARWHAL_CONTEXT_LENGTH"], "8192")
        # SGLang's discovery refuses a fleet without it, and no host gives it.
        self.assertEqual(launch["NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB"], "2")
        self.assertIn("documented starting value for the sglang backend", out_text(self.root))
        self.assertIn("/models/checkpoint/config.json on node-1", out_text(self.root))
        self.assertIn("2 engines on each of 1 host", stdout)

    def test_a_dtype_the_engines_do_not_load_is_launched_as_bfloat16(self):
        for dtype in ("float32", "float64"):
            with self.subTest(dtype=dtype):
                config = {**self.config, "torch_dtype": dtype}
                observations = {"deploy@h1": host("10.0.0.1", "192.0.2.10", model=config)}
                out, document, stdout = self.layout(observations)
                launch = {e["name"]: e["value"] for e in document["spec"]["engines"]["launch"]}
                self.assertEqual(launch["NARWHAL_MODEL_DTYPE"], "bfloat16")
                said = [line for line in stdout.splitlines() if "NARWHAL_MODEL_DTYPE" in line]
                self.assertIn(
                    f"The model's dtype {dtype} is one the engines do not load, so the "
                    "spec.engines.launch entry NARWHAL_MODEL_DTYPE is bfloat16: set it to "
                    "float16 to serve in float16",
                    said,
                )
                self.assertIn(
                    f"/models/checkpoint/config.json on node-1: dtype {dtype}, which the engines "
                    "do not load as it is",
                    out.read_text(),
                )
                # plan passes the fleet as written, with the model's own configuration.
                (self.root / "model").mkdir(exist_ok=True)
                (self.root / "model" / "config.json").write_text(json.dumps(config))
                code, result = self.deploy(
                    "plan", "--fleet", str(out), "--model", str(self.root / "model")
                )
                self.assertEqual(code, 0, (result, self.stderr.getvalue()))
                out.unlink()
                (self.root / "fleet-secrets.yaml").unlink()
        # A first run writes the same entry.
        config = {**self.config, "torch_dtype": "float32"}
        self.observations = {"deploy@h1": host("10.0.0.1", "192.0.2.10", model=config)}
        fleet = self.root / "first" / deploy_init.FLEET_FILE
        fleet.parent.mkdir()
        code, out_text_, err = self.first_run(
            "--fleet", str(fleet), "--hosts", "deploy@h1", "--known-hosts", self.known,
            "--model", "/models/checkpoint", "--until", "access",
        )  # fmt: skip
        self.assertEqual(code, 0, err)
        self.assertIn("NARWHAL_MODEL_DTYPE is bfloat16", out_text_)
        launch = yaml.safe_load(fleet.read_text())["spec"]["engines"]["launch"]
        self.assertIn({"name": "NARWHAL_MODEL_DTYPE", "value": "bfloat16"}, launch)

    def test_two_hosts_with_hcas_send_kv_over_rdma(self):
        _, document, stdout = self.layout(
            {
                "deploy@h1": host("10.0.0.1", "192.0.2.10", [hca("mlx5_0")], self.config),
                "deploy@h2": host("10.0.0.2", "192.0.2.11", [hca("mlx5_0")], self.config),
            }
        )
        self.assertIn("they send KV over ucx_rdma", stdout)
        self.assertEqual(document["spec"]["calibration"]["inputTokens"], [256, 8192, 16382])

    def test_a_host_without_the_checkpoint_or_with_another_is_refused(self):
        self.observations = {
            "deploy@h1": host("10.0.0.1", "192.0.2.10", model=self.config),
            "deploy@h2": host("10.0.0.2", "192.0.2.11"),
        }
        out = str(self.root / "fleet.yaml")
        argv = ("--hosts", "deploy@h1,deploy@h2", "--out", out, "--model", "/models/checkpoint")
        code, _, err = self.init(*argv)
        self.assertEqual(code, 2, err)
        self.assertIn("node-2 holds no config.json there", err)
        self.observations["deploy@h2"]["model"] = self.config
        self.checkpoints["deploy@h2"] = checkpoint("e" * 64, "2" * 64)
        code, _, err = self.init(*argv)
        self.assertEqual(code, 2, err)
        self.assertIn("the checkpoint on node-2 differs from node-1's at model.safetensors", err)
        self.assertFalse(Path(out).exists())

    def test_hosts_whose_homes_differ_get_each_engines_directories(self):
        self.homes = {"deploy@h2": "/home/other"}
        _, document, _ = self.layout(
            {
                "deploy@h1": host("10.0.0.1", "192.0.2.10"),
                "deploy@h2": host("10.0.0.2", "192.0.2.11"),
            },
            model="hf://owner/served-model",
        )
        ssh = document["spec"]["ssh"]
        self.assertNotIn("runDir", ssh)
        found = {entry["engine"]: (entry["runDir"], entry["modelDir"]) for entry in ssh["engines"]}
        self.assertEqual(found[1], (f"{HOME}/narwhal/runs", f"{HOME}/narwhal/models/served-model"))
        self.assertEqual(
            found[len(found)],
            ("/home/other/narwhal/runs", "/home/other/narwhal/models/served-model"),
        )

    def test_a_hub_model_is_fetched_once_and_its_commit_pinned(self):
        os.environ["HUB_TOKEN_FOR_TEST"] = "hub-secret"
        self.addCleanup(os.environ.pop, "HUB_TOKEN_FOR_TEST", None)
        out, document, _ = self.layout(
            {"deploy@h1": host("10.0.0.1", "192.0.2.10")},
            "--model-token-env",
            "HUB_TOKEN_FOR_TEST",
            model="hf://owner/served-model",
        )
        model = document["spec"]["engines"]["model"]
        self.assertEqual(self.fetched, [("hf://owner/served-model", "hub-secret")])
        self.assertEqual(
            model["fetch"], {"source": "hf://owner/served-model", "revision": "a" * 40}
        )
        self.assertEqual(model["treeSha256"], TREE)
        self.assertEqual(document["spec"]["ssh"]["modelDir"], f"{HOME}/narwhal/models/served-model")
        secrets = yaml.safe_load((self.root / "fleet-secrets.yaml").read_text())
        self.assertEqual(secrets["modelToken"], "hub-secret")
        self.assertNotIn("hub-secret", out.read_text())

    def test_init_writes_a_private_secrets_file_never_overwrites_and_prints_no_secret(self):
        out, _, stdout = self.layout(
            {"deploy@h1": host("10.0.0.1", "192.0.2.10", model=self.config)},
            "--engine-key",
            "--format",
            "json",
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
        self.assertNotIn("placeholders", data)
        before = (out.read_bytes(), secrets_file.read_bytes())
        code, _, err = self.init(
            "--hosts", "deploy@h1", "--out", str(out), "--model", "/models/checkpoint"
        )
        self.assertEqual(code, 2)
        self.assertIn("never overwrites", err)
        self.assertEqual((out.read_bytes(), secrets_file.read_bytes()), before)

    def test_init_writes_narwhal_fleet_yaml_by_default(self):
        self.observations = {"deploy@h1": host("10.0.0.1", "192.0.2.10", model=self.config)}
        work = self.root / "defaults"
        work.mkdir()
        cwd = os.getcwd()
        os.chdir(work)
        self.addCleanup(os.chdir, cwd)
        code, _, err = self.init("--hosts", "deploy@h1", "--model", "/models/checkpoint")
        self.assertEqual(code, 0, err)
        self.assertTrue((work / deploy_init.FLEET_FILE).is_file())
        self.assertTrue((work / "narwhal-fleet-secrets.yaml").is_file())

    def test_init_needs_the_hosts_their_keys_and_the_model(self):
        out = str(self.root / "fleet.yaml")
        code, _, err = self.init("--out", out)
        self.assertEqual(code, 2)
        self.assertIn("--hosts", err)
        self.assertIn("--model", err)
        # init writes no namespace: no Kubernetes fleet comes from init.
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.init("--hosts", "deploy@h1", "--out", out, "--namespace", "n")
        code, _, err = self.init(
            "--hosts",
            "deploy@h1",
            "--out",
            out,
            "--model",
            "/models/checkpoint",
            "--known-hosts",
            str(self.root / "missing"),
        )
        self.assertEqual(code, 2)
        self.assertIn("write the hosts' keys to this file first", err)
        self.assertFalse(Path(out).exists())


def out_text(root: Path) -> str:
    return (root / "fleet.yaml").read_text()


if __name__ == "__main__":
    unittest.main()


class DeployDefaultsTests(unittest.TestCase):
    """What plan, run, status, down and tunnel take without --fleet and --run."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)

    def args(self, document: dict | None, target: str = "ssh"):
        if document is not None:
            document = {
                "apiVersion": fleet_resource.API_VERSION,
                "kind": fleet_resource.KIND,
                **document,
            }
            Path(deploy_init.FLEET_FILE).write_text(yaml.safe_dump(document))
        return argparse.Namespace(fleet=Path(deploy_init.FLEET_FILE), target=target)

    def test_the_run_directory_is_named_after_the_fleet(self):
        ssh = {"spec": {"ssh": {"monitoring": {"fleetName": "fleet-b"}}}}
        self.assertEqual(deploy_cli._default_run(self.args(ssh)), Path(".narwhal/runs/fleet-b"))
        cluster = {"metadata": {"namespace": "serving"}}
        self.assertEqual(
            deploy_cli._default_run(self.args(cluster, "kubernetes")),
            Path(".narwhal/runs/serving"),
        )
        # A fleet without a usable name takes init's default name.
        unnamed = {"spec": {"ssh": {"monitoring": {"fleetName": "Not A Label"}}}}
        self.assertEqual(
            deploy_cli._default_run(self.args(unnamed)), Path(".narwhal/runs/first-fleet")
        )

    def test_plan_without_a_fleet_file_names_init(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["deploy", "plan", "--format", "json"])
        self.assertEqual(code, 2)
        message = json.loads(out.getvalue())["errors"][0]["message"]
        self.assertIn("narwhal-fleet.yaml, which does not exist", message)
        self.assertIn("narwhal deploy init", message)
        self.assertFalse(Path(".narwhal").exists())

    def test_every_subcommand_that_reads_the_fleet_defaults_to_narwhal_fleet_yaml(self):
        for argv in (
            ["access"],
            ["discover", "--out", "runs/discovery"],
            ["shell", "--role", "router"],
            ["transfer-measure", "--out", "runs/transfer"],
        ):
            with self.subTest(argv=argv):
                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                    code = cli.main(["deploy", *argv, "--format", "json"])
                self.assertEqual(code, 2)
                message = json.loads(out.getvalue())["errors"][0]["message"]
                self.assertIn("narwhal-fleet.yaml, which does not exist", message)


class HostConfigTests(unittest.TestCase):
    """plan reads the model's config.json on engine 1's host for its estimate."""

    HOSTS = (
        Host("node-1", "NARWHAL_NODE_1_SSH", None, ("router",)),
        Host("node-2", "NARWHAL_NODE_2_SSH", None, ("engine-1",)),
    )
    ENV: ClassVar[dict[str, str]] = {"NARWHAL_MODEL_DIR": "/srv/models/m/"}

    def read(self, answer: Any) -> tuple[dict | None, str]:
        scripts: list[tuple[str, str]] = []

        class FakeSSH:
            def __init__(self, env: Any, logs: Path) -> None:
                pass

            def run(self, host: Host, stage: str, operation: str, script: str) -> str:
                scripts.append((host.id, script))
                if isinstance(answer, Exception):
                    raise answer
                return answer

        with patch.object(deploy_cli, "SSH", FakeSSH):
            found = deploy_cli._host_config(self.ENV, self.HOSTS)
        if scripts:
            self.assertEqual(scripts, [("node-2", "cat -- /srv/models/m/config.json")])
        return found

    def test_the_engine_host_s_config_is_read(self):
        self.assertEqual(
            self.read('{"max_position_embeddings": 4096}'), ({"max_position_embeddings": 4096}, "")
        )

    def test_a_host_without_the_config_yet_names_model_and_option(self):
        config, why = self.read(RemoteError("node-2", "access", "read", Path("log")))
        self.assertIsNone(config)
        self.assertIn("node-2 holds no /srv/models/m/config.json yet", why)
        self.assertIn("--model", why)
        config, why = self.read("[1, 2]")
        self.assertIsNone(config)
        self.assertIn("holds no model", why)


class TunnelRecordTests(unittest.TestCase):
    """tunnel takes the hosts from the run's record when the run directory holds one."""

    def test_tunnel_reads_the_router_host_from_the_run_record(self):
        root = Path(tempfile.mkdtemp())
        run = root / "run"
        run.mkdir()
        hosts = [
            Host("node-1", "NARWHAL_NODE_1_SSH", None, ("engine-1",)),
            Host("node-2", "NARWHAL_NODE_2_SSH", None, ("router", "engine-2")),
        ]
        for recorded in (False, True):
            with self.subTest(recorded=recorded):
                if recorded:
                    (run / run_record.RECORD).write_text("{}")
                with (
                    patch.object(deploy_cli, "_recorded", return_value=(None, hosts)) as read,
                    patch.object(deploy_cli, "load_hosts", return_value=hosts[:1]),
                    patch.object(deploy_cli, "SSH") as ssh,
                    contextlib.redirect_stdout(io.StringIO()),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    code = fleet_files.main(
                        ["deploy", "tunnel", "--run", str(run), "--forward", "18000:8000"]
                    )
                if recorded:
                    self.assertEqual(code, 0)
                    read.assert_called_once()
                    self.assertEqual(ssh.return_value.tunnel.call_args.args[0], hosts[1])
                else:
                    # Without a record, the inventory in --config names the hosts, and this
                    # one has no router.
                    self.assertEqual(code, 2)
                    read.assert_not_called()


class NextPlanTests(unittest.TestCase):
    def test_init_names_the_plan_that_reads_what_it_wrote(self) -> None:
        self.assertEqual(deploy_init.next_plan(Path("narwhal-fleet.yaml")), "narwhal deploy plan")
        self.assertEqual(
            deploy_init.next_plan(Path("fleets/a b.yaml")),
            "narwhal deploy plan --fleet 'fleets/a b.yaml'",
        )
        self.assertEqual(
            deploy_init.next_plan(Path("narwhal-fleet.yaml"), Path("rel/manifest.json")),
            "narwhal deploy plan --release-manifest rel/manifest.json",
        )
        self.assertEqual(
            deploy_init.next_plan(Path("narwhal-fleet.yaml"), Path("m.json"), unsigned=True),
            "narwhal deploy plan --release-manifest m.json --skip-signature-check",
        )


class ResumeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)
        parser = argparse.ArgumentParser()
        deploy_cli.add_commands(parser.add_subparsers(dest="command"))
        self.parser = parser

    def parsed(self, argv: list[str]) -> argparse.Namespace:
        """Return the options of `argv`, with the fleet file and run directory `run` takes."""
        args = self.parser.parse_args(argv)
        args.fleet = args.fleet or Path(deploy_init.FLEET_FILE)
        args.run = args.run or deploy_cli._default_run(args)
        return args

    def test_a_first_run_resumes_without_the_options_that_wrote_the_fleet(self) -> None:
        argv = [
            "deploy", "run", "--hosts", "deploy@h1,deploy@h2", "--known-hosts", "kh",
            "--model", "/models/checkpoint", "--engine-key", "--name", "fleet-b",
            "--until", "router-start", "--concurrency", "2", "--release-manifest", "m.json",
            "--skip-signature-check",
        ]  # fmt: skip
        args = self.parser.parse_args(argv)
        # The first run has written the fleet, under the name it was given.
        fleet = {"spec": {"ssh": {"monitoring": {"fleetName": "fleet-b"}}}}
        Path(deploy_init.FLEET_FILE).write_text(yaml.safe_dump(fleet))
        args.fleet = Path(deploy_init.FLEET_FILE)
        args.run = deploy_cli._default_run(args)
        args.fleet_written = {"fleet": deploy_init.FLEET_FILE}
        with patch("sys.argv", ["narwhal", *argv]):
            command = deploy_cli._invocation("run", args)
        self.assertEqual(
            command,
            "narwhal deploy run --release-manifest m.json --skip-signature-check --until "
            "router-start --concurrency 2",
        )
        # That command takes the fleet file as written, into the same run directory.
        again = self.parsed(command.split()[1:])
        self.assertIsNone(deploy_cli._first_run(again))
        self.assertEqual(again.run.resolve(), args.run.resolve())

    def test_a_later_run_resumes_with_the_command_as_typed(self) -> None:
        argv = ["deploy", "run", "--run", "runs/a b", "--until", "access"]
        args = self.parser.parse_args(argv)
        with patch("sys.argv", ["narwhal", *argv]):
            command = deploy_cli._invocation("run", args)
        self.assertEqual(command, "narwhal deploy run --run 'runs/a b' --until access")
