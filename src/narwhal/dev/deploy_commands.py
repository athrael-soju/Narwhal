"""The `narwhal deploy --target local` commands: init, plan, run, status and down."""

from __future__ import annotations

import argparse
import sys
from importlib import metadata
from pathlib import Path
from typing import Any

from .. import command_results as results
from ..deployment import inputs as deploy_inputs
from ..deployment import (
    run_record,
    stages,
)
from ..deployment.command_rows import (
    decision_rows,
    invalid,
    live_rows,
    stage_rows,
    stopped_stages,
)
from ..deployment.ssh import target as stage_run
from . import target as local_target

# Kubernetes stages share the SSH stages' names; `install` exists only on Kubernetes.


def local_command(args: argparse.Namespace) -> int:
    """One stage command, or init, with --target local."""
    directory = (args.run or local_target.DEFAULT_RUN).expanduser().absolute()
    try:
        if args.action == "init":
            return _local_init(args, directory)
        if args.action in ("plan", "run"):
            path = (args.fleet or directory / local_target.FLEET_FILE).expanduser().absolute()
            results.add_artifact("fleet", path)
            fleet = local_target.load(path)
            return (_local_plan if args.action == "plan" else _local_run)(args, fleet, directory)
        if args.action == "status":
            return _local_status(directory)
        return _local_down(args, directory)
    except deploy_inputs.InputError as error:
        invalid(args.action, error.problems)
        return 2
    except metadata.PackageNotFoundError as error:
        results.record_error("runtime_package_missing", str(error), stage="runtime-package")
        results.set_status("invalid_input")
        print(f"narwhal: deploy {args.action}: runtime package missing: {error}", file=sys.stderr)
        return 2


def _local_init(args: argparse.Namespace, directory: Path) -> int:
    refused = [
        f"--{option.replace('_', '-')} does not apply to --target local"
        for option in (
            "out",
            "hosts",
            "known_hosts",
            "jump",
            "gpus_per_engine",
            "engine_key",
            "backend",
            "transport",
            "release",
            "release_manifest",
            "skip_signature_check",
            "model_token_env",
            "router_pair",
            "interface",
        )
        if getattr(args, option)
    ]
    if refused:
        invalid(args.action, refused)
        return 2
    fields: dict[str, Any] = {}
    for option, field in (
        ("engine_count", "engineCount"),
        ("port_base", "portBase"),
        ("accelerator", "accelerator"),
        ("model", "model"),
    ):
        if getattr(args, option) is not None:
            fields[field] = getattr(args, option)
    if "model" in fields:
        fields["model"] = str(Path(fields["model"]).expanduser().absolute())
    template = args.template
    if template is not None and "/" in template:
        # A template file named on the command line is the caller's, not the run directory's.
        template = str(Path(template).expanduser().absolute())
    results.add_artifact("fleet", directory / local_target.FLEET_FILE)
    written = local_target.init(directory, template_name=template, local=fields)
    results.set_data(written)
    verb = "Wrote" if written["status"] == "written" else "Kept"
    print(f"{verb} {written['fleet']}: template {written['template']}")
    for name in written["downloaded"]:
        print(f"  downloaded {name}")
    run = "" if directory == local_target.DEFAULT_RUN.absolute() else f" --run {directory}"
    print(f"Then: narwhal deploy plan --target local{run}")
    return 0


def _local_plan(args: argparse.Namespace, fleet: Any, directory: Path) -> int:
    planned = local_target.plan(fleet, directory)
    notes: list[str] = []
    if planned.result is not None:
        rows = decision_rows(planned.result.decisions)
        notes.extend(planned.result.notes)
    else:
        reason = (
            "no fleet is up, so run starts a new one"
            if planned.instance == "reused"
            else f"run writes the instance from {fleet.path} first"
        )
        rows = []
        for stage in planned.stages:
            rows.append({"stage": stage, "runs": True, "reasons": [reason]})
            print(f"{stage}: runs; {reason}")
    if planned.instance != "reused":
        notes.append(
            "run downloads the files the template pins that the run directory and the Hugging "
            "Face cache lack, then checks the host against the template"
        )
    for note in notes:
        print(f"Note: {note}")
    results.set_data(
        {
            "run": str(directory),
            "fleet": str(fleet.path),
            "instance": planned.instance,
            "stages": rows,
            "hosts": {},
            "notes": notes,
        }
    )
    if planned.problems:
        for problem in planned.problems:
            results.record_error("gate_failed", problem, stage="plan")
            print(f"narwhal: deploy plan: {problem}", file=sys.stderr)
        results.set_status("failed_gate")
        return 1
    return 0


def _local_run(args: argparse.Namespace, fleet: Any, directory: Path) -> int:
    try:
        result = local_target.run(fleet, directory, alongside=args.alongside)
    except KeyboardInterrupt:
        results.set_data({"run": str(directory)})
        results.record_error("interrupted", "interrupted", stage="run")
        results.set_status("interrupted")
        print(
            "narwhal: deploy run: interrupted; run narwhal deploy run --target local to resume, "
            "or narwhal deploy down --target local to stop the fleet",
            file=sys.stderr,
        )
        return 130
    except Exception as error:
        stage = getattr(error, "run_stage", None)
        if not isinstance(stage, str):
            raise
        gate = stage == "verify" and not isinstance(error, stages.StageTimeout)
        status, code = ("failed_gate", "gate_failed") if gate else ("error", "operation_failed")
        context = None
        if isinstance(error, stages.StageTimeout):
            code, context = "stage_timeout", {"helper": error.stage, **error.context}
        results.set_data({"run": str(directory), "failed_stage": stage})
        results.record_error(code, str(error) or type(error).__name__, stage=stage, context=context)
        results.set_status(status)
        print(f"narwhal: deploy run: {stage} failed: {error}", file=sys.stderr)
        print(
            "Recovery: repair the cause and run again; run resumes at that stage",
            file=sys.stderr,
        )
        return 1 if gate else 4
    results.add_artifact(
        "run_record", Path(result["run"]) / local_target.launch.RECORD / run_record.RECORD
    )
    results.set_data({**result, "fleet": str(fleet.path)})
    for name in result["downloaded"]:
        print(f"downloaded {name}")
    print(f"The fleet is ready at {result['router']}; run {result['run']}.")
    return 0


def _local_status(directory: Path) -> int:
    found = local_target.status(directory)
    record = found.pop("record")
    checks = found.pop("checks")
    print(f"{directory}: {found['status']}")
    for problem in found.get("problems", []):
        print(f"  {problem}")
    rows: list[dict[str, Any]] = []
    stopped: list[dict[str, Any]] = []
    if record is not None:
        rows, stopped = stage_rows(
            record, Path(found["run"]) / local_target.launch.RECORD, stage_run
        )
    live = live_rows(checks)
    results.set_data(
        {
            **found,
            "state": found["status"],
            "run": str(directory),
            "generation": found.get("run"),
            "run_id": record["run_id"] if record else None,
            "stages": rows,
            "live": live,
        }
    )
    if stopped and found["status"] != "stopped":
        stopped_stages(stopped)
        return 1
    if found["status"] == "degraded":
        results.set_status("degraded")
        return 3
    return 0


def _local_down(args: argparse.Namespace, directory: Path) -> int:
    try:
        found = local_target.down(directory, delete=args.delete)
    except local_target.NotDeletable as error:
        invalid(args.action, [str(error)])
        results.set_data({"run": str(directory)})
        return 2
    except ValueError as error:
        results.record_error("operation_failed", str(error), stage="down")
        results.set_status("error")
        results.set_data({"run": str(directory)})
        print(f"narwhal: deploy down: {error}", file=sys.stderr)
        return 4
    for name in found["stopped"]:
        print(f"{name}: stopped")
    print(f"{directory}: {found['status']}")
    results.set_data({**found, "run": str(directory)})
    return 0
