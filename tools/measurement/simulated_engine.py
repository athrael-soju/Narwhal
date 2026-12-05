"""Simulated engine that speaks the HTTP protocol of each backend at a fixed token pace."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import signal
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from typing import Any, NamedTuple, Protocol, cast

import httptools

DESCRIPTION = (
    "Serve one simulated engine that speaks the HTTP protocol of a backend at a fixed token pace, "
    "until SIGTERM."
)

SIMULATED_VERSION = "simulated"
LATE_TICKS_METRIC = "simulated_engine_late_ticks_total"
ACTIVE_METRIC = "simulated_engine_active_streams"
PEAK_METRIC = "simulated_engine_peak_streams"
MAX_MODEL_LEN = 131072
BLOCK_TOKENS = 16
LAST_CHUNK = b"0\r\n\r\n"
DONE_FRAME = b"data: [DONE]\n\n"
EVENT_STREAM = "text/event-stream; charset=utf-8"
METRICS_TYPE = "text/plain; version=0.0.4; charset=utf-8"
BACKLOG = 4096
TOKEN_IDS = tuple(b"[%d]" % (1000 + i) for i in range(1000))


def compact(value: object) -> bytes:
    """Compact JSON encoding of a value."""
    return json.dumps(value, separators=(",", ":")).encode()


def chunk(frame: bytes) -> bytes:
    """A frame in HTTP chunked transfer encoding."""
    return b"%x\r\n" % len(frame) + frame + b"\r\n"


def tokenize(body: Mapping[str, Any]) -> list[int]:
    """Token IDs of a request body, one for each character of its text."""
    if "messages" in body:
        text = "".join(
            message["content"]
            for message in body["messages"]
            if isinstance(message.get("content"), str)
        )
        return [ord(c) for c in text]
    prompt = body.get("prompt", "")
    if isinstance(prompt, str):
        return [ord(c) for c in prompt]
    return list(prompt)


def error(status: int, message: str, kind: str) -> Reply:
    """Error reply in the OpenAI error format."""
    return Reply(
        status, body=compact({"error": {"message": message, "type": kind, "code": status}})
    )


def head(status: int, content_type: str, framing: bytes) -> bytes:
    """Status line and headers of an HTTP response."""
    return b"HTTP/1.1 %d %s\r\ncontent-type: %s\r\n%s\r\n" % (
        status,
        HTTPStatus(status).phrase.encode(),
        content_type.encode(),
        framing,
    )


def _ignore() -> None:
    return None


class DecodeStream:
    """Pre-rendered SSE frames of one streamed completion."""

    def __init__(
        self,
        *,
        request_id: str,
        model: str,
        created: int,
        prompt_ids: list[int],
        max_tokens: int,
        return_token_ids: bool,
        include_usage: bool,
    ) -> None:
        identity = b'data: {"id":%s,"object":"text_completion","created":%d,"model":%s' % (
            compact("cmpl-" + request_id),
            created,
            compact(model),
        )
        self._frame = identity.replace(b"%", b"%%") + (
            b',"choices":[{"index":0,"text":" t%d","logprobs":null,"finish_reason":%s,'
            b'"stop_reason":null,"prompt_token_ids":%s,"token_ids":%s}]}\n\n'
        )
        self._prompt = compact(prompt_ids) if return_token_ids else b"null"
        self._ids = return_token_ids
        self._next = 0
        self._count = max_tokens
        usage = compact(
            {
                "prompt_tokens": len(prompt_ids),
                "total_tokens": len(prompt_ids) + max_tokens,
                "completion_tokens": max_tokens,
            }
        )
        self._tail = [identity + b',"choices":[],"usage":%s}\n\n' % usage] if include_usage else []
        self._tail.append(DONE_FRAME)
        self.on_finish: Callable[[], None] = _ignore

    @property
    def remaining(self) -> int:
        """Tokens not yet sent."""
        return self._count - self._next

    def take(self, count: int) -> list[bytes]:
        """Next token frames, up to a count."""
        start = self._next
        self._next = stop = min(start + count, self._count)
        return [self._token(i) for i in range(start, stop)]

    def tail(self) -> list[bytes]:
        """Closing frames, with the usage frame when the request asked for it."""
        return list(self._tail)

    def _token(self, i: int) -> bytes:
        return self._frame % (
            i % 10,
            b'"length"' if i == self._count - 1 else b"null",
            self._prompt if i == 0 else b"null",
            TOKEN_IDS[i % 1000] if self._ids else b"null",
        )


@dataclass
class Reply:
    """Response of the simulated engine, with a body or a decode stream."""

    status: int
    content_type: str = "application/json"
    body: bytes = b""
    stream: DecodeStream | None = None


def handoff(params: object) -> bool:
    """Whether KV transfer parameters name a remote engine and its blocks."""
    return (
        isinstance(params, dict)
        and isinstance(params.get("remote_engine_id"), str)
        and params["remote_engine_id"] != ""
        and isinstance(params.get("remote_block_ids"), list)
    )


def _room_error(payload: dict[str, Any]) -> Reply | None:
    """Error reply for an SGLang request without a bootstrap room."""
    if type(payload.get("bootstrap_room")) is not int:
        return error(
            400, "Disaggregated request received without bootstrap room id", "BadRequestError"
        )
    return None


class VllmWire:
    """Routes, metrics and KV transfer fields of vLLM."""

    def route(
        self, engine: SimulatedEngine, method: str, path: str, body: bytes, query: str = ""
    ) -> Reply | None:
        """Reply to the vLLM version route."""
        if (method, path) == ("GET", "/version"):
            return Reply(200, body=compact({"version": SIMULATED_VERSION}))
        return None

    def engine_metrics(self, engine: SimulatedEngine) -> str:
        """Process start time gauge reported by vLLM."""
        return (
            "# HELP process_start_time_seconds Start time of the process since unix epoch in "
            "seconds.\n"
            "# TYPE process_start_time_seconds gauge\n"
            f"process_start_time_seconds {engine.process_start_time_seconds!r}\n"
        )

    def request_id(self, headers: Mapping[str, str], payload: dict[str, Any]) -> str | None:
        """Request ID from the x-request-id header."""
        return headers.get("x-request-id")

    async def admit(self, engine: SimulatedEngine, payload: dict[str, Any]) -> Reply | None:
        """Admit every request."""
        return None

    def decode_error(self, payload: dict[str, Any]) -> Reply | None:
        """Error reply for invalid kv_transfer_params."""
        params = payload.get("kv_transfer_params")
        if params is not None and not handoff(params):
            return error(400, "invalid kv_transfer_params", "BadRequestError")
        return None

    def prefill_fields(
        self, engine: SimulatedEngine, rid: str, payload: dict[str, Any], prompt: int
    ) -> dict[str, Any]:
        """KV transfer parameters that hand the prompt's blocks to a decode engine."""
        params = payload.get("kv_transfer_params")
        if not isinstance(params, dict) or not params.get("do_remote_decode"):
            return {}
        return {
            "kv_transfer_params": {
                "do_remote_prefill": True,
                "do_remote_decode": False,
                "remote_block_ids": list(range(math.ceil(prompt / BLOCK_TOKENS))),
                "remote_engine_id": f"sim-{engine.iid}",
                "remote_request_id": rid,
                "remote_host": "127.0.0.1",
                "remote_port": engine.port,
                "tp_size": 1,
            }
        }


class SglangWire:
    """SGLang routes, metrics, role switch and bootstrap rooms."""

    def route(
        self, engine: SimulatedEngine, method: str, path: str, body: bytes, query: str = ""
    ) -> Reply | None:
        """Reply to the SGLang server info, cache flush and role switch routes."""
        if (method, path) == ("GET", "/server_info"):
            state = {"disaggregation_mode": engine.role, "decode_cuda_graph_memory_gb": 0.0}
            return Reply(
                200,
                body=compact(
                    {
                        "version": SIMULATED_VERSION,
                        "disaggregation_mode": "prefill",
                        "api_key": None,
                        "internal_states": [state],
                    }
                ),
            )
        if (method, path) in (("GET", "/flush_cache"), ("POST", "/flush_cache")):
            return Reply(200, "text/plain", b"Cache flushed.")
        if (method, path) == ("POST", "/pd_role_switch"):
            try:
                role = json.loads(body).get("new_role")
            except (ValueError, AttributeError):
                role = None
            if role not in ("prefill", "decode"):
                return error(400, "new_role must be prefill or decode", "BadRequestError")
            old, engine.role = engine.role, role
            return Reply(
                200,
                body=compact({"success": True, "message": "ok", "old_role": old, "new_role": role}),
            )
        return None

    def engine_metrics(self, engine: SimulatedEngine) -> str:
        """SGLang capacity, cache and KV transfer metrics."""
        stage = 'stage="decode_transferred"'
        return (
            f"sglang:max_total_num_tokens {MAX_MODEL_LEN}\n"
            "sglang:page_size 1\n"
            'sglang:cached_tokens_total{cache_source="device"} 0\n'
            f"sglang:per_stage_req_latency_seconds_count{{{stage}}} {engine.transfers}\n"
            f"sglang:per_stage_req_latency_seconds_sum{{{stage}}} {engine.transfer_seconds!r}\n"
        )

    def request_id(self, headers: Mapping[str, str], payload: dict[str, Any]) -> str | None:
        """Request ID from the rid field of the body."""
        rid = payload.get("rid")
        return rid if isinstance(rid, str) else None

    def decode_error(self, payload: dict[str, Any]) -> Reply | None:
        """Error reply for a decode request without a bootstrap room."""
        return _room_error(payload)

    async def admit(self, engine: SimulatedEngine, payload: dict[str, Any]) -> Reply | None:
        """Wait for the other leg of the request in its bootstrap room and count the transfer."""
        if engine.rooms is None:
            return None
        refused = _room_error(payload)
        if refused is not None:
            return refused
        room = payload["bootstrap_room"]
        if engine.role == "prefill" and payload.get("stream"):
            return error(400, "a prefill instance returns no stream", "BadRequestError")
        started = time.monotonic()
        if not await engine.rooms.meet(room, bounded=engine.role == "prefill"):
            return error(500, f"Prefill bootstrap failed for room {room}", "InternalServerError")
        if engine.role == "decode":
            engine.transfers += 1
            engine.transfer_seconds += max(time.monotonic() - started, 1e-6)
        return None

    def prefill_fields(
        self, engine: SimulatedEngine, rid: str, payload: dict[str, Any], prompt: int
    ) -> dict[str, Any]:
        """Extra prefill response fields, none for SGLang."""
        return {}


class Rooms:
    """Bootstrap rooms where the prefill and decode legs of an SGLang request meet."""

    def __init__(self, bootstrap_timeout_s: float = 30.0) -> None:
        self.bootstrap_timeout_s = bootstrap_timeout_s
        self.waiting: dict[int, asyncio.Future[None]] = {}

    async def meet(self, room: int, *, bounded: bool) -> bool:
        """Wait for the other leg of a room and return whether it arrived."""
        peer = self.waiting.pop(room, None)
        if peer is not None:
            if not peer.done():
                peer.set_result(None)
            return True
        arrived = asyncio.get_running_loop().create_future()
        self.waiting[room] = arrived
        try:
            async with asyncio.timeout(self.bootstrap_timeout_s if bounded else None):
                await arrived
            return True
        except TimeoutError:
            return False
        finally:
            if self.waiting.get(room) is arrived:
                del self.waiting[room]


class LlamacppWire:
    """Routes, tokenization and slot save and restore of llama.cpp."""

    SLOTS = 4

    def __init__(self) -> None:
        self.saved: set[str] = set()
        self.directory: Path | None = None

    def route(
        self, engine: SimulatedEngine, method: str, path: str, body: bytes, query: str = ""
    ) -> Reply | None:
        """Reply to the llama.cpp props, template, tokenize and slot routes."""
        if (method, path) == ("GET", "/props"):
            return Reply(
                200,
                body=compact(
                    {
                        "build_info": SIMULATED_VERSION,
                        "total_slots": self.SLOTS,
                        "default_generation_settings": {"n_ctx": MAX_MODEL_LEN},
                    }
                ),
            )
        if method != "POST" or not (
            path in ("/apply-template", "/tokenize") or path.startswith("/slots/")
        ):
            return None
        try:
            payload = json.loads(body)
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            return error(400, "request body must be a JSON object", "invalid_request_error")
        if path == "/apply-template":
            return Reply(200, body=compact({"prompt": "".join(map(chr, tokenize(payload)))}))
        if path == "/tokenize":
            return Reply(
                200, body=compact({"tokens": tokenize({"prompt": payload.get("content", "")})})
            )
        slot, filename = path.removeprefix("/slots/"), payload.get("filename")
        if not slot.isdigit() or int(slot) >= self.SLOTS or not isinstance(filename, str):
            return error(400, "Invalid slot ID or filename", "invalid_request_error")
        shared = None if self.directory is None else self.directory / Path(filename).name
        if query == "action=save":
            self.saved.add(filename)
            if shared is not None:
                shared.touch()
            return Reply(
                200, body=compact({"id_slot": int(slot), "filename": filename, "n_saved": 3})
            )
        if query == "action=restore" and (
            filename in self.saved or (shared is not None and shared.is_file())
        ):
            return Reply(
                200, body=compact({"id_slot": int(slot), "filename": filename, "n_saved": 3})
            )
        return error(400, "Unable to restore slot", "invalid_request_error")

    def engine_metrics(self, engine: SimulatedEngine) -> str:
        """Counter of cached prompt tokens exposed by llama.cpp."""
        return "llamacpp:prompt_tokens_cached_total 0\n"

    def request_id(self, headers: Mapping[str, str], payload: dict[str, Any]) -> str | None:
        """Request ID from the x-request-id header."""
        return headers.get("x-request-id")

    async def admit(self, engine: SimulatedEngine, payload: dict[str, Any]) -> Reply | None:
        """Admit every request."""
        return None

    def decode_error(self, payload: dict[str, Any]) -> Reply | None:
        """Error reply for a decode request, none for llama.cpp."""
        return None

    def prefill_fields(
        self, engine: SimulatedEngine, rid: str, payload: dict[str, Any], prompt: int
    ) -> dict[str, Any]:
        """Extra prefill response fields, none for llama.cpp."""
        return {}


class TrtllmWire:
    """TensorRT-LLM routes, metrics and disaggregated request fields."""

    # Fields that the CompletionRequest of TensorRT-LLM 1.4.0rc3 lacks: it forbids extra fields.
    REFUSED = ("return_token_ids", "stream_interval", "kv_transfer_params")

    def route(
        self, engine: SimulatedEngine, method: str, path: str, body: bytes, query: str = ""
    ) -> Reply | None:
        """Reply to the TensorRT-LLM version, server info, metrics and tokenize routes."""
        if (method, path) == ("GET", "/version"):
            return Reply(200, body=compact({"version": SIMULATED_VERSION}))
        if (method, path) == ("GET", "/server_info"):
            return Reply(
                200, body=compact({"tokens_per_block": BLOCK_TOKENS, "max_batch_size": 64})
            )
        if (method, path) == ("GET", "/metrics"):
            stats = {
                "maxNumBlocks": MAX_MODEL_LEN // BLOCK_TOKENS,
                "freeNumBlocks": MAX_MODEL_LEN // BLOCK_TOKENS,
                "usedNumBlocks": 0,
                "tokensPerBlock": BLOCK_TOKENS,
                "reusedBlocks": 0,
            }
            return Reply(200, body=compact([{"iter": 0, "kvCacheStats": stats}]))
        if (method, path) == ("GET", "/prometheus/metrics"):
            return Reply(200, METRICS_TYPE, engine.metrics())
        if (method, path) != ("POST", "/_internal/tokenize"):
            return None
        try:
            payload = json.loads(body)
        except ValueError:
            payload = None
        if not isinstance(payload, dict) or "messages" in payload or "prompt" not in payload:
            return error(400, "the tokenize route takes a prompt", "BadRequestError")
        tokens = tokenize({"prompt": payload["prompt"]})
        return Reply(200, body=compact({"count": len(tokens), "tokens": tokens}))

    def engine_metrics(self, engine: SimulatedEngine) -> str:
        """TensorRT-LLM KV cache and cached token metrics."""
        labels = 'engine_type="pytorch",model_name="simulated",pid="1"'
        return (
            f'trtllm_kv_cache_max_blocks{{dp_rank="0",{labels}}} {MAX_MODEL_LEN // BLOCK_TOKENS}\n'
            f'trtllm_kv_cache_tokens_per_block{{dp_rank="0",{labels}}} {BLOCK_TOKENS}\n'
            f"trtllm_prompt_cached_tokens_total{{{labels}}} 0\n"
        )

    def request_id(self, headers: Mapping[str, str], payload: dict[str, Any]) -> str | None:
        """Request ID from the x-request-id header."""
        return headers.get("x-request-id")

    async def admit(self, engine: SimulatedEngine, payload: dict[str, Any]) -> Reply | None:
        """Error reply for a request with a field rejected by TensorRT-LLM."""
        refused = [name for name in self.REFUSED if name in payload]
        if refused:
            return error(400, f"Extra inputs are not permitted: {refused[0]}", "BadRequestError")
        return None

    def decode_error(self, payload: dict[str, Any]) -> Reply | None:
        """Error reply for a generation leg with invalid disaggregated_params."""
        params = payload.get("disaggregated_params")
        if params is None:
            return None
        if (
            not isinstance(params, dict)
            or params.get("request_type") != "generation_only"
            or type(params.get("ctx_request_id")) is not int
        ):
            return error(400, "invalid disaggregated_params", "BadRequestError")
        ids = payload.get("prompt_token_ids" if "messages" in payload else "prompt")
        if not isinstance(ids, list):
            return error(400, "a generation leg continues from prompt token IDs", "BadRequestError")
        return None

    def prefill_fields(
        self, engine: SimulatedEngine, rid: str, payload: dict[str, Any], prompt: int
    ) -> dict[str, Any]:
        """Context-only response fields that carry the disaggregated state to the generation leg."""
        params = payload.get("disaggregated_params")
        if not isinstance(params, dict) or params.get("request_type") != "context_only":
            return {}
        request = params.get("disagg_request_id")
        return {
            "prompt_token_ids": tokenize(payload),
            "choices": [
                {
                    "index": 0,
                    "text": " t0",
                    "token_ids": None,
                    "logprobs": None,
                    "finish_reason": "length",
                    "stop_reason": None,
                    "disaggregated_params": {
                        "request_type": "context_only",
                        "first_gen_tokens": [1000],
                        "ctx_request_id": request,
                        "disagg_request_id": request,
                        "encoded_opaque_state": "AQAAAAACAAAAAAAAAAEA",
                    },
                }
            ],
        }


class Wire(Protocol):
    """Backend-specific part of the simulated engine's HTTP protocol."""

    def route(
        self, engine: SimulatedEngine, method: str, path: str, body: bytes, query: str = ""
    ) -> Reply | None:
        """Reply to a backend-specific route, or None for a route shared by every backend."""
        ...

    def engine_metrics(self, engine: SimulatedEngine) -> str:
        """Backend-specific lines of the metrics exposition."""
        ...

    def request_id(self, headers: Mapping[str, str], payload: dict[str, Any]) -> str | None:
        """Request ID sent by the router, or None."""
        ...

    async def admit(self, engine: SimulatedEngine, payload: dict[str, Any]) -> Reply | None:
        """Error reply for a completion request refused by the backend, or None."""
        ...

    def decode_error(self, payload: dict[str, Any]) -> Reply | None:
        """Error reply for a decode request with invalid handoff fields, or None."""
        ...

    def prefill_fields(
        self, engine: SimulatedEngine, rid: str, payload: dict[str, Any], prompt: int
    ) -> dict[str, Any]:
        """Backend-specific fields of a prefill response."""
        ...


PROTOCOLS: dict[str, Wire] = {
    "llamacpp": LlamacppWire(),
    "sglang": SglangWire(),
    "trtllm": TrtllmWire(),
    "vllm": VllmWire(),
}


class SimulatedEngine:
    """Engine stand-in that paces every decode stream from one timer."""

    def __init__(
        self,
        iid: str,
        *,
        token_interval_s: float = 0.02,
        frames_per_write: int = 1,
        prefill_s: float = 0.005,
        backend: str = "vllm",
        rooms: Rooms | None = None,
    ) -> None:
        self.iid = iid
        self.wire = PROTOCOLS[backend]
        self.rooms = rooms
        self.transfers = 0
        self.transfer_seconds = 0.0
        self.token_interval_s = token_interval_s
        self.frames_per_write = frames_per_write
        self.prefill_s = prefill_s
        self.process_start_time_seconds = time.time()
        self.role = "prefill"
        self.late_ticks = 0
        self.prefilling = 0
        self.peak = {"prefill": 0, "decode": 0}
        self.next_tick = 0.0
        self.url = ""
        self.port = 0
        self.streams: dict[DecodeStream, asyncio.WriteTransport] = {}
        self.connections: set[asyncio.BaseTransport] = set()
        self._server: asyncio.Server | None = None
        self._ticker: asyncio.TimerHandle | None = None

    @property
    def period(self) -> float:
        """Seconds between writes to each stream."""
        return self.frames_per_write * self.token_interval_s

    async def handle(
        self, method: str, path: str, headers: Mapping[str, str], body: bytes, query: str = ""
    ) -> Reply:
        """Reply to one HTTP request."""
        route = (method, path)
        if route == ("GET", "/health"):
            return Reply(200)
        identity = self.wire.route(self, method, path, body, query)
        if identity is not None:
            return identity
        if route == ("GET", "/metrics"):
            return Reply(200, METRICS_TYPE, self.metrics())
        if route not in (("POST", "/tokenize"), ("POST", "/v1/completions")):
            return error(404, "not found", "NotFoundError")
        try:
            payload = json.loads(body)
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            return error(400, "request body must be a JSON object", "BadRequestError")
        if path == "/tokenize":
            tokens = tokenize(payload)
            return Reply(
                200,
                body=compact(
                    {
                        "count": len(tokens),
                        "max_model_len": MAX_MODEL_LEN,
                        "tokens": tokens,
                        "token_strs": None,
                    }
                ),
            )
        refused = await self.wire.admit(self, payload)
        if refused is not None:
            return refused
        rid = self.wire.request_id(headers, payload) or uuid.uuid4().hex
        if payload.get("stream"):
            return self.decode(rid, payload)
        return await self.prefill(rid, payload)

    def decode(self, rid: str, payload: dict[str, Any]) -> Reply:
        """Reply that opens a decode stream for a streaming completion."""
        refused = self.wire.decode_error(payload)
        if refused is not None:
            return refused
        max_tokens = payload.get("max_tokens", 16)
        if type(max_tokens) is not int or max_tokens < 1:
            return error(400, "max_tokens must be a positive integer", "BadRequestError")
        return Reply(
            200,
            EVENT_STREAM,
            stream=DecodeStream(
                request_id=rid,
                model=payload.get("model", ""),
                created=int(time.time()),
                prompt_ids=tokenize(payload),
                max_tokens=max_tokens,
                return_token_ids=bool(payload.get("return_token_ids")),
                include_usage=bool((payload.get("stream_options") or {}).get("include_usage")),
            ),
        )

    async def prefill(self, rid: str, payload: dict[str, Any]) -> Reply:
        """Reply to a prefill request after the configured prefill time."""
        self.prefilling += 1
        self.peak["prefill"] = max(self.peak["prefill"], self.prefilling)
        try:
            await asyncio.sleep(self.prefill_s)
        finally:
            self.prefilling -= 1
        prompt = len(tokenize(payload))
        reply: dict[str, Any] = {
            "id": f"cmpl-{rid}",
            "object": "text_completion",
            "created": int(time.time()),
            "model": payload.get("model", ""),
            "choices": [
                {
                    "index": 0,
                    "text": " t0",
                    "logprobs": None,
                    "finish_reason": "length",
                    "stop_reason": None,
                    "prompt_token_ids": None,
                    "token_ids": None,
                }
            ],
            "usage": {"prompt_tokens": prompt, "total_tokens": prompt + 1, "completion_tokens": 1},
            **self.wire.prefill_fields(self, rid, payload, prompt),
        }
        return Reply(200, body=compact(reply))

    def metrics(self) -> bytes:
        """Metrics exposition with the late tick counter and the active and peak request gauges."""
        return (
            self.wire.engine_metrics(self)
            + f"# HELP {LATE_TICKS_METRIC} Pacing ticks that started one tick period or more "
            "after their scheduled time.\n"
            f"# TYPE {LATE_TICKS_METRIC} counter\n"
            f"{LATE_TICKS_METRIC} {self.late_ticks}\n"
            f"# HELP {ACTIVE_METRIC} Prefill and decode requests in progress.\n"
            f"# TYPE {ACTIVE_METRIC} gauge\n"
            f'{ACTIVE_METRIC}{{phase="prefill"}} {self.prefilling}\n'
            f'{ACTIVE_METRIC}{{phase="decode"}} {len(self.streams)}\n'
            f"# HELP {PEAK_METRIC} Most prefill and decode requests in progress at once.\n"
            f"# TYPE {PEAK_METRIC} gauge\n"
            f'{PEAK_METRIC}{{phase="prefill"}} {self.peak["prefill"]}\n'
            f'{PEAK_METRIC}{{phase="decode"}} {self.peak["decode"]}\n'
        ).encode()

    def attach(self, stream: DecodeStream, transport: asyncio.WriteTransport) -> None:
        """Add a stream to the paced set."""
        self.streams[stream] = transport
        self.peak["decode"] = max(self.peak["decode"], len(self.streams))

    def drop(self, stream: DecodeStream) -> None:
        """Remove a stream whose connection closed."""
        self.streams.pop(stream, None)

    def tick(self) -> None:
        """Write the next frames of every stream and finish the streams that sent every token."""
        count = self.frames_per_write
        closed: list[DecodeStream] = []
        finished: list[DecodeStream] = []
        for stream, transport in self.streams.items():
            if transport.is_closing():
                closed.append(stream)
                continue
            transport.write(b"".join([chunk(frame) for frame in stream.take(count)]))
            if not stream.remaining:
                for frame in stream.tail():
                    transport.write(chunk(frame))
                transport.write(LAST_CHUNK)
                finished.append(stream)
        for stream in closed:
            del self.streams[stream]
        for stream in finished:
            del self.streams[stream]
            stream.on_finish()

    def pace(self, now: float) -> float:
        """Run one tick, count it when it starts a period late and return the time of the next."""
        period = self.period
        if now - self.next_tick >= period:
            self.late_ticks += 1
            self.next_tick = now
        self.tick()
        self.next_tick += period
        return self.next_tick

    def ready_line(self) -> str:
        """JSON line that announces the engine's URL and identity on stdout."""
        return json.dumps(
            {
                "iid": self.iid,
                "url": self.url,
                "pid": os.getpid(),
                "version": SIMULATED_VERSION,
                "process_start_time_seconds": self.process_start_time_seconds,
            }
        )

    async def start(self, host: str = "127.0.0.1", port: int = 0) -> str:
        """Listen on a port, start the pacing timer and return the URL."""
        loop = asyncio.get_running_loop()
        self._server = await loop.create_server(
            lambda: EngineProtocol(self), host, port, backlog=BACKLOG
        )
        self.port = self._server.sockets[0].getsockname()[1]
        self.url = f"http://{host}:{self.port}"
        self.next_tick = loop.time() + self.period
        self._ticker = loop.call_at(self.next_tick, self._advance, loop)
        return self.url

    def _advance(self, loop: asyncio.AbstractEventLoop) -> None:
        self._ticker = loop.call_at(self.pace(loop.time()), self._advance, loop)

    async def close(self) -> None:
        """Stop the timer and the server and close every connection."""
        assert self._ticker is not None and self._server is not None, "close follows start"
        self._ticker.cancel()
        self._server.close()
        for transport in list(self.connections):
            transport.close()
        await self._server.wait_closed()


class Request(NamedTuple):
    """One parsed HTTP request."""

    method: str
    path: str
    headers: dict[str, str]
    body: bytes
    keep_alive: bool
    query: str


class EngineProtocol(asyncio.Protocol):
    """HTTP/1.1 connection of the simulated engine, serving pipelined requests in order."""

    def __init__(self, engine: SimulatedEngine) -> None:
        self.engine = engine
        self.parser = httptools.HttpRequestParser(self)
        self.transport: asyncio.Transport = None  # type: ignore[assignment]
        self.requests: deque[Request] = deque()
        self.busy = False
        self.close_after = False
        self.task: asyncio.Task[None] | None = None
        self.stream: DecodeStream | None = None
        self._url = b""
        self._headers: dict[str, str] = {}
        self._body: list[bytes] = []
        self._keep_alive = True

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        """Register the connection with the engine."""
        self.transport = cast(asyncio.Transport, transport)
        self.engine.connections.add(transport)

    def connection_lost(self, exc: Exception | None) -> None:
        """Cancel the request in progress and drop its stream."""
        self.engine.connections.discard(self.transport)
        if self.task is not None:
            self.task.cancel()
        if self.stream is not None:
            self.engine.drop(self.stream)

    def data_received(self, data: bytes) -> None:
        """Feed received bytes to the HTTP parser and close the connection on a parse error."""
        try:
            self.parser.feed_data(data)
        except (httptools.HttpParserError, httptools.HttpParserUpgrade):
            self.transport.close()

    def on_message_begin(self) -> None:
        """Reset the state of the request being parsed."""
        self._url = b""
        self._headers = {}
        self._body = []

    def on_url(self, url: bytes) -> None:
        """Collect the request URL."""
        self._url += url

    def on_header(self, name: bytes, value: bytes) -> None:
        """Record a header under its lower-case name."""
        self._headers[name.decode("latin-1").lower()] = value.decode("latin-1")

    def on_headers_complete(self) -> None:
        """Record whether the client keeps the connection alive."""
        self._keep_alive = self.parser.should_keep_alive()

    def on_body(self, body: bytes) -> None:
        """Collect a piece of the request body."""
        self._body.append(body)

    def on_message_complete(self) -> None:
        """Queue the parsed request and serve it when the connection is idle."""
        url = httptools.parse_url(self._url)
        self.requests.append(
            Request(
                self.parser.get_method().decode(),
                url.path.decode(),
                self._headers,
                b"".join(self._body),
                self._keep_alive,
                (url.query or b"").decode(),
            )
        )
        if not self.busy:
            self._next()

    def _next(self) -> None:
        self.busy = True
        request = self.requests.popleft()
        self.task = asyncio.get_running_loop().create_task(self._respond(request))

    async def _respond(self, request: Request) -> None:
        reply = await self.engine.handle(
            request.method, request.path, request.headers, request.body, request.query
        )
        self.close_after = not request.keep_alive
        if reply.stream is None:
            self.transport.write(
                head(reply.status, reply.content_type, b"content-length: %d\r\n" % len(reply.body))
                + reply.body
            )
            self._finish()
            return
        self.transport.write(
            head(reply.status, reply.content_type, b"transfer-encoding: chunked\r\n")
        )
        self.stream = reply.stream
        reply.stream.on_finish = self._finish
        self.engine.attach(reply.stream, self.transport)

    def _finish(self) -> None:
        self.task = None
        self.stream = None
        if self.close_after:
            self.transport.close()
            return
        self.busy = False
        if self.requests:
            self._next()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parsed and validated options of the simulated engine."""
    options = argparse.ArgumentParser(description=DESCRIPTION)
    options.add_argument(
        "--iid",
        required=True,
        help="ID of the engine",
    )
    options.add_argument(
        "--backend",
        choices=sorted(PROTOCOLS),
        default="vllm",
        help="backend whose HTTP protocol the engine speaks (default: %(default)s)",
    )
    options.add_argument(
        "--host",
        default="127.0.0.1",
        help="address that the engine listens on (default: %(default)s)",
    )
    options.add_argument(
        "--port",
        type=int,
        default=0,
        help="TCP port that the engine listens on (default: %(default)s)",
    )
    options.add_argument(
        "--token-interval",
        type=float,
        default=0.02,
        help="seconds between the output tokens of a stream (default: %(default)s)",
    )
    options.add_argument(
        "--frames-per-write",
        type=int,
        default=1,
        help="number of token frames in each write to a stream (default: %(default)s)",
    )
    options.add_argument(
        "--prefill-seconds",
        type=float,
        default=0.005,
        help="seconds that each prefill takes (default: %(default)s)",
    )
    options.add_argument(
        "--state-dir",
        type=Path,
        help="directory of saved slot files that engines in separate processes share. Applies to "
        "the llamacpp backend",
    )
    args = options.parse_args(argv)
    if not (
        0 < args.token_interval < math.inf
        and args.frames_per_write >= 1
        and 0 <= args.prefill_seconds < math.inf
    ):
        options.error(
            "--token-interval must be positive and finite, --frames-per-write at least 1, "
            "and --prefill-seconds nonnegative and finite"
        )
    return args


async def serve(args: argparse.Namespace) -> int:
    """Serve one engine until SIGTERM."""
    engine = SimulatedEngine(
        args.iid,
        token_interval_s=args.token_interval,
        frames_per_write=args.frames_per_write,
        prefill_s=args.prefill_seconds,
        backend=args.backend,
    )
    if args.state_dir is not None and isinstance(engine.wire, LlamacppWire):
        engine.wire.directory = args.state_dir
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    await engine.start(args.host, args.port)
    print(engine.ready_line(), flush=True)
    await stop.wait()
    await engine.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    """Run the simulated engine from the command line."""
    args = parse_args(argv)
    import uvloop

    return uvloop.run(serve(args))


if __name__ == "__main__":
    raise SystemExit(main())
