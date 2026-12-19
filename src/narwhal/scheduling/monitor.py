"""Request residency, decode timing and served prefill time of each engine."""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from itertools import islice

from ..profiling.model import Profile
from ..profiling.store import ProfileStore
from ..types import Instance, Phase, Request, Role
from .prefill import prefill_seconds, queued_prefill_ends, queued_prefill_seconds

# A decode leg counts as queued while another request on its engine had a token this recently.
QUEUED_PROGRESS_S = 1.0


@dataclass
class _Window:
    """Token gaps of one interval and the decode correction of an engine."""

    total_s: float = 0.0
    count: int = 0
    published: float = 0.0
    published_count: int = 0
    ratio_total: float = 0.0
    ratio_count: int = 0
    correction: float = 1.0
    prefill_overlap: bool = False

    def add(self, total_s: float, expected: float | None = None, count: int = 1) -> None:
        self.total_s += total_s
        self.count += count
        if expected is not None and expected > 0.0:
            self.ratio_total += total_s / expected
            self.ratio_count += count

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
class _PrefillWindow:
    """Served and priced seconds of the prefill legs that ran alone, and the prefill correction."""

    served_s: float = 0.0
    priced_s: float = 0.0
    count: int = 0
    correction: float = 1.0

    def add(self, served_s: float, priced_s: float) -> None:
        self.served_s += served_s
        self.priced_s += priced_s
        self.count += 1

    def roll(
        self,
        *,
        correction_min: float,
        correction_max: float,
        correction_alpha: float,
        correction_min_samples: int,
    ) -> None:
        # An engine serves far fewer prefill legs than output tokens, so the legs of an interval
        # stay in the window until they reach the minimum count.
        if self.count < correction_min_samples or self.priced_s <= 0.0:
            return
        # A ratio of sums weights each leg by its priced time, so the long prompts, which come
        # nearest the TTFT budget, count the most.
        observed = self.served_s / self.priced_s
        bounded = max(correction_min, min(correction_max, observed))
        self.correction += correction_alpha * (bounded - self.correction)
        self.served_s = self.priced_s = 0.0
        self.count = 0


@dataclass
class _PrefillLeg:
    """Engine and profile price of a prefill leg in flight, and whether it runs alone there."""

    iid: str
    priced_s: float | None
    alone: bool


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


def _lent_spans(
    profile: Profile,
    legs: list[Request],
    start: float,
    now: float,
    *,
    warm: bool = True,
    correction: float = 1.0,
) -> list[tuple[float, float]]:
    """Spans in which a decode engine runs borrowed prefills, end to end in send order.

    The first leg runs from `start` until its predicted end or `now`, whichever is later.
    """
    # The engine prefills queued prompts in shared passes, so each later leg adds its time
    # without the curve constant, plus the queue time and what its constant exceeds the
    # largest one ahead of it.
    spans: list[tuple[float, float]] = []
    cursor = start
    before = 0.0
    for predicted in queued_prefill_ends(profile, legs, warm=warm):
        end = predicted * correction
        stop = cursor + end - before if spans else max(now, cursor + end - before)
        spans.append((cursor, stop))
        cursor, before = stop, end
    return spans


class InstanceMonitor:
    """Tracker of the requests on each engine and of observed decode and prefill timing."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        profiles: ProfileStore | None = None,
        *,
        decode_correction_min: float = 0.5,
        decode_correction_max: float = 2.0,
        decode_correction_alpha: float = 0.2,
        decode_correction_min_samples: int = 8,
        prefill_correction_min: float = 1.0,
        prefill_correction_max: float = 2.0,
        prefill_correction_alpha: float = 0.2,
        prefill_correction_min_samples: int = 8,
    ) -> None:
        self._clock = clock
        self.profiles = profiles
        self.decode_correction_min = decode_correction_min
        self.decode_correction_max = decode_correction_max
        self.decode_correction_alpha = decode_correction_alpha
        self.decode_correction_min_samples = decode_correction_min_samples
        self.prefill_correction_min = prefill_correction_min
        self.prefill_correction_max = prefill_correction_max
        self.prefill_correction_alpha = prefill_correction_alpha
        self.prefill_correction_min_samples = prefill_correction_min_samples
        self.instances: dict[str, Instance] = {}
        self.waiting: dict[str, Request] = {}
        self.on_capacity_change: Callable[[], None] = lambda: None
        self.sequence_limit: Callable[[str], int] = lambda iid: 0
        self._windows: dict[str, _Window] = {}
        self._handoffs: dict[str, _Window] = {}
        self._prefill_windows: dict[str, _PrefillWindow] = {}
        self._prefill_legs: dict[str, _PrefillLeg] = {}
        self._decode_tokens: dict[str, int] = {}
        self._decoding: dict[str, list[int]] = {}
        self._decoding_on: dict[str, str] = {}
        self._prices: dict[str, _PriceWindow] = {}
        self._last_token: dict[str, float] = {}
        self._prefilled_at: dict[str, float] = {}
        self._decode_started: set[str] = set()
        self._decode_ended: set[str] = set()
        self._untimed: dict[str, float] = {}
        self._missed_first_token: set[str] = set()
        self._cold: set[str] = set()
        self._warm_at: dict[str, float] = {}
        self._last_prefill_activity: dict[str, float] = {}
        self._lent: dict[str, list[_LentWindow]] = {}
        self._first_token_due: dict[str, tuple[str, float]] = {}
        self._calibrated: dict[str, float] = {}
        self._leg_began: dict[str, tuple[str, float]] = {}
        self._served_began: dict[str, float] = {}
        self._prefill_sent: dict[str, set[str]] = {}
        self.requests_sent: dict[str, int] = {}

    def add(self, instance: Instance) -> None:
        """Start tracking an engine."""
        now = self._clock()
        self.instances[instance.iid] = instance
        self._windows[instance.iid] = _Window()
        self._handoffs[instance.iid] = _Window()
        self._prefill_windows[instance.iid] = _PrefillWindow()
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
        for rid in [rid for rid, (on, _) in self._first_token_due.items() if on == iid]:
            del self._first_token_due[rid]
            self._calibrated.pop(rid, None)
        for rid in [rid for rid, (on, _) in self._leg_began.items() if on == iid]:
            del self._leg_began[rid]
        for rid in [rid for rid, leg in self._prefill_legs.items() if leg.iid == iid]:
            del self._prefill_legs[rid]
        self._served_began.pop(iid, None)
        for table in (
            self._warm_at,
            self._windows,
            self._handoffs,
            self._prefill_windows,
            self._prices,
            self._decode_tokens,
            self._decoding,
            self._last_prefill_activity,
            self._lent,
            self._prefill_sent,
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

    def seat_legs(self, iid: str, unattested: int = 0) -> tuple[list[Request], list[Request]]:
        """Decode legs of an engine that hold a sequence seat, and those that wait for one.

        `unattested` is the seat count of an engine with no attested limit, or 0 for no limit.
        """
        legs = list(self.instances[iid].decode.values())
        limit = self.sequence_limit(iid) or unattested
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
        """Corrected resident prefill time of an engine, without requests that wait for a seat."""
        profile = self.profiles.get(iid) if self.profiles is not None else None
        prefill = self.instances[iid].prefill
        if profile is None or not prefill:
            return 0.0
        waiting = self.seat_waiting() if waiting is None else waiting
        running = (r for r in prefill.values() if r.rid not in waiting)
        return queued_prefill_seconds(profile, running) * self.prefill_correction(iid)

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
            self._prefill_sent.get(iid, set()).discard(request.rid)
            self._prefill_legs.pop(request.rid, None)
            inst.prefill[request.rid] = request
            request.prefill_instance = iid
            if iid in self._lent:
                self._relend(iid)
            self._prefill_changed(iid)
            self._reprice(iid)
        else:
            replaced = inst.decode.get(request.rid)
            if replaced is not None:
                self._decode_tokens[iid] -= replaced.length
                self._stop_decoding(iid, replaced)
            self._share_prefill(iid, self._prefill_sent.get(iid, ()))
            inst.decode[request.rid] = request
            self._decode_tokens[iid] += request.length
            self._decode_ended.discard(request.rid)
            if 0 < self.sequence_limit(iid) < len(inst.decode):
                self._reprice_prefill(request)

    def prefill_sent(self, iid: str, rid: str) -> None:
        """Order a resident prefill behind those already sent to its engine."""
        # A request holds its prefill engine from placement, but in concurrent KV mode it can
        # wait for a decode seat before the engine receives its prompt.
        inst = self.instances.get(iid)
        if inst is None or rid not in inst.prefill:
            return
        sent = {k for k in self._prefill_sent.get(iid, ()) if k in inst.prefill and k != rid}
        order = [k for k in inst.prefill if k in sent]
        order += [rid, *(k for k in inst.prefill if k not in sent and k != rid)]
        legs = {k: inst.prefill[k] for k in order}
        inst.prefill.clear()
        inst.prefill.update(legs)
        self._prefill_sent[iid] = {*sent, rid}
        self._share_prefill(iid, sent)
        profile = self.profiles.get(iid) if self.profiles is not None else None
        leg = legs[rid]
        # A borrowed leg runs beside the lender's decode streams, which its price leaves out. A
        # leg whose decode leg waits for a sequence seat sends a prompt that waits for that seat.
        self._prefill_legs[rid] = _PrefillLeg(
            iid,
            None if profile is None or leg.borrowed else prefill_seconds(profile, leg),
            alone=not sent and not inst.decode and rid not in self.seat_waiting(),
        )
        if leg.borrowed:
            self._relend(iid)

    def _share_prefill(self, iid: str, rids: Iterable[str]) -> None:
        """Mark prefill legs in flight on an engine as sharing it with other work."""
        for rid in rids:
            leg = self._prefill_legs.get(rid)
            if leg is not None and leg.iid == iid:
                leg.alone = False

    def prefill_served(self, iid: str, rid: str, served_s: float, *, attempt: int) -> None:
        """Count a first-attempt prefill leg that ran alone on its engine toward its correction."""
        leg = self._prefill_legs.pop(rid, None)
        window = self._prefill_windows.get(iid)
        if (
            leg is None
            or window is None
            or leg.iid != iid
            or not leg.alone
            or attempt != 1
            or not leg.priced_s
        ):
            return
        window.add(served_s, leg.priced_s)

    def prefill_correction(self, iid: str) -> float:
        """Smoothed ratio of the served prefill time of an engine to its profile price."""
        window = self._prefill_windows.get(iid)
        return 1.0 if window is None else window.correction

    def first_token(self, iid: str, rid: str) -> None:
        """Record the first token of a request, which ends its prefill."""
        self._prefill_legs.pop(rid, None)
        if iid not in self.instances:
            self._prefilled_at[rid] = self._last_token[rid] = self._clock()
            return
        if self.instances[iid].prefill.pop(rid, None) is not None:
            self._prefill_sent.get(iid, set()).discard(rid)
            self._prefill_changed(iid)
            if iid in self._lent:
                self._relend(iid)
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

    def output_started(self, iid: str, rid: str) -> None:
        """Record the first output of a request and time its tokens when the stream ends."""
        self.output_token(iid, rid)
        self._untimed.setdefault(rid, self._last_token[rid])

    def output_counted(self, iid: str, rid: str, tokens: int) -> None:
        """Add the mean token interval of an ended stream that `output_started` recorded."""
        if rid not in self._untimed or rid not in self._decode_ended:
            return
        since = self._untimed.pop(rid)
        if iid in self.instances and tokens > 1:
            self._time_tokens(iid, since, self._last_token[rid], tokens - 1)

    def _time_tokens(self, iid: str, since: float, until: float, count: int = 1) -> None:
        window = self._windows[iid]
        overlap = since < self._last_prefill_activity.get(iid, float("-inf"))
        if self.instances[iid].prefill or overlap:
            window.prefill_overlap = True
        profile = self.profiles.get(iid) if self.profiles is not None else None
        requests, tokens = self._decoding[iid]
        expected = (
            profile.token_interval(tokens, requests)
            if profile is not None and profile.decode_max_requests is not None and requests
            else None
        )
        window.add(self._unpriced_gap(iid, since, until), expected, count)

    def output_token(self, iid: str, rid: str) -> None:
        """Record one output token of a request on a decode engine."""
        now = self._clock()
        if iid not in self.instances:
            self._decode_started.add(rid)
            self._last_token[rid] = now
            return
        prev = self._last_token.get(rid)
        if rid in self._untimed:
            pass
        elif prev is not None and rid in self._decode_started:
            self._time_tokens(iid, prev, now)
        elif prev is not None:
            if iid in self._cold:
                self._cold.discard(iid)
                self._warm_at[iid] = now
            elif (
                prev >= self._warm_at.get(iid, float("-inf"))
                and not self._lent_overlap(iid, prev, now)
                and now <= self._calibrated.get(rid, float("inf"))
            ):
                # Skip handoff samples skewed by lent prefill (already priced in decode_wait, and
                # KV transfers can overlap it) or by a decode slot wait (first token past the
                # calibrated limit).
                self._handoffs[iid].add(now - prev)
        if rid not in self._decode_started:
            began = self._leg_began.pop(rid, None)
            if began is not None and began[0] == iid:
                self._served_began[iid] = max(self._served_began.get(iid, -math.inf), began[1])
        if rid not in self._decode_started and iid in self._missed_first_token:
            self._missed_first_token.discard(iid)
            self.on_capacity_change()
        self._first_token_due.pop(rid, None)
        self._calibrated.pop(rid, None)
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
        if rid in self._untimed:
            self._last_token[rid] = self._clock()

    def finished(self, iid: str, rid: str) -> None:
        """Remove a finished request from an engine."""
        inst = self.instances.get(iid)
        if self._first_token_due.get(rid, (iid,))[0] == iid:
            self._first_token_due.pop(rid, None)
            self._calibrated.pop(rid, None)
        if self._leg_began.get(rid, (iid,))[0] == iid:
            self._leg_began.pop(rid, None)
        leg = self._prefill_legs.get(rid)
        if leg is not None and leg.iid == iid:
            del self._prefill_legs[rid]
        if inst is None:
            self._last_token.pop(rid, None)
            self._prefilled_at.pop(rid, None)
            self._decode_started.discard(rid)
            self._decode_ended.discard(rid)
            self._untimed.pop(rid, None)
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
        self._untimed.pop(rid, None)
        if had_prefill is not None:
            self._prefill_sent.get(iid, set()).discard(rid)
            self._prefill_changed(iid)
            if iid in self._lent:
                self._relend(iid)
            self._reprice(iid)
        self._prune_lent(iid)
        self.on_capacity_change()

    def _relend(self, iid: str) -> None:
        """Lay out the lent spans of the borrowed prefills sent to an engine and still running."""
        now = self._clock()
        windows = self._lent.get(iid, [])
        history = [w for w in windows if w.rid is None]
        active = [w for w in windows if w.rid is not None]
        sent = self._prefill_sent.get(iid, set())
        legs = [r for rid, r in self.instances[iid].prefill.items() if rid in sent and r.borrowed]
        live = {r.rid for r in legs}
        # Only the first span of a layout has surely run; the spans behind it are estimates
        # that the next layout replaces.
        if active and active[0].rid not in live and min(active[0].end, now) > active[0].start:
            history.append(_LentWindow(None, active[0].start, min(active[0].end, now)))
        profile = self.profiles.get(iid) if self.profiles is not None else None
        running: list[_LentWindow] = []
        if legs and profile is not None:
            starts = {w.rid: w.start for w in active}
            start = min(starts.get(legs[0].rid, now), now)
            spans = _lent_spans(profile, legs, start, now)
            running = [_LentWindow(r.rid, *span) for r, span in zip(legs, spans, strict=True)]
        self._lent[iid] = history + running
        self._prune_lent(iid)

    def lent_prefill_s(self, iid: str, added: Request | None = None) -> float:
        """Corrected cold-priced seconds until an engine's lent prefills (and `added`) finish."""
        inst = self.instances.get(iid)
        profile = self.profiles.get(iid) if self.profiles is not None else None
        if inst is None or profile is None:
            return 0.0
        legs = [r for r in inst.prefill.values() if r.borrowed]
        if added is not None:
            legs.append(added)
        if not legs:
            return 0.0
        now = self._clock()
        starts = {w.rid: w.start for w in self._lent.get(iid, ()) if w.rid is not None}
        start = min(starts.get(legs[0].rid, now), now)
        spans = _lent_spans(
            profile, legs, start, now, warm=False, correction=self.prefill_correction(iid)
        )
        return max(0.0, spans[-1][1] - now)

    def leg_started(
        self, iid: str, rid: str, limit_s: float | None, *, calibrated_s: float | None = None
    ) -> None:
        """Track a decode leg's start, first-token deadline and optional calibrated limit."""
        if rid not in self._decode_started:
            self._leg_began[rid] = (iid, self._clock())
        if limit_s is not None and 0 < limit_s < float("inf") and rid not in self._decode_started:
            now = self._clock()
            self._first_token_due[rid] = (iid, now + limit_s)
            if calibrated_s is not None:
                self._calibrated[rid] = now + calibrated_s

    def queued(self, iid: str, rid: str) -> bool:
        """Whether a decode leg without a first token waits behind other requests on its engine.

        Another request on the engine had a token in the last `QUEUED_PROGRESS_S`, and no leg that
        started there later has had its first token.
        """
        inst = self.instances.get(iid)
        began = self._leg_began.get(rid)
        if inst is None or began is None or began[0] != iid:
            return False
        since = max(began[1], self._clock() - QUEUED_PROGRESS_S)
        return self._served_began.get(iid, -math.inf) <= began[1] and any(
            other != rid
            and other in self._decode_started
            and self._last_token.get(other, -math.inf) >= since
            for other in inst.decode
        )

    def first_token_slack(self, iid: str) -> float:
        """Seconds left before the earliest calibrated first-token deadline on an engine."""
        now = self._clock()
        # A leg past its deadline has no slack, whether it fails or waits as queued. Ignore
        # seat-wait extensions when computing slack so lent prefill stays within the calibrated
        # limit.
        return min(
            (
                max(0.0, self._calibrated.get(rid, due) - now) if due > now else 0.0
                for rid, (on, due) in self._first_token_due.items()
                if on == iid
            ),
            default=float("inf"),
        )

    def awaiting_first_token(self, iid: str) -> int:
        """Number of decode legs on an engine that have not produced their first token."""
        inst = self.instances.get(iid)
        if inst is None:
            return 0
        return sum(1 for rid in inst.decode if rid not in self._decode_started)

    def pending_handoff_tokens(self, producer: str) -> int:
        """Prompt tokens whose KV a prefill engine holds until decode legs elsewhere pull it."""
        placed = sum(
            leg.input_len
            for iid, inst in self.instances.items()
            if iid != producer
            for rid, leg in inst.decode.items()
            if leg.prefill_instance == producer and rid not in self._decode_started
        )
        queued = sum(
            request.input_len
            for request in self.waiting.values()
            if request.phase is Phase.DECODE and request.prefill_instance == producer
        )
        return placed + queued

    def _lent_overlap(self, iid: str, since: float, until: float) -> float:
        """Seconds between two times in which an engine ran prefill lent to others."""
        return math.fsum(
            max(0.0, min(until, w.end) - max(since, w.start)) for w in self._lent.get(iid, ())
        )

    def _timed(self, iid: str) -> list[str]:
        """Return IDs of started requests on `iid` for which the monitor records token timings."""
        return [
            rid
            for rid in self.instances[iid].decode
            if rid in self._last_token and rid in self._decode_started and rid not in self._untimed
        ]

    def _prune_lent(self, iid: str) -> None:
        """Drop the ended lent spans that no running stream overlaps."""
        windows = self._lent.get(iid)
        if not windows:
            self._lent.pop(iid, None)
            return
        oldest = min(
            (
                self._untimed.get(rid, self._last_token[rid])
                for rid in self.instances[iid].decode
                if rid in self._last_token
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
        overlap = math.fsum(max(0.0, min(until, w.end) - max(since, w.start)) for w in windows)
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
        return not any(self._last_token[rid] < boundary for rid in self._timed(iid))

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

    def mean_handoff_delay(self, iids: Iterable[str]) -> float:
        """Mean handoff delay in the last closed interval."""
        windows = [self._handoffs[iid] for iid in iids]
        handoffs = sum(w.published_count for w in windows)
        return (
            math.fsum(w.published * w.published_count for w in windows) / handoffs
            if handoffs
            else 0.0
        )

    def stalled_gap(self, iid: str) -> float:
        """Longest time since the last token among the running streams of an engine."""
        now = self._clock()
        gaps = [
            self._unpriced_gap(iid, self._last_token[rid], now)
            for rid in self._timed(iid)
            if rid not in self._decode_ended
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
        for prefill in self._prefill_windows.values():
            prefill.roll(
                correction_min=self.prefill_correction_min,
                correction_max=self.prefill_correction_max,
                correction_alpha=self.prefill_correction_alpha,
                correction_min_samples=self.prefill_correction_min_samples,
            )
        for h in self._handoffs.values():
            h.published = h.total_s / h.count if h.count else 0.0
            h.published_count = h.count
            h.total_s, h.count = 0.0, 0
        for p in self._prices.values():
            p.roll(now)
        for iid in list(self._lent):
            self._prune_lent(iid)
