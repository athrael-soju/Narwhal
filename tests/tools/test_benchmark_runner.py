"""Tests for benchmark runs through a Narwhal router and across aggregated engines."""

from __future__ import annotations

import json
import socket
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from tools.measurement import benchmark_runner
from tools.measurement.engine_checks import Engines, queue_series, queued

MODEL = "m"
CLIENT = """
import json, sys
import httpx
base, model, out = sys.argv[1:4]
statuses = [
    httpx.post(base + "/v1/chat/completions", json={"model": model, "messages": []}).status_code
    for _ in range(4)
]
open(out, "w").write(json.dumps(statuses))
"""
IDLE_STATE = {
    "admission": {"inflight": 0, "queued": 0, "waiting_prefill": 0, "waiting_decode": 0},
    "serving": {"http_retained": 0},
    "resident": {},
}
IDLE = "vllm:num_requests_running 0.0\nvllm:num_requests_waiting 0.0\n"
BUSY = 'vllm:num_requests_running{model_name="m"} 1.0\nvllm:num_requests_waiting 0.0\n'


class _ReadyServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.ready = threading.Event()

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        self.ready.set()


class Server:
    """Starlette app on a free local port, run in a background thread."""

    def __init__(self, app: Starlette):
        listener = socket.create_server(("127.0.0.1", 0))
        self.base = f"http://127.0.0.1:{listener.getsockname()[1]}"
        self._server = _ReadyServer(uvicorn.Config(app, log_level="warning"))
        self._thread = threading.Thread(
            target=self._server.run, kwargs={"sockets": [listener]}, daemon=True
        )
        self._thread.start()
        assert self._server.ready.wait(timeout=5.0)

    def stop(self) -> None:
        """Stop the server."""
        self._server.should_exit = True
        self._thread.join()


def fake_server(
    router: bool = False, metrics: Callable[[], Response] | None = None
) -> tuple[Starlette, list[str]]:
    """Fake engine, or fake router, and the list of models its completions received."""
    seen: list[str] = []

    async def completion(request: Request) -> JSONResponse:
        seen.append((await request.json())["model"])
        return JSONResponse({"choices": [{"message": {"content": "ok"}}]})

    routes = [
        Route("/v1/chat/completions", completion, methods=["POST"]),
        Route("/v1/models", lambda _: JSONResponse({"data": [{"id": MODEL}]})),
        Route("/metrics", lambda _: metrics() if metrics else PlainTextResponse(IDLE)),
    ]
    if router:
        routes += [
            Route("/ready", lambda _: JSONResponse({"status": "ready"})),
            Route("/narwhal/state", lambda _: JSONResponse(IDLE_STATE)),
        ]
    return Starlette(routes=routes), seen


@pytest.fixture
def serve() -> Iterator[Callable[[Starlette], str]]:
    """Starter of local HTTP servers for fake engines and routers, stopped after the test."""
    servers: list[Server] = []

    def start(app: Starlette) -> str:
        servers.append(Server(app))
        return servers[-1].base

    yield start
    for server in servers:
        server.stop()


def plan_file(tmp_path: Path) -> tuple[Path, Path]:
    """Plan of one point whose client sends four completions, and the file of their statuses."""
    script = tmp_path / "client.py"
    script.write_text(CLIENT)
    statuses = tmp_path / "statuses.json"
    plan = {
        "schema": 1,
        "points": [
            {
                "id": "p1",
                "workload": {"requests": 4},
                "client_argv": [sys.executable, str(script), "{base}", "{model}", str(statuses)],
                "client_timeout_s": 30,
                "drain_timeout_s": 5,
            }
        ],
    }
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan))
    return path, statuses


def result(out: Path) -> dict:
    """Result record of the plan's point."""
    return json.loads((out / "p1" / "result.json").read_text())


def test_router_run(tmp_path, serve):
    app, seen = fake_server(router=True)
    plan, _ = plan_file(tmp_path)
    argv = ["--base", serve(app), "--model", MODEL, "--plan", str(plan)]
    assert benchmark_runner.main([*argv, "--out", str(tmp_path / "out")]) == 0
    assert result(tmp_path / "out")["condition"] == "completed"
    assert len(seen) == 4


def test_engine_run(tmp_path, serve):
    balancer, seen = fake_server()
    plan, statuses = plan_file(tmp_path)
    engines = [serve(fake_server()[0]), serve(fake_server()[0])]
    argv = ["--base", serve(balancer), "--engine", engines[0], "--engine", engines[1]]
    out = tmp_path / "out"
    argv += ["--model", MODEL, "--plan", str(plan), "--out", str(out)]
    assert benchmark_runner.main(argv) == 0
    record = result(out)
    assert record["condition"] == "completed"
    assert [e["models"] for e in record["readiness"]["engines"]] == [[MODEL], [MODEL]]
    assert record["drain"]["condition"] == "idle"
    assert record["drain"]["started_at"] <= record["drain"]["finished_at"]
    assert len(seen) == 4
    assert json.loads(statuses.read_text()) == [200] * 4


def test_wrong_engine_model_blocks_run(tmp_path, serve):
    app, seen = fake_server()
    plan, _ = plan_file(tmp_path)
    url = serve(app)
    argv = ["--base", url, "--engine", url, "--model", "other", "--plan", str(plan)]
    assert benchmark_runner.main([*argv, "--out", str(tmp_path / "out")]) == 1
    assert result(tmp_path / "out")["condition"] == "model_mismatch"
    assert seen == []


def test_idle_wait_holds_while_queued(serve):
    pages = iter([BUSY, BUSY, BUSY])
    app, _ = fake_server(metrics=lambda: PlainTextResponse(next(pages, IDLE)))
    with httpx.Client() as client:
        record = Engines([serve(app)], "vllm").wait_idle(client, timeout=5, poll_s=0.01)
    assert record["condition"] == "idle"
    assert record["polls"] == 4


@pytest.mark.parametrize(
    ("status", "page"),
    [(404, "not found"), (200, "vllm:num_requests_running 0.0\n"), (200, "{not prometheus}")],
)
def test_missing_gauge_is_not_idle(serve, status, page):
    app, _ = fake_server(metrics=lambda: PlainTextResponse(page, status_code=status))
    with httpx.Client() as client:
        record = Engines([serve(app)], "vllm").wait_idle(client, timeout=0.05, poll_s=0.01)
    assert record["condition"] == "metrics_missing"
    assert record["last"] == {"e1": None}


@pytest.mark.parametrize(
    ("option", "message"),
    [
        (["--state-base", "http://127.0.0.1:2"], "need a Narwhal router"),
        (["--router-token-env", "TOKEN"], "need a Narwhal router"),
        (["--engine", "http://127.0.0.1:1"], "must be different"),
        (["--engine", "HTTP://127.0.0.1:1/"], "must be different"),
    ],
)
def test_engines_refuse_router_options(tmp_path, capsys, option, message):
    argv = ["--base", "http://127.0.0.1:3", "--engine", "http://127.0.0.1:1", *option]
    with pytest.raises(SystemExit):
        benchmark_runner.main([*argv, "--model", MODEL, "--plan", "p", "--out", str(tmp_path)])
    assert message in capsys.readouterr().err


def test_engines_refuse_evidence(tmp_path, capsys, monkeypatch):
    plan = {"schema": 1, "points": [], "evidence": {"journal_path": "j"}}
    monkeypatch.setattr(benchmark_runner, "load_plan", lambda _: plan)
    argv = ["--base", "http://127.0.0.1:3", "--engine", "http://127.0.0.1:1", "--model", MODEL]
    assert benchmark_runner.main([*argv, "--plan", "p", "--out", str(tmp_path / "out")]) == 1
    assert "evidence reads a router journal" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("page", "expected"),
    [
        ('vllm:num_requests_running{model_name="m"} 2.0\nvllm:num_requests_waiting 1.0\n', 3.0),
        (IDLE, 0.0),
        ("vllm:num_requests_running 1.0\nvllm:num_requests_waiting -1.0\n", 2.0),
        ("vllm:num_requests_running 0.0\n", None),
        ("process_cpu_seconds_total 4.0\n", None),
    ],
)
def test_queued(page, expected):
    assert queued(page, ("vllm:num_requests_running", "vllm:num_requests_waiting")) == expected


def test_idle_wait_needs_every_engine(serve):
    idle, _ = fake_server()
    busy, _ = fake_server(metrics=lambda: PlainTextResponse(BUSY))
    with httpx.Client() as client:
        engines = Engines([serve(idle), serve(busy)], "vllm")
        record = engines.wait_idle(client, timeout=0.25, poll_s=0.01)
    assert record["condition"] == "timeout"
    assert record["last"] == {"e1": 0.0, "e2": 1.0}


def test_refused_engine_is_not_idle():
    with socket.create_server(("127.0.0.1", 0)) as closed:
        url = f"http://127.0.0.1:{closed.getsockname()[1]}"
    with httpx.Client() as client:
        record = Engines([url], "vllm").wait_idle(client, timeout=0.05, poll_s=0.01)
    assert record["condition"] == "metrics_missing"


def test_tensorrt_llm_queue_series():
    path, names = queue_series("trtllm")
    assert path == "/prometheus/metrics"
    assert names == ("trtllm_num_requests_running", "trtllm_num_requests_waiting")


def test_backend_needs_engines(tmp_path, capsys):
    argv = ["--base", "http://127.0.0.1:3", "--backend", "vllm", "--model", MODEL]
    with pytest.raises(SystemExit):
        benchmark_runner.main([*argv, "--plan", "p", "--out", str(tmp_path)])
    assert "--backend requires --engine" in capsys.readouterr().err


GPU = "GPU-00000000-0000-0000-0000-000000000000"
OTHER = "GPU-00000000-0000-0000-0000-000000000001"
EXPORTER = "http://10.0.1.1:9400/metrics"
EVIDENCE = {
    "journal_path": "journal.jsonl",
    "fleet_path": "fleet.json",
    "profiles_path": "profiles.json",
    "sample_interval_s": 1,
    "engine_metrics_urls": {"n1": "http://10.0.1.1:8001/metrics"},
}


@pytest.mark.parametrize(
    "exporters",
    [
        {"n2": {"url": EXPORTER, "gpus": [GPU]}},
        {"n1": {"url": "10.0.1.1:9400/metrics", "gpus": [GPU]}},
        {"n1": {"url": EXPORTER, "gpus": []}},
        {"n1": {"url": EXPORTER, "gpus": [""]}},
        {"n1": {"url": EXPORTER, "gpus": ["0"]}},
        {"n1": {"url": EXPORTER, "gpus": ["GPU-0"]}},
        {"n1": {"url": EXPORTER, "gpus": [f"{GPU}/1/0"]}},
        [],
        {"n1": EXPORTER},
        {"n1": {"gpus": [GPU]}},
        {"n1": {"url": EXPORTER, "gpus": {GPU: 0}}},
        {"n1": {"url": EXPORTER, "gpus": [0]}},
        {"n1": {"url": EXPORTER, "gpus": [GPU]}, "n2": {"url": EXPORTER, "gpus": [GPU]}},
    ],
    ids=[
        "unknown-engine",
        "not-http",
        "no-gpu",
        "empty-gpu",
        "index",
        "short-uuid",
        "uuid-suffix",
        "not-a-map",
        "not-an-object",
        "no-url",
        "gpu-map",
        "gpu-number",
        "extra-engine",
    ],
)
def test_evidence_refuses_an_unusable_gpu_exporter(tmp_path, exporters, benchmark_identity):
    path, _ = plan_file(tmp_path)
    evidence = EVIDENCE | {"identity": benchmark_identity, "gpu_metrics": exporters}
    path.write_text(json.dumps(json.loads(path.read_text()) | {"evidence": evidence}))

    with pytest.raises(ValueError, match=r"evidence\.gpu_metrics"):
        benchmark_runner.load_plan(path)


def test_evidence_refuses_gpu_exporters_that_miss_an_engine(tmp_path, benchmark_identity):
    path, _ = plan_file(tmp_path)
    urls = EVIDENCE["engine_metrics_urls"] | {"n2": "http://10.0.1.2:8001/metrics"}
    exporters = {"n1": {"url": EXPORTER, "gpus": [GPU]}}
    evidence = EVIDENCE | {
        "identity": benchmark_identity,
        "engine_metrics_urls": urls,
        "gpu_metrics": exporters,
    }
    path.write_text(json.dumps(json.loads(path.read_text()) | {"evidence": evidence}))

    with pytest.raises(ValueError, match=r"evidence\.gpu_metrics"):
        benchmark_runner.load_plan(path)


@pytest.mark.parametrize(
    "exporters",
    [
        {"n1": {"url": EXPORTER, "gpus": [GPU]}, "n2": {"url": EXPORTER, "gpus": [GPU]}},
        {"n1": {"url": EXPORTER, "gpus": [GPU, GPU]}, "n2": {"url": EXPORTER, "gpus": [OTHER]}},
    ],
    ids=["two-engines", "one-engine"],
)
def test_evidence_refuses_a_repeated_gpu(tmp_path, benchmark_identity, exporters):
    path, _ = plan_file(tmp_path)
    urls = EVIDENCE["engine_metrics_urls"] | {"n2": "http://10.0.1.2:8001/metrics"}
    evidence = EVIDENCE | {
        "identity": benchmark_identity,
        "engine_metrics_urls": urls,
        "gpu_metrics": exporters,
    }
    path.write_text(json.dumps(json.loads(path.read_text()) | {"evidence": evidence}))

    with pytest.raises(ValueError, match="more than once"):
        benchmark_runner.load_plan(path)


@pytest.mark.parametrize(
    "exporters", [{"n1": {"url": EXPORTER, "gpus": [GPU]}}, {}], ids=["exporter", "none"]
)
def test_evidence_accepts_gpu_exporters(tmp_path, benchmark_identity, exporters):
    path, _ = plan_file(tmp_path)
    evidence = EVIDENCE | {"identity": benchmark_identity, "gpu_metrics": exporters}
    path.write_text(json.dumps(json.loads(path.read_text()) | {"evidence": evidence}))

    assert benchmark_runner.load_plan(path)["evidence"]["gpu_metrics"] == exporters


def test_router_run_gives_the_evidence_collector_the_attainment_slo(
    tmp_path, serve, monkeypatch, benchmark_identity
):
    slos = []

    class Collector:
        """Evidence collector that records the SLO it receives."""

        def __init__(self, *arguments: object) -> None:
            slos.append(arguments[5])

        def start(self) -> None:
            """Start nothing."""

        def finish(self) -> dict:
            """Evidence without diagnostics."""
            return {"diagnostics": []}

    path, _ = plan_file(tmp_path)
    slo = {"ttft_s": 0.5, "tpot_s": 0.1}
    evidence = EVIDENCE | {"identity": benchmark_identity}
    plan = json.loads(path.read_text()) | {"evidence": evidence, "attainment": slo}
    monkeypatch.setattr(benchmark_runner, "load_plan", lambda _: plan)
    monkeypatch.setattr(benchmark_runner, "EvidenceCollector", Collector)
    app, _ = fake_server(router=True)
    argv = ["--base", serve(app), "--model", MODEL, "--plan", str(path)]

    assert benchmark_runner.main([*argv, "--out", str(tmp_path / "out")]) == 0
    assert slos == [slo]
