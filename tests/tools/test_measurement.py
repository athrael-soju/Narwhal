"""Tests for the clients and exit statuses of the measurement tools and the chart tools."""

from __future__ import annotations

import asyncio
import signal
import subprocess
import sys
from types import SimpleNamespace

import httpx
import pytest

from tools.maintenance import chart_e2e, chart_live
from tools.measurement import benchmark_runner, takeover_check
from tools.measurement.router_benchmark.report import exit_code


@pytest.mark.parametrize(
    ("stopped_by", "code"),
    [(None, 0), ("saturation", 0), ("client_failed", 1), ("sample_failed", 1)],
)
def test_a_sweep_whose_client_or_router_failed_exits_1(stopped_by, code):
    assert exit_code(stopped_by) == code


def test_an_interrupted_benchmark_stops_its_client(tmp_path, monkeypatch):
    clients = []
    wait = subprocess.Popen.wait

    def interrupted(process, timeout=None):
        if process not in clients:
            clients.append(process)
            raise KeyboardInterrupt
        return wait(process, timeout)

    monkeypatch.setattr(subprocess.Popen, "wait", interrupted)

    with pytest.raises(KeyboardInterrupt):
        benchmark_runner.run_client(
            [sys.executable, "-c", "import time; time.sleep(60)"], tmp_path, 60
        )

    assert clients[0].returncode == -signal.SIGTERM


def test_sigterm_interrupts_a_benchmark(tmp_path, monkeypatch):
    def run(*_):
        signal.raise_signal(signal.SIGTERM)

    previous = signal.getsignal(signal.SIGTERM)
    plan = tmp_path / "plan.json"
    plan.write_text("{}")
    monkeypatch.setattr(benchmark_runner, "load_plan", lambda path: {"points": []})
    monkeypatch.setattr(benchmark_runner, "run", run)
    arguments = ["--base", "http://r", "--model", "m", "--plan", str(plan)]

    try:
        with pytest.raises(KeyboardInterrupt):
            benchmark_runner.main([*arguments, "--out", str(tmp_path / "out")])
    finally:
        signal.signal(signal.SIGTERM, previous)


@pytest.mark.anyio
async def test_the_takeover_load_lasts_until_the_takeovers_end(monkeypatch):
    finished = asyncio.Event()
    sent = []

    async def request_one(http, base, body, request_id, scheduled, timeout):
        sent.append(request_id)
        if len(sent) == 5:
            finished.set()
        return {}

    monkeypatch.setattr(takeover_check.trial, "request_one", request_one)

    rows = await takeover_check.offer(httpx.AsyncClient(), "http://lb", 1000.0, finished, 1)

    assert len(rows) == len(sent) >= 5


def test_a_takeover_without_requests_is_reported():
    records = [{"signaled_at": 100.0}, {"signaled_at": 200.0}]

    assert takeover_check.idle_takeovers([{"started_at": 101.0}], records, 12.0) == [1]


def test_a_policy_that_refuses_the_model_volume_lists_the_skipped_cases(monkeypatch, capsys):
    cases = {"admitted": ["a"], "refused": ["b"], "forged": ["c"], "workstation_refused": ["d"]}
    for name, found in cases.items():
        monkeypatch.setattr(chart_live, name, lambda *_, found=found: dict.fromkeys(found))

    policy = {"modelVolumeSources": ["hostPath"], "modelHostPathPrefixes": ["/srv"]}

    assert chart_live.check_admission(None, "narwhal", "narwhal", policy) == []
    assert capsys.readouterr().out.splitlines()[1:] == ["- a", "- b", "- c", "- d"]


def test_a_failed_model_download_leaves_no_partial_file(tmp_path, monkeypatch):
    class Response:
        """Response that ends with a connection error."""

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def read(self, *_):
            """Fail as a lost connection does."""
            raise ConnectionResetError("connection lost")

    model = {"filename": "m.gguf", "sha256": "0", "repository": "org/m", "revision": "r"}
    monkeypatch.setattr(chart_e2e, "MODEL_CACHE", tmp_path)
    monkeypatch.setattr(
        chart_e2e,
        "urllib",
        SimpleNamespace(request=SimpleNamespace(urlopen=lambda *_, **__: Response())),
    )

    with pytest.raises(chart_e2e.Failure, match="connection lost"):
        chart_e2e.fetch_model(model)

    assert list(tmp_path.iterdir()) == []
