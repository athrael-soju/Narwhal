"""Plan, run, status and down commands of narwhal deploy for the Kubernetes target."""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ... import command_results as results
from ..capacity import feasibility
from ..capacity.estimate import UNDERIVED, config_path, estimate, estimate_field, workstation_config
from ..capacity.estimate import priced as price_env
from ..pipeline import run_record
from ..pipeline.command_rows import (
    access_logs,
    decision_rows,
    degraded,
    invalid,
    live_rows,
    slo_row,
    stage_rows,
    stopped_stages,
    until,
)
from ..pipeline.run_record import RunLocked
from ..pipeline.runner.contract import check_directory
from ..spec import fleet_env as spec_fleet_env
from ..spec import inputs as deploy_inputs
from ..spec import topology
from ..spec.fleet_resource import identity as fleet_resource
from . import cli as kubernetes_cli
from . import cluster as cluster_client
from . import placement
from .graph import KUBERNETES_GRAPH
from .target import deployment as kubernetes_target


def _own(managers: list[str]) -> str:
    """Sentence start that names the field managers of the fleet spec."""
    return f"{', '.join(managers)} {'owns' if len(managers) == 1 else 'own'}"


def _cluster_fleet(args: argparse.Namespace, env: dict[str, str]) -> Any:
    """Fleet built from the fleet file, or None after reporting its input problems."""
    try:
        built = kubernetes_cli.prepare(
            args.fleet_document,
            env,
            until=args.until,
            reuse_from=getattr(args, "reuse_from", None),
        )
    except deploy_inputs.InputError as error:
        invalid(args.action, [spec_fleet_env.fleet_terms(problem) for problem in error.problems])
        return None
    if built.dropped:
        print(f"Note: the controller ignores {', '.join(built.dropped)}, which SSH hosts read")
    return built


def _refused(action: str, error: kubernetes_target.ClusterError) -> int | None:
    """Report a fleet refused by the API server and return 2, or None for another error."""
    if error.code != 422:
        return None
    results.record_error("invalid_input", error.message, stage="apply")
    results.set_status("invalid_input")
    print(
        f"narwhal: deploy {action}: the API server refused the fleet: {error.message}",
        file=sys.stderr,
    )
    return 2


def _conflict(action: str, error: kubernetes_cli.FleetConflict, status: str, code: str) -> None:
    """Record and print a conflict with other field managers."""
    fields = [{"manager": manager, "field": path} for manager, path in error.fields]
    results.record_error(code, str(error), stage="apply", context={"fields": fields})
    results.set_status(status)
    print(f"narwhal: deploy {action}: {error}", file=sys.stderr)


def _fleet_line(fleet: Mapping[str, Any]) -> None:
    """Print a one-line summary of the fleet and its stall."""
    found = kubernetes_cli.summary(fleet)
    states = ", ".join(f"{c['type']} {c['status']}" for c in found["conditions"])
    print(
        f"{fleet_resource.KIND} {found['name']} in {found['namespace']}: "
        f"{states or 'no status yet'}; stage {found['stage'] or 'none'}, engines "
        f"{found['engines'] or '0/0'}, {'serving' if found['serving'] else 'not serving'}"
    )
    stall = kubernetes_cli.conditions(fleet).get(fleet_resource.STALLED) or {}
    if stall.get("status") == "True":
        print(f"  Stalled: {stall.get('reason')}: {stall.get('message')}")


def _evidence(session: kubernetes_cli.Session, action: str) -> dict[str, Any]:
    """Copy the evidence of the run and return the export totals, or the error."""
    try:
        return session.export().data()
    except (kubernetes_cli.ExportError, kubernetes_target.ClusterError, OSError) as error:
        print(f"narwhal: deploy {action}: warning: evidence not copied: {error}", file=sys.stderr)
        return {"error": str(error)}


def _recorded_env(directory: Path, env: Mapping[str, str]) -> tuple[dict[str, str], str]:
    """Environment that the estimate prices, and a note on its basis."""
    if feasibility.named(env):
        return dict(env), ""
    recorded = placement.recorded_topology(directory) if directory.is_dir() else {}
    if not recorded:
        return dict(env), (
            "the estimate prices the fleet's own variables: the controller derives the "
            "engines' GPUs and transport from the nodes, which the workstation does not read, "
            f"and the run directory holds no passed discover yet; {UNDERIVED}"
        )
    if topology.gpus_per_engine(env):
        recorded = {
            k: v for k, v in recorded.items() if not re.fullmatch(fleet_resource.GPU_IDS_ENTRY, k)
        }
    priced = {**recorded, **env}
    return priced, price_env(priced, "the run's last discover derived")


def _cluster_plan(args: argparse.Namespace, env: dict[str, str]) -> int:
    """Report the stages that a run would execute against the live fleet."""
    built = _cluster_fleet(args, env)
    if built is None:
        return 2
    directory = args.run.resolve()
    if directory.exists():
        check_directory(directory)
    fleet_env = kubernetes_cli.fleet_env(built.fleet, env, kubernetes_cli.permissive([built.fleet]))
    config = workstation_config(args.model) if args.model is not None else None
    missing = "no first-token budget estimate: give --model with the model's config.json"
    priced, basis = _recorded_env(directory, fleet_env)
    source = str(config_path(args.model)) if args.model is not None else ""
    estimated = estimate(args, priced, config, missing, estimate_field, basis, source=source)
    if estimated.code is not None:
        return estimated.code
    logs = None if directory.is_dir() else access_logs() / kubernetes_cli.KUBECTL_LOGS
    session = kubernetes_cli.Session(directory, env, logs=logs)
    if directory.is_dir():
        session.check_target()
    live = session.live()
    if directory.is_dir():
        session.check_bound(live)
    managers = kubernetes_cli.spec_managers(live)
    notes: list[str] = []
    conflict: kubernetes_cli.FleetConflict | None = None
    fleet = built.fleet
    if managers:
        notes.append(
            f"{_own(managers)} the fleet's spec, so run follows the fleet without "
            "applying the workstation's inputs"
        )
        fleet = live
    else:
        try:
            session.apply(built.fleet, dry_run=True)
        except kubernetes_cli.FleetConflict as error:
            conflict = error
        except kubernetes_target.ClusterError as error:
            if (refused := _refused("plan", error)) is not None:
                return refused
            raise
    decisions, more = session.plan(fleet, live, until=until(args, kubernetes_target.LAST_STAGE))
    rows = decision_rows(decisions)
    notes = [*estimated.notes, *notes, *more]
    for note in notes:
        print(f"Note: {note}")
    results.set_data(
        {
            "run": str(directory),
            "stages": rows,
            "hosts": {},
            "notes": notes,
            "fleet": kubernetes_cli.summary(live) if live else None,
            "managers": managers,
            "estimate": estimated.data,
        }
    )
    if conflict is not None:
        _conflict("plan", conflict, "error", "apply_conflict")
        return 4
    return 0


def _cluster_run(args: argparse.Namespace, env: dict[str, str]) -> int:
    """Apply the fleet and follow the controller until the fleet is ready or stalled."""
    built = _cluster_fleet(args, env)
    if built is None:
        return 2
    directory = args.run.resolve()
    directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.mkdir(mode=0o700, exist_ok=True)
    check_directory(directory)
    results.add_artifact("run_record", directory / run_record.RECORD)
    session = kubernetes_cli.Session(directory, env)
    session.check_target()
    timeout = args.timeout or kubernetes_cli.FOLLOW_SECONDS
    with kubernetes_cli.locked(directory):
        live = session.live()
        session.check_bound(live)
        managers = kubernetes_cli.spec_managers(live)
        stale = None
        if managers:
            print(
                f"Note: {_own(managers)} the fleet's spec; following the fleet without "
                "applying the workstation's inputs"
            )
        else:
            before = live
            try:
                live = session.apply(built.fleet)
            except kubernetes_cli.FleetConflict as error:
                _conflict("run", error, "error", "apply_conflict")
                return 4
            except kubernetes_target.ClusterError as error:
                if (refused := _refused("run", error)) is not None:
                    return refused
                raise
            unchanged = before is not None and (
                before["metadata"].get("generation") == live["metadata"].get("generation")
            )
            if unchanged:
                stale = session.retry(live)
        assert live is not None
        session.bind(live)
        uid = live["metadata"]["uid"]
        data: dict[str, Any] = {"run": str(directory), "applied": not managers}
        data["managers"] = managers
        try:
            followed = session.follow(uid=uid, stopped=False, timeout_s=timeout, stale_stall=stale)
        except KeyboardInterrupt:
            results.set_data({**data, "fleet": kubernetes_cli.summary(live)})
            results.record_error("interrupted", "stopped following the fleet", stage="follow")
            results.set_status("interrupted")
            print(
                "narwhal: deploy run: stopped following; the controller keeps running the fleet",
                file=sys.stderr,
            )
            return 130
        data["evidence"] = _evidence(session, "run")
    fleet = followed.fleet or live
    data["fleet"] = kubernetes_cli.summary(fleet)
    if (directory / run_record.RECORD).is_file():
        data["run_id"] = run_record.read(directory)["run_id"]
    return _followed(followed, data, directory, timeout)


def _reused(directory: Path) -> dict[str, str]:
    """Run ID whose evidence each stage reused."""
    if not (directory / run_record.RECORD).is_file():
        return {}
    stages = run_record.read(directory)["stages"]
    return {name: entry["reused"]["run_id"] for name, entry in stages.items() if entry["reused"]}


def _followed(
    followed: kubernetes_cli.Followed, data: dict[str, Any], directory: Path, timeout: float
) -> int:
    """Report the outcome of following a fleet and return the exit code."""
    fleet = data["fleet"]
    if followed.outcome == "ready":
        reused = _reused(directory)
        if reused:
            data["reused"] = reused
        for stage, run_id in reused.items():
            print(f"{stage}: reuses run {run_id}'s evidence")
        results.set_data(data)
        print(
            f"The fleet is ready: every stage up to {fleet['stage']} passed, engines "
            f"{fleet['engines']}."
        )
        return 0
    if followed.outcome == "stalled":
        stall = followed.stall or {}
        failed = kubernetes_cli.failure_of(directory)
        status, code, exit_code = kubernetes_cli.stall_result(stall, failed)
        if stall.get("reason") == kubernetes_cli.STAGE_FAILED and failed is not None:
            name, entry = failed
            failure = entry["failure"]
            recovery = deploy_inputs.recovery_url(failure["recovery"])
            data["failed_stage"] = name
            results.record_error(
                code,
                failure["message"],
                stage=name,
                context={**failure["context"], "recovery": recovery, "status": entry["status"]},
            )
            print(
                f"narwhal: deploy run: {name} {entry['status']}: {failure['message']}",
                file=sys.stderr,
            )
            print(f"Recovery: {recovery}", file=sys.stderr)
            print(f"Evidence: {directory / entry['directory']}", file=sys.stderr)
        else:
            message = f"the fleet is stalled: {stall.get('reason')}: {stall.get('message')}"
            data["failed_stage"] = fleet["stage"]
            results.record_error(code, message, stage=fleet["stage"] or "fleet")
            print(f"narwhal: deploy run: {message}", file=sys.stderr)
        results.set_data(data)
        results.set_status(status)
        return exit_code
    if followed.outcome == "gone":
        message = "the fleet was deleted, or made again, while the run followed it"
    else:
        message = (
            f"the fleet was neither ready nor stalled after {timeout:g} s; the controller keeps "
            "running it, and narwhal deploy status reports it"
        )
    results.set_data(data)
    code = "follow_timeout" if followed.outcome == "timeout" else "operation_failed"
    results.record_error(code, message, stage=fleet["stage"] or "fleet")
    results.set_status("error")
    print(f"narwhal: deploy run: {message}", file=sys.stderr)
    return 4


def _bound_session(args: argparse.Namespace, env: dict[str, str]) -> kubernetes_cli.Session:
    """Session on a run directory that follows a fleet."""
    directory = args.run.resolve()
    if not directory.exists():
        raise ValueError(
            f"{directory} does not exist, so it follows no {fleet_resource.KIND}; name the run "
            "directory narwhal deploy run --target kubernetes made"
        )
    session = kubernetes_cli.Session(directory, env)
    check_directory(directory)
    if session.binding() is None:
        raise ValueError(
            f"{directory} follows no {fleet_resource.KIND}; run narwhal deploy run --target "
            "kubernetes first"
        )
    return session


def _condition_rows(
    fleet: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Print one line per stage condition of the fleet and return all rows and the stopped ones."""
    found = kubernetes_cli.conditions(fleet)
    counts = (fleet.get("status") or {}).get("stages") or {}
    rows = []
    stopped = []
    for stage in fleet_resource.STAGES:
        condition = found.get(fleet_resource.stage_condition(stage))
        if condition is None:
            continue
        count = counts.get(stage) or {}
        row = {
            "stage": stage,
            "status": str(condition.get("reason") or "").lower(),
            "passed": count.get("passed", 0),
            "total": count.get("total", 0),
            "message": condition.get("message") or "",
        }
        line = f"{stage}: {row['status']} ({row['passed']}/{row['total']} passed)"
        if condition.get("reason") == "Reused":
            line += f"\n  {row['message']}"
        if row["status"] in (run_record.FAILED, run_record.TIMEOUT):
            row["failure"] = row["message"]
            page = KUBERNETES_GRAPH.stages[stage].page
            row["recovery"] = deploy_inputs.recovery_url(page)
            line += f"\n  {row['failure']}\n  Recovery: {row['recovery']}"
            stopped.append(row)
        print(line)
        rows.append(row)
    return rows, stopped


def _fleet_status(directory: Path, env: dict[str, str]) -> int:
    """Report the status of the live fleet when the run directory does not exist."""
    namespace = env.get(cluster_client.NAMESPACE)
    logs = access_logs() / kubernetes_cli.KUBECTL_LOGS
    live = kubernetes_cli.Session(directory, env, logs=logs).live()
    if live is None:
        raise ValueError(
            f"{directory} does not exist and {namespace} holds no {fleet_resource.KIND}; "
            "apply the fleet first, or name the run directory narwhal deploy run --target "
            "kubernetes made"
        )
    print(
        f"Note: {directory} does not exist, so status reports the fleet's own status and "
        f"copies no evidence; narwhal deploy run --target kubernetes --run {directory} follows "
        "the fleet and copies it"
    )
    _fleet_line(live)
    rows, stopped = _condition_rows(live)
    results.set_data(
        {
            "run": None,
            "run_id": None,
            "locked": False,
            "stages": rows,
            "live": [],
            "fleet": kubernetes_cli.summary(live),
            "evidence": None,
        }
    )
    stall = kubernetes_cli.conditions(live).get(fleet_resource.STALLED) or {}
    stalled = stall.get("status") == "True"
    if stopped and not (stalled and kubernetes_cli.input_stall(stall)):
        stopped_stages(stopped)
        return 1
    if stalled:
        status, code, exit_code = kubernetes_cli.stall_result(stall, None)
        results.record_error(
            code,
            f"the fleet is stalled: {stall.get('reason')}: {stall.get('message')}",
            stage="fleet",
        )
        results.set_status(status)
        return exit_code
    return 0


def _cluster_status(args: argparse.Namespace, env: dict[str, str]) -> int:
    """Report the stages, live checks and stall of the fleet that a run directory follows."""
    if not args.run.resolve().exists():
        return _fleet_status(args.run.resolve(), env)
    session = _bound_session(args, env)
    directory = session.directory
    live = session.live()
    session.check_bound(live)
    assert live is not None
    locked = False
    evidence: dict[str, Any] = {}
    try:
        with kubernetes_cli.locked(directory):
            evidence = _evidence(session, "status")
    except RunLocked as error:
        locked = True
        print(f"{error}; reporting the run record as last copied", file=sys.stderr)
    _fleet_line(live)
    rows: list[dict[str, Any]] = []
    stopped: list[dict[str, Any]] = []
    checks: Any = ()
    run_id = None
    slo = None
    if (directory / run_record.RECORD).is_file():
        record, checks = session.deployment(live).runner().inspect(refresh=False)
        run_id = record["run_id"]
        rows, stopped = stage_rows(record, directory)
        slo = slo_row(record, directory)
    live_checks = live_rows(checks)
    results.set_data(
        {
            "run": str(directory),
            "run_id": run_id,
            "locked": locked,
            "stages": rows,
            "slo": slo,
            "live": live_checks,
            "fleet": kubernetes_cli.summary(live),
            "evidence": evidence,
        }
    )
    stall = kubernetes_cli.conditions(live).get(fleet_resource.STALLED) or {}
    stalled = stall.get("status") == "True"
    if stopped and not (stalled and kubernetes_cli.input_stall(stall)):
        stopped_stages(stopped)
        return 1
    if stalled:
        status, code, exit_code = kubernetes_cli.stall_result(
            stall, kubernetes_cli.failure_of(directory)
        )
        results.record_error(
            code,
            f"the fleet is stalled: {stall.get('reason')}: {stall.get('message')}",
            stage="fleet",
        )
        results.set_status(status)
        return exit_code
    if degraded(checks, unobserved=True):
        results.set_status("degraded")
        return 3
    return 0


def _recorded_processes(session: kubernetes_cli.Session) -> list[dict[str, Any]]:
    """Router, sidecar and engine pods recorded by the run, with whether each still runs."""
    directory = session.directory
    if not (directory / run_record.RECORD).is_file():
        return []
    found = []
    for entry in run_record.read(directory)["stages"].values():
        if entry["stage"] not in ("router-start", "sidecar-start", "engine-start"):
            continue
        if entry["status"] != run_record.PASSED:
            continue
        for process in entry["processes"]:
            pod = session.ws.get(kubernetes_target.POD, process.get("pod", process["name"]))
            recorded = process.get("pod_uid")
            ran = pod is not None and recorded in (None, pod["metadata"].get("uid"))
            found.append(
                {
                    "name": process["name"],
                    "host": process.get("host", "cluster"),
                    "ran": ran,
                    "stopped": False,
                }
            )
    return found


def _cluster_down(args: argparse.Namespace, env: dict[str, str]) -> int:
    """Stop the fleet through the controller, and delete it when asked."""
    session = _bound_session(args, env)
    directory = session.directory
    timeout = args.timeout or kubernetes_cli.STOP_SECONDS
    data: dict[str, Any] = {"run": str(directory), "stopped": False, "deleted": False}
    with kubernetes_cli.locked(directory):
        live = session.live()
        if live is None:
            print(
                f"{env.get(cluster_client.NAMESPACE)} holds no {fleet_resource.KIND}; "
                "nothing to stop"
            )
            results.set_data({**data, "fleet": None, "processes": []})
            return 0
        session.check_bound(live)
        managers = kubernetes_cli.spec_managers(live)
        if managers:
            raise ValueError(
                f"down changed nothing: {_own(managers)} the fleet's spec; set "
                "spec.stopped through them"
            )
        processes = _recorded_processes(session)
        uid = live["metadata"]["uid"]
        try:
            session.stop(live)
        except kubernetes_cli.FleetConflict as error:
            _conflict("down", error, "error", "apply_conflict")
            return 4
        followed = session.follow(uid=uid, stopped=True, timeout_s=timeout)
        data["stopped"] = followed.outcome == "stopped"
        if followed.outcome != "gone":
            data["evidence"] = _evidence(session, "down")
        if args.delete and data["stopped"]:
            data["deleted"] = session.delete(uid)
    for process in processes:
        process["stopped"] = process["ran"] and data["stopped"]
        if not process["ran"]:
            state = "not running"
        elif process["stopped"]:
            state = "stopped"
        else:
            state = "not confirmed stopped"
        if removed := process.get("removed_exited"):
            state += f"; removed {len(removed)} exited container{'s' * (len(removed) > 1)}"
        print(f"{process['name']} on {process['host']}: {state}")
    data["fleet"] = kubernetes_cli.summary(followed.fleet or live)
    data["processes"] = processes
    results.set_data(data)
    if data["deleted"]:
        print(f"Deleted the {fleet_resource.KIND}; the garbage collector removes what it owned.")
    elif data["stopped"]:
        print("The fleet is stopped; its volumes stay. narwhal deploy run starts it again.")
    if not data["stopped"] and not data["deleted"]:
        message = (
            f"the controller did not report the fleet stopped within {timeout:g} s"
            + ("; down did not delete it" if args.delete else "")
            if followed.outcome == "timeout"
            else "the fleet was deleted while down waited for it to stop"
        )
        code = "follow_timeout" if followed.outcome == "timeout" else "operation_failed"
        results.record_error(code, message, stage="down")
        results.set_status("error")
        print(f"narwhal: deploy down: {message}", file=sys.stderr)
        return 4
    return 0


CLUSTER_COMMANDS: dict[str, Any] = {
    "plan": _cluster_plan,
    "run": _cluster_run,
    "status": _cluster_status,
    "down": _cluster_down,
}
