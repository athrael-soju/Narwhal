"""Command line of the router benchmark with its run, compare, scale and client commands."""

from __future__ import annotations

import argparse
import asyncio
import math
import os
import re
import resource
import subprocess
import sys
from dataclasses import fields
from itertools import pairwise
from pathlib import Path

import httpx

from .processes import ROOT

DESCRIPTION = "Measure router relay throughput per router CPU-second against simulated engines."

sys.path.insert(0, str(ROOT / "src"))
from narwhal.config import FleetConfig

from .client import run_client
from .comparison import compare
from .cpus import allocate, parse_cpu_list, thread_siblings
from .run import Run
from .scale import ScaleRun, allocate_scale

FLEET_DEFAULTS = {item.name: item.default for item in fields(FleetConfig)}
LABEL = re.compile(r"[A-Za-z0-9._-]+")


def rate_list(text: str) -> list[float]:
    """Rates of a comma-separated list."""
    return [float(value) for value in text.split(",")]


def parser_for() -> argparse.ArgumentParser:
    """Argument parser of the router benchmark."""
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--out", required=True, type=Path, help="output directory. Must not exist")
    shared.add_argument(
        "--python",
        default=sys.executable,
        help="Python interpreter of every child process (default: the interpreter of this command)",
    )
    shared.add_argument(
        "--cpus",
        required=True,
        type=parse_cpu_list,
        help="CPU list such as 0-3,8. The first CPU runs the router",
    )
    shared.add_argument(
        "--engines",
        type=int,
        default=8,
        help="number of simulated engines (default: %(default)s)",
    )
    shared.add_argument(
        "--prefill-engines",
        type=int,
        default=2,
        help="number of engines that start in the prefill role (default: %(default)s)",
    )
    shared.add_argument(
        "--input-tokens",
        type=int,
        default=512,
        help="input tokens of each request (default: %(default)s)",
    )
    shared.add_argument(
        "--output-tokens",
        type=int,
        default=256,
        help="output tokens of each request (default: %(default)s)",
    )
    shared.add_argument(
        "--frames-per-write",
        type=int,
        default=1,
        help="number of token frames in each write of an engine to a stream (default: %(default)s)",
    )
    shared.add_argument(
        "--token-interval",
        type=float,
        default=0.02,
        help="seconds between the output tokens of a stream (default: %(default)s)",
    )
    shared.add_argument(
        "--prefill-seconds",
        type=float,
        default=0.005,
        help="seconds that each prefill takes on an engine (default: %(default)s)",
    )
    shared.add_argument(
        "--rates",
        required=True,
        type=rate_list,
        help="comma-separated offered rates in requests per second, in ascending order",
    )
    shared.add_argument(
        "--duration",
        type=float,
        default=60.0,
        help="seconds of load at each rate (default: %(default)s)",
    )
    shared.add_argument(
        "--warmup",
        type=float,
        default=10.0,
        help="seconds of load at the first rate before the sweep. Applies to run and"
        " compare (default: %(default)s)",
    )
    shared.add_argument(
        "--clients",
        type=int,
        default=8,
        help="number of load client processes (default: %(default)s)",
    )
    shared.add_argument(
        "--ttft-slo",
        type=float,
        default=2.0,
        help="TTFT target of the fleet in seconds (default: %(default)s)",
    )
    shared.add_argument(
        "--tpot-slo",
        type=float,
        default=0.1,
        help="TPOT target of the fleet in seconds (default: %(default)s)",
    )
    shared.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="request timeout of the clients in seconds (default: %(default)s)",
    )
    shared.add_argument(
        "--drain-timeout",
        type=float,
        default=300.0,
        help="seconds to wait for the router to drain after each rate (default: %(default)s)",
    )
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    commands = parser.add_subparsers(dest="command", required=True)
    described = "Sweep the offered rates against one router source and write the report."
    run = commands.add_parser("run", parents=[shared], help=described, description=described)
    run.add_argument(
        "--router-src",
        required=True,
        type=Path,
        help="source directory that the router imports narwhal from",
    )
    run.add_argument(
        "--label",
        default="router",
        help="label of the run in the manifest and the report (default: %(default)s)",
    )
    described = "Run the base and branch router sources alternately and write the comparison."
    compare = commands.add_parser(
        "compare", parents=[shared], help=described, description=described
    )
    compare.add_argument(
        "--base-src",
        required=True,
        type=Path,
        help="source directory of the base router",
    )
    compare.add_argument(
        "--branch-src",
        required=True,
        type=Path,
        help="source directory of the branch router",
    )
    compare.add_argument(
        "--base-label",
        default="base",
        help="label of the base runs (default: %(default)s)",
    )
    compare.add_argument(
        "--branch-label",
        default="branch",
        help="label of the branch runs (default: %(default)s)",
    )
    compare.add_argument(
        "--runs",
        type=int,
        default=3,
        help="number of rounds. Each round runs both sources (default: %(default)s)",
    )
    compare.add_argument(
        "--min-ratio",
        type=float,
        help="lowest accepted branch to base ratio. The command exits 3 when the ratio is lower "
        "or missing, or when a run failed requests, ejected an engine or did not drain "
        "(default: no check)",
    )
    described = (
        "Sweep the offered rates against several routers without a lease that share the same "
        "engines, and write the report."
    )
    scale = commands.add_parser("scale", parents=[shared], help=described, description=described)
    scale.add_argument(
        "--router-src",
        required=True,
        type=Path,
        help="source directory that the routers import narwhal from",
    )
    scale.add_argument(
        "--routers",
        type=int,
        required=True,
        help="number of routers",
    )
    scale.add_argument(
        "--label",
        default="scale",
        help="label of the run in the manifest and the report (default: %(default)s)",
    )
    described = "Run one load client process."
    offer = commands.add_parser("client", help=described, description=described)
    offer.add_argument(
        "--base",
        required=True,
        help="URL of the router",
    )
    offer.add_argument(
        "--input-tokens",
        type=int,
        required=True,
        help="input tokens of each request",
    )
    offer.add_argument(
        "--output-tokens",
        type=int,
        required=True,
        help="output tokens of each request",
    )
    offer.add_argument(
        "--rate",
        type=float,
        required=True,
        help="offered rate of all clients together, in requests per second",
    )
    offer.add_argument(
        "--requests",
        type=int,
        required=True,
        help="number of requests of all clients together",
    )
    offer.add_argument(
        "--clients",
        type=int,
        required=True,
        help="number of client processes",
    )
    offer.add_argument(
        "--index",
        type=int,
        required=True,
        help="index of this client among the clients, from 0",
    )
    offer.add_argument(
        "--timeout",
        type=float,
        required=True,
        help="request timeout in seconds",
    )
    offer.add_argument(
        "--out",
        type=Path,
        required=True,
        help="JSONL file that receives one row for each request",
    )
    return parser


def check(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Reject options that are out of range or inconsistent with each other."""
    rates = args.rates
    if any(not math.isfinite(rate) or rate <= 0 for rate in rates) or any(
        later <= earlier for earlier, later in pairwise(rates)
    ):
        parser.error("--rates must be ascending, positive and finite")
    for name in (
        "token_interval",
        "duration",
        *(() if args.command == "scale" else ("warmup",)),
        "ttft_slo",
        "tpot_slo",
        "timeout",
        "drain_timeout",
    ):
        value = getattr(args, name)
        if not math.isfinite(value) or value <= 0:
            parser.error(f"--{name.replace('_', '-')} must be positive and finite")
    if not math.isfinite(args.prefill_seconds) or args.prefill_seconds < 0:
        parser.error("--prefill-seconds must be nonnegative and finite")
    for name in ("input_tokens", "output_tokens", "frames_per_write", "clients"):
        if getattr(args, name) < 1:
            parser.error(f"--{name.replace('_', '-')} must be at least 1")
    if not 1 <= args.prefill_engines < args.engines:
        parser.error("--prefill-engines must be at least 1 and below --engines")
    correction = FLEET_DEFAULTS["reactive_decode_correction_max"]
    if args.tpot_slo <= correction * args.token_interval:
        parser.error(f"--tpot-slo must exceed {correction:g} x --token-interval")
    first_token = FLEET_DEFAULTS["first_token_timeout_s"]
    if args.frames_per_write * args.token_interval >= first_token:
        parser.error(
            f"--frames-per-write x --token-interval must stay below the {first_token:g} s "
            "first-token timeout"
        )
    if args.duration <= args.output_tokens * args.token_interval:
        parser.error("--duration must exceed --output-tokens x --token-interval")
    if round(rates[0] * args.duration) < 1:
        parser.error("--rates and --duration must offer at least one request per rate")
    if args.out.exists():
        parser.error("--out must name a new directory")
    labels = [args.base_label, args.branch_label] if args.command == "compare" else [args.label]
    if any(LABEL.fullmatch(label) is None for label in labels) or len(set(labels)) != len(labels):
        parser.error("labels must be distinct and use letters, digits, '.', '_' or '-'")
    if args.command == "compare" and args.runs < 1:
        parser.error("--runs must be at least 1")
    if (
        args.command == "compare"
        and args.min_ratio is not None
        and not (math.isfinite(args.min_ratio) and args.min_ratio > 0)
    ):
        parser.error("--min-ratio must be positive and finite")
    if args.command == "scale" and args.routers < 1:
        parser.error("--routers must be at least 1")


def main(argv: list[str] | None = None) -> int:
    """Run the selected benchmark command with the driver pinned to its CPU."""
    parser = parser_for()
    args = parser.parse_args(argv)
    if args.command == "client":
        return run_client(args)
    check(parser, args)
    args.out = args.out.resolve()
    try:
        if args.command == "scale":
            siblings = {cpu: thread_siblings(cpu) for cpu in args.cpus[: args.routers]}
            scaled = allocate_scale(args.cpus, siblings, args.routers, args.clients, args.engines)
        else:
            allocation = allocate(
                args.cpus, thread_siblings(args.cpus[0]), args.clients, args.engines
            )
    except (OSError, ValueError) as error:
        parser.error(str(error))
    try:
        if args.command == "scale":
            os.sched_setaffinity(0, {scaled.driver})
            _, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
            resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
            return asyncio.run(ScaleRun(args, args.out, scaled).execute())
        os.sched_setaffinity(0, {allocation.driver})
        _, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
        if args.command == "compare":
            return compare(args, allocation)
        return asyncio.run(Run(args, args.router_src, args.label, args.out, allocation).execute())
    except KeyboardInterrupt:
        print(f"Router benchmark interrupted; retain {args.out}.", file=sys.stderr)
        return 130
    except (
        OSError,
        ValueError,
        KeyError,
        RuntimeError,
        subprocess.SubprocessError,
        httpx.HTTPError,
    ) as error:
        detail = str(error) or type(error).__name__
        print(f"Router benchmark blocked: {detail}. Retain {args.out}.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
