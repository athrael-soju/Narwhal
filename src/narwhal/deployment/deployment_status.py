"""The deployment status document that `narwhal deploy run` gives each router to export.

After each run, passed or not, the workstation builds the document from the run record and
uploads it to every router host as `runs/deployment/deployment-status.json` in the
deployment directory. Each router reads it on every scrape of `/metrics`.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ..contracts import DEPLOYMENT_STATUS, versioned
from .run_record import PASSED

# Where each router host keeps the document, under its deployment directory.
HOST_PATH = "runs/deployment/deployment-status.json"
# The workstation's copy, beside the run record, which keeps the last passed run's time.
LOCAL_NAME = "deployment-status.json"
# The edge results that `fabric-edge` keeps in its attempt directory.
EDGE_RESULTS = "edge-results.json"


def _ended(entry: Mapping[str, Any] | None) -> float | None:
    if entry is None or entry["status"] != PASSED:
        return None
    ended = entry.get("ended_at")
    return float(ended) if isinstance(ended, int | float) else None


def _measured(entry: Mapping[str, Any]) -> float | None:
    """Return when a passed stage's evidence was measured.

    For evidence reused from an earlier run, this is the time that run measured it.
    """
    reused = entry.get("reused")
    if reused is not None and entry["status"] == PASSED:
        return float(reused["measured_at"])
    return _ended(entry)


def slo(record: Mapping[str, Any], directory: Path) -> dict[str, Any] | None:
    """Return the SLO targets that `fleet-limits` wrote for the run in `directory`.

    The targets go into the routers' fleet, with their origin: `configured` (from `spec.slo`) or
    `derived`. The value is None until `fleet-limits` passes, and when its fleet file is unreadable.
    """
    entry = next(
        (
            entry
            for entry in record["stages"].values()
            if entry["stage"] == "fleet-limits" and entry["status"] == PASSED
        ),
        None,
    )
    if entry is None:
        return None
    try:
        found = json.loads((directory / entry["directory"] / "fleet.json").read_text())
    except (OSError, ValueError):
        return None
    targets = found.get("slo") if isinstance(found, dict) else None
    if not isinstance(targets, dict):
        return None
    return {
        "ttft_s": targets.get("ttft_s"),
        "tpot_s": targets.get("tpot_s"),
        "origin": targets.get("origin", "configured"),
    }


def build(
    record: Mapping[str, Any],
    directory: Path,
    order: Sequence[str],
    last_stage: str,
    fleet: str,
    target: str,
    previous: Mapping[str, Any] | None = None,
    engine_nodes: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return the status of the run in `directory`, whose stages run in `order` up to `last_stage`.

    On Kubernetes, `engine_nodes` gives each engine's iid, its node and whether that node is
    Ready. The status carries them as `engine_nodes`.
    """
    covered = set(order[: order.index(last_stage) + 1])
    entries = [entry for entry in record["stages"].values() if entry["stage"] in covered]
    stages = [
        {
            "stage": entry["stage"],
            "instance": entry["instance"],
            "state": entry["status"],
            # A stage whose evidence came from an earlier run names that run.
            **({"reused_from": entry["reused"]["run_id"]} if entry.get("reused") else {}),
        }
        for entry in sorted(
            entries, key=lambda entry: (order.index(entry["stage"]), entry["instance"])
        )
    ]
    # A stage of a capability that no engine has runs no instance. The run passed when the
    # last stage passed and every recorded stage before it passed.
    ran = {entry["stage"] for entry in entries}
    passed = last_stage in ran and all(entry["status"] == PASSED for entry in entries)
    ends = [_ended(entry) for entry in entries]
    last_passed = (previous or {}).get("last_passed_at")
    if passed and all(end is not None for end in ends):
        last_passed = max(end for end in ends if end is not None)

    def latest(stage: str) -> float | None:
        times = [_measured(entry) for entry in entries if entry["stage"] == stage]
        found = [time for time in times if time is not None]
        return max(found) if found else None

    fabric = []
    engines = []
    for entry in entries:
        if entry["status"] != PASSED:
            continue
        if entry["stage"] == "fabric-edge":
            results = directory / entry["directory"] / EDGE_RESULTS
            if not results.is_file():
                continue
            samples = json.loads(results.read_text())
            measured = [s["measured_gbps"] for s in samples]
            budgets = [r["required_gbps"] for s in samples for r in s["roles"].values()]
            if measured and budgets:
                fabric.append(
                    {
                        "edge": entry["instance"],
                        "measured_gbps": min(measured),
                        "budget_gbps": max(budgets),
                    }
                )
        elif entry["stage"] == "attest-capture":
            binding = entry["products"].get("binding")
            if isinstance(binding, str):
                engines.append(
                    {
                        "iid": "n" + entry["instance"].rsplit("-", 1)[1],
                        "generation": binding,
                        "attested_at": _ended(entry),
                    }
                )
    body = {
        "fleet": fleet,
        "target": target,
        "run_id": record["run_id"],
        "updated_at": max(
            [e.get("ended_at") or e.get("started_at") or 0.0 for e in entries] or [0.0]
        ),
        "last_passed_at": last_passed,
        "qualified_at": latest("preflight"),
        "profiled_at": latest("profile"),
        "calibrated_at": latest("calibrate"),
        "stages": stages,
        "fabric": sorted(fabric, key=lambda edge: edge["edge"]),
        "engines": sorted(engines, key=lambda engine: engine["iid"]),
    }
    if engine_nodes is not None:
        body["engine_nodes"] = [
            {"iid": str(row["iid"]), "node": str(row["node"]), "ready": bool(row["ready"])}
            for row in sorted(engine_nodes, key=lambda row: str(row["iid"]))
        ]
    return versioned(DEPLOYMENT_STATUS, body)
