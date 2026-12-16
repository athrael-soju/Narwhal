"""SLO attainment of trace replays and the highest offered rate that meets it."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from tools.measurement.rows import client_row
from tools.measurement.trace_convert import mean_rate, read_arrivals

DEFAULT_SHARE = 0.9
DEFAULT_RECORDS = "{point_dir}/aiperf/profile_export.jsonl"
UNITS = {"ns": 1e-9, "us": 1e-6, "ms": 1e-3, "s": 1.0}


def trace_rate(path: Path) -> dict[str, Any]:
    """Request count, replay span, offered rate and digest of a mooncake trace file."""
    stamps = [arrival.at_s for arrival in read_arrivals(path, "mooncake")]
    span = max(stamps) - min(stamps) if stamps else 0.0
    rate = mean_rate(len(stamps), span)
    if rate is None:
        raise ValueError(f"{path} needs at least two requests at different times")
    return {
        "requests": len(stamps),
        "replay_span_s": span,
        "offered_rps": rate,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def _seconds(metrics: Mapping[str, Any], tag: str) -> float | None:
    raw = metrics.get(tag)
    if not isinstance(raw, dict):
        return None
    value = raw.get("value")
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    unit = raw.get("unit")
    if unit not in UNITS:
        raise ValueError(f"{tag} has unit {unit!r}, not one of {', '.join(UNITS)}")
    return float(value) * UNITS[unit]


def _tokens(metrics: Mapping[str, Any]) -> float | None:
    for tag in ("output_sequence_length", "output_token_count"):
        raw = metrics.get(tag)
        value = raw.get("value") if isinstance(raw, dict) else None
        if isinstance(value, int | float) and not isinstance(value, bool):
            return float(value)
    return None


def within_slo(row: Mapping[str, Any], ttft_s: float, tpot_s: float) -> bool:
    """Whether a request completed within the TTFT and TPOT targets."""
    if client_row(dict(row))["outcome"] != "completed":
        return False
    metrics = row.get("metrics") or {}
    ttft = _seconds(metrics, "time_to_first_token")
    if ttft is None or ttft > ttft_s:
        return False
    tpot = _seconds(metrics, "inter_token_latency")
    if tpot is not None:
        return tpot <= tpot_s
    tokens = _tokens(metrics)
    return tokens == 1


def measured_records(path: Path) -> Iterator[tuple[int, dict[str, Any]]]:
    """Line number and AIPerf record of each measured request in a records file."""
    with path.open(encoding="utf-8") as stream:
        for line, text in enumerate(stream, 1):
            if not text.strip():
                continue
            try:
                row = json.loads(text)
            except ValueError as exc:
                raise ValueError(f"{path}:{line}: {exc}") from exc
            if (
                not isinstance(row, dict)
                or not isinstance(row.get("metadata"), dict)
                or not isinstance(row.get("metrics"), dict)
                or not isinstance(row.get("error") or {}, dict)
            ):
                raise ValueError(f"{path}:{line}: not an AIPerf record")
            if row["metadata"].get("benchmark_phase") != "warmup":
                yield line, row


def score(path: Path, offered: int, ttft_s: float, tpot_s: float, share: float) -> dict[str, Any]:
    """Share of a trace's offered requests served within the SLO at one point."""
    recorded = passed = completed = timed = 0
    for line, row in measured_records(path):
        try:
            recorded += 1
            if client_row(dict(row))["outcome"] == "completed":
                completed += 1
                timed += _seconds(row["metrics"], "time_to_first_token") is not None
            passed += within_slo(row, ttft_s, tpot_s)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise ValueError(f"{path}:{line}: {exc}") from exc
    if recorded > offered:
        raise ValueError(f"{path} holds {recorded} records for a trace of {offered} requests")
    if completed and not timed:
        raise ValueError(
            f"{path}: no completed record has time_to_first_token; run AIPerf with --streaming"
        )
    attainment = passed / offered
    return {
        "offered": offered,
        "recorded": recorded,
        "within_slo": passed,
        "attainment": attainment,
        "met": attainment >= share,
    }


def highest_rates(points: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Highest offered rate of each trace that meets the attainment share, as do all lower rates."""
    traces: dict[str, list[Mapping[str, Any]]] = {}
    for point in points:
        traces.setdefault(point["trace"], []).append(point)
    report = {}
    for name, scored in traces.items():
        ordered = sorted(
            scored,
            key=lambda point: (point["attainment"]["offered_rps"], point["attainment"]["met"]),
        )
        first_miss = next(
            (i for i, point in enumerate(ordered) if not point["attainment"]["met"]),
            len(ordered),
        )
        passing = [point for point in ordered[:first_miss] if point["attainment"]["met"]]
        best = passing[-1] if passing else None
        report[name] = {
            "highest_rps": None if best is None else best["attainment"]["offered_rps"],
            "highest_point": None if best is None else best["id"],
            "monotone": not any(point["attainment"]["met"] for point in ordered[first_miss:]),
            "points": [
                {
                    "id": point["id"],
                    "offered_rps": point["attainment"]["offered_rps"],
                    "attainment": point["attainment"]["attainment"],
                    "met": point["attainment"]["met"],
                }
                for point in ordered
            ],
        }
    return report
