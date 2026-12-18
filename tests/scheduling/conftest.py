"""Fixtures for the scheduling tests: fake clock, profiles, schedulers and controllers."""

from __future__ import annotations

import itertools
from collections.abc import Callable
from pathlib import Path

import pytest

from narwhal.profiling.model import Profile
from narwhal.profiling.store import ProfileStore
from narwhal.provenance import stamp
from narwhal.scheduling.control import SLO
from narwhal.scheduling.controller import ReactiveController
from narwhal.scheduling.monitor import InstanceMonitor
from narwhal.scheduling.prefill import prefill_seconds
from narwhal.scheduling.scheduler.placement import GlobalScheduler
from narwhal.types import Instance, Phase, Request, Role

# Prefill takes 1 ms per prompt token plus 10 ms. A token interval is 10 ms plus 1 µs per KV token.
PROFILE_FIELDS = {
    "ttft_a": 0.0,
    "ttft_b": 0.001,
    "ttft_c": 0.01,
    "tpot_slope": 1e-6,
    "tpot_intercept": 0.01,
    "kv_capacity_tokens": 100_000,
    "decode_min_requests": 1,
    "decode_max_requests": 64,
    "decode_min_kv_tokens": 1,
    "decode_max_kv_tokens": 100_000,
    "decode_fit_mape": 0.01,
    "decode_cv_mape": 0.01,
}

# Warm prefill takes 1 ms per uncached token plus 10 ms.
WARM_PREFILL_FIELDS = {
    "cached_ttft_a": 0.0,
    "cached_ttft_b": 0.001,
    "cached_ttft_c": 0.01,
    "cached_ttft_d": 0.0,
    "cached_cv_mape": 0.01,
    "cached_min_prefix_tokens": 1,
    "cached_max_prefix_tokens": 10_000,
    "cached_min_suffix_tokens": 1,
    "cached_max_suffix_tokens": 10_000,
}


class Clock:
    """Fake monotonic clock, advanced by hand."""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        """Current time."""
        return self.now

    def advance(self, seconds: float) -> None:
        """Move the clock forward."""
        self.now += seconds


@pytest.fixture(scope="session", autouse=True)
def build_stamp() -> None:
    """Provenance stamp computed once for the session."""
    stamp()


@pytest.fixture
def clock() -> Clock:
    """Fake clock at t=1000 s."""
    return Clock()


@pytest.fixture
def make_profile() -> Callable[..., Profile]:
    """Builder for engine profiles, with a warm prefill fit on request."""

    def make(iid: str, *, warm: bool = False, **fields: object) -> Profile:
        base = PROFILE_FIELDS | (WARM_PREFILL_FIELDS if warm else {})
        return Profile(iid=iid, **(base | fields))

    return make


@pytest.fixture
def store(tmp_path: Path) -> ProfileStore:
    """Empty profile store in the test directory."""
    return ProfileStore(tmp_path / "profiles.json", load=False)


@pytest.fixture
def request_for() -> Callable[..., Request]:
    """Builder for requests in a phase."""

    def make(rid: str, input_len: int = 100, phase: str = "prefill", **fields: object) -> Request:
        return Request(rid, input_len, Phase(phase), **fields)

    return make


@pytest.fixture
def serve_prefill(
    request_for: Callable[..., Request],
) -> Callable[..., None]:
    """Server of prefill legs that run alone on an engine and take a ratio of their price."""
    rids = itertools.count()

    def serve(
        monitor: InstanceMonitor, iid: str, ratio: float, legs: int = 8, *, attempt: int = 1
    ) -> None:
        profile = monitor.profiles.get(iid) if monitor.profiles is not None else None
        assert profile is not None
        for _ in range(legs):
            leg = request_for(f"served{next(rids)}", 1000)
            monitor.dispatched(iid, leg)
            monitor.prefill_sent(iid, leg.rid)
            served_s = ratio * prefill_seconds(profile, leg)
            monitor.prefill_served(iid, leg.rid, served_s, attempt=attempt)
            monitor.first_token(iid, leg.rid)

    return serve


@pytest.fixture
def build(
    clock: Clock, store: ProfileStore, make_profile: Callable[..., Profile]
) -> Callable[..., GlobalScheduler]:
    """Builder for schedulers over profiled engines, one engine for each letter of a role string."""

    def make(
        roles: str = "PD",
        *,
        slo: SLO | None = None,
        unprofiled: tuple[str, ...] = (),
        profile_fields: dict[str, object] | None = None,
        **kwargs: object,
    ) -> GlobalScheduler:
        monitor = InstanceMonitor(clock, store)
        for n, letter in enumerate(roles):
            iid = f"{letter.lower()}{n}"
            role = Role.PREFILL if letter == "P" else Role.DECODE
            monitor.add(Instance(iid, f"http://{iid}:8000", role))
            if iid not in unprofiled:
                store.put(make_profile(iid, **(profile_fields or {})))
        return GlobalScheduler(
            monitor,
            store,
            slo or SLO(ttft_s=1.0, tpot_s=0.05),
            clock=clock,
            **kwargs,
        )

    return make


@pytest.fixture
def controller_for(clock: Clock) -> Callable[..., ReactiveController]:
    """Builder for reactive controllers with short test horizons."""

    def make(scheduler: GlobalScheduler, **kwargs: object) -> ReactiveController:
        settings: dict[str, object] = {
            "window_s": 60.0,
            "confirmations": 1,
            "utilization": 0.8,
            "min_arrivals": 3,
            "demand_floor": 0.01,
            "step_s": 1.0,
            "evidence_span_s": 10.0,
            "evidence_max_span_s": 30.0,
            "evidence_min_arrivals": 3,
        }
        return ReactiveController(
            scheduler.monitor,
            scheduler,
            clock=clock,
            **(settings | kwargs),
        )

    return make
