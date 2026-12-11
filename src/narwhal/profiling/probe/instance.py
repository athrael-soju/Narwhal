"""Profiling sweep of one engine."""

from __future__ import annotations

import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any

import httpx

from ...engines.dialect import EngineDialect
from ...engines.metrics import EngineMetrics
from ...types import Role
from ..fitting import (
    CACHED_FIT_MIN_CASES,
    cached_fit_possible,
    decode_cross_validation_mape,
    decode_mape,
    fit_decode_plane,
    fit_prefill_queue,
    fit_prefill_samples,
    fit_prefill_slowdown,
)
from ..model import Profile
from .decode import probe_decode, probe_prefill_share
from .engine import cache_block_tokens, kv_capacity, prefix_cache_hits
from .prefill import probe_prefill, probe_prefill_queue
from .prime import prime_engine
from .sweep import Sweep, queue_lengths, warm_cases
from .warm import apply_cached_fit, probe_cached_prefill


def prefill_fields(
    coefficients: tuple[float, float, float, float | None], block_tokens: int | None
) -> dict[str, Any]:
    """Profile fields of a cold prefill fit."""
    a, b, c, split = coefficients
    return {
        "ttft_a": a,
        "ttft_b": b,
        "ttft_c": c,
        "ttft_block_tokens": None if split is None else block_tokens,
        "ttft_split": split,
    }


async def _require_cold(
    client: httpx.AsyncClient,
    iid: str,
    url: str,
    metrics: EngineMetrics,
    before: int | None,
    timeout_s: float | None,
    evidence: dict[str, object] | None,
) -> None:
    """Raise RuntimeError when the engine served prefix-cache hits during cold profiling."""
    after = await prefix_cache_hits(client, url, metrics, timeout_s or 30.0)
    hit_tokens = None if before is None or after is None or after < before else after - before
    if evidence is not None:
        evidence["prefix_cache_hit_tokens"] = hit_tokens
    if hit_tokens:
        raise RuntimeError(
            f"{iid} served {hit_tokens} prompt tokens from its prefix cache during cold "
            "profiling; reserve the engine for profiling and repeat the sweep"
        )


@dataclass(frozen=True)
class KeptPrefill:
    """Cold and cached prefill samples of one measurement, which a decode re-measurement keeps."""

    prefill: list[tuple[float, float]]
    block_tokens: int | None
    cached: list[dict[str, Any]]
    cached_reason: str | None
    queue: list[tuple[float, float, float]] | None = None


def covered_decode_requests(decode: list[tuple[float, float, float]]) -> float:
    """Request count of the decode sample with the most KV tokens."""
    return max(decode, key=lambda row: (row[1], row[0]))[0]


async def queue_samples(
    client: httpx.AsyncClient,
    url: str,
    model: str,
    dialect: EngineDialect,
    sweep: Sweep,
    chars_per_token: float,
    observation_timeout_s: float | None,
    cold: Callable[[], Awaitable[int | None]],
    lengths: tuple[int, ...],
) -> list[tuple[float, float, float]] | None:
    """Bursts of concurrent prompts, or None when they failed or reused cached prefixes.

    `cold` returns the prompt tokens the engine served from its prefix cache since the bursts
    started, or None when the engine does not report them. `lengths` are the prompt lengths
    of the bursts, from `queue_lengths`.
    """
    if not lengths:
        print("    prefill queue left unmeasured: a burst does not fit the KV cache")
        return None
    failure: BaseException | None = None
    try:
        samples = await probe_prefill_queue(
            client,
            url,
            model,
            dialect,
            lengths,
            repeats=sweep.prefill_repeats,
            chars_per_token=chars_per_token,
            observation_timeout_s=observation_timeout_s,
        )
    except* (RuntimeError, httpx.HTTPError) as group:
        failure = group.exceptions[0]
    if failure is not None:
        print(f"    prefill queue left unmeasured: {failure}")
        return None
    hits = await cold()
    if hits:
        print(f"    prefill queue left unmeasured: {hits} prompt tokens came from the prefix cache")
        return None
    return samples


def queue_terms(
    profile: Profile,
    samples: list[tuple[float, float, float]] | None,
    evidence: dict[str, object] | None = None,
    note: dict[str, object] | None = None,
) -> Profile:
    """Profile with the queue terms fitted from bursts of concurrent prompts, None when unfitted.

    `note` adds fields to the `prefill_queue` evidence, such as the burst lengths.
    """
    unfitted = replace(profile, ttft_queue_b=None, ttft_queue_c=None)
    record: dict[str, object]
    fitted: Profile
    if samples is None:
        record = {"samples": [], "reason": "no burst was measured"}
        fitted = unfitted
    else:
        try:
            per_token, per_prompt = fit_prefill_queue(samples, profile.prefill_time, profile.ttft_c)
        except ValueError as exc:
            print(f"    prefill queue left unfitted: {exc}")
            record = {"samples": samples, "reason": str(exc)}
            fitted = unfitted
        else:
            record = {"samples": samples, "queue_b": per_token, "queue_c": per_prompt}
            print(
                f"    prefill queue adds {per_prompt * 1000:.1f} ms and {per_token * 1e6:.2f} us "
                "per token for each queued prompt"
            )
            fitted = replace(profile, ttft_queue_b=per_token, ttft_queue_c=per_prompt)
    if evidence is not None:
        evidence["prefill_queue"] = {**record, **(note or {})}
    return fitted


async def profile_instance(
    client: httpx.AsyncClient,
    iid: str,
    url: str,
    model: str,
    dialect: EngineDialect,
    sweep: Sweep | None = None,
    chars_per_token: float = 3.8,
    *,
    metrics: EngineMetrics,
    evidence: dict[str, object] | None = None,
    max_model_len: int | None = None,
    observation_timeout_s: float | None = None,
    roles: Callable[[Role], Awaitable[None]] | None = None,
    prefill_on_decode: bool = False,
    kept: KeptPrefill | None = None,
) -> tuple[Profile, KeptPrefill]:
    """Profile measured on one engine by its prefill, decode and warm prefill sweeps.

    With kept samples, only the decode sweep and the prefill share run again. The prefill
    samples are returned for a later decode re-measurement.
    """
    seconds: dict[str, float] = {}
    if evidence is not None:
        evidence["seconds"] = seconds
    started = time.monotonic()

    def lap(phase: str) -> None:
        nonlocal started
        now = time.monotonic()
        seconds[phase] = round(seconds.get(phase, 0.0) + now - started, 3)
        started = now

    async def serve_as(role: Role) -> None:
        nonlocal started
        if roles is not None:
            switching = time.monotonic()
            await roles(role)
            spent = time.monotonic() - switching
            seconds["role_switch"] = round(seconds.get("role_switch", 0.0) + spent, 3)
            started += spent

    s = sweep or Sweep()
    print(f"  {iid}")
    if s.warmup_requests and kept is None:
        warm_input = min(s.prefill_lens)
        if max_model_len is not None:
            warm_input = max(1, min(warm_input, max_model_len - s.decode_tokens - 1))
        for role in (Role.PREFILL, Role.DECODE):
            await serve_as(role)
            await prime_engine(
                client,
                url,
                model,
                dialect,
                s.warmup_requests,
                warm_input,
                s.decode_tokens,
                chars_per_token,
                observation_timeout_s,
            )
        print(f"    warm-up: {2 * s.warmup_requests} discarded requests")
        lap("warmup")
    hits_before = await prefix_cache_hits(client, url, metrics, observation_timeout_s or 30.0)
    if kept is None:
        block_tokens = await cache_block_tokens(client, url, metrics, observation_timeout_s or 30.0)
        await serve_as(Role.PREFILL)
        prefill = await probe_prefill(
            client,
            url,
            model,
            dialect,
            s.prefill_lens,
            s.prefill_repeats,
            chars_per_token,
            max_model_len,
            observation_timeout_s,
        )
        if evidence is not None:
            evidence["prefill"] = prefill
        await _require_cold(client, iid, url, metrics, hits_before, observation_timeout_s, evidence)
        burst_hits = await prefix_cache_hits(client, url, metrics, observation_timeout_s or 30.0)

        async def burst_cache_hits() -> int | None:
            after = await prefix_cache_hits(client, url, metrics, observation_timeout_s or 30.0)
            if burst_hits is None or after is None or after < burst_hits:
                return None
            return after - burst_hits

        burst_kv = await kv_capacity(client, url, metrics, observation_timeout_s or 30.0)
        lengths = queue_lengths(s, burst_kv, block_tokens)
        burst_note: dict[str, object] | None = {
            "lengths": list(lengths),
            "kv_capacity_tokens": burst_kv,
        }
        queue = await queue_samples(
            client,
            url,
            model,
            dialect,
            s,
            chars_per_token,
            observation_timeout_s,
            burst_cache_hits,
            lengths,
        )
        hits_before = await prefix_cache_hits(client, url, metrics, observation_timeout_s or 30.0)
        lap("prefill")
    else:
        block_tokens, prefill, queue = kept.block_tokens, kept.prefill, kept.queue
        burst_note = None
        print("    prefill and cached prefill kept from the rejected measurement")
        if evidence is not None:
            evidence.update(prefill=prefill, kept_prefill=True)
    prefill_fit, representatives, prefill_fit_mape = fit_prefill_samples(prefill, block_tokens)
    split = prefill_fit[3]
    print(
        f"    prefill median fit MAPE {prefill_fit_mape:.1%}"
        + (f"; split step {split * 1000:.1f} ms past {block_tokens}" if split is not None else "")
    )
    if evidence is not None:
        evidence.update(
            prefill_fit_points=representatives,
            prefill_fit_mape=prefill_fit_mape,
            prefill_block_tokens=block_tokens,
        )
    decode_intervals: list[dict[str, object]] = []
    decode_skipped: list[dict[str, object]] = []
    await serve_as(Role.DECODE)
    capacity = await kv_capacity(client, url, metrics, observation_timeout_s or 30.0)
    decode = await probe_decode(
        client,
        url,
        model,
        dialect,
        s.decode_concurrency,
        s.decode_tokens,
        chars_per_token,
        s.decode_input_lens,
        evidence=decode_intervals,
        max_model_len=max_model_len,
        repeats=s.decode_repeats,
        observation_timeout_s=observation_timeout_s,
        kv_capacity_tokens=capacity,
        block_tokens=block_tokens,
        skipped=decode_skipped,
    )
    lap("decode")
    decode_tokens_used = [
        used for row in decode_intervals if isinstance(used := row.get("tokens"), int)
    ]
    if evidence is not None:
        evidence.update(decode=decode, decode_intervals=decode_intervals)
        if decode_skipped:
            evidence["decode_skipped"] = decode_skipped
    await _require_cold(client, iid, url, metrics, hits_before, observation_timeout_s, evidence)
    cached: list[dict[str, Any]] = []
    reason: str | None
    cases = warm_cases(s, max_model_len)
    if kept is not None:
        cached, reason = kept.cached, kept.cached_reason
    elif hits_before is None:
        reason = "engine exports no prefix-cache hit counter"
    elif not cached_fit_possible(cases):
        reason = (
            f"the warm sweep has {len(cases)} cases within the engine context; a warm fit needs "
            f"two prefix lengths, two suffix lengths and {CACHED_FIT_MIN_CASES} cases"
        )
    else:
        await serve_as(Role.PREFILL)
        cached, reason = await probe_cached_prefill(
            client,
            url,
            model,
            s,
            dialect,
            metrics=metrics,
            observation_timeout_s=observation_timeout_s,
            max_model_len=max_model_len,
            block_tokens=block_tokens,
        )
        lap("cached_prefill")
    slope, request_slope, intercept = fit_decode_plane(decode)
    coefficients = (slope, request_slope, intercept)
    if capacity is None:
        capacity = await kv_capacity(client, url, metrics, observation_timeout_s or 30.0)
    longest_prefill = math.ceil(max(row[0] for row in prefill))
    profile = Profile(
        iid=iid,
        **prefill_fields(prefill_fit, block_tokens),
        tpot_slope=slope,
        tpot_intercept=intercept,
        kv_capacity_tokens=capacity,
        tpot_request_slope=request_slope,
        decode_min_requests=max(1, math.ceil(min(row[0] for row in decode))),
        decode_max_requests=max(1, math.floor(covered_decode_requests(decode))),
        decode_min_kv_tokens=max(1, math.ceil(min(row[1] for row in decode))),
        decode_max_kv_tokens=max(1, math.floor(max(row[1] for row in decode))),
        decode_fit_mape=decode_mape(decode, coefficients),
        decode_cv_mape=decode_cross_validation_mape(decode),
        prefill_min_tokens=math.floor(min(row[0] for row in prefill)),
        prefill_max_tokens=longest_prefill,
        decode_min_output_tokens=1,
        decode_max_output_tokens=max(decode_tokens_used, default=s.decode_tokens),
    )
    profile = queue_terms(profile, queue, evidence, burst_note)
    lap("fits")
    if prefill_on_decode:
        await serve_as(Role.DECODE)
        share_samples: list[dict[str, object]] = []
        try:
            runs = await probe_prefill_share(
                client,
                url,
                model,
                dialect,
                profile,
                longest_prefill,
                chars_per_token=chars_per_token,
                max_model_len=max_model_len,
                observation_timeout_s=observation_timeout_s,
                evidence=share_samples,
            )
            slowdown, max_share = fit_prefill_slowdown(runs)
        except (ValueError, RuntimeError, httpx.HTTPError) as exc:
            print(f"    prefill share left unfitted: {exc}")
            if evidence is not None:
                evidence["prefill_share"] = {"samples": share_samples, "reason": str(exc)}
        else:
            if evidence is not None:
                evidence["prefill_share"] = {
                    "samples": share_samples,
                    "slowdown": slowdown,
                    "max_share": max_share,
                }
            print(f"    prefill share slowdown {slowdown:.2f} up to share {max_share:.2f}")
            profile = replace(
                profile, decode_prefill_slowdown=slowdown, decode_prefill_max_share=max_share
            )
        lap("prefill_share")
    print("    seconds: " + ", ".join(f"{phase} {value:.1f}" for phase, value in seconds.items()))
    measured = KeptPrefill(prefill, block_tokens, cached, reason, queue)
    try:
        if reason is not None:
            raise ValueError(reason)
        profile, fit = apply_cached_fit(profile, cached)
    except ValueError as exc:
        print(f"    cached prefill kept cold: {exc}")
        if evidence is not None:
            evidence["cached_prefill"] = {"samples": cached, "reason": str(exc)}
        return profile, measured
    if evidence is not None:
        evidence["cached_prefill"] = {"samples": cached, **fit}
    print(
        f"    cached prefill held-out MAPE {fit['cv_mape']:.1%}; "
        f"suffix-on-cold-curve MAPE {fit['suffix_on_cold_curve_mape']:.1%}"
    )
    return profile, measured
