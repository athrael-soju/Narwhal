"""Tests for the prefill, decode, slowdown and warm prefill fits."""

from __future__ import annotations

import math

import pytest

from narwhal.profiling.fitting import (
    MAX_CACHED_CV_MAPE,
    cached_features,
    cached_fit_possible,
    decode_cross_validation_mape,
    decode_mape,
    fit_cached_prefill,
    fit_decode_plane,
    fit_prefill_queue,
    fit_prefill_samples,
    fit_prefill_slowdown,
    fit_quadratic,
    prefill_share,
)


def quadratic(a: float, b: float, c: float, lengths: list[int]) -> list[tuple[float, float]]:
    """Exact samples of a quadratic at the given lengths."""
    return [(float(x), a * x * x + b * x + c) for x in lengths]


def test_fit_quadratic_recovers_exact_coefficients():
    a, b, c = fit_quadratic(quadratic(1e-8, 1e-4, 0.01, [100, 1000, 4000, 8000]))
    assert (a, b, c) == pytest.approx((1e-8, 1e-4, 0.01), rel=1e-6)


def test_fit_quadratic_keeps_every_coefficient_nonnegative():
    samples = [(100.0, 1.0), (200.0, 0.8), (300.0, 0.6), (400.0, 0.5)]
    assert all(value >= 0 for value in fit_quadratic(samples))


@pytest.mark.parametrize(
    ("samples", "message"),
    [
        ([(1.0, 1.0), (2.0, 2.0)], "three samples"),
        ([(1.0, 1.0), (2.0, -1.0), (3.0, 3.0)], "nonnegative"),
        ([(1.0, 1.0), (2.0, math.nan), (3.0, 3.0)], "finite"),
        ([(1.0, 1.0), (1.0, 2.0), (2.0, 3.0)], "three distinct input lengths"),
    ],
    ids=["too-few", "negative", "nan", "two-lengths"],
)
def test_fit_quadratic_rejects_unusable_samples(samples, message):
    with pytest.raises(ValueError, match=message):
        fit_quadratic(samples)


def test_fit_prefill_samples_fits_the_median_of_each_length():
    exact = quadratic(1e-8, 1e-4, 0.01, [256, 1024, 4096])
    samples = [*exact, *exact, *[(x, y * 5) for x, y in exact]]

    (a, b, c, split), points, mape = fit_prefill_samples(samples)

    assert (a, b, c) == pytest.approx((1e-8, 1e-4, 0.01), rel=1e-6)
    assert split is None
    assert points == exact
    assert mape == pytest.approx(0.0, abs=1e-9)


def test_fit_prefill_samples_fits_a_split_step_when_it_halves_the_error():
    lengths = [64, 96, 128, 160, 192, 256]
    samples = [(x, y + (0.05 if x % 64 else 0.0)) for x, y in quadratic(0, 1e-4, 0.01, lengths)]

    (_, _, _, split), _, mape = fit_prefill_samples(samples, block_tokens=64)

    assert split == pytest.approx(0.05, rel=1e-6)
    assert mape == pytest.approx(0.0, abs=1e-9)


def test_fit_prefill_samples_keeps_the_plain_curve_without_a_step_in_the_data():
    samples = quadratic(1e-8, 1e-4, 0.01, [64, 96, 128, 160, 192, 256])
    (_, _, _, split), _, _ = fit_prefill_samples(samples, block_tokens=64)
    assert split is None


def test_fit_prefill_samples_rejects_a_poor_fit():
    samples = [(100.0, 1.0), (200.0, 0.01), (300.0, 1.0), (400.0, 0.01)]
    with pytest.raises(ValueError, match="prefill median fit error"):
        fit_prefill_samples(samples)


def test_fit_prefill_samples_rejects_a_negative_sample():
    with pytest.raises(ValueError, match="nonnegative"):
        fit_prefill_samples([(100.0, -1.0), (200.0, 1.0), (300.0, 1.0)])


def plane(kv: float, request: float, intercept: float) -> list[tuple[float, float, float]]:
    """Exact samples of a decode plane at four cells."""
    cells = [(1, 500), (4, 2000), (1, 4000), (8, 9000)]
    return [(r, k, kv * k + request * r + intercept) for r, k in cells]


def test_fit_decode_plane_recovers_its_coefficients_in_kv_request_intercept_order():
    fit = fit_decode_plane(plane(1e-6, 1e-3, 0.01))
    assert fit == pytest.approx((1e-6, 1e-3, 0.01), rel=1e-6)
    assert decode_mape(plane(1e-6, 1e-3, 0.01), fit) == pytest.approx(0.0, abs=1e-9)


@pytest.mark.parametrize(
    ("samples", "message"),
    [
        ([(1.0, 1.0, 1.0), (2.0, 2.0, 2.0)], "three samples"),
        ([(1.0, 1.0, 1.0), (2.0, 0.0, 2.0), (3.0, 3.0, 3.0)], "positive"),
        ([(1.0, 100.0, 1.0), (2.0, 100.0, 2.0), (4.0, 100.0, 3.0)], "singular"),
    ],
    ids=["too-few", "zero", "one-kv-length"],
)
def test_fit_decode_plane_rejects_unusable_samples(samples, message):
    with pytest.raises(ValueError, match=message):
        fit_decode_plane(samples)


def test_decode_mape_of_no_samples_is_zero():
    assert decode_mape([], (1.0, 1.0, 1.0)) == 0.0


def test_decode_cross_validation_mape_of_an_exact_plane_is_zero():
    assert decode_cross_validation_mape(plane(1e-6, 1e-3, 0.01)) == pytest.approx(0.0, abs=1e-9)


@pytest.mark.parametrize(
    "samples",
    [
        plane(1e-6, 1e-3, 0.01)[:3],
        [(1.0, 100.0, 1.0), (2.0, 100.0, 2.0), (4.0, 100.0, 3.0), (1.0, 200.0, 2.0)],
    ],
    ids=["three-cells", "unfittable-fold"],
)
def test_decode_cross_validation_mape_is_none_without_four_fittable_folds(samples):
    assert decode_cross_validation_mape(samples) is None


def test_prefill_share_is_the_stall_share_of_the_window():
    assert prefill_share(1.0, 3.0) == 0.25
    assert prefill_share(0.0, 3.0) == 0.0


def test_fit_prefill_slowdown_recovers_the_slowdown_and_the_largest_share():
    base, k = 0.01, 0.8
    runs = [(0.0, 10.0, base)]
    for u in (0.2, 0.4):
        interval = base * (1 + k * u / (1 - u))
        window = 10.0
        runs.append((u / (1 - u) * window * base / interval, window, interval))

    slowdown, share = fit_prefill_slowdown(runs)

    assert slowdown == pytest.approx(k)
    assert share == pytest.approx(0.4)


def test_fit_prefill_slowdown_clamps_a_speedup_to_zero():
    assert fit_prefill_slowdown([(0.0, 10.0, 0.01), (1.0, 10.0, 0.009)])[0] == 0.0


@pytest.mark.parametrize(
    ("runs", "message"),
    [
        ([(0.0, 10.0, math.inf)], "finite"),
        ([(0.0, 10.0, 0.01), (-1.0, 10.0, 0.01)], "nonnegative stall"),
        ([(0.0, 0.0, 0.01), (1.0, 10.0, 0.01)], "positive window"),
        ([(1.0, 10.0, 0.01), (1.0, 10.0, 0.01)], "first run without stall"),
        ([(0.0, 10.0, 0.01), (0.0, 10.0, 0.01)], "one with it"),
        ([], "first run without stall"),
    ],
    ids=["infinite", "negative-stall", "empty-window", "stalled-base", "no-stall", "no-runs"],
)
def test_fit_prefill_slowdown_rejects_unusable_runs(runs, message):
    with pytest.raises(ValueError, match=message):
        fit_prefill_slowdown(runs)


def prefill_time(tokens: int) -> float:
    """Prefill time of 0.1 ms per token plus a 10 ms constant."""
    return 1e-4 * tokens + 0.01


def burst(tokens: int, added: float) -> float:
    """Time of 16 concurrent prompts when each one after the first adds a queue time."""
    return prefill_time(tokens) + 15 * (prefill_time(tokens) - 0.01 + added)


@pytest.mark.parametrize(
    ("bursts", "terms"),
    [
        pytest.param({1000: 0.01}, (1e-5, 0.0), id="one-length-counts-per-token"),
        pytest.param({1000: 0.02, 4000: 0.05}, (1e-5, 0.01), id="two-lengths"),
        pytest.param({1000: 0.0}, (0.0, 0.0), id="constant-once"),
        pytest.param({1000: -0.01}, (0.0, 0.0), id="faster-than-the-curve"),
        pytest.param({1000: 0.03, 4000: 0.0}, (0.0, 0.015), id="no-negative-slope"),
    ],
)
def test_fit_prefill_queue_measures_what_each_queued_prompt_adds(bursts, terms):
    samples = [
        (16.0, float(tokens), burst(tokens, added) + extra)
        for tokens, added in bursts.items()
        for extra in (0.0, 0.5, 0.0)
    ]

    assert fit_prefill_queue(samples, prefill_time, 0.01) == pytest.approx(terms, abs=1e-9)


@pytest.mark.parametrize(
    ("samples", "message"),
    [
        ([], "at least one burst"),
        ([(1.0, 1000.0, 0.1)], "two prompts"),
        ([(16.0, 1000.0, math.nan)], "finite"),
    ],
    ids=["no-bursts", "one-prompt", "not-finite"],
)
def test_fit_prefill_queue_rejects_unusable_bursts(samples, message):
    with pytest.raises(ValueError, match=message):
        fit_prefill_queue(samples, prefill_time, 0.01)


@pytest.mark.parametrize(
    ("cases", "possible"),
    [
        ([(100, 10), (100, 20), (200, 10), (200, 20), (300, 10)], True),
        ([(100, 10), (100, 20), (200, 10), (200, 20)], False),
        ([(100, 10), (100, 20), (100, 30), (100, 40), (100, 50)], False),
        ([(100, 10), (200, 10), (300, 10), (400, 10), (500, 10)], False),
        ([(100, 10), (100, 20), (200, 10), (200, 20), (200, 20)], False),
    ],
    ids=["five-cases", "four-cases", "one-prefix", "one-suffix", "repeated-case"],
)
def test_cached_fit_possible_needs_two_prefixes_two_suffixes_and_five_cases(cases, possible):
    assert cached_fit_possible(cases) is possible


def warm(a: float, b: float, c: float, d: float, split: float = 0.0, block: int = 0):
    """Exact samples of a warm prefill model at six cases."""
    samples = []
    for prefix in (128, 256, 512):
        for suffix in (40, 100):
            features = cached_features(prefix, suffix)
            step = split if block and suffix > block and suffix % block else 0.0
            value = sum(w * f for w, f in zip((a, b, c, d), features, strict=True)) + step
            samples.append((float(prefix), float(suffix), value))
    return samples


def test_fit_cached_prefill_recovers_the_warm_model():
    (a, b, c, d), groups, cv = fit_cached_prefill(warm(1e-8, 1e-4, 0.005, 1e-6))
    assert (a, b, c, d) == pytest.approx((1e-8, 1e-4, 0.005, 1e-6), rel=1e-5)
    assert len(groups) == 6
    assert cv == pytest.approx(0.0, abs=1e-6)


def test_fit_cached_prefill_removes_the_cold_split_step_before_fitting():
    samples = warm(1e-8, 1e-4, 0.005, 1e-6, split=0.02, block=64)
    (a, b, c, d), _, cv = fit_cached_prefill(samples, split=0.02, block_tokens=64)
    assert (a, b, c, d) == pytest.approx((1e-8, 1e-4, 0.005, 1e-6), rel=1e-5)
    assert cv == pytest.approx(0.0, abs=1e-6)


@pytest.mark.parametrize(
    ("samples", "message"),
    [
        ([(100.0, 10.0, -1.0)], "nonnegative"),
        ([(0.0, 10.0, 1.0)], "cached prefix and an uncached suffix"),
        ([(100.0, 10.0, 1.0), (200.0, 20.0, 1.0)], "five cases"),
    ],
    ids=["negative", "no-prefix", "too-few-cases"],
)
def test_fit_cached_prefill_rejects_unusable_samples(samples, message):
    with pytest.raises(ValueError, match=message):
        fit_cached_prefill(samples)


def test_fit_cached_prefill_rejects_a_held_out_error_above_the_limit():
    samples = [
        (p, s, y * (3.0 if index % 2 else 0.2)) for index, (p, s, y) in enumerate(warm(0, 0, 1, 0))
    ]
    with pytest.raises(ValueError, match=f"exceeds {MAX_CACHED_CV_MAPE:.0%}"):
        fit_cached_prefill(samples)
