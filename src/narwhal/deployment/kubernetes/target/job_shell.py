"""The SSH runner's `run` over gate Jobs, for the fabric stages' host scripts."""

from __future__ import annotations

import shlex
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, cast

from narwhal.runtime.kubernetes_api import (
    CONFIG_MAP,
    JOB,
)

from ... import kubernetes_gate, remote
from ...capacity import fabric
from ...pipeline.runner.context import StageContext
from ...pipeline.runner.contract import Interrupted
from ...spec.hosts import Host
from .. import jobs, placement
from .contexts import LiveContext

if TYPE_CHECKING:
    from .deployment import KubernetesDeployment


def model_config(deployment: KubernetesDeployment, role: str) -> bytes:
    """Return the model configuration discovery read from `role`'s model volume."""
    return (
        deployment.recorded("discover") / "inspection" / role / "model-config.json"
    ).read_bytes()


class JobShell:
    """The SSH runner's `run` over gate Jobs, for the fabric stages' host scripts."""

    def __init__(
        self,
        deployment: KubernetesDeployment,
        context: StageContext | None,
        *,
        kind: str = "fabric-probe",
        files: Mapping[str, bytes] | None = None,
    ) -> None:
        self.deployment = deployment
        self.context = context
        self.kind = kind
        self.files = dict(files or {})

    def _gate(self, host: Host, script: str) -> jobs.Gate:
        """Return a Job on the host's node and network that runs `script`."""
        archive = {}
        if self.files:
            archive = {kubernetes_gate.INPUTS: kubernetes_gate.pack(self.files)}
            unpack = (
                "from pathlib import Path; from narwhal.deployment.kubernetes_gate import unpack; "
                f"unpack(Path('{jobs.INPUT}/{kubernetes_gate.INPUTS}'), Path('{jobs.REMOTE_DIR}'))"
            )
            script = f"python -c {shlex.quote(unpack)}\n" + script
        return jobs.Gate(
            self.kind,
            f"{host.id}-{self.kind}",
            ["sh", "-c", script],
            node=host.id,
            files=archive,
            host_network=True,
            plain=True,
        )

    def _context(self) -> StageContext:
        if self.context is None:
            raise ValueError("a live fabric check runs Jobs only within a stage")
        return self.context

    def run(
        self,
        host: Host,
        stage: str,
        operation: str,
        script: str,
        payload: Path | None = None,
        reason: str | None = None,
    ) -> str:
        """Run `script` for `host` in a gate Job and return its output."""
        del stage, operation, payload, reason
        context = self.context
        if context is None:
            context = cast(StageContext, LiveContext(self.deployment.directory))
        return self.deployment.gates.gate(context, self._gate(host, script)).output

    def sample(self, plan: fabric.Fabric, where: str, sample: fabric.Sample) -> bytes:
        """Measure one fabric sample between two nodes in gate Jobs; return the client's output."""
        context = self._context()
        deployment = self.deployment
        for host in (sample.source.host, sample.destination.host):
            fabric._listeners(plan, self, where, host)
        server, client = fabric._client_argv(plan, sample)
        port = plan.test_port
        window = (
            fabric.SERVER_WINDOW_S
            + fabric.TCP_OMIT_S
            + max(fabric.TCP_DURATION_S, fabric.RDMA_DURATION_S)
        )
        server_script = placement.held_hca(sample.destination.rdma, sample.destination_roles)
        server_script += f"""timeout -k 5 {window} {shlex.join(server)} &
pid=$!
until ss -Hltn "sport = :{port}" | grep -q .; do
  kill -0 "$pid" 2> /dev/null ||
    {{ echo "narwhal-host: the {server[0]} server exited" >&2; exit 1; }}
  sleep 0.1
done
echo narwhal-listening
wait "$pid"
"""
        client_script = placement.held_hca(sample.source.rdma, sample.source_roles)
        client_script += f"""status=0
{shlex.join(client)} > /tmp/narwhal-report 2> /tmp/narwhal-client.err || status=$?
cat /tmp/narwhal-client.err >&2
printf 'narwhal-file report %s\\n' "$(base64 -w 0 < /tmp/narwhal-report)"
test "$status" -eq 0 ||
  {{ echo "narwhal-host: the {client[0]} client exited with status $status" >&2; exit 1; }}
"""
        server_gate = jobs.Gate(
            "fabric-server",
            f"{sample.name}-server",
            jobs.shell(server_script),
            node=sample.destination.host.id,
            host_network=True,
            plain=True,
            tcp=sample.source.rdma is None,
        )
        client_gate = jobs.Gate(
            "fabric-client",
            f"{sample.name}-client",
            jobs.shell(client_script),
            node=sample.source.host.id,
            host_network=True,
            plain=True,
            tcp=sample.source.rdma is None,
        )
        [server_name] = deployment.gates.start_gates(context, [server_gate])
        cluster = deployment.cluster(context)
        deadline = deployment.clock() + deployment.limited(jobs.JOB_SECONDS["fabric-server"])
        while True:
            job = cluster.get(JOB, server_name) or {}
            replaced = bool(job) and bool(deployment.gates.replaced(server_name, job))
            if (
                job
                and not replaced
                and "narwhal-listening" in deployment.gates.job_log(cluster, job, finished=False)
            ):
                break
            finished = any(
                c.get("status") == "True"
                for t, c in jobs.status_conditions(job).items()
                if t != "Suspended"
            )
            lost = deployment.node_lost(cluster, server_gate.node or "")
            if not job or replaced or finished or lost or deployment.clock() > deadline:
                deployment.gates.finish_gate(context, server_gate, server_name, where)
                raise jobs.GateFailed(
                    sample.destination.host.id,
                    f"{where} {server[0]} server",
                    4,
                    "the server did not listen",
                    context.directory / "logs",
                )
            deployment.pause(jobs.POLL_SECONDS)
        if getattr(context, "resumed", False) and jobs.finished(cluster.get(JOB, server_name)):
            following = deployment.gates.next_job_name(context, "fabric-client")
            if cluster.get(JOB, following) is None:
                deployment.remove(cluster, JOB, server_name)
                deployment.remove(cluster, CONFIG_MAP, server_name)
                raise Interrupted(
                    f"{where}: the {server[0]} server's window passed while no runner ran"
                )
        [client_name] = deployment.gates.start_gates(context, [client_gate])
        try:
            result = deployment.gates.finish_gate(context, client_gate, client_name, where)
        finally:
            deployment.gates.finish_gate(context, server_gate, server_name, where)
        report = remote.files(result.output).get("report")
        if report is None:
            raise jobs.GateOutputError(f"{where}: the {client[0]} client's log holds no report")
        return report + b"\n"
