"""Engine and attestation sidecar stages of an SSH deployment."""

from __future__ import annotations

import contextlib
import json
import shlex
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from narwhal.files import digest as file_digest

from ... import remote
from ...launch_engine.start import USED_RECORDS
from ...pipeline import supervision
from ...pipeline.commands import stage_limit
from ...pipeline.run_record import key
from ...pipeline.runner.context import StageContext
from ...pipeline.runner.contract import Outcome, Spent
from ...provision import images
from ...spec.hosts import SSH, Host
from ...spec.inputs import (
    RELEASE,
    node_number,
)
from ...spec.role_env import ATTESTATION_KEY_PATH
from . import deployment as ssh_target

if TYPE_CHECKING:
    from .deployment import Deployment


START_MARGIN_SECONDS = 60


class Engines:
    """Stage actions and live probes of the engines and their sidecars."""

    def __init__(self, deployment: Deployment) -> None:
        self.deployment = deployment
        self._former_lock = threading.Lock()
        self._former_stopped = False

    def roles(self, context: StageContext) -> Outcome:
        """Write the role files of every host and copy the files of this host to it."""
        env = self.deployment.stage_env(context.outputs("discover"))
        hosts = ssh_target.load_hosts(Path(env["NARWHAL_HOSTS"]), env)
        host = next(h for h in hosts if h.id == context.instance)
        roles = context.directory / images.ROLES
        images.write_roles(hosts, env, roles, env[RELEASE[1]])
        files = images.copy(
            self.deployment.ssh(context, env),
            host,
            roles / host.id,
            images.remote_dir(context.run_id),
            images.helper_names(env),
        )
        return Outcome({"role_files": {"host": host.id, "files": files}})

    def role_files_now(self, instance: str, recorded: Any) -> Any:
        """Recorded role files when the host still holds each of them."""
        missing = self.deployment.live_ssh(instance).run(
            self.deployment.host(recorded["host"]),
            "roles",
            "check the role files",
            images.missing_script(images.remote_dir(self.deployment.run_id()), recorded["files"]),
        )
        return None if missing.strip() else recorded

    def engine_inspect(self, context: StageContext) -> None:
        """Inspect the engine host after stopping the engine and sidecar of this run."""
        role = context.instance
        work = self.deployment.remote(context)
        with self._former_lock:
            if not self._former_stopped:
                ssh = self.deployment.ssh(context)
                self.deployment.supervised.stop_former_engines(context, ssh)
                self._former_stopped = True
        self._release_role(context, role)
        self.deployment.step(
            context,
            self.deployment.owner(role),
            role,
            "inspect the engine host",
            f"narwhal-engine inspect-host --out {shlex.quote(work + '/inspection')}",
            returns={"inspection/": f"{work}/inspection"},
            gpus=self._accelerators(context, role),
        )

    def _accelerators(self, context: StageContext, role: str) -> str:
        _, _, roles = self.deployment.package_of(context)
        launch = ssh_target.read_json(
            roles / self.deployment.owner(role).id / f"engine-launch.{role}.json"
        )
        return "rocm" if launch.get("gpu_visibility_env") == "ROCR_VISIBLE_DEVICES" else "cuda"

    def _release_role(self, context: StageContext, role: str) -> None:
        from ...pipeline import run_record

        stages = run_record.read(self.deployment.directory)["stages"]
        ssh = self.deployment.ssh(context)
        known = {host.id: host for host in self.deployment.hosts()}

        def recorded_host(process: Mapping[str, Any]) -> Host:
            return known.get(str(process.get("host")), self.deployment.owner(role))

        for process in (stages.get(key("sidecar-start", role)) or {}).get("processes", []):
            host = recorded_host(process)
            units = self.deployment.supervised.supervisor(ssh, host, context.stage, context.run_id)
            with contextlib.suppress(supervision.IdentityMismatch):
                if units.stop(supervision.identity_from_record(process)):  # type: ignore[arg-type]
                    self.deployment.announce(
                        f"{role}: stopped this run's sidecar for the inspection"
                    )
        for process in (stages.get(key("engine-start", role)) or {}).get("processes", []):
            host = recorded_host(process)
            if self.remove_container(ssh, host, context.stage, process, role) is not None:
                self.deployment.announce(
                    f"{role}: removed this run's engine container for the inspection"
                )

    def engine_prepare(self, context: StageContext) -> Outcome:
        """Prepare the launch plan of an engine on its host."""
        role = context.instance
        launch = f"{self.deployment.remote(context)}/launch"
        self.deployment.step(
            context,
            self.deployment.owner(role),
            role,
            "prepare the launch plan",
            f"narwhal-engine prepare --out {shlex.quote(launch)}",
            returns={"launch.json": f"{launch}/launch.json"},
        )
        return Outcome(
            {
                "launch": {
                    "host": self.deployment.owner(role).id,
                    "directory": launch,
                    "plan_sha256": file_digest(context.directory / "launch.json"),
                }
            }
        )

    def engine_check(self, context: StageContext) -> None:
        """Check the engine image and the launch plan on the host."""
        role = context.instance
        launch = self.deployment.launch(context, role)
        self.deployment.step(
            context,
            self.deployment.owner(role),
            role,
            "check the image and plan",
            f"narwhal-engine check --run {shlex.quote(launch)}",
            returns={
                "checked.json": f"{launch}/checked.json",
                "image-check.log": f"{launch}/image-check.log",
            },
        )

    def engine_start(self, context: StageContext) -> Outcome:
        """Start the engine container and wait for its health endpoint."""
        role = context.instance
        host = self.deployment.owner(role)
        launch = shlex.quote(self.deployment.launch(context, role))
        env, _, _ = self.deployment.package_of(context)
        ready = int(stage_limit(env, "engine-start")) - START_MARGIN_SECONDS
        if ready < 1:
            raise ValueError(
                f"the engine-start stage limit leaves no time for readiness; raise it above "
                f"{START_MARGIN_SECONDS} seconds"
            )
        self._spent_launch(context, host, launch)
        self._stop_previous_engine(context, host)
        work = self.deployment.remote(context)
        command = (
            f"narwhal-engine start --run {launch} --ready-seconds {ready} --replace-unrecorded"
        )
        cleanup = (
            f"if test -e {launch}/container.id; then cid=$(cat {launch}/container.id); "
            f"narwhal-engine logs --run {launch} > {shlex.quote(work)}/engine.log 2>&1 || true; "
            f'docker rm --force "$cid" > /dev/null 2>&1 || true; fi'
        )
        self.deployment.step(
            context,
            host,
            role,
            "start the engine and wait for its health endpoint",
            command,
            returns={
                "container.id": f"{self.deployment.launch(context, role)}/container.id",
                "container-start.json": (
                    f"{self.deployment.launch(context, role)}/container-start.json"
                ),
                "engine.log": f"{work}/engine.log",
            },
            on_failure=cleanup,
        )
        record = ssh_target.read_json(context.directory / "container-start.json")
        identity = {
            "host": host.id,
            "container_id": record["container_id"],
            "started_at": record["started_at"],
        }
        return Outcome({"engine_identity": identity}, ({"name": role, **identity},))

    def _spent_launch(self, context: StageContext, host: Host, launch: str) -> None:
        names = " ".join(USED_RECORDS)
        output = self.deployment.ssh(context).run(
            host,
            context.stage,
            "read the launch directory's container",
            f"cd {shlex.quote(images.remote_dir(context.run_id))} && "
            f'printf "container %s\\n" "$(cat {launch}/container.id 2> /dev/null)" && '
            f"for name in {names}; do test -e {launch}/$name && echo used $name; done; true",
        )
        lines = output.splitlines()
        cid = lines[0].removeprefix("container").strip() if lines else ""
        used = [line.split(" ", 1)[1] for line in lines[1:] if line.startswith("used ")]
        previous = (context.previous or {}).get("products", {}).get("engine_identity") or {}
        if cid and previous.get("container_id") == cid:
            raise Spent("launch", context.instance, f"it already started container {cid}")
        if not used:
            return
        if cid:
            self.deployment.ssh(context).run(
                host,
                context.stage,
                "remove the container an unrecorded start left",
                f"docker rm --force {shlex.quote(cid)} > /dev/null 2>&1 || true",
            )
        raise Spent("launch", context.instance, f"it holds {used[0]} from an earlier engine")

    def _stop_previous_engine(self, context: StageContext, host: Host) -> None:
        previous = (context.previous or {}).get("products", {}).get("engine_identity")
        if not previous:
            return
        state = self.remove_container(
            self.deployment.ssh(context), host, context.stage, previous, "earlier engine"
        )
        if state is not None:
            self.deployment.announce(
                f"{context.instance}: removed the engine container of the earlier start ({state})"
            )

    @staticmethod
    def remove_container(
        ssh: SSH, host: Host, stage: str, identity: Mapping[str, Any], name: str
    ) -> str | None:
        """Remove a container and return its earlier state, None when it was gone."""
        cid = shlex.quote(identity["container_id"])
        output = ssh.run(
            host,
            stage,
            f"remove the {name} container",
            f"state=$(docker inspect --format '{{{{.State.Running}}}}' {cid} 2> /dev/null) || "
            f"{{ {remote.REQUIRE_DOCKER}; echo gone; exit 0; }}; "
            f"docker rm --force {cid} > /dev/null && "
            f'{{ test "$state" = true && echo running || echo stopped; }}',
        )
        return None if output.strip() in ("", "gone") else output.strip()

    @staticmethod
    def container_state(ssh: SSH, host: Host, stage: str, identity: Mapping[str, Any]) -> Any:
        """Recorded identity of a container that still runs from its recorded start."""
        output = ssh.run(
            host,
            stage,
            "read the engine container",
            "docker inspect --format '{{.State.Running}} {{.State.StartedAt}}' "
            f"{shlex.quote(identity['container_id'])} 2> /dev/null || "
            f"{{ {remote.REQUIRE_DOCKER}; echo gone; }}",
        )
        return identity if output == f"true {identity['started_at']}" else None

    def engine_probe(self, context: StageContext) -> None:
        """Probe the live engine over HTTP."""
        role = context.instance
        launch = shlex.quote(self.deployment.launch(context, role))
        work = self.deployment.remote(context)
        self.deployment.step(
            context,
            self.deployment.owner(role),
            role,
            "probe the live engine",
            f"narwhal-engine probe --run {launch} --out {shlex.quote(work + '/probe')}",
            returns={"probe/": f"{work}/probe"},
        )

    def launch_usable(self, instance: str, recorded: Any) -> Any:
        """Recorded launch when its plan is unchanged and its engine still runs."""
        from ...pipeline import run_record

        launch = shlex.quote(recorded["directory"])
        _, remote_dir, _ = self.deployment.recorded_package()
        script = f"""cd {shlex.quote(remote_dir)}
test -f {launch}/launch.json || {{ echo missing; exit 0; }}
sha256sum {launch}/launch.json | cut -d' ' -f1
test -e {launch}/container.id || {{ echo unstarted; exit 0; }}
cid=$(cat {launch}/container.id)
echo "container $cid"
docker inspect --format '{{{{.State.Running}}}} {{{{.State.StartedAt}}}}' "$cid" 2> /dev/null ||
  {{ {remote.REQUIRE_DOCKER}; echo gone; }}
cat {launch}/container-start.json 2> /dev/null || echo '{{}}'
"""
        output = (
            self.deployment.live_ssh(instance)
            .run(
                self.deployment.host(recorded["host"]),
                "engine-prepare",
                f"check the {instance} launch",
                script,
            )
            .splitlines()
        )
        if not output or output[0] == "missing" or output[0] != recorded["plan_sha256"]:
            return None
        if output[1:2] == ["unstarted"]:
            return recorded
        cid = output[1].removeprefix("container").strip() if len(output) > 1 else ""
        entry = run_record.read(self.deployment.directory)["stages"].get(
            key("engine-start", instance)
        )
        engine = ((entry or {}).get("products") or {}).get("engine_identity") or {}
        if cid != engine.get("container_id"):
            return recorded
        try:
            start = json.loads("\n".join(output[3:]))
        except ValueError:
            return None
        return recorded if output[2:3] == [f"true {start.get('started_at')}"] else None

    def engine_running(self, instance: str, recorded: Any) -> Any:
        """Recorded engine identity when its container still runs."""
        return self.container_state(
            self.deployment.live_ssh(instance),
            self.deployment.host(recorded["host"]),
            "engine-start",
            recorded,
        )

    def sidecar_start(self, context: StageContext) -> Outcome:
        """Start the attestation sidecar of an engine."""
        role = context.instance
        host = self.deployment.owner(role)
        _, _, package = self.deployment.package_of(context)
        environment = self.deployment.role_env(package, role)
        url = environment.get(f"NARWHAL_NODE_{node_number(role)}_ATTESTATION_URL", "")
        if not url:
            raise ValueError(f"{role}: its role environment names no attestation URL")
        launch = self.deployment.launch(context, role)
        started = self.deployment.supervised.supervise(
            context,
            host,
            f"sidecar-{node_number(role)}",
            (
                "python",
                "-m",
                "narwhal.deployment.attestation_contract.cli",
                "serve",
                "--run",
                "{root}/" + launch,
                "--key-file",
                "{root}/" + ATTESTATION_KEY_PATH,
            ),
            environment,
            [(url, ssh_target.HEALTH_SECONDS)],
            launch=launch,
        )
        identity = {"host": host.id, **started.record()}
        return Outcome(
            {"sidecar_identity": identity}, ({"name": f"sidecar-{node_number(role)}", **identity},)
        )

    def sidecar_verify(self, context: StageContext) -> None:
        """Verify the attestation of the sidecar against the live engine."""
        role = context.instance
        launch = shlex.quote(self.deployment.launch(context, role))
        work = shlex.quote(self.deployment.remote(context))
        cli = "python -m narwhal.deployment.attestation_contract.cli"
        self.deployment.step(
            context,
            self.deployment.owner(role),
            role,
            "verify the sidecar against the live engine",
            f"{{ {cli} verify --run {launch} && "
            + ssh_target.or_fail(
                f'cp -R "$(ls -dt {launch}/attestation-check-* | head -n 1)" {work}/check',
                "cannot copy the sidecar's verification evidence",
            )
            + "; }",
            returns={"check/": f"{self.deployment.remote(context)}/check"},
        )

    def sidecar_running(self, instance: str, recorded: Any) -> Any:
        """Sidecar identity confirmed on the host and verified again after a restart."""
        _, remote_dir, _ = self.deployment.recorded_package()
        entry = self.deployment.status.recorded_entry("engine-prepare", instance)
        launch = shlex.quote(entry["products"]["launch"]["directory"])

        def verify(ssh: SSH, host: Host) -> None:
            shell = remote.ImageShell(ssh, self.deployment.live_container)
            shell.run(
                host,
                "sidecar-verify",
                f"verify the restarted {instance} sidecar",
                remote.prelude(remote_dir, instance)
                + f"python -m narwhal.deployment.attestation_contract.cli verify --run {launch}",
            )

        return self.deployment.routers.confirmed(recorded, "sidecar-start", verify, instance)
