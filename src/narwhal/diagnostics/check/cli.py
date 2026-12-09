"""Command line of narwhal-check for preflight, calibration, KV evidence and output checks."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from importlib import resources
from pathlib import Path

import httpx

from ... import command_results as results
from ...cli_support import add_tool_metrics_argument, add_version_argument, tool_metrics_url
from ...config import FleetConfig
from ...contracts import manifest
from ...observability.tools import ToolActivity, serve_tool_metrics
from ...profiling.calibration import MIN_SAMPLES_PER_GROUP
from ...profiling.probe.calibrate import calibrate
from ...profiling.probe.drain import router_headers
from .evidence import verify_directed_kv_evidence
from .output import REQUESTS, OutputCheck
from .preflight import run


def main(argv: list[str] | None = None) -> int:
    """Run narwhal-check and return its exit status."""
    return results.invoke("narwhal-check", argv, _main, operation="check")


def build_parser() -> argparse.ArgumentParser:
    """Parser of narwhal-check."""
    ap = argparse.ArgumentParser(
        description="Run the preflight gates on the running engines of a fleet and on their "
        "measured profiles. The consume gate probes a KV handoff across every directed engine "
        "pair. With --evidence-out, write those pair results as directed KV evidence. With "
        "--verify-evidence, check saved evidence against the current fleet, profiles and engine "
        "processes. With --calibrate-first-token, measure the first-token time of every "
        "directed pair. With --check-output, check responses from requests split between two "
        "engines.",
    )
    add_version_argument(ap)
    results.add_format(ap)
    ap.add_argument(
        "--fleet",
        help="fleet config JSON file. Required unless --print-example-config or "
        "--print-contract-versions is given",
    )
    ap.add_argument(
        "--ring",
        action="store_true",
        help="probe a ring of directed pairs that covers every engine as producer and as consumer. "
        "Without it, the check probes every directed pair",
    )
    ap.add_argument(
        "--calibrate-first-token",
        action="store_true",
        help="measure the first-token time of every directed engine pair and write it to "
        "--calibration-out",
    )
    ap.add_argument(
        "--input-tokens",
        help="comma-separated input token counts of the calibration probes. Each count plus two "
        "output tokens must fit within the live context limit of every measured engine",
    )
    ap.add_argument(
        "--samples",
        type=int,
        default=MIN_SAMPLES_PER_GROUP,
        help="KV handoffs measured per pair and input token count. A complete calibration "
        f"requires at least {MIN_SAMPLES_PER_GROUP} "
        "(default: %(default)s)",
    )
    ap.add_argument(
        "--observation-timeout-s",
        type=float,
        help="first-token time limit of a calibration probe in seconds, above "
        "engine.first_token_timeout_s and at most serving.request_timeout_s",
    )
    ap.add_argument(
        "--calibration-out",
        type=Path,
        help="JSON path of the first-token calibration file to write. The path must not exist",
    )
    ap.add_argument(
        "--calibration-base",
        type=Path,
        help="calibration file from an earlier run; narwhal-check reuses complete groups for "
        "unchanged engines and measures the rest",
    )
    ap.add_argument(
        "--pairs-with",
        metavar="IID",
        help="engine ID. The calibration measures only the groups that include this engine and "
        "lists the other groups as unmeasured. Pass the file to a later run as --calibration-base",
    )
    ap.add_argument(
        "--router-url",
        help="URL of the primary router. Calibration fails unless the router reports every "
        "measured engine as drained or outside the fleet. With --check-output, narwhal-check "
        "sends prompts to this router using the control token in NARWHAL_ROUTER_TOKEN",
    )
    ap.add_argument(
        "--check-output",
        action="store_true",
        help=f"send {REQUESTS} prompts with random codes to one engine, then send {REQUESTS} "
        "prompts through the router to pairs of engines. The check fails if a response does not "
        "contain its code. Requires --router-url, --journal and a first-token calibration",
    )
    ap.add_argument(
        "--journal",
        type=Path,
        help="request journal from the router at --router-url. With --check-output, narwhal-check "
        "reads it to identify which engines served each request",
    )
    ap.add_argument(
        "--repeats",
        type=int,
        default=1,
        help="KV transfer probes per pair. A value below 1 counts as 1. With "
        "--calibrate-first-token, any value other than 1 is an error (default: %(default)s)",
    )
    ap.add_argument(
        "--no-kv",
        action="store_true",
        help="skip the hca, produce and consume gates",
    )
    ap.add_argument(
        "--evidence-out",
        type=Path,
        help="JSON path of the directed KV evidence file to write from a full-mesh preflight. "
        "The path must not exist. Requires engine_contract in the fleet config (default: no "
        "evidence file)",
    )
    ap.add_argument(
        "--verify-evidence",
        type=Path,
        help="directed KV evidence file to check against the current fleet, profiles and engine "
        "processes. Requires engine_contract in the fleet config. --ring, --no-kv and --repeats "
        "have no effect with it",
    )
    add_tool_metrics_argument(ap)
    ap.add_argument(
        "--print-example-config",
        action="store_true",
        help="print the annotated example fleet config and exit. Takes precedence over "
        "--print-contract-versions",
    )
    ap.add_argument(
        "--print-contract-versions",
        action="store_true",
        help="print the versions of every contract that this build writes and reads, as JSON, "
        "and exit",
    )
    return ap


def _main(argv: list[str]) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    if args.print_example_config:
        results.set_operation("print-example-config")
        example = resources.files("narwhal").joinpath("fleet.example.json").read_text()
        results.set_data(json.loads(example))
        print(example, end="")
        return 0
    if args.print_contract_versions:
        results.set_operation("print-contract-versions")
        results.set_data(manifest())
        print(json.dumps(manifest(), indent=2))
        return 0

    if args.fleet is None:
        ap.error("give --fleet")
    if args.calibrate_first_token:
        if args.input_tokens is None or args.observation_timeout_s is None:
            ap.error("calibration requires --input-tokens and --observation-timeout-s")
        if args.calibration_out is None:
            ap.error("calibration requires --calibration-out")
        if args.evidence_out is not None or args.verify_evidence is not None:
            ap.error("calibration is exclusive with directed KV evidence modes")
        if args.ring or args.no_kv or args.repeats != 1:
            ap.error("calibration always probes the full directed mesh with --samples")
    elif args.check_output and (args.router_url is None or args.journal is None):
        ap.error("--check-output requires --router-url and --journal")
    elif (
        args.input_tokens is not None
        or args.calibration_out is not None
        or args.calibration_base is not None
        or args.pairs_with is not None
        or (args.router_url is not None and not args.check_output)
        or args.observation_timeout_s is not None
        or args.samples != MIN_SAMPLES_PER_GROUP
    ):
        ap.error("calibration options require --calibrate-first-token")
    if args.router_url is not None and not args.router_url.startswith(("http://", "https://")):
        ap.error("--router-url takes an http:// or https:// URL")
    if args.journal is not None and not args.check_output:
        ap.error("--journal requires --check-output")
    if args.check_output and (
        args.calibrate_first_token
        or args.evidence_out is not None
        or args.verify_evidence is not None
        or args.metrics_url is not None
        or args.ring
        or args.no_kv
        or args.repeats != 1
    ):
        ap.error(
            "--check-output can only be used with --fleet, --router-url, --journal, and --format"
        )
    if args.evidence_out is not None and (args.ring or args.no_kv):
        ap.error("--evidence-out requires the full KV mesh")
    if args.evidence_out is not None and args.verify_evidence is not None:
        ap.error("choose --evidence-out or --verify-evidence")
    if args.metrics_url is not None and args.verify_evidence is not None:
        ap.error("--metrics-url applies only to preflight and calibration")
    if args.evidence_out is not None:
        results.add_artifact("directed_kv_evidence", args.evidence_out)
    metrics_url = (
        tool_metrics_url(ap, args.metrics_url)
        if args.verify_evidence is None and not args.check_output
        else None
    )
    from ...cli_support import failure

    try:
        cfg = FleetConfig.load(args.fleet)
    except (OSError, ValueError) as exc:
        if results.json_mode():
            raise
        return failure("narwhal-check", f"load fleet {args.fleet}", exc, 2)
    if results.json_mode():
        results.protect_environment(cfg.engine_api_key_env)
    try:
        if args.check_output:
            results.set_operation("check-output")
            return asyncio.run(OutputCheck(cfg, args.router_url, args.journal).run())
        if args.calibrate_first_token:
            calibration_out = args.calibration_out
            input_tokens = args.input_tokens
            observation_timeout_s = args.observation_timeout_s
            if calibration_out is None or input_tokens is None or observation_timeout_s is None:
                raise ValueError("calibration options are incomplete")
            results.set_operation("calibrate-first-token")
            if args.router_url is not None:
                router_headers()
            results.add_artifact("first_token_calibration", calibration_out)
            lengths = tuple(int(part) for part in input_tokens.split(","))
            activity = ToolActivity("calibration")
            with serve_tool_metrics(activity, metrics_url):
                return asyncio.run(
                    calibrate(
                        cfg,
                        input_tokens=lengths,
                        samples_per_group=args.samples,
                        observation_timeout_s=observation_timeout_s,
                        out=calibration_out,
                        base=args.calibration_base,
                        activity=activity,
                        router_url=args.router_url,
                        pairs_with=args.pairs_with,
                    )
                )
        if args.verify_evidence is not None:
            results.set_operation("verify-evidence")
            results.add_artifact("directed_kv_evidence", args.verify_evidence)
            problems = asyncio.run(
                verify_directed_kv_evidence(cfg, Path(args.fleet), args.verify_evidence)
            )
            results.set_data({"failed": problems})
            for problem in problems:
                results.record_error("evidence_gate_failed", problem, stage="verify-evidence")
                print(f"  FAIL  {problem}")
            if problems:
                return 1
            print("directed KV evidence matches the current fleet, profiles, and processes")
            return 0
        activity = ToolActivity("preflight")
        with serve_tool_metrics(activity, metrics_url):
            return asyncio.run(
                run(
                    cfg,
                    not args.ring,
                    args.no_kv,
                    args.repeats,
                    evidence_out=args.evidence_out,
                    fleet_path=Path(args.fleet),
                    activity=activity,
                )
            )
    except ValueError as exc:
        if results.json_mode():
            raise
        return failure("narwhal-check", f"check fleet {args.fleet}", exc, 2)
    except (OSError, RuntimeError, httpx.HTTPError) as exc:
        if results.json_mode():
            raise
        return failure("narwhal-check", f"check fleet {args.fleet}", exc, 1)


if __name__ == "__main__":
    sys.exit(main())
