"""Tests for the SLO attainment of a benchmark point from its AIPerf records."""

from __future__ import annotations

import json

import pytest

from tools.measurement.attainment import score


def test_score_names_the_line_of_a_record_it_cannot_read(tmp_path):
    path = tmp_path / "records.jsonl"
    row = {
        "metadata": {"x_request_id": "r", "benchmark_phase": "profiling"},
        "metrics": {"time_to_first_token": {"value": 1.0, "unit": "h"}},
        "error": None,
    }
    path.write_text(json.dumps(row) + "\n")

    with pytest.raises(ValueError, match=r"records\.jsonl:1: time_to_first_token has unit"):
        score(path, 1, 0.5, 0.1, 0.9)
