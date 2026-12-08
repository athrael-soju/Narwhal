"""Tests for the pass threshold of the router benchmark comparison."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import ClassVar

import pytest

from tools.measurement.router_benchmark import cli, comparison, report


@pytest.fixture
def compared(tmp_path, monkeypatch):
    """Function that compares two sources with given efficiencies and returns the exit status."""

    class Run:
        """Fake run that reports the efficiency of its label."""

        points: ClassVar[dict[str, float | None]] = {}
        marks: ClassVar[dict[str, list[str]]] = {}

        def __init__(self, args, source, label, directory: Path, allocation) -> None:
            self.label, self.directory = label, directory

        async def execute(self) -> int:
            """Write the report of the run."""
            frames = self.points[self.label]
            point = frames and {"offered_rps": 1.0, "relayed_frames_per_router_cpu_s": frames}
            self.directory.mkdir()
            rate = {"offered_rps": 1.0, "saturation_rejections": 0, "marks": self.marks[self.label]}
            report = {"router_src": "src", "router_source": "sha256:x", "point": point}
            report["rates"] = [rate]
            (self.directory / "report.json").write_text(json.dumps(report))
            return 0

    monkeypatch.setattr(comparison, "Run", Run)

    def compare(branch: float | None, min_ratio: float | None, marks: tuple[str, ...] = ()) -> int:
        Run.points = {"base": 100.0, "branch": branch}
        Run.marks = {"base": ["client_lag"], "branch": list(marks)}
        sources = {"base_src": "a", "branch_src": "b", "base_label": "base"}
        args = argparse.Namespace(
            out=tmp_path / "out", runs=1, branch_label="branch", min_ratio=min_ratio, **sources
        )
        return comparison.compare(args, None)

    return compare


@pytest.mark.parametrize(
    ("branch", "min_ratio", "code"),
    [(97.0, 0.97, 0), (96.0, 0.97, 3), (None, 0.97, 3), (50.0, None, 0), (None, None, 0)],
    ids=["at-threshold", "slower", "no-ratio", "unchecked", "unchecked-no-ratio"],
)
def test_a_comparison_exits_3_below_its_lowest_ratio(compared, tmp_path, branch, min_ratio, code):
    assert compared(branch, min_ratio) == code
    assert (tmp_path / "out/comparison.json").exists()


@pytest.mark.parametrize("mark", ["incomplete", "refused", "ejected", "drain_timeout"])
def test_a_comparison_with_a_minimum_ratio_exits_3_when_the_branch_fails_work(
    compared, capsys, mark
):
    assert compared(100.0, 0.97, (mark,)) == 3
    assert f"2-branch reports {mark} at 1 requests/s" in capsys.readouterr().err


FLEET_FAILURES = ["drain_timeout at 9 requests/s", "ejected at 9 requests/s"]


@pytest.mark.parametrize(
    ("marks", "outcome", "status", "failed"),
    [
        (["incomplete", "refused"], "http_error", 504, []),
        (["incomplete"], "http_error", 503, ["incomplete at 9 requests/s"]),
        (["incomplete"], "truncated", 429, ["incomplete at 9 requests/s"]),
        (
            ["drain_timeout", "ejected"],
            "http_error",
            429,
            ["drain_timeout at 9 requests/s", "ejected at 9 requests/s"],
        ),
    ],
    ids=["overload", "unavailable", "cut-stream", "fleet"],
)
def test_saturation_explains_only_rejected_and_expired_requests(marks, outcome, status, failed):
    row = {
        "offered_rps": 9.0,
        "saturation_rejections": 4,
        "outcomes": {"completed": 1, outcome: 4},
        "rejections_by_reason": [{"status": status, "reason": "x", "count": 4}],
        "marks": marks,
    }

    assert report.failed_marks([row]) == failed


@pytest.mark.parametrize("value", ["nan", "0", "-1", "inf"])
def test_a_ratio_that_checks_nothing_is_refused(tmp_path, capsys, value):
    sources = ["--base-src", "a", "--branch-src", "b", "--cpus", "0-15", "--rates", "10"]

    with pytest.raises(SystemExit, match="2"):
        cli.main(["compare", "--out", str(tmp_path / "out"), *sources, f"--min-ratio={value}"])

    assert "--min-ratio must be positive and finite" in capsys.readouterr().err
