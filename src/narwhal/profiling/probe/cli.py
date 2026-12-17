"""Command line of narwhal-profile."""

from __future__ import annotations

import argparse
import asyncio
import math
from pathlib import Path

import httpx

from ... import command_results as results
from ...cli_support import (
    add_tool_metrics_argument,
    add_version_argument,
    failure,
    tool_metrics_url,
)
from ...config import FleetConfig
from ...observability.tools import ToolActivity, serve_tool_metrics
from ..fitting import cached_fit_possible
from .drain import router_headers
from .fleet import run
from .neighbours import ColocatedWorkload
from .offline import copy_profile, merge_profiles, refit_saved_prefill
from .sweep import (
    CACHED_PREFIX_LENS,
    CACHED_SUFFIX_LENS,
    DECODE_CONCURRENCY,
    DECODE_INPUT_LENS,
    DECODE_REPEATS,
    DECODE_TOKENS,
    PREFILL_LENS,
    PREFILL_REPEATS,
    Sweep,
    warm_cases,
)


def _int_list(text: str) -> tuple[int, ...]:
    return tuple(int(item) for item in text.split(",") if item.strip())


def main(argv: list[str] | None = None) -> int:
    """Run narwhal-profile and return its exit status."""
    return results.invoke("narwhal-profile", argv, _main, operation="profile")


def _main(argv: list[str]) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    live = not args.merge and args.refit_samples is None and args.copy_from is None
    if args.observation_timeout_s is not None and (
        not math.isfinite(args.observation_timeout_s) or args.observation_timeout_s <= 0
    ):
        ap.error("--observation-timeout-s must be finite and positive")
    if args.observation_timeout_s is not None and not live:
        ap.error("--observation-timeout-s applies only to live profiling")
    if (args.router_url is not None or args.no_router) and not live:
        ap.error("--router-url and --no-router apply only to live profiling")
    if args.router_url is not None and not args.router_url.startswith(("http://", "https://")):
        ap.error("--router-url takes an http:// or https:// URL")
    if args.metrics_url is not None and not live:
        ap.error("--metrics-url applies only to live profiling")
    metrics_url = tool_metrics_url(ap, args.metrics_url) if live else None
    try:
        cfg = FleetConfig.load(args.fleet)
    except (OSError, ValueError) as exc:
        if results.json_mode():
            raise
        return failure("narwhal-profile", f"load fleet {args.fleet}", exc, 2)
    if args.out is not None and live:
        if args.overwrite:
            ap.error("--out takes a fresh path; drop --overwrite")
        cfg.profiles_path = args.out
    if results.json_mode():
        _record_request(args, cfg)
    if any(
        path.resolve() == Path(args.fleet).resolve()
        or (path.exists() and path.samefile(args.fleet))
        for path in (cfg.profiles_path, cfg.profiles_path.with_suffix(".samples.json"))
    ):
        ap.error("profile outputs must not replace the fleet config")
    sweep = _sweep(ap, args)
    colocated_workload = _colocated_workload(ap, args)
    try:
        if args.router_url is not None:
            router_headers()
        if args.copy_from is not None:
            if args.merge or args.refit_samples is not None or args.overwrite:
                ap.error("--copy-from cannot combine with --merge, --refit-samples or --overwrite")
            if args.out is None or len(args.only) != 1:
                ap.error("--copy-from requires --out and one --only engine")
            return asyncio.run(copy_profile(cfg, args.copy_from, args.only[0], args.out))
        if args.merge:
            if args.refit_samples is not None or args.out is None or args.only or args.overwrite:
                ap.error("--merge requires --out and cannot combine with refit, only, or overwrite")
            return merge_profiles(args.merge, args.out, {engine.iid for engine in cfg.engines})
        if args.refit_samples is not None:
            if args.out is None or args.only:
                ap.error("--refit-samples requires --out and a complete fleet selection")
            return refit_saved_prefill(
                args.refit_samples, args.out, {engine.iid for engine in cfg.engines}
            )
        activity = ToolActivity("profiling")
        with serve_tool_metrics(activity, metrics_url):
            return asyncio.run(
                run(
                    cfg,
                    set(args.only) or None,
                    sweep,
                    overwrite=args.overwrite,
                    limits_path=args.limits,
                    colocated_workload=colocated_workload,
                    observation_timeout_s=args.observation_timeout_s,
                    activity=activity,
                    router_url=args.router_url,
                    no_router=args.no_router,
                )
            )
    except (OSError, ValueError) as exc:
        if results.json_mode():
            raise
        return failure("narwhal-profile", f"profile fleet {args.fleet}", exc, 2)
    except (RuntimeError, httpx.HTTPError) as exc:
        if results.json_mode():
            raise
        return failure("narwhal-profile", f"profile fleet {args.fleet}", exc, 1)


def build_parser() -> argparse.ArgumentParser:
    """Parser of narwhal-profile."""
    ap = argparse.ArgumentParser(
        description="Measure the prefill and decode curves of running engines and write a "
        "profile for each to the profiles.path of the fleet config. With --refit-samples, refit "
        "the prefill curves from saved samples. With --merge, combine measured profile stores. "
        "With --copy-from, copy a measured profile to an engine of the same generation. Each "
        "mode also writes a .samples.json sidecar beside the profile store.",
    )
    add_version_argument(ap)
    add_tool_metrics_argument(ap)
    results.add_format(ap)
    ap.add_argument("--fleet", required=True, help="fleet config JSON file")
    ap.add_argument(
        "--only",
        action="append",
        default=[],
        help="ID of an engine to profile. Repeat the option to select more engines (default: every "
        "engine of the fleet)",
    )
    ap.add_argument(
        "--refit-samples",
        type=Path,
        help="sample sidecar that covers every engine of the fleet. The command refits the "
        "prefill curves from it, keeps the decode fits and writes the profiles to --out. Cannot "
        "be combined with --only, --merge or --copy-from",
    )
    ap.add_argument(
        "--merge",
        type=Path,
        action="append",
        default=[],
        help="measured profile store that has a sample sidecar. Repeat the option to combine "
        "more stores. A later store takes precedence over an earlier one for the same engine "
        "variant. The command drops the rows of engines outside the fleet and writes the result "
        "to --out. The stores together cover every engine of the fleet. Cannot be combined with "
        "--refit-samples, --copy-from, --only or --overwrite",
    )
    ap.add_argument(
        "--copy-from",
        metavar="IID",
        help="ID of an engine with a measured profile at profiles.path. The command copies that "
        "profile to the one engine that --only selects and writes the copy to --out. The two "
        "engines attest the same generation and report the same KV capacity. Cannot be combined "
        "with --merge, --refit-samples or --overwrite",
    )
    ap.add_argument(
        "--out",
        type=Path,
        help="profile store path to write. The path must not exist. Required with "
        "--refit-samples, --merge and --copy-from. The command writes the sample sidecar to the "
        "same path with the suffix .samples.json (default: profiles.path of the fleet config)",
    )
    ap.add_argument(
        "--limits",
        type=Path,
        help="profiling limits file with the max_num_seqs of every engine of the fleet. A live "
        "sweep drops the decode concurrency points above the limit of an engine and adds that "
        "limit as a point (default: no limit)",
    )
    router = ap.add_mutually_exclusive_group()
    router.add_argument(
        "--router-url",
        help="URL of the router managing the fleet. The sweep queries /narwhal/engines and "
        "/narwhal/lifecycle using the control token from NARWHAL_ROUTER_TOKEN. It fails "
        "unless the responses confirm that each engine being profiled has been drained "
        "or is outside the fleet. If a sweep with --only requires engines to switch "
        "roles, you must specify either --router-url or --no-router",
    )
    router.add_argument(
        "--no-router",
        action="store_true",
        help="declare that no router serves the engines of the fleet. Applies to a sweep with "
        "--only that switches engine roles",
    )
    ap.add_argument(
        "--observation-timeout-s",
        type=float,
        help="HTTP timeout in seconds of the health, tokenization, prefill, decode, metrics and "
        "generation requests of a live sweep (default: the built-in limit of each request)",
    )
    ap.add_argument(
        "--overwrite",
        action="store_true",
        help="replace the profile store and the sample sidecar of a live sweep. With --only, the "
        "new store has the profiles of the selected engines only",
    )
    ap.add_argument(
        "--prefill-lens",
        default=",".join(str(n) for n in PREFILL_LENS),
        help="comma-separated input token counts of the prefill sweep. The sweep needs at least "
        "three distinct counts below the live max_model_len of each engine "
        "(default: %(default)s)",
    )
    ap.add_argument(
        "--decode-concurrency",
        default=",".join(str(n) for n in DECODE_CONCURRENCY),
        help="comma-separated counts of simultaneous decode streams. The sweep needs at least "
        "two distinct counts within the --limits value of each engine, or within the "
        "attested sequence limit of an engine whose launch record narwhal-profile reads, "
        "when that limit is lower "
        "(default: %(default)s)",
    )
    ap.add_argument(
        "--decode-input-lens",
        default=",".join(str(n) for n in DECODE_INPUT_LENS),
        help="comma-separated input token counts of the decode sweep. The sweep needs at least "
        "two distinct counts that leave room for --decode-tokens below the live max_model_len "
        "of each engine (default: %(default)s)",
    )
    ap.add_argument(
        "--cached-prefix-lens",
        default=",".join(str(n) for n in CACHED_PREFIX_LENS),
        help="comma-separated cached prefix token counts of the warm prefill sweep. The sweep "
        "needs at least two distinct counts, and at least five prefix and suffix cases with "
        "--cached-suffix-lens (default: %(default)s)",
    )
    ap.add_argument(
        "--cached-suffix-lens",
        default=",".join(str(n) for n in CACHED_SUFFIX_LENS),
        help="comma-separated uncached suffix token counts of the warm prefill sweep. The sweep "
        "needs at least two distinct counts (default: %(default)s)",
    )
    ap.add_argument(
        "--decode-tokens",
        type=int,
        default=DECODE_TOKENS,
        help="output tokens of each decode stream, at least 3 (default: %(default)s)",
    )
    ap.add_argument(
        "--decode-repeats",
        type=int,
        default=DECODE_REPEATS,
        help="repetitions of each decode input length and concurrency point, at least 1. The "
        "fit uses their median (default: %(default)s)",
    )
    ap.add_argument(
        "--warmup-requests",
        type=int,
        default=0,
        help="discarded requests that each engine serves in each role before its sweep, at "
        "least 0 (default: %(default)s)",
    )
    ap.add_argument(
        "--prefill-repeats",
        type=int,
        default=PREFILL_REPEATS,
        help="repetitions of each prefill length, at least 3. The fit uses their median "
        "(default: %(default)s)",
    )
    ap.add_argument(
        "--colocated",
        action="store_true",
        help="send load to the other engines of the shared_device group of each profiled "
        "engine during the live sweep. Requires the five --neighbour-* options",
    )
    ap.add_argument(
        "--neighbour-prefill-rps",
        type=float,
        help="requests per second to each prefill neighbour. Required with --colocated",
    )
    ap.add_argument(
        "--neighbour-decode-rps",
        type=float,
        help="requests per second to each decode neighbour. Required with --colocated",
    )
    ap.add_argument(
        "--neighbour-prefill-tokens",
        type=int,
        help="input tokens of each request to a prefill neighbour. Required with --colocated",
    )
    ap.add_argument(
        "--neighbour-decode-input-tokens",
        type=int,
        help="input tokens of each request to a decode neighbour. Required with --colocated",
    )
    ap.add_argument(
        "--neighbour-decode-output-tokens",
        type=int,
        help="output tokens of each request to a decode neighbour. Input plus output tokens fit "
        "the live max_model_len of the neighbour. Required with --colocated",
    )
    return ap


def _record_request(args: argparse.Namespace, cfg: FleetConfig) -> None:
    results.protect_environment(cfg.engine_api_key_env)
    results.set_operation(
        "merge"
        if args.merge
        else "refit"
        if args.refit_samples
        else "copy"
        if args.copy_from
        else "profile"
    )
    output_path = args.out or cfg.profiles_path
    results.add_artifact("profiles", output_path)
    results.add_artifact("profile_samples", output_path.with_suffix(".samples.json"))
    results.set_data(
        {
            "engines": [
                engine.iid for engine in cfg.engines if not args.only or engine.iid in args.only
            ]
        }
    )


def _sweep(ap: argparse.ArgumentParser, args: argparse.Namespace) -> Sweep:
    try:
        sweep = Sweep(
            prefill_lens=_int_list(args.prefill_lens),
            decode_concurrency=_int_list(args.decode_concurrency),
            decode_input_lens=_int_list(args.decode_input_lens),
            decode_tokens=args.decode_tokens,
            decode_repeats=args.decode_repeats,
            prefill_repeats=args.prefill_repeats,
            cached_prefix_lens=_int_list(args.cached_prefix_lens),
            cached_suffix_lens=_int_list(args.cached_suffix_lens),
            warmup_requests=args.warmup_requests,
        )
    except ValueError:
        ap.error(
            "--prefill-lens, --decode-input-lens, --decode-concurrency, --cached-prefix-lens "
            "and --cached-suffix-lens take comma-separated integers"
        )
    if not cached_fit_possible(warm_cases(sweep)):
        ap.error(
            "the warm prefill fit needs two distinct prefix lengths, two distinct suffix "
            "lengths and at least five prefix and suffix cases"
        )
    if any(value <= 0 for value in (*sweep.cached_prefix_lens, *sweep.cached_suffix_lens)):
        ap.error("cached prefix and suffix lengths must be positive")
    if len(set(sweep.prefill_lens)) < 3:
        ap.error("the sweep needs at least three distinct prefill lengths")
    if sweep.warmup_requests < 0:
        ap.error("--warmup-requests must be at least 0")
    if len(set(sweep.decode_input_lens)) < 2 or len(set(sweep.decode_concurrency)) < 2:
        ap.error(
            "the decode fit needs two distinct input lengths and two distinct concurrency steps"
        )
    if any(value <= 0 for value in (*sweep.prefill_lens, *sweep.decode_input_lens)):
        ap.error("profile lengths must be positive")
    if any(value < 1 for value in sweep.decode_concurrency):
        ap.error("decode concurrency must be at least 1")
    if sweep.decode_tokens < 3 or sweep.prefill_repeats < 3 or sweep.decode_repeats < 1:
        ap.error(
            "--decode-tokens needs at least 3 (two intervals need three tokens); "
            "--prefill-repeats at least 3 for a repeat median; --decode-repeats at least 1"
        )
    return sweep


def _colocated_workload(
    ap: argparse.ArgumentParser, args: argparse.Namespace
) -> ColocatedWorkload | None:
    neighbour_values = (
        args.neighbour_prefill_rps,
        args.neighbour_decode_rps,
        args.neighbour_prefill_tokens,
        args.neighbour_decode_input_tokens,
        args.neighbour_decode_output_tokens,
    )
    if args.colocated:
        if any(
            value is None or not math.isfinite(value) or value <= 0 for value in neighbour_values
        ):
            ap.error("--colocated requires positive neighbour rates and token lengths")
        if any(type(value) is not int for value in neighbour_values[2:]):
            ap.error("neighbour token lengths must be integers")
        colocated_workload = ColocatedWorkload(*neighbour_values)
    else:
        if any(value is not None for value in neighbour_values):
            ap.error("neighbour load options require --colocated")
        colocated_workload = None
    return colocated_workload


if __name__ == "__main__":
    raise SystemExit(main())
