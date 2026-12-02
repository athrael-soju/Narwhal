"""Engine and attestation sidecar stages: prepare, install, start, pin and check."""

from __future__ import annotations

import functools
import json
import shlex
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from narwhal.files import digest as file_digest
from narwhal.runtime.kubernetes_api import (
    CONFIG_MAP,
    POD,
    SERVICE,
    STATEFUL_SET,
    OutcomeUnknown,
)

from ...attestation_contract.pod_engine import CONTAINERS
from ...launch_engine import engine_set
from ...launch_engine.backend import (
    launcher,
)
from ...launch_engine.evidence import write_json
from ...launch_engine.kubernetes import (
    CHECKED_ANNOTATION,
    POD_RECORDS,
)
from ...pipeline.runner.context import StageContext
from ...pipeline.runner.contract import Outcome
from ...spec.fleet_resource import identity as fleet_resource
from ...spec.inputs import node_number
from ...spec.role_env import (
    HELPER_DIRECTORY,
    helpers,
    read_environment,
)
from ...spec.topology import GONE
from .. import jobs, placement, rollout
from .. import objects as kubernetes_objects
from ..cluster import Cluster
from ..inputs import (
    GPU_RESOURCE,
    MODEL_VOLUME,
    POD_INPUTS,
)
from . import deployment as kubernetes_target

if TYPE_CHECKING:
    from .deployment import KubernetesDeployment


ENGINE_CONTAINER = "engine"


SIDECAR_CONTAINER = "attestation"


PLACEMENT_GATE = fleet_resource.PLACEMENT_GATE


ATTESTATION_PORT = fleet_resource.ATTESTATION_PORT


START_SECONDS = 1800


PUBLISH_SECONDS = 900


IMAGE_FAILURES = ("ErrImagePull", "ImagePullBackOff")


_FETCH = "python -m narwhal.deployment.attestation_contract.cli fetch"


POD_COPY = "/tmp/narwhal-pod"


class Engines:
    """Engine and attestation sidecar stages: prepare, install, start, pin and check."""

    def __init__(self, deployment: KubernetesDeployment) -> None:
        self.deployment = deployment

    def job_env(
        self,
        role_env: Mapping[str, str],
        *,
        credential: bool,
        extra: Mapping[str, str] | None = None,
    ) -> bytes:
        """Return a role file for a Job's inputs ConfigMap, which holds no secret."""
        fleet = placement.read_json(self.deployment.package() / "fleet.json")
        key = fleet.get("engine", {}).get("engine_api_key_env")
        values = {**role_env, **(extra or {})}
        lines = [
            f"export {name}={shlex.quote(value)}\n"
            for name, value in sorted(values.items())
            if name not in (key, "NARWHAL_ENGINE_API_KEY")
        ]
        if credential and key:
            lines.append(f'export NARWHAL_ENGINE_API_KEY="${{{key}:?the Job has no {key}}}"\n')
        return "".join(lines).encode()

    def engine_prepare(self, context: StageContext) -> Outcome:
        """Write the engine's launch plan in a gate Job: the `engine-prepare` stage."""
        role = context.instance
        package = self.deployment.package()
        host = self.deployment.node(role)
        role_env = read_environment(package / host / f".env.{role}")
        pod_inputs = {
            name: self.deployment.env[name] for name in POD_INPUTS if self.deployment.env.get(name)
        }
        pod_inputs[GPU_RESOURCE] = self.deployment.nodes.gpu_resource()
        files = {
            ".env": self.job_env(role_env, credential=False, extra=pod_inputs),
            f"config/engine-launch.{role}.json": (
                package / host / f"engine-launch.{role}.json"
            ).read_bytes(),
        }
        engine = launcher(
            json.loads(files[f"config/engine-launch.{role}.json"]).get("runtime", {}).get("backend")
        )
        for helper in helpers(engine):
            files[f"{HELPER_DIRECTORY}/{helper.name}"] = (package / host / helper.name).read_bytes()
        script = (
            "cd /tmp/narwhal-in\nset -a\n. ./.env\nset +a\n"
            "narwhal-engine prepare --backend kubernetes --out /tmp/narwhal-launch\n"
        )
        self.deployment.gates.narwhal_gate(
            context,
            "prepare",
            script,
            {"launch/": "/tmp/narwhal-launch"},
            files,
            node=host,
            model_volume=json.loads(self.deployment.env[MODEL_VOLUME]),
        )
        launch = context.directory / "launch"
        return Outcome(
            {
                "launch": {
                    "plan_sha256": file_digest(launch / "launch.json"),
                    "manifests_sha256": file_digest(launch / "kubernetes.json"),
                }
            }
        )

    def engine_objects(self) -> list[dict[str, Any]]:
        """Return the engines' hook ConfigMaps, Service and StatefulSet."""
        values = engine_set.statefulset_values(list(self.deployment.launches().values()))
        roles = [f"engine-{n}" for n in range(1, int(values["count"]) + 1)]
        return kubernetes_objects.engines(
            self.deployment.fleet(), values, self.deployment.placement(roles)
        )

    def install(self, context: StageContext) -> None:
        """Apply the engines' objects, then delete the engine objects the fleet does not hold."""
        cluster = self.deployment.cluster(context)
        desired = self.engine_objects()
        write_json(context.directory / "objects.json", kubernetes_target.redacted(desired))
        for document in desired:
            self.deployment.apply(cluster, document)
        component = {kubernetes_objects.COMPONENT_LABEL: kubernetes_objects.ENGINE}
        live = [
            item
            for kind in (STATEFUL_SET, SERVICE, CONFIG_MAP)
            for item in cluster.list(kind, component)
        ]
        pods = cluster.list(POD, component)
        for deletion in kubernetes_objects.prune(self.deployment.owner(), desired, live, pods):
            self.deployment.remove(cluster, jobs.KINDS[deletion.kind], deletion.name)
        statefulset = cluster.get(STATEFUL_SET, engine_set.STATEFULSET) or {}
        write_json(context.directory / "statefulset.json", statefulset.get("status", {}))

    def engine_start(self, context: StageContext) -> Outcome:
        """Roll the engine pod and record its checked identity: the `engine-start` stage."""
        role = context.instance
        cluster = self.deployment.cluster(context)
        launch = context.product("launch", role)
        previous = context.previous
        recorded = (previous or {}).get("products", {}).get("engine_identity") if previous else None
        pod = cluster.get(POD, role)
        statefulset = self._observed_engines(context)
        revision = statefulset.get("status", {}).get("updateRevision", "")
        if pod is not None:
            current = pod.get("metadata", {}).get("labels", {}).get("controller-revision-hash")
            same = (
                recorded is not None
                and recorded.get("pod_uid") == pod["metadata"].get("uid")
                and recorded.get("plan_sha256") == launch["plan_sha256"]
            )
            node = pod.get("spec", {}).get("nodeName")
            placed = node in (None, "", self.deployment.node(role))
            if not placed or (not same and current != revision):
                why = f"on node {node}" if not placed else f"of revision {current}"
                self.deployment.announce(f"engine-start[{role}]: replacing pod {role} {why}")
                old = pod["metadata"].get("uid")
                self.deployment.remove(cluster, POD, role)
                pod = self._wait_pod(context, role, lambda p: p["metadata"].get("uid") != old)
        self._pin(cluster, self._wait_pod(context, role, lambda p: True), role)
        identity = None
        seconds = self.deployment.limited(START_SECONDS)
        deadline = self.deployment.clock() + seconds
        while identity is None:
            pod = cluster.get(POD, role)
            if pod is not None:
                running = rollout.container_identity(pod, ENGINE_CONTAINER)
                status = rollout.container(pod, ENGINE_CONTAINER) or {}
                if running is not None and status.get("ready"):
                    identity = running
                    break
                waiting = status.get("state", {}).get("waiting") or {}
                if why := self.deployment.node_lost(cluster, self.deployment.node(role)):
                    raise placement.NodeLost(
                        f"{role} cannot start: node {self.deployment.node(role)} {why}; "
                        + (
                            self.deployment.nodes.node_gone(self.deployment.node(role))
                            if why == GONE
                            else "the controller tries again once the node is Ready"
                        )
                    )
                if ended := jobs.disrupted(pod):
                    self.deployment.announce(
                        f"engine-start[{role}]: {ended}; pinning its replacement"
                    )
                    self.deployment.remove(cluster, POD, role)
                    pod = self._wait_pod(
                        context, role, functools.partial(jobs.other_pod, pod["metadata"]["uid"])
                    )
                    self._pin(cluster, pod, role)
                    continue
                cause = jobs.never_runs(pod, scheduled=True) or jobs.refused_check(pod)
                if cause is None and waiting.get("reason") in IMAGE_FAILURES:
                    cause = waiting.get("message", waiting["reason"])
                if cause is not None:
                    raise jobs.GateFailed(
                        self.deployment.node(role),
                        f"{role} start",
                        4,
                        cause,
                        context.directory / "logs",
                    )
            if self.deployment.clock() > deadline:
                raise jobs.GateFailed(
                    self.deployment.node(role),
                    f"{role} start",
                    124,
                    f"the engine container did not become ready within {seconds:g}s",
                    context.directory / "logs",
                )
            self.deployment.pause(jobs.POLL_SECONDS)
        assert pod is not None
        node = pod.get("spec", {}).get("nodeName", "")
        write_json(
            context.directory / "pod.json",
            {"metadata": pod["metadata"], "status": pod.get("status", {})},
        )
        if node != self.deployment.node(role):
            raise jobs.GateFailed(
                node or "cluster",
                f"{role} placement",
                1,
                f"the scheduler placed {role} on {node}, and discovery inspected "
                f"{self.deployment.node(role)}; free {self.deployment.node(role)} for it or set "
                f"NARWHAL_NODE_{node_number(role)}_KUBERNETES_NODE to {node} and discover again",
                context.directory / "pod.json",
            )
        value = {
            "pod": role,
            "pod_uid": pod["metadata"]["uid"],
            "node": node,
            "plan_sha256": launch["plan_sha256"],
            **identity,
        }
        return Outcome({"engine_identity": value}, ({"name": role, "host": node, **value},))

    def _pin(self, cluster: Cluster, pod: Mapping[str, Any], role: str) -> None:
        """Pin a pod held at its scheduling gate to the node discovery measured, then release it."""
        for attempt in range(kubernetes_target.WRITE_TRIES):
            try:
                self._pin_once(cluster, pod, role)
                return
            except OutcomeUnknown:
                if attempt + 1 == kubernetes_target.WRITE_TRIES:
                    raise
                pod = cluster.get(POD, role) or {}
                if pod.get("metadata", {}).get("uid") is None:
                    raise

    def _pin_once(self, cluster: Cluster, pod: Mapping[str, Any], role: str) -> None:
        spec = pod.get("spec", {})
        gates = [gate.get("name") for gate in spec.get("schedulingGates", []) or []]
        if PLACEMENT_GATE not in gates:
            return
        node = self.deployment.node(role)
        term = {"matchFields": [{"key": "metadata.name", "operator": "In", "values": [node]}]}
        affinity = {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [term]}}
        present = (spec.get("affinity") or {}).get("nodeAffinity")
        uid = pod["metadata"]["uid"]
        same = {"op": "test", "path": "/metadata/uid", "value": uid}
        if present is None:
            value = {**(spec.get("affinity") or {}), "nodeAffinity": affinity}
            operation = "replace" if "affinity" in spec else "add"
            cluster.patch(
                POD, role, [same, {"op": operation, "path": "/spec/affinity", "value": value}]
            )
        elif present != affinity:
            raise ValueError(
                f"pod {role} has node affinity for another node than {node}; delete the pod so "
                "the StatefulSet makes a new one"
            )
        index = gates.index(PLACEMENT_GATE)
        path = f"/spec/schedulingGates/{index}"
        # The sidecar's port goes on with the gate's removal, so a scheduled pod carries it.
        port = urlsplit(self.deployment.attestation_url(role)).port
        if port is None:
            raise ValueError(f"discover derived no attestation URL for {role}")
        annotations = pod["metadata"].get("annotations")
        annotate: dict[str, Any] = {
            "op": "add",
            "path": "/metadata/annotations/" + placement.pointer(ATTESTATION_PORT),
            "value": str(port),
        }
        if annotations is None:
            annotate = {
                "op": "add",
                "path": "/metadata/annotations",
                "value": {ATTESTATION_PORT: str(port)},
            }
        cluster.patch(
            POD,
            role,
            [
                same,
                {"op": "test", "path": f"{path}/name", "value": PLACEMENT_GATE},
                annotate,
                {"op": "remove", "path": path},
            ],
        )
        self.deployment.announce(f"engine-start[{role}]: pinned pod {role} to node {node}")

    def _observed_engines(self, context: StageContext) -> dict:
        """Return the engine StatefulSet once its controller has seen the applied template."""
        cluster = self.deployment.cluster(context)
        deadline = self.deployment.clock() + START_SECONDS
        while why := rollout.observed(
            statefulset := cluster.get(STATEFUL_SET, engine_set.STATEFULSET)
        ):
            if self.deployment.clock() > deadline:
                raise jobs.GateFailed(
                    "cluster",
                    f"StatefulSet {engine_set.STATEFULSET}",
                    124,
                    why,
                    context.directory / "logs",
                )
            self.deployment.pause(jobs.POLL_SECONDS)
        assert statefulset is not None
        return statefulset

    def _wait_pod(
        self, context: StageContext, name: str, condition: Callable[[dict], bool]
    ) -> dict:
        cluster = self.deployment.cluster(context)
        deadline = self.deployment.clock() + START_SECONDS
        while True:
            pod = cluster.get(POD, name)
            if pod is not None and condition(pod):
                return pod
            if self.deployment.clock() > deadline:
                raise jobs.GateFailed(
                    "cluster", f"pod {name}", 124, "no new pod started", context.directory / "logs"
                )
            self.deployment.pause(jobs.POLL_SECONDS)

    def _launch_files(self, role: str) -> dict[str, bytes]:
        """Return the files of the launch engine-prepare wrote for `role`, by path within it."""
        launch = self.deployment.recorded("engine-prepare", role) / "launch"
        return {
            path.relative_to(launch).as_posix(): path.read_bytes()
            for path in sorted(launch.rglob("*"))
            if path.is_file()
        }

    def engine_check(self, context: StageContext) -> None:
        """Check the records of the engine pod that engine-start started."""
        role = context.instance
        identity = context.product("engine_identity", role)
        uid = identity["pod_uid"]
        work = "/tmp/narwhal-check"
        script = (
            f"{_FETCH} --run /tmp/narwhal-in --into {POD_COPY} --seconds {START_SECONDS}\n"
            f"cp -R /tmp/narwhal-in {work}\n"
            f"narwhal-engine check --run {work} --pod-evidence {POD_COPY}\n"
        )
        result = self.deployment.gates.narwhal_gate(
            context,
            "engine-check",
            script,
            {"checked.json": f"{work}/checked.json", f"{POD_RECORDS}/": f"{work}/{POD_RECORDS}"},
            self._launch_files(role),
        )
        text = (context.directory / "checked.json").read_text()
        checked = jobs.gate_json(result, text, "checked.json", identity["node"])
        if not isinstance(checked, dict) or checked.get("pod_uid") != uid:
            raise jobs.GateFailed(
                identity["node"],
                f"{role} check",
                1,
                f"the records the sidecar served belong to pod {checked.get('pod_uid')!r}, not "
                f"to pod {uid} that engine-start started; start the engine again",
                result.log,
            )
        self._give_check(self.deployment.cluster(context), role, uid, text)

    def _give_check(self, cluster: Cluster, role: str, uid: str, text: str) -> None:
        """Set the CHECKED_ANNOTATION of pod `role`, only while it is the pod `uid`."""
        pointer = "/metadata/annotations/" + placement.pointer(CHECKED_ANNOTATION)
        for attempt in range(kubernetes_target.WRITE_TRIES):
            pod = cluster.get(POD, role) or {}
            metadata = pod.get("metadata") or {}
            if metadata.get("uid") != uid:
                raise jobs.GateFailed(
                    "cluster",
                    f"{role} check",
                    4,
                    f"pod {role} is no longer the checked pod {uid}",
                    Path(),
                )
            annotations = metadata.get("annotations")
            if (annotations or {}).get(CHECKED_ANNOTATION) == text:
                return
            same = {"op": "test", "path": "/metadata/uid", "value": uid}
            operation: dict[str, Any] = {"op": "add", "path": pointer, "value": text}
            if annotations is None:
                operation = {
                    "op": "add",
                    "path": "/metadata/annotations",
                    "value": {CHECKED_ANNOTATION: text},
                }
            try:
                cluster.patch(POD, role, [same, operation])
                return
            except OutcomeUnknown:
                if attempt + 1 == kubernetes_target.WRITE_TRIES:
                    raise

    def published(self, context: StageContext, role: str, into: str) -> None:
        """Copy the engine container's published attestation attempt into the attempt."""
        identity = context.product("engine_identity", role)
        container = shlex.quote(identity["container_id"])
        launch = self.deployment.recorded("engine-prepare", role) / "launch" / "launch.json"
        script = (
            f"{_FETCH} --run /tmp/narwhal-in --into {POD_COPY} --published {container} "
            f"--seconds {PUBLISH_SECONDS}\n"
            f"python -c {shlex.quote(placement.PUBLISHED)} {POD_COPY}/{CONTAINERS}/{container} "
            "/tmp/narwhal-published\n"
        )
        self.deployment.gates.narwhal_gate(
            context,
            "pod-evidence",
            script,
            {f"{into}/": "/tmp/narwhal-published"},
            {"launch.json": launch.read_bytes()},
        )

    def engine_running(self, instance: str, recorded: Any) -> Any:
        """Return the recorded engine identity while its container still runs, else None."""
        pod = self.deployment.cluster().get(POD, recorded["pod"])
        if pod is None or pod["metadata"].get("uid") != recorded["pod_uid"]:
            return None
        identity = rollout.container_identity(pod, ENGINE_CONTAINER)
        if identity is None or any(identity[k] != recorded[k] for k in identity):
            return None
        return recorded

    def sidecar_start(self, context: StageContext) -> Outcome:
        """Wait for the engine pod's sidecar and record its identity: the `sidecar-start` stage."""
        role = context.instance
        engine = context.product("engine_identity", role)
        cluster = self.deployment.cluster(context)
        deadline = self.deployment.clock() + self.deployment.limited(START_SECONDS)
        while True:
            pod = cluster.get(POD, role) or {}
            if pod.get("metadata", {}).get("uid") != engine["pod_uid"]:
                raise jobs.GateFailed(
                    engine["node"],
                    f"{role} sidecar",
                    4,
                    f"pod {role} is no longer the checked pod",
                    context.directory / "logs",
                )
            identity = rollout.container_identity(pod, SIDECAR_CONTAINER)
            if identity is not None and (rollout.container(pod, SIDECAR_CONTAINER) or {}).get(
                "ready"
            ):
                break
            if self.deployment.clock() > deadline:
                raise jobs.GateFailed(
                    engine["node"],
                    f"{role} sidecar",
                    124,
                    "the attestation sidecar did not become ready",
                    context.directory / "logs",
                )
            self.deployment.pause(jobs.POLL_SECONDS)
        value = {"pod": role, "pod_uid": engine["pod_uid"], "node": engine["node"], **identity}
        return Outcome(
            {"sidecar_identity": value},
            ({"name": f"{role}-sidecar", "host": engine["node"], **value},),
        )

    def sidecar_verify(self, context: StageContext) -> None:
        """Verify the sidecar against the live engine in a gate Job: the `sidecar-verify` stage."""
        role = context.instance
        identity = context.product("engine_identity", role)
        files = {f"launch/{name}": data for name, data in self._launch_files(role).items()}
        files["launch/checked.json"] = (
            self.deployment.recorded("engine-check", role) / "checked.json"
        ).read_bytes()
        container = shlex.quote(identity["container_id"])
        script = (
            "mkdir -p /tmp/narwhal-checks /tmp/narwhal-verify\n"
            f"{_FETCH} --run /tmp/narwhal-in/launch --into {POD_COPY} --published {container} "
            f"--seconds {PUBLISH_SECONDS}\n"
            "out=$(python -m narwhal.deployment.attestation_contract.cli verify "
            f"--run /tmp/narwhal-in/launch --pod-evidence {POD_COPY} --into /tmp/narwhal-checks)\n"
            "printf '%s\\n' \"$out\" >&2\n"
            'cp -R "${out##*captures in }"/. /tmp/narwhal-verify/\n'
        )
        self.deployment.gates.narwhal_gate(
            context,
            "sidecar-verify",
            script,
            {"verify/": "/tmp/narwhal-verify"},
            files,
            service_account=True,
        )

    def sidecar_running(self, instance: str, recorded: Any) -> Any:
        """Return the recorded sidecar identity while its container still runs, else None."""
        pod = self.deployment.cluster().get(POD, recorded["pod"])
        if pod is None or pod["metadata"].get("uid") != recorded["pod_uid"]:
            return None
        identity = rollout.container_identity(pod, SIDECAR_CONTAINER)
        if identity is None or any(identity[k] != recorded[k] for k in identity):
            return None
        return recorded
