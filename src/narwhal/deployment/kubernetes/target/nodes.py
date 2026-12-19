"""Discover stage of the Kubernetes target: node inspection, topology and launch records."""

from __future__ import annotations

import copy
import hashlib
import json
import re
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from narwhal.files import write_private
from narwhal.runtime.kubernetes_api import (
    CONFIG_MAP,
    JOB,
    NODE,
    POD,
    STATEFUL_SET,
    KubernetesError,
)

from ... import kubernetes_gate, remote
from ...launch_engine import checkpoint as checkpoint_manifest
from ...launch_engine.backend import (
    ModelFormats,
    engine_backend,
    launcher,
)
from ...launch_engine.evidence import write_json
from ...launch_engine.kubernetes import (
    API_KEY_SECRET_ENV,
    SIDECAR_IMAGE_ENV,
)
from ...launch_engine.plan import API_KEY_ENV, gpu_transport
from ...pipeline.runner.context import StageContext
from ...pipeline.runner.contract import Cancelled, Interrupted, Outcome
from ...provision import discovery
from ...provision.engine_launch import check_hardware, load_launches, profiling_limits
from ...spec import fleet_env, router_settings, topology
from ...spec.fleet_resource import identity as fleet_resource
from ...spec.fleet_resource.identity import FABRIC_IMAGE_ENV
from ...spec.hosts import Host
from ...spec.inputs import node_number
from ...spec.role_env import (
    helpers,
    select_values,
    write_environment,
)
from ...spec.topology import node_not_ready
from .. import jobs, placement, rollout
from .. import objects as kubernetes_objects
from ..cluster import NAMESPACE, Cluster
from ..inputs import (
    _ENGINE_PORTS,
    GPU_RESOURCE,
    MODEL,
    MODEL_VOLUME,
    RDMA_RESOURCE,
    RUNTIME_CLASS,
    engine_nodes,
    port_problems,
    transport_problems,
)
from ..objects import controlled
from . import deployment as kubernetes_target

if TYPE_CHECKING:
    from .deployment import KubernetesDeployment


_wall: Callable[[], float] = time.time


TREE_PIN_FILE = "model-tree.json"


PINNED_TREE = "the tree the first discover found on every engine node"


DISCOVERY_TRIES = 3


class Nodes:
    """Discovery of the engine nodes and the topology derived from them."""

    def __init__(self, deployment: KubernetesDeployment) -> None:
        self.deployment = deployment

    def _discovery_gates(self, role: str) -> tuple[jobs.Gate, jobs.Gate, dict[str, Any]]:
        """Inspection gate, interface probe gate and inspection inputs of one engine."""
        env = self.deployment.topology_env()
        n = node_number(role)
        node = self.deployment.node(role)
        engine = engine_backend(env.get("NARWHAL_ENGINE_BACKEND")).engine_launcher()
        packages = engine.image_packages
        if discovery.model_file(env, n, MODEL) is not None:
            if not isinstance(engine, ModelFormats):
                raise ValueError(
                    f"{role}: this engine serves a model directory; unset NARWHAL_MODEL_PATH"
                )
            if engine.model_file_packages:
                packages += "|" + engine.model_file_packages
        job_env = [API_KEY_ENV] if env.get(API_KEY_SECRET_ENV) else []
        selected = {
            "image": discovery.value(env, n, "ENGINE_IMAGE"),
            "model_dir": MODEL,
            "run_dir": kubernetes_objects.KEEP_MOUNT,
            "environment_prefixes": engine.environment_prefixes,
            "managed_environment": sorted(engine.managed_environment),
            "job_environment": job_env,
            "packages": packages,
        }
        count = str(self.inventory()[node][self.gpu_resource()])
        script = (
            "mkdir -p /tmp/narwhal-out\n"
            f"python3 {jobs.INPUT}/probe.py < {jobs.INPUT}/inputs.json "
            "> /tmp/narwhal-out/observed.json\n"
            f"python3 {jobs.INPUT}/checkpoint.py < {jobs.INPUT}/inputs.json "
            "> /tmp/narwhal-out/checkpoint.json\n"
        )
        command = [
            "python3",
            f"{jobs.INPUT}/gate.py",
            "run",
            "--return",
            "observed.json=/tmp/narwhal-out/observed.json",
            "--return",
            "checkpoint.json=/tmp/narwhal-out/checkpoint.json",
            "--return",
            f"model-config.json={MODEL}/config.json",
            "--",
            *jobs.shell(script),
        ]
        files = {
            "probe.py": jobs.POD_PROBE.encode(),
            "checkpoint.py": Path(checkpoint_manifest.__file__).read_bytes(),
            "gate.py": Path(kubernetes_gate.__file__).read_bytes(),
            "inputs.json": json.dumps(selected).encode(),
        }
        inspect_gate = jobs.Gate(
            "discovery",
            role,
            command,
            node=node,
            files=files,
            resources={self.gpu_resource(): count},
            image=str(selected["image"]),
            runtime_class=env.get(RUNTIME_CLASS) or None,
            model_volume=json.loads(env[MODEL_VOLUME]),
        )
        interfaces = jobs.Gate(
            "fabric-probe",
            f"{role}-interfaces",
            jobs.shell(
                placement.interface_script(
                    env.get(FABRIC_IMAGE_ENV, ""),
                    discovery.rdma_ports(env, n),
                )
            ),
            node=node,
            host_network=True,
            plain=True,
        )
        return inspect_gate, interfaces, selected

    def stop_engines(self, cluster: Cluster, marker: Path) -> bool:
        """Delete the engine StatefulSets and their pods and return whether any existed."""
        component = {kubernetes_objects.COMPONENT_LABEL: kubernetes_objects.ENGINE}
        pods = {
            pod["metadata"]["uid"]
            for pod in cluster.list(POD, component)
            if self.deployment.controls(cluster, pod)
        }
        sets = {
            item["metadata"]["name"]: item["metadata"]["uid"]
            for item in cluster.list(STATEFUL_SET, component)
            if controlled(self.deployment.owner(), item)
        }
        if not pods and not sets:
            return False
        self.deployment.announce(
            "discover: stopping the engines, whose pods hold the GPUs it inspects"
        )
        written = not marker.exists()
        if written:
            write_json(marker, {"at": self.deployment.clock(), "wall": _wall()})
        try:
            for name in sets:
                self.deployment.remove(cluster, STATEFUL_SET, name)
        except KubernetesError:
            live = {
                item["metadata"]["name"]: item["metadata"]["uid"]
                for item in cluster.list(STATEFUL_SET, component)
                if not item["metadata"].get("deletionTimestamp")
            }
            if written and sets.items() <= live.items():
                marker.unlink()
            raise
        self.deployment.gates.wait_gone(
            "the engine pods",
            lambda: any(pod["metadata"].get("uid") in pods for pod in cluster.list(POD, component)),
        )
        return True

    def _engines_down(self, context: StageContext, cluster: Cluster) -> bool:
        """Whether a discover attempt stopped the engines and none runs now."""
        attempts = context.directory.parent.glob(f"attempt-*/{placement.ENGINES_STOPPED_FILE}")
        if not any(path.is_file() for path in attempts):
            return False
        component = {kubernetes_objects.COMPONENT_LABEL: kubernetes_objects.ENGINE}
        return not any(
            self.deployment.controls(cluster, pod) and not pod["metadata"].get("deletionTimestamp")
            for pod in cluster.list(POD, component)
        )

    def discover(self, context: StageContext) -> Outcome:
        """Inspect the engine nodes, derive the topology and write the launch records."""
        cluster = self.deployment.cluster(context)
        try:
            return self._discover(context, cluster)
        except (Interrupted, Cancelled):
            raise
        except Exception as error:
            try:
                down = self._engines_down(context, cluster)
            except KubernetesError:
                down = (context.directory / placement.ENGINES_STOPPED_FILE).is_file()
            if not down:
                raise
            raise placement.EnginesStopped(error) from error

    def _nodes_hold(self, cluster: Cluster, nodes: Sequence[str]) -> None:
        """Raise NodeLost when an engine node is gone or not Ready."""
        found = {name: cluster.get(NODE, name) for name in nodes}
        gone = sorted(name for name, node in found.items() if node is None)
        named = bool(engine_nodes(self.deployment.env))
        if gone:
            self.inventory_stale(gone)
            one = len(gone) == 1
            raise placement.NodeLost(
                f"discover cannot run: {'node' if one else 'nodes'} {', '.join(gone)} "
                f"{'is' if one else 'are'} gone from the cluster. It stopped no engine, and "
                + self.access_again()
            )
        lost = {name: why for name, node in found.items() if (why := node_not_ready(node))}
        component = {kubernetes_objects.COMPONENT_LABEL: kubernetes_objects.ENGINE}
        for pod in cluster.list(POD, component):
            name = (pod.get("spec") or {}).get("nodeName")
            if (
                not name
                or name in found
                or name in lost
                or not self.deployment.controls(cluster, pod)
            ):
                continue
            node = cluster.get(NODE, name)
            if node is not None and (why := node_not_ready(node)):
                lost[name] = f"{why} and holds the engine pod {pod['metadata']['name']}"
        if lost:
            leave = "delete its Node object once you know the node is off"
            if named:
                leave += ", and take its engines out of spec.engines.nodes"
            raise placement.NodeLost(
                "discover cannot run: "
                + "; ".join(f"node {name} {why}" for name, why in sorted(lost.items()))
                + ". It inspects every engine node and stops the fleet's engines to do it, and "
                "an engine pod on a lost node cannot be deleted, so it stopped none, and the "
                "controller tries again once every node is Ready. For a node that will not "
                f"return, {leave}"
            )

    def inventory_stale(self, gone: Sequence[str]) -> None:
        """Record the nodes of the access inventory that left the cluster."""
        access = (
            self.deployment.recorded("access").relative_to(self.deployment.directory).as_posix()
        )
        recorded = placement.stale_inventory(self.deployment.directory) or {}
        if recorded.get("access") == access and isinstance(recorded.get("gone"), list):
            gone = [*gone, *map(str, recorded["gone"])]
        record = {"access": access, "gone": sorted(set(gone))}
        if record != recorded:
            write_json(self.deployment.directory / placement.STALE_INVENTORY_FILE, record)

    def access_again(self) -> str:
        """Sentence that tells the operator what the next access stage does."""
        return "the next pass runs access again, which " + (
            "fails until spec.engines.nodes names only nodes the cluster has"
            if engine_nodes(self.deployment.env)
            else "takes the Ready GPU nodes the cluster has now"
        )

    def node_gone(self, node: str) -> str:
        """Record a node as gone and return what the next pass does."""
        try:
            self.inventory_stale([node])
        except ValueError:
            return "the next pass runs access"
        return self.access_again()

    def gpu_resource(self) -> str:
        """GPU resource of the fleet, named by the environment or found by access."""
        return self.deployment.env.get(GPU_RESOURCE) or str(
            placement.read_json(self.deployment.recorded("access") / "access.json")["gpu_resource"]
        )

    def inventory(self) -> dict[str, dict[str, Any]]:
        """Allocatable resources of each node recorded by access."""
        recorded = placement.read_json(self.deployment.recorded("access") / "access.json")
        found = {entry["node"]: entry["allocatable"] for entry in recorded.get("inventory", [])}
        for entry in recorded["nodes"].values():
            found.setdefault(entry["node"], entry["allocatable"])
        return found

    def _layout(self) -> tuple[list[topology.Machine], list[topology.Engine], str]:
        """Machines, engines and the reason for the layout of the engines on the nodes."""
        env = self.deployment.env
        resource = self.gpu_resource()
        machines = [
            topology.Machine(
                name,
                f"node {name}",
                [str(index) for index in range(int(str(allocatable.get(resource, "0"))))],
                gpu_resource=resource,
            )
            for name, allocatable in self.inventory().items()
        ]
        named = engine_nodes(env)
        per_engine = topology.gpus_per_engine(env)
        if not named and per_engine is not None:
            try:
                engines, why = topology.layout_by_gpus(machines, per_engine)
            except ValueError as error:
                raise ValueError(f"spec.engines.gpusPerEngine {per_engine}: {error}") from None
            return machines, engines, why
        if not named:
            engines, why = topology.layout(machines, node_loss=True)
            return machines, engines, why
        index = {machine.name: at for at, machine in enumerate(machines)}
        engines = topology.assign(machines, [index[node] for node in named.values()], per_engine)
        return machines, engines, "the engines spec.engines.nodes places"

    def _derive(
        self,
        machines: Sequence[topology.Machine],
        engines: Sequence[topology.Engine],
        observed: Mapping[str, Mapping[str, Any]],
    ) -> tuple[topology.Derived, str]:
        """Topology derived from the observed nodes, and a note on the chosen transport."""
        env = self.deployment.env
        for machine in machines:
            topology.network(machine, observed.get(machine.name, {}), True)

        def lacking(machine: topology.Machine) -> str:
            if not env.get(RDMA_RESOURCE):
                return "the fleet names no engines.resources.rdma"
            return topology.no_hca(machine)

        chosen, reason = topology.transport(env, machines, engines, lacking=lacking)
        if chosen != topology.RDMA:
            for machine in machines:
                topology.network(machine, observed.get(machine.name, {}), False)
        derived = topology.derive(env, machines, engines, node_variable="KUBERNETES_NODE")
        namespace = env[NAMESPACE]
        for engine in engines:
            n = engine.n
            merged = {**env, **derived.values}
            host = f"engine-{n}.{fleet_resource.ENGINE_SERVICE}.{namespace}.svc"
            port = discovery.value(merged, n, "ENGINE_PORT")
            attest = discovery.value(merged, n, "ATTEST_PORT")
            derived.put(env, n, "URL", f"http://{host}:{port}", "the engine's Service and port")
            derived.put(
                env,
                n,
                "ATTESTATION_URL",
                f"http://{host}:{attest}{fleet_resource.ATTESTATION_PATH}",
                "the engine's Service and attestation port",
            )
        merged = {**env, **derived.values}
        nodes = engine_nodes(merged)
        problems = [
            *port_problems(merged, nodes, named=bool(engine_nodes(env))),
            *transport_problems(merged, nodes),
            *router_settings.problems(merged),
        ]
        if problems:
            raise ValueError("; ".join(fleet_env.fleet_terms(p) for p in problems))
        return derived, f"the engines send KV over {chosen}: {reason}"

    def _discover(self, context: StageContext, cluster: Cluster) -> Outcome:
        machines, engines, why = self._layout()
        derived, _ = self._derive(machines, engines, {})
        self.deployment.derived_topology = derived.written()
        roles = self.deployment.engines()
        by_node: dict[str, list[str]] = {}
        for role in roles:
            by_node.setdefault(self.deployment.node(role), []).append(role)
        pending = {role: self._discovery_gates(role) for role in roles}
        gates: list[jobs.Gate] = []
        for node_roles in by_node.values():
            gates.append(pending[node_roles[0]][0])
            gates.extend(pending[role][1] for role in node_roles)

        def stop() -> None:
            self.stop_engines(cluster, context.directory / placement.ENGINES_STOPPED_FILE)

        self._nodes_hold(cluster, list(by_node))
        finished = self._discovery_jobs(context, cluster, gates, stop)
        results: dict[str, tuple[jobs.GateResult, jobs.GateResult]] = {}
        at = 0
        for node_roles in by_node.values():
            inspected = finished[at]
            for offset, role in enumerate(node_roles, start=1):
                results[role] = (inspected, finished[at + offset])
            at += 1 + len(node_roles)
        for role in roles:
            remote.write(context.directory / "inspection" / role, results[role][0].files)
        probed: dict[str, dict[str, Any]] = {}
        for role in roles:
            node, output = self.deployment.node(role), results[role][1].output
            if node not in probed and topology.NODE_PROBE_DONE in output.splitlines():
                probed[node] = topology.node_observation(output)
        derived, transport = self._derive(machines, engines, probed)
        unpinned = [
            r
            for r in roles
            if not discovery.value(self.deployment.env, node_number(r), "MODEL_TREE_SHA256")
        ]
        if unpinned:
            trees = {
                role: str(
                    jobs.gate_json(
                        results[role][0],
                        results[role][0].files["checkpoint.json"],
                        "checkpoint.json",
                        self.deployment.node(role),
                    ).get("model_tree_sha256", "")
                )
                for role in unpinned
            }
            tree = self.tree_to_pin(trees)
            for role in unpinned:
                derived.put(
                    self.deployment.env, node_number(role), "MODEL_TREE_SHA256", tree, PINNED_TREE
                )
        self.deployment.derived_topology = derived.written()
        self.deployment.announce(f"discover: {why}; {transport}")
        env = self.deployment.topology_env()
        if missing := [
            r for r in roles if not discovery.value(env, node_number(r), "FABRIC_INTERFACE")
        ]:
            raise ValueError(
                f"{', '.join(missing)}: discovery found no single global address on the "
                "default route's interface of its node; set spec.engines.fabricInterface, or "
                "fabricInterface in the engine's entry of spec.engines.nodes"
            )
        write_json(context.directory / "inspection" / "topology.json", derived.record())
        observations: dict[str, dict] = {}
        checkpoints: dict[str, dict] = {}
        for role in roles:
            inspected, interfaces = results[role]
            node = self.deployment.node(role)
            observed = jobs.gate_json(
                inspected, inspected.files["observed.json"], "observed.json", node
            )
            checkpoint = jobs.gate_json(
                inspected, inspected.files["checkpoint.json"], "checkpoint.json", node
            )
            status = rollout.container(inspected.pod, kubernetes_target.GATE_CONTAINER) or {}
            image = pending[role][2]["image"]
            image_id = str(status.get("imageID", ""))
            if not image_id.endswith("@" + image.rpartition("@")[2]):
                raise jobs.GateFailed(
                    self.deployment.node(role),
                    f"{role} discovery",
                    1,
                    f"the Job ran image {image_id or 'unknown'}, not {image}",
                    inspected.log,
                )
            lines = dict(
                line.split(" ", 1)
                for line in interfaces.output.splitlines()
                if line.startswith("narwhal-interfaces ")
            )
            self._ports_free(role, interfaces)
            readings = placement.hca_readings(interfaces.output)
            ports = discovery.rdma_ports(env, node_number(role))
            observed["hca_counters"] = {port: readings[port] for port in ports if port in readings}
            interface = discovery.value(env, node_number(role), "FABRIC_INTERFACE")
            listed = jobs.gate_json(
                interfaces, lines.get("narwhal-interfaces", "[]"), "interface list", node
            )
            observed.update(
                hostname=self.deployment.node(role),
                image_id=image,
                interfaces=[
                    entry
                    for entry in listed
                    if isinstance(entry, Mapping) and entry.get("ifname") == interface
                ],
                model_tree_sha256=checkpoint["model_tree_sha256"],
                model_file_count=checkpoint["file_count"],
            )
            relative = discovery.model_file(env, node_number(role), MODEL)
            if relative is not None:
                files = {row["path"]: row["sha256"] for row in checkpoint["files"]}
                if relative not in files:
                    raise ValueError(
                        f"{role}: NARWHAL_MODEL_PATH names no file in the model volume"
                    )
                observed.update(model_file=relative, model_file_sha256=files[relative])
            if checkpoint["model_tree_sha256"] != discovery.expected_tree(env, node_number(role)):
                raise jobs.GateFailed(
                    self.deployment.node(role),
                    f"{role} checkpoint",
                    1,
                    f"checkpoint tree digest {checkpoint['model_tree_sha256']} differs from "
                    + (
                        f"{discovery.expected_tree(env, node_number(role))}, the tree the first "
                        "discover pinned in status.model.treeSha256; set "
                        "spec.engines.model.treeSha256 to accept another tree"
                        if role in unpinned
                        else "NARWHAL_MODEL_TREE_SHA256"
                    ),
                    inspected.log,
                )
            observations[role] = observed
            checkpoints[role] = checkpoint
            write_json(context.directory / "inspection" / f"{role}.json", observed)
            write_json(context.directory / "inspection" / f"{role}-checkpoint.json", checkpoint)
        self._write_records(context, observations)
        values = derived.written()
        if not self.deployment.env.get(GPU_RESOURCE):
            values[GPU_RESOURCE] = self.gpu_resource()
        write_environment(context.directory / "config" / placement.TOPOLOGY_ENV, values)
        if unpinned:
            self.pin_tree(tree)
        return Outcome({"topology": derived.product()})

    def pinned_tree(self) -> str | None:
        """Checkpoint tree digest pinned by an earlier discover, or None."""
        try:
            found = placement.read_json(self.deployment.directory / TREE_PIN_FILE)
        except FileNotFoundError:
            return None
        tree = found.get("tree_sha256") if isinstance(found, dict) else None
        if not isinstance(tree, str) or not kubernetes_target.HEX64.fullmatch(tree):
            raise ValueError(f"{self.deployment.directory / TREE_PIN_FILE} holds no tree digest")
        return tree

    def tree_to_pin(self, trees: Mapping[str, str]) -> str:
        """Checkpoint tree digest to pin: the pinned one, or the single tree found on every node."""
        pinned = self.pinned_tree()
        if pinned is not None:
            return pinned
        found = set(trees.values())
        if len(found) != 1 or not kubernetes_target.HEX64.fullmatch(next(iter(found))):
            listed = "; ".join(f"{role} {tree}" for role, tree in sorted(trees.items()))
            raise ValueError(
                "the engine nodes hold different checkpoint trees, so discover pins none: "
                f"{listed}; stage one tree on every node, or set spec.engines.model.treeSha256"
            )
        return found.pop()

    def pin_tree(self, tree: str) -> None:
        """Record the checkpoint tree digest found by the first discover."""
        if self.pinned_tree() is not None:
            return
        write_json(
            self.deployment.directory / TREE_PIN_FILE,
            {"tree_sha256": tree, "at": self.deployment.clock()},
        )
        self.deployment.announce(f"discover: pinned the checkpoint tree {tree}")

    def _discovery_jobs(
        self,
        context: StageContext,
        cluster: Cluster,
        gates: Sequence[jobs.Gate],
        before: Callable[[], None],
    ) -> list[jobs.GateResult]:
        """Results of the discovery Jobs, started again after a transient failure."""
        budget = jobs.stage_seconds(self.deployment.env, "discover")
        started = self.deployment.clock()
        for attempt in range(1, DISCOVERY_TRIES + 1):
            names = self.deployment.gates.start_gates(
                context, gates, before if attempt == 1 else None
            )
            try:
                return [
                    self._discovery_result(context, gate, name)
                    for gate, name in zip(gates, names, strict=True)
                ]
            except jobs.GateFailed as error:
                if not jobs.transient(error) or attempt == DISCOVERY_TRIES:
                    raise
                if budget is not None and self.deployment.clock() - started >= budget:
                    raise
                for name in names:
                    self.deployment.remove(cluster, JOB, name)
                    self.deployment.remove(cluster, CONFIG_MAP, name)
                for name in names:
                    self.deployment.gates.gone(cluster, name)
                self.deployment.announce(
                    f"discover: {error}; starting its Jobs again ({attempt + 1})"
                )
        raise AssertionError("unreachable")

    def _discovery_result(
        self, context: StageContext, gate: jobs.Gate, name: str
    ) -> jobs.GateResult:
        try:
            return self.deployment.gates.finish_gate(context, gate, name)
        except jobs.GateFailed as error:
            resource = self.gpu_resource()
            if gate.kind != "discovery" or f"OutOf{resource}" not in str(error):
                raise
            raise jobs.GateFailed(
                gate.node or "cluster",
                f"Job {name}",
                4,
                f"the kubelet on {gate.node} refused the pod: OutOf{resource}: the node has "
                f"fewer {resource} free than it offers, so another workload holds some, such "
                "as another fleet's engines. Run one fleet on each GPU node",
                context.directory / "logs",
            ) from error

    def _ports_free(self, role: str, probe: jobs.GateResult) -> None:
        """Fail when a port of an engine is already in use on its node."""
        lines = probe.output.splitlines()
        if placement.LISTENING_DONE not in lines:
            raise jobs.GateFailed(
                self.deployment.node(role),
                f"{role} interface probe",
                4,
                "the probe did not report the node's listening ports",
                probe.log,
            )
        listening = {
            int(match[1], 16)
            for line in lines
            if (match := re.fullmatch(rf"{placement.LISTENING} ([0-9A-Fa-f]{{1,4}})", line))
        }
        n = node_number(role)
        env = self.deployment.topology_env()
        wanted: dict[str, range] = {}
        for name, what in _ENGINE_PORTS:
            bound = int(discovery.value(env, n, name))
            wanted[what] = range(bound, bound + 1)
        if nccl := discovery.nccl_port(env, n):
            wanted["NCCL port"] = range(int(nccl), int(nccl) + 1)
        low, high = discovery.value(env, n, "UCX_TCP_PORT_RANGE").split("-")
        wanted["UCX TCP port range"] = range(int(low), int(high) + 1)
        busy = [
            f"its {what} {', '.join(str(port) for port in sorted(listening & set(span)))}"
            for what, span in wanted.items()
            if listening & set(span)
        ]
        if busy:
            raise jobs.GateFailed(
                self.deployment.node(role),
                f"{role} interface probe",
                1,
                f"{role}: {'; '.join(busy)} already in use on node "
                f"{self.deployment.node(role)}, by "
                "another workload such as another fleet's engines. Run one fleet on each GPU "
                "node, or give this engine other ports",
                probe.log,
            )

    def hosts(self) -> list[Host]:
        """Engine nodes as hosts with their engine roles."""
        grouped: dict[str, list[str]] = {}
        for role, node in engine_nodes(self.deployment.topology_env()).items():
            grouped.setdefault(node, []).append(role)
        return [Host(node, NAMESPACE, None, tuple(roles)) for node, roles in grouped.items()]

    def _write_records(self, context: StageContext, observations: dict[str, dict]) -> None:
        """Write the fleet file, launch records and per-node packages from the observations."""
        env = self.deployment.topology_env()
        hosts = self.hosts()
        out = context.directory / "inspection"
        for line in discovery.check_hca_counters(hosts, env, observations):
            self.deployment.announce(f"discover: {line}")
        fleet, launches, sources, derived = discovery.build_records(hosts, env, observations, out)
        config = context.directory / "config"
        config.mkdir(mode=0o700)
        stage_env = {**env, **derived}
        revision = env[SIDECAR_IMAGE_ENV].rpartition("@sha256:")[2]
        if env.get(API_KEY_SECRET_ENV):
            fleet.setdefault("engine", {})["engine_api_key_env"] = API_KEY_ENV
        fleet.setdefault("engine", {})["attestation_key_path"] = (
            f"{fleet_resource.ATTESTATION_KEY_MOUNT}/key"
        )
        engine = launcher(fleet.get("engine", {}).get("backend"))
        selected = {}
        for role in launches["engines"]:
            selected[role] = select_values(
                "engine", node_number(role), fleet, stage_env, by_reference=True
            )
            selected[role]["NARWHAL_DEPLOYMENT_REVISION"] = revision
        for role, entry in launches["engines"].items():
            if entry["transfer"]["transport"] == "ucx_tcp":
                entry["transfer"]["gpu_tls"] = gpu_transport(
                    role, entry["transfer"], entry["gpu_visibility_env"], pod=True
                )
        write_json(config / "engine-launch.json", launches)
        records = load_launches(config / "engine-launch.json", list(selected), selected)
        check_hardware(fleet, records)
        snapshots = {helper.name: helper.source.read_bytes() for helper in helpers(engine)}
        for helper in helpers(engine):
            for role in selected:
                selected[role][helper.sha256_env] = hashlib.sha256(
                    snapshots[helper.name]
                ).hexdigest()
        router = select_values("router", None, fleet, stage_env, by_reference=True)
        package = context.directory / "package"
        for host in hosts:
            folder = package / host.id
            folder.mkdir(mode=0o700, parents=True)
            for role in host.roles:
                write_environment(folder / f".env.{role}", selected[role])
                write_json(folder / f"engine-launch.{role}.json", records[role])
            for name, content in snapshots.items():
                write_private(folder / name, content)
        write_json(package / "profiling-limits.json", profiling_limits(records, fleet))
        resolved = copy.deepcopy(fleet)
        for entry in resolved["engines"]:
            for name in ("url", "attestation_url"):
                reference = re.fullmatch(r"\$\{([^}]+)\}", entry.get(name, ""))
                if reference:
                    entry[name] = router[reference[1]]
        write_json(config / "fleet.json", fleet)
        write_json(package / "fleet.json", resolved)
        write_json(config / "engine-launch.sources.json", sources)
        write_environment(
            config / "deployment.env", {**(self.deployment.derived_topology or {}), **derived}
        )
