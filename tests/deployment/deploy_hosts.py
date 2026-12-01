"""Stubbed hosts and engines for `narwhal deploy run` tests.

`Fleet` replaces each host-facing seam of `deployment.deploy`: the library functions of the
standalone commands, the host steps, the SSH calls the stages make directly, and the container
supervisor. It keeps the state those report: each engine's running container, each unit's
invocation, each edge's route, and the calls each stage made.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import re
import shlex
import uuid
from collections import Counter
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

from narwhal.deployment import cli as deploy_cli
from narwhal.deployment import deploy, listen_ports, release_manifest, remote, supervision
from narwhal.deployment.hosts import Host, RemoteError, stage_limit, write_private
from narwhal.deployment.role_env import write_environment
from narwhal.deployment.supervision import DockerContainer, Observation, Supervisor
from narwhal.serving.control_token import ROUTER_TOKEN_ENV
from tests import CONTROL_TOKEN

SHA = "c" * 64
HAPROXY = "haproxy@sha256:" + "a" * 64
# The platform each stubbed host's Docker daemon reports.
PLATFORM = "linux/amd64"


def manifest() -> release_manifest.Manifest:
    """Return the release the tests deploy.

    Each image's digest is its ID under the containerd image store, and the platform's config digest
    is its ID under the classic one.
    """
    references = {
        release_manifest.NARWHAL: "ghcr.io/example/narwhal@sha256:" + "1" * 64,
        release_manifest.HOST: "ghcr.io/example/narwhal-host@sha256:" + "2" * 64,
        "haproxy": HAPROXY,
        **{name: release_manifest.UPSTREAM[name] for name in deploy.images.MONITORING},
    }
    images = {}
    for name, reference in references.items():
        digest = reference.rsplit("@", 1)[1]
        config = "sha256:" + hashlib.sha256(digest.encode()).hexdigest()
        platform = release_manifest.Platform("sha256:" + "9" * 64, config)
        images[name] = release_manifest.Image(reference, digest, {PLATFORM: platform})
    return release_manifest.Manifest("1.2.3", images)


MANIFEST_SHA256 = release_manifest.sha256(manifest().encode())


def environment(root: Path) -> dict[str, str]:
    """Return every input `narwhal deploy run` needs, for two engine hosts.

    The primary router and the load balancer run on node-1 and the standby router on node-2.
    """
    known = root / "known_hosts"
    known.write_text("h1 ssh-ed25519 AAAA\n")
    return {
        "NARWHAL_NODE_1_SSH": "deploy@h1",
        "NARWHAL_NODE_2_SSH": "deploy@h2",
        "NARWHAL_SSH_KNOWN_HOSTS": str(known),
        ROUTER_TOKEN_ENV: CONTROL_TOKEN,
        "NARWHAL_RELEASE_VERSION": "1.2.3",
        "NARWHAL_RELEASE_MANIFEST_SHA256": MANIFEST_SHA256,
        "NARWHAL_ENGINE_IMAGE": "sha256:" + "e" * 64,
        "NARWHAL_ENGINE_MODEL_NAME": "served-model",
        "NARWHAL_MODEL_DIR": "/models/checkpoint",
        "NARWHAL_MODEL_TREE_SHA256": "f" * 64,
        "NARWHAL_RUN_DIR": "/srv/runs",
        "NARWHAL_FABRIC_INTERFACE": "fabric0",
        "NARWHAL_ENGINE_PORT": "8001",
        "NARWHAL_ATTEST_PORT": "9001",
        "NARWHAL_KV_SIDE_CHANNEL_PORT": "5601",
        "NARWHAL_UCX_TCP_PORT_RANGE": "20000-20099",
        "NARWHAL_FABRIC_PROMPT_TOKENS": "4096",
        "NARWHAL_FABRIC_HANDOFFS_PER_S": "4",
        "NARWHAL_FABRIC_BURST": "2",
        "NARWHAL_FABRIC_TRANSFER_BUDGET_S": "0.5",
        "NARWHAL_FABRIC_HEADROOM": "1.2",
        "NARWHAL_FABRIC_TEST_PORT": "5201",
        "NARWHAL_TTFT_S": "4",
        "NARWHAL_TPOT_S": "0.1",
        "NARWHAL_ROUTER_OVERHEAD_S": "0.05",
        "NARWHAL_FIRST_TOKEN_MARGIN_S": "0.25",
        "NARWHAL_PROFILE_PREFILL_LENS": "256,1024,4096",
        "NARWHAL_PROFILE_DECODE_INPUT_LENS": "512,4096",
        "NARWHAL_PROFILE_WARMUP_REQUESTS": "8",
        "NARWHAL_CALIBRATION_INPUT_TOKENS": "256,4096",
        "NARWHAL_CALIBRATION_SAMPLES": "100",
        "NARWHAL_CALIBRATION_OBSERVATION_TIMEOUT_S": "20",
        "NARWHAL_ROUTER_URL": "http://10.0.0.1:8000",
        "NARWHAL_STANDBY_ROUTER_SSH": "deploy@h2",
        "NARWHAL_STANDBY_ROUTER_URL": "http://10.0.0.2:8000",
        "NARWHAL_LOAD_BALANCER_URL": "http://10.0.0.1:8080",
        "NARWHAL_WITNESS_URL": "http://10.0.0.1:8470",
        "NARWHAL_HAPROXY_IMAGE": HAPROXY,
        "NARWHAL_FLEET_NAME": "fleet-a",
    }


def _file(name: str, data: bytes) -> str:
    return f"narwhal-file {name} {base64.b64encode(data).decode()}"


@dataclass(frozen=True)
class _Sample:
    name: str


@dataclass(frozen=True)
class _Observation:
    sample: _Sample
    fingerprint: str


@dataclass(frozen=True)
class _Edge:
    source: Host
    destination: Host

    @property
    def name(self) -> str:
        return f"{self.source.id}-to-{self.destination.id}"


class _Plan:
    """The parts of `fabric.Fabric` the deployment stages read."""

    def __init__(self, hosts: list[Host], groups: list[dict]) -> None:
        self.hosts = hosts
        self.groups = [_Group(tuple(group["roles"])) for group in groups]
        self.engines = {
            role: None for host in hosts for role in host.roles if role.startswith("engine-")
        }

    def group(self, role: str) -> _Group:
        return next(group for group in self.groups if role in group.roles)

    def edges(self) -> tuple[_Edge, ...]:
        engines = [host for host in self.hosts if any(r.startswith("engine-") for r in host.roles)]
        return tuple(_Edge(a, b) for a in engines for b in engines if a != b)


@dataclass(frozen=True)
class _Group:
    roles: tuple[str, ...]

    @property
    def name(self) -> str:
        return self.roles[0]


class Fleet:
    """Host and engine state behind every seam of a deployment run."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.env = environment(root)
        # The argv and stop timeout of each unit's last start, by unit name. The argv by host and
        # unit name, as `node-1:router`.
        self.argv: dict[str, list[str]] = {}
        self.stop_timeouts: dict[str, int] = {}
        self.calls: Counter[str] = Counter()
        # The last host step of each operation, as `remote.run` received it.
        self.steps: dict[str, remote.Step] = {}
        # Each engine role's running container: (container ID, start time).
        self.containers: dict[str, tuple[str, str]] = {}
        # Containers that exited and were not removed, by ID, with their engine role. The IDs of
        # every container a stage or `down` removed, in order.
        self.exited: dict[str, str] = {}
        self.removed: list[str] = []
        # Each unit's current invocation: unit name -> (nonce, invocation, restarts). The units
        # whose container exited and was not removed.
        self.units: dict[str, tuple[str, str, int]] = {}
        self.units_exited: set[str] = set()
        # The host and run of the load balancer's container, and of the monitoring stack.
        self.balancer_of: tuple[str, str] = ("", "")
        self.monitoring_of: tuple[str, str] = ("", "")
        # Each router start in order: its host, and the other hosts whose router unit ran then.
        self.router_starts: list[tuple[str, tuple[str, ...]]] = []
        self.routes: dict[str, str] = {}
        # Each engine role's GPUs as discovery finds them, when a test replaces them.
        self.gpus: dict[str, list[dict[str, str]]] = {}
        # What the topology probe finds on each host, by host ID, when a test sets it.
        self.inspected: dict[str, dict[str, Any]] = {}
        # What plan's port check reads on each host, by host ID: `ss -H -ltnp` lines, the
        # running containers as `docker ps` prints them, and the host-network containers as
        # `docker inspect` does.
        self.listening: dict[str, str] = {}
        self.running: dict[str, list[dict[str, Any]]] = {}
        self.host_network: dict[str, list[dict[str, Any]]] = {}
        # Other files that round trip reads on a host, by host ID and file name. They are the host's
        # `addresses` and its answer about each name, checkpoint directory and engine image `plan`
        # asks about. A host without a file gives no answer to judge by. The scripts `plan` ran are
        # kept by host ID.
        self.host_files: dict[str, dict[str, bytes]] = {}
        self.host_scripts: dict[str, str] = {}
        # The hosts whose topology probe fails, as where Docker passes no GPU to a container.
        self.uninspectable: set[str] = set()
        self.readmitted: list[list[str]] = []
        # The script of each readmission, as the router host runs it.
        self.readmissions: list[str] = []
        self.verified: list[str] = []
        self.fail_stage: str | None = None
        self.fail_status = 1
        self.fail_verify = False
        # A host operation during which the operator presses Ctrl+C.
        self.interrupt_at: str | None = None
        # Every host's role files, as the last images attempt wrote them.
        self.package_dir: Path | None = None
        # The release the fleet pins, each host's images by reference with their IDs, the
        # images each pull fetched, and an image whose ID a host reports in place of the
        # manifest's, by reference.
        self.release = manifest()
        self.present: dict[str, dict[str, str]] = {}
        self.pulled: list[tuple[str, str]] = []
        self.foreign: dict[str, str] = {}
        # The container options of each wrapped host script and supervised process, in order.
        self.containers_run: list[remote.Container] = []
        self.unit_containers: dict[str, remote.Container] = {}
        self.run_directory = root / "run"
        # Each engine role's launch directory its running container started from.
        self.started_from: dict[str, str] = {}
        # The container each launch directory started, as its `container.id` names it.
        self.used: dict[str, str] = {}
        # Containers an interrupted start created before it wrote `container.id`, by launch
        # directory. The records later stages wrote into each launch directory.
        self.strays: dict[str, str] = {}
        self.evidence: dict[str, list[str]] = {}
        # Where the next engine start of a role is interrupted: before Docker creates its
        # container, once created but before `container.id`, or while it waits for health.
        self.interrupt_start: dict[str, str] = {}
        self.uploads: dict[str, bytes] = {}
        # Seconds since the pair's last lease expired, when no router runs and the witness still
        # records it. None for a lease no router held.
        self.lease_expired_ago: float | None = None
        # With a witness lease: the router hosts that cannot reach the witness, and the seconds
        # its start hold has left.
        self.witness_unreachable: set[str] = set()
        self.witness_hold = 0.0
        # The overhead measurement scripts, in order.
        self.measured: list[str] = []
        self.monitoring_up = False
        # The monitoring containers, by ID, that exited while the stack is up.
        self.monitoring_exited: set[str] = set()
        self.monitoring_command = ""
        # The script that listed the monitoring stack's containers.
        self.monitoring_listing = ""
        self.overhead_problem: str | None = None
        # The router that controls the fleet, by host ID.
        self.active_router = "node-1"
        # What each engine's runtime check resolved for prefix caching.
        self.prefix_caching: bool | None = False
        # The cache layout each engine's capture reports.
        self.kv_layout = "HND"
        # The capacity trial: each load client argv, the forwards each host held, the journal
        # rows on each router host, each router's request counters, the exit code of a rate's
        # client run, the journal rows a router lost, and the series Prometheus leaves out.
        self.load_argv: list[list[str]] = []
        # Each forward's host, and its sockets by name with the address each reaches. An `ssh` that
        # exits after the named phase, such as `rate-0.5`. A failover after a rate: the router that
        # takes control and the epoch it takes.
        self.forwards: list[tuple[str, dict[str, tuple[Path, str, int]]]] = []
        self.open_forwards = 0
        self.forward_exits_after: str | None = None
        self.forward_alive = True
        self.failover_after: dict[str, tuple[str, int]] = {}
        self.epoch = 1
        self.journals: dict[str, list[dict]] = {}
        self.counters: dict[str, Counter[str]] = {}
        self.client_exit: dict[str, int] = {}
        self.lost_rows = 0
        self.missing_series: set[tuple[str, str]] = set()
        self.queries: list[str] = []
        self.prometheus_open = 0
        self.prometheus_closed = 0
        # When the monitoring stack's Prometheus started, in seconds since the epoch.
        self.prometheus_start = 1_700_000_000.0

    def witness_url(self) -> str:
        """Return the address the witness last started listening at."""
        argv = self.argv.get("witness")
        assert argv is not None, "the lease is read through a witness that never started"
        host, port = argv[argv.index("--host") + 1], argv[argv.index("--port") + 1]
        return f"http://{host}:{port}"

    def lease_holder(self) -> str | None:
        """Return the host whose running router holds a live lease.

        That is the active router while its router unit runs.
        """
        running = any(
            name.startswith(f"{self.active_router}:") and name.endswith("-router")
            for name in self.units
        )
        return self.active_router if running else None

    # Library functions of the standalone commands.

    def discover(self, env: dict[str, str], out: Path, shell: Any = None) -> Path:
        self.calls["discover"] += 1
        # Discovery's inspections run in the host image, which the `images` stage pulled first.
        self.discover_shell = shell
        out.mkdir(mode=0o700, parents=True)
        hosts = deploy.discovery.derive_hosts(env)
        # The discovery records the host fingerprints read.
        roles = [f"engine-{n}" for n in (1, 2)]
        write_private(out / "manifest.json", json.dumps({"roles": roles}).encode())
        engines = [{"role": role, "machine": f"node-{n}"} for n, role in enumerate(roles, 1)]
        record = {"engines": engines, "derived": {}}
        write_private(out / "topology.json", json.dumps(record).encode())
        for n, role in enumerate(roles, 1):
            observed = {
                "hostname": f"node-{n}",
                "runtime": "cuda",
                "gpus": self.gpus.get(role, [{"id": "0", "name": "GPU", "uuid": f"GPU-{n}"}]),
                "common_devices": ["/dev/nvidiactl"],
                "interfaces": [{"ifname": "ib0", "address": f"00:0{n}", "addr_info": []}],
            }
            write_private(out / f"{role}.json", json.dumps(observed).encode())
        config = Path(env["NARWHAL_HOSTS"]).parent
        write_private(
            Path(env["NARWHAL_HOSTS"]),
            json.dumps({"hosts": [asdict(host) for host in hosts]}).encode(),
        )
        fleet = {
            "model": "served-model",
            "engines": [
                {
                    "iid": f"n{n}",
                    "url": f"${{NARWHAL_NODE_{n}_URL}}",
                    "attestation_url": f"${{NARWHAL_NODE_{n}_ATTESTATION_URL}}",
                    "role": "prefill" if n == 1 else "decode",
                }
                for n in (1, 2)
            ],
            "slo": {"ttft_s": 10, "tpot_s": 0.125},
            "profiles": {"path": "runs/profiles.json"},
        }
        write_private(Path(env["NARWHAL_FLEET"]), json.dumps(fleet).encode())
        write_private(Path(env["NARWHAL_LAUNCH_CONFIG"]), b'{"engines": {}}')
        derived = config / "deployment.env"
        write_environment(
            derived,
            {
                **{f"NARWHAL_NODE_{n}_URL": f"http://10.0.0.{n}:8100" for n in (1, 2)},
                **{f"NARWHAL_NODE_{n}_ATTESTATION_URL": f"http://10.0.0.{n}:8200" for n in (1, 2)},
            },
        )
        return derived

    def write_roles(self, hosts: list[Host], env: dict[str, str], output: Path, revision: str):
        assert revision == MANIFEST_SHA256, revision
        output.mkdir(mode=0o700, parents=True)
        for host in hosts:
            directory = output / host.id
            directory.mkdir(mode=0o700)
            for role in host.roles:
                values = {"NARWHAL_ROUTER_URL": env["NARWHAL_ROUTER_URL"]}
                if role == "load-balancer":
                    values = {}
                elif role == "witness":
                    values = {ROUTER_TOKEN_ENV: env[ROUTER_TOKEN_ENV]}
                elif role.startswith("engine-"):
                    n = role.split("-")[1]
                    values[f"NARWHAL_NODE_{n}_ATTESTATION_URL"] = env[
                        f"NARWHAL_NODE_{n}_ATTESTATION_URL"
                    ]
                else:
                    values.update(
                        {f"NARWHAL_NODE_{n}_URL": env[f"NARWHAL_NODE_{n}_URL"] for n in (1, 2)}
                    )
                    values.update(
                        {
                            f"NARWHAL_NODE_{n}_ATTESTATION_URL": env[
                                f"NARWHAL_NODE_{n}_ATTESTATION_URL"
                            ]
                            for n in (1, 2)
                        }
                    )
                write_environment(directory / f".env.{role}", values)
                if role.startswith("engine-"):
                    launch = {"gpu_visibility_env": "CUDA_VISIBLE_DEVICES"}
                    write_private(
                        directory / f"engine-launch.{role}.json", json.dumps(launch).encode()
                    )
            if {"router", "standby-router"} & set(host.roles):
                write_private(
                    directory / "fleet.local.json", Path(env["NARWHAL_FLEET"]).read_bytes()
                )
        self.package_dir = output

    def copy(self, ssh: Any, host: Host, directory: Path, remote_dir: str, helpers: Any) -> None:
        assert directory == self.package_dir / host.id, directory  # type: ignore[operator]
        self.calls[f"images[{host.id}]"] += 1

    def pull(self, host: Host, script: str) -> str:
        """Run the images stage's pull on `host`: each image it lacks arrives by its reference."""
        present = self.present.setdefault(host.id, {})
        lines = [f"narwhal-platform {PLATFORM}"]
        for name, reference in re.findall(r"^find (\S+) (\S+)$", script, re.M):
            if reference not in present:
                self.pulled.append((host.id, name))
                digest = reference.rsplit("@", 1)[1]
                present[reference] = self.foreign.get(reference, digest)
            lines.append(f"narwhal-image {name} {present[reference]}")
        return "\n".join(lines)

    def held(self, host: Host, script: str) -> str:
        """Read the release images `host` holds without pulling any, and return each image's ID."""
        present = self.present.get(host.id, {})
        lines = [f"narwhal-platform {PLATFORM}"]
        for name, reference in re.findall(r"^find (\S+) (\S+)$", script, re.M):
            assert "docker pull" not in script, script
            if reference in present:
                lines.append(f"narwhal-image {name} {present[reference]}")
        return "\n".join(lines)

    def listed(self, host: Host, script: str) -> str:
        """Return the live check of a host's images: each recorded ID, or `missing`."""
        held = set(self.present.get(host.id, {}).values())
        ids = shlex.split(script.split("for id in ", 1)[1].split("; do", 1)[0])
        return "\n".join(image if image in held else "missing" for image in ids)

    def in_image(self, container: remote.Container, script: str) -> str:
        """Return the script alone from the host image's wrapper.

        The stubbed hosts see through the wrapper.
        """
        self.containers_run.append(container)
        return script

    def supervised_argv(
        self,
        container: remote.Container,
        name: str,
        run_id: str,
        argv: Any,
        home: str,
        environment_file: str,
        stop_timeout_s: int,
    ) -> tuple[str, ...]:
        """Return `argv` alone, as the stubbed Docker sees a supervised process's command."""
        self.unit_containers[name] = container
        return tuple(argv)

    def derive(self, launch_config, layouts, transfers, package, out) -> dict:
        self.calls["cache-groups"] += 1
        for path in layouts.values():
            json.loads(Path(path).read_text())
        groups = [
            {"id": "group-1", "representative": "engine-1", "roles": ["engine-1", "engine-2"]}
        ]
        document = {"groups": groups}
        write_private(out / "cache-groups.json", json.dumps(document).encode())
        return document

    def load_fabric(self, hosts, manifest, run, env, groups) -> _Plan:
        return _Plan(hosts, json.loads(Path(groups).read_text())["groups"])

    def group_budget(self, plan, ssh, group, directory: Path) -> dict:
        self.calls[f"fabric-budget[{group.name}]"] += 1
        directory.mkdir(mode=0o700, parents=True)
        write_private(directory / "budget.json", b'{"required_gbps": 1.0}')
        return {"required_gbps": 1.0}

    def qualify_edge(self, plan, ssh, edge, budgets, directory: Path, retained=None, results=None):
        self.calls[f"fabric-edge[{edge.name}]"] += 1
        directory.mkdir(mode=0o700, parents=True)
        write_private(directory / "evidence.json", b"{}")
        return [
            {
                "sample": "a-to-b",
                "link_sha256": self.route(edge.name),
                "measured_gbps": 90.0,
                "roles": {"engine-1": {"required_gbps": 1.0, "passed": True}},
            }
        ]

    def route(self, edge: str) -> str:
        return self.routes.setdefault(edge, "route-1")

    def observe(self, plan, ssh, edge) -> list[_Observation]:
        return [_Observation(_Sample("a-to-b"), self.route(edge.name))]

    # Host steps.

    def step(self, ssh: Any, step: remote.Step, directory: Path) -> str:
        stage, role = step.stage, step.role
        self.steps[step.operation] = step
        self.calls[f"{stage}[{role}]" if role and role.startswith("engine-") else stage] += 1
        if self.fail_stage == stage:
            raise remote.StepFailed(
                step.host.id, step.operation, self.fail_status, "stubbed failure", directory
            )
        files: dict[str, bytes] = {}
        if stage == "engine-inspect":
            assert role is not None
            sidecar = f"-sidecar-{role.split('-')[1]}"
            if role in self.containers or any(u.endswith(sidecar) for u in self.units):
                raise remote.StepFailed(
                    step.host.id, step.operation, 1, "ports: the engine port is in use", directory
                )
            files["inspection/host-inspection.json"] = b'{"passed": true}'
        elif stage == "engine-prepare":
            files["launch.json"] = json.dumps({"role": role, "nonce": uuid.uuid4().hex}).encode()
        elif stage == "engine-check":
            files["checked.json"] = json.dumps(
                {"plan": "checked", "prefix_caching": self.prefix_caching}
            ).encode()
        elif stage == "engine-start":
            assert role is not None
            cid = uuid.uuid4().hex
            started = f"2026-01-01T00:00:{sum(self.calls.values()):04d}Z"
            launch = re.search(r"start --run (\S+) --ready-seconds", step.command)
            assert launch is not None
            # A failed start keeps the container's output through the redacting reader.
            assert f"narwhal-engine logs --run {launch.group(1)} " in step.on_failure
            assert "docker logs" not in step.on_failure, step.on_failure
            if "--replace-unrecorded" in step.command:
                self.replace_unrecorded(role, launch.group(1))
            if launch.group(1) in self.used or launch.group(1) in self.strays:
                raise remote.StepFailed(
                    step.host.id, step.operation, 1, "launch already has a container", directory
                )
            point = self.interrupt_start.pop(role, None)
            if point == "before create":
                raise KeyboardInterrupt
            if point == "created":
                self.strays[launch.group(1)] = cid
                raise KeyboardInterrupt
            self.containers[role] = (cid, started)
            self.started_from[role] = launch.group(1)
            self.used[launch.group(1)] = cid
            if point == "recorded":
                raise KeyboardInterrupt
            files["container.id"] = cid.encode()
            files["container-start.json"] = json.dumps(
                {"container_id": cid, "started_at": started}
            ).encode()
        elif stage == "load-balancer":
            cid = uuid.uuid4().hex
            started = f"2026-01-01T00:00:{sum(self.calls.values()):04d}Z"
            self.containers["load-balancer"] = (cid, started)
            self.balancer_of = (step.host.id, step.remote_dir.rsplit("/", 1)[-1])
            return f"{cid} {started}"
        elif stage == "monitoring":
            self.monitoring_up = True
            self.monitoring_of = (step.host.id, step.remote_dir.rsplit("/", 1)[-1])
            self.monitoring_command = step.command
            return "prometheus ready at http://127.0.0.1:9090 (abc, prom/prometheus)"
        elif stage == "engine-probe":
            files["probe/probe.json"] = b"{}"
        elif stage == "cache-capture":
            # The layout names the launch plan it was captured from, which each launch directory
            # changes. The geometry stays.
            launch = re.search(r"--run (\S+)", step.command)
            plan = hashlib.sha256(launch.group(1).encode() if launch else b"").hexdigest()
            layout = {"plan_sha256": plan, "ranks": [{"kv_cache_layout": self.kv_layout}]}
            if launch:
                self.evidence.setdefault(launch.group(1), []).append("cache-layout.json")
            files["cache-layout.json"] = json.dumps(layout).encode()
        elif stage == "attest-capture":
            if "published" in step.operation:
                launch = {"role": role}
                files["attestation/engine-attestation.json"] = json.dumps(
                    {"launch": launch}
                ).encode()
            else:
                files["published-attestation.json"] = b"{}"
        elif stage == "sidecar-verify":
            files["check/attestation.json"] = b"{}"
        elif stage == "finalize-fleet":
            fleet = json.loads((self.package_dir / "node-1" / "fleet.local.json").read_text())  # type: ignore[operator]
            fleet["engine_contract"] = {"engine": "contract"}
            files["host/fleet.json"] = json.dumps(fleet).encode()
        elif stage in ("profile", "calibrate", "preflight"):
            work = str(directory.relative_to(self.run_directory))
            uploaded = next(
                (data for target, data in self.uploads.items() if f"{work}/fleet.json" in target),
                b"{}",
            )
            files["host/fleet.json"] = uploaded
            if stage == "profile":
                rows = [
                    {
                        "iid": f"n{n}",
                        "prefill_min_tokens": 256,
                        "prefill_max_tokens": 2048,
                        "decode_min_output_tokens": 16,
                        "decode_max_output_tokens": 256,
                        "decode_max_kv_tokens": 65536,
                    }
                    for n in (1, 2)
                ]
                # Each attempt's store differs, as a new sweep's measurements do.
                store = {"profiles": rows, "attempt": directory.name}
                files["host/profiles.json"] = json.dumps(store).encode()
                files["host/profiles.samples.json"] = b"{}"
            elif stage == "calibrate":
                files["host/first-token-calibration.json"] = b'{"candidate_deadline_s": 1.5}'
            else:
                files["host/preflight-evidence.json"] = b"{}"
        elif stage == "trial":
            self.calls["ring"] += 1
            assert "--ring" in step.command, step.command
            files["host/ring.json"] = b'{"status": "success"}'
        remote.write(directory, files)
        return ""

    def launch_of(self, role: str, record: dict) -> str:
        """Return the host path of the launch directory `role`'s last `engine-prepare` wrote."""
        return record["stages"][f"engine-prepare[{role}]"]["products"]["launch"]["directory"]

    def replace_unrecorded(self, role: str, launch: str) -> None:
        """Run `narwhal-engine start --replace-unrecorded` for `launch`.

        It removes the containers an unrecorded start left and sets the start records aside.
        """
        assert not self.evidence.get(launch), f"{launch} holds {self.evidence[launch]}"
        self.calls[f"replace unrecorded {role}"] += 1
        stray = self.strays.pop(launch, None)
        if stray is not None:
            self.removed.append(stray)
        cid = self.used.pop(launch, None)
        if cid is None:
            return
        if self.containers.get(role, ("",))[0] == cid:
            del self.containers[role]
        self.exited.pop(cid, None)
        self.removed.append(cid)

    def upload(self, ssh: Any, host: Host, stage: str, source: Path, target: str) -> None:
        # As the real SSH does, a remote command of a stage takes that stage's time limit.
        stage_limit({}, stage)
        self.calls[f"upload {stage}"] += 1
        self.uploads[target] = source.read_bytes()

    # The capacity trial's load client, router samples and Prometheus.

    def load_client(self, argv: list[str], log: Path, limit: float) -> int:
        """Stand in for the load client.

        `prepare` writes a workload. `run` offers it to the router that controls the fleet, which
        journals and counts each offer and its warmup.
        """
        stage_limit({}, "trial")
        self.load_argv.append(list(argv))
        assert self.open_forwards, "the load client ran without the forwards"
        command, options = argv[3], dict(zip(argv[4::2], argv[5::2], strict=False))
        assert options["--base"] == "http://localhost", options
        out = Path(options["--out"])
        out.mkdir(mode=0o700)
        if command == "prepare":
            workload = {"schema": 1, "model": "served-model", "token_pool": [1, 2]}
            write_private(out / "workload.json", json.dumps(workload).encode())
            return 0
        run_id = uuid.uuid4().hex
        # The load balancer forwards only the serving routes, so the drain reads of `run` go
        # to the router that controls the fleet, through its own forward.
        _, through = self._forwarded(options["--unix-socket"])
        if through not in _ROUTER_HOSTS:
            assert "--state-socket" in options, "the drain reads would reach the load balancer"
            _, state = self._forwarded(options["--state-socket"])
            assert _ROUTER_HOSTS[state] == self.active_router, (state, self.active_router)
        rate = options["--rate"]
        requests = int(options["--requests"])
        write_private(out / "manifest.json", json.dumps({"run_id": run_id}).encode())
        rows = [
            {"client_rid": f"{run_id}-{n}", "sent": True, "outcome": "completed"}
            for n in range(requests)
        ]
        warmup = {"client_rid": f"{run_id}-warmup", "sent": True, "outcome": "completed"}
        write_private(out / "warmup.json", json.dumps(warmup).encode())
        write_private(out / "requests.jsonl", "".join(json.dumps(r) + "\n" for r in rows).encode())
        journal = self.journals.setdefault(self.active_router, [])
        offered = [warmup, *rows]
        for row in offered[self.lost_rows :]:
            journal.append({"client_rid": row["client_rid"], "terminal": "completed", "run": "j1"})
        counters = self.counters.setdefault(self.active_router, Counter())
        counters["narwhal_offered_total"] += len(offered)
        counters["narwhal_served_total"] += len(offered)
        code = self.client_exit.get(rate, 0)
        within = requests if code == 0 else requests // 2
        summary = {
            "offered": requests,
            "within_candidate_limits": within,
            "attainment": within / requests,
            "required_attainment": float(options["--attainment"]),
            "client_schedule_valid": True,
            "ttft_s": {"p50": 0.5, "p95": 0.8, "p99": 0.9},
            "tpot_s": {"p50": 0.02, "p95": 0.03, "p99": 0.04},
        }
        write_private(out / "summary.json", json.dumps(summary).encode())
        if failover := self.failover_after.pop(rate, None):
            self.active_router, self.epoch = failover
        if self.forward_exits_after == f"rate-{rate}":
            self.forward_alive = False
        return code

    def _forwarded(self, socket: str | Path) -> tuple[str, str]:
        """Return the host and the address that a forward's socket reaches."""
        for host, sockets in self.forwards:
            for path, address, remote_port in sockets.values():
                if Path(socket) == path:
                    return host, f"{address}:{remote_port}"
        raise AssertionError(f"{socket} is not a forwarded socket")

    def router_sample(self, socket: Path, router: str) -> dict:
        assert self.open_forwards, "the stage sampled a router without the forwards"
        _, origin = self._forwarded(socket)
        host = _ROUTER_HOSTS[origin]
        assert host == router, (host, router)
        counters = self.counters.setdefault(host, Counter())
        names = (
            "narwhal_offered_total",
            "narwhal_served_total",
            "narwhal_failed_total",
            "narwhal_refused_total",
            "narwhal_rejected_total",
            "narwhal_expired_total",
            "narwhal_invalid_requests_total",
            "narwhal_cancelled_total",
        )
        metrics = "".join(f"{name} {counters[name]}\n" for name in names)
        self.calls[f"sample {host}"] += 1
        return {
            "at": f"2026-01-01T00:00:{self.calls[f'sample {host}']:02d}Z",
            "monotonic": float(sum(self.calls.values())),
            "router": router,
            "errors": {},
            "state": {
                "journal_run": "j1" if host == self.active_router else f"j-{host}",
                "ha": self._ha(host),
            },
            "router_metrics": metrics,
            "journal_run_after": "j1" if host == self.active_router else f"j-{host}",
            "ha_after": self._ha(host),
        }

    def _ha(self, host: str) -> dict:
        role = "active" if host == self.active_router else "standby"
        return {"role": role, "epoch": self.epoch, "holder": f"{self.active_router}-{self.epoch}"}

    @contextlib.contextmanager
    def prometheus(self, socket: Path) -> Iterator[Any]:
        host, address = self._forwarded(socket)
        assert (host, address) == ("node-1", "127.0.0.1:9090"), (host, address)
        self.prometheus_open += 1

        def query(expression: str) -> list[dict]:
            assert self.prometheus_open > self.prometheus_closed
            # The stage runs the checks in their listed order.
            series = deploy.capacity.SERIES[len(self.queries) % len(deploy.capacity.SERIES)]
            self.queries.append(expression)
            values = {"iid": ("n1", "n2"), "role": ("prefill", "decode"), None: ("",)}
            return [
                {"metric": {series.per: value} if series.per else {}, "value": [0, "1"]}
                for value in values[series.per]
                if (series.name, value) not in self.missing_series
            ]

        try:
            yield query
        finally:
            self.prometheus_closed += 1

    def prometheus_started(self, socket: Path) -> float:
        host, address = self._forwarded(socket)
        assert (host, address) == ("node-1", "127.0.0.1:9090"), (host, address)
        return self.prometheus_start

    # The SSH calls stages make directly.

    def ssh(self, env: Any, logs: Path) -> _SSH:
        return _SSH(self, logs)

    def restart_unit(self, name: str) -> None:
        """Restart a container as Docker's restart policy does after its process fails.

        The restart is a new start of the same container.
        """
        unit = next(unit for unit in self.units if unit.endswith(f"-{name}"))
        container_id, _, restarts = self.units[unit]
        self.units[unit] = (container_id, uuid.uuid4().hex, restarts + 1)

    # The container supervisor of each host.

    def supervisor(self, ssh: Any, host: Host, stage: str, run_id: str) -> _Units:
        return _Units(self, run_id, host.id)

    @contextlib.contextmanager
    def patched(self) -> Iterator[None]:
        with contextlib.ExitStack() as stack:
            targets = (
                (deploy.discovery, "discover", self.discover),
                (deploy.images, "write_roles", self.write_roles),
                (deploy.images, "copy", self.copy),
                (deploy.images, "helper_names", lambda env: []),
                (deploy.release_manifest, "resolve", lambda document, **_: self.release),
                (deploy.remote, "in_image", self.in_image),
                (deploy.remote, "supervised_argv", self.supervised_argv),
                (deploy.cache_groups, "derive", self.derive),
                (deploy.fabric, "load", self.load_fabric),
                (deploy.fabric, "group_budget", self.group_budget),
                (deploy.fabric, "qualify_edge", self.qualify_edge),
                (deploy.fabric, "observe", self.observe),
                (deploy.remote, "run", self.step),
                (deploy.remote, "upload", self.upload),
                (deploy.remote, "replace", self.upload),
                (deploy, "SSH", self.ssh),
                (deploy_cli, "SSH", self.ssh),
                (deploy, "load_hosts", lambda path, env: deploy.discovery.derive_hosts(env)),
                (deploy.Deployment, "supervisor", lambda _, *args: self.supervisor(*args)),
                (deploy.supervision, "check_docker_host", lambda runner: []),
                (deploy.AttestationDocument, "load", _document),
                (deploy, "_load_client", self.load_client),
                (deploy.capacity, "sample_router", self.router_sample),
                (deploy.capacity, "prometheus_at", self.prometheus),
                (deploy.capacity, "prometheus_started", self.prometheus_started),
                (deploy, "launch_digest", lambda contract, launch: json.dumps(launch)),
            )
            for owner, name, value in targets:
                stack.enter_context(patch.object(owner, name, value))
            yield


@dataclass
class _Document:
    launch: dict
    contract: Any


class _Contract:
    def fields(self) -> dict:
        return {"engine": "contract"}


def _document(path: Path) -> _Document:
    return _Document(json.loads(Path(path).read_text())["launch"], _Contract())


def inspection(gpus: int, fabric: str, interface: str = "ib0") -> dict:
    """Return what the topology probe reports for a host with `gpus` GPUs.

    The host has one ACTIVE InfiniBand HCA port on `interface` at `fabric`.
    """
    return {
        "hostname": "synthetic",
        "runtime": "cuda",
        "gpus": [{"id": str(i), "name": "GPU", "device": f"/dev/gpu{i}"} for i in range(gpus)],
        "gpu_error": None,
        "gpu_devices": True,
        "interfaces": [
            {"ifname": "eth0", "addr_info": [{"local": "192.0.2.10", "scope": "global"}]},
            {"ifname": interface, "addr_info": [{"local": fabric, "scope": "global"}]},
        ],
        "routes": [{"dst": "default", "dev": "eth0"}],
        "hcas": [
            {
                "device": "hca0",
                "port": 1,
                "state": "4: ACTIVE",
                "link_layer": "InfiniBand",
                "verbs": "/dev/infiniband/uverbs0",
                "netdevs": [interface],
                "gids": [],
            }
        ],
        "model": None,
    }


class _SSH:
    def __init__(self, fleet: Fleet, logs: Path) -> None:
        self.fleet = fleet
        self.logs = logs

    def log(self, host: Host) -> Path:
        return self.logs / f"{host.id}.log"

    @contextlib.contextmanager
    def forward(self, host: Host, stage: str, ports: dict[str, tuple[str, int]]) -> Iterator[Any]:
        stage_limit({}, stage)
        sockets = {name: self.logs / f"{host.id}-{name}.sock" for name in ports}
        self.fleet.forwards.append(
            (host.id, {name: (sockets[name], *ports[name]) for name in ports})
        )
        self.fleet.open_forwards += 1
        fleet = self.fleet

        class Held:
            def __init__(self) -> None:
                self.sockets = sockets

            def check(self) -> None:
                if not fleet.forward_alive:
                    raise RemoteError(host.id, stage, "forward", self_log, ": ssh exited 255")

        self_log = self.log(host)
        try:
            yield Held()
        finally:
            self.fleet.open_forwards -= 1

    def run(self, host: Host, stage: str, operation: str, script: str, payload=None, reason=None):
        fleet = self.fleet
        if fleet.interrupt_at == operation:
            fleet.interrupt_at = None
            raise KeyboardInterrupt
        if operation == "management access":
            return host.id
        if operation == "pull the release images":
            return fleet.pull(host, script)
        if operation == "read the release images":
            return fleet.listed(host, script)
        if operation == "read the release's host image":
            return fleet.held(host, script)
        if operation == listen_ports.OPERATION:
            fleet.host_scripts[host.id] = script
            returned = {
                "info": b'["name=seccomp,profile=builtin"]',
                "info.err": b"",
                "info.status": b"0\n",
                "listeners": fleet.listening.get(host.id, "").encode(),
                "containers": "".join(
                    json.dumps(c) + "\n" for c in fleet.running.get(host.id, [])
                ).encode(),
                "inspect": json.dumps(fleet.host_network.get(host.id, [])).encode(),
                **fleet.host_files.get(host.id, {}),
            }
            return "\n".join(
                f"{remote.FILE}{name} {base64.b64encode(data).decode()}"
                for name, data in returned.items()
            )
        if operation == "inspect GPUs, interfaces and HCAs":
            fleet.calls[operation] += 1
            if host.id in fleet.uninspectable:
                cause = ": could not select device driver with capabilities: [[gpu]]"
                raise RemoteError(host.id, stage, operation, self.log(host), cause)
            # A host no test describes has a GPU for each engine it runs, as the stubbed
            # `discover` reports one for each role, and the fleet's fabric interface.
            number = int(host.id.rsplit("-", 1)[1])
            engines = sum(role.startswith("engine-") for role in host.roles)
            default = inspection(max(1, engines), f"198.51.100.{number}", "fabric0")
            return json.dumps(fleet.inspected.get(host.id, default))
        if operation == "read the installed fleet":
            assert fleet.package_dir is not None
            data = (fleet.package_dir / host.id / "fleet.local.json").read_bytes()
            return f"{hashlib.sha256(data).hexdigest()}  runs/deployment/fleet.json"
        if operation == "read the launch directory's container":
            match = re.search(r"cat (\S+)/container\.id", script)
            assert match is not None, script
            launch = match.group(1)
            # As the host's shell prints it: the ID, after a label when the script asks for
            # one, then each record of a later stage that the script names.
            cid = fleet.used.get(launch, "")
            labelled = 'printf "container %s' in script
            used = [
                f"used {name}" for name in fleet.evidence.get(launch, []) if f" {name}" in script
            ]
            return "\n".join([f"container {cid}" if labelled else cid, *used])
        if operation == "remove the container an unrecorded start left":
            fleet.calls["removed unrecorded"] += 1
            for role, (cid, _) in list(fleet.containers.items()):
                if cid in script:
                    del fleet.containers[role]
                    fleet.removed.append(cid)
            return ""
        if operation.startswith("remove the run's ") and operation.endswith(" containers"):
            # Every container a launch directory of the role started: the exited ones, those
            # an interrupted start created, and one an unrecorded start left running.
            role = operation.split()[3]
            assert f"stages/engine-prepare/{role}/attempt-*/launch;" in script, script
            assert "label=io.narwhal.launch=$owner" in script, script
            lines = []
            for cid in [cid for cid, owner in fleet.exited.items() if owner == role]:
                del fleet.exited[cid]
                lines.append(f"false {cid}")
            strays = [launch for launch in fleet.strays if f"/{role}/" in launch]
            lines.extend(f"false {fleet.strays.pop(launch)}" for launch in strays)
            cid, _ = fleet.containers.get(role, ("", ""))
            if cid in fleet.used.values():
                del fleet.containers[role]
                lines.append(f"true {cid}")
            fleet.removed += [line.split()[1] for line in lines]
            return "\n".join(lines)
        if operation.startswith("list the run's engine-") and operation.endswith(" containers"):
            # As the removal above finds them, and left in place.
            role = operation.split()[3]
            assert "docker rm" not in script, script
            lines = [f"false {cid}" for cid, owner in fleet.exited.items() if owner == role]
            lines += [
                f"false {cid}" for launch, cid in fleet.strays.items() if f"/{role}/" in launch
            ]
            cid, _ = fleet.containers.get(role, ("", ""))
            if cid in fleet.used.values():
                lines.append(f"true {cid}")
            return "\n".join(lines)
        if operation.startswith("remove ") and operation.endswith(" container"):
            for role, (cid, _) in list(fleet.containers.items()):
                if cid in script:
                    del fleet.containers[role]
                    fleet.removed.append(cid)
                    return "running"
            for cid in list(fleet.exited):
                if cid in script:
                    del fleet.exited[cid]
                    fleet.removed.append(cid)
                    return "stopped"
            return "gone"
        if operation == "home directory":
            return "/home/deploy"
        if operation == "read the engine container":
            for cid, started in fleet.containers.values():
                if cid in script:
                    return f"true {started}"
            return "gone"
        if operation.startswith("check the engine-") and operation.endswith(" launch"):
            role = operation.split()[2]
            launch = re.search(r"test -f (\S+)/launch\.json", script)
            assert launch is not None
            local = self._local(launch.group(1)) / "launch.json"
            lines = [hashlib.sha256(local.read_bytes()).hexdigest()]
            cid = fleet.used.get(launch.group(1))
            if cid is None:
                return "\n".join([*lines, "unstarted"])
            if 'echo "container $cid"' in script:
                lines.append(f"container {cid}")
            state = fleet.containers.get(role)
            if state is None or state[0] != cid:
                return "\n".join([*lines, "gone", "{}"])
            return "\n".join([*lines, f"true {state[1]}", json.dumps({"started_at": state[1]})])
        if operation == "readmit restarted engines":
            engines = script.split("readmit", 1)[1].split()[2:]
            fleet.readmitted.append([part.strip("'") for part in engines])
            fleet.readmissions.append(script)
            return _file("readmission.json", b"{}")
        if operation == "check the router":
            return "\n".join(_file(name, b"{}") for name in ("health.json", "ready.json"))
        if operation in (
            "ask whether the standby holds the lease",
            "ask whether the router controls the fleet",
        ):
            return "200" if _router_host(script) == fleet.active_router else "503"
        if operation == "measure the router overhead":
            fleet.calls[operation] += 1
            fleet.measured.append(script)
            measured = {
                "overhead_seconds": 0.01,
                "requests": 320,
                "rounds": [{"overhead_seconds": 0.01, "requests": 64}] * 5,
                "problem": fleet.overhead_problem,
            }
            return _file("overhead.json", json.dumps(measured).encode())
        if operation == "read the witness lease":
            fleet.calls[operation] += 1
            assert script.endswith(f"host_http witness {fleet.witness_url()}"), script
            assert ". ./runs/deployment/.env." in script, script
            if host.id in fleet.witness_unreachable:
                raise RemoteError(host.id, stage, operation, self.log(host), ": HTTP 0")
            holder = fleet.lease_holder()
            return json.dumps(
                {
                    "holder": f"{holder}:token" if holder else None,
                    "epoch": 1 if holder else 0,
                    "expires_at": 1005.0 if holder else 1000.0,
                    "now": 1000.0,
                    "hold_s": fleet.witness_hold,
                }
            )
        if operation == "read the pair's lease":
            fleet.calls[operation] += 1
            assert script.endswith(f"host_http witness {fleet.witness_url()}"), script
            hold, fleet.witness_hold = fleet.witness_hold, 0.0
            holder = fleet.lease_holder()
            if holder is None and fleet.lease_expired_ago is not None:
                expires = 1000.0 - fleet.lease_expired_ago
                return json.dumps(
                    {
                        "holder": f"{fleet.active_router}:old",
                        "epoch": 2,
                        "expires_at": expires,
                        "now": 1000.0,
                        "hold_s": hold,
                    }
                )
            return json.dumps(
                {
                    "holder": f"{holder}:token" if holder else None,
                    "epoch": 1 if holder else 0,
                    "expires_at": 1005.0 if holder else 1000.0,
                    "now": 1000.0,
                    "hold_s": hold,
                }
            )
        if operation == "read the router journal":
            run_id = shlex.split(script.split("grep -F -- ", 1)[1])[0]
            rows = fleet.journals.get(host.id, [])
            return "\n".join(json.dumps(row) for row in rows if run_id in row["client_rid"])
        if operation == "ask which router controls the fleet":
            return "200" if _router_host(script) == fleet.active_router else "503"
        if operation == "read the monitoring containers":
            if "docker ps" in script:
                fleet.monitoring_listing = script
                return "p1 prometheus\ng1 grafana\nr1 renderer"
            if not fleet.monitoring_up:
                return ""
            return "\n".join(
                str(cid not in fleet.monitoring_exited).lower() for cid in ("p1", "g1", "r1")
            )
        if operation == "list the run's containers":
            # As `docker ps` prints them: the containers that carry the run's label, then,
            # when the script asks, every Compose container with its working directory.
            label = re.search(r"label=io\.narwhal\.run=(\w+) ", script)
            assert label is not None, script
            run_id = label.group(1)
            lines = [
                f"run {name} {'exited' if unit in fleet.units_exited else 'running'} {held[0]}"
                for unit, held in fleet.units.items()
                for owner, name in [unit.split(":", 1)]
                if owner == host.id and name.startswith(f"narwhal-{run_id}-")
            ]
            if "load-balancer" in fleet.containers and fleet.balancer_of == (host.id, run_id):
                cid = fleet.containers["load-balancer"][0]
                lines.append(f"run narwhal-{run_id}-load-balancer running {cid}")
            if "com.docker.compose.project.working_dir" in script:
                where, stack_run = fleet.monitoring_of
                lines += [
                    f"stack {service} {'exited' if cid in fleet.monitoring_exited else 'running'} "
                    f"{cid} /home/deploy/Narwhal-deploy/{stack_run}/runs/observability"
                    for cid, service in _STACK
                    if fleet.monitoring_up and where == host.id
                ]
            return "\n".join(lines)
        if operation == "remove the unrecorded monitoring containers":
            fleet.removed += [cid for cid, _ in _STACK if cid in script]
            fleet.monitoring_up = False
            fleet.monitoring_exited = set()
            return ""
        if operation == "remove the monitoring containers":
            removed = []
            if fleet.monitoring_up:
                removed = [
                    f"{str(cid not in fleet.monitoring_exited).lower()} {cid}"
                    for cid in ("p1", "g1", "r1")
                    if cid in script
                ]
            fleet.monitoring_up = False
            fleet.monitoring_exited = set()
            return "\n".join(removed)
        if operation.startswith("verify the restarted"):
            fleet.verified.append(operation)
            if fleet.fail_verify:
                raise RemoteError(host.id, stage, operation, self.log(host), ": stubbed")
        return ""

    def _local(self, remote_path: str) -> Path:
        """Return the workstation attempt directory of a host directory under runs/deploy/."""
        parts = Path(remote_path).parts
        return self.fleet.run_directory / Path(*parts[3:-1])


# The monitoring stack's containers, by ID, with their Compose services.
_STACK = (("p1", "prometheus"), ("g1", "grafana"), ("r1", "renderer"))
# Each router host's router origin in `environment`.
_ROUTER_HOSTS = {"10.0.0.1:8000": "node-1", "10.0.0.2:8000": "node-2"}


def _router_host(script: str) -> str:
    """Return the host whose router a status script asks about."""
    return next((host for origin, host in _ROUTER_HOSTS.items() if origin in script), "")


class _Units(Supervisor[DockerContainer]):
    """Containers that run until the test stops or restarts them, keyed by host and name."""

    def __init__(self, fleet: Fleet, run_id: str, host: str) -> None:
        self.fleet = fleet
        self.run_id = run_id
        self.host = host
        self.runner = None

    def name(self, name: str) -> str:
        return f"narwhal-{self.run_id}-{name}"

    def unit(self, name: str) -> str:
        return f"{self.host}:{self.name(name)}"

    def start(
        self, spec: supervision.ProcessSpec, *, environment_file: str = ""
    ) -> DockerContainer:
        unit = self.unit(spec.name)
        if self.fleet.units.pop(unit, None) is not None:
            # The stop and the start are one host command: nothing runs in between.
            self.fleet.calls[f"replace {spec.name}"] += 1
        if spec.name == "router":
            others = sorted(
                name.split(":", 1)[0]
                for name in self.fleet.units
                if name.endswith("-router") and not name.startswith(f"{self.host}:")
            )
            self.fleet.router_starts.append((self.host, tuple(others)))
        self.fleet.units[unit] = (uuid.uuid4().hex * 2, uuid.uuid4().hex, 0)
        self.fleet.calls[f"start {spec.name}"] += 1
        self.fleet.argv[spec.name] = list(spec.argv)
        self.fleet.argv[f"{self.host}:{spec.name}"] = list(spec.argv)
        self.fleet.stop_timeouts[spec.name] = spec.stop_timeout_s
        return self._identity(unit)

    def _identity(self, unit: str) -> DockerContainer:
        container_id, started_at, restarts = self.fleet.units[unit]
        return DockerContainer(
            unit.split(":", 1)[1], container_id, "sha256:" + "2" * 64, started_at, restarts
        )

    def _key(self, recorded: DockerContainer) -> str:
        """Return this host's container of the name, or the recorded one wherever it runs.

        A host that merged into another, as an engine moved between hosts leaves, counts as that
        host.
        """
        unit = f"{self.host}:{recorded.container}"
        if unit in self.fleet.units:
            return unit
        return next(
            (key for key, held in self.fleet.units.items() if held[0] == recorded.container_id),
            unit,
        )

    def check(self, recorded: DockerContainer) -> Observation[DockerContainer]:
        unit = self._key(recorded)
        if unit not in self.fleet.units:
            return Observation("stopped", f"no container {recorded.container} exists", gone=True)
        container_id, started_at, _ = self.fleet.units[unit]
        if container_id != recorded.container_id:
            return Observation("mismatch", "another start")
        if started_at == recorded.started_at:
            return Observation("running", "running", recorded)
        return Observation("restarted", "restarted", self._identity(unit))

    def _terminate(self, recorded: DockerContainer) -> None:
        unit = self._key(recorded)
        self.fleet.units.pop(unit, None)
        self.fleet.calls[f"stop {unit}"] += 1

    def discard(self, name: str) -> bool:
        if name == "load-balancer" and self.fleet.balancer_of == (self.host, self.run_id):
            return self.fleet.containers.pop("load-balancer", None) is not None
        self.fleet.units_exited.discard(self.unit(name))
        return self.fleet.units.pop(self.unit(name), None) is not None
