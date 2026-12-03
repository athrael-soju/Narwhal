"""Prefill time predictions from engine profiles."""

from __future__ import annotations

from ..profiling.model import Profile
from ..types import Instance, Request

__all__ = [
    "batched_prefill_seconds",
    "prefill_seconds",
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


def resident_prefill_seconds(profile: Profile, inst: Instance) -> float:
    """Predicted prefill time of the requests resident on an engine."""
    return sum(prefill_seconds(profile, r) for r in inst.prefill.values())


def batched_prefill_seconds(profile: Profile, input_len: int, cached: int = 0) -> float:
    """Predicted prefill time of a prompt without the constant paid once per batch."""
    warm = warm_prefill_time(profile, input_len, cached)
    if warm is not None and profile.cached_ttft_c is not None:
        return max(0.0, warm - profile.cached_ttft_c)
    return max(0.0, profile.prefill_time(input_len) - profile.ttft_c)
