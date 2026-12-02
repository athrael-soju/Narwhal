"""The SSH target's core: hosts, containers, the stage table and what `narwhal deploy` calls."""

from __future__ import annotations

import json
import posixpath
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
from ...pipeline import progress, target_stages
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
from ...pipeline.runner.contract import Input, Unobserved, check_directory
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

# `hosts.STARTUPS` keeps logins under sshd's MaxStartups, whatever this value is.
CONCURRENCY = 8
HEALTH_SECONDS = 60
READY_SECONDS = 180


LAST_STAGE = "monitoring"


def or_fail(command: str, message: str) -> str:
    """Run `command`, a shell utility of a host step, and fail through the step's `fail`.

    Utilities such as `cp` and `install` exit 1 for operational errors, so each fails with exit
    status 4 and `message`.
    """
    return f"{{ {command} || fail {shlex.quote(message)}; }}"


def _pause(seconds: float) -> None:
    """Wait before a router start. The tests replace it."""
    time.sleep(seconds)


class Unpassed(ValueError):
    """The run record holds no passed attempt of a stage that a step reads."""


class Uninspected(ValueError):
    """`plan` cannot inspect the engine hosts as `discover` will, and says why."""


def planned_topology(
    env: Mapping[str, str], ssh: SSH, manifest: release_manifest.Manifest
) -> topology.Derived:
    """Return the topology that `discover` would derive, from which `plan` prices the estimate.

    Raise `Uninspected` (no host image yet), ValueError (`discover` would refuse) or `RemoteError`.
    """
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


def refused_images(
    env: Mapping[str, str], hosts: Sequence[Host], manifest: release_manifest.Manifest | None
) -> dict[str, str]:
    """Return, by host ID, what the `images` stage refuses of the release's images."""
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
    """Return the engine images the `images` stage pulls on each host, by host ID.

    The value is None for a host where nothing tells which image.
    """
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


def earlier_runs(directory: Path, env: Mapping[str, str]) -> list[str]:
    """Return a note for each other run directory beside `directory` that deployed these hosts."""
    from ...pipeline import run_record

    if (directory / run_record.RECORD).exists() or not directory.parent.is_dir():
        return []
    try:
        digest = Input.value(
            placed(env, discovery.derive_hosts(env), engines=True), DESTINATIONS
        ).digest
    except (KeyError, ValueError):
        return []
    notes = []
    for other in sorted(directory.parent.iterdir()):
        try:
            check_directory(other)
            secret = run_record.find_salt(other)
            record = run_record.read(other) if secret is not None else None
        except (OSError, ValueError):
            continue
        if secret is None or record is None or record["target"] != "ssh" or other == directory:
            continue
        if record["inputs"].get("destinations", {}).get("digest") != run_record.keyed(
            secret, digest
        ):
            continue
        notes.append(
            f"{other} holds run {record['run_id']} on these engine hosts. {directory} holds no "
            "run yet, as after a change of spec.ssh.monitoring.fleetName. The containers of that "
            f"run can hold the fleet's ports. Give --run {other} to continue that run, or stop it "
            f"first with narwhal deploy down --run {other}"
        )
    return notes


def host_fingerprints(read: Read) -> dict[str, Any]:
    """Each engine host's fingerprint, from the discovery records a run's `discover` wrote."""
    manifest = json.loads(read("discover", "discovery/manifest.json"))
    return {
        key("host_fingerprint", role): host_fingerprint(
            json.loads(read("discover", f"discovery/{role}.json"))
        )
        for role in manifest["roles"]
    }


def read_json(path: Path) -> Any:
    """Return the JSON document at `path`."""
    return json.loads(path.read_text())


def write_json(path: Path, document: Any) -> None:
    """Write `document` as indented JSON to a private file."""
    write_private(path, (json.dumps(document, indent=2) + "\n").encode())


class Deployment:
    """The actions, live checks and topology of one SSH deployment in one run directory."""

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
        """Wait `seconds` through the module's `_pause`."""
        _pause(seconds)

    def topology(self) -> Topology:
        """Return the deployment's instances, as the stage runner sees them."""
        return Topology(self)

    def runner(self) -> Runner:
        """Return the runner with each stage's action and live check bound to this deployment."""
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
        """Return `probe`, which a dry pass leaves unobserved while a stage it reads has not passed.

        A rerun stopped at `discover` or `roles` leaves no files for the live checks to read.
        """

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
        """Return `probe` for a fact recorded on a host.

        The fact is gone when the host is not in the inventory or, with `role`, the role moved.
        """

        def probed(instance: str, recorded: Any) -> Any:
            hosts = {host.id: host for host in self.hosts()}
            host = hosts.get(str(recorded["host"]))
            if host is None or (role and instance not in host.roles):
                return None
            return probe(instance, recorded)

        return probed

    def hosts(self) -> list[Host]:
        """Return the hosts the deployment inputs name."""
        return discovery.derive_hosts(self.env)

    def host(self, identifier: str) -> Host:
        """Return the host with id `identifier`."""
        return next(host for host in self.hosts() if host.id == identifier)

    def owner(self, role: str) -> Host:
        """Return the host that runs `role`."""
        return next(host for host in self.hosts() if role in host.roles)

    def engines(self) -> list[str]:
        """Return the engine roles in node order."""
        roles = [role for host in self.hosts() for role in host.roles if role.startswith("engine-")]
        return sorted(roles, key=node_number)

    def primary(self) -> str:
        """Return the primary router's host."""
        return self.owner("router").id

    def router_role(self, identifier: str) -> str:
        """Return a router host's role: `router` for the primary, else `standby-router`."""
        return "router" if "router" in self.host(identifier).roles else "standby-router"

    def router_url(self, identifier: str) -> str:
        """Return the origin the router on a router host serves."""
        if self.router_role(identifier) == "router":
            return settings(self.env).router_url
        return pair(self.env).standby_url

    def recorded(self, stage: str, instance: str = "") -> Path:
        """Return the attempt directory of a stage's last passed attempt, from the run record."""
        from ...pipeline import run_record

        entry = run_record.read(self.directory)["stages"].get(key(stage, instance))
        if entry is None or entry["status"] != PASSED:
            raise Unpassed(f"{key(stage, instance)} has not passed in {self.directory}")
        return self.directory / entry["directory"]

    def stage_env(self, discovered: Path) -> dict[str, str]:
        """Return the environment with discovery's configuration and derived variables."""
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
        """Return the stage environment and the deployment and role files directories of every host.

        The result comes from the passed `discover` and `roles` attempts.
        """
        return self.stage_env(discovered), images.remote_dir(run_id), rolled / images.ROLES

    def package_of(self, context: StageContext) -> tuple[dict[str, str], str, Path]:
        """Return `layout` for a stage after `roles`."""
        first = Topology(self).instances(HOST)[0]
        return self.layout(
            context.outputs("discover"), context.outputs("roles", first), context.run_id
        )

    def recorded_package(self) -> tuple[dict[str, str], str, Path]:
        """Return the environment, remote directory and package of the recorded roles."""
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
        """Return how `host` runs a step in the host image its `images` attempt `imaged` found.

        With `staging`, each model directory's parent is writable, not the directory read-only.
        """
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
        """`container` for a stage after `images`."""
        imaged = context.outputs("images", host.id)
        return self.container(imaged, images.remote_dir(context.run_id), host, **options)

    def live_container(self, host: Host, **options: Any) -> Container:
        """`container` for a live check, from the recorded `images` attempt."""
        imaged = self.recorded("images", host.id)
        return self.container(imaged, images.remote_dir(self.run_id()), host, **options)

    def image_ssh(
        self, context: StageContext, env: Mapping[str, str] | None = None, **options: Any
    ) -> ImageShell:
        """Return an SSH runner of this stage whose scripts run in each host's host image."""
        return remote.ImageShell(
            self.ssh(context, env), lambda host: self.container_of(context, host, **options)
        )

    def live_image_ssh(self, **options: Any) -> ImageShell:
        """Return a shell that runs commands in the host image container, for live checks."""
        return remote.ImageShell(self.live_ssh(), lambda host: self.live_container(host, **options))

    def fabric_plan(
        self, env: Mapping[str, str], remote_dir: str, roles: Path, groups: Path
    ) -> fabric.Fabric:
        """Return the fabric plan for `roles` and `groups`, loaded once per pair."""
        cache = (str(roles), file_digest(groups))
        if self._fabric is None or self._fabric[0] != cache:
            hosts = load_hosts(Path(env["NARWHAL_HOSTS"]), env)
            found = fabric.load(hosts, {"remote_dir": remote_dir}, roles, env, groups)
            self._fabric = (cache, found)
        return self._fabric[1]

    def recorded_fabric(self) -> fabric.Fabric:
        """Return the fabric plan of the recorded package and cache groups."""
        env, remote_dir, roles = self.recorded_package()
        groups = self.recorded("cache-groups") / cache_groups.EVIDENCE
        return self.fabric_plan(env, remote_dir, roles, groups)

    @staticmethod
    def remote(context: StageContext) -> str:
        """Return the attempt directory's counterpart in a host's deployment directory."""
        relative = context.directory.relative_to(context.run_directory)
        return f"runs/deploy/{context.run_id}/{relative}"

    def ssh(self, context: StageContext, env: Mapping[str, str] | None = None) -> SSH:
        """Return an SSH client that logs into the attempt's directory."""
        return SSH(env or self.env, context.directory / "logs")

    def live_ssh(self, instance: str = "") -> SSH:
        """Return SSH for live checks, logging beside the stage directories it reads."""
        return SSH(self.env, self.directory / "live" / instance)

    def run_id(self) -> str:
        """Return the run record's run ID."""
        from ...pipeline import run_record

        return str(run_record.read(self.directory)["run_id"])

    def role_env(self, package: Path, role: str) -> dict[str, str]:
        """Return the environment file of `role` in `package`."""
        return read_environment(package / self.owner(role).id / f".env.{role}")

    def launch(self, context: StageContext, role: str) -> str:
        """Return the remote launch directory `engine-prepare` recorded for `role`."""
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
        """Run one host step of this stage in the host image, in a fresh host directory."""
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
        """Write and upload the run's status; return a warning for each host it missed."""
        return self.status.publish_status()

    def down(self) -> list[dict[str, Any]]:
        """Stop what this run started, newest first, and return what stopped."""
        return self.teardown.down()

    def trial(self, context: StageContext) -> None:
        """Run the capacity trial through the router pair, from the workstation."""
        return trial_run.TrialRun(self).trial(context)


def stranded(directory: Path, env: Mapping[str, str]) -> list[str]:
    """Return a note for each process the run record names on a host the fleet does not name."""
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
    """Return the role files of every host that a passed `roles` attempt of the run wrote."""
    from ...pipeline import run_record

    for entry in run_record.read(directory)["stages"].values():
        if entry["stage"] == "roles" and entry["status"] == PASSED:
            return directory / entry["directory"] / images.ROLES
    raise ValueError(f"{directory}: no roles stage passed there; run narwhal deploy run first")


def host_http(remote_dir: str, *args: str, role: str | None = None) -> str:
    """Return a script that runs one `host_http` command in the host image, through an `ImageShell`.

    With `role`, the command runs in that role's environment.
    """
    environment = f"set +x && . ./runs/deployment/.env.{role} && " if role else ""
    return f"cd {shlex.quote(remote_dir)} && {environment}" + shlex.join(
        ["python", "-m", "narwhal.deployment.host_http", *args]
    )


class Topology:
    """The deployment's instances, read from the inputs and from the outputs of passed stages."""

    def __init__(self, deployment: Deployment) -> None:
        self.deployment = deployment

    def instances(self, scope: str) -> Sequence[str]:
        """Return the instances of `scope`: hosts, engines, routers, groups or edges."""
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
        """Whether the fleet file decides the scope's instances and their capabilities."""
        return scope not in (GROUP, EDGE)

    def capable(self, capability: str, instance: str) -> bool:
        """Return whether the fleet has `capability`."""
        if capability == ROUTER_PAIR:
            return paired(self.deployment.env)
        found = target_stages.capable(self.deployment.env, capability)
        if found is not None:
            return found
        raise ValueError(f"the deployment topology has no capability {capability}")

    def related(self, relation: str, instance: str) -> Sequence[str]:
        """Return the instances `relation` ties to `instance`: its group or the group's edges."""
        group = cache_groups.group_of(self.deployment.recorded("cache-groups"), instance)
        if relation == "group":
            return [group["representative"]]
        if relation == "group_edges":
            hosts = {self.deployment.owner(role).id for role in group["roles"]}
            return [
                edge.name
                for edge in self.deployment.recorded_fabric().edges()
                if edge.source.id in hosts
            ]
        raise ValueError(f"the deployment topology has no relation {relation}")
