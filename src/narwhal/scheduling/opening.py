"""Opening split: how many engines prefill when a router starts without a state handoff."""

from __future__ import annotations

import logging
import math
from collections import Counter
from collections.abc import Sequence
from statistics import fmean
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from ..profiling.model import Profile
from ..types import Instance, Role
from .prefill import batched_prefill_seconds

if TYPE_CHECKING:
    from .scheduler.placement import GlobalScheduler

log = logging.getLogger("narwhal.scheduler")

REFERENCE_INPUT_TOKENS = 1024
"""Prompt length for pricing the opening split when a profile lacks a measured prefill range."""

REFERENCE_OUTPUT_TOKENS = 256
"""Output length of the reference requests for pricing the opening split."""


def reference_prompts(profiles: Sequence[Profile]) -> tuple[int, ...] | None:
    """Prompt lengths for pricing the opening split, or None for disjoint measured ranges."""
    # Shortest, geometric mean and longest prompt inside every profile's measured range.
    shortest = [p.prefill_min_tokens for p in profiles]
    longest = [p.prefill_max_tokens for p in profiles]
    if None in shortest or None in longest:
        return (REFERENCE_INPUT_TOKENS,)
    low = max(n for n in shortest if n is not None)
    high = min(n for n in longest if n is not None)
    if low > high:
        return None
    return tuple(sorted({low, round(math.sqrt(low * high)), high}))


def _served_rps(profiles: Sequence[Profile], tpot_s: float, prompt: int) -> list[float] | None:
    """Reference requests per second served at each prefill engine count, or None if unpriced."""
    # The role controller prices the prefill and decode of an arrival with the same formulas.
    if not all(
        p.covers_prefill(prompt) and p.covers_output(REFERENCE_OUTPUT_TOKENS) for p in profiles
    ):
        return None
    seconds = fmean(batched_prefill_seconds(p, prompt) for p in profiles)
    context = prompt + REFERENCE_OUTPUT_TOKENS / 2.0
    decode_rps = fmean(p.decode_rps(tpot_s, context, REFERENCE_OUTPUT_TOKENS) for p in profiles)
    if not (seconds > 0 and decode_rps > 0):
        return None
    engines = len(profiles)
    return [
        min(prefill / seconds, (engines - prefill) * decode_rps) for prefill in range(engines + 1)
    ]


def profiled_prefill(
    profiles: Sequence[Profile], tpot_s: float, *, low: int, high: int
) -> int | None:
    """Prefill engine count from low to high with the smallest worst shortfall from each best."""
    engines = len(profiles)
    if not profiles or low > high or high >= engines or low < 1:
        return None
    prompts = reference_prompts(profiles)
    if prompts is None:
        return None
    shares: dict[int, list[float]] = {prefill: [] for prefill in range(low, high + 1)}
    for prompt in prompts:
        served = _served_rps(profiles, tpot_s, prompt)
        if served is None:
            return None
        best = max(served[low : high + 1])
        for prefill in shares:
            shares[prefill].append(served[prefill] / best)
    return max(
        shares,
        key=lambda prefill: (
            min(shares[prefill]),
            fmean(shares[prefill]),
            -abs(2 * prefill - engines),
        ),
    )


def opening_target(scheduler: GlobalScheduler, configured: int) -> tuple[int, str] | None:
    """Opening prefill engine count and its source, or None to keep the fleet file's roles."""
    # The router counts unavailable engines in the split by their current role.
    instances = list(scheduler.monitor.instances.values())
    engines = len(instances)
    if engines < 2 or _donor(scheduler) is None:
        return None
    if any(profile.colocated_group for profile in scheduler.profiles.all_profiles()):
        return None
    profiles = [scheduler.profiles.get(inst.iid) for inst in instances]
    low = max(scheduler.min_prefill, len(scheduler.monitor.pool(Role.PREFILL)))
    high = engines - scheduler.min_decode
    if low > high:
        return None
    if configured:
        return min(max(configured, low), high), "configured"
    priced = [profile for profile in profiles if profile is not None]
    if len(priced) < engines:
        return None
    found = profiled_prefill(priced, scheduler.slo.tpot_s, low=low, high=high)
    return None if found is None else (found, "profiles")


def _host(inst: Instance) -> str:
    return urlsplit(inst.url).hostname or inst.url


def _donor(scheduler: GlobalScheduler) -> Instance | None:
    """Live unpinned decode engine on the URL host with the fewest prefill engines, or None."""
    prefill = Counter(_host(inst) for inst in scheduler.monitor.pool(Role.PREFILL))
    donors = [
        inst for inst in scheduler.live_instances(Role.DECODE) if inst.iid not in scheduler.pinned
    ]
    return min(donors, key=lambda inst: prefill[_host(inst)], default=None)


def open_split(scheduler: GlobalScheduler, prefill: int) -> int:
    """Move live decode engines to prefill until that many engines prefill, and return the count."""
    for _ in scheduler.monitor.instances:
        donor = _donor(scheduler)
        if len(scheduler.monitor.pool(Role.PREFILL)) >= prefill or donor is None:
            break
        if scheduler.roles.flip(Role.PREFILL, "opening", candidate=donor) is None:
            break
    return len(scheduler.monitor.pool(Role.PREFILL))


def open_fleet(scheduler: GlobalScheduler, configured: int) -> None:
    """Move engines to the opening split, from the configured count or the profiles."""
    found = opening_target(scheduler, configured)
    if found is None:
        log.info("opening split: keeping the current roles")
        return
    prefill, source = found
    reached = open_split(scheduler, prefill)
    log.info(
        "opening split: %d prefill engines from the %s, %d reached",
        prefill,
        "fleet file" if source == "configured" else "profiles",
        reached,
    )
