"""Tests for the SGLang KV transfer measurement tool."""

from __future__ import annotations

import argparse
import hashlib
import json

import pytest

from narwhal.backends.sglang.transfer_measure import main, send_handoffs, transfer_payload

SERIES = "sglang:kv_transfer_total_mb"


def snapshot(**ranks):
    """Metrics text with the transfer sum and count of each rank."""
    return "".join(
        f'{SERIES}_sum{{tp_rank="{rank}"}} {mib}\n{SERIES}_count{{tp_rank="{rank}"}} {count}\n'
        for rank, (mib, count) in ranks.items()
    )


def test_transfer_payload_sums_the_bytes_per_handoff_over_tp_ranks():
    before = snapshot(r0=(10.0, 2))
    after = snapshot(r0=(14.0, 4), r1=(3.0, 2))

    assert transfer_payload(before, after, 2) == (round(3.5 * 1024 * 1024), 2)


@pytest.mark.parametrize(
    ("after", "problem"),
    [
        pytest.param("", "no sglang:kv_transfer_total_mb", id="no-series"),
        pytest.param(snapshot(r0=(10.0, 2)), "no KV transfer recorded", id="no-transfer"),
        pytest.param(snapshot(r0=(16.0, 5)), "recorded 3 KV transfers", id="other-traffic"),
    ],
)
def test_transfer_payload_rejects_snapshots_that_miss_the_sent_handoffs(after, problem):
    with pytest.raises(ValueError, match=problem):
        transfer_payload(snapshot(r0=(10.0, 2)), after, 2)


def arguments(tmp_path, **options):
    """Arguments of the measurement tool with a launch record."""
    launch = tmp_path / "launch.json"
    launch.write_text('{"runtime": {}}')
    values = {
        "prefill": "http://p0:8000/",
        "decode": "http://d0:8000",
        "bootstrap_host": "10.0.0.1",
        "bootstrap_port": 8998,
        "model": "m",
        "launch_config": launch,
        "prompt_tokens": 3,
        "handoffs": 2,
        "out_dir": tmp_path / "out",
        **options,
    }
    return argparse.Namespace(**values)


class Engines:
    """Fake engine call that serves two metric snapshots and records the completions."""

    def __init__(self, before, after):
        self.snapshots = [before.encode(), after.encode()]
        self.completions = []

    def __call__(self, url, body=None):
        """Answer a metrics request with the next snapshot, and record a completion."""
        if url.endswith("/metrics"):
            return self.snapshots.pop(0)
        self.completions.append((url, body))
        return b"{}"


def test_send_handoffs_pairs_both_legs_and_writes_the_transfer_record(tmp_path):
    args = arguments(tmp_path)
    engines = Engines(snapshot(r0=(0.0, 0)), snapshot(r0=(2.0, 2)))

    record = send_handoffs(args, engines)

    rooms = {}
    for url, body in engines.completions:
        rooms.setdefault(body["bootstrap_room"], []).append(url)
        assert len(body["prompt"]) == 3
    assert (
        sorted(map(sorted, rooms.values()))
        == [["http://d0:8000/v1/completions", "http://p0:8000/v1/completions"]] * 2
    )
    assert record["payload_bytes_per_handoff"] == 1024 * 1024
    assert json.loads((tmp_path / "out" / "transfer.json").read_text()) == record
    assert (
        record["metrics_sha256"]["after.prom"]
        == hashlib.sha256((tmp_path / "out" / "after.prom").read_bytes()).hexdigest()
    )


def test_send_handoffs_refuses_an_existing_output_directory(tmp_path):
    (tmp_path / "out").mkdir()

    with pytest.raises(FileExistsError):
        send_handoffs(arguments(tmp_path), Engines("", ""))


@pytest.mark.parametrize(
    ("option", "name"), [("--handoffs", "handoffs"), ("--prompt-tokens", "prompt_tokens")]
)
def test_main_rejects_a_count_below_one_and_exits_2(tmp_path, capsys, option, name):
    argv = [
        "--prefill", "http://p0:8000",
        "--decode", "http://d0:8000",
        "--bootstrap-host", "10.0.0.1",
        "--bootstrap-port", "8998",
        "--model", "m",
        "--launch-config", str(tmp_path / "launch.json"),
        "--prompt-tokens", "8",
        "--out-dir", str(tmp_path / "out"),
        option, "0",
    ]  # fmt: skip

    with pytest.raises(SystemExit) as stop:
        main(argv)

    assert stop.value.code == 2
    assert name in capsys.readouterr().err
