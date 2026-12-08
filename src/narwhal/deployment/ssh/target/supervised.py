"""Supervised containers of an SSH deployment: start, stop and health waits."""

from __future__ import annotations

import contextlib
import shlex
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ....runtime.lease import holder_router
from ... import remote
from ...pipeline import supervision
from ...pipeline.deploy_graph import (
    ENGINE,
    ROUTER,
)
from ...pipeline.run_record import key as run_key
from ...pipeline.runner.context import StageContext
from ...provision import images
from ...remote import ImageShell
from ...spec.hosts import ROUTER_ROLES, SSH, Host
from ...spec.inputs import node_number
from ...spec.role_env import credential_names
from ..inputs import paired
from . import deployment as ssh_target

if TYPE_CHECKING:
    from .deployment import Deployment


def _container_of(process: Mapping[str, Any], run_id: str) -> str:
    if process.get("container"):
        return str(process["container"])
    if process.get("name") == "load-balancer":
        return f"narwhal-{run_id}-load-balancer"
    return str(process.get("container_id", ""))[:12]


def stranded_note(process: Mapping[str, Any], run_id: str) -> str:
    """Note on a process left on a host that the fleet file no longer names."""
    name = str(process["name"]).replace("-", " ")
    container = shlex.quote(_container_of(process, run_id))
    return (
        f"the {name} that the run started on {process['host']} may still run there, and the fleet "
        f"file no longer names that host; run `docker stop {container} && docker rm {container}` "
        "on it to stop the process"
    )


class Supervised:
    """Start and stop of the supervised containers of a run."""

    def __init__(self, deployment: Deployment) -> None:
        self.deployment = deployment

    def supervisor(self, ssh: SSH, host: Host, stage: str, run_id: str) -> supervision.Containers:
        """Container supervisor of the run on a host."""
        return supervision.Containers(run_id, remote.SSHRunner(ssh, host, stage))

    @staticmethod
    def home(ssh: SSH, host: Host, stage: str) -> str:
        """Home directory of the SSH user on a host."""
        return ssh.run(host, stage, "home directory", "cd && pwd")

    def supervise(
        self,
        context: StageContext,
        host: Host,
        name: str,
        argv: Sequence[str],
        environment: Mapping[str, str],
        checks: Sequence[tuple[str, int]],
        stop_timeout_s: int = supervision.STOP_GRACE_SECONDS,
        launch: str = "",
    ) -> supervision.DockerContainer:
        """Start a supervised container on a host and wait for its health checks.

        The container sees no role environment file, no credential directory of another process
        and no engine launch directory but the one given, relative to the run's directory.
        """
        env, remote_dir, _ = self.deployment.package_of(context)
        ssh = self.deployment.ssh(context, env)
        units = self.supervisor(ssh, host, context.stage, context.run_id)
        home = self.home(ssh, host, context.stage)
        root = f"{home}/{remote_dir}"
        work = f"{root}/{self.deployment.remote(context)}"
        credential_root = f"{root}/{remote.CREDENTIAL_ROOT}"
        hidden = remote.hidden_directories(root, context.run_id)
        ssh.run(
            host,
            context.stage,
            "create the attempt directory",
            f"(umask 077 && mkdir -p {shlex.join([work, *hidden])})",
        )
        container = self.deployment.container_of(context, host)
        environment_file = f"{work}/{name}.env"
        credential_directory = f"{credential_root}/{name}"
        secret = credential_names(ssh_target.read_json(Path(env["NARWHAL_FLEET"])))
        credentials = {key: value for key, value in environment.items() if key in secret}
        command = remote.supervised_argv(
            container,
            units.name(name),
            context.run_id,
            tuple(part.replace("{root}", root) for part in argv),
            home,
            environment_file,
            stop_timeout_s,
            hidden,
            credential_directory,
            [key for key, value in credentials.items() if value],
            (f"{root}/{launch}",) if launch else (),
        )
        spec = supervision.ProcessSpec(
            name,
            command,
            Path(root),
            Path(f"{work}/{name}.log"),
            {key: value for key, value in environment.items() if key not in secret},
            stop_timeout_s,
            credentials,
        )
        started = units.start(
            spec, environment_file=environment_file, credential_directory=credential_directory
        )
        try:
            shell = self.deployment.image_ssh(context, env)
            for url, seconds in checks:
                self.wait(shell, host, context.stage, url, seconds, remote_dir)
        except BaseException as error:
            with contextlib.suppress(supervision.SupervisionError, OSError, ValueError):
                units.halt(name)
            error.add_note(f"{name} output on {host.id}: docker logs {units.name(name)}")
            raise
        return started

    def stop_moved(self, context: StageContext, ssh: SSH, owner: Host) -> None:
        """Stop the processes of the earlier attempt on hosts that no longer own the role."""
        hosts = {host.id: host for host in self.deployment.hosts()}
        for record in (context.previous or {}).get("processes", []):
            earlier = hosts.get(str(record.get("host", "")))
            if earlier is None:
                self.deployment.announce(
                    f"{context.stage}: {stranded_note(record, context.run_id)}"
                )
                continue
            if earlier.id == owner.id:
                continue
            self._stop_recorded(
                context, ssh, earlier, record, f"which the fleet moved to {owner.id}"
            )

    def _stop_recorded(
        self, context: StageContext, ssh: SSH, host: Host, record: Mapping[str, Any], why: str
    ) -> None:
        name = str(record["name"])
        if "kind" in record:
            units = self.supervisor(ssh, host, context.stage, context.run_id)
            stopped = False
            with contextlib.suppress(supervision.IdentityMismatch):
                stopped = units.stop(supervision.identity_from_record(record))  # type: ignore[arg-type]
            stopped = units.discard(name) or stopped
            self.remove_credentials(context, ssh, host, name)
        else:
            stopped = (
                self.deployment.engine_stages.remove_container(
                    ssh, host, context.stage, record, name
                )
                is not None
            )
        if stopped:
            self.deployment.announce(f"{context.stage}: stopped the {name} on {host.id}, {why}")

    def remove_credentials(self, context: StageContext, ssh: SSH, host: Host, name: str) -> None:
        """Remove the credential directory of a process that a host no longer runs."""
        run = f"{self.home(ssh, host, context.stage)}/{images.remote_dir(context.run_id)}"
        directory = f"{run}/{remote.CREDENTIAL_ROOT}/{name}"
        ssh.run(
            host,
            context.stage,
            f"remove the credentials of the {name}",
            f"rm -rf -- {shlex.quote(directory)}",
        )

    def stop_former_routers(self, context: StageContext, ssh: SSH) -> None:
        """Stop the routers, load balancer and witness that the fleet no longer runs."""
        from ...pipeline import run_record

        routers = {
            host.id
            for host in self.deployment.hosts()
            if any(role in ROUTER_ROLES for role in host.roles)
        }
        paired_now = paired(self.deployment.env)
        left: dict[str, list[tuple[str, str]]] = {}
        processes: dict[str, list[Mapping[str, Any]]] = {}
        for entry in run_record.read(self.deployment.directory)["stages"].values():
            if entry["scope"] == ROUTER and entry["instance"] not in routers:
                group = f"router {entry['instance']}"
            elif entry["stage"] in ("load-balancer", "witness-start") and not paired_now:
                group = entry["stage"]
            else:
                continue
            left.setdefault(group, []).append((entry["stage"], entry["instance"]))
            if entry["stage"] in (context.stage, "load-balancer", "witness-start"):
                processes.setdefault(group, []).extend(entry.get("processes", []))
        hosts = {host.id: host for host in self.deployment.hosts()}
        for group in sorted(left, key=lambda name: name != "load-balancer"):
            reached = True
            for record in processes.get(group, []):
                host = hosts.get(str(record.get("host", "")))
                if host is None:
                    reached = False
                    continue
                why = (
                    "which is no longer a router host"
                    if group.startswith("router")
                    else "which the fleet no longer runs"
                )
                self._stop_recorded(context, ssh, host, record, why)
            if reached:
                for stage, instance in left[group]:
                    context.forget(stage, instance)

    def stop_former_engines(self, context: StageContext, ssh: SSH) -> None:
        """Stop every engine of the run if one of them is not in the fleet file."""
        from ...pipeline import run_record

        record = run_record.read(self.deployment.directory)
        hosts = {host.id: host for host in self.deployment.hosts()}
        stages: dict[str, list[dict[str, Any]]] = {}
        for entry in record["stages"].values():
            if entry["scope"] == ENGINE:
                stages.setdefault(entry["instance"], []).append(entry)
        used = {
            role: {
                str(found["host"])
                for entry in entries
                for found in (*entry["processes"], entry["products"].get("launch"))
                if found
            }
            for role, entries in stages.items()
        }
        current = self.deployment.engines()
        former = [role for role in used if role not in current and used[role] <= hosts.keys()]
        remote_dir = images.remote_dir(context.run_id)
        present = any(
            self.deployment.teardown.remove_launched(
                ssh, hosts[name], remote_dir, record, role, remove=False
            )
            for role in former
            for name in used[role]
        )
        # Engine numbers follow the fleet file, so a remaining engine can get the GPUs of another.
        # A retry repeats every stop while a former engine is present, so stop these last.
        remaining = [role for role in used if role not in former] if present else []
        for role in (*sorted(remaining, key=node_number), *sorted(former, key=node_number)):
            why = (
                "before a new start"
                if role in current
                else f"because {role} is not in the fleet file"
            )
            for host in (hosts[name] for name in sorted(used[role] & hosts.keys())):
                self._stop_engine(context, ssh, host, record, role, why)
        for role in former:
            for entry in stages[role]:
                context.forget(entry["stage"], role)

    def _stop_engine(
        self,
        context: StageContext,
        ssh: SSH,
        host: Host,
        record: Mapping[str, Any],
        role: str,
        why: str,
    ) -> None:
        sidecar = f"sidecar-{node_number(role)}"
        units = self.supervisor(ssh, host, context.stage, context.run_id)
        stopped = units.discard(sidecar)
        self.remove_credentials(context, ssh, host, sidecar)
        started = record["stages"].get(run_key("engine-start", role)) or {}
        removed = [
            self.deployment.engine_stages.remove_container(ssh, host, context.stage, process, role)
            for process in started.get("processes", [])
            if process["host"] == host.id
        ]
        remote_dir = images.remote_dir(context.run_id)
        left = self.deployment.teardown.remove_launched(ssh, host, remote_dir, record, role)
        names = [role] * (any(removed) or bool(left)) + [sidecar] * stopped
        if names:
            self.deployment.announce(
                f"{context.stage}: stopped {' and '.join(names)} on {host.id} {why}"
            )

    @staticmethod
    def stop_earlier(context: StageContext, units: supervision.Containers, name: str) -> bool:
        """Stop the named process of the earlier attempt and discard its container."""
        stopped = False
        for record in (context.previous or {}).get("processes", []):
            if record.get("name") == name:
                with contextlib.suppress(supervision.IdentityMismatch):
                    stopped |= units.stop(supervision.identity_from_record(record))  # type: ignore[arg-type]
        return units.discard(name) or stopped

    @staticmethod
    def holds(lease: Mapping[str, Any], host: Host) -> bool:
        """Whether the router on a host holds the lease."""
        return holder_router(str(lease.get("holder") or "")) == host.id

    @staticmethod
    def wait(
        shell: ImageShell, host: Host, stage: str, url: str, seconds: int, remote_dir: str
    ) -> None:
        """Wait on a host until a URL answers."""
        shell.run(
            host,
            stage,
            f"wait for {url}",
            ssh_target.host_http(remote_dir, "wait", url, str(seconds)),
        )
