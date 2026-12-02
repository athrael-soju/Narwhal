"""Gate Jobs of a stage attempt: create, adopt, wait, read and clean up."""

from __future__ import annotations

import functools
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from narwhal.files import replace_private
from narwhal.runtime.kubernetes_api import (
    CONFIG_MAP,
    JOB,
    POD,
    Conflict,
    KubernetesError,
    LogTooLarge,
    OutcomeUnknown,
    Unavailable,
)

from ... import kubernetes_gate, remote
from ...pipeline.run_record import key
from ...pipeline.runner.context import StageContext
from ...pipeline.runner.contract import Cancelled, Interrupted
from ...spec.topology import GONE
from .. import jobs, placement, rollout
from .. import objects as kubernetes_objects
from ..cluster import Cluster
from ..inputs import (
    FLEET_UID,
    STATE,
)
from ..objects import GateJob, controlled
from . import contexts
from . import deployment as kubernetes_target

if TYPE_CHECKING:
    from .deployment import KubernetesDeployment


JOB_NAME_LABEL = "batch.kubernetes.io/job-name"


CONTROLLER_UID_LABEL = "batch.kubernetes.io/controller-uid"


GRACE_SECONDS = 120


GONE_SECONDS = 120


LOG_TRIES = 5


BACKOFF_SECONDS = 30.0


KEEP_ENV = kubernetes_gate.KEEP_ENV


_KEEP = f"""[ -d "${KEEP_ENV}" ] || exit 4
{{ "$@"; echo "$?" > "${KEEP_ENV}/status"; }} 2>&1 | tee "${KEEP_ENV}/output.log"
exit "$(cat "${KEEP_ENV}/status")"
"""


class GateRuns:
    """Gate Jobs of a stage attempt: create, adopt, wait, read and clean up."""

    def __init__(self, deployment: KubernetesDeployment) -> None:
        self.deployment = deployment
        self._jobs: dict[tuple[str, str, int], list[str]] = {}
        self._uids: dict[str, str] = {}
        self._old_pods: dict[str, list[str]] = {}

    @staticmethod
    def attempt_key(context: StageContext) -> tuple[str, str, int]:
        """Return the key of a stage attempt's Jobs."""
        return (context.stage, context.instance, context.attempt)

    def begin(self, context: StageContext) -> None:
        """Restart the numbering of this attempt's Jobs from the first."""
        self._jobs[self.attempt_key(context)] = []

    def create_job(
        self, cluster: Cluster, job: Mapping[str, Any], *, recorded: str | None = None
    ) -> bool:
        """Create a gate Job, or adopt the one of its name, and return whether it was adopted."""
        name = job["metadata"]["name"]
        self._uids.pop(name, None)
        unknown = False
        for attempt in range(kubernetes_target.WRITE_TRIES):
            try:
                created = cluster.create(JOB, job)
            except (Conflict, OutcomeUnknown) as error:
                unknown = unknown or isinstance(error, OutcomeUnknown)
                live = cluster.get(JOB, name)
                if live is None:
                    if isinstance(error, Conflict) or attempt + 1 == kubernetes_target.WRITE_TRIES:
                        raise
                    # A lost create made nothing, so a Job of this name is another client's.
                    unknown = False
                    continue
                if not controlled(self.deployment.owner(), live):
                    raise ValueError(
                        f"Job {name} exists and another owner controls it; this fleet's gate "
                        "cannot run under its name, so remove it"
                    ) from None
                uid = str(live["metadata"].get("uid") or "")
                if (live.get("metadata") or {}).get("deletionTimestamp"):
                    self.gone(cluster, name)
                    recorded = None
                    continue
                if recorded is not None and uid != recorded:
                    raise jobs.JobReplaced(
                        f"Job {name} was replaced: its uid is {uid}, not {recorded}, the uid of "
                        "the Job this attempt created, so another client made it under the "
                        "name. It is not adopted and its log is not read; the next attempt "
                        "deletes it and runs the gate again"
                    ) from None
                if not jobs.same_gate(live, job):
                    self.deployment.announce(
                        f"Job {name} is another run's or attempt's; replacing it"
                    )
                    self.deployment.remove(cluster, JOB, name)
                    self.gone(cluster, name)
                    recorded = None
                    continue
                if recorded is None and not unknown:
                    self.deployment.announce(
                        f"Job {name} is none this attempt recorded creating; replacing it"
                    )
                    self.deployment.remove(cluster, JOB, name)
                    self.gone(cluster, name)
                    continue
                self._uids[name] = uid
                if recorded is not None:
                    self.deployment.announce(f"adopted Job {name}")
                    return True
                return False
            self._uids[name] = str(created["metadata"]["uid"])
            return False
        raise ValueError(
            f"Job {name} could not be created after {kubernetes_target.WRITE_TRIES} tries"
        )

    def replaced(self, name: str, job: Mapping[str, Any]) -> str:
        """Return why the Job read under `name` is not the gate Job this process made."""
        bound = self._uids.get(name)
        uid = str((job.get("metadata") or {}).get("uid") or "")
        if bound is None:
            return f"Job {name} is no Job this attempt created, so its log is not read"
        if uid != bound:
            return (
                f"Job {name} was replaced: its uid is {uid}, not {bound}, the uid of the Job "
                "this attempt created, so another client made it under the name. Its log is "
                "not read; the next attempt deletes it and runs the gate again"
            )
        return ""

    def gone(self, cluster: Cluster, name: str) -> None:
        """Wait until the Job of `name` and its pods are deleted."""

        def held(pod: Mapping[str, Any]) -> bool:
            node = (pod.get("spec") or {}).get("nodeName")
            if not node or not pod["metadata"].get("deletionTimestamp"):
                return True
            return not self.deployment.node_lost(cluster, node)

        self.wait_gone(
            f"Job {name}",
            lambda: (
                cluster.get(JOB, name) is not None
                or any(held(pod) for pod in cluster.list(POD, {JOB_NAME_LABEL: name}))
            ),
        )

    def wait_gone(self, what: str, left: Callable[[], bool]) -> None:
        """Poll until `left()` is false, for at most GONE_SECONDS."""
        deadline = self.deployment.clock() + GONE_SECONDS
        while left():
            if self.deployment.clock() > deadline:
                raise ValueError(f"{what} was not deleted within {GONE_SECONDS}s")
            self.deployment.pause(jobs.POLL_SECONDS)

    def adopt(self, previous: Mapping[str, Any]) -> bool:
        """Return whether any Job an interrupted attempt recorded exists, so the runner resumes it.

        A recorded name another owner holds is refused.
        """
        cluster = self.deployment.cluster()
        found = False
        where = key(previous["stage"], previous["instance"])
        uids = previous.get("job_uids") or {}
        for name in previous.get("jobs") or []:
            live = cluster.get(JOB, name)
            if live is None or (live.get("metadata") or {}).get("deletionTimestamp"):
                continue
            if not controlled(self.deployment.owner(), live):
                raise ValueError(
                    f"Job {name}, which {where} recorded, exists and another owner controls it; "
                    "remove it"
                )
            if name in uids and live["metadata"].get("uid") != uids[name]:
                found = True
                continue
            if jobs.finished(live) and not self.job_pods(cluster, live):
                self.deployment.announce(
                    f"{where}: Job {name} finished and no pod of it is left to read; attempt "
                    f"{previous['attempt']} does not resume, and a new attempt starts"
                )
                return False
            found = True
        return found

    def remove_stale(self, context: StageContext) -> None:
        """Delete the Jobs, and their inputs, that earlier attempts of this stage left."""
        stale = list(context.stale_jobs)
        if not stale:
            return
        cluster = self.deployment.cluster(context)
        for name in stale:
            self.deployment.remove(cluster, JOB, name)
            self.deployment.remove(cluster, CONFIG_MAP, name)
        for name in stale:
            self.gone(cluster, name)
        context.jobs_deleted(stale)

    def clean_up(self, context: StageContext) -> None:
        """Delete the Jobs of a passed attempt, and those a resumed attempt did not meet."""
        cluster = self.deployment.cluster(context)
        started = self._jobs.pop(self.attempt_key(context), [])
        recorded = list(context.previous["jobs"]) if context.resumed and context.previous else []
        for name in dict.fromkeys([*started, *recorded]):
            try:
                self.deployment.remove(cluster, JOB, name)
            except KubernetesError as error:
                self.deployment.announce(
                    f"{key(context.stage, context.instance)}: Job {name} stays: {error}"
                )

    def _job_name(self, context: StageContext, kind: str) -> str:
        started = self._jobs.setdefault(self.attempt_key(context), [])
        name = kubernetes_objects.job_name(
            kind,
            self.deployment.env[FLEET_UID],
            context.stage,
            context.instance,
            context.attempt,
            len(started),
        )
        started.append(name)
        return name

    def next_job_name(self, context: StageContext, kind: str) -> str:
        """Return the name the attempt's next Job takes, without taking it."""
        started = self._jobs.get(self.attempt_key(context), [])
        return kubernetes_objects.job_name(
            kind,
            self.deployment.env[FLEET_UID],
            context.stage,
            context.instance,
            context.attempt,
            len(started),
        )

    def _gate_job(self, context: StageContext, gate: jobs.Gate, name: str) -> GateJob:
        keep = self.deployment.state_dir(context).removeprefix(f"{STATE}/") + f"/jobs/{name}"
        seconds = int(self.deployment.limited(jobs.JOB_SECONDS[gate.kind]))
        return self.gate_job_at(gate, name, keep, context.run_id, seconds)

    @staticmethod
    def gate_job_at(
        gate: jobs.Gate, name: str, keep: str, run: str | None, seconds: int | None = None
    ) -> GateJob:
        """Return the Job that runs `gate` as `name`, keeping `keep`, within `seconds`."""
        return GateJob(
            name=name,
            kind=gate.kind,
            command=["sh", "-c", _KEEP, "sh", *gate.command],
            deadline_seconds=seconds or jobs.JOB_SECONDS[gate.kind],
            keep=keep,
            node=gate.node,
            env=dict(gate.env),
            resources=dict(gate.resources),
            image=gate.image,
            runtime_class=gate.runtime_class,
            host_network=gate.host_network,
            inputs=name if gate.files else None,
            model_volume=gate.model_volume,
            service_account=gate.service_account,
            run=run,
            state=dict(gate.state),
            tcp=gate.tcp,
            model_writes=gate.model_writes,
        )

    def start_gates(
        self,
        context: StageContext,
        gates: Sequence[jobs.Gate],
        before: Callable[[], None] | None = None,
    ) -> list[str]:
        """Start each gate's Job, with its inputs ConfigMap, and return their names."""
        cluster = self.deployment.cluster(context)
        fleet = self.deployment.fleet()
        names = [self._job_name(context, gate.kind) for gate in gates]
        built = []
        for gate, name in zip(gates, names, strict=True):
            job = self._gate_job(context, gate, name)
            inputs = kubernetes_objects.inputs(fleet, job, gate.files) if gate.files else None
            built.append((name, inputs, jobs.stamp(kubernetes_objects.job(fleet, job), inputs)))
        if before is not None:
            before()
        record = getattr(context, "record_jobs", None)
        if record is not None:
            record(names)
        recorded: Mapping[str, str] = getattr(context, "job_uids", None) or {}
        record_uid = getattr(context, "record_job_uid", None)
        for gate, (name, inputs, document) in zip(gates, built, strict=True):
            self._old_pods[name] = self.old_pods(cluster, gate.node, {}) if gate.node else []
            if isinstance(context, contexts.LiveContext):
                # A live check never adopts a Job: one under its name is an earlier check's.
                self.deployment.remove(cluster, JOB, name)
                self.gone(cluster, name)
            if inputs is not None:
                self.deployment.apply(cluster, inputs)
            self.create_job(cluster, document, recorded=recorded.get(name))
            if record_uid is not None:
                record_uid(name, self._uids[name])
        return names

    def job_pods(self, cluster: Cluster, job: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Return the Job's own pods, newest last."""
        uid = job["metadata"].get("uid")
        if not uid:
            return []
        pods = [
            pod
            for pod in cluster.list(POD, {CONTROLLER_UID_LABEL: uid})
            if any(
                r.get("uid") == uid and r.get("controller") is True
                for r in pod["metadata"].get("ownerReferences") or []
            )
        ]
        return sorted(pods, key=lambda pod: pod["metadata"].get("creationTimestamp", ""))

    def job_log(self, cluster: Cluster, job: Mapping[str, Any], *, finished: bool = True) -> str:
        """Return the log of the Job's newest pod."""
        name = job["metadata"]["name"]
        backoff = jobs.POLL_SECONDS
        for attempt in range(LOG_TRIES):
            try:
                pods = self.job_pods(cluster, job)
                if not pods:
                    if finished:
                        raise Interrupted(f"Job {name} finished and no pod of it is left to read")
                    return ""
                return cluster.log(
                    pods[-1]["metadata"]["name"], kubernetes_target.GATE_CONTAINER
                ).decode(errors="replace")
            except LogTooLarge as error:
                raise jobs.GateOutputError(f"Job {name}: {error}") from None
            except KubernetesError as error:
                if not finished:
                    return ""
                if isinstance(error, Unavailable):
                    raise
                if attempt + 1 == LOG_TRIES:
                    raise Interrupted(
                        f"Job {name}: its log could not be read ({error}); the next pass "
                        "adopts the Job and reads it again"
                    ) from error
                self.deployment.pause(backoff)
                backoff = min(backoff * 2, BACKOFF_SECONDS)
        raise AssertionError("unreachable")

    def _patient(self, name: str, limit: float, call: Callable[[], Any]) -> Any:
        """Return `call`, tried again with backoff while the API is unavailable.

        After that the attempt is interrupted, for the next pass to adopt its Job.
        """
        started = self.deployment.clock()
        backoff = jobs.POLL_SECONDS
        while True:
            try:
                return call()
            except Unavailable as error:
                if self.deployment.clock() - started > limit:
                    raise Interrupted(
                        f"Job {name}: the API was unavailable for "
                        f"{self.deployment.clock() - started:.0f}s; "
                        "the next pass adopts the Job"
                    ) from error
                self.deployment.pause(backoff)
                backoff = min(backoff * 2, BACKOFF_SECONDS)

    def _cancel(self, context: StageContext, cluster: Cluster) -> None:
        """Delete every Job the cancelled attempt started, wait for their pods, and end it."""
        names = self._jobs.get(self.attempt_key(context), [])
        for name in names:
            self.deployment.remove(cluster, JOB, name)
            self.deployment.remove(cluster, CONFIG_MAP, name)
        for name in names:
            self.gone(cluster, name)
        raise Cancelled(f"{key(context.stage, context.instance)} was cancelled; its Jobs are gone")

    def finish_gate(
        self, context: StageContext, gate: jobs.Gate, name: str, where: str = ""
    ) -> jobs.GateResult:
        """Wait for one gate Job, keep its log, and return its output and files."""
        cluster = self.deployment.cluster(context)
        here = where or gate.node or "cluster"
        limit = self.deployment.limited(jobs.JOB_SECONDS[gate.kind]) + GRACE_SECONDS
        deadline = self.deployment.clock() + limit
        while True:
            if getattr(context, "cancelled", False):
                self._cancel(context, cluster)
            job = self._patient(name, limit, lambda: cluster.get(JOB, name))
            if job is None:
                raise jobs.GateFailed(
                    here, f"Job {name}", 4, "the Job is gone before it finished", context.directory
                )
            if replaced := self.replaced(name, job):
                raise jobs.GateFailed(here, f"Job {name}", 4, replaced, context.directory)
            conditions = jobs.status_conditions(job)
            done = [c for t, c in conditions.items() if t in ("Complete", "Failed")]
            if any(c.get("status") == "True" for c in done):
                break
            pods = self._patient(name, limit, functools.partial(self.job_pods, cluster, job))
            for pod in pods:
                if cause := jobs.never_runs(pod, scheduled=False):
                    self.deployment.remove(cluster, JOB, name)
                    self._refused_for_old_pods(context, cluster, gate, name, pod, cause, deadline)
                    raise jobs.GateFailed(here, f"Job {name}", 4, cause, context.directory / "logs")
            if gate.node and (
                why := self._patient(
                    name, limit, functools.partial(self.deployment.node_lost, cluster, gate.node)
                )
            ):
                # The kubelet of a lost node neither starts the pod nor reports its end.
                self.deployment.remove(cluster, JOB, name)
                if gate.files:
                    self.deployment.remove(cluster, CONFIG_MAP, name)
                raise placement.NodeLost(
                    f"Job {name} cannot run: node {gate.node} {why}; "
                    + (
                        self.deployment.nodes.node_gone(gate.node)
                        if why == GONE
                        else "the controller tries again once the node is Ready"
                    )
                )
            if self.deployment.clock() > deadline:
                self.deployment.check_limit()
                raise jobs.GateFailed(
                    here,
                    f"Job {name}",
                    124,
                    "did not finish within its time limit",
                    context.directory / "logs",
                )
            self.deployment.pause(jobs.POLL_SECONDS)
        failed = conditions.get("Failed", {}).get("status") == "True"
        if failed and conditions["Failed"].get("reason") == "DeadlineExceeded":
            self.deployment.check_limit()
            raise jobs.GateFailed(
                here,
                f"Job {name}",
                124,
                "did not finish within its time limit",
                context.directory / "logs",
            )
        pods = self._patient(name, limit, lambda: self.job_pods(cluster, job))
        pod = pods[-1] if pods else {}
        if failed and pod and (why := jobs.disrupted(pod)):
            self.deployment.remove(cluster, JOB, name)
            if gate.files:
                self._patient(
                    name, limit, lambda: self.deployment.remove(cluster, CONFIG_MAP, name)
                )
            raise Interrupted(f"Job {name}: {why}; the next pass runs the gate again")
        if failed and pod and (cause := jobs.never_runs(pod, scheduled=False)):
            self._refused_for_old_pods(context, cluster, gate, name, pod, cause, deadline)
            output = ""
        else:
            output = self._patient(name, limit, lambda: self.job_log(cluster, job))
        log = context.directory / "logs" / f"{name}.log"
        log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # The log belongs to the Job just read, not to an earlier Job of the name.
        replace_private(log, output.encode())
        if gate.files:
            self._patient(name, limit, lambda: self.deployment.remove(cluster, CONFIG_MAP, name))
        if failed:
            terminated = (
                (rollout.container(pod, kubernetes_target.GATE_CONTAINER) or {})
                .get("state", {})
                .get("terminated")
            )
            status = int((terminated or {}).get("exitCode", 4))
            reason = conditions["Failed"].get("message") or conditions["Failed"].get("reason", "")
            cause = jobs.failure_cause(output) or jobs.never_runs(pod, scheduled=False)
            raise jobs.GateFailed(
                here, f"Job {name}", status, cause or reason or f"exited {status}", log
            )
        files = {} if gate.plain else jobs.gate_files(output)
        return jobs.GateResult(name, log, output, files, pod)

    def old_pods(self, cluster: Cluster, node: str, pod: Mapping[str, Any]) -> list[str]:
        """Return the fleet's engine and gate pods, but `pod`, that are being deleted on `node`."""
        uid = (pod.get("metadata") or {}).get("uid")
        found = set()
        for component in (kubernetes_objects.ENGINE, kubernetes_objects.GATE):
            for other in cluster.list(POD, kubernetes_objects.labels(component)):
                meta = other.get("metadata") or {}
                on_node = (other.get("spec") or {}).get("nodeName") == node
                if on_node and meta.get("uid") != uid and meta.get("deletionTimestamp"):
                    found.add(str(meta.get("name")))
        return sorted(found)

    def _refused_for_old_pods(
        self,
        context: StageContext,
        cluster: Cluster,
        gate: jobs.Gate,
        name: str,
        pod: Mapping[str, Any],
        cause: str,
        deadline: float,
    ) -> None:
        """Interrupt a gate the kubelet refused for want of what the fleet's old pods still hold."""
        reason = str((pod.get("status") or {}).get("reason") or "")
        if not gate.node or not reason.startswith("OutOf"):
            return
        old = sorted({*self.old_pods(cluster, gate.node, pod), *self._old_pods.get(name, [])})
        if not old:
            return
        self.deployment.remove(cluster, JOB, name)
        if gate.files:
            self.deployment.remove(cluster, CONFIG_MAP, name)
        self.deployment.announce(
            f"Job {name}: {cause}; waiting for the fleet's pods {', '.join(old)}, which node "
            f"{gate.node} still ends, to go"
        )
        while left := self.old_pods(cluster, gate.node, pod):
            if why := self.deployment.node_lost(cluster, gate.node):
                raise placement.NodeLost(
                    f"Job {name} cannot run: node {gate.node} {why}; "
                    + (
                        self.deployment.nodes.node_gone(gate.node)
                        if why == GONE
                        else "the controller tries again once the node is Ready"
                    )
                )
            if self.deployment.clock() > deadline:
                raise jobs.GateFailed(
                    gate.node,
                    f"Job {name}",
                    4,
                    f"{cause}; the fleet's pods {', '.join(left)} being deleted on node "
                    f"{gate.node} still hold it",
                    context.directory / "logs",
                )
            self.deployment.pause(jobs.POLL_SECONDS)
        raise Interrupted(
            f"Job {name}: {cause}, while the fleet's pods {', '.join(old)} being deleted on node "
            f"{gate.node} held its resources. They are gone, and the next pass runs the gate again"
        )

    def gates(
        self, context: StageContext, gates: Sequence[jobs.Gate], into: Path | None = None
    ) -> list[jobs.GateResult]:
        """Run gate Jobs together. Write each one's returned files under `into`."""
        names = self.start_gates(context, gates)
        results = [
            self.finish_gate(context, gate, name) for gate, name in zip(gates, names, strict=True)
        ]
        if isinstance(context, contexts.LiveContext):
            cluster = self.deployment.cluster(context)
            for name in names:
                self.deployment.remove(cluster, JOB, name)
        for result in results:
            remote.write(into or context.directory, result.files)
        return results

    def gate(
        self, context: StageContext, gate: jobs.Gate, into: Path | None = None
    ) -> jobs.GateResult:
        """Run one gate and return its result."""
        return self.gates(context, [gate], into)[0]

    def narwhal_gate(
        self,
        context: StageContext,
        kind: str,
        script: str,
        returns: Mapping[str, str],
        files: Mapping[str, bytes] | None = None,
        **options: Any,
    ) -> jobs.GateResult:
        """Return a gate Job in the Narwhal image that runs `script` and returns `returns`."""
        archive = {kubernetes_gate.INPUTS: kubernetes_gate.pack(dict(files))} if files else {}
        command = jobs.gate_command(inputs=bool(files), returns=returns, command=jobs.shell(script))
        return self.gate(
            context, jobs.Gate(kind, context.instance or kind, command, files=archive, **options)
        )
