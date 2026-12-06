"""Prefill time predictions from engine profiles."""

from __future__ import annotations

from collections.abc import Iterable

from ..profiling.model import Profile
from ..types import Instance, Request

__all__ = [
    "batched_prefill_seconds",
    "prefill_seconds",
    "prefill_terms",
    "queued_prefill_ends",
    "queued_prefill_seconds",
    "resident_prefill_seconds",
    "warm_prefill_time",
]


def warm_prefill_time(profile: Profile, input_len: int, cached: int) -> float | None:
    """Predicted prefill time with a cached prefix, or None when the engine caches no prefix."""
    if cached > 0:
        return profile.cached_prefill_time(cached, input_len - cached)
    return None


def prefill_seconds(profile: Profile, request: Request) -> float:
    """Predicted prefill time of a request on the engine of a profile."""
    warm = warm_prefill_time(profile, request.input_len, request.cached_tokens.get(profile.iid, 0))
    if warm is not None:
        return warm
    return profile.prefill_time(request.input_len)


def prefill_terms(profile: Profile, request: Request, *, warm: bool = True) -> tuple[float, float]:
    """Return predicted prefill duration excluding fixed overhead, and the overhead separately."""
    cached = request.cached_tokens.get(profile.iid, 0) if warm else 0
    hit = warm_prefill_time(profile, request.input_len, cached)
    if hit is not None and profile.cached_ttft_c is not None:
        alone, constant = hit, profile.cached_ttft_c
    else:
        alone, constant = profile.prefill_time(request.input_len), profile.ttft_c
    return max(0.0, alone - constant), min(alone, constant)


def queued_prefill_ends(
    profile: Profile, requests: Iterable[Request], *, warm: bool = True
) -> list[float]:
    """Return predicted completion times for queued prefill requests in queue order."""
    # Queued prompts share batch overhead, so count the curve constant once per combined estimate.
    ends: list[float] = []
    total = constant = 0.0
    for request in requests:
        batched, own = prefill_terms(profile, request, warm=warm)
        total += batched
        constant = max(constant, own)
        ends.append(total + constant)
    return ends


def queued_prefill_seconds(
    profile: Profile, requests: Iterable[Request], *, warm: bool = True
) -> float:
    """Return the estimated total prefill time for requests queued on the profiled engine."""
    ends = queued_prefill_ends(profile, requests, warm=warm)
    return ends[-1] if ends else 0.0


def resident_prefill_seconds(profile: Profile, inst: Instance, *, warm: bool = True) -> float:
    """Predicted time to prefill the requests resident on an engine."""
    return queued_prefill_seconds(profile, inst.prefill.values(), warm=warm)


def batched_prefill_seconds(profile: Profile, input_len: int, cached: int = 0) -> float:
    """Predicted prefill time of a prompt without the constant paid once per batch."""
    warm = warm_prefill_time(profile, input_len, cached)
    if warm is not None and profile.cached_ttft_c is not None:
        return max(0.0, warm - profile.cached_ttft_c)
    return max(0.0, profile.prefill_time(input_len) - profile.ttft_c)
