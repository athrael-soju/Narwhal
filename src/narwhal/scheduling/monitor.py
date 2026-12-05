"""Request residency and decode timing of each engine."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from itertools import islice

from ..profiling.store import ProfileStore
from ..types import Instance, Phase, Request, Role
from .prefill import prefill_seconds


@dataclass
class _Window:
    """Token gaps of one interval and the decode correction of an engine."""

    total_s: float = 0.0
    count: int = 0
    published: float = 0.0
    ratio_total: float = 0.0
    ratio_count: int = 0
    correction: float = 1.0
    prefill_overlap: bool = False

    def add(self, gap: float, expected: float | None = None) -> None:
        self.total_s += gap
        self.count += 1
        if expected is not None and expected > 0.0:
            self.ratio_total += gap / expected
            self.ratio_count += 1

    def mean(self) -> float:
        return self.published

    def reset(
        self,
        *,
        correction_min: float,
        correction_max: float,
        correction_alpha: float,
        correction_min_samples: int,
    ) -> None:
        if self.count:
            self.published = self.total_s / self.count
        if not self.prefill_overlap and self.ratio_count >= correction_min_samples:
            observed = self.ratio_total / self.ratio_count
            bounded = max(correction_min, min(correction_max, observed))
            self.correction += correction_alpha * (bounded - self.correction)
        self.total_s = 0.0
        self.count = 0
        self.ratio_total = 0.0
        self.ratio_count = 0
        self.prefill_overlap = False


@dataclass
class _LentWindow:
    """Time span in which a decode engine runs a borrowed prefill."""

    rid: str | None
    start: float
    end: float


@dataclass
class _PriceWindow:
    """Time-weighted mean of resident prefill seconds over one interval."""

    integral: float = 0.0
    current: float = 0.0
    anchor: float = 0.0
    window_start: float = 0.0
    published: float = 0.0

    def touch(self, now: float) -> None:
        self.integral += self.current * (now - self.anchor)
        self.anchor = now

    def roll(self, now: float) -> None:
        self.touch(now)
        span = now - self.window_start
        if span > 0.0:
            self.published = self.integral / span
        self.integral = 0.0
        self.window_start = now


class InstanceMonitor:
    """Tracker of the requests on each engine and of observed decode timing."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        profiles: ProfileStore | None = None,
        *,
        decode_correction_min: float = 0.5,
        decode_correction_max: float = 2.0,
        decode_correction_alpha: float = 0.2,
        decode_correction_min_samples: int = 8,
    ) -> None:
        self._clock = clock
        self.profiles = profiles
        self.decode_correction_min = decode_correction_min
        self.decode_correction_max = decode_correction_max
        self.decode_correction_alpha = decode_correction_alpha
        self.decode_correction_min_samples = decode_correction_min_samples
        self.instances: dict[str, Instance] = {}
        self.waiting: dict[str, Request] = {}
        self.on_capacity_change: Callable[[], None] = lambda: None
        self.sequence_limit: Callable[[str], int] = lambda iid: 0
        self._windows: dict[str, _Window] = {}
        self._handoffs: dict[str, _Window] = {}
        self._decode_tokens: dict[str, int] = {}
        self._decoding: dict[str, list[int]] = {}
        self._decoding_on: dict[str, str] = {}
        self._prices: dict[str, _PriceWindow] = {}
        self._last_token: dict[str, float] = {}
        self._prefilled_at: dict[str, float] = {}
        self._decode_started: set[str] = set()
        self._decode_ended: set[str] = set()
        self._missed_first_token: set[str] = set()
        self._cold: set[str] = set()
        self._warm_at: dict[str, float] = {}
        self._last_prefill_activity: dict[str, float] = {}
        self._lent: dict[str, list[_LentWindow]] = {}
        self.requests_sent: dict[str, int] = {}

    def add(self, instance: Instance) -> None:
        """Start tracking an engine."""
        now = self._clock()
        self.instances[instance.iid] = instance
        self._windows[instance.iid] = _Window()
        self._handoffs[instance.iid] = _Window()
        self._prices[instance.iid] = _PriceWindow(anchor=now, window_start=now)
        self._decode_tokens[instance.iid] = instance.decode_tokens()
        self._decoding[instance.iid] = [0, 0]
        self.requests_sent.setdefault(instance.iid, 0)
        self.cold_start(instance.iid)

    def cold_start(self, iid: str) -> None:
        """Leave out of an engine's handoff delay the handoffs until its next one completes."""
        # An engine's first handoff after it starts or takes the decode role can take seconds
        # longer than the rest; priced in, it would refuse every request of the next interval.
        self._cold.add(iid)
        self._warm_at.pop(iid, None)

    def remove(self, iid: str) -> None:
        """Stop tracking an engine."""
        instance = self.instances.pop(iid, None)
        self._missed_first_token.discard(iid)
        self._cold.discard(iid)
        for table in (
            self._warm_at,
            self._windows,
            self._handoffs,
            self._prices,
            self._decode_tokens,
            self._decoding,
            self._last_prefill_activity,
            self._lent,
            self.requests_sent,
        ):
            table.pop(iid, None)
        for rid in [rid for rid, on in self._decoding_on.items() if on == iid]:
            del self._decoding_on[rid]
        if instance is not None and (instance.prefill or instance.decode):
            self.on_capacity_change()

    def pending_handoffs(self, producer: str) -> int:
        """Number of decode legs that have not yet pulled their KV cache from a prefill engine."""
        placed = sum(
            1
            for iid, inst in self.instances.items()
            if iid != producer
            for rid, leg in inst.decode.items()
            if leg.prefill_instance == producer and rid not in self._decode_started
        )
        queued = sum(
            1
            for request in self.waiting.values()
            if request.phase is Phase.DECODE and request.prefill_instance == producer
        )
        return placed + queued

    def sent(self, *iids: str) -> None:
        """Count one request sent to each of the given engines."""
        for iid in iids:
            if iid in self.instances:
                self.requests_sent[iid] = self.requests_sent.get(iid, 0) + 1

    def pool(self, role: Role) -> list[Instance]:
        """Engines in a role."""
        return [i for i in self.instances.values() if i.role == role]

    def _reprice(self, iid: str) -> None:
        w = self._prices[iid]
        w.touch(self._clock())
        w.current = self.running_prefill_seconds(iid)

    def seat_legs(self, iid: str) -> tuple[list[Request], list[Request]]:
        """Decode legs of an engine that hold a sequence seat, and those that wait for one."""
        legs = list(self.instances[iid].decode.values())
        limit = self.sequence_limit(iid)
        if limit <= 0 or len(legs) <= limit:
            return legs, []
        return legs[:limit], legs[limit:]

    def seat_waiting(self) -> set[str]:
        """Ids of the requests whose decode leg waits for a sequence seat."""
        return {
            leg.rid
            for iid, inst in self.instances.items()
            if 0 < self.sequence_limit(iid) < len(inst.decode)
            for leg in self.seat_legs(iid)[1]
        }

    def running_prefill_seconds(self, iid: str, waiting: set[str] | None = None) -> float:
        """Resident prefill time of an engine, without the requests that wait for a decode seat."""
        profile = self.profiles.get(iid) if self.profiles is not None else None
        prefill = self.instances[iid].prefill
        if profile is None or not prefill:
            return 0.0
        waiting = self.seat_waiting() if waiting is None else waiting
        return sum(prefill_seconds(profile, r) for r in prefill.values() if r.rid not in waiting)

    def _reprice_prefill(self, request: Request) -> None:
        iid = request.prefill_instance
        if iid in self.instances and request.rid in self.instances[iid].prefill:
            self._reprice(iid)

    def dispatched(self, iid: str, request: Request) -> None:
        """Record a request placed on an engine for its phase."""
        inst = self.instances[iid]
        self.waiting.pop(request.rid, None)
        self.sent(iid)
        if request.phase is Phase.PREFILL:
            inst.prefill[request.rid] = request
            request.prefill_instance = iid
            if request.borrowed:
                self._lend(iid, request)
            self._prefill_changed(iid)
            self._reprice(iid)
        else:
            replaced = inst.decode.get(request.rid)
            if replaced is not None:
                self._decode_tokens[iid] -= replaced.length
                self._stop_decoding(iid, replaced)
            inst.decode[request.rid] = request
            self._decode_tokens[iid] += request.length
            self._decode_ended.discard(request.rid)
            if 0 < self.sequence_limit(iid) < len(inst.decode):
                self._reprice_prefill(request)

    def first_token(self, iid: str, rid: str) -> None:
        """Record the first token of a request, which ends its prefill."""
        if iid not in self.instances:
            self._prefilled_at[rid] = self._last_token[rid] = self._clock()
            return
        if self.instances[iid].prefill.pop(rid, None) is not None:
            self._prefill_changed(iid)
            self._unlend(iid, rid)
        self._last_token[rid] = self._prefilled_at[rid] = self._clock()
        self._reprice(iid)
        self.on_capacity_change()

    def missed_first_token(self, iid: str) -> None:
        """Record that a decode leg on an engine produced no first token within its deadline."""
        if iid in self.instances:
            self._missed_first_token.add(iid)

    def decode_stalled(self, iid: str) -> bool:
        """Whether an engine missed a first-token deadline and still has a leg awaiting one."""
        inst = self.instances.get(iid)
        return (
            inst is not None
            and iid in self._missed_first_token
            and any(rid not in self._decode_started for rid in inst.decode)
        )

    def output_token(self, iid: str, rid: str) -> None:
        """Record one output token of a request on a decode engine."""
        now = self._clock()
        if iid not in self.instances:
            self._decode_started.add(rid)
            self._last_token[rid] = now
            return
        prev = self._last_token.get(rid)
        if prev is not None and rid in self._decode_started:
            inst = self.instances[iid]
            window = self._windows[iid]
            if inst.prefill or prev < self._last_prefill_activity.get(iid, float("-inf")):
                window.prefill_overlap = True
            profile = self.profiles.get(iid) if self.profiles is not None else None
            requests, tokens = self._decoding[iid]
            expected = (
                profile.token_interval(tokens, requests)
                if profile is not None and profile.decode_max_requests is not None and requests
                else None
            )
            window.add(self._unpriced_gap(iid, prev, now), expected)
        elif prev is not None:
            if iid in self._cold:
                self._cold.discard(iid)
                self._warm_at[iid] = now
            elif prev >= self._warm_at.get(iid, float("-inf")):
                self._handoffs[iid].add(now - prev)
        if rid not in self._decode_started and iid in self._missed_first_token:
            self._missed_first_token.discard(iid)
            self.on_capacity_change()
        self._decode_started.add(rid)
        self._last_token[rid] = now
        req = self.instances[iid].decode.get(rid)
        if req is not None:
            req.output_len += 1
            self._decode_tokens[iid] += 1
            decoding = self._decoding[iid]
            if self._decoding_on.get(rid) == iid:
                decoding[1] += 1
            else:
                self._decoding_on[rid] = iid
                decoding[0] += 1
                decoding[1] += req.length

    def output_ended(self, rid: str) -> None:
        """Mark the output stream of a request as ended."""
        self._decode_ended.add(rid)

    def finished(self, iid: str, rid: str) -> None:
        """Remove a finished request from an engine."""
        inst = self.instances.get(iid)
        if inst is None:
            self._last_token.pop(rid, None)
            self._prefilled_at.pop(rid, None)
            self._decode_started.discard(rid)
            self._decode_ended.discard(rid)
            self._decoding_on.pop(rid, None)
            self.on_capacity_change()
            return
        decoding = inst.decode.pop(rid, None)
        if decoding is not None:
            self._decode_tokens[iid] -= decoding.length
            self._stop_decoding(iid, decoding)
            limit = self.sequence_limit(iid)
            if 0 < limit <= len(inst.decode):
                self._reprice_prefill(next(islice(inst.decode.values(), limit - 1, None)))
        had_prefill = inst.prefill.pop(rid, None)
        self._last_token.pop(rid, None)
        self._prefilled_at.pop(rid, None)
        self._decode_started.discard(rid)
        self._decode_ended.discard(rid)
        if had_prefill is not None:
            self._prefill_changed(iid)
            self._unlend(iid, rid)
            self._reprice(iid)
        self._prune_lent(iid)
        self.on_capacity_change()

    def _lend(self, iid: str, request: Request) -> None:
        """Add the span in which a borrowed prefill slows the decode streams of an engine."""
        profile = self.profiles.get(iid) if self.profiles is not None else None
        if profile is None:
            return
        windows = self._lent.setdefault(iid, [])
        start = max([self._clock(), *(w.end for w in windows if w.rid is not None)])
        windows.append(_LentWindow(request.rid, start, start + prefill_seconds(profile, request)))

    def _unlend(self, iid: str, rid: str) -> None:
        """End the lent span of a request and pull the later spans forward."""
        now = self._clock()
        windows = self._lent.get(iid)
        if not windows:
            return
        kept: list[_LentWindow] = []
        cursor: float | None = None
        running = now
        for window in windows:
            if window.rid == rid:
                window.rid, window.end, cursor = None, min(window.end, now), running
                if window.end > window.start:
                    kept.append(window)
                continue
            if cursor is not None and window.rid is not None:
                if window.start > cursor:
                    length = window.end - window.start
                    window.start, window.end = cursor, cursor + length
                cursor = max(cursor, window.end)
            elif window.rid is not None:
                running = max(running, window.end)
            kept.append(window)
        self._lent[iid] = kept
        self._prune_lent(iid)

    def _prune_lent(self, iid: str) -> None:
        """Drop the ended lent spans that no running stream overlaps."""
        windows = self._lent.get(iid)
        if not windows:
            self._lent.pop(iid, None)
            return
        oldest = min(
            (
                self._last_token[rid]
                for rid in self.instances[iid].decode
                if rid in self._last_token and rid in self._decode_started
            ),
            default=self._clock(),
        )
        kept = [w for w in windows if w.rid is not None or w.end > oldest]
        if kept:
            self._lent[iid] = kept
        else:
            del self._lent[iid]

    def _unpriced_gap(self, iid: str, since: float, until: float) -> float:
        """Token gap without the slowdown priced for borrowed prefill."""
        gap = until - since
        windows = self._lent.get(iid)
        profile = self.profiles.get(iid) if self.profiles is not None else None
        if not windows or profile is None or profile.decode_prefill_slowdown is None:
            return gap
        overlap = sum(max(0.0, min(until, w.end) - max(since, w.start)) for w in windows)
        return max(0.0, gap - profile.decode_prefill_slowdown * overlap)

    def _stop_decoding(self, iid: str, leg: Request) -> None:
        if self._decoding_on.get(leg.rid) == iid:
            del self._decoding_on[leg.rid]
            decoding = self._decoding[iid]
            decoding[0] -= 1
            decoding[1] -= leg.length

    def decode_elapsed(self, rid: str) -> float:
        """Seconds since the first token of a request."""
        prefilled = self._prefilled_at.get(rid)
        return 0.0 if prefilled is None else self._clock() - prefilled

    def decoding(self, iid: str) -> tuple[int, int]:
        """Number and tokens of the requests generating output on an engine."""
        requests, tokens = self._decoding[iid]
        return requests, tokens

    def _prefill_changed(self, iid: str) -> None:
        self._windows[iid].prefill_overlap = True
        self._last_prefill_activity[iid] = self._clock()

    def decode_profile_eligible(self, iid: str) -> bool:
        """Whether the decode timing of an engine is free of prefill interference."""
        instance = self.instances[iid]
        if instance.prefill or self._windows[iid].prefill_overlap:
            return False
        boundary = self._last_prefill_activity.get(iid, float("-inf"))
        return not any(
            self._last_token[rid] < boundary
            for rid in instance.decode
            if rid in self._last_token and rid in self._decode_started
        )

    def mean_token_interval(self, iid: str) -> float:
        """Mean token interval of an engine over the last closed interval."""
        return self._windows[iid].mean()

    def current_token_interval(self, iid: str) -> float:
        """Mean token interval of an engine over the open interval."""
        window = self._windows[iid]
        return window.total_s / window.count if window.count else 0.0

    def decode_correction(self, iid: str) -> float:
        """Smoothed ratio of the observed token interval of an engine to its profile."""
        return self._windows[iid].correction

    def handoff_delay(self, iid: str) -> float:
        """Mean time from the end of prefill to the first decoded token on an engine."""
        return self._handoffs[iid].published

    def stalled_gap(self, iid: str) -> float:
        """Longest time since the last token among the running streams of an engine."""
        now = self._clock()
        gaps = [
            self._unpriced_gap(iid, self._last_token[rid], now)
            for rid in self.instances[iid].decode
            if rid in self._last_token
            and rid in self._decode_started
            and rid not in self._decode_ended
        ]
        return max(gaps, default=0.0)

    def mean_prefill_price(self, iid: str) -> float:
        """Time-averaged resident prefill seconds of an engine over the last closed interval."""
        return self._prices[iid].published

    def roll_interval(self) -> None:
        """Close the measurement interval and publish its means."""
        now = self._clock()
        for w in self._windows.values():
            w.reset(
                correction_min=self.decode_correction_min,
                correction_max=self.decode_correction_max,
                correction_alpha=self.decode_correction_alpha,
                correction_min_samples=self.decode_correction_min_samples,
            )
        for h in self._handoffs.values():
            h.published = h.total_s / h.count if h.count else 0.0
            h.total_s, h.count = 0.0, 0
        for p in self._prices.values():
            p.roll(now)
        for iid in list(self._lent):
            self._prune_lent(iid)
