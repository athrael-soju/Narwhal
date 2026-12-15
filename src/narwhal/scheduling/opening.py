"""Opening split of a fleet: how many engines prefill when the router starts."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from statistics import fmean
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from ..profiling.model import Profile
from ..types import Instance, Role

if TYPE_CHECKING:
    from .scheduler.placement import GlobalScheduler

REFERENCE_INPUT_TOKENS = 1024
"""Prompt length of the reference request that the profiles price the opening split for."""

REFERENCE_OUTPUT_TOKENS = 256
"""Output length of the reference request that the profiles price the opening split for."""


def profiled_prefill(
    profiles: Sequence[Profile], tpot_s: float, *, low: int, high: int
) -> int | None:
    """Prefill engine count from low to high that serves the most reference requests per second.

    Each prefill engine serves the reference prompt in its profiled prefill time, and each decode
    engine serves the requests that fit within the TPOT target. Returns None when a profile does
    not cover the reference request or the range is empty.
    """
    engines = len(profiles)
    if not profiles or low > high or high >= engines or low < 1:
        return None
    if not all(
        p.covers_prefill(REFERENCE_INPUT_TOKENS) and p.covers_output(REFERENCE_OUTPUT_TOKENS)
        for p in profiles
    ):
        return None
    times = [p.prefill_time(REFERENCE_INPUT_TOKENS) for p in profiles]
    if min(times) <= 0:
        return None
    context = REFERENCE_INPUT_TOKENS + REFERENCE_OUTPUT_TOKENS / 2.0
    prefill_rps = fmean(1.0 / time for time in times)
    decode_rps = fmean(p.decode_rps(tpot_s, context, REFERENCE_OUTPUT_TOKENS) for p in profiles)
    if not (prefill_rps > 0 and decode_rps > 0):
        return None
    return max(
        range(low, high + 1),
        key=lambda prefill: (
            min(prefill * prefill_rps, (engines - prefill) * decode_rps),
            -abs(2 * prefill - engines),
        ),
    )


def _host(inst: Instance) -> str:
    return urlsplit(inst.url).hostname or inst.url


def opening_target(scheduler: GlobalScheduler, configured: int) -> tuple[int, str] | None:
    """Prefill engine count the fleet opens at and where it comes from, or None to keep its roles.

    A configured count wins. Otherwise the profiles price the reference request. Engines on two or
    more hosts keep prefill on at least two of them.
    """
    instances = list(scheduler.monitor.instances.values())
    engines = len(instances)
    hosts = len({_host(inst) for inst in instances})
    low = max(scheduler.min_prefill, 2 if hosts >= 2 else 1)
    high = engines - scheduler.min_decode
    if engines < 2 or low > high:
        return None
    if configured:
        return min(max(configured, low), high), "configured"
    profiles = [scheduler.profiles.get(inst.iid) for inst in instances]
    if any(profile is None or profile.colocated_group for profile in profiles):
        return None
    found = profiled_prefill(
        [profile for profile in profiles if profile is not None],
        scheduler.slo.tpot_s,
        low=low,
        high=high,
    )
    return None if found is None else (found, "profiles")


def _donor(scheduler: GlobalScheduler, target: Role) -> Instance | None:
    """Engine to move to a role so that prefill engines spread across hosts."""
    source = Role.DECODE if target is Role.PREFILL else Role.PREFILL
    prefill: Counter[str] = Counter(
        _host(inst) for inst in scheduler.monitor.instances.values() if inst.role is Role.PREFILL
    )
    pool = [inst for inst in scheduler.live_instances(source) if inst.iid not in scheduler.pinned]
    if not pool:
        return None
    if target is Role.PREFILL:
        return min(pool, key=lambda inst: prefill[_host(inst)])
    return max(pool, key=lambda inst: prefill[_host(inst)])


def open_split(scheduler: GlobalScheduler, prefill: int) -> int:
    """Move engines one at a time until the given number prefill, and return the number reached."""
    roles = scheduler.roles
    for _ in scheduler.monitor.instances:
        current = len(scheduler.monitor.pool(Role.PREFILL))
        if current == prefill:
            break
        target = Role.PREFILL if current < prefill else Role.DECODE
        donor = _donor(scheduler, target)
        if (
            donor is None
            or roles.flip(
                target, "opening", candidate=donor, bypass_cooldown=True, bypass_dwell=True
            )
            is None
        ):
            break
    return len(scheduler.monitor.pool(Role.PREFILL))
