"""Tests for benchmark runs through a Narwhal router and across aggregated engines."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route

from tools.measurement import benchmark_runner
from tools.measurement.engine_spread import LocalServer, queued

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


def fake_server(status: int = 200, router: bool = False) -> tuple[Starlette, list[str]]:
    seen: list[str] = []

    async def completion(request: Request) -> JSONResponse:
        seen.append((await request.json())["model"])
        return JSONResponse({"choices": [{"message": {"content": "ok"}}]}, status_code=status)

    routes = [
        Route("/v1/chat/completions", completion, methods=["POST"]),
        Route("/v1/models", lambda _: JSONResponse({"data": [{"id": MODEL}]})),
        Route("/metrics", lambda _: PlainTextResponse("vllm:num_requests_running 0.0\n")),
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
    servers: list[LocalServer] = []

    def start(app: Starlette) -> str:
        server = LocalServer(app)
        server.start()
        servers.append(server)
        return server.base

    yield start
    for server in servers:
        server.stop()


def plan_file(tmp_path: Path) -> tuple[Path, Path]:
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
    return json.loads((out / "p1" / "result.json").read_text())


def test_router_run(tmp_path, serve):
    app, seen = fake_server(router=True)
    plan, _ = plan_file(tmp_path)
    argv = ["--base", serve(app), "--model", MODEL, "--plan", str(plan)]
    assert benchmark_runner.main([*argv, "--out", str(tmp_path / "out")]) == 0
    assert result(tmp_path / "out")["condition"] == "completed"
    assert len(seen) == 4


def test_engines_share_requests(tmp_path, serve):
    first, first_seen = fake_server()
    second, second_seen = fake_server()
    plan, statuses = plan_file(tmp_path)
    argv = ["--engine", serve(first), "--engine", serve(second), "--model", MODEL]
    assert benchmark_runner.main([*argv, "--plan", str(plan), "--out", str(tmp_path / "out")]) == 0
    record = result(tmp_path / "out")
    assert record["condition"] == "completed"
    assert record["engine_requests"] == [2, 2]
    assert record["drain"]["condition"] == "idle"
    assert len(first_seen) == len(second_seen) == 2
    assert json.loads(statuses.read_text()) == [200] * 4


def test_engine_refusals_reach_client(tmp_path, serve):
    refusing, _ = fake_server(status=429)
    plan, statuses = plan_file(tmp_path)
    argv = ["--engine", serve(refusing), "--model", MODEL, "--plan", str(plan)]
    assert benchmark_runner.main([*argv, "--out", str(tmp_path / "out")]) == 0
    assert json.loads(statuses.read_text()) == [429] * 4


def test_wrong_engine_model_blocks_run(tmp_path, serve):
    app, seen = fake_server()
    plan, _ = plan_file(tmp_path)
    argv = ["--engine", serve(app), "--model", "other", "--plan", str(plan)]
    assert benchmark_runner.main([*argv, "--out", str(tmp_path / "out")]) == 1
    assert result(tmp_path / "out")["condition"] == "model_mismatch"
    assert seen == []


def test_engines_reject_router_options(tmp_path):
    argv = ["--engine", "http://127.0.0.1:1", "--router-token-env", "T", "--model", MODEL]
    with pytest.raises(SystemExit):
        benchmark_runner.main([*argv, "--plan", "p", "--out", str(tmp_path / "out")])


@pytest.mark.parametrize(
    ("page", "expected"),
    [
        ('vllm:num_requests_running{model_name="m"} 2.0\nvllm:num_requests_waiting 1.0\n', 3.0),
        ("sglang:num_running_reqs 0.0\nsglang:num_queue_reqs 0.0\n", 0.0),
        ("process_cpu_seconds_total 4.0\n", None),
    ],
)
def test_queued(page, expected):
    assert queued(page) == expected
