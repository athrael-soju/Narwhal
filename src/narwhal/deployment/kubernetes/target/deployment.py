"""Kubernetes deployment target: the stage runner, its cluster writes and the stop of a fleet."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import re
import shlex
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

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
from ... import kubernetes_gate, model_fetch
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
from ...pipeline.runner.contract import (
    Input,
    Interrupted,
    Outcome,
    RunResult,
    Stop,
    check_directory,
)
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
from . import access, contexts, credentials, engines, gate_runs, measurement, nodes, routers

TARGET = "kubernetes"
LAST_STAGE = "router-start"


FLEET = Kind(
    fleet_resource.GROUP, fleet_resource.VERSION, fleet_resource.KIND, fleet_resource.PLURAL
)

GATE_CONTAINER = kubernetes_objects.GATE

WRITE_TRIES = 3

REUSED = "reuse"
REUSED_PARTS = ".reused"
# A gate's inputs ConfigMap holds at most 1 MiB of base64.
REUSED_CHUNK = 512 * 1024
_UNPACK = (
    "import sys, tarfile\n"
    "with tarfile.open(sys.argv[1]) as archive:\n"
    "    archive.extractall(sys.argv[2], filter='data')\n"
)
PRUNE = "prune"
PRUNE_TTL_SECONDS = 600
RUN_ID = re.compile(r"[0-9a-f]{12,64}")


HEX64 = re.compile(r"[0-9a-f]{64}")


_sleep: Callable[[float], None] = time.sleep
_clock: Callable[[], float] = time.monotonic


ClusterError = KubernetesError


TIMEOUT_RECOVERY = (
    "raise the stage's limit in spec.timeouts, or fix what held it, then set the fleet's "
    "requested-at annotation"
)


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
    """Stage action wrapped with the attempt setup, the time limit and the Job cleanup."""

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
                jobs.empty(context.directory, keep=placement.ENGINES_STOPPED_FILE)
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
        """Whether the Jobs of a previous attempt are still live for the attempt to resume."""
        return self.deployment.gates.adopt(previous)


class KeyedRunner(Runner):
    """Runner that adds the credential HMACs and the stale inventory to the inputs."""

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
        """Run the stages with the credential HMACs, taken by a key check when one is due."""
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
        """Plan the stages with the recorded credential HMACs."""
        keyed = self.deployment.credentials.located(
            self.deployment.credentials.keyed(inputs, observe=False)
        )
        return super().plan(keyed, until=until, reuse_from=reuse_from)


class KubernetesDeployment:
    """Deployment of one fleet into a namespace, with its run directory and cluster access."""

    def __init__(
        self,
        directory: Path,
        env: Mapping[str, str],
        *,
        dry: bool = False,
        cluster: Callable[[Mapping[str, str], Path], Cluster] | None = None,
        max_age: Mapping[str, float] | None = None,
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
        """Runner with the stage actions, topology and live probes of the deployment."""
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
        """Copy the host files of reused evidence to the state volume, through Jobs.

        Each Job writes one part file, so a Job that runs twice changes nothing, and the last
        one unpacks the parts. Their logs stay out of the attempt directory.
        """
        host = [item for item in files if item.path.startswith("host/")]
        if not host:
            return
        packed = io.BytesIO()
        with tarfile.open(fileobj=packed, mode="w:gz") as archive:
            for item in host:
                member = tarfile.TarInfo(item.path.removeprefix("host/"))
                member.size, member.mode = len(item.data), item.mode
                archive.addfile(member, io.BytesIO(item.data))
        data = packed.getvalue()
        work = self.state_dir(context)
        parts = shlex.quote(f"{work}/{REUSED_PARTS}")
        chunks = [data[at : at + REUSED_CHUNK] for at in range(0, len(data), REUSED_CHUNK)]
        for index, chunk in enumerate(chunks):
            script = f"mkdir -p {parts}\ncp /tmp/narwhal-in/chunk {parts}/{index:06d}\n"
            if index == len(chunks) - 1:
                script += (
                    f"cat {parts}/* > {parts}.tar.gz\n"
                    f"python3 -I -c {shlex.quote(_UNPACK)} {parts}.tar.gz {shlex.quote(work)}\n"
                    f"rm -rf -- {parts} {parts}.tar.gz\n"
                )
            key = f"{context.run_id}:{context.stage}:{context.instance}:{context.attempt}:{index}"
            name = f"{REUSED}-{hashlib.sha256(key.encode()).hexdigest()[:12]}"
            self._state_job(name, script, {"chunk": chunk}, {jobs.on_state(work): True})

    def _state_job(
        self, name: str, script: str, files: Mapping[str, bytes], state: Mapping[str, bool]
    ) -> None:
        """Run a script on the state volume in a Job of its own and remove the Job."""
        cluster = self.cluster()
        command = jobs.gate_command(inputs=True, returns={}, command=jobs.shell(script))
        archive = {kubernetes_gate.INPUTS: kubernetes_gate.pack(dict(files))}
        gate = jobs.Gate("state", REUSED, command, files=archive, state=dict(state))
        job = self.gates.gate_job_at(gate, name, "", None)
        fleet = self.fleet()
        inputs = kubernetes_objects.inputs(fleet, job, gate.files)
        document = jobs.stamp(kubernetes_objects.job(fleet, job), inputs)
        with tempfile.TemporaryDirectory() as folder:
            context = cast(StageContext, contexts.KeyContext(Path(folder), REUSED))
            for tries in range(WRITE_TRIES):
                try:
                    self.remove(cluster, JOB, name)
                    self.gates.gone(cluster, name)
                    self.apply(cluster, inputs)
                    self.gates.create_job(cluster, document)
                    self.gates.finish_gate(context, gate, name)
                    return
                except Interrupted:
                    if tries == WRITE_TRIES - 1:
                        raise
                finally:
                    self.remove(cluster, JOB, name)
                    self.remove(cluster, CONFIG_MAP, name)

    def prune_work_tree(self, cluster: Cluster, run_id: str) -> bool:
        """Start a Job that empties the work tree of a run on the state volume."""
        if not RUN_ID.fullmatch(run_id):
            return True
        name = f"{PRUNE}-{hashlib.sha256(run_id.encode()).hexdigest()[:12]}"
        tree = f"deploy/{run_id}"
        command = jobs.shell(f"find {STATE}/{tree} -mindepth 1 -delete\n")
        gate = jobs.Gate("state", PRUNE, command, state={tree: True})
        document = kubernetes_objects.job(
            self.fleet(), self.gates.gate_job_at(gate, name, "", None)
        )
        document["spec"]["ttlSecondsAfterFinished"] = PRUNE_TTL_SECONDS
        # The controller's Role lets it create Jobs but not patch them, so no server-side apply.
        try:
            for attempt in range(WRITE_TRIES):
                try:
                    cluster.create(JOB, document)
                    break
                except OutcomeUnknown:
                    if attempt + 1 == WRITE_TRIES:
                        raise
        except Conflict:
            pass
        except KubernetesError as error:
            self.announce(f"the work tree of run {run_id} is not pruned yet: {error}")
            return False
        return True

    def host_fingerprints(self, read: Read) -> dict[str, Any]:
        """Host fingerprint of each engine from the inspection written by discover."""
        return {
            key("host_fingerprint", role): host_fingerprint(
                json.loads(read("discover", f"inspection/{role}.json"))
            )
            for role in self.engines()
        }

    def topology_env(self) -> dict[str, str]:
        """Environment overlaid with the topology derived by discover."""
        if self.derived_topology is None:
            try:
                path = self.recorded("discover") / "config" / placement.TOPOLOGY_ENV
                self.derived_topology = read_environment(path)
            except (OSError, ValueError, KeyError):
                return self.env
        return topology.overlay(self.env, self.derived_topology)

    def engines(self) -> list[str]:
        """Engine roles of the fleet, in engine order."""
        return list(engine_nodes(self.topology_env()))

    def node(self, role: str) -> str:
        """Kubernetes node of an engine."""
        return engine_nodes(self.topology_env())[role]

    def attestation_url(self, role: str) -> str:
        """Attestation URL of an engine."""
        return discovery.value(self.topology_env(), node_number(role), "ATTESTATION_URL")

    def recorded(self, stage: str, instance: str = "") -> Path:
        """Directory of a passed stage instance in the run directory."""
        entry = run_record.read(self.directory)["stages"].get(key(stage, instance))
        if entry is None or entry["status"] != PASSED:
            raise ValueError(f"{key(stage, instance)} has not passed in {self.directory}")
        return self.directory / entry["directory"]

    def start_roles(self) -> dict[str, str]:
        """Starting role of each engine in the fleet file written by fleet-limits."""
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
        """Environment overlaid with the deployment values written by discover."""
        config = self.recorded("discover") / "config"
        return topology.overlay(self.env, read_environment(config / "deployment.env"))

    def package(self) -> Path:
        """Directory of the per-node files packaged by discover."""
        return self.recorded("discover") / "package"

    def cluster(self, context: StageContext | None = None) -> Cluster:
        """Cluster access that logs into the stage attempt, or into the live directory."""
        logs = context.directory / "logs" if context is not None else self.directory / "live"
        cluster = self._cluster(self.env, logs)
        return cluster if self.progress is None else Answered(cluster, self.progress)

    @staticmethod
    def node_lost(cluster: Cluster, name: str) -> str:
        """Reason a node is gone or not Ready, or an empty string."""
        return node_not_ready(cluster.get(NODE, name)) if name else ""

    @staticmethod
    def state_dir(context: StageContext) -> str:
        """Directory of a stage attempt on the state volume."""
        relative = context.directory.relative_to(context.run_directory).as_posix()
        return f"{STATE}/deploy/{context.run_id}/{relative}"

    def owner(self) -> Owner:
        """Owner of the objects of the fleet."""
        return Owner(fleet_resource.NAME, self.env[FLEET_UID], self.env[NAMESPACE])

    def fleet(self) -> kubernetes_objects.Fleet:
        """Shared object settings of the fleet, built from the environment."""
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
                haproxy_requests=haproxy.get("requests") or {},
                run_as_user=run_as(env)[0],
                run_as_group=run_as(env)[1],
                tolerations=tuple(tolerations(env)),
            )
        return self._fleet

    def launches(self) -> dict[str, Path]:
        """Launch directory of each engine, written by engine-prepare."""
        return {role: self.recorded("engine-prepare", role) / "launch" for role in self.engines()}

    def placement(self, roles: Sequence[str]) -> dict[str, str]:
        """Discovered node of each of the given engines."""
        nodes = engine_nodes(self.topology_env())
        if missing := [role for role in roles if role not in nodes]:
            raise ValueError(
                f"{', '.join(missing)}: no discovered node; set NARWHAL_NODE_<n>_KUBERNETES_NODE "
                "and discover again"
            )
        return {role: nodes[role] for role in roles}

    def apply(self, cluster: Cluster, document: Mapping[str, Any]) -> dict[str, Any]:
        """Apply a fleet object, and try again while the outcome of the write is unknown."""
        kind = jobs.kind_of(document)
        for attempt in range(WRITE_TRIES):
            try:
                return cluster.apply(kind, document)
            except OutcomeUnknown:
                if attempt + 1 == WRITE_TRIES:
                    raise
        raise AssertionError("unreachable")

    def controls(self, cluster: Cluster, live: Mapping[str, Any]) -> bool:
        """Whether the fleet controls an object, directly or through the owner of a pod."""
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
        """Delete an object that the fleet controls."""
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
        """Sleep between polls, after a check of the stage time limit."""
        self.check_limit()
        if self.progress is not None:
            self.progress()
        self.sleep(seconds)

    def check_limit(self) -> None:
        """Raise StageTimeout when the stage attempt in progress has passed its time limit."""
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
        """Time limit of the stage attempt in progress, or the given default."""
        limit: jobs.Limit | None = getattr(self.limits, "current", None)
        return seconds if limit is None else limit.seconds

    def stop(self, cluster: Cluster) -> list[kubernetes_objects.Deletion]:
        """Delete the workloads of the fleet, routers first, and wait for its pods to go."""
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
        """Stop the fleet deployed by the run and return its recorded processes."""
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
        """Invalidate the passed stages whose objects a stop deleted."""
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
    """Objects with each ConfigMap value replaced by its SHA-256."""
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
    """Whether the fleet has the capability that a stage needs."""
    found = target_stages.capable(env, capability)
    if found is not None:
        return found
    raise ValueError(f"the Kubernetes topology has no capability {capability}")


class Topology:
    """Stage instances, capabilities and relations of a Kubernetes fleet for the runner."""

    def __init__(self, deployment: KubernetesDeployment) -> None:
        self.deployment = deployment

    def instances(self, scope: str) -> Sequence[str]:
        """Engines, cache group representatives or fabric edges of a scope."""
        if scope == ENGINE:
            return self.deployment.engines()
        if scope == GROUP:
            return cache_groups.representatives(self.deployment.recorded("cache-groups"))
        if scope == EDGE:
            return [edge.name for edge in self.deployment.measurement.fabric_plan().edges()]
        raise ValueError(f"the Kubernetes topology has no scope {scope}")

    def capable(self, capability: str, instance: str) -> bool:
        """Whether the fleet has the capability that a stage needs."""
        return capable(self.deployment.env, capability)

    def related(self, relation: str, instance: str) -> Sequence[str]:
        """Group representative of an engine, or the fabric edges that leave its group."""
        group = cache_groups.group_of(self.deployment.recorded("cache-groups"), instance)
        if group is None:
            return []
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
