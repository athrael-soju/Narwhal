"""Tests for the prefill, decode, tokenize, health and probe requests of the engine client."""

from __future__ import annotations

import asyncio
import errno
import json
import socket
import threading
from typing import Any, ClassVar

import anyio
import httpx
import pytest

from narwhal.backends.sglang.connector import MooncakeConnector
from narwhal.backends.sglang.dialect import SglangDialect
from narwhal.backends.trtllm.dialect import TrtllmDialect
from narwhal.backends.vllm.connector import NixlConnector
from narwhal.engines.client import (
    STREAM_SILENCE_DETAIL,
    EngineError,
    InferenceProbe,
    ProbeLeg,
    client_options,
    first_output_timeout,
    leg_failure_class,
)
from narwhal.engines.connector import PrefillResult
from narwhal.engines.handoff import HandoffLegs
from narwhal.engines.trust import EngineTrust
from narwhal.engines.wire import LocalResourceError
from narwhal.types import (
    LEG_CONNECTION,
    LEG_INFERENCE_STATUS,
    LEG_KV_HANDOFF,
    LEG_OVERLOAD,
    LEG_STREAM,
    LEG_TIMEOUT,
)

from ..conftest import out_of_descriptors
from .conftest import http, routes, sse, token

pytestmark = pytest.mark.anyio

URL = "http://e0:8000"


PARAMS = {"remote_engine_id": "p0", "remote_block_ids": [1, 2]}


def handoff(producer: str = "http://p0:8000") -> PrefillResult:
    """Prefill result of a NIXL handoff from a producer."""
    return PrefillResult("nixl", producer, "/v1/completions", None, json.dumps(PARAMS))


async def events(stream) -> list[Any]:
    """Data or line of every event in a decode stream."""
    return [event.data or event.line async for batch in stream for event in batch]


def is_stream(sent) -> bool:
    """Whether a request sent to the fake engine asks for a stream."""
    return sent.body.get("stream") is True


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        pytest.param(httpx.PoolTimeout("p"), None, id="pool-timeout"),
        pytest.param(httpx.ConnectError("c"), LEG_CONNECTION, id="connect"),
        pytest.param(LocalResourceError("c"), None, id="local-resource"),
        pytest.param(out_of_descriptors(), None, id="out-of-descriptors"),
        pytest.param(httpx.ConnectTimeout("c"), LEG_CONNECTION, id="connect-timeout"),
        pytest.param(httpx.ReadTimeout("r"), LEG_TIMEOUT, id="read-timeout"),
        pytest.param(RuntimeError("x"), LEG_TIMEOUT, id="other"),
        pytest.param(EngineError("d", URL, 401, ""), LEG_INFERENCE_STATUS, id="401"),
        pytest.param(EngineError("d", URL, 429, ""), LEG_OVERLOAD, id="429"),
        pytest.param(EngineError("d", URL, 400, ""), None, id="400"),
        pytest.param(EngineError("d", URL, 504, "no first token within 1s"), LEG_STREAM, id="ft"),
        pytest.param(
            EngineError("d", URL, 504, "engine went silent between tokens"),
            LEG_STREAM,
            id="gap",
        ),
        pytest.param(EngineError("p", URL, 200, "no handoff: x"), LEG_KV_HANDOFF, id="handoff"),
        pytest.param(
            EngineError("d", URL, 502, "stream ended before the [DONE] terminator"),
            LEG_STREAM,
            id="unterminated",
        ),
        pytest.param(EngineError("d", URL, 500, "boom"), LEG_INFERENCE_STATUS, id="500"),
    ],
)
def test_leg_failure_class_names_the_failure_kind(error, kind):
    assert leg_failure_class(error) == kind


def test_first_output_timeout_recognizes_only_a_first_token_failure():
    assert first_output_timeout(EngineError("decode", URL, 504, "no first token within 2s"))
    assert not first_output_timeout(EngineError("decode", URL, 504, "engine went silent"))


@pytest.mark.parametrize(
    ("answer", "healthy"),
    [
        pytest.param(httpx.Response(200), True, id="ok"),
        pytest.param(httpx.Response(503), False, id="unavailable"),
        pytest.param(httpx.ConnectError("refused"), False, id="refused"),
        pytest.param(httpx.PoolTimeout("busy"), None, id="pool-busy"),
        pytest.param(out_of_descriptors(), None, id="out-of-descriptors"),
    ],
)
async def test_healthy_reports_the_engine_health_route(make_client, answer, healthy):
    def health(request: httpx.Request) -> httpx.Response:
        if isinstance(answer, Exception):
            raise answer
        return answer

    client = make_client(transport=routes({"/health": health}))

    assert await client.healthy(URL) is healthy


async def test_tokenize_returns_the_count_and_token_ids(make_client, engine):
    engine.reply(http(200, {"count": 3, "tokens": [1, 2, 3], "max_model_len": 9}))

    result = await make_client().tokenize(URL, {"model": "m", "prompt": "a b c"}, 1.0)

    assert (result.count, result.token_ids) == (3, (1, 2, 3))
    assert engine.sent[0].line == "POST /tokenize HTTP/1.1"
    assert engine.sent[0].body == {"model": "m", "prompt": "a b c"}


@pytest.mark.parametrize(
    ("raw", "status"),
    [
        pytest.param(http(500, "bad"), 500, id="engine-error"),
        pytest.param(http(200, "not json"), 502, id="invalid-json"),
        pytest.param(http(200, {"tokens": []}), 502, id="no-count"),
    ],
)
async def test_a_failed_token_count_is_none_or_raises_when_strict(make_client, engine, raw, status):
    engine.reply(raw)
    engine.reply(raw)
    client = make_client()

    assert await client.token_count(URL, {"prompt": "p"}, 1.0) is None
    with pytest.raises(EngineError) as raised:
        await client.token_count(URL, {"prompt": "p"}, 1.0, strict=True)
    assert (raised.value.leg, raised.value.status) == ("tokenize", status)


async def test_a_strict_token_count_past_its_timeout_fails_with_504(make_client, engine):
    engine.reply(http(200, chunks=[], end=False))

    with pytest.raises(EngineError, match=r"0\.02s") as raised:
        await make_client().token_count(URL, {"prompt": "p"}, 0.02, strict=True)
    assert raised.value.status == 504


async def test_prefill_sends_a_one_token_leg_and_returns_its_handoff(make_client, engine):
    engine.reply(http(200, {"kv_transfer_params": PARAMS}))
    body = {"model": "m", "prompt": "p", "max_tokens": 50, "stream": True, "n": 2}

    result = await make_client().prefill(URL, "/v1/completions", body, {}, request_id="r1")

    [sent] = engine.sent
    assert sent.body == {
        "model": "m",
        "prompt": "p",
        "max_tokens": 1,
        "stream": False,
        "kv_transfer_params": {"do_remote_decode": True},
    }
    assert sent.headers["x-request-id"] == "r1"
    assert (result.producer_url, result.producer_request_id, result.parameters()) == (
        URL,
        "r1",
        PARAMS,
    )


@pytest.mark.parametrize(
    ("raw", "status", "kind"),
    [
        pytest.param(http(503, "overloaded"), 503, LEG_INFERENCE_STATUS, id="refused"),
        pytest.param(http(200, {"choices": []}), 200, LEG_KV_HANDOFF, id="no-descriptor"),
    ],
)
async def test_a_failed_prefill_raises_an_engine_error(make_client, engine, raw, status, kind):
    engine.reply(raw)

    with pytest.raises(EngineError) as raised:
        await make_client().prefill(URL, "/v1/completions", {"prompt": "p"}, {})

    assert (raised.value.leg, raised.value.status) == ("prefill", status)
    assert leg_failure_class(raised.value) == kind


async def test_a_prefill_past_its_deadline_times_out(make_client, engine):
    engine.reply(http(200, chunks=[], end=False))

    with pytest.raises(httpx.ReadTimeout):
        await make_client(prefill_timeout_s=0.02).prefill(URL, "/v1/completions", {}, {})


class Paused(socket.socket):
    """Client socket that holds the event loop for 50 ms after each send, as a long GC pass does."""

    def send(self, data: Any, *args: Any) -> int:
        """Send and then hold the loop."""
        sent = super().send(data, *args)
        threading.Event().wait(0.05)
        return sent


async def test_a_prefill_whose_deadline_passes_before_it_reads_the_reply_times_out(
    make_client, engine
):
    async def paused(host: str, port: int) -> socket.socket:
        return Paused(fileno=(await engine.dial(host, port)).detach())

    engine.reply(http(200, chunks=[], end=False))

    with pytest.raises(httpx.ReadTimeout):
        await make_client(prefill_timeout_s=0.02, dial=paused).prefill(
            URL, "/v1/completions", {}, {}
        )


@pytest.mark.parametrize(
    ("producer", "attached"), [("http://p0:8000", True), (URL, False)], ids=["crossed", "same"]
)
async def test_decode_streams_until_done_and_attaches_a_crossed_handoff(
    make_client, engine, producer, attached
):
    engine.reply(http(200, chunks=[sse(token("a"), token("b"), "[DONE]")]))
    body = {"prompt": "p", "kv_transfer_params": {"client": True}}

    found = await events(make_client().decode(URL, "/v1/completions", body, {}, handoff(producer)))

    assert found[:2] == [token("a"), token("b")]
    assert found[2] == "data: [DONE]"
    assert engine.sent[0].body.get("kv_transfer_params") == (PARAMS if attached else None)
    assert engine.sent[0].body["stream"] is True


ABORTED = {
    "choices": [
        {
            "text": "",
            "token_ids": [],
            "finish_reason": {"type": "abort", "message": "transfer failed"},
        }
    ]
}


@pytest.mark.parametrize(
    ("raw", "status", "detail"),
    [
        pytest.param(http(200, chunks=[sse(token())]), 502, "ended before the", id="no-done"),
        pytest.param(http(200, chunks=[sse("[DONE]")]), 502, "before any token", id="empty"),
        pytest.param(
            http(200, chunks=[sse(ABORTED, "[DONE]")]),
            502,
            "before any token arrived; finish_reason abort: transfer failed",
            id="aborted",
        ),
        pytest.param(
            http(200, chunks=[sse(token(), {"error": {"code": 429, "message": "busy"}})]),
            429,
            "busy",
            id="sse-error",
        ),
        pytest.param(http(400, "bad prompt"), 400, "bad prompt", id="refused"),
    ],
)
async def test_a_failed_decode_raises_an_engine_error(make_client, engine, raw, status, detail):
    engine.reply(raw)

    with pytest.raises(EngineError) as raised:
        await events(make_client().decode(URL, "/v1/completions", {}, {}, None))

    assert detail in raised.value.with_reply

    assert (raised.value.leg, raised.value.status) == ("decode", status)


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(b"", id="unanswered"),
        pytest.param(http(400, "bad prompt"), id="refused"),
        pytest.param(http(200, chunks=[], end=False), id="no-first-token"),
        pytest.param(http(200, chunks=[sse(token())], end=False), id="silent"),
        pytest.param(http(200, chunks=[sse(token())]), id="no-done"),
        pytest.param(http(200, chunks=[sse("[DONE]")]), id="empty"),
        pytest.param(
            http(200, chunks=[sse(token(), {"error": {"code": 429, "message": "busy"}})]),
            id="sse-error",
        ),
    ],
)
async def test_a_failed_decode_names_its_leg(make_client, engine, raw):
    engine.reply(raw)
    client = make_client(read_timeout_s=0.02)

    with pytest.raises(EngineError) as raised:
        await events(client.decode(URL, "/v1/completions", {}, {}, None, 0.05, leg_label="prefill"))

    assert raised.value.leg == "prefill"


@pytest.mark.parametrize(
    ("chunks", "detail"),
    [
        pytest.param([], "no frames at all", id="silent"),
        pytest.param([sse({"choices": []})], "1 metadata frame but no token", id="metadata"),
    ],
)
async def test_a_decode_without_a_first_token_in_time_fails_with_504(
    make_client, engine, chunks, detail
):
    engine.reply(http(200, chunks=chunks, end=False))

    with pytest.raises(EngineError, match=detail) as raised:
        await events(make_client().decode(URL, "/v1/completions", {}, {}, None, 0.05))

    assert first_output_timeout(raised.value)


async def test_trtllm_token_without_text_ends_first_token_limit(make_client, engine):
    silent = {"choices": [{"index": 0, "text": "", "finish_reason": None, "stop_reason": None}]}
    engine.reply(http(200, chunks=[sse(silent)], end=False))
    client = make_client(dialect=TrtllmDialect(), read_timeout_s=0.1)

    with pytest.raises(EngineError, match=STREAM_SILENCE_DETAIL):
        await events(client.decode(URL, "/v1/completions", {}, {}, None, 0.05))


async def test_sglang_role_chunk_ends_first_token_limit(make_client, engine):
    engine.reply(
        http(200, chunks=[sse({"choices": [{"delta": {"role": "assistant"}}]})], end=False)
    )
    client = make_client(dialect=SglangDialect(), read_timeout_s=0.1)

    with pytest.raises(EngineError, match=r"0\.1s: 1 metadata frame") as raised:
        await events(client.decode(URL, "/v1/chat/completions", {}, {}, None, 0.05))

    assert first_output_timeout(raised.value)


@pytest.mark.parametrize("text", [[], [{"choices": [{"delta": {"content": "a"}}]}]])
async def test_silent_sglang_tool_call_fails_only_when_engine_is_lost(make_client, engine, text):
    role = {"choices": [{"delta": {"role": "assistant"}}]}
    engine.reply(http(200, chunks=[sse(role, *text)], end=False))
    client = make_client(dialect=SglangDialect(), read_timeout_s=0.05)
    body = {"tools": [{"type": "function"}]}
    checks = iter([False, False, True])
    stream = client.decode(
        URL, "/v1/chat/completions", body, {}, None, 0.05, lost=lambda: next(checks)
    )

    with pytest.raises(EngineError, match="ejected as lost"):
        await events(stream)

    assert list(checks) == []


async def test_aborted_sglang_stream_without_text_fails(make_client, engine):
    role = {"choices": [{"delta": {"role": "assistant"}}]}
    abort = {"choices": [{"delta": {}, "finish_reason": "abort"}]}
    engine.reply(http(200, chunks=[sse(role, abort, "[DONE]")]))

    client = make_client(dialect=SglangDialect())

    with pytest.raises(EngineError, match="finish_reason abort"):
        await events(client.decode(URL, "/v1/chat/completions", {}, {}, None, 0.05))


async def test_a_decode_that_goes_silent_after_its_first_token_fails(make_client, engine):
    engine.reply(http(200, chunks=[sse(token())], end=False))

    with pytest.raises(EngineError, match="engine went silent") as raised:
        await events(make_client(read_timeout_s=0.02).decode(URL, "/v1/completions", {}, {}, None))

    assert raised.value.status == 504


async def test_a_trailer_decode_also_yields_the_events_after_done(make_client, engine):
    engine.reply(http(200, chunks=[sse(token(), "[DONE]"), sse({"transfer": 1})]))

    decode = make_client().decode(URL, "/v1/completions", {}, {}, None, trailer=True)

    assert (await events(decode))[-1] == {"transfer": 1}


async def test_a_sequential_handoff_decodes_from_the_prefill_descriptor(make_client, engine):
    engine.reply(http(200, {"kv_transfer_params": PARAMS}))
    engine.reply(http(200, chunks=[sse(token(), "[DONE]")]))
    client = make_client()
    body = {"prompt": "p"}

    legs = await client.start_handoff("http://p0:8000", "/v1/completions", body, {})
    found = await events(client.decode_handoff(legs, URL, "/v1/completions", body, {}))

    assert found[0] == token()
    assert engine.sent[1].body["kv_transfer_params"] == PARAMS
    assert legs.prefill_seconds >= 0


async def test_a_concurrent_handoff_pairs_both_legs_on_one_rendezvous(make_client, engine):
    engine.reply(http(200, {}), when=lambda sent: not is_stream(sent))
    engine.reply(http(200, chunks=[sse(token(), "[DONE]")]), when=is_stream)
    client = make_client(kv=MooncakeConnector())

    legs = await client.start_handoff("http://p0:8000", "/v1/completions", {}, {})
    await events(client.decode_handoff(legs, URL, "/v1/completions", {}, {}))

    rooms = {sent.body["bootstrap_room"] for sent in engine.sent}
    assert len(engine.sent) == 2
    assert len(rooms) == 1


async def test_a_concurrent_prefill_failure_fails_the_decode_with_its_error(make_client, engine):
    engine.reply(http(503, "prefill down"), when=lambda sent: not is_stream(sent))
    engine.reply(http(200, chunks=[], end=False), when=is_stream)
    client = make_client(kv=MooncakeConnector())

    legs = await client.start_handoff("http://p0:8000", "/v1/completions", {}, {})
    with pytest.raises(EngineError) as raised:
        await events(client.decode_handoff(legs, URL, "/v1/completions", {}, {}, 5.0))

    assert (raised.value.leg, raised.value.reply) == ("prefill", "prefill down")


@pytest.fixture
async def unopened(make_client, engine):
    """Pending decode request and its prefill future."""
    prefill = asyncio.get_running_loop().create_future()
    client = make_client(kv=MooncakeConnector())
    stream = client.decode(URL, "/v1/completions", {}, {}, None, 0.05, prefill=prefill)
    decode = asyncio.create_task(events(stream))
    while not engine.sent:
        await anyio.lowlevel.checkpoint()
    return decode, prefill


async def test_a_decode_whose_headers_arrive_after_the_first_token_limit_succeeds(unopened, engine):
    decode, prefill = unopened
    prefill.set_result(None)
    await asyncio.wait({decode}, timeout=0.1)

    engine.peers[0].sendall(http(200, chunks=[sse(token(), "[DONE]")]))

    assert (await decode)[-1] == "data: [DONE]"


async def test_a_prefill_failure_ends_a_decode_without_response_headers(unopened):
    decode, prefill = unopened
    prefill.set_exception(RuntimeError("prefill down"))

    with pytest.raises(EngineError) as raised:
        await asyncio.wait_for(decode, 1.0)

    assert (raised.value.leg, raised.value.status) == ("decode", 502)


def completions(
    prefill: httpx.Response | Exception, decode: bytes | Exception
) -> httpx.MockTransport:
    """Mock transport that answers, or fails, the prefill and the decode leg of a probe."""

    def answer(request: httpx.Request) -> httpx.Response:
        reply = decode if json.loads(request.content)["stream"] else prefill
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, content=reply)

    return routes({"/v1/completions": answer})


@pytest.mark.parametrize(
    ("prefill", "decode", "probe"),
    [
        pytest.param(
            httpx.Response(200, json={"kv_transfer_params": PARAMS}),
            sse(token(), "[DONE]"),
            InferenceProbe(ProbeLeg(), ProbeLeg()),
            id="healthy",
        ),
        pytest.param(
            httpx.Response(429),
            sse(token(), "[DONE]"),
            InferenceProbe(ProbeLeg(failed=LEG_OVERLOAD), ProbeLeg(inconclusive=True)),
            id="prefill-overloaded",
        ),
        pytest.param(
            httpx.Response(200, json={}),
            sse(token(), "[DONE]"),
            InferenceProbe(ProbeLeg(failed=LEG_KV_HANDOFF), ProbeLeg(inconclusive=True)),
            id="no-descriptor",
        ),
        pytest.param(
            httpx.Response(200, json={"kv_transfer_params": PARAMS}),
            sse({"choices": []}, "[DONE]"),
            InferenceProbe(ProbeLeg(), ProbeLeg(failed=LEG_STREAM)),
            id="no-token",
        ),
        pytest.param(
            out_of_descriptors(),
            sse(token(), "[DONE]"),
            InferenceProbe(ProbeLeg(inconclusive=True), ProbeLeg(inconclusive=True)),
            id="prefill-out-of-descriptors",
        ),
        pytest.param(
            httpx.Response(200, json={"kv_transfer_params": PARAMS}),
            out_of_descriptors(),
            InferenceProbe(ProbeLeg(), ProbeLeg(inconclusive=True)),
            id="decode-out-of-descriptors",
        ),
        pytest.param(
            httpx.Response(200, json={"kv_transfer_params": PARAMS}),
            httpx.ConnectError("refused"),
            InferenceProbe(ProbeLeg(), ProbeLeg(failed=LEG_CONNECTION)),
            id="decode-refused",
        ),
    ],
)
async def test_probe_inference_classifies_each_leg(make_client, prefill, decode, probe):
    client = make_client(transport=completions(prefill, decode))

    assert await client.probe_inference(URL, prefill_url="http://p0:8000") == probe


async def test_a_concurrent_probe_marks_decode_inconclusive_after_a_failed_prefill(make_client):
    client = make_client(kv=MooncakeConnector(), transport=completions(httpx.Response(500), b""))

    probe = await client.probe_inference(URL, prefill_url="http://p0:8000")

    assert probe == InferenceProbe(
        ProbeLeg(failed=LEG_INFERENCE_STATUS), ProbeLeg(inconclusive=True)
    )


async def test_a_cancelled_concurrent_probe_stops_its_prefill(make_client, monkeypatch):
    waiting, stopped = asyncio.Event(), asyncio.Event()
    settle = HandoffLegs.settle

    async def prefill(*_, **__):
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def decode(*_, **__):
        return ProbeLeg()

    async def settled(legs, *, cancel):
        asyncio.get_running_loop().call_soon(waiting.set)
        return await settle(legs, cancel=cancel)

    client = make_client(kv=MooncakeConnector())
    monkeypatch.setattr(client, "_probe_prefill", prefill)
    monkeypatch.setattr(client, "_probe_decode", decode)
    monkeypatch.setattr(HandoffLegs, "settle", settled)
    probe = asyncio.create_task(client.probe_inference(URL, prefill_url="http://p0:8000"))
    await waiting.wait()

    probe.cancel()
    with pytest.raises(asyncio.CancelledError):
        await probe

    assert stopped.is_set()


async def test_probe_inference_needs_a_model(make_client):
    assert await make_client(model="").probe_inference(URL) is None


async def test_the_key_goes_to_a_trusted_engine_whose_process_is_unchanged(make_client, engine):
    trust = EngineTrust(attested=True)
    trust.grant(URL, 100.0)

    async def started(url: str) -> float:
        return 100.0

    engine.reply(http(200, {"count": 1}))
    client = make_client(engine_api_key="k", trust=trust, process_start=started)

    await client.token_count(URL, {"prompt": "p"}, 1.0, strict=True)

    assert engine.sent[0].headers["authorization"] == "Bearer k"


async def test_an_engine_running_another_process_is_refused_and_loses_trust(make_client, engine):
    trust = EngineTrust(attested=True)
    trust.grant(URL, 100.0)
    refused: list[str] = []

    async def restarted(url: str) -> float:
        return 200.0

    client = make_client(
        engine_api_key="k", trust=trust, process_start=restarted, on_refused=refused.append
    )

    with pytest.raises(httpx.ConnectError, match=r"200\.0"):
        await client.prefill(URL, "/v1/completions", {}, {})

    assert (engine.sent, refused, trust.allows(URL)) == ([], [URL], False)


@pytest.mark.parametrize(
    ("error", "raised", "refused"),
    [
        pytest.param(
            OSError(errno.EMFILE, "Too many open files"), LocalResourceError, [], id="emfile"
        ),
        pytest.param(
            OSError(errno.ENFILE, "Too many open files in system"),
            LocalResourceError,
            [],
            id="enfile",
        ),
        pytest.param(
            ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"),
            httpx.ConnectError,
            [URL],
            id="refused",
        ),
    ],
)
async def test_only_refused_connection_revokes_trust(make_client, error, raised, refused):
    trust = EngineTrust(attested=True)
    trust.grant(URL, 100.0)
    held: list[str] = []

    async def fail(host: str, port: int) -> socket.socket:
        raise error

    async def started(url: str) -> float:
        return 100.0

    client = make_client(
        dial=fail, engine_api_key="k", trust=trust, process_start=started, on_refused=held.append
    )

    with pytest.raises(raised):
        await client.prefill(URL, "/v1/completions", {}, {})

    assert (held, trust.allows(URL)) == (refused, not refused)


async def test_process_check_emfile_keeps_trust(make_client, engine):
    trust = EngineTrust(attested=True)
    trust.grant(URL, 100.0)
    held: list[str] = []

    async def unreadable(url: str) -> float:
        raise OSError(errno.EMFILE, "Too many open files")

    client = make_client(
        engine_api_key="k", trust=trust, process_start=unreadable, on_refused=held.append
    )

    with pytest.raises(LocalResourceError):
        await client.prefill(URL, "/v1/completions", {}, {})

    assert (held, trust.allows(URL)) == ([], True)


@pytest.mark.parametrize(
    ("error", "healthy", "refused"),
    [
        pytest.param(out_of_descriptors(), None, [], id="out-of-descriptors"),
        pytest.param(httpx.ConnectError("refused"), False, [URL], id="refused"),
    ],
)
async def test_health_check_revokes_trust_only_on_refusal(make_client, error, healthy, refused):
    trust = EngineTrust(attested=True)
    trust.grant(URL, 100.0)
    held: list[str] = []

    async def started(url: str) -> float:
        return 100.0

    def health(request: httpx.Request) -> httpx.Response:
        raise error

    client = make_client(
        transport=routes({"/health": health}),
        engine_api_key="k",
        trust=trust,
        process_start=started,
        on_refused=held.append,
    )

    assert await client.healthy(URL) is healthy
    assert (held, trust.allows(URL)) == (refused, not refused)


async def test_an_untrusted_engine_receives_no_key(make_client, engine):
    engine.reply(http(200, {"count": 1}))
    client = make_client(engine_api_key="k", trust=EngineTrust(attested=True))

    await client.token_count(URL, {"prompt": "p"}, 1.0)

    assert "authorization" not in engine.sent[0].headers


class SlotConnector(NixlConnector):
    """Staged connector that claims a slot from the engine and records each release."""

    staged: ClassVar[bool] = True

    def __init__(self) -> None:
        self.released: list[tuple[str, Any]] = []

    async def claim(self, calls, url, phase):
        """Claim the slot named by the engine."""
        reply = await calls.post(url, "/slots", {"phase": phase}, timeout_s=1.0)
        return {"slot": reply["slot"]}

    def release(self, url, phase, seat):
        """Record the released slot."""
        self.released.append((phase, seat["slot"]))


async def test_a_staged_prefill_sends_its_claimed_slot_and_releases_it(make_client, engine):
    engine.reply(http(200, {"slot": 4}))
    engine.reply(http(200, {"kv_transfer_params": PARAMS}))
    kv = SlotConnector()

    await make_client(kv=kv).prefill(URL, "/v1/completions", {}, {})

    assert engine.sent[1].body["slot"] == 4
    assert kv.released == [("prefill", 4)]


async def test_a_refused_staged_step_is_a_handoff_failure(make_client, engine):
    engine.reply(http(409, "no free slot"))

    with pytest.raises(EngineError, match=r"no handoff: step status 409$") as raised:
        await make_client(kv=SlotConnector()).prefill(URL, "/v1/completions", {}, {})

    assert (raised.value.status, raised.value.reply) == (502, "no free slot")


def test_client_options_take_the_fleet_settings_and_engine_key(fleet, monkeypatch):
    monkeypatch.setenv("NARWHAL_TEST_KEY", "secret")
    fleet.engine_api_key_env = "NARWHAL_TEST_KEY"

    options = client_options(fleet)

    assert options["engine_api_key"] == "secret"
    assert options["kv"].name == "nixl"
    assert (options["timeout_s"], options["control_connections"]) == (600.0, 4)
