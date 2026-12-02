"""The load balancer and monitoring stages and their live checks."""

from __future__ import annotations

import shlex
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from narwhal.files import write_private

from ... import balancer, remote
from ...pipeline import supervision
from ...pipeline.commands import RemoteError
from ...pipeline.runner.context import StageContext
from ...pipeline.runner.contract import Outcome
from ...provision import images
from ...spec.inputs import (
    MONITORING,
    MONITORING_DEFAULTS,
    node_number,
    settings,
)
from ..inputs import pair, paired
from . import deployment as ssh_target

if TYPE_CHECKING:
    from .deployment import Deployment


class Frontends:
    """The load balancer and monitoring stages and their live checks."""

    def __init__(self, deployment: Deployment) -> None:
        self.deployment = deployment

    def load_balancer(self, context: StageContext) -> Outcome:
        """Start HAProxy from `deploy/ha/haproxy.cfg` in front of the pair, and wait for it."""
        routers = pair(self.deployment.env)
        host = self.deployment.owner("load-balancer")
        env, remote_dir, _ = self.deployment.package_of(context)
        ssh = self.deployment.ssh(context, env)
        self.deployment.supervised.stop_moved(context, ssh, host)
        config = balancer.render(
            balancer.shipped(),
            routers.balancer_bind,
            (
                urlsplit(self.deployment.router_url(self.deployment.primary())).netloc,
                urlsplit(routers.standby_url).netloc,
            ),
        )
        write_private(context.directory / "haproxy.cfg", config.encode())
        work = self.deployment.remote(context)
        root = remote_dir
        ssh.run(
            host,
            context.stage,
            "create the attempt directory",
            f"cd {shlex.quote(root)} && mkdir -p {shlex.quote(work)}",
        )
        source = context.directory / "haproxy.cfg"
        remote.upload(ssh, host, context.stage, source, f"{root}/{work}/haproxy.cfg")
        name = f"narwhal-{context.run_id}-load-balancer"
        image = shlex.quote(images.recorded(context.outputs("images", host.id), "haproxy"))
        mount = f'"$PWD"/{shlex.quote(work)}/haproxy.cfg:{balancer.CONTAINER_CONFIG}:ro'
        options = f'--pull never --user "$(id -u):$(id -g)" --network host -v {mount}'
        label = f"--label {supervision.RUN_LABEL}={context.run_id}"
        output = self.deployment.step(
            context,
            host,
            "load-balancer",
            "start HAProxy",
            ssh_target.or_fail(
                f"docker run --rm {options} {image} haproxy -c -f {balancer.CONTAINER_CONFIG}",
                "HAProxy refused its rendered configuration, or Docker could not run it",
            )
            + f" && {{ docker rm --force {name} > /dev/null 2>&1 || true; }} && "
            + ssh_target.or_fail(
                f"docker run --detach --name {name} {label} --restart on-failure {options} "
                f"{image} > /dev/null",
                "Docker could not start the HAProxy container",
            )
            + " && "
            + ssh_target.or_fail(
                f"docker inspect --format '{{{{.Id}}}} {{{{.State.StartedAt}}}}' {name}",
                "Docker could not read the HAProxy container",
            ),
            workdir=False,
            on_failure=f"docker logs --tail 200 {name} > {shlex.quote(work)}/haproxy.log 2>&1 || "
            "true",
        )
        container, started = output.splitlines()[-1].split()
        identity = {"host": host.id, "container_id": container, "started_at": started}
        try:
            ready = routers.balancer_url + "/ready"
            self.deployment.supervised.wait(
                self.deployment.image_ssh(context, env),
                host,
                context.stage,
                ready,
                ssh_target.READY_SECONDS,
                root,
            )
        except RemoteError:
            ssh.run(host, context.stage, "remove HAProxy", f"docker rm --force {name} > /dev/null")
            raise
        self.deployment.routers.router_responses(
            context, host, env, root, routers.balancer_url, True, serving=True
        )
        return Outcome(
            {"load_balancer_identity": identity}, ({"name": "load-balancer", **identity},)
        )

    def monitoring(self, context: StageContext) -> Outcome:
        """Start Prometheus and Grafana on the primary router's host, from the host image."""
        from ....observability.stack.start.stack import PROJECT_LABEL, project_name

        values = settings(self.deployment.env)
        host = self.deployment.host(self.deployment.primary())
        args = [
            "python",
            "-m",
            "narwhal.observability.stack.start.cli",
            "--router-url",
            values.router_url,
        ]
        if paired(self.deployment.env):
            routers = pair(self.deployment.env)
            args += ["--router-url", routers.standby_url, "--targets-url", routers.balancer_url]
            if routers.witness_url:
                args += ["--witness-url", routers.witness_url]
        _, _, package = self.deployment.package_of(context)
        for role in self.deployment.engines():
            sidecar = self.deployment.role_env(package, role).get(
                f"NARWHAL_NODE_{node_number(role)}_ATTESTATION_URL"
            )
            if sidecar:
                address = urlsplit(sidecar)
                args += ["--sidecar-url", f"{address.scheme}://{address.netloc}"]
        # Every setting goes on the command line, so the stack takes the run's inputs.
        listeners = " ".join(
            f"{name}="
            f"{shlex.quote(self.deployment.env.get(name) or MONITORING_DEFAULTS.get(name, ''))}"
            for name in MONITORING
        )
        # A pair passes its load balancer above; the only router serves its own targets: clear it.
        listeners += " NARWHAL_TARGETS_URL="
        env, _, _ = self.deployment.package_of(context)
        output = self.deployment.step(
            context,
            host,
            "router",
            "start the monitoring stack",
            f"env {listeners} " + shlex.join(args),
            workdir=False,
            # The listener checks name the process on a port, which needs the host's PIDs.
            pid_host=True,
        )
        for line in output.splitlines():
            self.deployment.announce(f"monitoring: {line}")
        containers = self.deployment.ssh(context, env).run(
            host,
            context.stage,
            "read the monitoring containers",
            "docker ps --filter "
            + shlex.quote(
                f"label={PROJECT_LABEL}={project_name(self.deployment.env['NARWHAL_FLEET_NAME'])}"
            )
            + " --format '{{.ID}} {{.Label \"com.docker.compose.service\"}}'",
        )
        services = {}
        for line in containers.splitlines():
            if line.strip():
                container, service = line.split()
                services[service] = container
        identity = {"host": host.id, "containers": dict(sorted(services.items()))}
        return Outcome({"monitoring_identity": identity}, ())

    def balancer_running(self, instance: str, recorded: Any) -> Any:
        """Return the HAProxy container, while it runs from the recorded start."""
        return self.deployment.engine_stages.container_state(
            self.deployment.live_ssh(),
            self.deployment.host(recorded["host"]),
            "load-balancer",
            recorded,
        )

    def monitoring_running(self, instance: str, recorded: Any) -> Any:
        """Return the monitoring stack's containers, while each recorded one still runs."""
        containers = " ".join(shlex.quote(cid) for cid in recorded["containers"].values())
        output = self.deployment.live_ssh().run(
            self.deployment.host(recorded["host"]),
            "monitoring",
            "read the monitoring containers",
            f"docker inspect --format '{{{{.State.Running}}}}' {containers} 2> /dev/null || true",
        )
        running = output.split()
        if len(running) != len(recorded["containers"]) or set(running) != {"true"}:
            return None
        return recorded
