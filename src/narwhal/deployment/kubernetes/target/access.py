"""The access and model stages: cluster permissions, image pulls and the model volume."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from narwhal.runtime.kubernetes_api import (
    NODE,
)

from ... import kubernetes_gate, model_fetch
from ...launch_engine.evidence import write_json
from ...pipeline.runner.context import StageContext
from ...provision import discovery
from ...spec import topology
from ...spec.fleet_resource import identity as fleet_resource
from .. import jobs
from ..inputs import (
    FLEET_UID,
    GPU_RESOURCE,
    MODEL,
    MODEL_VOLUME,
    RDMA_RESOURCE,
    engine_nodes,
    model_source,
    node_choice,
    offered_gpu,
    selected_nodes,
    tolerations,
)
from . import deployment as kubernetes_target

if TYPE_CHECKING:
    from .deployment import KubernetesDeployment


class Access:
    """The access and model stages: cluster permissions, image pulls and the model volume."""

    def __init__(self, deployment: KubernetesDeployment) -> None:
        self.deployment = deployment

    def access(self, context: StageContext) -> None:
        """Check the namespace holds the fleet and each engine's node offers the pods' resources."""
        cluster = self.deployment.cluster(context)
        problems = []
        found = cluster.get(kubernetes_target.FLEET, fleet_resource.NAME)
        uid = (found or {}).get("metadata", {}).get("uid")
        if found is None:
            problems.append(
                f"namespace {cluster.namespace} holds no {fleet_resource.KIND} "
                f"{fleet_resource.NAME}"
            )
        elif uid != self.deployment.env[FLEET_UID]:
            problems.append(
                f"the {fleet_resource.KIND} in {cluster.namespace} has uid {uid}, not "
                f"{self.deployment.env[FLEET_UID]}; the fleet was deleted and made again, "
                "so start a new run"
            )
        nodes = {}
        rdma = self.deployment.env.get(RDMA_RESOURCE, "")
        inventory: list[dict[str, Any]] = []
        named = engine_nodes(self.deployment.env)
        tolerated = tolerations(self.deployment.env)
        resource = self.deployment.env.get(GPU_RESOURCE) or ""
        if not resource:
            offering: list[Mapping[str, Any]]
            if named:
                got = [cluster.get(NODE, name) for name in dict.fromkeys(named.values())]
                offering = [entry for entry in got if entry is not None]
            else:
                offering, _ = selected_nodes(
                    cluster.list(NODE), node_choice(self.deployment.env)[1]
                )
            resource, problem = offered_gpu(offering)
            if problem:
                problems.append(problem)
        for role, name in named.items():
            node = cluster.get(NODE, name)
            if node is None:
                problems.append(
                    f"the cluster has no node {name} for {role}: take {role} out of "
                    "spec.engines.nodes, or bring the node back"
                )
                continue
            allocatable = node.get("status", {}).get("allocatable", {})
            nodes[role] = {"node": name, "allocatable": allocatable}
            if name not in [entry["node"] for entry in inventory]:
                inventory.append({"node": name, "allocatable": allocatable})
            if (
                not str(allocatable.get(resource, "0")).isdigit()
                or int(allocatable.get(resource, "0")) < 1
            ):
                problems.append(f"node {name} of {role} offers no {resource}")
            if rdma and not str(allocatable.get(rdma, "0")).strip("0"):
                problems.append(f"node {name} of {role} offers no {rdma}")
            # Condition taints pass: a lost node makes the stages that run there wait.
            taints = [
                taint
                for taint in topology.untolerated(node, [resource, rdma], tolerated)
                if not taint.startswith(topology.CONDITION_TAINTS)
            ]
            if taints:
                one = len(taints) == 1
                problems.append(
                    f"node {name} of {role} {topology.tainted(taints)}: remove the "
                    f"{'taint' if one else 'taints'}, or place {role} on another node, or "
                    f"tolerate {'it' if one else 'them'} in spec.engines.tolerations"
                )
        if not named:
            count, selector = node_choice(self.deployment.env)
            listed = cluster.list(NODE)
            matching, skipped = selected_nodes(listed, selector)
            try:
                machines, unusable = topology.node_machines(matching, (), resource, tolerated)
            except ValueError as error:
                problems.append(
                    f"{error} that matches spec.engines.nodeSelector" if selector else str(error)
                )
                machines, unusable = [], []
            skipped += unusable
            if count is not None and machines and len(machines) < count:
                one = len(machines) == 1
                nodes_that = "node that offers" if one else "nodes that offer"
                matches = f" and {'matches' if one else 'match'} spec.engines.nodeSelector"
                problems.append(
                    f"spec.engines.nodeCount is {count}, but the cluster has only "
                    f"{len(machines)} Ready, schedulable {nodes_that} {resource}"
                    + (matches if selector else "")
                    + f": {', '.join(machine.name for machine in machines)}"
                )
            elif count is not None:
                skipped += [
                    f"node {m.name} is beyond spec.engines.nodeCount" for m in machines[count:]
                ]
                machines = machines[:count]
            by_name = {str(node["metadata"]["name"]): node for node in listed}
            for machine in machines:
                allocatable = (by_name[machine.name].get("status") or {}).get("allocatable") or {}
                inventory.append({"node": machine.name, "allocatable": allocatable})
            for line in skipped:
                self.deployment.announce(f"access: skipped {line}")
        write_json(
            context.directory / "access.json",
            {
                "namespace": cluster.namespace,
                "fleet": {"name": fleet_resource.NAME, "uid": uid},
                "nodes": nodes,
                "inventory": inventory,
                "gpu_resource": resource,
            },
        )
        if problems:
            raise jobs.GateFailed(
                "cluster", "access", 1, "; ".join(problems), context.directory / "access.json"
            )

    def model(self, context: StageContext) -> None:
        """Fetch the checkpoint into the model volume with one model Job."""
        found = model_source(self.deployment.env)
        assert found is not None
        volume = json.loads(self.deployment.env[MODEL_VOLUME])
        expected = discovery.expected_tree(self.deployment.env, 1)
        request = {"tree_sha256": expected, "source": model_fetch.source_fields(found)}
        nodes: list[str | None] = [None]
        if "hostPath" in volume:
            nodes = [*sorted(self.deployment.nodes.inventory())]
        archive = {
            kubernetes_gate.INPUTS: kubernetes_gate.pack(
                {"model.json": json.dumps(request).encode()}
            )
        }
        gates = []
        for index, node in enumerate(nodes):
            out = f"/tmp/narwhal-out/staged-{index}.json"
            command = [
                "python",
                "-m",
                "narwhal.deployment.model_fetch",
                "volume",
                "--spec",
                "/tmp/narwhal-in/model.json",
                "--root",
                MODEL,
                "--out",
                out,
            ]
            gates.append(
                jobs.Gate(
                    "model-fetch",
                    node or "model",
                    jobs.gate_command(
                        inputs=True, returns={f"staged-{index}.json": out}, command=command
                    ),
                    node=node,
                    files=archive,
                    model_volume=volume,
                    model_writes=True,
                )
            )
        results = self.deployment.gates.gates(context, gates)
        for result in results:
            for name, data in result.files.items():
                staged = jobs.gate_json(result, data, name)
                self.deployment.announce(
                    f"model: {staged['action']} the checkpoint {staged['tree_sha256']}"
                )
