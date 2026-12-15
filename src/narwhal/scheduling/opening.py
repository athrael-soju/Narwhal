"""Opening split of a fleet: how many engines prefill when the router starts."""

from __future__ import annotations

import logging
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
"""Prompt length of the reference request that the profiles price the opening split for."""

REFERENCE_OUTPUT_TOKENS = 256
"""Output length of the reference request that the profiles price the opening split for."""


def profiled_prefill(
    profiles: Sequence[Profile], tpot_s: float, *, low: int, high: int
) -> int | None:
    """Prefill engine count from low to high that serves the most reference requests per second."""
    # Prefill and decode are priced as the demand model prices an arrival and its decode shape.
    engines = len(profiles)
    if not profiles or low > high or high >= engines or low < 1:
        return None
    if not all(
        p.covers_prefill(REFERENCE_INPUT_TOKENS) and p.covers_output(REFERENCE_OUTPUT_TOKENS)
        for p in profiles
    ):
        return None
    seconds = fmean(batched_prefill_seconds(p, REFERENCE_INPUT_TOKENS) for p in profiles)
    context = REFERENCE_INPUT_TOKENS + REFERENCE_OUTPUT_TOKENS / 2.0
    decode_rps = fmean(p.decode_rps(tpot_s, context, REFERENCE_OUTPUT_TOKENS) for p in profiles)
    if not (seconds > 0 and decode_rps > 0):
        return None
    return max(
        range(low, high + 1),
        key=lambda prefill: (
            min(prefill / seconds, (engines - prefill) * decode_rps),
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
