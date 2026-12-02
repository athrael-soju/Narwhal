"""The fleet status the controller publishes: conditions, stages, engines and routers."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from narwhal.runtime import kubernetes_api
from narwhal.runtime.kubernetes_api import (
    KubernetesError,
    NotFound,
)

from ...pipeline.deploy_graph import ENGINE
from ...pipeline.run_record import (
    CANCELLED,
    FAILED,
    INTERRUPTED,
    INVALIDATED,
    PASSED,
    RUNNING,
    TIMEOUT,
)
from ...spec.fleet_resource.identity import (
    ENGINE_NODES_READY,
    READY,
    RECONCILING,
    STAGES,
    STALLED,
    STOPPED,
    stage_condition,
)
from .. import placement as kubernetes_placement
from ..graph import KUBERNETES_GRAPH
from ..placement import EngineNodes
from ..target import deployment as kubernetes_target
from ..target import nodes as target_nodes
from ..target.deployment import FLEET, KubernetesDeployment
from . import controller as controller_module
from . import fleets, log, passes, runs

if TYPE_CHECKING:
    from .controller import Controller


ENGINE_NODE_NOT_READY = "EngineNodeNotReady"


ENGINES_HELD = "EnginesHeld"


REUSED = "Reused"


STOPPED_STAGE = "stopped"


_PRECEDENCE = (FAILED, TIMEOUT, INTERRUPTED, CANCELLED, RUNNING, INVALIDATED, PASSED)


def _time(seconds: float) -> str:
    return datetime.fromtimestamp(math.floor(seconds), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _camel(status: str) -> str:
    return "".join(part.capitalize() for part in re.split(r"[^A-Za-z0-9]+", status) if part)


def _condition(kind: str, status: bool | None, reason: str, message: str) -> dict[str, Any]:
    value = "Unknown" if status is None else ("True" if status else "False")
    return {
        "type": kind,
        "status": value,
        "reason": reason,
        "message": passes.message(message),
    }


def stage_order(until: str | None) -> tuple[str, ...]:
    """Return the stages a pass up to `until` decides, in order."""
    if until is None:
        return STAGES
    return STAGES[: STAGES.index(until) + 1]


@dataclass(frozen=True)
class Progress:
    """What the run record says about a fleet's stages, as its status reports them."""

    conditions: tuple[dict[str, Any], ...]
    stages: dict[str, dict[str, Any]]
    stage: str
    engines: str
    serving: bool
    settled: bool
    reached: str = ""


def progress(
    record: Mapping[str, Any] | None,
    *,
    until: str | None,
    engines: int,
    stopped: bool = False,
    was_serving: bool = False,
    engines_stopped_at: float | None = None,
) -> Progress:
    """Return the status a run record gives: one condition and one count per stage it holds.

    The record keeps earlier passes' entries as passed until those stages run again, so only an
    entry that started since counts.
    """
    entries = list((record or {}).get("stages", {}).values())
    order = stage_order(until)
    conditions = []
    counts: dict[str, dict[str, Any]] = {}
    current = ""
    for stage in STAGES:
        found = [entry for entry in entries if entry["stage"] == stage]
        if not found:
            continue
        statuses = {entry["status"] for entry in found}
        worst = next(status for status in _PRECEDENCE if status in statuses)
        passed = [entry for entry in found if entry["status"] == PASSED]
        total = len(found)
        if KUBERNETES_GRAPH.stages[stage].scope == ENGINE:
            total = max(total, engines)
        count: dict[str, Any] = {"passed": len(passed), "total": total}
        if passed:
            count["lastPassedTime"] = _time(max(entry["ended_at"] for entry in passed))
        counts[stage] = count
        reasons = list(dict.fromkeys(r for entry in found for r in entry["reasons"]))
        message = f"ran because: {'; '.join(reasons)}" if reasons else ""
        failed = [entry for entry in found if entry["status"] in (FAILED, TIMEOUT)]
        if failed:
            entry = failed[0]
            text = entry["failure"]["message"]
            message = f"{text}; {message}" if message else text
        if stage not in order:
            note = f"from an earlier pass; spec.until stops at {order[-1]}"
            message = f"{message}; {note}" if message else note
        status = True if worst == PASSED else (None if worst == RUNNING else False)
        reason = _camel(worst)
        sources = sorted({entry["reused"]["run_id"] for entry in passed if entry.get("reused")})
        if worst == PASSED and sources and all(entry.get("reused") for entry in passed):
            reason = REUSED
            note = f"evidence reused from run {', '.join(sources)}"
            message = f"{note}; {message}" if message else note
        conditions.append(_condition(stage_condition(stage), status, reason, message))
        if worst == RUNNING or (not current and worst != PASSED and stage in order):
            current = stage
    if not current and counts:
        # The last stage the pass decides, not one beyond `until` that an earlier pass left.
        held = [stage for stage in order if stage in counts] or [s for s in STAGES if s in counts]
        current = held[-1]
    settled = all(
        entry["status"] == PASSED for entry in entries if entry["stage"] in order
    ) and bool(entries)
    checked = len(_checked(record, engines_stopped_at))
    router = [entry for entry in entries if entry["stage"] == kubernetes_target.LAST_STAGE]
    serves = (PASSED, RUNNING) if was_serving else (PASSED,)
    serving = (
        not stopped
        and bool(router)
        and all(e["status"] in serves and _since(e, engines_stopped_at) for e in router)
    )
    # Stopping starts no stage, so the stage started last is still the one the latest pass reached.
    reached = max(entries, key=lambda entry: entry["started_at"])["stage"] if entries else ""
    return Progress(
        tuple(conditions),
        counts,
        current,
        f"{checked}/{engines}",
        serving,
        settled,
        reached,
    )


def _since(entry: Mapping[str, Any], stopped_at: float | None) -> bool:
    """Return whether a stage's entry started since `discover` last stopped the engines."""
    return stopped_at is None or entry["started_at"] > stopped_at


def _checked(record: Mapping[str, Any] | None, stopped_at: float | None) -> set[str]:
    """Return the engine roles that passed `engine-check` since `discover` last stopped them."""
    return {
        entry["instance"]
        for entry in ((record or {}).get("stages") or {}).values()
        if entry["stage"] == "engine-check"
        and entry["status"] == PASSED
        and _since(entry, stopped_at)
    }


def _on_ready_nodes(
    engines: str,
    record: Mapping[str, Any] | None,
    nodes: EngineNodes,
    stopped_at: float | None = None,
) -> str:
    """Return `status.engines`, "<passed>/<total>", without engines on a node not Ready now."""
    return _without(
        engines,
        record,
        {role for role, node in nodes.nodes.items() if node in nodes.lost},
        stopped_at,
    )


def _without(
    engines: str,
    record: Mapping[str, Any] | None,
    roles: set[str],
    stopped_at: float | None = None,
) -> str:
    """Return `status.engines`, "<passed>/<total>", less the engine `roles` given."""
    if not roles:
        return engines
    passed, _, total = engines.partition("/")
    gone = len(_checked(record, stopped_at) & roles)
    return f"{max(int(passed) - gone, 0)}/{total}"


def _engine_count(record: Mapping[str, Any] | None, spec: Mapping[str, Any]) -> int:
    """Return how many engines the fleet runs."""
    entry = ((record or {}).get("stages") or {}).get("discover") or {}
    derived = ((entry.get("products") or {}).get("topology") or {}).get("engines")
    if entry.get("status") == PASSED and isinstance(derived, list) and derived:
        return len(derived)
    return len((spec.get("engines") or {}).get("nodes") or [])


def _same_status(desired: Mapping[str, Any], live: Mapping[str, Any]) -> bool:
    def comparable(status: Mapping[str, Any]) -> dict[str, Any]:
        found = {k: v for k, v in status.items() if k != "conditions"}
        found["conditions"] = {
            c.get("type"): {k: v for k, v in c.items() if k != "lastTransitionTime"}
            for c in status.get("conditions") or []
        }
        return found

    return comparable(desired) == comparable(live)


def _timed(
    conditions: Sequence[Mapping[str, Any]],
    live: Sequence[Mapping[str, Any]],
    generation: int,
    now: str,
) -> list[dict[str, Any]]:
    """Return each condition with its observedGeneration."""
    before = {c.get("type"): c for c in live}
    found = []
    for condition in conditions:
        old = before.get(condition["type"]) or {}
        since = old.get("lastTransitionTime") if old.get("status") == condition["status"] else None
        found.append(
            {**condition, "observedGeneration": generation, "lastTransitionTime": since or now}
        )
    return found


class Publisher:
    """The fleet status the controller publishes: conditions, stages, engines and routers."""

    def __init__(self, controller: Controller) -> None:
        self.controller = controller

    def deployment_status(self, deployment: KubernetesDeployment) -> None:
        """Give the routers the deployment status and the chart's Prometheus the sidecars.

        A failed write keeps what was there, and the next pass writes it again.
        """
        try:
            deployment.routers.publish_deployment_status(self.controller.settings.fleet)
        except (KubernetesError, OSError, ValueError, LookupError, TypeError) as exc:
            log.log.warning("the deployment status was not written: %s", exc)
        try:
            deployment.routers.publish_sidecar_targets()
        except (KubernetesError, OSError, ValueError, LookupError, TypeError) as exc:
            log.log.warning("the sidecar targets were not written: %s", exc)

    def publish(
        self,
        fleet: Mapping[str, Any],
        outcome: passes.Outcome,
        *,
        directory: Path | None = None,
        started: int | None = None,
    ) -> None:
        """Write the fleet's status if it changed."""
        # Read the cached fleet before the status lock; the informer's handler takes them reversed.
        cached = self.controller.informer.get(kubernetes_api.key(fleet))
        with self.controller.status_lock:
            self._publish_now(fleet, cached, outcome, directory=directory, started=started)

    def _publish_now(
        self,
        fleet: Mapping[str, Any],
        cached: Mapping[str, Any] | None,
        outcome: passes.Outcome,
        *,
        directory: Path | None,
        started: int | None,
    ) -> None:
        uid, generation = fleets.uid(fleet), fleets.generation(fleet)
        if cached is None or fleets.uid(cached) != uid:
            return
        spec = fleets.spec(fleet)
        live = self.controller.written.get(uid) or {}
        if directory is None and uid:
            directory = runs.run_directory(self.controller.state, self.controller.namespace, uid)
        record = runs.read_record(directory) if directory is not None else None
        nodes = self.controller.nodes.get(uid)
        engines = _engine_count(record, spec)
        stopped = bool(spec.get("stopped"))
        stopped_at = (
            kubernetes_placement.engines_stopped_at(directory) if directory is not None else None
        )
        was = live["serving"] if "serving" in live else (cached.get("status") or {}).get("serving")
        found = progress(
            record,
            until=spec.get("until"),
            engines=engines,
            stopped=stopped or outcome.stopped,
            was_serving=bool(was),
            engines_stopped_at=stopped_at,
        )
        observed = generation
        if outcome.stalled is None and not outcome.stopped and started is None:
            observed = int(live.get("observedGeneration") or generation)
        ready = (
            outcome.stalled is None
            and not stopped
            and not outcome.retrying
            and self.controller.ready.get(uid) == generation
            and found.settled
        )
        degraded = ready and nodes is not None and bool(nodes.lost)
        lost = {
            row["iid"] for row in (nodes.rows() if nodes is not None else []) if not row["ready"]
        }
        held = {
            iid: why
            for iid, why in sorted((self.controller.held.get(uid) or {}).items())
            if iid not in lost
        }
        if outcome.stalled is not None:
            stalled = _condition(STALLED, True, *outcome.stalled)
            reconciling = _condition(RECONCILING, False, "Stalled", "the fleet waits for an edit")
            ready_condition = _condition(READY, False, outcome.not_ready, outcome.stalled[1])
        elif outcome.stopped:
            stalled = _condition(STALLED, False, "Stopped", "the fleet is stopped")
            reconciling = _condition(RECONCILING, False, "Stopped", "the fleet is stopped")
            ready_condition = _condition(READY, False, "Stopped", "spec.stopped is true")
        elif degraded:
            assert nodes is not None
            message = nodes.condition()[2]
            stalled = _condition(
                STALLED, False, "Reconciling", "a pass runs every 60 seconds until the node returns"
            )
            reconciling = _condition(RECONCILING, True, ENGINE_NODE_NOT_READY, message)
            ready_condition = _condition(READY, False, ENGINE_NODE_NOT_READY, message)
        elif ready and held:
            stalled = _condition(STALLED, False, "Ready", "every stage passed")
            reconciling = _condition(RECONCILING, False, "Ready", "every stage passed")
            message = f"the routers hold {', '.join(held)} out of placement: " + "; ".join(
                f"{iid} {why}" for iid, why in held.items()
            )
            ready_condition = _condition(READY, False, ENGINES_HELD, message)
        elif ready:
            stalled = _condition(STALLED, False, "Ready", "every stage passed")
            reconciling = _condition(RECONCILING, False, "Ready", "every stage passed")
            message = f"every stage up to {found.stage} passed"
            if spec.get("until") and spec["until"] != kubernetes_target.LAST_STAGE:
                message += (
                    f"; spec.until stops the run there, before {kubernetes_target.LAST_STAGE}"
                )
            ready_condition = _condition(READY, True, "Passed", message)
        else:
            stalled = _condition(STALLED, False, "Reconciling", "a pass is under way")
            if outcome.retrying:
                why = ("Retrying", passes.message(outcome.retrying))
            elif outcome.stopping:
                why = ("Stopping", "the fleet stops")
            else:
                why = ("Running", f"stage {found.stage or 'access'} runs")
            reconciling = _condition(RECONCILING, True, *why)
            ready_condition = _condition(READY, False, why[0], why[1])
        gone = "the routers, HAProxy, engines and Jobs are deleted; the volumes stay"
        if found.reached:
            gone += f"; the last pass reached {found.reached}"
        stopped_condition = _condition(
            STOPPED,
            outcome.stopped,
            "Stopped" if outcome.stopped else ("Stopping" if stopped else "Running"),
            gone if outcome.stopped else "spec.stopped is false",
        )
        node_conditions = []
        engines_count = found.engines
        if nodes is not None:
            node_conditions.append(_condition(ENGINE_NODES_READY, *nodes.condition()))
            engines_count = _on_ready_nodes(found.engines, record, nodes, stopped_at)
        if held:
            engines_count = _without(
                engines_count, record, {f"engine-{iid[1:]}" for iid in held}, stopped_at
            )
        now = _time(self.controller.clock())
        conditions = _timed(
            [
                ready_condition,
                reconciling,
                stalled,
                stopped_condition,
                *node_conditions,
                *found.conditions,
            ],
            live.get("conditions") or [],
            observed,
            now,
        )
        desired: dict[str, Any] = {
            "observedGeneration": observed,
            "conditions": conditions,
            # A discover that stopped the engines and failed leaves the routers' record passed.
            "serving": found.serving
            and not stopped
            and not outcome.stopped
            and outcome.not_ready != controller_module.ENGINES_STOPPED,
            "engines": "0/" + found.engines.split("/")[1] if outcome.stopped else engines_count,
            "stages": found.stages,
            "previousRuns": list(self.controller.previous.get(uid, [])),
        }
        if outcome.stopped:
            desired["stage"] = STOPPED_STAGE
        elif found.stage:
            desired["stage"] = found.stage
        pinned = self._pinned_tree(directory, spec)
        if pinned:
            desired["model"] = {"treeSha256": pinned}
        if self.controller.export_records.get(uid):
            desired["exports"] = list(self.controller.export_records[uid])
        if self.controller.fleet_answers.get(uid):
            desired["fleetRequests"] = list(self.controller.fleet_answers[uid])
        if _same_status(desired, live):
            return
        # The uid test lands the patch only on this fleet; server-side apply has no such test.
        operations: list[dict[str, Any]] = [
            {"op": "test", "path": "/metadata/uid", "value": uid},
            {"op": "add", "path": "/status", "value": desired},
        ]
        try:
            written = self.controller.writer.patch(
                FLEET, fleet["metadata"]["name"], operations, status=True
            )
        except NotFound:
            self.controller.written.pop(uid, None)
            return
        except (KubernetesError, ValueError) as exc:
            log.log.warning("fleet status not written: %s", exc)
            self.controller.written[uid] = None
            return
        self.controller.written[uid] = dict(written.get("status") or desired)

    def _pinned_tree(self, directory: Path | None, spec: Mapping[str, Any]) -> str | None:
        """Return the tree discover pinned for a fleet that sets none, or None."""
        if directory is None or (spec.get("engines") or {}).get("model", {}).get("treeSha256"):
            return None
        found = runs.read_private(directory / target_nodes.TREE_PIN_FILE)
        tree = (found or {}).get("tree_sha256")
        return tree if isinstance(tree, str) and kubernetes_target.HEX64.fullmatch(tree) else None
