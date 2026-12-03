"""The inspect-host and probe commands of narwhal-engine."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

import httpx

from ... import command_results as results
from .backend import plan_launcher
from .evidence import CheckFailed, evidence_directory
from .inspection import EVIDENCE, LOG, OWNER, inspect, load_inputs
from .plan import load
from .probe import RECORD, probe, responses, summary

DESCRIPTIONS = {
    "inspect-host": "Check this engine host against the launch record in "
    "NARWHAL_ENGINE_LAUNCH_CONFIG and write host-inspection.json. The checks "
    "cover the GPUs, engine user, model files, run directory, fabric interface, "
    "planned ports and device permissions, and the engine image with the "
    "container backend. Run it before prepare.",
    "probe": "Check the live engine of a checked plan over HTTP and write the responses and "
    "probe.json. The checks cover health, version and served model, and for some engine "
    "backends the process start time and one completion. Applies to container and native plans.",
}
OUT_HELP = "directory for the evidence files, created when absent. It must not contain them already"


def add_arguments(public: dict[str, argparse.ArgumentParser]) -> None:
    """Add the options of inspect-host and probe to their parsers."""
    inspection = public["inspect-host"]
    inspection.add_argument("--out", type=Path, required=True, help=OUT_HELP)
    inspection.add_argument(
        "--backend",
        choices=("container", "native"),
        default="container",
        help="launch backend of the engine (default: %(default)s)",
    )
    probing = public["probe"]
    probing.add_argument(
        "--run", type=Path, required=True, help="checked launch directory of the running engine"
    )
    probing.add_argument("--out", type=Path, required=True, help=OUT_HELP)


def run(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """Run inspect-host or probe and return the exit code."""
    os.umask(0o077)
    out = args.out.resolve()
    context = f"narwhal-engine: {args.command}"
    results.set_data({"out": str(out)})
    if args.command == "inspect-host":
        for name in (EVIDENCE, LOG):
            results.add_artifact(name.removesuffix(".json").removesuffix(".log"), out / name)
    try:
        if args.command == "inspect-host":
            _inspect(args, out, parser, context)
        else:
            _probe(args, out, parser, context)
    except CheckFailed as error:
        if results.json_mode():
            results.set_status("failed_gate")
            results.record_error("gate_failed", str(error), stage=args.command)
            print(error, file=sys.stderr)
            return 1
        parser.exit(1, f"{context}: {error}\n")
    except (ValueError, OSError, KeyError, httpx.HTTPError, subprocess.SubprocessError) as error:
        if results.json_mode():
            raise
        if isinstance(error, FileExistsError):
            parser.exit(1, f"{context}: evidence already exists: {error.filename}\n")
        parser.exit(1, f"{context}: {error}\n")
    return 0


def _inspect(
    args: argparse.Namespace, out: Path, parser: argparse.ArgumentParser, context: str
) -> None:
    out = evidence_directory(out, (EVIDENCE, LOG, OWNER))
    try:
        inputs = load_inputs(dict(os.environ), args.backend, out)
    except (KeyError, TypeError, ValueError, OSError) as error:
        if results.json_mode():
            raise
        detail = f"{error.args[0]} is unset" if isinstance(error, KeyError) else error
        parser.exit(2, f"{context}: invalid input: {detail}\n")
    report = inspect(out, inputs)
    results.set_data({"role": report["role"], "passed": True})
    print(f"{report['role']}: host inspection passed; evidence in {out / EVIDENCE}")


def _probe(
    args: argparse.Namespace, out: Path, parser: argparse.ArgumentParser, context: str
) -> None:
    launch = args.run.resolve()
    results.set_data({"runs": [str(launch)]})
    try:
        plan = load(launch)
    except (OSError, ValueError) as error:
        if results.json_mode():
            raise
        parser.exit(2, f"{context}: load run {launch}: {error}\n")
    for name in (*responses(plan_launcher(plan).live_probe), RECORD):
        results.add_artifact(name.rsplit(".", 1)[0], out / name)
    record = probe(launch, plan, out)
    results.set_data({"role": record["role"], "passed": True})
    print(summary(record))
