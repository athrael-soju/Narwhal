"""Fixtures for the capacity tests: fake shell, deployment packages and tool reports."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from narwhal.deployment.capacity.fabric_budget import Workload
from narwhal.deployment.spec.hosts import Host
from narwhal.deployment.spec.role_env import write_environment

MODEL = b'{"model_type": "test"}\n'
IMAGE = "sha256:" + "1" * 64
INTERFACE = "eth1"
ADDRESS = {"node-1": "10.0.0.1", "node-2": "10.0.0.2", "node-3": "10.0.0.3"}
GID = {host: f"::ffff:{address}" for host, address in ADDRESS.items()}
PAGE_BYTES = 1_000_000
# A 1024-token prompt fills 64 pages of 16 tokens, sent once per second with a headroom of 1.25.
REQUIRED_GBPS = 8 * 64 * PAGE_BYTES * 1.25 / 1e9
WORKLOAD_ENV = {
    "NARWHAL_FABRIC_PROMPT_TOKENS": "1024",
    "NARWHAL_FABRIC_HANDOFFS_PER_S": "1",
    "NARWHAL_FABRIC_BURST": "1",
    "NARWHAL_FABRIC_TRANSFER_BUDGET_S": "1",
    "NARWHAL_FABRIC_HEADROOM": "1.25",
    "NARWHAL_FABRIC_TEST_PORT": "5201",
}


def sha(data: bytes) -> str:
    """SHA-256 hex digest of data."""
    return hashlib.sha256(data).hexdigest()


def layout(launch: bytes, tp: int = 1, **rank: Any) -> bytes:
    """Cache layout with one layer of 1 MB pages on each TP rank."""
    layer = {"layer": 0, "page_bytes": PAGE_BYTES, "block_tokens": 16, "extra_blocks": 0}
    return json.dumps(
        {
            "schema_version": 1,
            "sizing": "runtime_padded_page_upper_bound",
            "model_config_sha256": sha(MODEL),
            "launch_config_sha256": sha(launch),
            "image": IMAGE,
            "plan_sha256": "f" * 64,
            "ranks": [{"rank": n, "layers": [layer], **rank} for n in range(tp)],
        }
    ).encode()


def transfer(before: bytes = b"a 1\n", after: bytes = b"a 2\n", **fields: Any) -> bytes:
    """Transfer record of eight handoffs of 64 MB each."""
    record = {
        "schema": "narwhal.kv-transfer-measurement",
        "schema_version": 1,
        "prompt_tokens": 1024,
        "series": "kv_bytes_total",
        "payload_bytes_per_handoff": 64 * PAGE_BYTES,
        "handoffs": 8,
        "launch_config_sha256": "e" * 64,
        "metrics_sha256": {"before.prom": sha(before), "after.prom": sha(after)},
    }
    return json.dumps(record | fields).encode()


def iperf(gbps: float, source: str, destination: str, streams: int = 1, port: int = 5201) -> str:
    """iperf3 report of a TCP sample at a given bitrate."""
    connected = [{"local_host": source, "remote_host": destination, "remote_port": port}] * streams
    return json.dumps(
        {
            "start": {
                "test_start": {"protocol": "TCP", "num_streams": streams},
                "connected": connected,
            },
            "end": {"sum_received": {"seconds": 10.0, "bits_per_second": gbps * 1e9}},
        }
    )


def perftest(
    gbps: float, device: str = "mlx5_0", link: str = "Ethernet", size: int = 1048576
) -> str:
    """ib_write_bw report with a given average bitrate."""
    return (
        f" Dual-port       : OFF\t\tDevice         : {device}\n"
        " Connection type : RC\t\tUsing SRQ      : OFF\n"
        f" Link type       : {link}\n GID index       : 3\n"
        " #bytes     #iterations    BW peak[Gb/sec]    BW average[Gb/sec]   MsgRate[Mpps]\n"
        f" {size}    10000          {gbps + 1:.2f}              {gbps:.2f}      0.01\n"
    )


def files(named: dict[str, bytes]) -> str:
    """Host output that returns files as narwhal-file lines."""
    return "".join(
        f"narwhal-file {name} {base64.b64encode(data).decode()}\n" for name, data in named.items()
    )


Reply = str | Callable[[Host], str]


class FakeShell:
    """Fake shell that answers each operation by pattern."""

    def __init__(self) -> None:
        self.answers: list[tuple[str, Reply]] = []
        self.operations: list[str] = []

    def answer(self, pattern: str, reply: Reply) -> None:
        """Set the reply to the operations that match a pattern."""
        self.answers.insert(0, (pattern, reply))

    def run(self, host: Host, stage: str, operation: str, script: str, **_: Any) -> str:
        """Record an operation and return its reply."""
        self.operations.append(operation)
        for pattern, reply in self.answers:
            if re.search(pattern, operation):
                return reply(host) if callable(reply) else reply
        return ""


@dataclass
class Package:
    """Deployment package of a run with its hosts, environment and cache groups."""

    run: Path
    hosts: list[Host]
    env: dict[str, str]
    groups: Path

    def launch(self, role: str) -> bytes:
        """Launch record of a role."""
        host = next(host for host in self.hosts if role in host.roles)
        return (self.run / host.id / f"engine-launch.{role}.json").read_bytes()


@pytest.fixture
def workload() -> Workload:
    """Workload of one 1024-token handoff per second with a headroom of 1.25."""
    return Workload(1024, 1.0, 1, 1.0, 1.25)


@pytest.fixture
def make_package(tmp_path: Path) -> Callable[..., Package]:
    """Builder of a deployment package from a placement of roles on hosts."""

    def build(
        placement: dict[str, list[str]],
        *,
        backend: str = "vllm",
        transport: str = "ucx_tcp",
        tp: dict[str, int] | None = None,
        groups: list[list[str]] | None = None,
    ) -> Package:
        run, sources = tmp_path / "run", tmp_path / "sources"
        sources.mkdir()
        hosts, records = [], {}
        net = INTERFACE if transport == "ucx_tcp" else "mlx5_0:1"
        for host_id, roles in placement.items():
            hosts.append(Host(host_id, f"SSH_{host_id}", None, tuple(roles)))
            (run / host_id).mkdir(parents=True)
            for role in roles:
                node = role.split("-")[1]
                write_environment(
                    run / host_id / f".env.{role}",
                    {
                        f"NARWHAL_NODE_{node}_IP": ADDRESS[host_id],
                        f"NARWHAL_NODE_{node}_URL": f"http://{ADDRESS[host_id]}:800{node}",
                        "NARWHAL_FABRIC_INTERFACE": INTERFACE,
                        "NARWHAL_ENGINE_IMAGE": IMAGE,
                    },
                )
                launch = json.dumps(
                    {
                        "accelerator": "gpu-a",
                        "tensor_parallel_size": (tp or {}).get(role, 1),
                        "gpu_visibility_env": "CUDA_VISIBLE_DEVICES",
                        "runtime": {"backend": backend},
                        "transfer": {"transport": transport, "net_devices": net},
                    }
                ).encode()
                (run / host_id / f"engine-launch.{role}.json").write_bytes(launch)
                if backend == "sglang":
                    folder = sources / role
                    folder.mkdir()
                    (folder / "before.prom").write_bytes(b"a 1\n")
                    (folder / "after.prom").write_bytes(b"a 2\n")
                    source = folder / "transfer.json"
                    source.write_bytes(transfer())
                else:
                    source = sources / f"{role}.json"
                    source.write_bytes(
                        layout(launch, (tp or {}).get(role, 1), kv_cache_layout="NHD")
                    )
                records[role] = {
                    "launch_sha256": sha(launch),
                    "geometry_source": str(source),
                    "geometry_source_sha256": sha(source.read_bytes()),
                }
        roles = sorted(records)
        document = {
            "schema": "narwhal.cache-groups",
            "schema_version": 1,
            "engines": records,
            "groups": [{"roles": group} for group in (groups or [roles])],
        }
        groups_path = tmp_path / "cache-groups.json"
        groups_path.write_text(json.dumps(document))
        env = dict(WORKLOAD_ENV)
        if transport == "ucx_rdma":
            env |= {"NARWHAL_RDMA_GID_INDEX": "3", "NARWHAL_RDMA_ROCE_MODE": "v2"}
        return Package(run, hosts, env, groups_path)

    return build


def probe(host: Host, *, tool: str = "iperf3 3.16", rdma: dict[str, str] | None = None) -> str:
    """Probe output of a host with its tool version, addresses and route."""
    address = ADDRESS[host.id]
    interfaces = [{"ifname": INTERFACE, "addr_info": [{"local": address, "prefixlen": 24}]}]
    route = [{"dst": "10.0.0.0", "dev": INTERFACE, "prefsrc": address, "expires": 300}]
    lines = [
        f"narwhal-tool {tool}",
        f"narwhal-addresses {json.dumps(interfaces)}",
        f"narwhal-route {json.dumps(route)}",
    ]
    if rdma is not None:
        values = {
            "link": "Ethernet",
            "state": "4: ACTIVE",
            "gid": GID[host.id],
            "type": "RoCE v2",
            "ndev": INTERFACE,
        }
        lines += [f"narwhal-rdma-{key} {value}" for key, value in (values | rdma).items()]
    return "\n".join(lines) + "\n"


def other(host: Host) -> str:
    """Fabric address of the other host of the first two."""
    return next(address for name, address in ADDRESS.items() if name not in (host.id, "node-3"))


@pytest.fixture
def shell() -> FakeShell:
    """Fake shell that answers the probes and an iperf3 sample of 25 Gbit/s."""
    fake = FakeShell()
    fake.answer(r"tools and route", probe)
    fake.answer(r"iperf3 client", lambda host: iperf(25.0, ADDRESS[host.id], other(host)))
    return fake


def budget_inputs(package: Package) -> Callable[[Host], str]:
    """Reply that returns the model configuration and the launch record of the engine on a host."""

    def reply(host: Host) -> str:
        role = next(role for role in host.roles if role.startswith("engine-"))
        return files({"model-config.json": MODEL, "engine-launch.json": package.launch(role)})

    return reply
