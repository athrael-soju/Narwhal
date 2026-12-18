"""Tests for measurement and chart tools."""

from __future__ import annotations

import asyncio
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from narwhal.config import FleetConfig, serialization
from tools.maintenance import chart_e2e, chart_live
from tools.measurement import benchmark_runner, takeover_check
from tools.measurement.router_benchmark import cli, cpus, run, scale
from tools.measurement.simulated_engine import SIMULATED_VERSION

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("command", [["run"], ["scale", "--routers", "2"]], ids=["run", "scale"])
def test_a_sweep_exits_1_when_the_router_stops(tmp_path, monkeypatch, command):
    async def started(*_):
        return "sha256:x"

    async def offer(*_, sampled=True):
        if sampled:
            raise httpx.ConnectError("connection refused")
        return {"client_exit": {}, "drain": "idle"}

    monkeypatch.setattr(run.Run, "write_fleet", lambda *_: None)
    for owner, name, stand_in in (
        (run.Run, "start_engines", started),
        (run.Run, "start_router", started),
        (run.Run, "offer", offer),
        (scale.ScaleRun, "start_routers", started),
        (scale.ScaleRun, "offer", offer),
    ):
        monkeypatch.setattr(owner, name, stand_in)
    options = ["--cpus", "0-31", "--rates", "1", "--out", str(tmp_path / "out")]
    args = cli.parser_for().parse_args([*command, "--router-src", str(ROOT / "src"), *options])
    if args.command == "run":
        allocation = cpus.allocate(args.cpus, [], args.clients, args.engines)
        sweep = run.Run(args, args.router_src, args.label, args.out, allocation)
    else:
        siblings = {cpu: [] for cpu in args.cpus}
        sweep = scale.ScaleRun(
            args,
            args.out,
            scale.allocate_scale(args.cpus, siblings, args.routers, args.clients, args.engines),
        )

    assert asyncio.run(sweep.execute()) == 1


@pytest.fixture
def sweep_source(tmp_path, monkeypatch):
    """Function that sweeps a router source with stand-in engines, router and load."""
    fleets: list[FleetConfig] = []

    async def engines(self):
        self.engines = [
            {
                "iid": f"e{index}",
                "url": f"http://127.0.0.1:{9000 + index}",
                "version": SIMULATED_VERSION,
                "process_start_time_seconds": 1.0,
            }
            for index in range(self.args.engines)
        ]

    async def router(self, http):
        fleets.append(FleetConfig.load(self.out / "fleet.json"))
        return "sha256:x"

    async def offer(*_, sampled=True):
        if sampled:
            raise httpx.ConnectError("connection refused")
        return {"client_exit": {}, "drain": "idle"}

    for name, stand_in in (("start_engines", engines), ("start_router", router), ("offer", offer)):
        monkeypatch.setattr(run.Run, name, stand_in)

    def sweep(source: Path) -> FleetConfig:
        options = ["--cpus", "0-31", "--rates", "1", "--out", str(tmp_path / "out")]
        args = cli.parser_for().parse_args(["run", "--router-src", str(source), *options])
        allocation = cpus.allocate(args.cpus, [], args.clients, args.engines)
        asyncio.run(run.Run(args, args.router_src, args.label, args.out, allocation).execute())
        return fleets[-1]

    return sweep


def test_a_router_loads_a_fleet_file_written_by_its_own_source(sweep_source, monkeypatch):
    written = serialization.document

    def branch(config):
        document = written(config)
        document["controller"]["branch_only"] = 1
        return document

    monkeypatch.setattr(serialization, "document", branch)

    fleet = sweep_source(ROOT / "src")

    roles = [engine.role.value for engine in fleet.engines]
    assert roles == ["prefill"] * 2 + ["decode"] * 6
    assert (fleet.advisory, fleet.max_connections) == (True, 4096)


def test_a_source_without_a_benchmark_setting_stops_before_its_router(sweep_source, tmp_path):
    source = tmp_path / "base"
    shutil.copytree(ROOT / "src" / "narwhal", source / "narwhal")
    model = source / "narwhal" / "config" / "model.py"
    text, count = re.subn(r"\n    max_connections: .*", "", model.read_text())
    assert count == 1
    model.write_text(text)

    with pytest.raises(RuntimeError, match="unexpected keyword argument 'max_connections'"):
        sweep_source(source)

    assert not (tmp_path / "out" / "fleet.json").exists()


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
    def interrupted(*_):
        signal.raise_signal(signal.SIGTERM)

    previous = signal.signal(signal.SIGTERM, lambda *_: None)
    plan = tmp_path / "plan.json"
    plan.write_text("{}")
    monkeypatch.setattr(benchmark_runner, "load_plan", lambda path: {"points": []})
    monkeypatch.setattr(benchmark_runner, "run", interrupted)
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

    rows = [{"started_at": 101.0}, {"started_at": 199.5}]

    assert takeover_check.idle_takeovers(rows, records, 12.0) == [1]


def test_a_policy_that_refuses_the_model_volume_skips_only_the_cases_that_mount_it(
    monkeypatch, capsys
):
    mounted = chart_live.Case({"spec": {"volumes": [{"name": "model", **chart_live.CLAIM}]}})
    plain = chart_live.Case({"spec": {}})
    sent = []

    def create(run, namespace, case):
        sent.append(case)
        return False, ""

    cases = {
        "admitted": {"a": mounted},
        "refused": {"b": mounted, "c": plain},
        "forged": {"d": plain},
        "workstation_refused": {},
    }
    for name, found in cases.items():
        monkeypatch.setattr(chart_live, name, lambda *_, found=found: found)
    monkeypatch.setattr(chart_live, "_create", create)
    policy = {"modelVolumeSources": ["hostPath"], "modelHostPathPrefixes": ["/srv"]}

    assert chart_live.check_admission(None, "narwhal", "narwhal", policy) == []
    assert capsys.readouterr().out.splitlines()[1:] == ["- a", "- b"]
    assert sent == [plain, plain]


def test_a_failed_model_download_leaves_no_partial_file(tmp_path, monkeypatch):
    class Response:
        """Response with a connection error."""

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def read(self, *_):
            """Raise a connection error."""
            raise ConnectionResetError("connection lost")

    model = {"filename": "m.gguf", "sha256": "0", "repository": "org/m", "revision": "r"}
    monkeypatch.setattr(chart_e2e, "MODEL_CACHE", tmp_path)
    monkeypatch.setattr(
        chart_e2e,
        "urllib",
        SimpleNamespace(request=SimpleNamespace(urlopen=lambda *_, **__: Response())),
    )

    with pytest.raises(ConnectionResetError):
        chart_e2e.fetch_model(model)

    assert list(tmp_path.iterdir()) == []
