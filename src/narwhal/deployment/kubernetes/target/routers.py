"""Router stages and checks: preflight, router start, readmission, status and fleet requests."""

from __future__ import annotations

import hashlib
import json
import shlex
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from narwhal.files import digest as file_digest
from narwhal.runtime.kubernetes_api import (
    CONFIG_MAP,
    DEPLOYMENT,
    LEASE,
    NODE,
    POD,
    STATEFUL_SET,
)

from ... import remote
from ...capacity import fabric
from ...launch_engine.evidence import write_json
from ...pipeline import deployment_status, run_record, target_stages
from ...pipeline.run_record import PASSED
from ...pipeline.runner.context import StageContext
from ...pipeline.runner.contract import Held, Outcome, Unobserved
from ...spec.fleet_resource.identity import ROUTERS_ENV
from .. import jobs, placement, rollout
from .. import objects as kubernetes_objects
from ..cluster import NAMESPACE, Cluster
from ..graph import KUBERNETES_GRAPH
from ..inputs import (
    STATE,
    _object,
)
from . import deployment as kubernetes_target
from . import job_shell
from .contexts import FleetContext

if TYPE_CHECKING:
    from .deployment import KubernetesDeployment


ROUTERS = kubernetes_objects.ROUTER_PODS


# The first three LIMITS_FILES: a router reads no profile sample.
ROUTER_FILES = target_stages.LIMITS_FILES[:3]


ROUTER_SECONDS = 600


CONTROL_SECONDS = 180


FLEET_REQUEST_SECONDS = 360


ROUTER_UNSCHEDULABLE_SECONDS = 300


_COMPLETION_PROMPT = "Return one sentence about narwhals."


class Routers:
    """Router stages and checks: preflight, router start, readmission, status and fleet requests."""

    def __init__(self, deployment: KubernetesDeployment) -> None:
        self.deployment = deployment

    def preflight(self, context: StageContext) -> None:
        """Run narwhal-check against the fleet limits in a gate Job: the `preflight` stage."""
        work = self.deployment.state_dir(context)
        self.deployment.gates.narwhal_gate(
            context,
            "preflight",
            f"mkdir -p {work}\n{jobs.fresh(work, 'preflight-evidence.json')}"
            + shlex.join(
                [
                    "narwhal-check",
                    "--fleet",
                    f"{STATE}/{self.deployment.measurement.limits_file(context)}",
                    "--evidence-out",
                    f"{work}/preflight-evidence.json",
                ]
            )
            + "\n",
            {"host/": work},
            state={
                jobs.on_state(work): True,
                self.deployment.measurement.limits_file(context).rpartition("/")[0]: False,
            },
        )

    def _routers(
        self, cluster: Cluster, pods: Mapping[str, Mapping[str, Any] | None] | None = None
    ) -> dict[str, dict] | None:
        """Return each router pod's UID and router container identity, from `pods` or read afresh.

        The result is None while a router container does not run or is not ready.
        """
        found = {}
        for name in ROUTERS:
            pod = cluster.get(POD, name) if pods is None else pods[name]
            identity = rollout.container_identity(pod or {}, "router")
            if (
                pod is None
                or identity is None
                or not (rollout.container(pod, "router") or {}).get("ready")
            ):
                return None
            found[name] = {"pod_uid": pod["metadata"]["uid"], **identity}
        return found

    def _rolled_routers(self, cluster: Cluster) -> tuple[dict[str, dict] | None, str]:
        """Return the router pods' identities once the routers have rolled out, else None and why.

        The router StatefulSet and HAProxy must have rolled out.
        """
        pods = {name: cluster.get(POD, name) for name in ROUTERS}
        statefulset = cluster.get(STATEFUL_SET, kubernetes_objects.ROUTER_SET)
        if why := rollout.statefulset_rolled(statefulset, pods):
            return None, f"StatefulSet {kubernetes_objects.ROUTER_SET}: {why}"
        routers = self._routers(cluster, pods)
        if routers is None:
            return None, "a router container is not ready"
        if why := rollout.deployment_rolled(cluster.get(DEPLOYMENT, kubernetes_objects.HAPROXY)):
            return None, f"Deployment {kubernetes_objects.HAPROXY}: {why}"
        if why := rollout.lease_holder(
            cluster.get(LEASE, kubernetes_objects.ROUTER_LEASE), routers
        ):
            return None, why
        return routers, ""

    def router_objects(self, fleet_file: str, files: Mapping[str, bytes]) -> list[dict[str, Any]]:
        """Return the router pair's objects, from the fleet's `routers` block, and HAProxy's."""
        fleet = self.deployment.fleet()
        settings = kubernetes_objects.Routers.of(
            _object(self.deployment.env, ROUTERS_ENV), fleet_file, files
        )
        return [*kubernetes_objects.routers(fleet, settings), *kubernetes_objects.haproxy(fleet)]

    def router_start(self, context: StageContext) -> Outcome:
        """Apply the router objects and record what they serve: the `router-start` stage."""
        cluster = self.deployment.cluster(context)
        fleet_path = self.deployment.measurement.limits_file(context)
        limits = context.outputs("fleet-limits")
        fleet = limits / "fleet.json"
        engines = {
            role: context.product("engine_identity", role) for role in self.deployment.engines()
        }
        files = {name: (limits / name).read_bytes() for name in ROUTER_FILES}
        objects = self.router_objects(fleet_path, files)
        state = {
            "fleet_sha256": file_digest(fleet),
            "fleet": fleet_path,
            "engines": engines,
            "objects_sha256": hashlib.sha256(
                json.dumps(objects, sort_keys=True).encode()
            ).hexdigest(),
        }
        previous = context.previous
        if previous is not None and previous["status"] == PASSED:
            kept = self._readmit(context, cluster, previous, state)
            if kept is not None:
                return kept
        write_json(context.directory / "objects.json", kubernetes_target.redacted(objects))
        for document in objects:
            self.deployment.apply(cluster, document)
        seconds = self.deployment.limited(ROUTER_SECONDS)
        deadline = self.deployment.clock() + seconds
        waiting: dict[str, float] = {}
        while True:
            routers, pending = self._rolled_routers(cluster)
            if routers is not None:
                break
            if stuck := rollout.deployment_stuck(
                cluster.get(DEPLOYMENT, kubernetes_objects.HAPROXY)
            ):
                raise jobs.GateFailed(
                    "cluster", "HAProxy rollout", 4, stuck, context.directory / "logs"
                )
            for name in ROUTERS:
                pod = cluster.get(POD, name)
                if pod is None:
                    continue
                cause = jobs.never_runs(pod, scheduled=False)
                if cause is None and (unplaced := jobs.unschedulable(pod)):
                    since = waiting.setdefault(pod["metadata"]["uid"], self.deployment.clock())
                    if self.deployment.clock() - since > ROUTER_UNSCHEDULABLE_SECONDS:
                        cause = f"{unplaced}, for {ROUTER_UNSCHEDULABLE_SECONDS}s"
                if cause:
                    raise jobs.GateFailed(
                        "cluster", f"router {name}", 4, cause, context.directory / "logs"
                    )
            if self.deployment.clock() > deadline:
                raise jobs.GateFailed(
                    "cluster",
                    "router pair",
                    124,
                    f"the router pair did not roll out within {seconds:g}s: {pending}",
                    context.directory / "logs",
                )
            self.deployment.pause(jobs.POLL_SECONDS)
        write_json(context.directory / "router.json", state)
        self._prune_router_files(cluster, objects)
        self._router_responses(context, completion=True)
        return Outcome(
            {"router_identity": routers},
            tuple({"name": name, "host": "cluster", **value} for name, value in routers.items()),
        )

    def _prune_router_files(self, cluster: Cluster, objects: Sequence[Mapping[str, Any]]) -> None:
        """Delete the routers' fleet file ConfigMaps of earlier fleet files that no pod mounts."""
        prefix = f"{kubernetes_objects.ROUTER_FLEET_MAP}-"
        component = {kubernetes_objects.COMPONENT_LABEL: kubernetes_objects.ROUTER}
        desired = [
            item
            for item in objects
            if item["kind"] == "ConfigMap" and item["metadata"]["name"].startswith(prefix)
        ]
        live = [
            item
            for item in cluster.list(CONFIG_MAP, component)
            if item["metadata"]["name"].startswith(prefix)
        ]
        pods = cluster.list(POD, component)
        for deletion in kubernetes_objects.prune(self.deployment.owner(), desired, live, pods):
            self.deployment.remove(cluster, jobs.KINDS[deletion.kind], deletion.name)

    def _readmit(
        self,
        context: StageContext,
        cluster: Cluster,
        previous: Mapping[str, Any],
        state: Mapping[str, Any],
    ) -> Outcome | None:
        earlier = self.deployment.directory / previous["directory"] / "router.json"
        recorded = previous["products"].get("router_identity")
        if not earlier.is_file() or recorded is None:
            return None
        before = placement.read_json(earlier)
        if (
            before["fleet_sha256"] != state["fleet_sha256"]
            or before.get("objects_sha256") != state["objects_sha256"]
            or self._routers(cluster) != recorded
        ):
            return None
        iids, engines = target_stages.restarted_engines(
            self.deployment.directory / previous["directory"], before, state
        )
        self.deployment.announce(f"router-start: readmitting {', '.join(iids) or 'no engines'}")
        self._host_http(context, "readmit", "readmit", "120", *engines)
        write_json(context.directory / "router.json", state)
        self._router_responses(context, completion=False)
        return Outcome(
            {"router_identity": recorded},
            tuple({"name": name, "host": "cluster", **value} for name, value in recorded.items()),
        )

    def publish_deployment_status(self, fleet_name: str) -> dict[str, Any] | None:
        """Write the run's `narwhal.deployment-status` and return it."""
        if not (self.deployment.directory / run_record.RECORD).is_file():
            return None
        record = run_record.read(self.deployment.directory)
        local = self.deployment.directory / deployment_status.LOCAL_NAME
        previous = placement.read_json(local) if local.is_file() else None
        cluster = self.deployment.cluster()
        nodes = placement.EngineNodes.read(
            lambda name: cluster.get(NODE, name), self.deployment.topology_env()
        )
        status = deployment_status.build(
            record,
            self.deployment.directory,
            KUBERNETES_GRAPH.order(),
            record.get("until") or kubernetes_target.LAST_STAGE,
            fleet_name,
            kubernetes_target.TARGET,
            previous,
            engine_nodes=nodes.rows(),
        )
        if status != previous:
            staged = local.with_name(local.name + ".tmp")
            staged.unlink(missing_ok=True)
            write_json(staged, status)
            staged.replace(local)
        desired = kubernetes_objects.deployment_status(self.deployment.fleet(), status)
        live = cluster.get(CONFIG_MAP, kubernetes_objects.DEPLOYMENT_STATUS)
        if live is None or live.get("data") != desired["data"]:
            self.deployment.apply(cluster, desired)
        return status

    def publish_sidecar_targets(self) -> list[str] | None:
        """List each engine's attestation sidecar, `host:port`, in the Prometheus ConfigMap."""
        urls = [self.deployment.attestation_url(role) for role in self.deployment.engines()]
        if not urls or not all(urls):
            return None
        addresses = [urlsplit(url).netloc for url in urls]
        desired = kubernetes_objects.sidecar_targets(self.deployment.fleet(), addresses)
        cluster = self.deployment.cluster()
        live = cluster.get(CONFIG_MAP, kubernetes_objects.SIDECAR_TARGETS)
        if live is None or live.get("data") != desired["data"]:
            self.deployment.apply(cluster, desired)
        return addresses

    def router_urls(self) -> list[str]:
        """Return each router pod's own address."""
        fleet = self.deployment.fleet()
        domain = f"{kubernetes_objects.ROUTER_SERVICE}.{self.deployment.env[NAMESPACE]}.svc"
        return [
            f"http://{pod}.{domain}.{fleet.cluster_domain}:{kubernetes_objects.ROUTER_PORT}"
            for pod in ROUTERS
        ]

    def _host_http(self, context: StageContext, into: str, action: str, *args: str) -> None:
        """Run a `host_http` action at the router that controls the fleet, in a router-check Job."""
        tool = "python -m narwhal.deployment.host_http"
        script = (
            f"base=$({tool} control {CONTROL_SECONDS} {shlex.join(self.router_urls())}) || exit 1\n"
            f'exec {tool} {shlex.quote(action)} "$base" {shlex.join(args)}\n'
        )
        command = ["sh", "-c", script]
        result = self.deployment.gates.gate(
            context, jobs.Gate("router-check", context.stage, command, plain=True)
        )
        remote.write(context.directory / into, remote.files(result.output))

    def fleet_request(
        self, nonce: str, verb: str, engines: Sequence[str], deadline_s: float | None
    ) -> dict[str, Any]:
        """Run one `narwhal fleet` request at the router that controls the fleet."""
        self.deployment.recorded("router-start")
        request: dict[str, Any] = {
            "verb": verb,
            "engines": list(engines),
            "deadline_s": deadline_s,
            "timeout_s": FLEET_REQUEST_SECONDS,
        }
        if verb in ("status", "reset"):
            request["fleet_engines"] = placement.read_json(
                self.deployment.recorded("fleet-limits") / "fleet.json"
            )["engines"]
        tool = "python -m narwhal.deployment.host_http"
        urls = shlex.join(self.router_urls())
        script = (
            "" if verb == "status" else f"{tool} control {CONTROL_SECONDS} {urls} >&2 || exit 1\n"
        )
        script += f"exec {tool} fleet --request {shlex.quote(json.dumps(request))} {urls}\n"
        context = cast(StageContext, FleetContext(self.deployment.directory, instance=nonce))
        result = self.deployment.gates.gate(
            context, jobs.Gate("router-check", verb, ["sh", "-c", script], plain=True)
        )
        found = remote.files(result.output).get("result.json")
        if found is None:
            raise jobs.GateOutputError(
                f"Job {result.name} returned no result; its last lines: "
                f"{jobs.output_tail(result.output)}"
            )
        document = jobs.gate_json(result, found, "result")
        if not isinstance(document, dict):
            raise jobs.GateOutputError(
                f"Job {result.name} returned a result that is no JSON object"
            )
        return document

    def _router_responses(self, context: StageContext, *, completion: bool) -> None:
        fleet = placement.read_json(context.outputs("fleet-limits") / "fleet.json")
        body = json.dumps({"model": fleet["model"], "prompt": _COMPLETION_PROMPT, "max_tokens": 32})
        self._host_http(
            context,
            "router",
            "responses",
            *(["--completion", body] if completion else []),
        )

    def routers_running(self, instance: str, recorded: Any) -> Any:
        """Return the recorded routers while the cluster still runs them, else None."""
        return recorded if self._routers(self.deployment.cluster()) == recorded else None

    def link_now(self, instance: str, recorded: Any) -> Any:
        """Return the edge's current fingerprints, or hold the record while a node is lost."""
        if self.deployment.dry:
            return Unobserved(recorded)
        plan = self.deployment.measurement.fabric_plan()
        edge = next(edge for edge in plan.edges() if edge.name == instance)
        cluster = self.deployment.cluster()
        lost = [
            f"node {host.id} {why}"
            for host in (edge.source, edge.destination)
            if (why := self.deployment.node_lost(cluster, host.id))
        ]
        if lost:
            self.deployment.notes.append(
                f"link[{instance}] held, not observed: {'; '.join(lost)}; the first pass "
                "after the node returns observes it"
            )
            return Held(recorded)
        shell = job_shell.JobShell(self.deployment, None)
        return {
            observation.sample.name: observation.fingerprint
            for observation in fabric.observe(plan, shell, edge)
        }
