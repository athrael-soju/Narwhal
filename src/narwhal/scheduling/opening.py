"""Opening split of a fleet: how many engines prefill when the router starts."""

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
"""Prompt length the opening split is priced at when a profile records no measured prefill range."""

REFERENCE_OUTPUT_TOKENS = 256
"""Output length of the reference requests that the profiles price the opening split for."""


def reference_prompts(profiles: Sequence[Profile]) -> tuple[int, ...] | None:
    """Prompt lengths that price the opening split, or None when the profiles share no range."""
    # The shortest, geometric middle and longest prompt that every profile measured.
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
    """Reference requests per second that each prefill engine count serves, from 0 up to all."""
    # Prefill and decode are priced as the demand model prices an arrival and its decode shape.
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
    """Prefill engine count from low to high that falls least short of the best at any prompt."""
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
    """Prefill engine count the fleet opens at and its source, or None to keep its roles."""
    # The split counts every engine by role, so an unavailable engine keeps its place in it.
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
    """Live decode engine on the host with the fewest prefill engines."""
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


def _live(scheduler: GlobalScheduler) -> frozenset[str]:
    return frozenset(inst.iid for role in Role for inst in scheduler.live_instances(role))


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
    # Unavailable engines can leave the split short: resume_opening moves more when they return.
    scheduler.opening_short = prefill if reached < prefill and not scheduler.advisory else 0
    scheduler.opening_live = _live(scheduler)


def resume_opening(scheduler: GlobalScheduler) -> None:
    """Move more engines toward a short opening split after the set of live engines changes."""
    if not scheduler.opening_short or (live := _live(scheduler)) == scheduler.opening_live:
        return
    scheduler.opening_live = live
    reached = open_split(scheduler, scheduler.opening_short)
    log.info("opening split: %d prefill engines, %d reached", scheduler.opening_short, reached)
    if reached >= scheduler.opening_short:
        scheduler.opening_short = 0
