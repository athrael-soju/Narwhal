"""Decode slot occupancy projection and decode admission checks."""

from __future__ import annotations

import heapq
import math
import time
from collections import deque
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from functools import cached_property
from typing import TYPE_CHECKING

from ...types import Instance, Phase, Request, Role
from ..prefill import prefill_seconds, queued_prefill_ends

if TYPE_CHECKING:
    from .placement import GlobalScheduler


# Start time, end time and KV tokens of one decode hold.
DecodeSpan = tuple[float, float, int]


def decode_span(
    request: Request, start: float, token_s: float, estimate: Callable[[Request], int]
) -> DecodeSpan:
    """Projected decode hold of a request: its start, its end and its KV tokens."""
    held = request.input_len + request.output_len
    left = remaining_output(request, estimate)
    if left is None:
        return start, float("inf"), held
    return start, start + left * token_s, held + left


def remaining_output(request: Request, estimate: Callable[[Request], int]) -> int | None:
    """Output tokens that a request has left to generate, or None when unknown."""
    expected = estimate(request)
    if expected > request.output_len:
        return expected - request.output_len
    if request.wanted_len > 0:
        return max(0, request.wanted_len - request.output_len)
    return None


def peak_holds(
    spans: Iterable[DecodeSpan], start: float, end: float, *, held: int = 0, held_kv: float = 0.0
) -> tuple[int, float]:
    """Peak number and KV tokens of the holds that overlap a time span."""
    events = sorted(
        (t, order, kv)
        for first, last, kv in spans
        if (first <= start or first < end) and last > start
        for t, order in ((max(first, start), 1), (min(last, end), 0))
    )
    peak, peak_kv = held, held_kv
    for _, order, kv in events:
        held += 1 if order else -1
        held_kv += kv if order else -kv
        if order:
            peak, peak_kv = max(peak, held), max(peak_kv, held_kv)
    return peak, peak_kv


@dataclass(frozen=True)
class DecodeOccupancy:
    """Projected decode slot use of the fleet: resident holds, queued handoffs and capacity."""

    engines: tuple[Instance, ...]
    slots: int
    tokens: float
    step: float
    residents: tuple[DecodeSpan, ...]
    queued: tuple[DecodeSpan, ...]
    deadlines: tuple[float, ...]
    ends: dict[tuple[str, str], float]
    held: dict[str, int]

    @cached_property
    def _sorted_ends(self) -> list[float]:
        return sorted(last for _, last, _ in self.residents)

    def schedule(
        self, slots: int, joins: tuple[DecodeSpan, ...] = ()
    ) -> tuple[tuple[DecodeSpan, ...], tuple[DecodeSpan, ...]]:
        """Projected holds of the queued and joining requests as slots free up."""
        if slots > 0:
            holds = len(self.queued) + len(joins)
            idle = max(0, slots - len(self.residents))
            if idle >= holds:
                free = [0.0] * holds
            else:
                first = max(0, len(self.residents) - slots)
                free = [0.0] * idle + self._sorted_ends[first : first + holds - idle]
        else:
            free = [math.inf]

        def take(hold: DecodeSpan) -> DecodeSpan:
            first, last, kv = hold
            start = max(first, free[0])
            end = start + (last - first)
            if slots > 0:
                heapq.heapreplace(free, end)
            return start, end, kv

        started: list[DecodeSpan] = []
        joined: list[DecodeSpan] = []
        for hold in self.queued:
            while len(joined) < len(joins) and joins[len(joined)][0] < hold[0]:
                joined.append(take(joins[len(joined)]))
            started.append(take(hold))
        joined += [take(hold) for hold in joins[len(joined) :]]
        return tuple(started), tuple(joined)


class SlotWaitHeadroom:
    """High quantile of how late first tokens arrive after a projected slot wait."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        *,
        quantile: float = 0.99,
        window_s: float = 60.0,
        max_samples: int = 2048,
        min_samples: int = 16,
    ) -> None:
        self._clock = clock
        self.quantile = quantile
        self.window_s = window_s
        self.min_samples = min_samples
        self._samples: deque[tuple[float, float]] = deque(maxlen=max_samples)
        self._seconds: float | None = 0.0

    def note(self, late_s: float) -> None:
        """Record how late a first token arrived against its projection."""
        self._samples.append((self._clock(), late_s))
        self._seconds = None

    def seconds(self, limit_s: float = math.inf) -> float:
        """Headroom to add to a projected slot wait, up to a limit."""
        cutoff = self._clock() - self.window_s
        if self._samples and self._samples[0][0] < cutoff:
            while self._samples and self._samples[0][0] < cutoff:
                self._samples.popleft()
            self._seconds = None
        if self._seconds is None:
            if len(self._samples) < self.min_samples:
                self._seconds = 0.0
            else:
                late = sorted(sample for _, sample in self._samples)
                self._seconds = max(0.0, late[min(len(late) - 1, int(self.quantile * len(late)))])
        return min(self._seconds, limit_s)


class SlotRefusals:
    """Recent requests refused for decode slot wait."""

    def __init__(
        self, clock: Callable[[], float] = time.monotonic, retained_s: float = 60.0
    ) -> None:
        self._clock = clock
        self.retained_s = retained_s
        self._rows: deque[tuple[float, Request]] = deque()

    def note(self, request: Request) -> None:
        """Record a refused request."""
        now = self._clock()
        while self._rows and self._rows[0][0] < now - self.retained_s:
            self._rows.popleft()
        self._rows.append((now, replace(request, phase=Phase.DECODE, output_len=0)))

    def since(self, seconds: float) -> list[Request]:
        """Refusals within a number of seconds before now."""
        cutoff = self._clock() - seconds
        return [request for at, request in self._rows if at >= cutoff]

    def latest_at(self) -> float | None:
        """Time of the latest refusal."""
        return self._rows[-1][0] if self._rows else None

    def busiest(self, step_s: float, span_s: float) -> list[Request]:
        """Refusals of the step that had the most within a span."""
        now = self._clock()
        steps: dict[int, list[Request]] = {}
        for at, request in self._rows:
            age = now - at
            if age <= span_s and step_s > 0:
                steps.setdefault(int(age // step_s), []).append(request)
        return max(steps.values(), key=len, default=[])


@dataclass(frozen=True)
class DecodeCheck:
    """Result of a decode admission check: the refusal reason and the projected slot wait."""

    refusal: str | None
    slot_wait_s: float = 0.0


def decode_occupancy(
    scheduler: GlobalScheduler,
    input_len: int,
    *,
    seats: Mapping[str, int] | None = None,
    expected_output: Callable[[Request], int] | None = None,
    queue_unattested: bool = False,
    build: str | None = None,
    exclude: Collection[str] = (),
) -> DecodeOccupancy | None:
    """Projected occupancy of live decode engines (or one build), or None without request limits."""
    builds = scheduler.builds if build is not None else None
    engines = tuple(scheduler.live_instances(Role.DECODE, exclude=frozenset(exclude)))
    if builds is not None:
        engines = tuple(inst for inst in engines if builds.get(inst.iid) == build)
    if not engines:
        return None
    estimate = expected_output or (lambda r: r.wanted_len)
    slots, tokens, steps, held = 0, 0.0, {}, {}
    seated: dict[str, list[Request]] = {}
    unseated: dict[str, list[Request]] = {}
    for inst in engines:
        profile = scheduler.profiles.get(inst.iid)
        if profile is None or profile.decode_max_requests is None:
            return None
        limit = profile.decode_max_requests
        seat = (seats or {}).get(inst.iid, 0)
        limit = min(limit, seat) if seat > 0 else limit
        token_limit = profile.decode_token_limit
        slots += limit
        tokens += float("inf") if token_limit is None else token_limit
        held[inst.iid] = inst.decode_tokens()
        seated[inst.iid], unseated[inst.iid] = scheduler.monitor.seat_legs(
            inst.iid, limit if queue_unattested else 0
        )
        running = held[inst.iid] - sum(r.length for r in unseated[inst.iid])
        context = (running + input_len) / (len(seated[inst.iid]) + 1)
        batch = limit * context if token_limit is None else min(limit * context, token_limit)
        steps[inst.iid] = profile.token_interval(
            batch, limit
        ) * scheduler.monitor.decode_correction(inst.iid)
    step = math.fsum(steps.values()) / len(steps)
    gated = {r.rid for legs in unseated.values() for r in legs}
    prefilled: dict[str, float] = {}
    prefilling: list[tuple[float, Request]] = []
    own_prefill: dict[str, float] = {}
    for inst in scheduler.monitor.instances.values():
        if builds is not None and builds.get(inst.iid) != build:
            continue
        prefill_profile = scheduler.profiles.get(inst.iid)
        correction = scheduler.monitor.prefill_correction(inst.iid)
        queue: list[Request] = []
        for r in inst.prefill.values():
            if r.rid in gated:
                own_prefill[r.rid] = (
                    prefill_seconds(prefill_profile, r) * correction
                    if prefill_profile is not None
                    else 0.0
                )
            else:
                queue.append(r)
        prefill_ends = (
            [end * correction for end in queued_prefill_ends(prefill_profile, queue)]
            if prefill_profile is not None
            else [0.0] * len(queue)
        )
        for done, r in zip(prefill_ends, queue, strict=True):
            prefilled[r.rid] = done
            if not r.single_leg:
                prefilling.append((done, r))

    def leg(r: Request, token_s: float) -> DecodeSpan:
        _, last, kv = decode_span(r, prefilled.get(r.rid, 0.0), token_s, estimate)
        return 0.0, last, kv

    residents: list[DecodeSpan] = []
    ends: dict[tuple[str, str], float] = {}
    seat_waits: list[tuple[float, DecodeSpan, Request]] = []
    for inst in engines:
        for r in seated[inst.iid]:
            resident = leg(r, steps[inst.iid])
            residents.append(resident)
            ends[inst.iid, r.rid] = resident[1]
        free = sorted(ends[inst.iid, r.rid] for r in seated[inst.iid])
        for r in unseated[inst.iid]:
            _, last, kv = decode_span(r, own_prefill.get(r.rid, 0.0), steps[inst.iid], estimate)
            start = free[0] if free else math.inf
            ends[inst.iid, r.rid] = start + last
            if free:
                heapq.heapreplace(free, start + last)
            seat_waits.append((start, (0.0, last, kv), r))
    seat_waits.sort(key=lambda row: row[0])
    waiting = [
        r
        for r in scheduler.monitor.waiting.values()
        if r.phase is Phase.DECODE
        and (builds is None or builds.get(r.prefill_instance or "") == build)
    ]
    legs = {rid for inst in scheduler.monitor.instances.values() for rid in inst.decode}
    legs.update(r.rid for r in waiting)
    handoffs = [
        *((hold, r) for _, hold, r in seat_waits),
        *((leg(r, step), r) for r in waiting),
    ] + [
        (decode_span(r, done, step, estimate), r)
        for done, r in sorted(prefilling, key=lambda row: row[0])
        if r.rid not in legs
    ]
    now = scheduler._clock()
    return DecodeOccupancy(
        engines,
        slots,
        tokens,
        step,
        tuple(residents),
        tuple(hold for hold, _ in handoffs),
        tuple(
            scheduler.slo.ttft_s - (now - r.arrived_at if r.arrived_at is not None else 0.0)
            for _, r in handoffs
        ),
        ends,
        held,
    )


def decode_admits(
    scheduler: GlobalScheduler,
    request: Request,
    *,
    ready_s: float = 0.0,
    ttft_s: float | None = None,
    ttft_margin: float = 0.0,
    seats: Mapping[str, int] | None = None,
    expected_output: Callable[[Request], int] | None = None,
    post_seat_s: float = 0.0,
    slot_headroom_s: float = 0.0,
) -> bool:
    """Whether the decode pool can admit a request."""
    return (
        decode_refusal(
            scheduler,
            request,
            ready_s=ready_s,
            ttft_s=ttft_s,
            ttft_margin=ttft_margin,
            seats=seats,
            expected_output=expected_output,
            post_seat_s=post_seat_s,
            slot_headroom_s=slot_headroom_s,
        )
        is None
    )


def decode_refusal(
    scheduler: GlobalScheduler,
    request: Request,
    *,
    ready_s: float = 0.0,
    ttft_s: float | None = None,
    ttft_margin: float = 0.0,
    seats: Mapping[str, int] | None = None,
    expected_output: Callable[[Request], int] | None = None,
    post_seat_s: float = 0.0,
    slot_headroom_s: float = 0.0,
) -> str | None:
    """Reason that the decode pool refuses a request, or None when it admits."""
    return decode_check(
        scheduler,
        request,
        ready_s=ready_s,
        ttft_s=ttft_s,
        ttft_margin=ttft_margin,
        seats=seats,
        expected_output=expected_output,
        post_seat_s=post_seat_s,
        slot_headroom_s=slot_headroom_s,
    ).refusal


def decode_check(
    scheduler: GlobalScheduler,
    request: Request,
    *,
    ready_s: float = 0.0,
    ttft_s: float | None = None,
    ttft_margin: float = 0.0,
    seats: Mapping[str, int] | None = None,
    expected_output: Callable[[Request], int] | None = None,
    post_seat_s: float = 0.0,
    slot_headroom_s: float = 0.0,
    build: str | None = None,
    exclude: Collection[str] = (),
) -> DecodeCheck:
    """Decode admission check of a request against slot wait, KV capacity and TPOT."""
    estimate = expected_output or (lambda r: r.wanted_len)
    occupancy = decode_occupancy(
        scheduler,
        request.input_len,
        seats=seats,
        expected_output=estimate,
        build=build,
        exclude=exclude,
    )
    if occupancy is None:
        return DecodeCheck(None)

    first = max(0.0, ready_s - post_seat_s)
    _, last, kv = decode_span(request, ready_s, occupancy.step, estimate)
    started, ((start, end, request_kv),) = occupancy.schedule(occupancy.slots, ((first, last, kv),))
    wait = start - first
    if wait > 0 and not scheduler.meets_slo(
        replace(request, phase=Phase.PREFILL),
        (0.0, (ready_s if ttft_s is None else ttft_s) + wait + slot_headroom_s),
        ttft_margin=ttft_margin,
    ):
        return DecodeCheck("slot_wait", wait)
    end = start if end == math.inf else end
    if (
        end != start
        and request_kv
        + sum(kv for _, _, kv in occupancy.residents)
        + sum(kv for _, _, kv in started)
        > occupancy.tokens
    ):
        peak, peak_kv = peak_holds(
            (*occupancy.residents, *started), start, end, held=1, held_kv=request_kv
        )
        if peak > 1 and peak_kv > occupancy.tokens:
            return DecodeCheck("kv_capacity", wait)
    decode = replace(request, phase=Phase.DECODE)
    health = scheduler.health
    probation = health.probation_set() if health is not None else None

    def fits(iid: str, requests: int, tokens: int) -> bool:
        price = scheduler.decode_price(decode, iid, requests, tokens, probation=probation)
        return scheduler.meets_slo(decode, (0.0, price))

    if any(
        fits(inst.iid, len(inst.decode), occupancy.held[inst.iid]) for inst in occupancy.engines
    ):
        return DecodeCheck(None, wait)
    for inst in occupancy.engines:
        generating = [
            r.length for rid, r in inst.decode.items() if occupancy.ends[inst.iid, rid] > start
        ]
        sequences = scheduler.monitor.sequence_limit(inst.iid)
        if sequences > 0:
            del generating[sequences - 1 :]
        if len(generating) < len(inst.decode) and fits(inst.iid, len(generating), sum(generating)):
            return DecodeCheck(None, wait)
    refusal = "tpot" if any(fits(inst.iid, 0, 0) for inst in occupancy.engines) else None
    return DecodeCheck(refusal, wait)
