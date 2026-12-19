"""Prefill time predictions from engine profiles."""

from __future__ import annotations

from collections.abc import Iterable

from ..profiling.model import Profile
from ..types import Instance, Request

__all__ = [
    "appended_prefill_seconds",
    "batched_prefill_seconds",
    "prefill_seconds",
    "prefill_terms",
    "queue_seconds",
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


def _cold_terms(profile: Profile, input_len: int) -> tuple[float, float]:
    """Cold prefill time that a prompt adds to a shared pass, and the rest of its lone time."""
    alone, constant = profile.prefill_time(input_len), profile.ttft_c
    if input_len < (profile.prefill_min_tokens or 0):
        # The lone price of a prompt shorter than the sweep is that of the shortest swept prompt.
        # In a shared pass the prompt adds its own tokens, and the excess joins its constant, which
        # the pass pays once as the largest constant of its prompts.
        batched = max(0.0, min(alone - constant, profile.prefill_length_time(input_len)))
        return batched, alone - batched
    return max(0.0, alone - constant), min(alone, constant)


def prefill_terms(profile: Profile, request: Request, *, warm: bool = True) -> tuple[float, float]:
    """Prefill time that a request adds to a shared pass, and the rest of its lone time."""
    cached = request.cached_tokens.get(profile.iid, 0) if warm else 0
    hit = warm_prefill_time(profile, request.input_len, cached)
    if hit is not None and profile.cached_ttft_c is not None:
        return max(0.0, hit - profile.cached_ttft_c), min(hit, profile.cached_ttft_c)
    return _cold_terms(profile, request.input_len)


def queue_seconds(profile: Profile, request: Request, *, warm: bool = True) -> float:
    """Measured queue overhead in seconds added by a request's uncached tokens."""
    if profile.ttft_queue_c is None:
        return 0.0
    cached = request.cached_tokens.get(profile.iid, 0) if warm else 0
    if warm_prefill_time(profile, request.input_len, cached) is None:
        cached = 0
    computed = max(0, request.input_len - cached)
    return profile.ttft_queue_c + (profile.ttft_queue_b or 0.0) * computed


def queued_prefill_ends(
    profile: Profile, requests: Iterable[Request], *, warm: bool = True
) -> list[float]:
    """Predicted prefill end of each request queued on the engine of a profile, in queue order."""
    # The engine prefills queued prompts in shared passes, which pay the curve's constant once.
    ends: list[float] = []
    total = constant = 0.0
    for request in requests:
        batched, own = prefill_terms(profile, request, warm=warm)
        total += batched + (queue_seconds(profile, request, warm=warm) if ends else 0.0)
        constant = max(constant, own)
        ends.append(total + constant)
    return ends


def queued_prefill_seconds(
    profile: Profile, requests: Iterable[Request], *, warm: bool = True
) -> float:
    """Predicted time to prefill requests queued together on the engine of a profile."""
    ends = queued_prefill_ends(profile, requests, warm=warm)
    return ends[-1] if ends else 0.0


def resident_prefill_seconds(profile: Profile, inst: Instance, *, warm: bool = True) -> float:
    """Predicted time to prefill the requests resident on an engine."""
    return queued_prefill_seconds(profile, inst.prefill.values(), warm=warm)


def appended_prefill_seconds(
    profile: Profile, inst: Instance, request: Request, *, warm: bool = True
) -> float:
    """Predicted time until an engine finishes `request` queued behind its resident prefills."""
    own = prefill_seconds(profile, request) if warm else profile.prefill_time(request.input_len)
    alone = resident_prefill_seconds(profile, inst, warm=warm) + own
    if profile.ttft_queue_c is None or not inst.prefill:
        return alone
    return max(alone, queued_prefill_seconds(profile, [*inst.prefill.values(), request], warm=warm))


def batched_prefill_seconds(profile: Profile, input_len: int, cached: int = 0) -> float:
    """Predicted time that a prompt adds to a queue: no batch constant, plus the queue time."""
    queue = profile.ttft_queue_c or 0.0
    warm = warm_prefill_time(profile, input_len, cached)
    if warm is not None and profile.cached_ttft_c is not None:
        queue += (profile.ttft_queue_b or 0.0) * max(0, input_len - cached)
        return max(0.0, warm - profile.cached_ttft_c) + queue
    queue += (profile.ttft_queue_b or 0.0) * input_len
    return _cold_terms(profile, input_len)[0] + queue
