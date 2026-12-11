"""Least-squares fits of prefill and decode latency samples."""

from __future__ import annotations

import math
import statistics
from collections.abc import Callable, Sequence

MAX_PREFILL_FIT_MAPE = 0.20
MAX_PREFILL_POINT_ERROR = 0.50
MAX_CACHED_CV_MAPE = 0.20
SPLIT_REGIME_LENGTHS = 2
SPLIT_MIN_LENGTHS = 6
SPLIT_ERROR_RATIO = 0.5


def _solve(a: list[list[float]], b: list[float]) -> list[float]:
    """Solution of a linear system by Gauss-Jordan elimination."""
    n = len(b)
    m = [[*row, rhs] for row, rhs in zip(a, b, strict=True)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[pivot][col]) < 1e-12:
            raise ValueError("singular system: profiling samples are degenerate")
        m[col], m[pivot] = m[pivot], m[col]
        for r in range(n):
            if r == col:
                continue
            f = m[r][col] / m[col][col]
            for c in range(col, n + 1):
                m[r][c] -= f * m[col][c]
    return [m[i][n] / m[i][i] for i in range(n)]


def fit_quadratic(samples: list[tuple[float, float]]) -> tuple[float, float, float]:
    """Nonnegative quadratic coefficients fitted to prefill time by input length."""
    if len(samples) < 3:
        raise ValueError("a quadratic needs at least three samples")
    if any(not math.isfinite(v) or v < 0 for sample in samples for v in sample):
        raise ValueError("prefill samples must be finite and nonnegative")
    if len({x for x, _ in samples}) < 3:
        raise ValueError("singular system: profiling needs three distinct input lengths")
    scale = max(x for x, _ in samples)
    scaled = [(x / scale, y) for x, y in samples]
    sx = [sum(x**p for x, _ in scaled) for p in range(5)]
    sy = [sum(y * x**p for x, y in scaled) for p in range(3)]
    gram = [
        [sx[4], sx[3], sx[2]],
        [sx[3], sx[2], sx[1]],
        [sx[2], sx[1], sx[0]],
    ]
    rhs = [sy[2], sy[1], sy[0]]
    best = [0.0, 0.0, 0.0]
    best_error = sum(y * y for _, y in scaled)
    for mask in range(1, 8):
        active = [bool(mask & (1 << i)) for i in range(3)]
        matrix = [
            [gram[i][j] if active[i] and active[j] else float(i == j) for j in range(3)]
            for i in range(3)
        ]
        try:
            coefficients = _solve(matrix, [rhs[i] if active[i] else 0.0 for i in range(3)])
        except ValueError:
            continue
        if any(value < 0 for value in coefficients):
            continue
        a, b, c = coefficients
        error = sum((a * x * x + b * x + c - y) ** 2 for x, y in scaled)
        if error < best_error:
            best, best_error = coefficients, error
    a, b, c = best
    return a / scale / scale, b / scale, c


def splits_prefill(length: float, block_tokens: int | None) -> bool:
    """Whether a prompt longer than one block ends inside a block."""
    return block_tokens is not None and length > block_tokens and length % block_tokens != 0


def split_step(tokens: float, split: float | None, block_tokens: int | None) -> float:
    """Extra prefill time of a prompt that ends inside a block, or zero."""
    return split if split is not None and splits_prefill(tokens, block_tokens) else 0.0


def relative_error(predicted: float, observed: float) -> float:
    """Absolute error of a prediction as a fraction of the observed value."""
    return abs(predicted - observed) / max(observed, 1e-9)


def fit_prefill_samples(
    samples: list[tuple[float, float]],
    block_tokens: int | None = None,
) -> tuple[tuple[float, float, float, float | None], list[tuple[float, float]], float]:
    """Cold prefill fit of the median time at each length, with its points and mean error."""
    if any(not math.isfinite(value) or value < 0 for sample in samples for value in sample):
        raise ValueError("prefill samples must be finite and nonnegative")
    groups: dict[float, list[float]] = {}
    for length, elapsed in samples:
        groups.setdefault(length, []).append(elapsed)
    representatives = [
        (length, statistics.median(times)) for length, times in sorted(groups.items())
    ]
    flags = [splits_prefill(length, block_tokens) for length, _ in representatives]

    def point_errors(a: float, b: float, c: float, step: float) -> list[float]:
        return [
            relative_error(a * length * length + b * length + c + step * flag, elapsed)
            for (length, elapsed), flag in zip(representatives, flags, strict=True)
        ]

    a, b, c = fit_quadratic(representatives)
    split: float | None = None
    errors = point_errors(a, b, c, 0.0)
    if (
        len(representatives) >= SPLIT_MIN_LENGTHS
        and flags.count(True) >= SPLIT_REGIME_LENGTHS
        and flags.count(False) >= SPLIT_REGIME_LENGTHS
    ):
        split_rows = [
            (x * x, x, 1.0, float(flag))
            for (x, _), flag in zip(representatives, flags, strict=True)
        ]
        sa, sb, sc, step = _nonnegative_fit(split_rows, [y for _, y in representatives])
        stepped = point_errors(sa, sb, sc, step)
        if statistics.mean(stepped) < SPLIT_ERROR_RATIO * statistics.mean(errors):
            a, b, c, split, errors = sa, sb, sc, step, stepped
    mape = statistics.mean(errors)
    if mape > MAX_PREFILL_FIT_MAPE or max(errors) > MAX_PREFILL_POINT_ERROR:
        raise ValueError(
            f"prefill median fit error {mape:.1%}, worst point {max(errors):.1%}; "
            "inspect the retained per-length measurements before using this profile"
        )
    return (a, b, c, split), representatives, mape


def fit_decode_plane(samples: list[tuple[float, float, float]]) -> tuple[float, float, float]:
    """KV slope, request slope and intercept fitted to token intervals by decode batch."""
    if len(samples) < 3:
        raise ValueError("a decode plane needs at least three samples")
    if any(not math.isfinite(v) or v <= 0 for row in samples for v in row):
        raise ValueError("decode samples must be finite and positive")
    r_scale = max(row[0] for row in samples)
    k_scale = max(row[1] for row in samples)
    rows = [(r / r_scale, k / k_scale, 1.0) for r, k, _ in samples]
    ys = [y for _, _, y in samples]
    gram = [[sum(row[i] * row[j] for row in rows) for j in range(3)] for i in range(3)]
    rhs = [sum(row[i] * y for row, y in zip(rows, ys, strict=True)) for i in range(3)]
    _solve(gram, rhs)
    request_slope, kv_slope, intercept = _nonnegative_fit(rows, ys)
    return kv_slope / k_scale, request_slope / r_scale, intercept


def decode_mape(
    samples: list[tuple[float, float, float]],
    coefficients: tuple[float, float, float],
) -> float:
    """Mean relative error of a decode fit over the samples."""
    kv_slope, request_slope, intercept = coefficients
    errors = []
    for requests, kv_tokens, observed in samples:
        predicted = request_slope * requests + kv_slope * kv_tokens + intercept
        errors.append(relative_error(predicted, observed))
    return sum(errors) / len(errors) if errors else 0.0


def decode_cross_validation_mape(samples: list[tuple[float, float, float]]) -> float | None:
    """Mean leave-one-out error of the decode fit, or None with too few samples."""
    if len(samples) < 4:
        return None
    errors = []
    for index, sample in enumerate(samples):
        training = samples[:index] + samples[index + 1 :]
        try:
            coefficients = fit_decode_plane(training)
        except ValueError:
            return None
        errors.append(decode_mape([sample], coefficients))
    return sum(errors) / len(errors)


def prefill_share(stall_s: float, decode_s: float) -> float:
    """Fraction of an engine's time spent in prefill stalls."""
    return stall_s / (stall_s + decode_s) if stall_s > 0 else 0.0


def fit_prefill_slowdown(runs: Sequence[tuple[float, float, float]]) -> tuple[float, float]:
    """Slope of the decode slowdown against prefill over decode time, with the largest share."""
    if any(not math.isfinite(v) for run in runs for v in run):
        raise ValueError("prefill share runs must be finite")
    if any(stall < 0 or window <= 0 or interval <= 0 for stall, window, interval in runs):
        raise ValueError(
            "prefill share runs need a nonnegative stall and a positive window and interval"
        )
    if not runs or runs[0][0] != 0 or all(stall == 0 for stall, _, _ in runs):
        raise ValueError("a prefill slowdown fit needs a first run without stall and one with it")
    base = runs[0][2]
    shares = [
        (prefill_share(stall, window * base / interval), interval)
        for stall, window, interval in runs
    ]
    loaded = [(share / (1 - share), interval) for share, interval in shares if share > 0]
    slope = sum(x * (interval / base - 1) for x, interval in loaded) / sum(x * x for x, _ in loaded)
    return max(0.0, slope), max(share for share, _ in shares)


def fit_prefill_queue(
    samples: Sequence[tuple[float, float, float]],
    prefill_time: Callable[[int], float],
    constant: float,
) -> tuple[float, float]:
    """Seconds per token and per prompt that each prompt after the first adds to a queue.

    Each sample is the prompt count, the mean prompt length and the time until the last of that
    many concurrent prompts finished. `prefill_time` and `constant` are the cold curve and its
    constant. The added time is past the prompt's time without the constant. With one length,
    all of it counts per token.
    """
    if not samples:
        raise ValueError("a prefill queue fit needs at least one burst")
    by_length: dict[float, list[float]] = {}
    for count, tokens, elapsed in samples:
        if not all(math.isfinite(value) for value in (count, tokens, elapsed)):
            raise ValueError("prefill queue samples must be finite")
        if count < 2 or tokens < 1 or elapsed <= 0:
            raise ValueError("a prefill queue burst needs two prompts and a positive time")
        alone = prefill_time(round(tokens))
        batched = max(0.0, alone - constant)
        by_length.setdefault(tokens, []).append((elapsed - alone) / (count - 1) - batched)
    points = sorted((tokens, statistics.median(added)) for tokens, added in by_length.items())
    if len(points) == 1:
        tokens, added = points[0]
        return max(0.0, added) / tokens, 0.0
    per_token, per_prompt = _nonnegative_fit(
        [[tokens, 1.0] for tokens, _ in points], [added for _, added in points]
    )
    return per_token, per_prompt


def _nonnegative_fit(rows: Sequence[Sequence[float]], ys: Sequence[float]) -> list[float]:
    """Least-squares weights constrained to be nonnegative."""
    n = len(rows[0])
    scales = [max(abs(row[i]) for row in rows) or 1.0 for i in range(n)]
    scaled = [[row[i] / scales[i] for i in range(n)] for row in rows]
    gram = [[sum(r[i] * r[j] for r in scaled) for j in range(n)] for i in range(n)]
    rhs = [sum(r[i] * y for r, y in zip(scaled, ys, strict=True)) for i in range(n)]
    best = [0.0] * n
    best_error = sum(y * y for y in ys)
    for mask in range(1, 1 << n):
        active = [bool(mask & (1 << i)) for i in range(n)]
        matrix = [
            [gram[i][j] if active[i] and active[j] else float(i == j) for j in range(n)]
            for i in range(n)
        ]
        try:
            weights = _solve(matrix, [rhs[i] if active[i] else 0.0 for i in range(n)])
        except ValueError:
            continue
        if any(value < 0 for value in weights):
            continue
        error = sum(
            (sum(w * v for w, v in zip(weights, r, strict=True)) - y) ** 2
            for r, y in zip(scaled, ys, strict=True)
        )
        if error < best_error:
            best, best_error = weights, error
    return [w / s for w, s in zip(best, scales, strict=True)]


def cached_features(prefix: float, suffix: float) -> tuple[float, float, float, float]:
    """Regression features of a warm prefill with a cached prefix and an uncached suffix."""
    return (2 * prefix * suffix + suffix * suffix, suffix, 1.0, prefix)


CACHED_FIT_MIN_CASES = len(cached_features(1.0, 1.0)) + 1


def cached_fit_possible(cases: Sequence[tuple[float, float]]) -> bool:
    """Whether the prefix and suffix cases are enough for a warm prefill fit."""
    distinct = set(cases)
    return (
        len({p for p, _ in distinct}) >= 2
        and len({s for _, s in distinct}) >= 2
        and len(distinct) >= CACHED_FIT_MIN_CASES
    )


def _fit_cached_groups(
    groups: list[tuple[float, float, float]],
) -> tuple[float, float, float, float]:
    a, b, c, d = _nonnegative_fit(
        [cached_features(p, s) for p, s, _ in groups], [y for _, _, y in groups]
    )
    return a, b, c, d


def fit_cached_prefill(
    samples: list[tuple[float, float, float]],
    split: float | None = None,
    block_tokens: int | None = None,
) -> tuple[tuple[float, float, float, float], list[tuple[float, float, float]], float]:
    """Warm prefill fit of the median time of each case, with its cases and held-out error."""
    if any(not math.isfinite(v) or v < 0 for sample in samples for v in sample):
        raise ValueError("cached prefill samples must be finite and nonnegative")
    grouped: dict[tuple[float, float], list[float]] = {}
    for prefix, suffix, elapsed in samples:
        if prefix <= 0 or suffix <= 0:
            raise ValueError("cached prefill samples need a cached prefix and an uncached suffix")
        grouped.setdefault((prefix, suffix), []).append(elapsed)
    groups = [(p, s, statistics.median(times)) for (p, s), times in sorted(grouped.items())]
    if not cached_fit_possible([(p, s) for p, s, _ in groups]):
        raise ValueError(
            "a cached prefill fit needs two prefix lengths, two suffix lengths and five cases"
        )
    stepless = [(p, s, y - split_step(s, split, block_tokens)) for p, s, y in groups]
    coefficients = _fit_cached_groups(stepless)
    errors = []
    for index, (prefix, suffix, observed) in enumerate(groups):
        weights = _fit_cached_groups(stepless[:index] + stepless[index + 1 :])
        predicted = split_step(suffix, split, block_tokens) + sum(
            w * f for w, f in zip(weights, cached_features(prefix, suffix), strict=True)
        )
        errors.append(relative_error(predicted, observed))
    cv_mape = sum(errors) / len(errors)
    if cv_mape > MAX_CACHED_CV_MAPE:
        raise ValueError(
            f"warm prefill held-out error {cv_mape:.1%} exceeds {MAX_CACHED_CV_MAPE:.0%}"
        )
    return coefficients, groups, cv_mape
