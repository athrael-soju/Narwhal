"""Decode drift windows and health verdicts for each engine."""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Callable, Collection
from dataclasses import dataclass, field

log = logging.getLogger("narwhal.health")


@dataclass
class _EngineDrift:
    residuals: deque[float] = field(default_factory=lambda: deque(maxlen=4096))
    window_since: float = 0.0
    score: float | None = None
    over: int = 0
    under: int = 0
    on_probation: bool = False
    baseline: float | None = None
    undersampled_windows: int = 0
    scored_windows: int = 0
    last_scored_at: float | None = None
    prefill_paused: bool = False
    prefill_pauses: int = 0


_BASELINE_ALPHA = 0.25


class DriftTracker:
    """Decode drift tracker with a health verdict for each engine."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        window_s: float = 30.0,
        band: float = 2.0,
        min_samples: int = 3,
        probation_windows: int = 3,
        evict_windows: int = 5,
        recovery_windows: int = 3,
        penalty_s: float = 1.5,
        relative_band: float = 1.5,
    ) -> None:
        self._clock = clock
        self.window_s = window_s
        self.band = band
        self.min_samples = min_samples
        self.probation_windows = probation_windows
        self.evict_windows = evict_windows
        self.recovery_windows = recovery_windows
        self.penalty_s = penalty_s
        self.relative_band = relative_band
        self._engines: dict[str, _EngineDrift] = {}

    def note(self, iid: str, residual: float) -> None:
        """Record one decode residual for an engine."""
        engine = self._engines.get(iid)
        if engine is None:
            engine = _EngineDrift(window_since=self._clock())
            self._engines[iid] = engine
        if engine.prefill_paused:
            engine.window_since = self._clock()
            engine.prefill_paused = False
        engine.residuals.append(residual)

    def pause_for_prefill(self, iid: str) -> None:
        """Start a new drift window for an engine that takes prefill work."""
        engine = self._engines.setdefault(iid, _EngineDrift(window_since=self._clock()))
        if not engine.prefill_paused:
            engine.prefill_pauses += 1
        engine.prefill_paused = True
        engine.residuals.clear()
        engine.window_since = self._clock()
        engine.over = engine.under = 0

    def probation_set(self) -> set[str]:
        """Engines on probation."""
        return {iid for iid, e in self._engines.items() if e.on_probation}

    def end_probation(self, iid: str) -> None:
        """Take an engine without decode work off probation."""
        engine = self._engines.get(iid)
        if engine is not None and engine.on_probation:
            engine.on_probation = False
            engine.over = engine.under = 0
            log.info("health: %s left probation in the prefill role", iid)

    def evicted(self, iid: str) -> None:
        """Forget the drift history of an evicted engine."""
        self._engines.pop(iid, None)

    def score(self, iid: str) -> float | None:
        """Latest mean residual of an engine."""
        engine = self._engines.get(iid)
        return engine.score if engine else None

    def window_stats(self) -> dict[str, dict[str, float | int | None]]:
        """Drift window counts and pause state of each engine."""
        now = self._clock()
        return {
            iid: {
                "scored": e.scored_windows,
                "undersampled": e.undersampled_windows,
                "last_scored_s_ago": (
                    now - e.last_scored_at if e.last_scored_at is not None else None
                ),
                "prefill_paused": e.prefill_paused,
                "prefill_pauses": e.prefill_pauses,
            }
            for iid, e in self._engines.items()
        }

    def tick(self, ejected: Collection[str] = ()) -> list[tuple[str, str]]:
        """Close the drift windows that are due and compare engines in service."""
        now = self._clock()
        scored: dict[str, float] = {}
        for iid, e in self._engines.items():
            if now - e.window_since < self.window_s:
                continue
            e.window_since = now
            if len(e.residuals) < self.min_samples:
                if e.residuals:
                    e.undersampled_windows += 1
                    e.residuals.clear()
                continue
            e.score = sum(e.residuals) / len(e.residuals)
            e.residuals.clear()
            e.scored_windows += 1
            e.last_scored_at = now
            scored[iid] = e.score
        # The windows of two engines can close on different ticks.
        recent = {
            iid: e.score
            for iid, e in self._engines.items()
            if iid not in ejected
            and e.score is not None
            and e.last_scored_at is not None
            and now - e.last_scored_at < 2 * self.window_s
        }
        quorum_size = len(recent)

        verdicts: list[tuple[str, str]] = []
        for iid, score in scored.items():
            e = self._engines[iid]
            personal_band = self.band * max(e.baseline or 1.0, 1.0)
            past_band = score > personal_band
            others_over = 0
            for other_id, other_score in recent.items():
                if other_id == iid:
                    continue
                other = self._engines[other_id]
                if other_score > self.band * max(other.baseline or 1.0, 1.0):
                    others_over += 1
            if self.relative_band <= 0:
                majority_veto = False
            else:
                majority_veto = quorum_size >= 3 and others_over * 2 >= quorum_size - 1
                if majority_veto:
                    others = sorted(v for k, v in recent.items() if k != iid)
                    median_peer = others[len(others) // 2]
                    if median_peer > 0 and score > self.relative_band * median_peer:
                        majority_veto = False
            if e.baseline is None:
                peers = sorted(
                    b
                    for other_id in recent
                    if other_id != iid and (b := self._engines[other_id].baseline) is not None
                )
                e.baseline = peers[len(peers) // 2] if peers else max(score, 1.0)
            elif not e.on_probation and not past_band:
                e.baseline = _BASELINE_ALPHA * score + (1 - _BASELINE_ALPHA) * e.baseline
            if past_band and not majority_veto:
                e.over += 1
                e.under = 0
                if e.on_probation and e.over >= self.evict_windows:
                    log.warning(
                        "health: evict %s - drift %.1fx over its own %.1fx band, %d windows",
                        iid,
                        score,
                        personal_band,
                        e.over,
                    )
                    verdicts.append(("evict", iid))
                elif not e.on_probation and e.over >= self.probation_windows:
                    log.warning(
                        "health: probation %s - drift %.1fx over its own %.1fx band, %d windows",
                        iid,
                        score,
                        personal_band,
                        e.over,
                    )
                    e.on_probation = True
                    verdicts.append(("probation", iid))
            else:
                if past_band:
                    continue
                e.over = 0
                e.under += 1
                if e.on_probation and e.under >= self.recovery_windows:
                    log.info(
                        "health: %s recovered - %.1fx within its own %.1fx band for %d windows",
                        iid,
                        score,
                        personal_band,
                        e.under,
                    )
                    e.on_probation = False
                    e.over = 0
                    verdicts.append(("recover", iid))
        return verdicts
