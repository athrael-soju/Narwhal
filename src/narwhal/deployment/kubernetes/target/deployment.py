"""The Kubernetes target's core: the cluster, fleet objects, the stage table and stop."""

from __future__ import annotations

import copy
import hashlib
import json
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from narwhal import provenance
from narwhal.runtime.kubernetes_api import (
    CONFIG_MAP,
    DEPLOYMENT,
    JOB,
    NODE,
    POD,
    SERVICE,
    STATEFUL_SET,
    Conflict,
    Kind,
    KubernetesError,
    OutcomeUnknown,
)

from ....runtime.control_token import ROUTER_TOKEN_ENV
from ... import model_fetch
from ...capacity import cache_groups
from ...launch_engine.kubernetes import (
    SIDECAR_IMAGE_ENV,
    api_key_secret,
    run_as,
)
from ...launch_engine.plan import API_KEY_ENV
from ...pipeline import run_record, target_stages
from ...pipeline.deploy_graph import EDGE, ENGINE, GROUP
from ...pipeline.run_record import PASSED, key
from ...pipeline.runner.context import StageContext
from ...pipeline.runner.contract import Input, Outcome, RunResult, Stop, check_directory
from ...pipeline.runner.runner import Runner
from ...pipeline.stages import StageTimeout
from ...provision import discovery, reuse
from ...provision.reuse import Read, host_fingerprint
from ...spec import topology
from ...spec.fleet_resource import identity as fleet_resource
from ...spec.fleet_resource.identity import FABRIC_IMAGE_ENV, HAPROXY_ENV, HAPROXY_IMAGE_ENV
from ...spec.inputs import node_number
from ...spec.role_env import (
    read_environment,
)
from ...spec.topology import node_not_ready
from .. import jobs, placement
from .. import objects as kubernetes_objects
from ..cluster import NAMESPACE, Answered, Cluster, KubectlCluster
from ..graph import KUBERNETES_GRAPH
from ..inputs import (
    ENGINE_ACCOUNT,
    FLEET_UID,
    MODEL_VOLUME,
    RDMA_RESOURCE,
    STATE,
    STATE_CLAIM,
    _object,
    control_token_secret,
    engine_nodes,
    model_token_secret,
    target_env,
    tolerations,
)
from ..inputs import inputs as inputs
from ..objects import Owner, controlled
from . import access, credentials, engines, gate_runs, measurement, nodes, routers

TARGET = "kubernetes"
LAST_STAGE = "router-start"


FLEET = Kind(
    fleet_resource.GROUP, fleet_resource.VERSION, fleet_resource.KIND, fleet_resource.PLURAL
)

GATE_CONTAINER = kubernetes_objects.GATE

# A gate's log is read whole. The kubelet rotates a container log at 10 MiB by default.
WRITE_TRIES = 3


HEX64 = re.compile(r"[0-9a-f]{64}")


_sleep: Callable[[float], None] = time.sleep
_clock: Callable[[], float] = time.monotonic


ClusterError = KubernetesError


TIMEOUT_RECOVERY = (
    "raise the stage's limit in spec.timeouts, or fix what held it, then set the fleet's "
    "requested-at annotation"
)


# The chart's controller Role must grant these.
RULES: tuple[dict[str, Any], ...] = (
    {"apiGroups": [fleet_resource.GROUP], "resources": [FLEET.plural], "verbs": ["get"]},
    {"apiGroups": ["batch"], "resources": ["jobs"], "verbs": ["get", "list", "create", "delete"]},
    {"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list", "patch", "delete"]},
    {"apiGroups": [""], "resources": ["pods/log"], "verbs": ["get"]},
    {
        "apiGroups": [""],
        "resources": ["configmaps", "services"],
        "verbs": ["get", "list", "create", "patch", "delete"],
    },
    {
        "apiGroups": ["apps"],
        "resources": ["statefulsets", "deployments"],
        "verbs": ["get", "list", "create", "patch", "delete"],
    },
    {
        "apiGroups": ["coordination.k8s.io"],
        "resources": ["leases"],
        "resourceNames": [kubernetes_objects.ROUTER_LEASE],
        "verbs": ["get"],
    },
)
CLUSTER_RULES: tuple[dict[str, Any], ...] = (
    {"apiGroups": [""], "resources": ["nodes"], "verbs": ["get"]},
)
STOP_KINDS = (DEPLOYMENT, STATEFUL_SET, JOB, SERVICE, CONFIG_MAP)

STOP_INVALIDATES = ("install", "engine-start", "sidecar-start", "router-start")


class _Action:
    """A stage action as the runner calls it, with the Jobs of its attempt kept in order."""

    def __init__(
        self,
        deployment: KubernetesDeployment,
        name: str,
        action: Callable[[StageContext], Outcome | None],
    ) -> None:
        self.deployment = deployment
        self.name = name
        self.action = action

    def __call__(self, context: StageContext) -> Outcome | None:
        deployment = self.deployment
        where = key(self.name, context.instance)
        resumed = " (resumed)" if context.resumed else ""
        deployment.announce(f"{where}: attempt {context.attempt}{resumed}")
        seconds = jobs.stage_seconds(deployment.env, self.name)
        if seconds is not None:
            evidence = context.directory / "logs"
            limit = jobs.Limit(where, seconds, deployment.clock() + seconds, evidence)
            deployment.limits.current = limit
        try:
            deployment.gates.begin(context)
            deployment.credentials.save_credential()
            if context.resumed:
                jobs.empty(context.directory)
            else:
                deployment.gates.remove_stale(context)
            try:
                outcome = self.action(context)
            except Exception as error:
                jobs.name_fields(error)
                raise
            deployment.gates.clean_up(context)
        finally:
            deployment.limits.current = None
        deployment.announce(f"{where}: passed")
        return outcome

    def adopt(self, previous: Mapping[str, Any]) -> bool:
        return self.deployment.gates.adopt(previous)


class KeyedRunner(Runner):
    """The deployment's runner, which keys the credential inputs by HMAC."""

    def __init__(self, deployment: KubernetesDeployment, *args: Any, **options: Any) -> None:
        super().__init__(*args, **options)
        self.deployment = deployment

    def run(
        self,
        inputs: Mapping[str, Input],
        *,
        until: str | None = None,
        stop: Stop | None = None,
        reuse_from: Path | None = None,
    ) -> RunResult:
        """Run the stages with the credentials keyed into the inputs, observing an unchecked key."""
        deployment = self.deployment
        recorded = deployment.credentials.recorded_credential() or {}
        held = {"control_hmac", *(["hmac"] if api_key_secret(deployment.env) else [])}
        observe = deployment.key_check or not held <= set(recorded)
        keyed = deployment.credentials.located(
            deployment.credentials.keyed(inputs, observe=observe)
        )
        return super().run(keyed, until=until, stop=stop, reuse_from=reuse_from)

    def plan(
        self,
        inputs: Mapping[str, Input],
        *,
        until: str | None = None,
        reuse_from: Path | None = None,
    ) -> RunResult:
        """Plan the stages with the credentials keyed into the inputs, without observing the key."""
        keyed = self.deployment.credentials.located(
            self.deployment.credentials.keyed(inputs, observe=False)
        )
        return super().plan(keyed, until=until, reuse_from=reuse_from)


class KubernetesDeployment:
    """The actions, live checks and topology of one fleet's deployment in one run directory."""

    def __init__(
        self,
        directory: Path,
        env: Mapping[str, str],
        *,
        dry: bool = False,
        cluster: Callable[[Mapping[str, str], Path], Cluster] | None = None,
        max_age: Mapping[str, float] | None = None,
        state_root: Path | None = None,
    ) -> None:
        self.directory = directory
        self.env = target_env(env)
        self.dry = dry
        self._cluster = cluster or KubectlCluster
        self.max_age = dict(max_age or {})
        self.sleep: Callable[[float], None] = _sleep
        self.clock: Callable[[], float] = _clock
        self.announce: Callable[[str], None] = lambda line: print(line, flush=True)
        self.notes: list[str] = []
        self._fleet: kubernetes_objects.Fleet | None = None
        self.state_root = state_root
        self.key_check = True
        self.derived_topology: dict[str, str] | None = None
        self.limits = threading.local()
        self.progress: Callable[[], None] | None = None
        self.credentials = credentials.Credentials(self)
        self.gates = gate_runs.GateRuns(self)
        self.access = access.Access(self)
        self.nodes = nodes.Nodes(self)
        self.engine_stages = engines.Engines(self)
        self.measurement = measurement.Measurement(self)
        self.routers = routers.Routers(self)

    def runner(self) -> KeyedRunner:
        """Return the runner with each stage's action and live check bound to this deployment."""
        actions = {
            "access": self.access.access,
            "model": self.access.model,
            "discover": self.nodes.discover,
            "engine-prepare": self.engine_stages.engine_prepare,
            "install": self.engine_stages.install,
            "engine-start": self.engine_stages.engine_start,
            "engine-check": self.engine_stages.engine_check,
            "cache-capture": self.measurement.cache_capture,
            "transfer-measure": self.measurement.transfer_measure,
            "cache-groups": self.measurement.cache_groups,
            "fabric-budget": self.measurement.fabric_budget,
            "fabric-edge": self.measurement.fabric_edge,
            "attest-capture": self.measurement.attest_capture,
            "sidecar-start": self.engine_stages.sidecar_start,
            "sidecar-verify": self.engine_stages.sidecar_verify,
            "finalize-fleet": self.measurement.finalize_fleet,
            "profile": self.measurement.profile,
            "calibrate": self.measurement.calibrate,
            "fleet-limits": self.measurement.fleet_limits,
            "preflight": self.routers.preflight,
            "router-start": self.routers.router_start,
        }
        return KeyedRunner(
            self,
            KUBERNETES_GRAPH,
            self.directory,
            target=TARGET,
            revision=provenance.source_digest(),
            actions={name: _Action(self, name, action) for name, action in actions.items()},
            topology=Topology(self),
            probes={
                "engine_identity": self.engine_stages.engine_running,
                "link": self.routers.link_now,
                "sidecar_identity": self.engine_stages.sidecar_running,
                "router_identity": self.routers.routers_running,
            },
            max_age=self.max_age,
            fingerprint=self.host_fingerprints,
            place=self.place_reused,
        )

    def place_reused(self, context: StageContext, files: Sequence[reuse.Evidence]) -> None:
        """Write a reused attempt's `host/` files into its work directory on the state volume."""
        if self.state_root is None:
            raise ValueError(
                f"{context.stage}: only the fleet controller, which mounts the state volume, "
                "copies reused evidence"
            )
        host = [item for item in files if item.path.startswith("host/")]
        moved = [
            reuse.Evidence(item.path.removeprefix("host/"), item.data, item.mode) for item in host
        ]
        reuse.write(self.state_root / jobs.on_state(self.state_dir(context)), moved)

    def host_fingerprints(self, read: Read) -> dict[str, Any]:
        """Return each engine node's fingerprint, from the inspection records `discover` wrote."""
        return {
            key("host_fingerprint", role): host_fingerprint(
                json.loads(read("discover", f"inspection/{role}.json"))
            )
            for role in self.engines()
        }

    def topology_env(self) -> dict[str, str]:
        """Return the fleet's variables with the topology of the last or current `discover`."""
        if self.derived_topology is None:
            try:
                path = self.recorded("discover") / "config" / placement.TOPOLOGY_ENV
                self.derived_topology = read_environment(path)
            except (OSError, ValueError, KeyError):
                return self.env
        return topology.overlay(self.env, self.derived_topology)

    def engines(self) -> list[str]:
        """Return the engine roles the topology places."""
        return list(engine_nodes(self.topology_env()))

    def node(self, role: str) -> str:
        """Return the node that runs engine `role`."""
        return engine_nodes(self.topology_env())[role]

    def attestation_url(self, role: str) -> str:
        """Return the attestation URL discovery gave engine `role`."""
        return discovery.value(self.topology_env(), node_number(role), "ATTESTATION_URL")

    def recorded(self, stage: str, instance: str = "") -> Path:
        """Return the attempt directory of a stage's last passed attempt, from the run record."""
        entry = run_record.read(self.directory)["stages"].get(key(stage, instance))
        if entry is None or entry["status"] != PASSED:
            raise ValueError(f"{key(stage, instance)} has not passed in {self.directory}")
        return self.directory / entry["directory"]

    def start_roles(self) -> dict[str, str]:
        """Return each engine role's role in the fleet file fleet-limits wrote, or {} before it ran.

        The routers start each engine in it and may move it later.
        """
        try:
            fleet = placement.read_json(self.recorded("fleet-limits") / "fleet.json")
        except (OSError, ValueError):
            return {}
        engines = fleet.get("engines") if isinstance(fleet, dict) else None
        found = {}
        for engine in engines if isinstance(engines, list) else []:
            iid = engine.get("iid") if isinstance(engine, dict) else None
            if isinstance(iid, str) and re.fullmatch(r"n[1-9][0-9]*", iid):
                found[f"engine-{iid[1:]}"] = str(engine.get("role") or "decode")
        return found

    def stage_env(self) -> dict[str, str]:
        """Return the environment with the variables discovery derived."""
        config = self.recorded("discover") / "config"
        return topology.overlay(self.env, read_environment(config / "deployment.env"))

    def package(self) -> Path:
        """Return the deployment package that `discover` wrote."""
        return self.recorded("discover") / "package"

    def cluster(self, context: StageContext | None = None) -> Cluster:
        """Return a cluster client that logs into the attempt's directory, or the live directory."""
        logs = context.directory / "logs" if context is not None else self.directory / "live"
        cluster = self._cluster(self.env, logs)
        return cluster if self.progress is None else Answered(cluster, self.progress)

    @staticmethod
    def node_lost(cluster: Cluster, name: str) -> str:
        """Why the node `name` is not Ready, as `node_not_ready` says, or "" when it is."""
        return node_not_ready(cluster.get(NODE, name)) if name else ""

    @staticmethod
    def state_dir(context: StageContext) -> str:
        """Return the attempt directory's counterpart on the state volume."""
        relative = context.directory.relative_to(context.run_directory).as_posix()
        return f"{STATE}/deploy/{context.run_id}/{relative}"

    def owner(self) -> Owner:
        """Return the owner reference that ties derived objects to the fleet."""
        return Owner(fleet_resource.NAME, self.env[FLEET_UID], self.env[NAMESPACE])

    def fleet(self) -> kubernetes_objects.Fleet:
        """Return what every object this deployment builds shares, from the fleet's inputs."""
        if self._fleet is None:
            env = self.env
            secret = api_key_secret(env)
            control = control_token_secret(env)
            fetch_token = model_token_secret(env)
            haproxy = _object(env, HAPROXY_ENV)
            self._fleet = kubernetes_objects.Fleet(
                self.owner(),
                narwhal_image=env[SIDECAR_IMAGE_ENV],
                state_claim=env[STATE_CLAIM],
                haproxy_image=env.get(HAPROXY_IMAGE_ENV) or None,
                fabric_image=env.get(FABRIC_IMAGE_ENV) or None,
                api_key=(
                    kubernetes_objects.ApiKey(API_KEY_ENV, secret["name"], secret["key"])
                    if secret
                    else None
                ),
                control_token=kubernetes_objects.ApiKey(
                    ROUTER_TOKEN_ENV, control["name"], control["key"]
                ),
                engine_account=env.get(ENGINE_ACCOUNT) or None,
                rdma_resource=env.get(RDMA_RESOURCE) or None,
                model_volume=json.loads(env[MODEL_VOLUME]),
                model_token=(
                    kubernetes_objects.ApiKey(
                        model_fetch.JOB_TOKEN, fetch_token["name"], fetch_token["key"]
                    )
                    if fetch_token
                    else None
                ),
                cluster_domain=str(haproxy.get("clusterDomain", "cluster.local")),
                haproxy_replicas=int(
                    haproxy.get("replicas")
                    or kubernetes_objects.haproxy_replicas(
                        engine_nodes(self.topology_env()).values()
                    )
                ),
                run_as_user=run_as(env)[0],
                run_as_group=run_as(env)[1],
                tolerations=tuple(tolerations(env)),
            )
        return self._fleet

    def launches(self) -> dict[str, Path]:
        """Each engine's prepared launch directory, from the passed engine-prepare stages."""
        return {role: self.recorded("engine-prepare", role) / "launch" for role in self.engines()}

    def placement(self, roles: Sequence[str]) -> dict[str, str]:
        """Return the node discovery measured each engine role on, for engine-start to pin."""
        nodes = engine_nodes(self.topology_env())
        if missing := [role for role in roles if role not in nodes]:
            raise ValueError(
                f"{', '.join(missing)}: no discovered node; set NARWHAL_NODE_<n>_KUBERNETES_NODE "
                "and discover again"
            )
        return {role: nodes[role] for role in roles}

    def apply(self, cluster: Cluster, document: Mapping[str, Any]) -> dict[str, Any]:
        """Apply one object the fleet owns.

        An apply is idempotent, so one whose outcome is unknown is made again.
        """
        kind = jobs.kind_of(document)
        for attempt in range(WRITE_TRIES):
            try:
                return cluster.apply(kind, document)
            except OutcomeUnknown:
                if attempt + 1 == WRITE_TRIES:
                    raise
        raise AssertionError("unreachable")

    def controls(self, cluster: Cluster, live: Mapping[str, Any]) -> bool:
        """Return whether the fleet controls an object, directly or for a pod through its owner."""
        owner = self.owner()
        if controlled(owner, live):
            return True
        if live.get("kind") != POD.kind:
            return False
        for reference in live["metadata"].get("ownerReferences") or []:
            kind = {"StatefulSet": STATEFUL_SET, "Job": JOB}.get(reference.get("kind", ""))
            if reference.get("controller") is True and kind is not None:
                parent = cluster.get(kind, reference.get("name", ""))
                return (
                    parent is not None
                    and parent["metadata"].get("uid") == reference.get("uid")
                    and controlled(owner, parent)
                )
        return False

    def remove(self, cluster: Cluster, kind: Kind, name: str) -> None:
        """Delete one object the fleet controls, in the background."""
        for attempt in range(WRITE_TRIES):
            live = cluster.get(kind, name)
            if (
                live is None
                or (live.get("metadata") or {}).get("deletionTimestamp")
                or not self.controls(cluster, live)
            ):
                return
            try:
                cluster.delete(kind, name, uid=live["metadata"]["uid"])
                return
            except Conflict:
                continue
            except OutcomeUnknown:
                if attempt + 1 == WRITE_TRIES:
                    raise

    def pause(self, seconds: float) -> None:
        """Wait `seconds` between two reads of a wait, unless the stage attempt ran out of time."""
        self.check_limit()
        if self.progress is not None:
            self.progress()
        self.sleep(seconds)

    def check_limit(self) -> None:
        """Raise `StageTimeout` once the stage attempt this thread runs is past its limit.

        An attempt of a stage it sets none for runs on.
        """
        limit: jobs.Limit | None = getattr(self.limits, "current", None)
        if limit is not None and self.clock() >= limit.deadline:
            raise StageTimeout(
                limit.where,
                {
                    "budget_seconds": limit.seconds,
                    "evidence": str(limit.evidence),
                    "recovery": TIMEOUT_RECOVERY,
                },
            )

    def limited(self, seconds: float) -> float:
        """Return how long a wait or Job of the running stage attempt may take."""
        limit: jobs.Limit | None = getattr(self.limits, "current", None)
        return seconds if limit is None else limit.seconds

    def stop(self, cluster: Cluster) -> list[kubernetes_objects.Deletion]:
        """Delete every workload the fleet controls, keeping the volumes, and return the deletions.

        The order is the routers, HAProxy, the engines and then the Jobs.
        """
        pods = {pod["metadata"]["uid"] for pod in cluster.list(POD) if self.controls(cluster, pod)}
        live = [item for kind in STOP_KINDS for item in cluster.list(kind)]
        components = {
            (item["kind"], item["metadata"]["name"]): (item["metadata"].get("labels") or {}).get(
                kubernetes_objects.COMPONENT_LABEL, ""
            )
            for item in live
        }
        deletions = kubernetes_objects.prune(self.owner(), [], live)

        def order(deletion: kubernetes_objects.Deletion) -> tuple[int, int, str]:
            component = components[(deletion.kind, deletion.name)]
            rank = (
                jobs.STOP_ORDER.index(component)
                if component in jobs.STOP_ORDER
                else len(jobs.STOP_ORDER)
            )
            return rank, kubernetes_objects.PRUNED_KINDS.index(deletion.kind), deletion.name

        deletions = sorted(deletions, key=order)
        for deletion in deletions:
            self.remove(cluster, jobs.KINDS[deletion.kind], deletion.name)
        self.gates.wait_gone(
            "the stopped fleet's pods",
            lambda: any(pod["metadata"].get("uid") in pods for pod in cluster.list(POD)),
        )
        return deletions

    def down(self) -> list[dict[str, Any]]:
        """Stop the routers, engines and gate Jobs of this run's fleet, keeping the volumes."""
        check_directory(self.directory)
        stopped = []
        with run_record.locked(self.directory):
            record = run_record.read(self.directory)
            if record["target"] != TARGET:
                raise ValueError(f"{self.directory} holds a {record['target']} run")
            entry = record["stages"].get("access")
            if entry is None or not (self.directory / entry["directory"] / "access.json").is_file():
                self.announce(f"{self.directory}: access never ran; this run changed no fleet")
                return []
            granted = placement.read_json(self.directory / entry["directory"] / "access.json")
            uid = (granted.get("fleet") or {}).get("uid")
            if granted.get("namespace") != self.env[NAMESPACE] or uid != self.env[FLEET_UID]:
                raise ValueError(
                    f"down changed nothing: the run deployed fleet {uid} in "
                    f"{granted.get('namespace')}, and the environment names "
                    f"{self.env[FLEET_UID]} in {self.env[NAMESPACE]}; load the environment the "
                    "run used"
                )
            cluster = self.cluster()
            for entry in record["stages"].values():
                if entry["stage"] not in ("router-start", "sidecar-start", "engine-start"):
                    continue
                for process in entry["processes"]:
                    pod = cluster.get(POD, process.get("pod", process["name"]))
                    recorded = process.get("pod_uid")
                    ran = pod is not None and recorded in (None, pod["metadata"].get("uid"))
                    host = process.get("host", "cluster")
                    stopped.append({"name": process["name"], "host": host, "stopped": ran})
            self.stop(cluster)
            self.forget_started()
        return stopped

    def forget_started(self) -> None:
        """Mark the passed instances of `STOP_INVALIDATES` invalidated in the run record."""
        if not (self.directory / run_record.RECORD).is_file():
            return
        record = run_record.read(self.directory)
        changed = False
        for entry in record["stages"].values():
            if entry["stage"] in STOP_INVALIDATES and entry["status"] == PASSED:
                entry.update(
                    status=run_record.INVALIDATED, invalidation="stop deleted the objects it made"
                )
                changed = True
        if changed:
            run_record.write(self.directory, record)


def redacted(objects: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return the objects an attempt keeps: every ConfigMap's content by its digest only."""
    kept = copy.deepcopy([dict(item) for item in objects])
    for item in kept:
        if item.get("kind") != "ConfigMap":
            continue
        for field_name in ("data", "binaryData"):
            if field_name in item:
                item[field_name] = {
                    name: hashlib.sha256(str(value).encode()).hexdigest()
                    for name, value in item[field_name].items()
                }
    return kept


def capable(env: Mapping[str, str], capability: str) -> bool:
    """Return whether the fleet `env` describes has `capability`."""
    found = target_stages.capable(env, capability)
    if found is not None:
        return found
    raise ValueError(f"the Kubernetes topology has no capability {capability}")


class Topology:
    """The deployment's instances, from the inputs and the outputs of passed stages."""

    def __init__(self, deployment: KubernetesDeployment) -> None:
        self.deployment = deployment

    def instances(self, scope: str) -> Sequence[str]:
        """Return the instances of `scope`: engines, cache group representatives or fabric edges."""
        if scope == ENGINE:
            return self.deployment.engines()
        if scope == GROUP:
            return cache_groups.representatives(self.deployment.recorded("cache-groups"))
        if scope == EDGE:
            return [edge.name for edge in self.deployment.measurement.fabric_plan().edges()]
        raise ValueError(f"the Kubernetes topology has no scope {scope}")

    def capable(self, capability: str, instance: str) -> bool:
        """Return whether the fleet has `capability`."""
        return capable(self.deployment.env, capability)

    def related(self, relation: str, instance: str) -> Sequence[str]:
        """Return the instances `relation` ties to `instance`: its group or the group's edges."""
        group = cache_groups.group_of(self.deployment.recorded("cache-groups"), instance)
        if relation == "group":
            return [group["representative"]]
        if relation == "group_edges":
            nodes = {self.deployment.node(role) for role in group["roles"]}
            return [
                edge.name
                for edge in self.deployment.measurement.fabric_plan().edges()
                if edge.source.id in nodes
            ]
        raise ValueError(f"the Kubernetes topology has no relation {relation}")


Deployment = KubernetesDeployment
