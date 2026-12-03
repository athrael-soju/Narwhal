"""Placement costs, decode prices and phase loads."""

from __future__ import annotations

import math
from collections.abc import Callable, Collection
from typing import TYPE_CHECKING

from ..profiling.fitting import prefill_share
from ..profiling.model import Profile
from ..profiling.store import ProfileStore
from ..types import Instance, Phase, Request
from .health import DriftTracker
from .monitor import InstanceMonitor
from .prefill import prefill_seconds, resident_prefill_seconds
from .scheduler.occupancy import remaining_output

if TYPE_CHECKING:
    from .control import SLO

Cost = tuple[float, float]


def cost(
    request: Request,
    inst: Instance,
    *,
    monitor: InstanceMonitor,
    profiles: ProfileStore,
    slo: SLO,
    health: DriftTracker | None,
    warm: bool = True,
    probation: Collection[str] | None = None,
) -> Cost:
    """Placement cost of a request on an engine for its phase."""
    profile = _profile(profiles, inst.iid)
    penalty = _penalty(inst.iid, health, probation)

    if request.phase is Phase.PREFILL:

        def price(r: Request) -> float:
            return prefill_seconds(profile, r) if warm else profile.prefill_time(r.input_len)

        resident = (
            resident_prefill_seconds(profile, inst)
            if warm
            else sum(price(r) for r in inst.prefill.values())
        )
        return (float(inst.decode_tokens()), resident + price(request) + penalty)

    return (
        float(inst.prefill_tokens()),
        _decode_price(
            profile,
            request,
            len(inst.decode),
            inst.decode_tokens(),
            correction=monitor.decode_correction(inst.iid),
            slo=slo,
            penalty=penalty,
        ),
    )


def decode_price(
    request: Request,
    iid: str,
    requests: int,
    tokens: int,
    *,
    monitor: InstanceMonitor,
    profiles: ProfileStore,
    slo: SLO,
    health: DriftTracker | None,
    probation: Collection[str] | None = None,
) -> float:
    """Decode placement price of a request on an engine that holds a given decode load."""
    return _decode_price(
        _profile(profiles, iid),
        request,
        requests,
        tokens,
        correction=monitor.decode_correction(iid),
        slo=slo,
        penalty=_penalty(iid, health, probation),
    )


def _profile(profiles: ProfileStore, iid: str) -> Profile:
    profile = profiles.get(iid)
    if profile is None:
        raise KeyError(f"no profile for instance {iid}; profile before scheduling")
    return profile


def _penalty(iid: str, health: DriftTracker | None, probation: Collection[str] | None) -> float:
    if health is not None and iid in (health.probation_set() if probation is None else probation):
        return health.penalty_s
    return 0.0


def _decode_price(
    profile: Profile,
    request: Request,
    requests: int,
    tokens: int,
    *,
    correction: float,
    slo: SLO,
    penalty: float,
) -> float:
    headroom = profile.max_tokens(slo.tpot_s / correction, requests + 1)
    return float(tokens + request.length) - headroom + penalty / slo.tpot_s


def decode_share(
    request: Request,
    inst: Instance,
    *,
    monitor: InstanceMonitor,
    profiles: ProfileStore,
    slo: SLO,
    health: DriftTracker | None,
    probation: Collection[str] | None = None,
) -> float:
    """Fraction of an engine's TPOT headroom held once it takes a decode request."""
    profile = _profile(profiles, inst.iid)
    headroom = profile.max_tokens(
        slo.tpot_s / monitor.decode_correction(inst.iid), len(inst.decode) + 1
    )
    if headroom <= 0:
        return math.inf
    held = (
        inst.decode_tokens() + request.length + _penalty(inst.iid, health, probation) / slo.tpot_s
    )
    return held / headroom


def decode_engine_prefill(
    request: Request,
    inst: Instance,
    *,
    monitor: InstanceMonitor,
    profiles: ProfileStore,
    slo: SLO,
    expected_output: Callable[[Request], int],
) -> bool:
    """Whether a decode engine can prefill a request and keep its streams within the TPOT target."""
    profile = profiles.get(inst.iid)
    if (
        profile is None
        or profile.decode_prefill_slowdown is None
        or profile.decode_prefill_max_share is None
        or profile.decode_max_kv_tokens is None
        or inst.decode_tokens() + inst.prefill_tokens() + request.input_len
        > profile.decode_max_kv_tokens
    ):
        return False
    stall = resident_prefill_seconds(profile, inst) + prefill_seconds(profile, request)
    interval = profile.token_interval(
        inst.decode_tokens(), len(inst.decode)
    ) * monitor.decode_correction(inst.iid)
    spans = []
    for resident in inst.decode.values():
        left = remaining_output(resident, expected_output)
        if left is None:
            return False
        spans.append(left * interval)
        if left == 0:
            continue
        decoding_s = (
            monitor.decode_elapsed(resident.rid)
            + left * interval
            + profile.decode_prefill_slowdown * stall
        )
        if decoding_s / max(1, resident.output_len + left - 1) > slo.tpot_s:
            return False
    return not spans or (
        prefill_share(stall, math.fsum(spans) / len(spans)) <= profile.decode_prefill_max_share
    )


def meets_slo(request: Request, cost: Cost, *, slo: SLO, ttft_margin: float = 0.0) -> bool:
    """Whether the placement price fits the budget of its phase."""
    if request.phase is Phase.PREFILL:
        return cost[1] <= slo.ttft_s * (1.0 + ttft_margin)
    return cost[1] <= 0.0


def prefill_load(
    inst: Instance, *, monitor: InstanceMonitor, profiles: ProfileStore, slo: SLO
) -> float:
    """Prefill load of an engine as a fraction of the TTFT target."""
    profile = profiles.get(inst.iid)
    if profile is None:
        return 0.0
    resident = monitor.running_prefill_seconds(inst.iid)
    return max(resident, monitor.mean_prefill_price(inst.iid)) / slo.ttft_s


def decode_load(
    inst: Instance, *, monitor: InstanceMonitor, profiles: ProfileStore, slo: SLO
) -> float:
    """Decode load of an engine as a fraction of the TPOT target."""
    if not inst.decode:
        return 0.0
    observed = monitor.mean_token_interval(inst.iid)
    if not monitor.current_token_interval(inst.iid):
        observed = max(observed, monitor.stalled_gap(inst.iid))
    profile = profiles.get(inst.iid)
    floor = (
        profile.token_interval(0) * monitor.decode_correction(inst.iid)
        if profile is not None
        else 0.0
    )
    if floor >= slo.tpot_s:
        return observed / slo.tpot_s
    return max(0.0, observed - floor) / (slo.tpot_s - floor)
