"""Tests for the argument rules, offline modes and JSON results of narwhal-profile."""

from __future__ import annotations

import json

import pytest

from narwhal.profiling.probe.cli import main
from narwhal.profiling.store import ProfileStore

from .conftest import measured, write_source


@pytest.fixture(autouse=True)
def no_tool_metrics(monkeypatch):
    """Environment without a tool metrics URL."""
    monkeypatch.delenv("NARWHAL_TOOL_METRICS_URL", raising=False)


NEIGHBOURS = [
    "--neighbour-prefill-rps",
    "1",
    "--neighbour-decode-rps",
    "1",
    "--neighbour-prefill-tokens",
    "8",
    "--neighbour-decode-input-tokens",
    "8",
]


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["--observation-timeout-s", "0"], "--observation-timeout-s must be finite"),
        (["--observation-timeout-s", "1", "--merge", "a.json"], "applies only to live"),
        (["--no-router", "--refit-samples", "a.json"], "apply only to live profiling"),
        (["--router-url", "ftp://router"], "http:// or https:// URL"),
        (["--metrics-url", "http://127.0.0.1:1", "--copy-from", "e0"], "--metrics-url applies"),
        (["--metrics-url", "router"], "--metrics-url"),
        (["--out", "new.json", "--overwrite"], "--out takes a fresh path"),
        (["--copy-from", "e0", "--merge", "a.json"], "--copy-from cannot combine"),
        (["--copy-from", "e0", "--out", "c.json"], "requires --out and one --only"),
        (["--merge", "a.json"], "--merge requires --out"),
        (["--merge", "a.json", "--out", "c.json", "--only", "e0"], "--merge requires --out"),
        (["--refit-samples", "a.json"], "--refit-samples requires --out"),
        (["--prefill-lens", "1,x,3"], "take comma-separated integers"),
        (["--cached-prefix-lens", "100"], "warm prefill fit needs two distinct prefix"),
        (["--cached-prefix-lens", "0,100"], "cached prefix and suffix lengths must be positive"),
        (["--prefill-lens", "1,1,2"], "three distinct prefill lengths"),
        (["--warmup-requests", "-1"], "--warmup-requests must be at least 0"),
        (["--decode-concurrency", "4,4"], "two distinct concurrency steps"),
        (["--prefill-lens", "0,1,2"], "profile lengths must be positive"),
        (["--decode-concurrency", "0,1"], "decode concurrency must be at least 1"),
        (["--decode-tokens", "2"], "--decode-tokens needs at least 3"),
        (["--prefill-repeats", "2"], "--prefill-repeats at least 3"),
        (["--colocated", *NEIGHBOURS], "--colocated requires positive neighbour rates"),
        (["--neighbour-prefill-rps", "1"], "neighbour load options require --colocated"),
    ],
)
def test_invalid_arguments_exit_with_status_2_and_name_the_rule(
    fleet_file, capsys, arguments, message
):
    with pytest.raises(SystemExit) as raised:
        main(["--fleet", str(fleet_file()), *arguments])

    assert raised.value.code == 2
    assert message in capsys.readouterr().err


def test_outputs_may_not_replace_the_fleet_file(fleet_file, capsys):
    path = fleet_file()
    with pytest.raises(SystemExit):
        main(["--fleet", str(path), "--out", str(path)])
    assert "must not replace the fleet config" in capsys.readouterr().err


@pytest.mark.parametrize(
    "mode", [[], ["--merge", "a.json", "--out", "c.json"]], ids=["live", "merge"]
)
def test_an_unreadable_fleet_exits_with_status_2(tmp_path, capsys, mode):
    status = main(["--fleet", str(tmp_path / "missing.json"), *mode])

    assert status == 2
    assert "narwhal-profile: load fleet" in capsys.readouterr().err


@pytest.fixture
def sources(tmp_path):
    """Two profile stores, each with one measured engine."""
    paths = []
    for iid in ("e0", "e1"):
        (tmp_path / iid).mkdir()
        paths.append(str(write_source(tmp_path / iid, measured(iid))))
    return paths


def test_merge_mode_writes_the_combined_store(fleet_file, sources, tmp_path, capsys):
    out = tmp_path / "merged.json"
    arguments = ["--fleet", str(fleet_file()), "--merge", sources[0], "--merge", sources[1]]

    status = main([*arguments, "--out", str(out)])

    assert status == 0
    assert len(ProfileStore(out)) == 2
    assert f"merged 2 measured profiles to {out}" in capsys.readouterr().out


def test_merge_mode_reports_an_invalid_input_with_status_2(fleet_file, sources, tmp_path, capsys):
    arguments = ["--fleet", str(fleet_file()), "--merge", sources[0]]

    status = main([*arguments, "--out", str(tmp_path / "merged.json")])

    assert status == 2
    assert "merged profiles miss fleet engines: e1" in capsys.readouterr().err


def test_refit_mode_reports_an_unreadable_sidecar_with_status_2(fleet_file, tmp_path, capsys):
    arguments = ["--fleet", str(fleet_file()), "--refit-samples", str(tmp_path / "none.json")]

    status = main([*arguments, "--out", str(tmp_path / "refit.json")])

    assert status == 2
    assert "narwhal-profile: profile fleet" in capsys.readouterr().err


def test_json_mode_records_the_operation_and_its_outputs(fleet_file, sources, tmp_path, capsys):
    out = tmp_path / "merged.json"
    arguments = ["--fleet", str(fleet_file()), "--merge", sources[0], "--merge", sources[1]]

    status = main([*arguments, "--out", str(out), "--format", "json"])

    result = json.loads(capsys.readouterr().out)
    assert status == 0
    assert (result["operation"], result["status"]) == ("merge", "success")
    assert result["data"]["engines"] == ["e0", "e1"]


def test_json_mode_reports_a_failed_merge(fleet_file, sources, tmp_path, capsys):
    arguments = ["--fleet", str(fleet_file()), "--merge", sources[0], "--format", "json"]

    status = main([*arguments, "--out", str(tmp_path / "merged.json")])

    result = json.loads(capsys.readouterr().out)
    assert status == 2
    assert result["status"] == "invalid_input"
    assert "e1" in result["errors"][0]["message"]
