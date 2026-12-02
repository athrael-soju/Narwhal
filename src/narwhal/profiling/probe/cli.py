"""The narwhal-profile command."""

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
    """Parse comma-separated integers, skipping blank items."""
    return tuple(int(item) for item in text.split(",") if item.strip())


def main(argv: list[str] | None = None) -> int:
    return results.invoke("narwhal-profile", argv, _main, operation="profile")


def _main(argv: list[str]) -> int:
    ap = _parser()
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


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Measure live prefill/decode curves into fleet profiles.path, refit saved "
        "TTFT samples, or merge measured role mixes. Refits and merges use --out and write "
        "a .samples.json sidecar. The sweep and neighbour options apply to live measurement.",
    )
    add_version_argument(ap)
    add_tool_metrics_argument(ap)
    results.add_format(ap)
    ap.add_argument("--fleet", required=True, help="fleet config JSON")
    ap.add_argument(
        "--only",
        action="append",
        default=[],
        help="live-sweep instance ID; repeatable (default: all configured engines)",
    )
    ap.add_argument(
        "--refit-samples",
        type=Path,
        help="refit TTFT from a generation-bound sample sidecar that covers the complete fleet, "
        "and keep the decode fits. Requires --out. Cannot be combined with --only or --merge",
    )
    ap.add_argument(
        "--merge",
        type=Path,
        action="append",
        default=[],
        help="measured profile store with a matching sidecar. Repeat the option for more "
        "stores. A later store replaces earlier profiles for the same engine variant. Rows for "
        "engines outside the fleet are dropped. Requires --out and full fleet coverage. Cannot "
        "be combined with --refit-samples, --only, or --overwrite",
    )
    ap.add_argument(
        "--copy-from",
        metavar="IID",
        help="copy this member's measured profile at profiles.path to the one engine --only "
        "selects. The command first checks that the engine attests the same generation and "
        "reports the same KV capacity. Requires --out. Cannot be combined with --merge or "
        "--refit-samples",
    )
    ap.add_argument(
        "--out",
        type=Path,
        help="fresh profile path. Required for --refit-samples and --merge. Optional for a "
        "live sweep, where it replaces profiles.path. The command also writes PATH with the "
        "suffix replaced by .samples.json",
    )
    ap.add_argument(
        "--limits",
        type=Path,
        help="generated max_num_seqs limits for live decode cohorts "
        "(default: use the requested concurrency points)",
    )
    router = ap.add_mutually_exclusive_group()
    router.add_argument(
        "--router-url",
        help="active router whose /narwhal/engines and /narwhal/lifecycle must show every engine "
        "that a role-switching sweep uses as drained or outside the fleet. A role-switching "
        "sweep with --only requires this option or --no-router",
    )
    router.add_argument(
        "--no-router",
        action="store_true",
        help="state that no router serves the fleet's engines, for a role-switching sweep "
        "with --only",
    )
    ap.add_argument(
        "--observation-timeout-s",
        type=float,
        help="positive diagnostic HTTP timeout for live health, tokenization, prefill, "
        "decode, metrics and generation probes (default: each probe's built-in limit)",
    )
    ap.add_argument(
        "--overwrite",
        action="store_true",
        help="replace live-sweep profiles and the sample sidecar. With --only, the command "
        "keeps the profiles of the engines you select (default: require fresh outputs). Refits "
        "always require fresh outputs",
    )
    ap.add_argument(
        "--prefill-lens",
        default=",".join(str(n) for n in PREFILL_LENS),
        help="comma-separated positive input token lengths; at least three usable distinct "
        "points within live max_model_len (default: %(default)s)",
    )
    ap.add_argument(
        "--decode-concurrency",
        default=",".join(str(n) for n in DECODE_CONCURRENCY),
        help="comma-separated positive simultaneous stream counts; at least two usable "
        "distinct points after --limits (default: %(default)s)",
    )
    ap.add_argument(
        "--decode-input-lens",
        default=",".join(str(n) for n in DECODE_INPUT_LENS),
        help="comma-separated positive input token lengths; at least two usable distinct "
        "points with room for --decode-tokens (default: %(default)s)",
    )
    ap.add_argument(
        "--cached-prefix-lens",
        default=",".join(str(n) for n in CACHED_PREFIX_LENS),
        help="comma-separated cached prefix lengths for the warm prefill sweep, which runs "
        "when the engine reuses a cached prefix. Use at least two, and at least five cases "
        "with --cached-suffix-lens (default: %(default)s)",
    )
    ap.add_argument(
        "--cached-suffix-lens",
        default=",".join(str(n) for n in CACHED_SUFFIX_LENS),
        help="comma-separated uncached suffix lengths for the warm prefill sweep. "
        "Use at least two (default: %(default)s)",
    )
    ap.add_argument(
        "--decode-tokens",
        type=int,
        default=DECODE_TOKENS,
        help="output tokens per decode stream, at least 3 (default: %(default)s)",
    )
    ap.add_argument(
        "--decode-repeats",
        type=int,
        default=DECODE_REPEATS,
        help="repetitions per decode input/concurrency point, whose median the fit takes, at "
        "least 1 (default: %(default)s)",
    )
    ap.add_argument(
        "--warmup-requests",
        type=int,
        default=0,
        help="discarded requests each engine serves before each of its two sweep phases, "
        "at least 0 "
        "(default: %(default)s)",
    )
    ap.add_argument(
        "--prefill-repeats",
        type=int,
        default=PREFILL_REPEATS,
        help="repetitions per prefill length, at least 3. The fit takes the median "
        "(default: %(default)s)",
    )
    ap.add_argument(
        "--colocated",
        action="store_true",
        help="load peers in each target's shared_device group during the live sweep; "
        "requires all five --neighbour-* options (default: target-only traffic)",
    )
    ap.add_argument(
        "--neighbour-prefill-rps",
        type=float,
        help="finite positive requests/second per prefill neighbour. Required with --colocated",
    )
    ap.add_argument(
        "--neighbour-decode-rps",
        type=float,
        help="finite positive requests/second per decode neighbour. Required with --colocated",
    )
    ap.add_argument(
        "--neighbour-prefill-tokens",
        type=int,
        help="positive input tokens per prefill neighbour request (one output token). "
        "Required with --colocated",
    )
    ap.add_argument(
        "--neighbour-decode-input-tokens",
        type=int,
        help="positive input tokens per decode neighbour request. Required with --colocated",
    )
    ap.add_argument(
        "--neighbour-decode-output-tokens",
        type=int,
        help="positive output tokens per decode neighbour request. Input plus output must "
        "fit its live max_model_len. Required with --colocated",
    )
    return ap


def _record_request(args: argparse.Namespace, cfg: FleetConfig) -> None:
    """Record the operation, outputs and engines of a JSON-mode run."""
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
    """Return the live sweep the options describe, or exit with the first bad option."""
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
    """Return the neighbour load of a --colocated sweep, or None without --colocated."""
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
