"""Local proxy that spreads benchmark requests over aggregated engines without a Narwhal router."""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route

# Running and waiting request gauges of vLLM, SGLang and TensorRT-LLM.
QUEUE_SERIES = (
    "vllm:num_requests_running",
    "vllm:num_requests_waiting",
    "sglang:num_running_reqs",
    "sglang:num_queue_reqs",
    "trtllm_num_requests_running",
    "trtllm_num_requests_waiting",
)
HOP_HEADERS = {
    "connection",
    "content-length",
    "host",
    "keep-alive",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
START_TIMEOUT_S = 10.0


def queued(text: str) -> float | None:
    """Sum of the running and waiting request gauges in a Prometheus page, or None without them."""
    total = None
    for line in text.splitlines():
        name = line.split("{", 1)[0].split(" ", 1)[0]
        if name in QUEUE_SERIES:
            total = (total or 0.0) + float(line.rsplit(" ", 1)[-1])
    return total


class LocalServer:
    """HTTP server of an app on a free local port, run in a background thread."""

    def __init__(self, app: Starlette):
        self.base = ""
        self._server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
        )
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def start(self) -> None:
        """Start the server and set its base URL."""
        self._thread.start()
        deadline = time.monotonic() + START_TIMEOUT_S
        while not self._server.started:
            if not self._thread.is_alive() or time.monotonic() > deadline:
                raise OSError("local server did not start")
            time.sleep(0.01)
        port = self._server.servers[0].sockets[0].getsockname()[1]
        self.base = f"http://127.0.0.1:{port}"

    def stop(self) -> None:
        """Stop the server."""
        self._server.should_exit = True
        if self._thread.is_alive():
            self._thread.join()


class EngineSpread:
    """Proxy on a local port that sends each request to the next engine in turn."""

    def __init__(self, engines: list[str]):
        if not engines:
            raise ValueError("engine spread needs at least one engine URL")
        self.engines = [url.rstrip("/") for url in engines]
        self.in_flight = 0
        self.sent = [0] * len(self.engines)
        self._next = 0
        self._lock = threading.Lock()
        self._client: httpx.AsyncClient | None = None
        self._server = LocalServer(
            Starlette(
                routes=[Route("/{path:path}", self._forward, methods=["GET", "POST"])],
                lifespan=self._lifespan,
            )
        )

    @contextlib.asynccontextmanager
    async def _lifespan(self, _: Starlette) -> AsyncIterator[None]:
        limits = httpx.Limits(max_connections=None, max_keepalive_connections=None)
        async with httpx.AsyncClient(timeout=None, trust_env=False, limits=limits) as client:
            self._client = client
            yield

    @property
    def base(self) -> str:
        """URL of the proxy, set once it has started."""
        return self._server.base

    def start(self) -> None:
        """Start the proxy."""
        self._server.start()

    def stop(self) -> None:
        """Stop the proxy."""
        self._server.stop()

    def _count(self, change: int) -> None:
        with self._lock:
            self.in_flight += change

    def _pick(self) -> int:
        with self._lock:
            index = self._next
            self._next = (index + 1) % len(self.engines)
            self.sent[index] += 1
            return index

    def take_counts(self) -> list[int]:
        """Requests sent to each engine since the last call."""
        with self._lock:
            counts, self.sent = self.sent, [0] * len(self.engines)
            return counts

    async def _forward(self, request: Request) -> Response:
        assert self._client is not None
        engine = self.engines[self._pick() if request.method == "POST" else 0]
        query = f"?{request.url.query}" if request.url.query else ""
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_HEADERS}
        body = await request.body()
        self._count(1)
        try:
            upstream = await self._client.send(
                self._client.build_request(
                    request.method, engine + request.url.path + query, headers=headers, content=body
                ),
                stream=True,
            )
        except httpx.HTTPError as error:
            self._count(-1)
            return Response(f"engine request failed: {error}", status_code=502)

        async def relay() -> AsyncIterator[bytes]:
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:
                await upstream.aclose()
                self._count(-1)

        return StreamingResponse(
            relay(),
            status_code=upstream.status_code,
            headers={k: v for k, v in upstream.headers.items() if k.lower() not in HOP_HEADERS},
        )

    def probe(self, client: httpx.Client, model: str) -> dict:
        """Readiness record of the engines, each required to serve only the model."""
        result: dict[str, Any] = {"engines": []}
        condition = "ready"
        for index, engine in enumerate(self.engines, 1):
            item: dict[str, Any] = {"engine": f"e{index}"}
            try:
                response = client.get(engine + "/v1/models")
                item["status"] = response.status_code
                served = [entry.get("id") for entry in response.json()["data"]]
                item["models"] = served
                if response.status_code != 200:
                    condition = "models_unavailable"
                elif served != [model]:
                    condition = "model_mismatch"
            except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as error:
                item["error"] = str(error)
                condition = "probe_error"
            result["engines"].append(item)
        result["condition"] = condition
        return result

    def wait_idle(self, client: httpx.Client, timeout: float, poll_s: float = 0.25) -> dict:
        """Wait until no request is in flight and every engine reports an empty queue."""
        start = time.monotonic()
        result: dict[str, Any] = {"condition": "timeout", "polls": 0}
        while True:
            queues: dict[str, float | None] = {}
            try:
                for index, engine in enumerate(self.engines, 1):
                    response = client.get(engine + "/metrics")
                    queues[f"e{index}"] = (
                        queued(response.text) if response.status_code == 200 else None
                    )
            except (httpx.HTTPError, ValueError) as error:
                result["condition"] = "metrics_error"
                result["error"] = str(error)
                break
            result["polls"] += 1
            result["last"] = {"in_flight": self.in_flight, "engine_queues": queues}
            if self.in_flight == 0 and not any(queues.values()):
                result["condition"] = "idle"
                break
            if time.monotonic() - start >= timeout:
                break
            time.sleep(poll_s)
        result["elapsed_s"] = time.monotonic() - start
        return result
