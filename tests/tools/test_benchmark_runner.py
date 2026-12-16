"""Tests for benchmark runs through a Narwhal router, aggregated engines or a framework frontend."""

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

from tools.measurement import benchmark_runner, engine_checks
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
DYNAMO_BUSY = (
    'vllm:num_requests_running{dynamo_component="prefill",model_name="m"} 1.0\n'
    'vllm:num_requests_waiting{dynamo_component="prefill",model_name="m"} 0.0\n'
)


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
    router: bool = False,
    metrics: Callable[[], Response] | None = None,
    models: Callable[[], Response] | None = None,
) -> tuple[Starlette, list[str]]:
    """Fake engine, or fake router, and the list of models its completions received."""
    seen: list[str] = []

    async def completion(request: Request) -> JSONResponse:
        seen.append((await request.json())["model"])
        return JSONResponse({"choices": [{"message": {"content": "ok"}}]})

    routes = [
        Route("/v1/chat/completions", completion, methods=["POST"]),
        Route(
            "/v1/models", lambda _: models() if models else JSONResponse({"data": [{"id": MODEL}]})
        ),
        Route("/metrics", lambda _: metrics() if metrics else PlainTextResponse(IDLE)),
    ]
    if router:
        routes += [
            Route("/ready", lambda _: JSONResponse({"status": "ready"})),
            Route("/narwhal/state", lambda _: JSONResponse(IDLE_STATE)),
        ]
    return Starlette(routes=routes), seen


def status_server(*pages: str) -> Starlette:
    """Fake engine status server whose metrics route returns the given pages, then an idle page."""
    queue = iter(pages)
    return Starlette(routes=[Route("/metrics", lambda _: PlainTextResponse(next(queue, IDLE)))])


@pytest.fixture
def serve() -> Iterator[Callable[[Starlette], str]]:
    """Starter of local HTTP servers for fake engines and routers, stopped after the test."""
    servers: list[Server] = []

    def start(app: Starlette) -> str:
        servers.append(Server(app))
        # A first response can take longer than the short drain timeouts of some tests.
        httpx.get(servers[-1].base, trust_env=False)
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
    base = serve(balancer)
    argv = ["--base", base, "--engine", engines[0], "--engine", engines[1]]
    out = tmp_path / "out"
    argv += ["--model", MODEL, "--plan", str(plan), "--out", str(out)]
    assert benchmark_runner.main(argv) == 0
    record = result(out)
    assert record["condition"] == "completed"
    assert record["readiness"]["engines"] == [
        {"engine": engine, "status": 200, "models": [MODEL]} for engine in ("e1", "e2")
    ]
    assert record["drain"]["condition"] == "idle"
    assert record["drain"]["started_at"] <= record["drain"]["finished_at"]
    assert len(seen) == 4
    assert json.loads(statuses.read_text()) == [200] * 4
    manifest = json.loads((out / "manifest.json").read_text())
    keys = ("router", "load_balancer", "frontend", "engine_metrics")
    assert [manifest[key] for key in keys] == [None, base, None, None]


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


@pytest.mark.parametrize(
    ("flag", "backend"), [("--engine", "sglang"), ("--engine-metrics", "vllm")]
)
def test_engines_refuse_evidence(tmp_path, capsys, monkeypatch, flag, backend):
    plan = {"schema": 1, "points": [], "evidence": {"journal_path": "j"}}
    monkeypatch.setattr(benchmark_runner, "load_plan", lambda _: plan)
    argv = ["--base", "http://127.0.0.1:3", flag, "http://127.0.0.1:1/metrics", "--model", MODEL]
    argv += ["--backend", backend]
    assert benchmark_runner.main([*argv, "--plan", "p", "--out", str(tmp_path / "out")]) == 1
    assert "the runner reads evidence from a router journal" in capsys.readouterr().err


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


def test_idle_wait_needs_every_engine():
    pages = {"idle": IDLE, "busy": BUSY}
    transport = httpx.MockTransport(lambda r: httpx.Response(200, text=pages[r.url.host]))
    with httpx.Client(transport=transport) as client:
        engines = Engines(["http://idle", "http://busy"], "vllm")
        record = engines.wait_idle(client, timeout=0.05, poll_s=0.01)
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


def test_frontend_run(tmp_path, serve, monkeypatch):
    monkeypatch.setattr(engine_checks, "SETTLE_S", 0.05)
    frontend, seen = fake_server()
    plan, statuses = plan_file(tmp_path)
    base = serve(frontend)
    pages = [serve(status_server(DYNAMO_BUSY)) + "/metrics", serve(status_server()) + "/metrics"]
    argv = ["--base", base + "/", "--engine-metrics", pages[0], "--engine-metrics", pages[1]]
    out = tmp_path / "out"
    argv += ["--backend", "vllm", "--model", MODEL, "--plan", str(plan), "--out", str(out)]
    assert benchmark_runner.main(argv) == 0
    record = result(out)
    assert record["condition"] == "completed"
    assert record["readiness"]["frontend"] == {"status": 200, "models": [MODEL]}
    assert record["initial_drain"]["polls"] == 3
    assert record["drain"]["last"] == {"e1": 0.0, "e2": 0.0}
    assert len(seen) == 4
    assert json.loads(statuses.read_text()) == [200] * 4
    manifest = json.loads((out / "manifest.json").read_text())
    keys = ("router", "load_balancer", "frontend", "state_base", "backend")
    assert [manifest[key] for key in keys] == [None, None, base, None, "vllm"]
    assert manifest["engine_metrics"] == pages


@pytest.mark.parametrize(("flag", "path"), [("--engine", ""), ("--engine-metrics", "/metrics")])
@pytest.mark.parametrize(
    ("status", "body", "condition"),
    [
        (200, {"data": []}, "model_mismatch"),
        (200, {"data": [{"id": MODEL}, {"id": "other"}]}, "model_mismatch"),
        (503, {"error": {"message": "not ready"}}, "models_unavailable"),
        (200, {"data": [MODEL]}, "probe_error"),
    ],
)
def test_model_list_blocks_run(tmp_path, serve, flag, path, status, body, condition):
    app, seen = fake_server(models=lambda: JSONResponse(body, status_code=status))
    plan, _ = plan_file(tmp_path)
    url = serve(app)
    argv = ["--base", url, flag, url + path, flag, serve(fake_server()[0]) + path]
    argv += ["--model", MODEL, "--plan", str(plan), "--out", str(tmp_path / "out")]
    assert benchmark_runner.main(argv) == 1
    assert result(tmp_path / "out")["condition"] == condition
    assert seen == []


@pytest.mark.parametrize(
    ("option", "message"),
    [
        (["--engine", "http://127.0.0.1:2"], "are mutually exclusive"),
        (["--state-base", "http://127.0.0.1:2"], "need a Narwhal router"),
        (["--router-token-env", "TOKEN"], "need a Narwhal router"),
        (["--engine-metrics", "HTTP://127.0.0.1:1/metrics/"], "must be different"),
        (["--engine-metrics", "http://127.0.0.1:2/metrics?a=1"], "without embedded credentials"),
        (["--engine-metrics", ""], "without embedded credentials"),
        (["--engine-metrics", "http://127.0.0.1:2"], "path of the metrics page"),
        (["--engine-metrics", "http://127.0.0.1:2/"], "path of the metrics page"),
        (["--backend", "sglang"], "needs --backend vllm"),
    ],
)
def test_engine_metrics_refuse_options(tmp_path, capsys, option, message):
    argv = ["--base", "http://127.0.0.1:3", "--engine-metrics", "http://127.0.0.1:1/metrics"]
    with pytest.raises(SystemExit):
        benchmark_runner.main(
            [*argv, *option, "--model", MODEL, "--plan", "p", "--out", str(tmp_path)]
        )
    assert message in capsys.readouterr().err


def test_metrics_path_kept(serve, monkeypatch):
    monkeypatch.setattr(engine_checks, "SETTLE_S", 0.0)
    app = Starlette(routes=[Route("/system/metrics", lambda _: PlainTextResponse(IDLE))])
    url = serve(app) + "/system/metrics"
    with httpx.Client() as client:
        engines = Engines([url], "vllm", frontend="http://127.0.0.1:1")
        record = engines.wait_idle(client, timeout=5, poll_s=0.01)
    assert record["condition"] == "idle"


def test_frontend_drain_settles(serve, monkeypatch):
    monkeypatch.setattr(engine_checks, "SETTLE_S", 0.05)
    url = serve(status_server(IDLE, BUSY)) + "/metrics"
    with httpx.Client() as client:
        engines = Engines([url], "vllm", frontend="http://127.0.0.1:1")
        record = engines.wait_idle(client, timeout=5, poll_s=0.03)
    assert record["condition"] == "idle"
    assert record["polls"] > 3


def test_engine_metrics_read_without_api_key(serve, monkeypatch):
    monkeypatch.setattr(engine_checks, "SETTLE_S", 0.0)
    with socket.create_server(("127.0.0.1", 0)) as closed:
        monkeypatch.setenv("ALL_PROXY", f"http://127.0.0.1:{closed.getsockname()[1]}")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    seen = []

    def page(request: Request) -> PlainTextResponse:
        seen.append(request.headers.get("authorization"))
        return PlainTextResponse(IDLE)

    url = serve(Starlette(routes=[Route("/metrics", page)])) + "/metrics"
    with httpx.Client(headers={"authorization": "Bearer key"}) as client:
        Engines([url], "vllm", frontend="http://127.0.0.1:1").wait_idle(client, timeout=5)
    assert seen == [None]


def test_frontend_drain_settles_past_deadline(serve, monkeypatch):
    monkeypatch.setattr(engine_checks, "SETTLE_S", 0.5)
    url = serve(status_server(BUSY, BUSY)) + "/metrics"
    with httpx.Client() as client:
        engines = Engines([url], "vllm", frontend="http://127.0.0.1:1")
        record = engines.wait_idle(client, timeout=0.55, poll_s=0.2)

    assert record["condition"] == "idle"


def test_frontend_drain_settles_past_deadline_on_slow_page(serve, monkeypatch):
    monkeypatch.setattr(engine_checks, "SETTLE_S", 0.8)

    def page(_: Request) -> PlainTextResponse:
        threading.Event().wait(0.15)
        return PlainTextResponse(IDLE)

    url = serve(Starlette(routes=[Route("/metrics", page)])) + "/metrics"
    with httpx.Client() as client:
        engines = Engines([url], "vllm", frontend="http://127.0.0.1:1")
        record = engines.wait_idle(client, timeout=0.4, poll_s=0.02)

    assert record["condition"] == "idle"


def test_frontend_drain_idle_after_deadline_times_out(serve, monkeypatch):
    monkeypatch.setattr(engine_checks, "SETTLE_S", 0.05)
    url = serve(status_server(BUSY)) + "/metrics"
    with httpx.Client() as client:
        engines = Engines([url], "vllm", frontend="http://127.0.0.1:1")
        record = engines.wait_idle(client, timeout=0.2, poll_s=0.4)

    assert record["condition"] == "timeout"


def test_frontend_drain_waits_a_second(serve):
    url = serve(status_server()) + "/metrics"
    with httpx.Client() as client:
        engines = Engines([url], "vllm", frontend="http://127.0.0.1:1")
        record = engines.wait_idle(client, timeout=5, poll_s=0.05)

    assert record["condition"] == "idle"
    assert record["elapsed_s"] >= 1.0


def test_frontend_drain_of_slow_busy_pages_times_out(serve, monkeypatch):
    monkeypatch.setattr(engine_checks, "SETTLE_S", 0.5)

    def page(_: Request) -> PlainTextResponse:
        threading.Event().wait(0.3)
        return PlainTextResponse(BUSY)

    base = serve(Starlette(routes=[Route("/{engine}", page)]))
    with httpx.Client() as client:
        engines = Engines([f"{base}/{i}" for i in range(2)], "vllm", frontend="http://127.0.0.1:1")
        record = engines.wait_idle(client, timeout=0.3, poll_s=0.02)

    assert record["condition"] == "timeout"
    assert record["last"] == {"e1": 1.0, "e2": 1.0}


def test_idle_wait_on_slow_busy_engine_times_out(serve):
    def page(_: Request) -> PlainTextResponse:
        threading.Event().wait(0.03)
        return PlainTextResponse(BUSY)

    url = serve(Starlette(routes=[Route("/metrics", page)]))
    with httpx.Client() as client:
        record = Engines([url], "vllm").wait_idle(client, timeout=0.01, poll_s=0.01)

    assert record["condition"] == "timeout"
    assert record["last"] == {"e1": 1.0}


def test_hung_pages_hold_drain_one_settle(serve, monkeypatch):
    monkeypatch.setattr(engine_checks, "SETTLE_S", 0.5)
    release = threading.Event()
    reads: list[str] = []

    def page(request: Request) -> PlainTextResponse:
        reads.append(request.url.path)
        if request.url.path != "/1" and reads.count(request.url.path) > 1:
            release.wait(5)
        return PlainTextResponse(IDLE)

    base = serve(Starlette(routes=[Route("/{engine}", page)]))
    with httpx.Client() as client:
        engines = Engines([f"{base}/{i}" for i in range(4)], "vllm", frontend="http://127.0.0.1:1")
        record = engines.wait_idle(client, timeout=0.3, poll_s=0.02)
    release.set()

    assert record["condition"] == "metrics_missing"
    assert record["last"] == {"e1": None, "e2": 0.0, "e3": None, "e4": None}
    assert record["elapsed_s"] < 1.0


def test_hung_read_retried_before_deadline(serve, monkeypatch):
    monkeypatch.setattr(engine_checks, "READ_S", 0.3)
    release = threading.Event()
    reads: list[int] = []

    def page(_: Request) -> PlainTextResponse:
        reads.append(1)
        if len(reads) == 1:
            release.wait(5)
        threading.Event().wait(0.15)
        return PlainTextResponse(IDLE)

    url = serve(Starlette(routes=[Route("/metrics", page)]))
    with httpx.Client() as client:
        record = Engines([url], "vllm").wait_idle(client, timeout=2, poll_s=0.01)
    release.set()

    assert record["condition"] == "idle"
    assert record["polls"] == 2


def test_non_finite_gauge_as_text():
    page = "vllm:num_requests_running NaN\nvllm:num_requests_waiting 0.0\n"
    transport = httpx.MockTransport(lambda _: httpx.Response(200, text=page))
    with httpx.Client(transport=transport) as client:
        record = Engines(["http://e1"], "vllm").wait_idle(client, timeout=0.05, poll_s=0.01)
    assert record["condition"] == "timeout"
    assert record["last"] == {"e1": "nan"}
    json.dumps(record, allow_nan=False)


@pytest.mark.parametrize("option", [["--base", ""], ["--state-base", ""], ["--engine", ""]])
def test_empty_url_is_refused(tmp_path, capsys, option):
    argv = ["--base", "http://127.0.0.1:3", *option, "--model", MODEL, "--plan", "p"]
    with pytest.raises(SystemExit):
        benchmark_runner.main([*argv, "--out", str(tmp_path)])
    assert "must be an HTTP URL" in capsys.readouterr().err
