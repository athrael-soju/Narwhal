"""Router, lease witness and preflight stages of an SSH deployment."""

from __future__ import annotations

import json
import shlex
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from narwhal.files import digest as file_digest

from ....runtime.lease import DEFAULT_SAFETY_MARGIN_S
from ....runtime.standby import MAX_HANDOFF_AGE_S
from ....runtime.witness import DEFAULT_MAX_TTL_S
from ... import remote
from ...capacity import fabric
from ...launch_engine.evidence import CheckFailed
from ...pipeline import deployment_status, supervision, target_stages
from ...pipeline.commands import RemoteError, RemoteTimeout
from ...pipeline.run_record import PASSED
from ...pipeline.runner.context import StageContext
from ...pipeline.runner.contract import Outcome, Refreshed
from ...spec import router_settings
from ...spec.hosts import ROUTER_ROLES, SSH, Host
from ...spec.inputs import (
    Settings,
    recovery_url,
    settings,
)
from ..inputs import Pair, pair, paired
from . import deployment as ssh_target

if TYPE_CHECKING:
    from .deployment import Deployment


WITNESS_STATE = "witness/lease.json"


WITNESS_PORT = "deploy/ssh-hosts.md#open-the-firewall"


OWNED_STATE = ("fleet_sha256", "engines")

READMIT_SECONDS = 120


READY_POLL_SECONDS = 2


GONE = "a container it started is gone"


_COMPLETION_PROMPT = "Return one sentence about narwhals."


OVERHEAD_CONCURRENCY = 8


OVERHEAD_REQUESTS = 64


OVERHEAD_ROUNDS = 5


OVERHEAD_WARMUP = 16


class Routers:
    """Stage actions and live probes of the routers and the lease witness."""

    def __init__(self, deployment: Deployment) -> None:
        self.deployment = deployment
        self._gone: set[str] = set()
        self._gone_lock = threading.Lock()

    def router_step(
        self,
        context: StageContext,
        operation: str,
        command: str,
        upload: Mapping[str, Path] | None = None,
        host_id: str | None = None,
    ) -> None:
        """Run a command on a router host and fetch the files of its attempt directory."""
        env, remote_dir, _ = self.deployment.package_of(context)
        host = self.deployment.host(host_id or context.instance)
        work = self.deployment.remote(context)
        ssh = self.deployment.ssh(context, env)
        ssh.run(
            host,
            context.stage,
            "create the attempt directory",
            f"cd {shlex.quote(remote_dir)} && mkdir -p {shlex.quote(work)}",
        )
        for name, source in (upload or {}).items():
            remote.upload(ssh, host, context.stage, source, f"{remote_dir}/{work}/{name}")
        self.deployment.step(
            context,
            host,
            self.deployment.router_role(host.id),
            operation,
            command,
            returns={"host/": work},
            workdir=False,
            env=env,
        )

    def preflight(self, context: StageContext) -> None:
        """Run the preflight check of the fleet on a router host."""
        work = self.deployment.remote(context)
        self.router_step(
            context,
            "run preflight",
            shlex.join(
                [
                    "narwhal-check",
                    "--fleet",
                    self.deployment.measurement.limits_path(context),
                    "--evidence-out",
                    f"{work}/preflight-evidence.json",
                ]
            ),
        )

    def witness_start(self, context: StageContext) -> Outcome:
        """Start the lease witness and read its lease from both router hosts."""
        routers = pair(self.deployment.env)
        host = self.deployment.owner("witness")
        env, remote_dir, package = self.deployment.package_of(context)
        ssh = self.deployment.image_ssh(context, env)
        self.deployment.supervised.stop_moved(context, self.deployment.ssh(context, env), host)
        address = urlsplit(routers.witness_url)
        argv = [
            "narwhal-witness",
            "--state",
            "{root}/" + WITNESS_STATE,
            "--host",
            str(address.hostname),
            "--port",
            str(address.port),
        ]
        started = self.deployment.supervised.supervise(
            context,
            host,
            "witness",
            argv,
            self.deployment.role_env(package, "witness"),
            [(routers.witness_url + "/health", ssh_target.HEALTH_SECONDS)],
        )
        evidence: dict[str, Any] = {"witness_url": routers.witness_url, "reads": {}}
        for role in ROUTER_ROLES:
            reader = self.deployment.owner(role)
            script = ssh_target.host_http(remote_dir, "witness", routers.witness_url, role=role)
            try:
                read = ssh.run(reader, context.stage, "read the witness lease", script)
            except RemoteError as error:
                ssh_target.write_json(context.directory / "witness.json", evidence)
                raise CheckFailed(
                    f"{reader.id} cannot read the lease at {routers.witness_url}: {error}; let "
                    f"both router hosts reach the witness port on {host.id}, as in "
                    + recovery_url(WITNESS_PORT)
                ) from error
            evidence["reads"][reader.id] = json.loads(read)
        ssh_target.write_json(context.directory / "witness.json", evidence)
        state = evidence["reads"][self.deployment.primary()]
        self.deployment.announce(
            f"witness-start: {host.id}'s witness answers both router hosts; the lease is at "
            f"epoch {state['epoch']}"
            + (
                f", and the witness, started without its state file, grants no lease for another "
                f"{state['hold_s']:.0f}s of its {DEFAULT_MAX_TTL_S:g}s hold"
                if state["hold_s"] > 0
                else ""
            )
        )
        identity = {"host": host.id, **started.record()}
        return Outcome({"witness_identity": identity}, ({"name": "witness", **identity},))

    def router_start(self, context: StageContext) -> Outcome:
        """Start the router of a host, or keep a running one and readmit restarted engines."""
        values = settings(self.deployment.env)
        host = self.deployment.host(context.instance)
        primary = self.deployment.router_role(host.id) == "router"
        url = self.deployment.router_url(host.id)
        env, remote_dir, _ = self.deployment.package_of(context)
        ssh = self.deployment.ssh(context, env)
        units = self.deployment.supervised.supervisor(ssh, host, context.stage, context.run_id)
        if primary:
            self.deployment.supervised.stop_former_routers(context, ssh)
        if not paired(self.deployment.env):
            return self._single_router(context, host, units, values, url)
        routers = pair(self.deployment.env)
        peer = self.deployment.router_url(
            self.deployment.owner("standby-router" if primary else "router").id
        )
        lease_options = ["--lease-url", routers.witness_url]
        fleet = context.outputs("fleet-limits") / "fleet.json"
        engines = {
            role: context.product("engine_identity", role) for role in self.deployment.engines()
        }
        unit_settings = {"url": url, "standby_of": peer, "lease": lease_options}
        state = {
            "fleet_sha256": file_digest(fleet),
            "engines": engines,
            "settings": unit_settings,
            "mounts": remote.mount_layout(),
        }
        if primary:
            self._stop_other_lease_standby(context, ssh, lease_options)
        previous = context.previous
        if previous is not None and previous["status"] == PASSED:
            kept = self._readmit(context, host, units, previous, state, url, peer)
            if kept is not None:
                self._measure(context, host, env, remote_dir, (url, peer), values)
                return kept
        stopped = []
        halted = None
        if primary:
            outdated, halted = self._stop_outdated_standby(context, ssh, state, lease_options)
            if outdated:
                stopped.append(self.deployment.owner("standby-router"))
        try:
            started, lease = self._start_paired(context, host, units, stopped, peer, fleet)
        except BaseException as error:
            if halted:
                self._resume_standby_router(context, ssh, host, units, halted, error)
            raise
        if halted:
            self._remove_standby_router(context, ssh, halted)
        journal = self.deployment.remote(context) + "/journal.jsonl"
        ssh_target.write_json(
            context.directory / "router.json",
            {**state, "url": url, "lease": lease, "journal": journal},
        )
        self._measure(context, host, env, remote_dir, (url, peer), values)
        identity = {"host": host.id, **started.record()}
        return Outcome({"router_identity": identity}, ({"name": "router", **identity},))

    def _start_paired(
        self,
        context: StageContext,
        host: Host,
        units: supervision.Containers,
        stopped: list[Host],
        peer: str,
        fleet: Path,
    ) -> tuple[supervision.DockerContainer, dict[str, Any]]:
        """Start a pair's router, the primary after any lease wait; return it and the lease."""
        primary = self.deployment.router_role(host.id) == "router"
        url = self.deployment.router_url(host.id)
        env, remote_dir, package = self.deployment.package_of(context)
        ssh = self.deployment.ssh(context, env)
        routers = pair(self.deployment.env)
        lease_options = ["--lease-url", routers.witness_url]
        lease = self._lease_state(context, ssh, host, remote_dir, routers)
        own = primary and lease["live"] and self.deployment.supervised.holds(lease, host)
        if own and self.deployment.supervised.stop_earlier(context, units, "router"):
            self.deployment.announce(
                f"router-start: {host.id}'s router of the earlier attempt holds the lease; "
                "stopped it so its lease can age out"
            )
            stopped.append(host)
            lease = self._lease_state(context, ssh, host, remote_dir, routers)
        if primary and (hold := float(lease.get("hold_s") or 0)) > 0:
            self.deployment.announce(
                f"router-start: the witness, started without its state file, grants no lease "
                f"for another {hold:.0f}s of its {DEFAULT_MAX_TTL_S:g}s hold; {host.id}'s router "
                "starts then"
            )
            self.deployment.pause(hold)
            lease = self._lease_state(context, ssh, host, remote_dir, routers)
        for _ in range(3):
            if not primary or lease.get("holder") is None:
                break
            if lease["live"] and not any(
                self.deployment.supervised.holds(lease, router) for router in stopped
            ):
                break
            expired = lease["now"] - lease["expires_at"]
            wait = MAX_HANDOFF_AGE_S + DEFAULT_SAFETY_MARGIN_S - expired
            if wait <= 0:
                break
            self.deployment.announce(
                f"router-start: the lease expired {expired:.0f}s ago and a standby may still "
                f"take it over; {host.id}'s router starts in {wait:.0f}s"
            )
            self.deployment.pause(wait)
            lease = self._lease_state(context, ssh, host, remote_dir, routers)
        address = urlsplit(url)
        argv = [
            "narwhal-serve",
            "--fleet",
            "{root}/" + self.deployment.measurement.limits_path(context),
            "--host",
            str(address.hostname),
            "--port",
            str(address.port),
            "--journal",
            "{root}/" + self.deployment.remote(context) + "/journal.jsonl",
            *lease_options,
            "--router-id",
            host.id,
            "--standby-of",
            peer,
            "--deployment-status",
            "{root}/" + deployment_status.HOST_PATH,
        ]
        if primary:
            argv.append("--first-start-primary")
        started = self.deployment.supervised.supervise(
            context,
            host,
            "router",
            argv,
            self.deployment.role_env(package, self.deployment.router_role(host.id)),
            [(url + "/health", ssh_target.HEALTH_SECONDS)],
            self._router_stop_timeout(fleet),
        )
        return started, lease

    def _resume_standby_router(
        self,
        context: StageContext,
        ssh: SSH,
        host: Host,
        units: supervision.Containers,
        halted: str,
        error: BaseException,
    ) -> None:
        """Restart the stopped standby router unless a router is running on the primary's host.

        The standby shares the run's lease store, so it cannot serve until it holds the lease.
        """
        standby = self.deployment.owner("standby-router")
        container = halted[:12]
        unchecked = ""
        try:
            if units.running("router"):
                error.add_note(
                    f"a router is still running on {host.id}, so the standby router on "
                    f"{standby.id} stays stopped; start it there with `docker start {container}`"
                )
                return
        except (supervision.SupervisionError, RemoteError, RemoteTimeout, OSError) as failure:
            unchecked = f"could not check whether a router is running on {host.id} ({failure})"
        resumed: bool | None = None
        failed: Exception | None = None
        try:
            resumed = self.deployment.supervised.supervisor(
                ssh, standby, context.stage, context.run_id
            ).resume("router", halted)
        except (supervision.SupervisionError, RemoteError, RemoteTimeout, OSError) as failure:
            failed = failure
        if unchecked:
            restarted = (
                f"; restarted the stopped standby router on {standby.id} without that check, "
                "because it cannot serve until it holds the lease"
            )
            error.add_note(unchecked + (restarted if resumed else ""))
        if failed is not None:
            error.add_note(
                f"could not restart the stopped standby router {container} on {standby.id}: "
                f"{failed}; start it there with `docker start {container}`"
            )
        elif not resumed:
            error.add_note(
                f"did not restart the stopped standby router {container}: it was removed, "
                f"replaced or is already running; check `docker ps -a` on {standby.id}"
            )
        else:
            self.deployment.announce(
                f"router-start: the router on {host.id} failed to start; restarted the stopped "
                f"standby router on {standby.id}, which serves after it acquires the lease and its "
                "takeover checks pass"
            )

    def _remove_standby_router(self, context: StageContext, ssh: SSH, halted: str) -> None:
        standby = self.deployment.owner("standby-router")
        units = self.deployment.supervised.supervisor(ssh, standby, context.stage, context.run_id)
        try:
            units.remove("router", halted)
        except (supervision.SupervisionError, RemoteError, RemoteTimeout, OSError) as error:
            self.deployment.announce(
                f"router-start: could not remove the stopped router container {halted[:12]} on "
                f"{standby.id}: {error}; remove it there with `docker rm {halted[:12]}`"
            )

    def _stop_other_lease_standby(
        self, context: StageContext, ssh: SSH, lease_options: Sequence[str]
    ) -> None:
        before = self._standby_router_record(context)
        if before is None or self._same_lease(before[1], lease_options):
            return
        standby = self.deployment.owner("standby-router")
        units = self.deployment.supervised.supervisor(ssh, standby, context.stage, context.run_id)
        if units.discard("router"):
            self.deployment.announce(
                f"router-start: the standby router on {standby.id} uses other lease options; "
                "removed it so that it cannot acquire the previous lease while the primary starts"
            )

    def _stop_outdated_standby(
        self,
        context: StageContext,
        ssh: SSH,
        state: Mapping[str, Any],
        lease_options: Sequence[str],
    ) -> tuple[bool, str | None]:
        """Stop the standby router when its fleet file or engines differ from the run's.

        Returns whether the router was stopped and, when the router uses the run's lease options,
        the ID of its retained container, which a failed primary start restarts.
        """
        before = self._standby_router_record(context)
        if before is None or all(before[1].get(key) == state[key] for key in OWNED_STATE):
            return False, None
        standby = self.deployment.owner("standby-router")
        units = self.deployment.supervised.supervisor(ssh, standby, context.stage, context.run_id)
        if self._same_lease(before[1], lease_options):
            halted = units.halt("router")
            stopped = halted is not None
        else:
            halted, stopped = None, units.discard("router")
        if stopped:
            self.deployment.announce(
                f"router-start: the standby router on {standby.id} serves another fleet file or "
                "other engines; stopped it so that the primary's router can acquire the lease"
            )
        return stopped, halted

    @staticmethod
    def _same_lease(router: Mapping[str, Any], lease_options: Sequence[str]) -> bool:
        recorded = router.get("settings")
        return isinstance(recorded, dict) and recorded.get("lease") == list(lease_options)

    def _standby_router_record(
        self, context: StageContext
    ) -> tuple[Mapping[str, Any], dict[str, Any]] | None:
        record = context.sibling(self.deployment.owner("standby-router").id)
        if record is None or not record.get("directory"):
            return None
        earlier = self.deployment.directory / record["directory"] / "router.json"
        return record, ssh_target.read_json(earlier) if earlier.is_file() else {}

    @staticmethod
    def _router_stop_timeout(fleet: Path) -> int:
        return supervision.stop_timeout(router_settings.drain_seconds(ssh_target.read_json(fleet)))

    def _single_router(
        self,
        context: StageContext,
        host: Host,
        units: supervision.Containers,
        values: Settings,
        url: str,
    ) -> Outcome:
        env, remote_dir, package = self.deployment.package_of(context)
        fleet = context.outputs("fleet-limits") / "fleet.json"
        engines = {
            role: context.product("engine_identity", role) for role in self.deployment.engines()
        }
        state = {
            "fleet_sha256": file_digest(fleet),
            "engines": engines,
            "settings": {"url": url},
            "mounts": remote.mount_layout(),
        }
        previous = context.previous
        if previous is not None and previous["status"] == PASSED:
            kept = self._readmit(context, host, units, previous, state, url)
            if kept is not None:
                self._measure(context, host, env, remote_dir, (url,), values)
                return kept
        address = urlsplit(url)
        argv = [
            "narwhal-serve",
            "--fleet",
            "{root}/" + self.deployment.measurement.limits_path(context),
            "--host",
            str(address.hostname),
            "--port",
            str(address.port),
            "--journal",
            "{root}/" + self.deployment.remote(context) + "/journal.jsonl",
            "--router-id",
            host.id,
            "--deployment-status",
            "{root}/" + deployment_status.HOST_PATH,
        ]
        started = self.deployment.supervised.supervise(
            context,
            host,
            "router",
            argv,
            self.deployment.role_env(package, "router"),
            [(url + "/health", ssh_target.HEALTH_SECONDS)],
            self._router_stop_timeout(fleet),
        )
        journal = self.deployment.remote(context) + "/journal.jsonl"
        ssh_target.write_json(
            context.directory / "router.json",
            {**state, "url": url, "lease": None, "journal": journal},
        )
        self._measure(context, host, env, remote_dir, (url,), values)
        identity = {"host": host.id, **started.record()}
        return Outcome({"router_identity": identity}, ({"name": "router", **identity},))

    def _lease_state(
        self, context: StageContext, ssh: SSH, host: Host, remote_dir: str, routers: Pair
    ) -> dict[str, Any]:
        script = ssh_target.host_http(
            remote_dir, "witness", routers.witness_url, role=self.deployment.router_role(host.id)
        )
        shell = remote.ImageShell(ssh, lambda host: self.deployment.container_of(context, host))
        state = json.loads(shell.run(host, context.stage, "read the pair's lease", script))
        live = state.get("holder") is not None and state["expires_at"] > state["now"]
        holder = state.get("holder") or "no router"
        self.deployment.announce(
            f"router-start: the lease is {'held by ' + holder if live else 'free'}; "
            f"{host.id}'s router starts and {'shadows it' if live else 'may claim it'}"
        )
        return {**state, "live": live}

    def _measure(
        self,
        context: StageContext,
        host: Host,
        env: Mapping[str, str],
        remote_dir: str,
        urls: Sequence[str],
        values: Settings,
    ) -> None:
        ssh = self.deployment.image_ssh(context, env)
        deadline = time.monotonic() + ssh_target.READY_SECONDS
        controlling = None
        while controlling is None:
            for candidate in urls:
                answered = ssh.run(
                    host,
                    context.stage,
                    "ask which router controls the fleet",
                    ssh_target.host_http(remote_dir, "controls", candidate),
                )
                if answered == "true":
                    controlling = candidate
                    break
            else:
                if time.monotonic() >= deadline:
                    raise CheckFailed(
                        "no router of the pair controlled the fleet within "
                        f"{ssh_target.READY_SECONDS}s; "
                        "read each router's /ready reason"
                    )
                time.sleep(READY_POLL_SECONDS)
        self.router_responses(context, host, env, remote_dir, controlling, True)
        self._overhead(context, host, env, remote_dir, controlling, values)

    def _overhead(
        self,
        context: StageContext,
        host: Host,
        env: Mapping[str, str],
        remote_dir: str,
        url: str,
        values: Settings,
    ) -> None:
        fleet = ssh_target.read_json(context.outputs("fleet-limits") / "fleet.json")
        body = json.dumps({"model": fleet["model"], "prompt": _COMPLETION_PROMPT, "max_tokens": 32})
        script = ssh_target.host_http(
            remote_dir,
            "overhead",
            url,
            "--completion",
            body,
            "--requests",
            str(OVERHEAD_REQUESTS),
            "--concurrency",
            str(OVERHEAD_CONCURRENCY),
            "--limit",
            f"{values.router_overhead_s:g}",
            "--rounds",
            str(OVERHEAD_ROUNDS),
            "--warmup",
            str(OVERHEAD_WARMUP),
            role=self.deployment.router_role(host.id),
        )
        ssh = self.deployment.image_ssh(context, env)
        output = ssh.run(host, context.stage, "measure the router overhead", script)
        remote.write(context.directory, remote.files(output))
        measured = ssh_target.read_json(context.directory / "overhead.json")
        if measured.get("problem"):
            raise CheckFailed(f"{measured['problem']}; the terms are in overhead.json")
        rounds = ", ".join(f"{r['overhead_seconds']:.4f}s" for r in measured["rounds"])
        self.deployment.announce(
            f"router-start: median router overhead {measured['overhead_seconds']:.4f}s over "
            f"{len(measured['rounds'])} rounds of {OVERHEAD_REQUESTS} requests ({rounds}), "
            f"within {values.router_overhead_s:g}s"
        )

    def _readmit(
        self,
        context: StageContext,
        host: Host,
        units: supervision.Containers,
        previous: Mapping[str, Any],
        state: Mapping[str, Any],
        url: str,
        peer: str | None = None,
    ) -> Outcome | None:
        earlier = self.deployment.directory / previous["directory"] / "router.json"
        recorded = previous["products"].get("router_identity")
        if not earlier.is_file() or recorded is None:
            return None
        before = ssh_target.read_json(earlier)
        if before["fleet_sha256"] != state["fleet_sha256"]:
            return None
        if before.get("settings") != state["settings"]:
            self.deployment.announce(
                f"router-start: {host.id}'s router runs with other router pair settings; it "
                "starts again with the run's"
            )
            return None
        if before.get("mounts") != state["mounts"]:
            self.deployment.announce(
                f"router-start: {host.id}'s router runs with the container mounts of another "
                "Narwhal version; it starts again with the current ones"
            )
            return None
        identity = supervision.identity_from_record(recorded)
        observation = units.check(identity)  # type: ignore[arg-type]
        if observation.state != "running":
            return None
        env, remote_dir, _ = self.deployment.package_of(context)
        ssh = self.deployment.image_ssh(context, env)
        controlling = None
        for candidate in (url, peer) if peer else (url,):
            controls = ssh.run(
                host,
                context.stage,
                "ask whether the router controls the fleet",
                ssh_target.host_http(remote_dir, "controls", candidate),
            )
            if controls == "true":
                controlling = candidate
                break
        if controlling is not None:
            iids, engines = target_stages.restarted_engines(
                self.deployment.directory / previous["directory"], before, state
            )
            through = "" if controlling == url else f" through {urlsplit(controlling).netloc}"
            self.deployment.announce(
                f"router-start: readmitting {', '.join(iids) or 'no engines'}{through}"
            )
            output = ssh.run(
                host,
                context.stage,
                "readmit restarted engines",
                ssh_target.host_http(
                    remote_dir,
                    "readmit",
                    controlling,
                    str(READMIT_SECONDS),
                    *engines,
                    role=self.deployment.router_role(host.id),
                ),
            )
            remote.write(context.directory, remote.files(output))
        else:
            self.deployment.announce(
                "router-start: no router of the pair controls the fleet; readmits none"
            )
        ssh_target.write_json(context.directory / "router.json", {**before, **state})
        current = observation.identity
        assert current is not None
        kept = {"host": host.id, **current.record()}
        return Outcome({"router_identity": kept}, ({"name": "router", **kept},))

    def router_responses(
        self,
        context: StageContext,
        host: Host,
        env: Mapping[str, str],
        remote_dir: str,
        url: str,
        completion: bool,
        *,
        serving: bool = False,
    ) -> None:
        """Record the responses of a router, with one completion on request."""
        fleet = ssh_target.read_json(context.outputs("fleet-limits") / "fleet.json")
        body = json.dumps({"model": fleet["model"], "prompt": _COMPLETION_PROMPT, "max_tokens": 32})
        args = ["responses", url] + (["--completion", body] if completion else [])
        args += ["--serving"] if serving else []
        role = None if serving else self.deployment.router_role(host.id)
        script = ssh_target.host_http(remote_dir, *args, role=role)
        output = self.deployment.image_ssh(context, env).run(
            host, context.stage, "check the router", script
        )
        remote.write(context.directory / "router", remote.files(output))

    def router_running(self, instance: str, recorded: Any) -> Any:
        """Router identity confirmed on its host, with its health checked after a restart."""
        url = self.deployment.router_url(instance)
        _, remote_dir, _ = self.deployment.recorded_package()
        return self.confirmed(
            recorded,
            "router-start",
            lambda ssh, host: self.deployment.supervised.wait(
                remote.ImageShell(ssh, self.deployment.live_container),
                host,
                "router-start",
                url + "/health",
                ssh_target.HEALTH_SECONDS,
                remote_dir,
            ),
        )

    def witness_running(self, instance: str, recorded: Any) -> Any:
        """Witness identity confirmed on its host, with its health checked after a restart."""
        url = pair(self.deployment.env).witness_url
        _, remote_dir, _ = self.deployment.recorded_package()
        return self.confirmed(
            recorded,
            "witness-start",
            lambda ssh, host: self.deployment.supervised.wait(
                remote.ImageShell(ssh, self.deployment.live_container),
                host,
                "witness-start",
                url + "/health",
                ssh_target.HEALTH_SECONDS,
                remote_dir,
            ),
        )

    def link_now(self, instance: str, recorded: Any) -> Any:
        """Fingerprint of each sample of a fabric edge as observed now."""
        plan = self.deployment.recorded_fabric()
        edge = next(edge for edge in plan.edges() if edge.name == instance)
        return {
            observation.sample.name: observation.fingerprint
            for observation in fabric.observe(plan, self.deployment.live_image_ssh(rdma=True), edge)
        }

    def confirmed(
        self,
        recorded: Mapping[str, Any],
        stage: str,
        verify: Callable[[SSH, Host], None],
        instance: str = "",
    ) -> Any:
        """Identity of a supervised container that runs, or that restarted and passed its check."""
        host = self.deployment.host(str(recorded["host"]))
        ssh = self.deployment.live_ssh(instance)
        units = self.deployment.supervised.supervisor(ssh, host, stage, self.deployment.run_id())
        identity = supervision.identity_from_record(recorded)
        if self.deployment.dry:
            observation = units.check(identity)  # type: ignore[arg-type]
            if observation.state == "running":
                return dict(recorded)
            if observation.state == "restarted" and observation.identity is not None:
                return Refreshed({"host": host.id, **observation.identity.record()}, checked=False)
            return None
        try:
            current = units.confirm(identity, lambda _: verify(ssh, host))  # type: ignore[arg-type]
        except supervision.NotRestarted as error:
            if not error.gone:
                self.deployment.announce(f"{stage}: {error}")
                return None
            with self._gone_lock:
                first = stage not in self._gone
                self._gone.add(stage)
            if first:
                self.deployment.announce(f"{stage}: {GONE}")
            return None
        except (supervision.SupervisionError, RemoteError, RemoteTimeout, OSError) as error:
            name = recorded.get("container", "container")
            self.deployment.announce(f"{stage}: the restarted {name} failed: {error}")
            return None
        if current == identity:
            return dict(recorded)
        return Refreshed({"host": host.id, **current.record()})
