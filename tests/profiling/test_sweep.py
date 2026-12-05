"""Tests for sweep bounds, warm cases and sequence limits."""

from __future__ import annotations

import json

import pytest

from narwhal.profiling.probe.sweep import (
    Sweep,
    bounded_sweep,
    decode_concurrency,
    load_sequence_limits,
    sweep_record,
    warm_cases,
)

SWEEP = Sweep(
    prefill_lens=(100, 200, 300, 1000),
    decode_input_lens=(100, 500, 1000),
    decode_concurrency=(1, 4, 16),
    decode_tokens=64,
    cached_prefix_lens=(200, 600),
    cached_suffix_lens=(100, 500),
)


def test_bounded_sweep_keeps_the_lengths_inside_the_context_limit():
    sweep = bounded_sweep(SWEEP, 650)
    assert sweep.prefill_lens == (100, 200, 300)
    assert sweep.decode_input_lens == (100, 500)
    assert sweep.cached_prefix_lens == (200,)
    assert sweep.cached_suffix_lens == (100,)
    assert sweep.decode_concurrency == (1, 4, 16)


def test_bounded_sweep_ends_decode_cohorts_at_the_sequence_limit():
    assert bounded_sweep(SWEEP, 4096, 8).decode_concurrency == (1, 4, 8)


@pytest.mark.parametrize(
    ("limit", "sequences", "message"),
    [(250, None, "max_model_len 250"), (4096, 1, "max_num_seqs 1")],
    ids=["context", "sequences"],
)
def test_bounded_sweep_rejects_limits_that_leave_too_few_points(limit, sequences, message):
    with pytest.raises(ValueError, match=message):
        bounded_sweep(SWEEP, limit, sequences)


@pytest.mark.parametrize(
    ("sequences", "expected"),
    [(None, (1, 4, 16)), (16, (1, 4, 16)), (6, (1, 4, 6)), (64, (1, 4, 16, 64))],
)
def test_decode_concurrency_ends_at_the_sequence_limit(sequences, expected):
    assert decode_concurrency(SWEEP, sequences) == expected


def test_warm_cases_keep_the_prompts_that_fit_the_context():
    assert warm_cases(SWEEP) == [(200, 100), (200, 500), (600, 100), (600, 500)]
    assert warm_cases(SWEEP, 800) == [(200, 100), (200, 500), (600, 100)]


def test_sweep_record_holds_a_warm_up_count_above_zero():
    assert "warmup_requests" not in sweep_record(SWEEP)
    assert sweep_record(Sweep(warmup_requests=2))["warmup_requests"] == 2


def write_limits(tmp_path, engines):
    """Write a profiling limits file."""
    path = tmp_path / "limits.json"
    path.write_text(
        json.dumps({"schema": "narwhal.profiling-limits", "schema_version": 1, "engines": engines})
    )
    return path


def test_load_sequence_limits_reads_every_fleet_engine(tmp_path):
    path = write_limits(tmp_path, {"e0": 8, "e1": 16})
    assert load_sequence_limits(path, {"e0", "e1"}) == {"e0": 8, "e1": 16}


@pytest.mark.parametrize(
    ("engines", "message"),
    [
        ({"e0": 8}, "must name exactly the fleet's engines.*: missing e1$"),
        ({"e0": 8, "e1": 8, "e2": 8}, ": not in the fleet e2$"),
        ({"e0": 8, "e1": 0}, ": without a positive limit e1$"),
        ({"e0": 8, "e1": True}, ": without a positive limit e1$"),
        ([], "invalid profiling limits"),
    ],
    ids=["missing", "extra", "zero", "boolean", "not-a-map"],
)
def test_load_sequence_limits_rejects_an_invalid_file(tmp_path, engines, message):
    with pytest.raises(ValueError, match=message):
        load_sequence_limits(write_limits(tmp_path, engines), {"e0", "e1"})
