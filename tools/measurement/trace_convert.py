"""Conversion of public LLM inference traces to mooncake_trace files for timestamped replay."""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

DESCRIPTION = (
    "Convert a public LLM inference trace to a mooncake_trace file for timestamped replay and "
    "print the conversion summary as JSON."
)

FORMATS = ("azure", "burstgpt", "mooncake")
COLUMNS = {
    "azure": ("TIMESTAMP", "ContextTokens", "GeneratedTokens"),
    "burstgpt": ("Timestamp", "Request tokens", "Response tokens"),
}


@dataclass(frozen=True, slots=True)
class Arrival:
    """One trace request with its arrival time, token lengths and optional hash IDs."""

    at_s: float
    input_length: int
    output_length: int
    hash_ids: tuple[int, ...] | None = None


@dataclass(frozen=True)
class Conversion:
    """Request counts and time spans of one converted trace."""

    requests: int
    skipped: int
    source_span_s: float
    replay_span_s: float

    def offered_rps(self) -> float | None:
        """Mean offered rate of the replay in requests per second."""
        return mean_rate(self.requests, self.replay_span_s)


def mean_rate(requests: int, span_s: float) -> float | None:
    """Mean request rate over a span, or None for fewer than two requests or an empty span."""
    if requests < 2 or span_s <= 0:
        return None
    return (requests - 1) / span_s


def _count(value: object, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int | str):
        raise ValueError(f"{where}: token count must be an integer")
    try:
        count = int(value)
    except ValueError as exc:
        raise ValueError(f"{where}: token count must be an integer") from exc
    if count < 0:
        raise ValueError(f"{where}: token count must not be negative")
    return count


def _csv_rows(path: Path, kind: str) -> Iterator[Arrival]:
    time_key, input_key, output_key = COLUMNS[kind]
    origin: datetime | None = None
    with path.open(newline="", encoding="utf-8") as stream:
        reader = csv.DictReader(stream)
        missing = [key for key in COLUMNS[kind] if key not in (reader.fieldnames or ())]
        if missing:
            raise ValueError(f"{path}: missing {kind} columns: {', '.join(missing)}")
        for line, row in enumerate(reader, 2):
            where = f"{path}:{line}"
            raw = row[time_key]
            try:
                if kind == "azure":
                    stamp = datetime.fromisoformat(raw)
                    origin = origin or stamp
                    at_s = (stamp - origin).total_seconds()
                else:
                    at_s = float(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{where}: unreadable timestamp {raw!r}") from exc
            if not math.isfinite(at_s):
                raise ValueError(f"{where}: unreadable timestamp {raw!r}")
            yield Arrival(at_s, _count(row[input_key], where), _count(row[output_key], where))


def _mooncake_rows(path: Path) -> Iterator[Arrival]:
    with path.open(encoding="utf-8") as stream:
        for line, text in enumerate(stream, 1):
            if not text.strip():
                continue
            where = f"{path}:{line}"
            try:
                row = json.loads(text)
                stamp = row["timestamp"]
                if isinstance(stamp, bool) or not isinstance(stamp, int | float):
                    raise TypeError
                hash_ids = row.get("hash_ids")
                if hash_ids is not None and (
                    not isinstance(hash_ids, list)
                    or any(isinstance(h, bool) or not isinstance(h, int) for h in hash_ids)
                ):
                    raise TypeError
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                raise ValueError(f"{where}: not a mooncake_trace record") from exc
            if not math.isfinite(stamp):
                raise ValueError(f"{where}: unreadable timestamp {stamp!r}")
            yield Arrival(
                stamp / 1000,
                _count(row.get("input_length"), where),
                _count(row.get("output_length"), where),
                None if hash_ids is None else tuple(hash_ids),
            )


def read_arrivals(path: Path, kind: str) -> Iterator[Arrival]:
    """Requests of a trace file in the Azure, BurstGPT or mooncake format."""
    if kind == "mooncake":
        return _mooncake_rows(path)
    if kind in COLUMNS:
        return _csv_rows(path, kind)
    raise ValueError(f"format must be one of {', '.join(FORMATS)}")


def convert(
    arrivals: Iterator[Arrival],
    time_scale: float = 1.0,
    start_s: float = 0.0,
    duration_s: float | None = None,
    max_total_tokens: int | None = None,
) -> tuple[list[dict], Conversion]:
    """Clip, filter and rescale arrivals into mooncake_trace records with a conversion summary."""
    if not (math.isfinite(time_scale) and time_scale > 0):
        raise ValueError("time scale must be finite and positive")
    if not (math.isfinite(start_s) and start_s >= 0):
        raise ValueError("start must be a non-negative number of seconds")
    if duration_s is not None and not (math.isfinite(duration_s) and duration_s > 0):
        raise ValueError("duration must be a positive number of seconds")
    if max_total_tokens is not None and max_total_tokens < 2:
        raise ValueError("max total tokens must be at least 2")
    rows = list(arrivals)
    origin = min((arrival.at_s for arrival in rows), default=0.0)
    kept: list[Arrival] = []
    skipped = 0
    for arrival in rows:
        offset = arrival.at_s - origin
        if offset < start_s or (duration_s is not None and offset >= start_s + duration_s):
            continue
        if (
            arrival.input_length < 1
            or arrival.output_length < 1
            or (
                max_total_tokens is not None
                and arrival.input_length + arrival.output_length > max_total_tokens
            )
        ):
            skipped += 1
            continue
        kept.append(arrival)
    kept.sort(key=lambda arrival: arrival.at_s)
    if not kept:
        raise ValueError("the clip holds no request with input and output tokens")
    first = kept[0].at_s
    records = []
    for arrival in kept:
        record: dict = {
            "timestamp": round((arrival.at_s - first) * 1000 / time_scale, 3),
            "input_length": arrival.input_length,
            "output_length": arrival.output_length,
        }
        if arrival.hash_ids is not None:
            record["hash_ids"] = list(arrival.hash_ids)
        records.append(record)
    source_span = kept[-1].at_s - first
    return records, Conversion(len(records), skipped, source_span, source_span / time_scale)


def write_trace(path: Path, records: list[dict]) -> None:
    """Write the records to a new owner-only JSONL file."""
    with open(
        path, "x", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, 0o600)
    ) as stream:
        for record in records:
            stream.write(json.dumps(record, separators=(",", ":")) + "\n")


def main(argv: list[str] | None = None) -> int:
    """Convert one trace file and print the conversion summary as JSON."""
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument("--format", required=True, choices=FORMATS, help="source trace format")
    parser.add_argument("--input", required=True, type=Path, help="source trace file")
    parser.add_argument(
        "--out", required=True, type=Path, help="mooncake_trace JSONL file to write. Must not exist"
    )
    parser.add_argument(
        "--time-scale",
        type=float,
        default=1.0,
        help="factor that divides every arrival gap and multiplies the offered rate "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "--start-s",
        type=float,
        default=0.0,
        help="clip start in source seconds after the earliest request (default: %(default)s)",
    )
    parser.add_argument(
        "--duration-s",
        type=float,
        help="clip length in source seconds (default: to the end of the trace)",
    )
    parser.add_argument(
        "--max-total-tokens",
        type=int,
        help="highest sum of input and output tokens of a request. Requests above it are skipped",
    )
    args = parser.parse_args(argv)
    try:
        records, result = convert(
            read_arrivals(args.input, args.format),
            args.time_scale,
            args.start_s,
            args.duration_s,
            args.max_total_tokens,
        )
        write_trace(args.out, records)
    except (OSError, ValueError) as error:
        print(f"Conversion failed: {error}", file=sys.stderr)
        return 1
    rate = result.offered_rps()
    print(
        json.dumps(
            {
                "requests": result.requests,
                "skipped": result.skipped,
                "source_span_s": round(result.source_span_s, 3),
                "replay_span_s": round(result.replay_span_s, 3),
                "offered_rps": None if rate is None else round(rate, 4),
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
