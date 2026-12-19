"""SSH deployment of a fleet: stage actions, hosts and remote commands."""

from __future__ import annotations

import json
import posixpath
import re
import shlex
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from narwhal import provenance
from narwhal.files import digest as file_digest
from narwhal.files import write_private

from ... import remote
from ...capacity import cache_groups, fabric
from ...launch_engine.accelerators import nvidia_gpus, nvlink_matrix_peers
from ...pipeline import progress, target_stages
from ...pipeline.commands import RemoteError, RemoteTimeout
from ...pipeline.deploy_graph import (
    DEPLOY_GRAPH,
    EDGE,
    ENGINE,
    GROUP,
    HOST,
    ROUTER,
    ROUTER_PAIR,
)
from ...pipeline.run_record import PASSED, key
from ...pipeline.runner.context import StageContext
from ...pipeline.runner.contract import Input, Unobserved, check_directory, check_source
from ...pipeline.runner.runner import Runner
from ...provision import discovery, images
from ...provision.reuse import Read, host_fingerprint
from ...remote import Container, ImageShell
from ...spec import release_manifest, topology
from ...spec.hosts import ROUTER_ROLES, SSH, Host, load_hosts, parallel
from ...spec.inputs import (
    node_number,
    settings,
)
from ...spec.role_env import read_environment
from .. import trial as capacity
from ..inputs import DESTINATIONS, pair, paired, placed
from ..inputs import inputs as inputs
from . import (
    engines,
    frontends,
    measurement,
    preparation,
    routers,
    status,
    supervised,
    teardown,
    trial_run,
)

CONCURRENCY = 8
HEALTH_SECONDS = 60
READY_SECONDS = 180


LAST_STAGE = "monitoring"


def or_fail(command: str, message: str) -> str:
    """Shell command that fails with a message when the given command fails."""
    return f"{{ {command} || fail {shlex.quote(message)}; }}"


def _pause(seconds: float) -> None:
    time.sleep(seconds)


class Unpassed(ValueError):
    """A stage that has not passed in the run directory."""

    pass


class Uninspected(ValueError):
    """Reason that plan could not inspect the engine hosts."""

    pass


def planned_topology(
    env: Mapping[str, str], ssh: SSH, manifest: release_manifest.Manifest
) -> topology.Derived:
    """Topology that discover would derive, read from the engine hosts in the host image."""
    hosts = discovery.derive_hosts(env)
    engine_hosts = [host for host in hosts if any(r.startswith("engine-") for r in host.roles)]
    wanted = {release_manifest.HOST: manifest.images[release_manifest.HOST]}
    script = images.pull_script(wanted, pull=False)

    def held(host: Host) -> str:
        output = ssh.run(host, "access", "read the release's host image", script)
        platform, found = images.found_images(output)
        if release_manifest.HOST not in found:
            raise Uninspected(
                f"{host.id} does not hold the release's host image yet, which init and the "
                "images stage pull"
            )
        images.check(host, platform, found, wanted)
        return found[release_manifest.HOST]

    ids = {host.id: found for host, found in parallel(ssh, held, engine_hosts, 6)}
    shell = ImageShell(ssh, lambda host: Container(ids[host.id], images.DEPLOY_ROOT, gpus="auto"))
    return discovery.derive_topology(env, hosts, shell)


# The two nvidia-smi outputs that discovery reads in the host image. Like discovery, the script
# accepts a matrix that nvidia-smi cannot print.
GPU_TOPOLOGY = (
    "nvidia-smi --query-gpu=index,name,uuid,pci.bus_id --format=csv,noheader && printf '\\0' "
    "&& { nvidia-smi topo -p2p n 2> /dev/null || true; }"
)
TRANSPORT = re.compile(r"NARWHAL_(NODE_[0-9]+_)?TRANSFER_TRANSPORT")


def nvidia_smi_topology(
    env: Mapping[str, str], ssh: SSH, hosts: Sequence[Host]
) -> topology.Derived:
    """Engine topology that plan derives without the host image, from nvidia-smi on the hosts."""
    found = topology.Derived()
    if not any(TRANSPORT.fullmatch(name) for name in env):
        # Discover picks ucx_rdma only when every engine host has an active HCA port, which
        # nvidia-smi does not show.
        found.values["NARWHAL_TRANSFER_TRANSPORT"] = topology.TCP
        found.sources["NARWHAL_TRANSFER_TRANSPORT"] = "plan: nvidia-smi shows no HCA port"
    engine_hosts = [host for host in hosts if any(r.startswith("engine-") for r in host.roles)]

    def read(host: Host) -> str | None:
        try:
            return ssh.run(host, "access", "read the GPUs with nvidia-smi", GPU_TOPOLOGY)
        except (RemoteError, RemoteTimeout):
            return None

    outputs = list(parallel(ssh, read, engine_hosts, 6))
    observed: dict[str, dict[str, Any]] = {}
    machines = []
    layout = topology.Derived()
    try:
        for host, output in outputs:
            if output is None:
                return found
            rows, _, matrix = output.partition("\0")
            listed, peers = nvidia_gpus(rows), nvlink_matrix_peers(matrix)
            gpus = [
                {"id": index, "name": name, "uuid": uuid}
                | ({} if peers is None else {"nvlink": peers.get(index, [])})
                for index, name, uuid, _ in listed
            ]
            observed[host.id] = {"gpus": gpus}
            ids = [index for index, _, _, _ in listed]
            machines.append(topology.Machine(host.id, host.id, ids, observed=observed[host.id]))
        places = {
            node_number(role): index
            for index, host in enumerate(engine_hosts)
            for role in host.roles
            if role.startswith("engine-")
        }
        if sorted(places) != list(range(1, len(places) + 1)):
            return found
        per_engine = topology.gpus_per_engine(env)
        engines = topology.assign(machines, [places[n] for n in sorted(places)], per_engine)
        for engine in engines:
            machine, gpu_ids = machines[engine.machine], ",".join(engine.gpu_ids)
            share = f"nvidia-smi: share {engine.slot + 1} of the GPUs of {machine.label}"
            layout.put(env, engine.n, "GPU_IDS", gpu_ids, share)
            layout.engines.append(
                {
                    "role": f"engine-{engine.n}",
                    "machine": machine.name,
                    "gpu_ids": discovery.value(env, engine.n, "GPU_IDS", gpu_ids),
                }
            )
        discovery.one_product(layout, observed)
    except (RuntimeError, ValueError):
        return found
    found.values.update(layout.values)
    found.sources.update(layout.sources)
    found.engines, found.gpu_product = layout.engines, layout.gpu_product
    found.nvlink = topology.nvlink_mesh(machines, engines, env)
    return found


def refused_images(
    env: Mapping[str, str], hosts: Sequence[Host], manifest: release_manifest.Manifest | None
) -> dict[str, str]:
    """Problem of each host whose release images cannot be resolved."""
    found: dict[str, str] = {}
    if manifest is None:
        return found
    for host in hosts:
        try:
            images.wanted(host, env, manifest)
        except ValueError as error:
            found[host.id] = str(error)
    return found


def pulled_engine_images(
    env: Mapping[str, str], hosts: Sequence[Host], manifest: release_manifest.Manifest | None
) -> dict[str, tuple[str, ...] | None]:
    """Engine images pulled by the images stage on each host, None without a release."""
    found: dict[str, tuple[str, ...] | None] = {}
    for host in hosts:
        found[host.id] = None
        if manifest is None:
            continue
        try:
            wanted = images.wanted(host, env, manifest)
        except (ValueError, OSError):
            continue
        tested = any(name.startswith("engine-") for name in wanted)
        found[host.id] = (env.get("NARWHAL_ENGINE_IMAGE", ""),) if tested else ()
    return found


def _sibling_runs(directory: Path, env: Mapping[str, str]) -> list[tuple[Path, dict[str, Any]]]:
    """Sibling run directories, with their records, that hold a run on the same engine hosts."""
    from ...pipeline import run_record

    if not directory.parent.is_dir():
        return []
    try:
        digest = Input.value(
            placed(env, discovery.derive_hosts(env), engines=True), DESTINATIONS
        ).digest
    except (KeyError, ValueError):
        return []
    found = []
    for other in sorted(directory.parent.iterdir()):
        try:
            check_directory(other)
            secret = run_record.find_salt(other)
            record = run_record.read(other) if secret is not None else None
        except (OSError, ValueError):
            continue
        if secret is None or record is None or record["target"] != "ssh" or other == directory:
            continue
        if record["inputs"].get("destinations", {}).get("digest") == run_record.keyed(
            secret, digest
        ):
            found.append((other, record))
    return found


def newest_earlier_run(directory: Path, env: Mapping[str, str]) -> Path | None:
    """Sibling run directory on the same engine hosts whose record changed last, if any."""
    from ...pipeline import run_record

    usable = []
    for other, _ in _sibling_runs(directory, env):
        try:
            check_source(other, directory)
            usable.append(((other / run_record.RECORD).stat().st_mtime, other))
        except (OSError, ValueError):
            continue
    return max(usable)[1] if usable else None


def earlier_runs(directory: Path, env: Mapping[str, str]) -> list[str]:
    """Notes on sibling run directories that hold a run on the same engine hosts."""
    from ...pipeline import run_record

    if (directory / run_record.RECORD).exists():
        return []
    notes = []
    for other, record in _sibling_runs(directory, env):
        notes.append(
            f"{other} holds run {record['run_id']} on these engine hosts. {directory} holds no "
            "run yet, as after a change of spec.ssh.monitoring.fleetName. The containers of that "
            f"run can hold the fleet's ports. Give --run {other} to continue that run, or stop it "
            f"first with narwhal deploy down --run {other}"
        )
    return notes


def host_fingerprints(read: Read) -> dict[str, Any]:
    """Fingerprint of the host of each role, from its discovery record."""
    manifest = json.loads(read("discover", "discovery/manifest.json"))
    return {
        key("host_fingerprint", role): host_fingerprint(
            json.loads(read("discover", f"discovery/{role}.json"))
        )
        for role in manifest["roles"]
    }


def read_json(path: Path) -> Any:
    """Parsed JSON of a file."""
    return json.loads(path.read_text())


def write_json(path: Path, document: Any) -> None:
    """Write a JSON document to a private file."""
    write_private(path, (json.dumps(document, indent=2) + "\n").encode())


class Deployment:
    """One run of the deploy stages against the SSH hosts of a fleet."""

    def __init__(
        self,
        directory: Path,
        env: Mapping[str, str],
        *,
        dry: bool = False,
        trial: capacity.Snapshot | None = None,
        release: release_manifest.Manifest | None = None,
        concurrency: int = CONCURRENCY,
    ) -> None:
        self.directory = directory
        self.env = dict(env)
        self.concurrency = concurrency
        self.release = release
        self.trial_snapshot = trial
        self.dry = dry
        self._fabric: tuple[tuple[str, str], fabric.Fabric] | None = None
        self.announce: Callable[[str], None] = lambda line: print(line, flush=True)
        self.reporter: progress.Reporter = progress.Reporter(lambda line: self.announce(line))
        self.preparation = preparation.Preparation(self)
        self.engine_stages = engines.Engines(self)
        self.measurement = measurement.Measurement(self)
        self.supervised = supervised.Supervised(self)
        self.routers = routers.Routers(self)
        self.frontends = frontends.Frontends(self)
        self.status = status.Status(self)
        self.teardown = teardown.Teardown(self)

    def pause(self, seconds: float) -> None:
        """Wait the given number of seconds."""
        _pause(seconds)

    def topology(self) -> Topology:
        """Topology of the fleet for the stage runner."""
        return Topology(self)

    def runner(self) -> Runner:
        """Stage runner with the actions and live probes of an SSH deployment."""
        actions = {
            "access": self.preparation.access,
            "model": self.preparation.model,
            "discover": self.preparation.discover,
            "images": self.preparation.images,
            "roles": self.engine_stages.roles,
            "engine-inspect": self.engine_stages.engine_inspect,
            "engine-prepare": self.engine_stages.engine_prepare,
            "engine-check": self.engine_stages.engine_check,
            "engine-start": self.engine_stages.engine_start,
            "engine-probe": self.engine_stages.engine_probe,
            "cache-capture": self.measurement.cache_capture,
            "transfer-measure": self.measurement.transfer_measure,
            "cache-groups": self.measurement.cache_groups,
            "fabric-budget": self.measurement.fabric_budget,
            "fabric-edge": self.measurement.fabric_edge,
            "fleet-inventory": self.measurement.fleet_inventory,
            "attest-capture": self.measurement.attest_capture,
            "sidecar-start": self.engine_stages.sidecar_start,
            "sidecar-verify": self.engine_stages.sidecar_verify,
            "finalize-fleet": self.measurement.finalize_fleet,
            "profile": self.measurement.profile,
            "calibrate": self.measurement.calibrate,
            "fleet-limits": self.measurement.fleet_limits,
            "preflight": self.routers.preflight,
            "witness-start": self.routers.witness_start,
            "router-start": self.routers.router_start,
            "load-balancer": self.frontends.load_balancer,
            "monitoring": self.frontends.monitoring,
            "trial": self.trial,
        }
        return Runner(
            DEPLOY_GRAPH,
            self.directory,
            target="ssh",
            revision=provenance.source_digest(),
            actions=actions,
            topology=Topology(self),
            probes={
                fact: self._readable(probe)
                for fact, probe in {
                    "staged_model": self.preparation.model_staged,
                    "host_images": self._hosted(self.preparation.host_images_now),
                    "role_files": self._hosted(self.engine_stages.role_files_now),
                    "launch": self._hosted(self.engine_stages.launch_usable, role=True),
                    "engine_identity": self._hosted(self.engine_stages.engine_running, role=True),
                    "link": self.routers.link_now,
                    "sidecar_identity": self._hosted(self.engine_stages.sidecar_running, role=True),
                    "router_identity": self._hosted(self.routers.router_running),
                    "witness_identity": self._hosted(self.routers.witness_running),
                    "load_balancer_identity": self._hosted(self.frontends.balancer_running),
                    "monitoring_identity": self._hosted(self.frontends.monitoring_running),
                }.items()
            },
            fingerprint=host_fingerprints,
            concurrency=self.concurrency,
            observer=self.reporter,
        )

    def _readable(self, probe: Callable[[str, Any], Any]) -> Callable[[str, Any], Any]:

        def probed(instance: str, recorded: Any) -> Any:
            try:
                return probe(instance, recorded)
            except Unpassed:
                if not self.dry:
                    raise
                return Unobserved(recorded)

        return probed

    def _hosted(
        self, probe: Callable[[str, Any], Any], *, role: bool = False
    ) -> Callable[[str, Any], Any]:

        def probed(instance: str, recorded: Any) -> Any:
            hosts = {host.id: host for host in self.hosts()}
            host = hosts.get(str(recorded["host"]))
            if host is None or (role and instance not in host.roles):
                return None
            return probe(instance, recorded)

        return probed

    def hosts(self) -> list[Host]:
        """Hosts of the fleet."""
        return discovery.derive_hosts(self.env)

    def host(self, identifier: str) -> Host:
        """Host with the given ID."""
        return next(host for host in self.hosts() if host.id == identifier)

    def owner(self, role: str) -> Host:
        """Host that runs a role."""
        return next(host for host in self.hosts() if role in host.roles)

    def engines(self) -> list[str]:
        """Engine roles of the fleet in node order."""
        roles = [role for host in self.hosts() for role in host.roles if role.startswith("engine-")]
        return sorted(roles, key=node_number)

    def primary(self) -> str:
        """ID of the host of the primary router."""
        return self.owner("router").id

    def router_role(self, identifier: str) -> str:
        """Router role of a host, router or standby-router."""
        return "router" if "router" in self.host(identifier).roles else "standby-router"

    def router_url(self, identifier: str) -> str:
        """URL of the router on a host."""
        if self.router_role(identifier) == "router":
            return settings(self.env).router_url
        return pair(self.env).standby_url

    def recorded(self, stage: str, instance: str = "") -> Path:
        """Attempt directory of a stage that passed in this run."""
        from ...pipeline import run_record

        entry = run_record.read(self.directory)["stages"].get(key(stage, instance))
        if entry is None or entry["status"] != PASSED:
            raise Unpassed(f"{key(stage, instance)} has not passed in {self.directory}")
        return self.directory / entry["directory"]

    def stage_env(self, discovered: Path) -> dict[str, str]:
        """Environment of the later stages, with the files and values written by discover."""
        config = discovered / "config"
        env = {
            **self.env,
            "NARWHAL_HOSTS": str(config / "hosts.local.json"),
            "NARWHAL_FLEET": str(config / "fleet.json"),
            "NARWHAL_LAUNCH_CONFIG": str(config / "engine-launch.local.json"),
        }
        return topology.overlay(env, read_environment(config / "deployment.env"))

    def layout(
        self, discovered: Path, rolled: Path, run_id: str
    ) -> tuple[dict[str, str], str, Path]:
        """Stage environment, remote directory and role files of a run."""
        return self.stage_env(discovered), images.remote_dir(run_id), rolled / images.ROLES

    def package_of(self, context: StageContext) -> tuple[dict[str, str], str, Path]:
        """Stage environment, remote directory and role files from a stage context."""
        first = Topology(self).instances(HOST)[0]
        return self.layout(
            context.outputs("discover"), context.outputs("roles", first), context.run_id
        )

    def recorded_package(self) -> tuple[dict[str, str], str, Path]:
        """Stage environment, remote directory and role files from the run record."""
        first = Topology(self).instances(HOST)[0]
        return self.layout(self.recorded("discover"), self.recorded("roles", first), self.run_id())

    def _host_image(self, imaged: Path, host: Host) -> str:
        found = read_json(imaged / images.EVIDENCE)
        return str(found["images"][release_manifest.HOST])

    def container(
        self,
        imaged: Path,
        remote_dir: str,
        host: Host,
        *,
        gpus: str | None = None,
        rdma: bool = False,
        pid_host: bool = False,
        writable: Sequence[str] = (),
        passed: Sequence[str] = (),
        staging: bool = False,
    ) -> Container:
        """Host image container with the model and run directories of a host mounted."""
        paths: list[str] = []
        extra = list(writable)
        engines = [role for role in host.roles if role.startswith("engine-")]
        for role in engines:
            for field in ("MODEL_DIR", "RUN_DIR"):
                path = discovery.value(self.env, node_number(role), field)
                if staging and field == "MODEL_DIR" and path:
                    parent = posixpath.dirname(path.rstrip("/")) or "/"
                    if parent not in extra:
                        extra.append(parent)
                elif path and path not in paths:
                    paths.append(path)
        return remote.Container(
            self._host_image(imaged, host),
            remote_dir,
            tuple(paths),
            tuple(extra),
            events=bool(engines),
            gpus=gpus,
            rdma=rdma,
            pid_host=pid_host,
            passed=tuple(passed),
        )

    def container_of(self, context: StageContext, host: Host, **options: Any) -> Container:
        """Host image container of a stage, from the images in its context."""
        imaged = context.outputs("images", host.id)
        return self.container(imaged, images.remote_dir(context.run_id), host, **options)

    def live_container(self, host: Host, **options: Any) -> Container:
        """Host image container from the images recorded by the run."""
        imaged = self.recorded("images", host.id)
        return self.container(imaged, images.remote_dir(self.run_id()), host, **options)

    def image_ssh(
        self, context: StageContext, env: Mapping[str, str] | None = None, **options: Any
    ) -> ImageShell:
        """Shell that runs the commands of a stage inside the host image."""
        return remote.ImageShell(
            self.ssh(context, env), lambda host: self.container_of(context, host, **options)
        )

    def live_image_ssh(self, **options: Any) -> ImageShell:
        """Shell that runs commands inside the host image outside a stage."""
        return remote.ImageShell(self.live_ssh(), lambda host: self.live_container(host, **options))

    def fabric_plan(
        self, env: Mapping[str, str], remote_dir: str, roles: Path, groups: Path
    ) -> fabric.Fabric:
        """Fabric plan of the role files and cache groups, loaded once for each pair."""
        cache = (str(roles), file_digest(groups))
        if self._fabric is None or self._fabric[0] != cache:
            hosts = load_hosts(Path(env["NARWHAL_HOSTS"]), env)
            found = fabric.load(hosts, {"remote_dir": remote_dir}, roles, env, groups)
            self._fabric = (cache, found)
        return self._fabric[1]

    def recorded_fabric(self) -> fabric.Fabric:
        """Fabric plan of the recorded run."""
        env, remote_dir, roles = self.recorded_package()
        groups = self.recorded("cache-groups") / cache_groups.EVIDENCE
        return self.fabric_plan(env, remote_dir, roles, groups)

    @staticmethod
    def remote(context: StageContext) -> str:
        """Path of the attempt directory of a stage on the hosts."""
        relative = context.directory.relative_to(context.run_directory)
        return f"runs/deploy/{context.run_id}/{relative}"

    def ssh(self, context: StageContext, env: Mapping[str, str] | None = None) -> SSH:
        """SSH client that logs to the attempt directory of a stage."""
        return SSH(env or self.env, context.directory / "logs")

    def live_ssh(self, instance: str = "") -> SSH:
        """SSH client that logs to the live directory of the run."""
        return SSH(self.env, self.directory / "live" / instance)

    def run_id(self) -> str:
        """ID of the recorded run."""
        from ...pipeline import run_record

        return str(run_record.read(self.directory)["run_id"])

    def role_env(self, package: Path, role: str) -> dict[str, str]:
        """Environment of a role, read from the role files."""
        return read_environment(package / self.owner(role).id / f".env.{role}")

    def launch(self, context: StageContext, role: str) -> str:
        """Launch directory of an engine on its host."""
        return str(context.product("launch", role)["directory"])

    def step(
        self,
        context: StageContext,
        host: Host,
        role: str | None,
        operation: str,
        command: str,
        *,
        returns: Mapping[str, str] | None = None,
        workdir: bool = True,
        on_failure: str = "",
        env: Mapping[str, str] | None = None,
        gpus: str | None = None,
        pid_host: bool = False,
    ) -> str:
        """Run one command of a stage on a host inside the host image and return its output."""
        remote_dir = images.remote_dir(context.run_id)
        return remote.run(
            self.ssh(context, env),
            remote.Step(
                host,
                context.stage,
                operation,
                remote_dir,
                role,
                command,
                self.remote(context) if workdir else None,
                returns,
                on_failure,
                self.container_of(context, host, gpus=gpus, pid_host=pid_host),
            ),
            context.directory,
        )

    def publish_status(self) -> list[str]:
        """Write the deployment status and upload it to the router hosts."""
        return self.status.publish_status()

    def down(self) -> list[dict[str, Any]]:
        """Stop every process that the run started."""
        return self.teardown.down()

    def trial(self, context: StageContext) -> None:
        """Run the capacity trial stage."""
        return trial_run.TrialRun(self).trial(context)


def stranded(directory: Path, env: Mapping[str, str]) -> list[str]:
    """Notes on recorded processes whose host the fleet file no longer names."""
    from ...pipeline import run_record

    try:
        record = run_record.read(directory)
        named = {host.id for host in discovery.derive_hosts(env)}
    except (OSError, ValueError):
        return []
    notes = [
        supervised.stranded_note(process, record["run_id"])
        for entry in record["stages"].values()
        for process in entry.get("processes", [])
        if str(process.get("host", "")) not in named
    ]
    return list(dict.fromkeys(notes))


def recorded_roles(directory: Path) -> Path:
    """Role files of the roles stage that passed in a run directory."""
    from ...pipeline import run_record

    for entry in run_record.read(directory)["stages"].values():
        if entry["stage"] == "roles" and entry["status"] == PASSED:
            return directory / entry["directory"] / images.ROLES
    raise ValueError(f"{directory}: no roles stage passed there; run narwhal deploy run first")


def host_http(remote_dir: str, *args: str, role: str | None = None) -> str:
    """Command that runs the host HTTP helper from the remote directory."""
    environment = f"set +x && {remote.source_env(role)} && " if role else ""
    return f"cd {shlex.quote(remote_dir)} && {environment}" + shlex.join(
        ["python", "-m", "narwhal.deployment.host_http", *args]
    )


class Topology:
    """Stage instances, capabilities and relations of an SSH fleet."""

    def __init__(self, deployment: Deployment) -> None:
        self.deployment = deployment

    def instances(self, scope: str) -> Sequence[str]:
        """Instances of a scope: hosts, engines, routers, cache groups or fabric edges."""
        hosts = self.deployment.hosts()
        if scope == HOST:
            return [host.id for host in sorted(hosts, key=lambda h: "engine-1" not in h.roles)]
        if scope == ENGINE:
            return self.deployment.engines()
        if scope == ROUTER:
            return [host.id for role in ROUTER_ROLES for host in hosts if role in host.roles]
        if scope == GROUP:
            return cache_groups.representatives(self.deployment.recorded("cache-groups"))
        if scope == EDGE:
            return [edge.name for edge in self.deployment.recorded_fabric().edges()]
        raise ValueError(f"the deployment topology has no scope {scope}")

    def known(self, scope: str) -> bool:
        """Whether the instances of a scope are known before the run measures the fleet."""
        return scope not in (GROUP, EDGE)

    def capable(self, capability: str, instance: str) -> bool:
        """Whether the fleet has a capability."""
        if capability == ROUTER_PAIR:
            return paired(self.deployment.env)
        found = target_stages.capable(self.deployment.env, capability)
        if found is not None:
            return found
        raise ValueError(f"the deployment topology has no capability {capability}")

    def related(self, relation: str, instance: str) -> Sequence[str]:
        """Instances related to an engine through its cache group."""
        group = cache_groups.group_of(self.deployment.recorded("cache-groups"), instance)
        if group is None:
            return []
        if relation == "group":
            return [group["representative"]]
        if relation == "group_edges":
            hosts = {
                host.id for host in self.deployment.hosts() if set(host.roles) & set(group["roles"])
            }
            return [
                edge.name
                for edge in self.deployment.recorded_fabric().edges()
                if edge.source.id in hosts
            ]
        raise ValueError(f"the deployment topology has no relation {relation}")
