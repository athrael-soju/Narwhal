"""Tests for profile validation, latency predictions and decode evidence checks."""

from __future__ import annotations

import math
from dataclasses import asdict

import pytest

from narwhal.profiling.model import (
    Profile,
    decode_evidence_problems,
    evidence_matches,
    nominal_profile,
    profile_row,
)

from .conftest import colocated, measured

CACHED = {
    "cached_ttft_a": 1e-8,
    "cached_ttft_b": 1e-4,
    "cached_ttft_c": 0.005,
    "cached_ttft_d": 1e-6,
    "cached_cv_mape": 0.05,
    "cached_min_prefix_tokens": 100,
    "cached_max_prefix_tokens": 1000,
    "cached_min_suffix_tokens": 50,
    "cached_max_suffix_tokens": 500,
}


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"iid": ""}, "iid"),
        ({"generation_digest": "sha256:abc"}, "generation_digest"),
        ({"nominal": 1}, "nominal"),
        ({"nominal": True}, "generation_digest"),
        ({"ttft_b": "1"}, "ttft_b"),
        ({"ttft_b": True}, "ttft_b"),
        ({"tpot_intercept": math.inf}, "tpot_intercept"),
        ({"decode_cv_mape": math.nan}, "decode_cv_mape"),
        ({"kv_capacity_tokens": 1.5}, "kv_capacity_tokens"),
        ({"kv_capacity_tokens": True}, "kv_capacity_tokens"),
        ({"prefill_min_tokens": 0}, "prefill_min_tokens"),
        ({"ttft_a": -1e-9}, "ttft_a"),
        ({"tpot_request_slope": -1.0}, "tpot_request_slope"),
        ({"tpot_slope": -1.0}, "tpot_slope"),
        ({"tpot_slope": 0.0, "decode_max_kv_tokens": None}, "tpot_slope"),
        ({"decode_fit_mape": -0.1}, "decode_fit_mape"),
        ({"decode_min_requests": 40}, "decode_min_requests"),
        ({"decode_min_kv_tokens": 60_000}, "decode_min_kv_tokens"),
        ({"prefill_min_tokens": 9, "prefill_max_tokens": 8}, "prefill_min_tokens"),
        ({"kv_capacity_tokens": 40_000}, "kv_capacity_tokens"),
        ({"decode_min_requests": None}, "decode_min_requests"),
        ({"decode_cv_mape": None}, "decode_cv_mape"),
        ({"ttft_block_tokens": 16}, "ttft_block_tokens"),
        ({"decode_prefill_slowdown": 0.5}, "decode_prefill_slowdown"),
        (
            {"decode_prefill_slowdown": 0.5, "decode_prefill_max_share": 1.0},
            "decode_prefill_max_share",
        ),
        ({"cached_ttft_a": 1e-8}, "cached_ttft_b"),
        ({"colocated_group": ""}, "colocated_group"),
        ({"colocated_target_role": "prefill"}, "colocated_group"),
        ({"colocated_prefill_rps": 1.0}, "colocated_group"),
    ],
    ids=lambda value: value if isinstance(value, str) else None,
)
def test_a_profile_rejects_a_row_that_breaks_the_field_contract(changes, field):
    with pytest.raises(ValueError, match=rf"profile \S+: .*\b{field}\b"):
        Profile(**measured(**changes))


@pytest.mark.parametrize(
    "changes",
    [
        {"colocated_target_role": "both"},
        {"colocated_prefill_rps": None},
        {"colocated_prefill_engines": 1, "colocated_decode_engines": None},
        {"colocated_prefill_engines": 1, "colocated_decode_engines": 0},
    ],
    ids=["role", "load", "mix", "positive-mix"],
)
def test_a_profile_rejects_an_incomplete_colocated_role_mix(changes):
    row = colocated("e0", "g0", 1, 1, "decode") | changes
    with pytest.raises(ValueError, match=r"profile e0: colocated"):
        Profile(**row)


def test_a_profile_accepts_zero_tpot_slope_with_measured_decode_bounds():
    assert Profile(**measured(tpot_slope=0.0)).tpot_slope == 0.0


def test_validation_names_an_unnamed_profile():
    profile = Profile(**measured())
    object.__setattr__(profile, "iid", "")
    with pytest.raises(ValueError, match="profile <unnamed>: iid"):
        profile.validate()


@pytest.fixture
def profile() -> Profile:
    """Measured profile with a prefill domain and a warm fit."""
    return Profile(**measured(prefill_min_tokens=100, prefill_max_tokens=4000, **CACHED))


def test_prefill_time_prices_a_short_prompt_at_the_shortest_measured_length(profile):
    assert profile.prefill_time(10) == profile.prefill_time(100)
    assert profile.prefill_time(200) == pytest.approx(1e-8 * 200**2 + 1e-4 * 200 + 0.01)


def test_prefill_time_adds_the_split_step_inside_a_block_past_the_first():
    profile = Profile(**measured(ttft_block_tokens=16, ttft_split=0.5))
    base = Profile(**measured())
    assert profile.prefill_time(17) == pytest.approx(base.prefill_time(17) + 0.5)
    assert profile.prefill_time(32) == pytest.approx(base.prefill_time(32))
    assert profile.prefill_time(8) == pytest.approx(base.prefill_time(8))


def test_cached_prefill_time_follows_the_warm_fit_inside_its_domain(profile):
    prefix, suffix = 200, 100
    expected = (
        1e-8 * (2 * prefix * suffix + suffix * suffix) + 1e-4 * suffix + 1e-6 * prefix + 0.005
    )
    assert profile.cached_prefill_time(prefix, suffix) == pytest.approx(expected)


def test_cached_prefill_time_without_a_prefix_is_the_cold_price(profile):
    assert profile.cached_prefill_time(0, 300) == profile.prefill_time(300)


@pytest.mark.parametrize(
    ("prefix", "suffix"),
    [(50, 100), (2000, 100), (200, 10), (200, 600)],
    ids=["short-prefix", "long-prefix", "short-suffix", "long-suffix"],
)
def test_cached_prefill_time_is_none_outside_the_warm_domain(profile, prefix, suffix):
    assert profile.cached_prefill_time(prefix, suffix) is None


def test_cached_prefill_time_is_none_without_a_warm_fit():
    assert Profile(**measured()).cached_prefill_time(200, 100) is None


def test_coverage_checks_follow_the_measured_domain(profile):
    assert profile.covers_prefill(4000)
    assert not profile.covers_prefill(4001)
    assert Profile(**measured()).covers_prefill(10**9)
    assert profile.covers_decode(32, 50_000)
    assert not profile.covers_decode(33, 100)
    assert not profile.covers_decode(1, 50_001)


def test_covers_output_requires_the_shortest_measured_output():
    profile = Profile(**measured(decode_min_output_tokens=8, decode_max_output_tokens=64))
    assert profile.covers_output(8)
    assert not profile.covers_output(7)


def test_token_interval_is_linear_in_kv_tokens_and_requests(profile):
    assert profile.token_interval(1000, 4) == pytest.approx(1e-6 * 1000 + 1e-3 * 4 + 0.01)


@pytest.mark.parametrize(
    ("slo", "requests", "expected"),
    [
        (0.02, 0, 10_000.0),
        (0.02, 5, 5_000.0),
        (0.1, 0, 50_000.0),
        (0.005, 0, 0.0),
        (1.0, 33, 0.0),
    ],
    ids=["slope", "request-cost", "kv-domain", "intercept-above-slo", "beyond-requests"],
)
def test_max_tokens_returns_the_kv_batch_that_meets_the_slo(profile, slo, requests, expected):
    assert profile.max_tokens(slo, requests) == pytest.approx(expected)


def test_max_tokens_is_unbounded_with_zero_slope_and_no_kv_domain():
    profile = Profile(**measured(tpot_slope=0.0))
    object.__setattr__(profile, "decode_max_kv_tokens", None)
    assert profile.max_tokens(1.0) == math.inf


@pytest.mark.parametrize(
    ("changes", "context", "expected"),
    [
        ({}, 1000, 32),
        ({}, 10_000, 5),
        ({"kv_capacity_tokens": None}, 10_000, 5),
        ({}, 10**6, 1),
        ({}, 0, 0),
    ],
    ids=["requests", "kv-budget", "no-capacity", "at-least-one", "no-context"],
)
def test_decode_request_limit_takes_the_tighter_of_requests_and_kv(changes, context, expected):
    assert Profile(**measured(**changes)).decode_request_limit(context) == expected


def test_decode_token_limit_is_the_smaller_kv_bound():
    assert Profile(**measured(kv_capacity_tokens=60_000)).decode_token_limit == 50_000


@pytest.mark.parametrize(
    ("correction", "batch"), [(1.0, 3), (2.0, 1)], ids=["measured", "corrected"]
)
def test_decode_rps_divides_the_largest_batch_within_the_slo_by_output_time(correction, batch):
    profile = Profile(**measured(tpot_request_slope=0.0, tpot_slope=2**-12, tpot_intercept=0.25))

    assert profile.decode_rps(1.0, 1024, 100, correction=correction) == pytest.approx(batch / 100)


@pytest.mark.parametrize(
    ("slo", "context", "output", "correction"),
    [(0.1, 0, 100, 1.0), (0.1, 1000, 0, 1.0), (0.1, 1000, 100, 0.0), (0.005, 1000, 100, 1.0)],
    ids=["no-context", "no-output", "no-correction", "slo-below-intercept"],
)
def test_decode_rps_is_zero_outside_the_domain(profile, slo, context, output, correction):
    assert profile.decode_rps(slo, context, output, correction=correction) == 0.0


def test_decode_rps_is_zero_below_the_shortest_measured_output():
    profile = Profile(**measured(decode_min_output_tokens=50, decode_max_output_tokens=64))
    assert profile.decode_rps(0.1, 1000, 10) == 0.0


def test_decode_rps_uses_every_request_when_the_interval_does_not_grow():
    profile = Profile(**measured(tpot_slope=0.0, tpot_request_slope=0.0))
    assert profile.decode_rps(0.1, 1000, 100) == pytest.approx(32 / (100 * 0.01))


def test_decode_rps_is_zero_when_the_measured_minimum_batch_misses_the_slo():
    profile = Profile(**measured(tpot_slope=0.0, tpot_request_slope=0.03, decode_min_requests=4))
    assert profile.decode_rps(0.1, 1000, 100) == 0.0


@pytest.mark.parametrize(
    ("output", "handoff", "expected"),
    [
        (4, 0.0, 48 / (4 * 2**-5)),
        (4, -1.0, 48 / (4 * 2**-5)),
        (4, 0.25, 64 / (0.25 + 4 * 2**-5)),
        (1000, 0.25, 48 / (1000 * 2**-5)),
    ],
    ids=["no-handoff", "negative-handoff", "seat-bound", "token-bound"],
)
def test_decode_rps_takes_the_lower_of_token_and_seat_rates(output, handoff, expected):
    # The token interval reaches the 2**-5 s TPOT target at 48 requests, below the limit of 64.
    profile = Profile(
        **measured(
            tpot_slope=0.0, tpot_request_slope=2**-11, tpot_intercept=2**-7, decode_max_requests=64
        )
    )

    assert profile.decode_rps(2**-5, 512, output, handoff_s=handoff) == pytest.approx(expected)


def test_nominal_profile_states_four_figures():
    profile = nominal_profile(
        "e0", prefill_token_s=1e-4, token_interval_s=0.02, kv_capacity_tokens=8000, max_requests=16
    )
    assert profile.nominal
    assert (profile.ttft_b, profile.tpot_intercept, profile.decode_max_kv_tokens) == (
        1e-4,
        0.02,
        8000,
    )
    assert profile.decode_rps(0.1, 1000, 100) > 0


@pytest.mark.parametrize("name", ["prefill_token_s", "token_interval_s"])
def test_nominal_profile_rejects_a_figure_that_is_not_positive(name):
    figures = {"prefill_token_s": 1e-4, "token_interval_s": 0.02, name: 0.0}
    with pytest.raises(ValueError, match=name):
        nominal_profile("e0", kv_capacity_tokens=8000, max_requests=16, **figures)


def test_profile_row_omits_nominal_and_absent_fits():
    row = profile_row(Profile(**measured()))
    assert "nominal" not in row
    assert "decode_prefill_slowdown" not in row
    assert "ttft_queue_b" not in row
    assert "ttft_queue_c" not in row
    assert Profile(**row) == Profile(**measured())


def test_profile_row_keeps_measured_fits():
    shared = Profile(
        **measured(
            decode_prefill_slowdown=0.5,
            decode_prefill_max_share=0.3,
            ttft_queue_b=1e-5,
            ttft_queue_c=0.01,
        )
    )
    nominal = nominal_profile(
        "e0", prefill_token_s=1e-4, token_interval_s=0.02, kv_capacity_tokens=8000, max_requests=16
    )
    assert profile_row(shared)["decode_prefill_max_share"] == 0.3
    assert (profile_row(shared)["ttft_queue_b"], profile_row(shared)["ttft_queue_c"]) == (
        1e-5,
        0.01,
    )
    assert profile_row(nominal)["nominal"] is True


@pytest.mark.parametrize(
    ("saved", "matches"),
    [
        (measured(), True),
        (measured(ttft_b=2e-4), False),
        (measured() | {"unknown": 1}, False),
        (measured(ttft_b=-1.0), False),
        ([], False),
    ],
    ids=["equal", "different", "unknown-field", "invalid", "not-an-object"],
)
def test_evidence_matches_compares_saved_evidence_with_the_row(saved, matches):
    assert evidence_matches(saved, Profile(**measured())) is matches


def test_evidence_matches_treats_absent_optional_fields_as_unset():
    saved = asdict(Profile(**measured()))
    del saved["ttft_split"]
    assert evidence_matches(saved, Profile(**measured()))


def test_decode_evidence_problems_accepts_a_spanned_accurate_fit():
    profile = Profile(**measured())
    assert decode_evidence_problems(profile, max_fit_mape=0.05, max_cv_mape=0.13) == []


@pytest.mark.parametrize(
    ("changes", "subject"),
    [
        ({"decode_min_requests": 32}, "request domain"),
        ({"decode_min_kv_tokens": 50_000}, "KV token domain"),
        ({"decode_fit_mape": 0.06}, "decode_fit_mape"),
        ({"decode_cv_mape": 0.2}, "decode_cv_mape"),
    ],
)
def test_decode_evidence_problems_names_each_failing_check(changes, subject):
    problems = decode_evidence_problems(
        Profile(**measured(**changes)), max_fit_mape=0.05, max_cv_mape=0.13
    )
    assert len(problems) == 1
    assert problems[0].startswith("e0 ")
    assert subject in problems[0]


def test_decode_evidence_problems_reports_missing_fit_errors():
    profile = Profile(**measured())
    object.__setattr__(profile, "decode_fit_mape", None)
    object.__setattr__(profile, "decode_cv_mape", None)
    problems = decode_evidence_problems(profile, max_fit_mape=0.05, max_cv_mape=0.13)
    assert [problem.split()[-2] for problem in problems] == ["decode_fit_mape", "decode_cv_mape"]
