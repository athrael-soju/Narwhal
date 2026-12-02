"""`down` and the removal of unrecorded and stray resources."""

from __future__ import annotations

import shlex
import threading
from collections.abc import Callable, Mapping, Sequence
from functools import partial
from typing import TYPE_CHECKING, Any, TypeVar

from ...pipeline import supervision
from ...pipeline.runner.contract import check_directory
from ...provision import images
from ...spec.hosts import SSH, Host, parallel

if TYPE_CHECKING:
    from .deployment import Deployment


Item = TypeVar("Item")


Result = TypeVar("Result")


_RUNNING_STATES = frozenset({"running", "restarting", "paused"})


def _at_once(
    ssh: SSH, function: Callable[[Item], Result], items: Sequence[Item], limit: int
) -> list[Result]:
    """Return `function` of each item, made in up to `limit` threads, in item order.

    Once a call fails, no other call starts and the first failure in item order is raised.
    """
    failed = threading.Event()

    def call(item: Item) -> tuple[bool, Any]:
        if failed.is_set():
            return False, None
        try:
            return True, function(item)
        except Exception as error:  # raised below, in item order, once every call has ended
            failed.set()
            return False, error

    made = [found for _, found in parallel(ssh, call, items, limit)]
    for done, value in made:
        if not done and value is not None:
            raise value
    return [value for _, value in made]


class Teardown:
    """`down` and the removal of unrecorded and stray resources."""

    def __init__(self, deployment: Deployment) -> None:
        self.deployment = deployment

    def down(self) -> list[dict[str, Any]]:
        """Stop the monitoring stack, the load balancer, the routers, the sidecars and the engines.

        Only what this run started stops, newest first, while its recorded identity still matches.
        """
        from ...pipeline import run_record

        check_directory(self.deployment.directory)
        with run_record.locked(self.deployment.directory):
            record = run_record.read(self.deployment.directory)
            if record["target"] != "ssh":
                raise ValueError(f"{self.deployment.directory} holds a {record['target']} run")
            entries = list(record["stages"].values())
            ssh = self.deployment.live_ssh()

            def processes(stage: str) -> list[dict[str, Any]]:
                return [
                    p for entry in entries if entry["stage"] == stage for p in entry["processes"]
                ]

            monitored = [
                entry["products"]["monitoring_identity"]
                for entry in entries
                if entry["stage"] == "monitoring" and entry["products"].get("monitoring_identity")
            ]
            stopped = _at_once(
                ssh, partial(self._down_monitoring, ssh), monitored, self.deployment.concurrency
            )
            stopped += _at_once(
                ssh,
                partial(self._down_balancer, ssh),
                processes("load-balancer"),
                self.deployment.concurrency,
            )
            for stage in ("router-start", "witness-start", "sidecar-start"):
                stop = partial(self._down_supervised, ssh, stage, record["run_id"])
                stopped += _at_once(ssh, stop, processes(stage), self.deployment.concurrency)
            self._down_unrecorded(ssh, record, stopped)
            engines: dict[str, dict[str, Any]] = {}
            for found in _at_once(
                ssh,
                partial(self._down_engine, ssh),
                processes("engine-start"),
                self.deployment.concurrency,
            ):
                engines[found["name"]] = found
            prepared = any(entry["stage"] == "engine-prepare" for entry in entries)
            remote_dir = images.remote_dir(record["run_id"])
            roles = self.deployment.engines() if prepared else []

            def launched(role: str) -> list[tuple[bool, str]]:
                return self._remove_launched(
                    ssh, self.deployment.owner(role), remote_dir, record, role
                )

            for role, left in zip(
                roles, _at_once(ssh, launched, roles, self.deployment.concurrency), strict=True
            ):
                if left:
                    process = engines.setdefault(
                        role,
                        {"name": role, "host": self.deployment.owner(role).id, "stopped": False},
                    )
                    if process.pop("host_left", False):
                        process["host"] = self.deployment.owner(role).id
                    exited = [cid for running, cid in left if not running]
                    unrecorded = [cid for running, cid in left if running]
                    if exited:
                        process["removed_exited"] = exited
                    if unrecorded:
                        process["removed_unrecorded"] = unrecorded
                        process["stopped"] = True
            stopped += engines.values()
        return stopped

    def _down_monitoring(self, ssh: SSH, monitored: Mapping[str, Any]) -> dict[str, Any]:
        """Remove each recorded monitoring container that still exists, running or not."""
        names = {cid: name for name, cid in monitored["containers"].items()}
        containers = " ".join(map(shlex.quote, names))
        removed: list[list[str]] = []
        process = self._process("monitoring", monitored["host"])
        for host in self._homes(monitored["host"]):
            output = ssh.run(
                host,
                "down",
                "remove the monitoring containers",
                f"for cid in {containers}; do state=$(docker inspect --format "
                "'{{.State.Running}}' \"$cid\" 2> /dev/null) || continue; "
                'docker rm --force "$cid" > /dev/null && echo "$state $cid"; done; true',
            )
            removed = [line.split() for line in output.splitlines() if line.strip()]
            if removed:
                process = {"name": "monitoring", "host": host.id, "stopped": False}
                break
        process["stopped"] = any(state == "true" for state, _ in removed)
        if removed:
            process["removed"] = sorted(names[cid] for _, cid in removed if cid in names)
        self.deployment.reporter.stopped("monitoring", process["host"])
        return process

    def _down_balancer(self, ssh: SSH, process: Mapping[str, Any]) -> dict[str, Any]:
        """Remove the recorded HAProxy container by its ID, whatever its state."""
        found = self._process(process["name"], process["host"])
        for host in self._homes(process["host"]):
            state = self.deployment.engine_stages.remove_container(
                ssh, host, "down", process, "HAProxy"
            )
            if state is not None:
                found = {"name": process["name"], "host": host.id, "stopped": state == "running"}
                break
        self.deployment.reporter.stopped(found["name"], found["host"])
        return found

    def _down_supervised(
        self, ssh: SSH, stage: str, run_id: str, process: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Stop a recorded router, witness or sidecar while its identity still matches."""
        identity = supervision.identity_from_record(process)
        found = self._process(process["name"], process["host"])
        for host in self._homes(process["host"]):
            units = self.deployment.supervised.supervisor(ssh, host, stage, run_id)
            try:
                ran = units.stop(identity)  # type: ignore[arg-type]
            except supervision.IdentityMismatch:
                ran = False
            if ran:
                found = {"name": process["name"], "host": host.id, "stopped": True}
                break
        self.deployment.reporter.stopped(found["name"], found["host"])
        return found

    def _down_engine(self, ssh: SSH, process: Mapping[str, Any]) -> dict[str, Any]:
        """Remove a recorded engine container, running or not."""
        found = self._process(process["name"], process["host"])
        for host in self._homes(process["host"]):
            state = self.deployment.engine_stages.remove_container(
                ssh, host, "down", process, process["name"]
            )
            if state is not None:
                found = {"name": process["name"], "host": host.id, "stopped": state == "running"}
                break
        self.deployment.reporter.stopped(found["name"], found["host"])
        return found

    def _homes(self, identifier: str) -> list[Host]:
        """Return the hosts that a process recorded on the host `identifier` may run on."""
        hosts = self.deployment.hosts()
        named = [host for host in hosts if host.id == identifier]
        return named or hosts

    def _process(self, name: str, identifier: str) -> dict[str, Any]:
        """Return a recorded process that `down` found nowhere."""
        process: dict[str, Any] = {"name": name, "host": identifier, "stopped": False}
        if all(host.id != identifier for host in self.deployment.hosts()):
            process["host_left"] = True
        return process

    def unrecorded(
        self, ssh: SSH, host: Host, run_id: str, *, stack: bool
    ) -> list[tuple[str, str, bool, str]]:
        """Return the containers on `host` that carry this run's ID.

        Each is described by its kind (`run` or `stack`), its name, whether it runs, and its ID.
        """
        from ....observability.stack.artifacts import STATE
        from ....observability.stack.start.stack import WORKING_DIR_LABEL

        script = (
            f"docker ps --all --no-trunc --filter label={supervision.RUN_LABEL}={run_id} "
            "--format 'run {{.Names}} {{.State}} {{.ID}}' || exit 1\n"
        )
        if stack:
            script += (
                f"docker ps --all --no-trunc --filter label={WORKING_DIR_LABEL} --format "
                '\'stack {{.Label "com.docker.compose.service"}} {{.State}} {{.ID}} '
                f'{{{{.Label "{WORKING_DIR_LABEL}"}}}}\' || exit 1\n'
            )
        output = ssh.run(host, "down", "list the run's containers", script)
        prefix = f"narwhal-{run_id}-"
        state_directory = f"/{images.remote_dir(run_id)}/{STATE.as_posix()}"
        found = []
        for line in output.splitlines():
            fields = line.split(maxsplit=4)
            if len(fields) < 4:
                continue
            kind, name, state, cid = fields[:4]
            if kind == "run":
                name = name.removeprefix(prefix) if name.startswith(prefix) else ""
                if not supervision.NAME.fullmatch(name):
                    continue
            elif (
                kind != "stack"
                or len(fields) < 5
                or not fields[4].rstrip("/").endswith(state_directory)
            ):
                continue
            found.append((kind, name, state in _RUNNING_STATES, cid))
        return found

    @staticmethod
    def _stage_of(name: str) -> str:
        """Return the stage that starts the supervised container `name`."""
        if name.startswith("sidecar-"):
            return "sidecar-start"
        return {"router": "router-start", "witness": "witness-start"}.get(name, "load-balancer")

    def _down_unrecorded(
        self, ssh: SSH, record: Mapping[str, Any], stopped: list[dict[str, Any]]
    ) -> None:
        """Remove each container of this run that the steps before left, and add it to `stopped`."""
        run_id = record["run_id"]
        watched = any(entry["stage"] == "monitoring" for entry in record["stages"].values())

        def search(host: Host) -> list[tuple[str, str, bool, str]]:
            left = self.unrecorded(ssh, host, run_id, stack=watched)
            removed = [
                found
                for found in left
                if found[0] == "run"
                and self.deployment.supervised.supervisor(
                    ssh, host, self._stage_of(found[1]), run_id
                ).discard(found[1])
            ]
            stack = [found for found in left if found[0] == "stack"]
            if stack:
                ssh.run(
                    host,
                    "down",
                    "remove the unrecorded monitoring containers",
                    "docker rm --force "
                    + " ".join(shlex.quote(cid) for _, _, _, cid in stack)
                    + " > /dev/null",
                )
            return [*removed, *stack]

        hosts = self.deployment.hosts()
        for host, gone in zip(
            hosts, _at_once(ssh, search, hosts, self.deployment.concurrency), strict=True
        ):
            for kind, name, ran, cid in gone:
                name = "monitoring" if kind == "stack" else name
                named = [p for p in stopped if p["name"] == name]
                process = next(
                    (p for p in named if p["host"] == host.id),
                    next((p for p in named if p.get("host_left")), None),
                )
                if process is None:
                    process = {"name": name, "host": host.id, "stopped": False}
                    stopped.append(process)
                if process.pop("host_left", False):
                    process["host"] = host.id
                process.setdefault("removed_unrecorded" if ran else "removed_exited", []).append(
                    cid
                )
                process["stopped"] = process["stopped"] or ran

    @staticmethod
    def _remove_launched(
        ssh: SSH,
        host: Host,
        remote_dir: str,
        record: Mapping[str, Any],
        role: str,
        *,
        remove: bool = True,
    ) -> list[tuple[bool, str]]:
        """Remove every container that a launch directory of this run's `role` started.

        Without `remove`, each is listed and left as it is.
        """
        launches = images.launches(record["run_id"], role)
        removal = 'docker rm --force "$cid" > /dev/null && ' if remove else ""
        output = ssh.run(
            host,
            "down",
            f"{'remove' if remove else 'list'} the run's {role} containers",
            f"cd {shlex.quote(remote_dir)} && for launch in {shlex.quote(launches)}/attempt-*/"
            'launch; do test -d "$launch" || continue; '
            'ids=$(cat "$launch/container.id" 2> /dev/null); '
            'owner=$(sed -n \'s/^{"label": "\\([0-9a-f]\\{32\\}\\)"}$/\\1/p\' '
            '"$launch/docker-owner.json" 2> /dev/null); '
            'test -z "$owner" || ids="$ids $(docker ps -aq --no-trunc --filter '
            '"label=io.narwhal.launch=$owner" 2> /dev/null)"; '
            'for cid in $ids; do case "$cid" in *[!0-9a-f]*) continue;; esac; '
            "state=$(docker inspect --format '{{.State.Running}}' \"$cid\" 2> /dev/null) || "
            f'continue; {removal}echo "$state $cid"; done; '
            "done; true",
        )
        found = [
            (state == "true", cid)
            for state, cid in (line.split() for line in output.splitlines() if line.strip())
        ]
        return list(dict.fromkeys(found))

    def strays(self) -> list[dict[str, Any]]:
        """Return each container of this run on the fleet's hosts that the run record names nowhere.

        Each is the host, the process's name, the container, and whether it runs.
        """
        from ...pipeline import run_record

        record = run_record.read(self.deployment.directory)
        run_id = record["run_id"]
        entries = list(record["stages"].values())
        known = {str(p.get("container_id", "")) for e in entries for p in e.get("processes", [])}
        for entry in entries:
            stack = entry.get("products", {}).get("monitoring_identity")
            if isinstance(stack, dict):
                known.update(map(str, stack.get("containers", {}).values()))
        known.discard("")
        watched = any(entry["stage"] == "monitoring" for entry in entries)
        prepared = any(entry["stage"] == "engine-prepare" for entry in entries)
        remote_dir = images.remote_dir(run_id)
        ssh = self.deployment.live_ssh()

        def recorded(cid: str) -> bool:
            return any(cid.startswith(found) or found.startswith(cid) for found in known)

        def search(host: Host) -> list[dict[str, Any]]:
            found: list[dict[str, Any]] = []
            for kind, name, ran, cid in self.unrecorded(ssh, host, run_id, stack=watched):
                container = f"narwhal-{run_id}-{name}" if kind == "run" else cid[:12]
                label = name if kind == "run" else f"monitoring {name}"
                found.append({"name": label, "container": container, "running": ran, "id": cid})
            for role in host.roles if prepared else ():
                if role.startswith("engine-"):
                    found += [
                        {"name": role, "container": cid[:12], "running": ran, "id": cid}
                        for ran, cid in self._remove_launched(
                            ssh, host, remote_dir, record, role, remove=False
                        )
                    ]
            return [
                {"host": host.id, **{k: v for k, v in item.items() if k != "id"}}
                for item in found
                if not recorded(str(item["id"]))
            ]

        hosts = self.deployment.hosts()
        return [
            item
            for found in _at_once(ssh, search, hosts, self.deployment.concurrency)
            for item in found
        ]
