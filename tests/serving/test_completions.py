"""Tests for served completions: responses, streams, engine faults, retries and prompt sizing."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import json
import math
import re
import time
from types import SimpleNamespace

import anyio.lowlevel
import pytest
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from narwhal.backends.vllm.dialect import VllmDialect
from narwhal.engines.handoff import HandoffLegs
from narwhal.profiling.store import ProfileStore
from narwhal.serving import execution
from narwhal.serving import response as response_module
from narwhal.serving.handoff import first_token_limit
from narwhal.serving.ingress import LIFECYCLE, serve_connected
from narwhal.serving.lifecycle import RequestLifecycle
from narwhal.serving.policy import ServingPolicy
from narwhal.types import LEG_INFERENCE_STATUS, LEG_STREAM, LEG_TIMEOUT, Phase, Request, Role

from .conftest import (
    AUTH,
    DESCRIPTOR,
    HANG,
    MODEL,
    TRTLLM,
    chunk,
    hold,
    one_token,
    profile,
    sse,
    trtllm_predictive,
)

pytestmark = pytest.mark.anyio

PROMPT = {"prompt": "hi", "max_tokens": 4}
CHAT = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 4}
TOOL_CHAT = {
    **CHAT,
    "tools": [{"type": "function", "function": {"name": "weather"}}],
    "tool_choice": "auto",
}


def events(text: str) -> list[object]:
    """Payloads of an SSE body, parsed except for [DONE]."""
    payloads = [line.removeprefix("data: ") for line in text.split("\n\n") if line]
    return [p if p == "[DONE]" else json.loads(p) for p in payloads]


async def test_a_completion_returns_the_decoded_text_with_computed_usage(client, journal):
    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "text_completion"
    assert body["choices"][0]["text"] == "Hello"
    assert body["usage"] == {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}
    [row] = journal()
    assert row["rid"] == response.headers["x-request-id"]
    assert (row["terminal"], row["prefill_iid"], row["decode_iid"]) == ("completed", "p0", "d0")
    assert row["output_len"] == 2


async def test_a_chat_completion_returns_the_assistant_message(client):
    response = await client.post("/v1/chat/completions", json=CHAT)

    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"] == {"role": "assistant", "content": "Hello"}


def tool_call_stream() -> bytes:
    """Engine stream with tool call arguments split across two chunks."""
    start = {"index": 0, "id": "call-1", "type": "function"}
    deltas = [
        {"role": "assistant", "tool_calls": [{**start, "function": {"name": "weather"}}]},
        {"tool_calls": [{"index": 0, "function": {"arguments": '{"city": '}}]},
        {"tool_calls": [{"index": 0, "function": {"arguments": '"Oslo"}'}}]},
    ]
    choices = [{"index": 0, "delta": d, "token_ids": [i]} for i, d in enumerate(deltas)]
    choices[-1]["finish_reason"] = "tool_calls"
    return sse(*({"id": "cmpl-1", "choices": [choice]} for choice in choices))


async def test_buffered_response_contains_tool_call(client, engines):
    engines.queue("d0", (200, tool_call_stream()))

    response = await client.post("/v1/chat/completions", json=TOOL_CHAT)

    [choice] = response.json()["choices"]
    [call] = choice["message"]["tool_calls"]
    assert call["function"] == {"name": "weather", "arguments": '{"city": "Oslo"}'}
    assert choice["finish_reason"] == "tool_calls"


async def test_stream_relays_tool_call_chunks(client, engines):
    engines.queue("d0", (200, tool_call_stream()))

    response = await client.post("/v1/chat/completions", json={**TOOL_CHAT, "stream": True})

    *frames, done = events(response.text)
    parts = [f["choices"][0]["delta"]["tool_calls"][0]["function"] for f in frames]
    assert parts == [{"name": "weather"}, {"arguments": '{"city": '}, {"arguments": '"Oslo"}'}]
    assert frames[-1]["choices"][0]["finish_reason"] == "tool_calls"
    assert done == "[DONE]"


@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streamed"])
async def test_both_engines_receive_tools_and_response_format(client, engines, stream):
    schema = {"name": "city", "schema": {"type": "object"}}
    extra = {"response_format": {"type": "json_schema", "json_schema": schema}, "stream": stream}

    await client.post("/v1/chat/completions", json={**TOOL_CHAT, **extra})

    [prefill], [decode] = engines.legs("p0"), engines.legs("d0")
    for leg in (prefill, decode):
        assert leg["response_format"] == extra["response_format"]
        assert (leg["tools"], leg["tool_choice"]) == (TOOL_CHAT["tools"], "auto")


def tool_call(finish: str | None = None) -> dict[str, object]:
    """Chat chunk with a complete tool call."""
    function = {"name": "weather", "arguments": '{"city": "Oslo"}'}
    call = {"index": 0, "id": "call-1", "type": "function", "function": function}
    return {"choices": [{"index": 0, "delta": {"tool_calls": [call]}, "finish_reason": finish}]}


ROLE = {"choices": [{"index": 0, "delta": {"role": "assistant"}}]}
USAGE = {"choices": [], "usage": {"prompt_tokens": 1, "completion_tokens": 80, "total_tokens": 81}}


HELD = {"choices": [{"index": 0, "delta": {"content": None}}]}
EMPTY = {"choices": [{"index": 0, "text": "", "finish_reason": None}]}
LAST = {"choices": [{"index": 0, "text": "Oslo", "finish_reason": "length"}]}


@pytest.mark.parametrize(
    ("path", "body", "chunks"),
    [
        ("/v1/chat/completions", TOOL_CHAT, [ROLE, *[HELD] * 80, tool_call("tool_calls")]),
        ("/v1/completions", PROMPT, [*[EMPTY] * 80, LAST]),
    ],
    ids=["chat", "completion"],
)
@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streamed"])
async def test_trtllm_chunks_without_text_count_as_output(
    build, connect, make_config, engines, journal, path, body, chunks, stream
):
    params = {"ctx_request_id": 11, "first_gen_tokens": [5]}
    prefilled = {"choices": [{"index": 0, "disaggregated_params": params}], "prompt_token_ids": [1]}
    engines.queue("p0", (200, prefilled))
    engines.queue("d0", (200, sse(*chunks, USAGE)))
    client = await connect(build(make_config(backend="trtllm", connector="ucx")))

    response = await client.post(path, json={**body, "stream": stream})

    assert response.status_code == 200
    assert "Oslo" in response.text
    [row] = journal()
    assert (row["terminal"], row["attempts"], row["output_len"]) == ("completed", 1, 80)


@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streamed"])
@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/v1/completions", {"prompt": "hi", "max_tokens": 1}),
        ("/v1/chat/completions", {**CHAT, "max_tokens": None, "max_completion_tokens": 1}),
    ],
    ids=["completions", "chat"],
)
async def test_trtllm_one_token_runs_on_prefill(
    build, connect, make_config, engines, journal, path, body, stream
):
    engines.queue("p0", (200, one_token(path.endswith("/chat/completions"))))
    app = build(make_config(**TRTLLM))
    client = await connect(app)

    response = await client.post(path, json={**body, "stream": stream})

    assert response.status_code == 200
    assert "A" in response.text
    [leg] = engines.legs("p0")
    assert leg["stream"] is True
    assert "disaggregated_params" not in leg
    assert engines.legs("d0") == []
    [row] = journal()
    assert (row["single_leg"], row["prefill_iid"], row["decode_iid"]) == (True, "p0", "p0")
    assert (row["terminal"], row["output_len"], row["crossed"]) == ("completed", 1, False)
    assert row["prefill_role"] == "prefill"
    assert row["ttft_s"] == row["first_byte_s"]
    assert row["upstream_seconds"]["prefill"] > 0
    assert row["upstream_seconds"]["decode"] == 0
    assert row["decode_attempts"] == 0
    assert app.state.router.decode_attempts == 0


async def test_vllm_one_token_splits(build, connect, engines, journal):
    client = await connect(build())

    response = await client.post("/v1/completions", json={**PROMPT, "max_tokens": 1})

    assert response.status_code == 200
    assert (len(engines.legs("p0")), len(engines.legs("d0"))) == (1, 1)
    [row] = journal()
    assert (row["single_leg"], row["crossed"]) == (False, True)


async def test_one_token_retries_on_another_prefill(build, connect, make_config, engines, journal):
    engines.queue("p0", (503, "busy"))
    engines.queue("p1", (200, one_token()))
    fleet = [("p0", Role.PREFILL), ("p1", Role.PREFILL), ("d0", Role.DECODE)]
    client = await connect(build(make_config(fleet, serving=_serving(), **TRTLLM)))

    response = await client.post("/v1/completions", json={**PROMPT, "max_tokens": 1})

    assert response.status_code == 200
    [row] = journal()
    assert (row["attempts"], row["prefill_iid"], row["decode_iid"]) == (2, "p1", "p1")
    assert engines.legs("d0") == []


async def test_one_token_runs_without_a_decode_engine(
    build, connect, make_config, engines, journal
):
    engines.queue("p0", (200, one_token()))
    client = await connect(build(make_config([("p0", Role.PREFILL)], pin=True, **TRTLLM)))

    response = await client.post("/v1/completions", json={**PROMPT, "max_tokens": 1})

    assert response.status_code == 200
    assert journal()[0]["single_leg"] is True


async def test_one_token_timeout_is_a_prefill_timeout(
    build, connect, make_config, engines, journal
):
    engines.queue("p0", HANG)
    app = build(make_config(prefill_timeout_s=0.05, serving=_serving(max_attempts=1), **TRTLLM))
    client = await connect(app)

    response = await client.post("/v1/completions", json={**PROMPT, "max_tokens": 1})

    assert response.status_code == 504
    assert response.json()["error"]["type"] == "prefill"
    failures = app.state.router.scheduler.availability.failures
    assert (failures[LEG_TIMEOUT]["p0"], failures[LEG_STREAM]["p0"]) == (1, 0)
    [row] = journal()
    [failure] = row["attempt_failures"]
    assert failure["prefill_iid"] == "p0"
    assert failure["error_message"].startswith("prefill leg against http://p0")


async def test_one_token_hold_is_a_prefill_failure(
    build, connect, make_config, journal, monkeypatch
):
    app = build(make_config(serving=_serving(max_attempts=1), **TRTLLM))
    client = await connect(app)
    prepare = execution.prepare_attempt

    async def held(*args):
        prepared = await prepare(*args)
        hold(app.state.router, "wave")
        return prepared

    monkeypatch.setattr(execution, "prepare_attempt", held)

    await client.post("/v1/completions", json={**PROMPT, "max_tokens": 1})

    [failure] = journal()[0]["attempt_failures"]
    assert (failure["phase"], failure["reason"]) == ("prefill", "not_ready")


async def test_one_token_engine_error_is_an_inference_failure(build, connect, make_config, engines):
    engines.queue("p0", (503, "busy"))
    app = build(make_config(serving=_serving(max_attempts=1), **TRTLLM))
    client = await connect(app)

    response = await client.post("/v1/completions", json={**PROMPT, "max_tokens": 1})

    assert response.status_code == 502
    failures = app.state.router.scheduler.availability.failures
    assert (failures[LEG_INFERENCE_STATUS]["p0"], failures[LEG_TIMEOUT]["p0"]) == (1, 0)


async def test_one_token_stream_failure_suspects_engine_without_producer(
    build, connect, make_config, engines
):
    engines.queue("p0", (200, [sse(chunk("A", 5), done=False), HANG]))
    fields = {"decode_read_timeout_s": 0.05, **TRTLLM}
    app = build(make_config(serving=_serving(max_attempts=1), **fields))
    client = await connect(app)

    await client.post("/v1/completions", json={**PROMPT, "max_tokens": 1, "stream": True})

    assert app.state.router.verifier.sources == {"p0": {""}}


async def test_one_token_sends_a_prefill_request_id(
    build, connect, make_config, engines, monkeypatch
):
    engines.queue("p0", (200, one_token()))
    app = build(make_config(**TRTLLM))
    sent = []
    decode = app.state.router.engines.decode

    def spy(*args, **kwargs):
        sent.append(kwargs["request_id"])
        return decode(*args, **kwargs)

    monkeypatch.setattr(app.state.router.engines, "decode", spy)
    client = await connect(app)

    await client.post("/v1/completions", json={**PROMPT, "max_tokens": 1})

    [request_id] = sent
    assert request_id.endswith("-a1-prefill")


@pytest.fixture
async def borrowed_one_token(build, connect, make_config, engines):
    """Router with a one-token request held on the decode engine that lends it prefill."""
    cfg = make_config(
        (("p0", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE)),
        serving=ServingPolicy(prefill_on_decode=True),
        **TRTLLM,
    )
    lends = dataclasses.replace(
        profile("d0"), decode_prefill_slowdown=0.5, decode_prefill_max_share=0.9
    )
    ProfileStore(cfg.profiles_path).put(lends)
    app = build(cfg)
    router = app.state.router
    router.monitor.dispatched("p0", Request("r0", 30_000, Phase.PREFILL))
    release = asyncio.Event()
    engines.queue("d0", (200, [release, one_token()]))
    client = await connect(app)
    sent = asyncio.create_task(client.post("/v1/completions", json={**PROMPT, "max_tokens": 1}))
    await engines.arrived(1)
    yield SimpleNamespace(router=router, lender="d0", release=release, sent=sent)
    release.set()
    assert (await sent).status_code == 200


async def test_borrowed_one_token_starts_its_lent_window(borrowed_one_token):
    monitor = borrowed_one_token.router.monitor
    clock = monitor._clock
    monitor._clock = lambda: clock() + 1.0

    assert monitor.lent_prefill_s(borrowed_one_token.lender) == 0.0


async def test_borrowed_one_token_keeps_the_lender_stalled(borrowed_one_token):
    monitor, lender = borrowed_one_token.router.monitor, borrowed_one_token.lender
    monitor.dispatched(lender, Request("w0", 10, Phase.DECODE, prefill_instance="p0"))
    monitor.missed_first_token(lender)

    borrowed_one_token.release.set()
    await borrowed_one_token.sent

    assert monitor.decode_stalled(lender)


async def test_borrowed_one_token_journals_the_lender_role(borrowed_one_token, journal):
    borrowed_one_token.release.set()
    await borrowed_one_token.sent

    [row] = journal()
    assert (row["prefill_iid"], row["prefill_role"]) == (borrowed_one_token.lender, "decode")


async def test_borrowed_one_token_has_unlimited_first_token_slack(borrowed_one_token):
    monitor = borrowed_one_token.router.monitor

    assert monitor.first_token_slack(borrowed_one_token.lender) == math.inf


async def test_one_token_waits_past_the_decode_first_token_limit(
    build, connect, make_config, engines
):
    late = asyncio.Event()
    asyncio.get_running_loop().call_later(0.2, late.set)
    engines.queue("p0", (200, [late, one_token()]))
    cfg = make_config(first_token_timeout_s=0.05, serving=_serving(max_attempts=1), **TRTLLM)
    app = build(cfg)
    client = await connect(app)

    response = await client.post("/v1/completions", json={**PROMPT, "max_tokens": 1})

    assert response.status_code == 200
    assert response.json()["usage"]["completion_tokens"] == 1
    assert _risk_events(app) == 0


async def test_one_token_holds_a_prefill_seat(build, connect, make_config, engines):
    release = asyncio.Event()
    engines.queue("p0", (200, [release, one_token()]))
    app = build(trtllm_predictive(make_config))
    client = await connect(app)

    sent = asyncio.create_task(client.post("/v1/completions", json={**PROMPT, "max_tokens": 1}))
    await engines.arrived(1)

    assert len(app.state.router.monitor.instances["p0"].prefill) == 1
    release.set()
    assert (await sent).status_code == 200


async def test_sglang_tool_call_uses_engine_token_count(
    build, connect, make_config, engines, journal
):
    engines.queue("d0", (200, sse(ROLE, tool_call("tool_calls"), USAGE)))
    client = await connect(build(make_config(backend="sglang", connector="mooncake")))

    response = await client.post("/v1/chat/completions", json=TOOL_CHAT)

    assert response.json()["usage"]["completion_tokens"] == 80
    [decode] = engines.legs("d0")
    assert decode["stream_options"] == {"include_usage": True}
    [row] = journal()
    assert (row["output_len"], row["token_accounting"]) == (80, "reported")


@pytest.mark.parametrize(
    ("fleet", "started", "gap", "gaps"),
    [
        ({"backend": "trtllm", "connector": "ucx"}, [ROLE, HELD], 0.01, 1),
        ({"backend": "sglang", "connector": "mooncake"}, [ROLE], 3.0, 79),
    ],
    ids=["trtllm", "sglang"],
)
async def test_held_back_tool_call_is_not_a_stall(
    build, connect, make_config, engines, monkeypatch, fleet, started, gap, gaps
):
    app = build(make_config(**fleet))
    monitor, now, release, stalled = app.state.router.monitor, [1000.0], asyncio.Event(), []
    record = monitor.output_token
    monkeypatch.setattr(monitor, "_clock", lambda: now[0])

    def hold() -> None:
        if not release.is_set():
            now[0] += gap
            stalled.append(monitor.stalled_gap("d0"))
            release.set()

    def output_token(iid: str, rid: str) -> None:
        record(iid, rid)
        asyncio.get_running_loop().call_soon(hold)

    monkeypatch.setattr(monitor, "output_token", output_token)
    params = {"ctx_request_id": 11, "first_gen_tokens": [5]}
    prefilled = {"choices": [{"index": 0, "disaggregated_params": params}], "prompt_token_ids": [1]}
    if fleet["backend"] == "trtllm":
        engines.queue("p0", (200, prefilled))
    call = sse(tool_call("tool_calls"), USAGE)
    engines.queue("d0", (200, [sse(*started, done=False), release, call]))
    client = await connect(app)

    request = client.post("/v1/chat/completions", json=TOOL_CHAT)
    response = await asyncio.wait_for(request, 1)

    assert response.status_code == 200
    assert stalled[0] < 0.02
    assert monitor.current_token_interval("d0") == pytest.approx(gap / gaps)


@pytest.mark.parametrize(("cause", "served_by"), [("liveness", "d1"), ("drift", "d0")])
async def test_silent_tool_call_retries_only_on_lost_engine(
    build, connect, make_config, engines, journal, monkeypatch, cause, served_by
):
    fleet = [(f"p{i}", Role.PREFILL) for i in (0, 1)] + [(f"d{i}", Role.DECODE) for i in (0, 1)]
    fields = {"backend": "sglang", "connector": "mooncake", "decode_read_timeout_s": 0.05}
    app = build(make_config(fleet, **fields))
    router, release, call = app.state.router, asyncio.Event(), sse(tool_call("tool_calls"), USAGE)

    def eject(iid: str, rid: str) -> None:
        router.scheduler.eject(iid, cause)
        asyncio.get_running_loop().call_later(0.2, release.set)

    monkeypatch.setattr(router.monitor, "output_started", eject)
    engines.queue("d0", (200, [sse(ROLE, done=False), release, call]))
    engines.queue("d1", (200, call))
    client = await connect(app)

    response = await client.post("/v1/chat/completions", json=TOOL_CHAT)

    assert "Oslo" in response.text
    [row] = journal()
    assert (row["terminal"], row["decode_iid"]) == ("completed", served_by)


async def test_sglang_completion_counts_token_ids(build, connect, make_config, engines, journal):
    engines.queue("d0", (200, sse(chunk("a", 1), chunk("b", 2, finish_reason="stop"), USAGE)))
    client = await connect(build(make_config(backend="sglang", connector="mooncake")))
    options = {"stream": True, "stream_options": {"include_usage": True}}

    await client.post("/v1/completions", json={**PROMPT, **options})

    [row] = journal()
    assert (row["decode_tokens_observed"], row["token_accounting"]) == (2, "token_ids")


async def test_stream_relays_sglang_extension_chunk(build, connect, make_config, engines):
    extension = {"choices": [], "usage": None, "sglext": {"cached_tokens_details": {}}}
    engines.queue("d0", (200, sse(ROLE, tool_call("tool_calls"), extension, USAGE)))
    client = await connect(build(make_config(backend="sglang", connector="mooncake")))

    response = await client.post("/v1/chat/completions", json={**TOOL_CHAT, "stream": True})

    assert "sglext" in response.text
    assert "completion_tokens" not in response.text


@pytest.mark.parametrize(
    ("fleet", "field", "value"),
    [
        (
            {"backend": "trtllm", "connector": "ucx"},
            "tool_choice",
            {"type": "function", "function": {"name": "weather"}},
        ),
        ({}, "include_reasoning", False),
        ({}, "include_reasoning", 0),
    ],
    ids=["trtllm-named-function", "vllm-hidden-reasoning", "vllm-zero"],
)
async def test_unsupported_split_request_returns_400(
    build, connect, make_config, engines, fleet, field, value
):
    client = await connect(build(make_config(**fleet)))

    response = await client.post("/v1/chat/completions", json={**TOOL_CHAT, field: value})

    assert response.status_code == 400
    assert response.json()["error"]["param"] == field
    assert not engines.requests


async def test_the_prefill_leg_asks_one_token_and_decode_receives_its_descriptor(client, engines):
    await client.post("/v1/completions", json=PROMPT)

    [prefill], [decode] = engines.legs("p0"), engines.legs("d0")
    assert prefill["max_tokens"] == 1
    assert not prefill["stream"]
    assert prefill["model"] == MODEL
    assert decode["kv_transfer_params"] == DESCRIPTOR
    assert decode["stream"]
    assert decode["max_tokens"] == 4


async def test_the_client_request_id_reaches_the_journal_not_the_response(client, journal):
    response = await client.post("/v1/completions", json=PROMPT, headers={"x-request-id": "c-1"})

    [row] = journal()
    assert row["client_rid"] == "c-1"
    assert response.headers["x-request-id"] not in ("", "c-1")


@pytest.mark.parametrize("keep", [False, True], ids=["stripped", "return-token-ids"])
async def test_a_stream_relays_each_token_and_the_terminator(client, keep):
    body = {**PROMPT, "stream": True, **({"return_token_ids": True} if keep else {})}

    response = await client.post("/v1/completions", json=body)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    *frames, done = events(response.text)
    assert [f["choices"][0]["text"] for f in frames] == ["Hel", "lo"]
    assert all(("token_ids" in f["choices"][0]) is keep for f in frames)
    assert done == "[DONE]"


async def test_a_stream_relays_held_back_text_that_carries_no_new_token(client, engines, journal):
    held = {"id": "cmpl-1", "choices": [{"index": 0, "text": "é", "token_ids": []}]}
    engines.queue("d0", (200, sse(chunk("a", 1), held, chunk("b", 2))))

    response = await client.post("/v1/completions", json={**PROMPT, "stream": True})

    assert [f["choices"][0]["text"] for f in events(response.text)[:-1]] == ["a", "é", "b"]
    [row] = journal()
    assert (row["status"], row["output_len"], row["attempt_failures"]) == (200, 2, [])


async def test_a_stream_relays_text_on_a_finish_chunk_that_carries_no_new_token(
    client, engines, journal
):
    tail = {
        "id": "cmpl-1",
        "choices": [{"index": 0, "text": "é", "token_ids": [], "finish_reason": "length"}],
    }
    engines.queue("d0", (200, sse(chunk("a", 1), tail)))

    response = await client.post("/v1/completions", json={**PROMPT, "stream": True})

    assert [f["choices"][0]["text"] for f in events(response.text)[:-1]] == ["a", "é"]
    [row] = journal()
    assert (row["status"], row["output_len"]) == (200, 1)


async def test_text_without_token_ids_before_the_first_token_fails_the_leg(
    client, engines, journal
):
    bare = {"id": "cmpl-1", "choices": [{"index": 0, "text": "a", "token_ids": []}]}
    engines.queue("d0", (200, sse(bare, bare)))

    await client.post("/v1/completions", json={**PROMPT, "stream": True})

    failures = [f["error_message"] for r in journal() for f in r["attempt_failures"]]
    assert any("lacks valid token_ids" in m for m in failures)


async def test_a_stream_holds_metadata_frames_until_the_first_token(client, engines):
    role = {"id": "cmpl-1", "choices": [{"index": 0, "text": ""}]}
    engines.queue("d0", (200, sse(role, chunk("a", 1))))

    response = await client.post("/v1/completions", json={**PROMPT, "stream": True})

    assert [f["choices"][0]["text"] for f in events(response.text)[:-1]] == ["", "a"]


@pytest.mark.parametrize(
    ("host", "reply", "status", "phase", "detail"),
    [
        ("p0", (500, "boom"), 502, "prefill", "http://p0:8000 failed (500)"),
        ("p0", (504, "slow"), 504, "prefill", "http://p0:8000 failed (504)"),
        ("p0", (200, {"choices": []}), 502, "prefill", "no handoff"),
        ("p0", None, 502, "prefill", "peer closed"),
        ("d0", (500, "boom"), 502, "decode", "http://d0:8000 failed (500)"),
        ("d0", (200, sse()), 502, "decode", "[DONE] before any token"),
        ("d0", (200, sse(chunk("a", 1), done=False)), 502, "decode", "before the [DONE]"),
        (
            "d0",
            (200, sse({"error": {"message": "oom", "code": 503}})),
            502,
            "decode",
            "d0:8000 failed (503)",
        ),
        ("d0", (408, "late"), 504, "decode", "http://d0:8000 failed (408)"),
    ],
    ids=[
        "prefill-error",
        "prefill-timeout-status",
        "prefill-no-descriptor",
        "prefill-dropped",
        "decode-error",
        "decode-empty",
        "decode-unterminated",
        "decode-error-event",
        "decode-timeout-status",
    ],
)
async def test_an_engine_fault_maps_to_its_phase_and_status(
    build, connect, make_config, engines, journal, host, reply, status, phase, detail
):
    client = await connect(build(make_config(serving=_serving(max_attempts=1))))
    engines.queue(host, reply)

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == status
    assert response.json()["error"] == {
        "message": "Upstream request failed",
        "type": phase,
        "code": phase,
    }
    [row] = journal()
    assert row["terminal"] == "failed"
    assert detail in row["error"]


async def test_a_refused_prefill_connection_fails_the_request(
    build, connect, make_config, engines, journal
):
    client = await connect(build(make_config(serving=_serving(max_attempts=1))))
    engines.refused.add("p0")

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 502
    assert journal()[0]["reason"] == "engine_unreachable"


async def test_a_transient_prefill_fault_retries_on_another_producer(
    build, connect, engines, journal, router_two_prefills
):
    client = await connect(build(router_two_prefills))
    engines.queue("p0", (503, "busy"))

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 200
    [row] = journal()
    assert (row["attempts"], row["prefill_iid"]) == (2, "p1")
    [failure] = row["attempt_failures"]
    assert failure["retry_scheduled"]
    assert failure["prefill_iid"] == "p0"


async def test_a_retry_with_no_engine_left_answers_backend_unavailable(
    build, connect, make_config, engines, journal
):
    client = await connect(build(make_config(pin=True, serving=_serving())))
    engines.queue("p0", (503, "busy"))

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    assert response.json()["error"]["type"] == "backend_unavailable"
    [row] = journal()
    assert row["reason"] == "no_engine"
    assert row["attempt_failures"][-1]["retry_reason"] == "not_dispatched"


@pytest.mark.parametrize(
    ("serving", "reply", "status", "why"),
    [
        ({"retry_budget": 0}, (503, "busy"), 502, "shared_budget"),
        ({}, (400, "bad prompt"), 400, "non_transient"),
        ({"max_attempts": 1}, (503, "busy"), 502, "attempt_limit"),
    ],
    ids=["no-credit", "client-error", "one-attempt"],
)
async def test_a_failure_that_may_not_retry_records_why(
    build, connect, engines, journal, make_config, serving, reply, status, why
):
    cfg = make_config(
        engines=[("p0", Role.PREFILL), ("p1", Role.PREFILL), ("d0", Role.DECODE)],
        serving=_serving(**serving),
    )
    client = await connect(build(cfg))
    engines.queue("p0", reply)

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == status
    [failure] = journal()[0]["attempt_failures"]
    assert failure["retry_reason"] == why
    assert not engines.legs("p1")


@pytest.mark.parametrize(
    ("host", "reply", "status", "error_type", "reason"),
    [
        ("p0", (400, {"error": {"message": "prompt is too long for http://p0:8000"}}), 400,
         "invalid_request_error", "prompt is too long for"),
        ("d0", (400, {"message": "temperature must be at least 0"}), 400,
         "invalid_request_error", "temperature must be at least 0"),
        ("p0", (413, "payload too large"), 413, "request_too_large", "payload too large"),
        ("p0", (422, {"detail": [{"msg": "top_p must be at most 1"}]}), 422,
         "invalid_request_error", "top_p must be at most 1"),
    ],
    ids=["prefill-400", "decode-400", "prefill-413", "prefill-422"],
)  # fmt: skip
async def test_an_engine_rejection_of_the_client_request_reaches_the_client(
    build, connect, engines, journal, router_two_prefills, host, reply, status, error_type, reason
):
    client = await connect(build(router_two_prefills))
    engines.queue(host, reply)

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == status
    error = response.json()["error"]
    assert error["type"] == error_type
    assert reason in error["message"]
    assert "p0" not in response.text
    assert "8000" not in response.text
    [row] = journal()
    assert (row["status"], row["attempts"]) == (status, 1)
    assert [failure["retry_reason"] for failure in row["attempt_failures"]] == ["non_transient"]


@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streamed"])
@pytest.mark.parametrize("status", [400, 413, 422])
@pytest.mark.parametrize("host", ["p0", "d0"], ids=["prefill", "decode"])
async def test_a_rejection_before_output_has_the_same_status_on_both_legs(
    build, connect, engines, make_config, host, status, stream
):
    client = await connect(build(make_config(serving=_serving())))
    engines.queue(host, (status, {"error": {"message": "bad value"}}))

    response = await client.post("/v1/completions", json={**PROMPT, "stream": stream})

    assert response.status_code == status
    assert response.json()["error"]["message"] == "bad value"


async def test_an_engine_that_rejects_a_client_request_keeps_serving(
    build, connect, engines, journal, make_config
):
    client = await connect(build(make_config(serving=_serving())))
    engines.queue("p0", (400, "bad prompt"))

    rejected = await client.post("/v1/completions", json=PROMPT)
    served = await client.post("/v1/completions", json=PROMPT)

    assert (rejected.status_code, served.status_code) == (400, 200)
    assert journal()[1]["prefill_iid"] == "p0"


@pytest.mark.parametrize(
    "reply",
    [
        (401, "unauthorized"),
        (403, "forbidden"),
        (400, {"error": {"message": "unknown field kv_transfer_params"}}),
        (400, {"error": {"message": "return_token_ids is not supported"}}),
    ],
    ids=["401", "403", "reserved-field", "token-id-field"],
)
async def test_an_engine_rejection_the_router_caused_answers_502(
    build, connect, make_config, engines, reply
):
    client = await connect(build(make_config(serving=_serving(max_attempts=1))))
    engines.queue("p0", reply)

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 502
    assert response.json()["error"]["message"] == "Upstream request failed"


async def test_a_decode_fault_retries_without_the_failed_engines(
    build, connect, make_config, engines, journal
):
    cfg = make_config(
        engines=[("p0", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE)],
        serving=_serving(),
    )
    client = await connect(build(cfg))
    engines.queue("d0", (500, "boom"))

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 200
    row = journal()[0]
    assert (row["attempts"], row["decode_iid"]) == (2, "d1")


async def test_a_stream_that_fails_after_output_ends_with_an_error_event(
    build, connect, make_config, engines, journal
):
    client = await connect(build(make_config(serving=_serving(max_attempts=1))))
    error = {"error": {"message": "engine died", "code": 500}}
    engines.queue("d0", (200, sse(chunk("a", 1), error)))

    response = await client.post("/v1/completions", json={**PROMPT, "stream": True})

    assert response.status_code == 200
    first, last = events(response.text)
    assert first["choices"][0]["text"] == "a"
    assert last["error"] == {
        "message": "Upstream request failed",
        "type": "decode",
        "code": "failed",
    }
    [row] = journal()
    assert (row["terminal"], row["status"]) == ("failed", 200)


async def test_a_stream_that_fails_before_output_answers_an_error_status(
    build, connect, make_config, engines
):
    client = await connect(build(make_config(serving=_serving(max_attempts=1))))
    engines.queue("d0", (500, "boom"))

    response = await client.post("/v1/completions", json={**PROMPT, "stream": True})

    assert response.status_code == 502
    assert response.json()["error"]["type"] == "decode"


async def test_a_response_over_max_response_bytes_fails_in_decode(
    build, connect, make_config, journal
):
    cfg = make_config(serving=_serving(max_attempts=1, max_response_bytes=64))
    client = await connect(build(cfg))

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 502
    assert response.json()["error"]["type"] == "decode"
    assert journal()[0]["reason"] == "response_limit"


async def test_a_decode_without_a_first_token_in_time_answers_504(
    build, connect, make_config, engines, journal
):
    cfg = make_config(serving=_serving(max_attempts=1), first_token_timeout_s=0.05)
    client = await connect(build(cfg))
    engines.queue("d0", "hang")

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 504
    assert response.json()["error"]["type"] == "decode"
    assert "no first token within" in journal()[0]["error"]


async def test_a_failed_decode_journals_its_leg(build, connect, make_config, engines, journal):
    engines.queue("d0", (500, "boom"))
    client = await connect(build(make_config(serving=_serving(max_attempts=1))))

    await client.post("/v1/completions", json=PROMPT)

    assert "decode leg against http://d0" in journal()[0]["error"]


@pytest.mark.parametrize(
    ("lent_tokens", "reply", "status"),
    [
        pytest.param(3000, "late", 200, id="waits-for-its-lent-prefill"),
        pytest.param(0, "late", 504, id="nothing-lent"),
        pytest.param(1000, "hang", 504, id="stuck-past-its-lent-prefill"),
    ],
)
async def test_decode_leg_waits_for_lent_prefill(
    build, connect, make_config, engines, lent_tokens, reply, status
):
    app = build(make_config(serving=_serving(max_attempts=1), first_token_timeout_s=0.05))
    client = await connect(app)
    if lent_tokens:
        # The nominal profile prefills 3,000 tokens in 0.31 s and 1,000 tokens in 0.11 s.
        lent = Request("lent", lent_tokens, Phase.PREFILL, borrowed=True)
        app.state.router.monitor.dispatched("d0", lent)
    if reply == "late":
        late = asyncio.Event()
        asyncio.get_running_loop().call_later(0.15, late.set)
        engines.queue("d0", late)
    else:
        engines.queue("d0", reply)

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == status


@pytest.mark.parametrize(
    ("busy", "overtaken", "reply", "status", "past_limit"),
    [
        pytest.param(True, False, "late", 200, True, id="queued-behind-others"),
        pytest.param(False, False, "late", 504, False, id="alone-on-its-engine"),
        pytest.param(True, True, "late", 504, False, id="a-later-leg-went-first"),
        pytest.param(True, False, "hang", 504, True, id="queued-until-it-times-out"),
    ],
)
async def test_a_decode_leg_queued_on_a_busy_engine_waits_past_its_limit(
    build,
    connect,
    make_config,
    engines,
    journal,
    monkeypatch,
    busy,
    overtaken,
    reply,
    status,
    past_limit,
):
    app = build(make_config(serving=_serving(max_attempts=1), first_token_timeout_s=0.1))
    client = await connect(app)
    monitor = app.state.router.monitor
    loop = asyncio.get_running_loop()
    late = asyncio.Event()
    leg_started = monitor.leg_started

    def later_leg_streams() -> None:
        monitor.dispatched("d0", Request("later", 100, Phase.DECODE))
        leg_started("d0", "later", None)
        monitor.output_token("d0", "later")

    def started(iid, rid, *args, **kwargs):
        # Time the engine's other requests and its late reply from the leg's own start.
        leg_started(iid, rid, *args, **kwargs)
        loop.call_later(0.2, late.set)
        if busy:
            for at in (0.05, 0.1, 0.15):
                loop.call_later(at, monitor.output_token, "d0", "busy")
        if overtaken:
            loop.call_later(0.05, later_leg_streams)

    monkeypatch.setattr(monitor, "leg_started", started)
    if busy:
        monitor.dispatched("d0", Request("busy", 100, Phase.DECODE))
        monitor.output_token("d0", "busy")
    engines.queue("d0", late if reply == "late" else reply)

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == status
    row = journal()[0]
    assert (row["queued_past_limit_s"] > 0) is past_limit
    failures = [failure["queued_past_limit_s"] for failure in row["attempt_failures"]]
    assert failures == ([] if status == 200 else [row["queued_past_limit_s"]])


def _priced_seat_waits(monkeypatch, *waits_s):
    waits = iter(waits_s)
    monkeypatch.setattr(
        execution, "decode_check", lambda *_, **__: execution.DecodeCheck(None, next(waits, 0.0))
    )


def _predictive(make_config, **fields):
    return make_config(
        serving=_serving(**fields), admission="predictive", first_token_timeout_s=0.05
    )


@pytest.mark.parametrize(
    ("seat_wait_s", "reply_s", "status"),
    [
        pytest.param(0.3, 0.15, 200, id="within-the-priced-wait"),
        pytest.param(0.0, 0.15, 504, id="no-priced-wait"),
        pytest.param(0.1, 0.4, 504, id="past-the-priced-wait"),
    ],
)
async def test_decode_leg_waits_for_priced_seat(
    build, connect, make_config, engines, monkeypatch, seat_wait_s, reply_s, status
):
    _priced_seat_waits(monkeypatch, seat_wait_s)
    client = await connect(build(_predictive(make_config, max_attempts=1)))
    late = asyncio.Event()
    asyncio.get_running_loop().call_later(reply_s, late.set)
    engines.queue("d0", late)

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == status


@pytest.mark.parametrize(
    ("samples", "status"),
    [pytest.param(16, 200, id="with-headroom"), pytest.param(0, 504, id="without-headroom")],
)
async def test_slot_headroom_extends_first_token_limit(
    build, connect, make_config, engines, monkeypatch, samples, status
):
    _priced_seat_waits(monkeypatch, 0.1)
    app = build(_predictive(make_config, max_attempts=1))
    client = await connect(app)
    for _ in range(samples):
        app.state.router.scheduler.slot_headroom.note(0.2)
    late = asyncio.Event()
    asyncio.get_running_loop().call_later(0.25, late.set)
    engines.queue("d0", late)

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == status


@pytest.mark.parametrize(
    ("seat_wait_s", "calibrated_s"), [(0.3, 0.05), (0.0, None)], ids=["seat-wait", "no-seat-wait"]
)
async def test_seat_wait_stays_out_of_lending_slack(
    build, connect, make_config, engines, monkeypatch, seat_wait_s, calibrated_s
):
    _priced_seat_waits(monkeypatch, seat_wait_s)
    app = build(_predictive(make_config, max_attempts=1))
    client = await connect(app)
    monitor = app.state.router.monitor
    started = []
    leg_started = monitor.leg_started
    monkeypatch.setattr(
        monitor,
        "leg_started",
        lambda *args, **kwargs: started.append(kwargs) or leg_started(*args, **kwargs),
    )
    gate = asyncio.Event()
    engines.queue("d0", gate)

    sent = asyncio.create_task(client.post("/v1/completions", json=PROMPT))
    await engines.arrived(2)
    slack = monitor.first_token_slack("d0")
    gate.set()
    response = await sent

    assert response.status_code == 200
    assert started == [{"calibrated_s": calibrated_s}]
    assert 0 <= slack <= 0.05


@pytest.mark.parametrize(
    ("concurrent", "seat_at", "wait_s"),
    [(True, 10.5, 0.0), (False, 10.5, 0.5), (False, 9.5, 0.0), (False, None, 0.0)],
    ids=["concurrent", "sequential", "seat-already-free", "no-priced-wait"],
)
def test_decode_leg_adds_seat_wait_left(concurrent, seat_at, wait_s):
    router = SimpleNamespace(
        engines=SimpleNamespace(kv=SimpleNamespace(concurrent=concurrent)), _clock=lambda: 10.0
    )
    state = SimpleNamespace(decode_seat_at=seat_at)

    assert execution.leg_seat_wait_s(router, state) == wait_s


def _fake_clock(monkeypatch, router) -> list[float]:
    now = [time.monotonic()]

    def tick() -> float:
        return now[0]

    for target in (
        router,
        router.monitor,
        router.scheduler,
        router.admission_queue,
        *router.dispatcher.queues.values(),
    ):
        monkeypatch.setattr(target, "_clock", tick)
    return now


async def test_router_queued_leg_adds_seat_wait_left(
    build, connect, make_config, engines, monkeypatch
):
    _priced_seat_waits(monkeypatch, 0.3, 0.3)
    serving = _serving(max_attempts=1, queue_capacity=4, queue_timeout_s=5.0)
    app = build(make_config(serving=serving, admission="predictive", first_token_timeout_s=1.0))
    client = await connect(app)
    router = app.state.router
    now = _fake_clock(monkeypatch, router)
    router.sequence_limits["d0"] = 1
    limits = []
    leg_started = router.monitor.leg_started
    monkeypatch.setattr(
        router.monitor,
        "leg_started",
        lambda iid, rid, limit_s, **kwargs: (
            limits.append(limit_s) or leg_started(iid, rid, limit_s, **kwargs)
        ),
    )
    queued = asyncio.Event()
    place = router.dispatcher.place

    async def watch_place(request, **kwargs):
        if request.phase is Phase.DECODE and limits:
            queued.set()
        return await place(request, **kwargs)

    monkeypatch.setattr(router.dispatcher, "place", watch_place)
    held = asyncio.Event()
    engines.queue("d0", held)

    first = asyncio.create_task(client.post("/v1/completions", json=PROMPT))
    await engines.arrived(2)
    second = asyncio.create_task(client.post("/v1/completions", json=PROMPT))
    await queued.wait()
    now[0] += 0.2
    held.set()

    assert ((await first).status_code, (await second).status_code) == (200, 200)
    assert limits[0] > 1.3
    assert limits[0] - limits[1] == pytest.approx(0.2)


async def test_retry_without_seat_wait_gets_calibrated_limit(
    build, connect, make_config, engines, monkeypatch, journal
):
    _priced_seat_waits(monkeypatch, 0.3)
    fleet = (("p0", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE))
    cfg = make_config(
        fleet,
        serving=_serving(max_attempts=2),
        admission="predictive",
        first_token_timeout_s=0.05,
        request_timeout_s=2.0,
    )
    client = await connect(build(cfg))
    engines.queue("d0", "hang")
    engines.queue("d1", "hang")

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 504
    first, second = journal()[0]["attempt_failures"]
    limits = [
        float(re.search(r"within ([0-9.]+)s", leg["error_message"])[1]) for leg in (first, second)
    ]
    assert limits[0] > limits[1] + 0.15
    assert limits[1] == 0.05


async def test_retry_seat_wait_ends_at_ttft_deadline(
    build, connect, make_config, engines, monkeypatch, journal
):
    _priced_seat_waits(monkeypatch, 1.9, 0.5)
    fleet = (("p0", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE))
    cfg = make_config(
        fleet,
        serving=_serving(max_attempts=2),
        admission="predictive",
        first_token_timeout_s=0.05,
        request_timeout_s=5.0,
    )
    client = await connect(build(cfg))
    engines.queue("d0", "hang")
    engines.queue("d1", "hang")

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 504
    first, second = journal()[0]["attempt_failures"]
    limits = [
        float(re.search(r"within ([0-9.]+)s", leg["error_message"])[1]) for leg in (first, second)
    ]
    assert limits[0] > 1.5
    assert limits[1] < 0.2


async def test_retry_drops_stale_seat_time(
    build, connect, make_config, engines, monkeypatch, journal
):
    _priced_seat_waits(monkeypatch, 0.5)
    fleet = (("p0", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE))
    cfg = make_config(
        fleet,
        serving=_serving(max_attempts=2),
        admission="predictive",
        first_token_timeout_s=0.05,
        request_timeout_s=2.0,
    )
    client = await connect(build(cfg))
    engines.queue("d0", (503, "busy"))
    engines.queue("d1", "hang")

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 504
    assert "within 0.05s" in journal()[0]["attempt_failures"][-1]["error_message"]


def _risk_events(app) -> int:
    safety = app.state.router.controller.safety
    return safety.consolidation_evidence_snapshot()["risk_events"]["first_token_timeout"]


@pytest.mark.parametrize(
    ("delay_s", "risks"), [(1.5, 1), (0.5, 0)], ids=["late-first-token", "on-time-first-token"]
)
async def test_late_first_token_is_controller_risk(
    build, connect, make_config, engines, monkeypatch, delay_s, risks
):
    _priced_seat_waits(monkeypatch, 2.0)
    cfg = make_config(
        serving=_serving(max_attempts=1), admission="predictive", first_token_timeout_s=1.0
    )
    app = build(cfg)
    client = await connect(app)
    now = _fake_clock(monkeypatch, app.state.router)
    gate = asyncio.Event()
    engines.queue("d0", gate)

    sent = asyncio.create_task(client.post("/v1/completions", json=PROMPT))
    await engines.arrived(2)
    now[0] += delay_s
    gate.set()
    response = await sent

    assert response.status_code == 200
    assert _risk_events(app) == risks


async def test_seat_time_counts_from_projected_prefill_end(
    build, connect, make_config, engines, monkeypatch
):
    _priced_seat_waits(monkeypatch, 0.2)
    cfg = make_config(
        serving=_serving(max_attempts=1), admission="predictive", first_token_timeout_s=1.0
    )
    app = build(cfg)
    client = await connect(app)
    router = app.state.router
    now = _fake_clock(monkeypatch, router)
    monkeypatch.setattr(router.scheduler, "prefill_ready_s", lambda *_: 0.3)
    limits = []
    leg_started = router.monitor.leg_started
    monkeypatch.setattr(
        router.monitor,
        "leg_started",
        lambda iid, rid, limit_s, **kwargs: (
            limits.append(limit_s) or leg_started(iid, rid, limit_s, **kwargs)
        ),
    )
    prefilled = asyncio.Event()
    engines.queue("p0", prefilled)

    sent = asyncio.create_task(client.post("/v1/completions", json=PROMPT))
    await engines.arrived(1)
    now[0] += 0.3
    prefilled.set()
    response = await sent

    assert response.status_code == 200
    assert limits == [pytest.approx(1.2)]


async def test_lateness_counts_from_decode_call(build, connect, make_config, engines, monkeypatch):
    _priced_seat_waits(monkeypatch, 2.0)
    cfg = make_config(
        serving=_serving(max_attempts=1), admission="predictive", first_token_timeout_s=1.0
    )
    app = build(cfg)
    client = await connect(app)
    now = _fake_clock(monkeypatch, app.state.router)
    prefilled = asyncio.Event()
    engines.queue("p0", prefilled)

    sent = asyncio.create_task(client.post("/v1/completions", json=PROMPT))
    await engines.arrived(1)
    now[0] += 1.5
    prefilled.set()
    response = await sent

    assert response.status_code == 200
    assert _risk_events(app) == 0


async def test_concurrent_leg_after_long_prefill_is_no_risk(
    build, connect, make_config, engines, monkeypatch
):
    _priced_seat_waits(monkeypatch, 2.0)
    fleet = {"backend": "sglang", "connector": "mooncake"}
    app = build(
        make_config(
            serving=_serving(max_attempts=1),
            admission="predictive",
            first_token_timeout_s=1.0,
            **fleet,
        )
    )
    client = await connect(app)
    now = _fake_clock(monkeypatch, app.state.router)
    prefilled, decoded = asyncio.Event(), asyncio.Event()
    engines.queue("p0", prefilled)
    engines.queue("d0", decoded)

    sent = asyncio.create_task(client.post("/v1/completions", json=PROMPT))
    await engines.arrived(2)
    now[0] += 1.5
    prefilled.set()
    now[0] += 0.5
    decoded.set()
    response = await sent

    assert response.status_code == 200
    assert _risk_events(app) == 0


def test_unbounded_first_token_limit_ignores_seat_wait():
    router = SimpleNamespace(cfg=SimpleNamespace(first_token_timeout_s=0.0))

    assert first_token_limit(router, "d0", seat_wait_s=0.5) == 0.0


async def test_decode_leg_holds_deadline_until_first_token(build, connect, make_config, engines):
    app = build(make_config(serving=_serving(max_attempts=1), first_token_timeout_s=0.5))
    client = await connect(app)
    monitor = app.state.router.monitor
    gate = asyncio.Event()
    engines.queue("d0", gate)

    sent = asyncio.create_task(client.post("/v1/completions", json=PROMPT))
    await engines.arrived(2)
    slack = monitor.first_token_slack("d0")
    gate.set()
    response = await sent

    assert response.status_code == 200
    assert 0 < slack <= 0.5
    assert monitor.first_token_slack("d0") == float("inf")


async def test_a_decode_engine_that_misses_a_first_token_stalls_its_next_leg(
    build, connect, make_config, engines
):
    app = build(make_config(serving=_serving(max_attempts=1), first_token_timeout_s=0.05))
    client = await connect(app)
    engines.queue("d0", "hang")

    await client.post("/v1/completions", json=PROMPT)

    monitor = app.state.router.monitor
    monitor.dispatched("d0", Request("r1", 10, Phase.DECODE, prefill_instance="p0"))
    assert monitor.decode_stalled("d0") is True


async def test_the_original_deadline_answers_request_expired(
    build, connect, make_config, engines, journal
):
    client = await connect(build(make_config(request_timeout_s=0.05)))
    engines.queue("p0", "hang")

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 504
    assert response.json()["error"]["type"] == "request_expired"
    [row] = journal()
    assert (row["terminal"], row["reason"]) == ("expired", "deadline")


@pytest.mark.parametrize(
    "event",
    [
        {"choices": [{"index": 0, "text": "a", "token_ids": [1], "mystery": 1}]},
        {"choices": [{"index": 1, "text": "a", "token_ids": [1]}]},
        {"choices": [{"index": 0, "text": 7, "token_ids": [1]}]},
    ],
    ids=["unknown-field", "second-sequence", "non-string-text"],
)
async def test_a_stream_that_cannot_be_assembled_fails_in_decode(
    build, connect, make_config, engines, event
):
    client = await connect(build(make_config(serving=_serving(max_attempts=1))))
    engines.queue("d0", (200, sse(event)))

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 502
    assert response.json()["error"]["type"] == "decode"


async def test_decode_output_without_token_ids_fails_the_attempt(
    build, connect, make_config, engines
):
    client = await connect(build(make_config(serving=_serving(max_attempts=1))))
    engines.queue("d0", (200, sse({"choices": [{"index": 0, "text": "a"}]})))

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 502


@pytest.mark.parametrize("tokenize", [False, True], ids=["estimate", "tokenize"])
@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streamed"])
@pytest.mark.parametrize(
    "prompt",
    [["a", "b"], [[1, 2], [3]], ["a", [1]], [["a", "b"]], [[[1], [2]]], [], [[]]],
    ids=[
        "strings",
        "token-arrays",
        "mixed",
        "nested-strings",
        "nested-token-arrays",
        "empty",
        "nested-empty",
    ],
)
async def test_an_array_without_exactly_one_prompt_answers_400_without_an_engine_request(
    build, connect, make_config, engines, prompt, stream, tokenize
):
    client = await connect(build(make_config(tokenize=tokenize)))
    body = {"prompt": prompt, "stream": stream, "max_tokens": 4}

    response = await client.post("/v1/completions", json=body)

    assert (response.status_code, response.json()["error"]["param"]) == (400, "prompt")
    assert engines.requests == []


@pytest.mark.parametrize(
    "fields",
    [{"prompt": "a", "prompt_embeds": "b"}, {"prompt_embeds": ["a", "b"]}],
    ids=["with-prompt", "several"],
)
async def test_several_prompts_in_prompt_embeds_answer_400(client, engines, fields):
    response = await client.post("/v1/completions", json=fields)

    assert (response.status_code, response.json()["error"]["param"]) == (400, "prompt_embeds")
    assert engines.requests == []


async def test_prompt_embeds_with_an_empty_prompt_reach_the_engine(client, engines):
    response = await client.post("/v1/completions", json={"prompt": "", "prompt_embeds": ["a"]})

    assert response.status_code == 200
    assert engines.legs("d0")[0]["prompt_embeds"] == ["a"]


@pytest.mark.parametrize(
    ("prompt", "sent"),
    [("hi", "hi"), (["hi"], "hi"), ([1, 2], [1, 2]), ([[1, 2]], [1, 2]), ([7], [7])],
    ids=["string", "one-string", "token-ids", "one-token-array", "one-token-id"],
)
async def test_one_prompt_reaches_the_engines(build, connect, make_config, engines, prompt, sent):
    client = await connect(build(make_config(tokenize=True)))
    for host in ("p0", "d0"):
        engines.queue(f"{host}/tokenize", (200, {"count": 1}))

    response = await client.post("/v1/completions", json={"prompt": prompt})

    assert response.status_code == 200
    assert all(body["prompt"] == sent for _, _, body in engines.requests)


async def test_token_counts_come_from_the_engine_when_tokenize_is_on(
    build, connect, make_config, engines, journal
):
    client = await connect(build(make_config(tokenize=True)))
    engines.queue("p0", (200, {"count": 7}))

    await client.post("/v1/completions", json=PROMPT)

    assert journal()[0]["input_len"] == 7
    assert engines.requests[0][1] == "/tokenize"


async def test_a_transient_count_failure_moves_the_count_to_another_engine(
    build, connect, make_config, engines, journal
):
    client = await connect(build(make_config(tokenize=True)))
    engines.queue("d0/tokenize", (503, "busy"))
    engines.queue("p0/tokenize", (200, {"count": 7}))

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 200
    assert journal()[0]["input_len"] == 7
    assert [host for host, path, _ in engines.requests if path == "/tokenize"] == ["d0", "p0"]


async def test_unsent_count_fails_over_without_backoff(
    build, connect, make_config, engines, journal
):
    app = build(make_config(tokenize=True))
    client = await connect(app)
    engines.exhausted.add("d0")
    engines.queue("p0/tokenize", (200, {"count": 7}))

    await client.post("/v1/completions", json=PROMPT)

    [row] = journal()
    assert (row["input_len"], row["reason"]) == (7, "local_resource")
    assert [host for host, path, _ in engines.requests if path == "/tokenize"] == ["p0"]
    assert app.state.router.sizer.backoff == {}


@pytest.mark.parametrize(
    ("reply", "status", "kind"),
    [((400, "too long"), 400, "invalid_request_error"), ((200, {"tokens": []}), 502, "admission")],
    ids=["rejected", "no-count"],
)
async def test_a_failed_count_ends_the_request_in_admission(
    build, connect, make_config, engines, reply, status, kind
):
    client = await connect(build(make_config(tokenize=True)))
    engines.queue("p0", reply)
    engines.queue("d0", reply)

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == status
    assert response.json()["error"]["type"] == kind


async def test_a_token_id_prompt_is_sized_locally(build, connect, make_config, engines, journal):
    client = await connect(build(make_config(tokenize=True)))

    await client.post("/v1/completions", json={"prompt": [1, 2, 3, 4, 5], "max_tokens": 4})

    assert journal()[0]["input_len"] == 5
    assert all(path != "/tokenize" for _, path, _ in engines.requests)


@pytest.mark.parametrize("stream", [True, False], ids=["streamed", "buffered"])
async def test_a_served_request_returns_its_retry_credits_once(build, connect, make_config, stream):
    app = build(make_config(serving=_serving(retry_budget=2, retry_replenish=0.5)))
    client = await connect(app)
    budget = app.state.router.retry_budget
    budget.reserve()
    budget.spend()

    response = await client.post("/v1/completions", json={**PROMPT, "stream": stream})

    assert response.status_code == 200
    assert budget.available == 1.5


def _serving(**fields):
    """Serving policy with 1 ms retry delays."""
    return ServingPolicy(**{"retry_base_s": 0.001, "retry_cap_s": 0.001, **fields})


@pytest.fixture
def router_two_prefills(make_config):
    """Fleet configuration with two prefill engines and one decode engine."""
    return make_config(
        engines=[("p0", Role.PREFILL), ("p1", Role.PREFILL), ("d0", Role.DECODE)],
        serving=_serving(),
    )


async def test_a_stream_that_stalls_after_output_ends_with_an_error_event(
    build, connect, make_config, engines, journal
):
    cfg = make_config(serving=_serving(max_attempts=1), decode_read_timeout_s=0.05)
    client = await connect(build(cfg))
    engines.queue("d0", (200, [sse(chunk("a", 1), done=False), "hang"]))

    response = await client.post("/v1/completions", json={**PROMPT, "stream": True})

    assert response.status_code == 200
    first, last = events(response.text)
    assert first["choices"][0]["text"] == "a"
    assert (last["error"]["type"], last["error"]["code"]) == ("decode", "failed")
    [row] = journal()
    assert "engine went silent between tokens" in row["error"]


async def test_a_stream_past_its_deadline_after_output_ends_with_an_expired_event(
    build, connect, make_config, engines, journal, monkeypatch
):
    timers: list[asyncio.Timeout] = []

    def recorded(delay: float | None) -> asyncio.Timeout:
        timers.append(asyncio.timeout(delay))
        return timers[-1]

    monkeypatch.setattr(
        response_module, "asyncio", SimpleNamespace(**{**vars(asyncio), "timeout": recorded})
    )

    cfg = make_config(serving=_serving(max_attempts=1))
    app = build(cfg)
    router = app.state.router
    elapsed = 0.0
    router._clock = lambda: time.monotonic() + elapsed

    class PassDeadlineAfterFirstChunk:
        """Moves the router past the request deadline once the first chunk reaches the client."""

        def __init__(self, app: ASGIApp) -> None:
            self.app = app

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            async def forward(message: Message) -> None:
                nonlocal elapsed
                await send(message)
                first = message["type"] == "http.response.body" and message.get("body")
                if first and timers and not elapsed:
                    elapsed = cfg.request_timeout_s
                    timers[0].reschedule(asyncio.get_running_loop().time())

            await self.app(scope, receive, forward)

    app.add_middleware(PassDeadlineAfterFirstChunk)
    client = await connect(app)
    engines.queue("d0", (200, [sse(chunk("a", 1), done=False), "hang"]))

    response = await client.post("/v1/completions", json={**PROMPT, "stream": True})

    assert response.status_code == 200
    first, last = events(response.text)
    assert first["choices"][0]["text"] == "a"
    assert (last["error"]["type"], last["error"]["code"]) == ("decode", "expired")
    [row] = journal()
    assert "original request deadline expired" in row["error"]


@pytest.mark.parametrize(
    "address",
    [
        "fd00::7",
        "[::ffff:10.1.2.3]:80",
        "::ffff:10.1.2.3",
        "2001:db8:0:0:0:0:0:1",
        "decode-1.vllm.ns.svc.cluster.local:8000",
        "localhost:8001",
        "p0:8000",
        "d0:8000",
        "d0",
        "10.1.2.3:8000",
    ],
    ids=[
        "bare-ipv6",
        "bracketed-ipv4-mapped",
        "bare-ipv4-mapped",
        "full-ipv6",
        "dns-name-with-port",
        "localhost-with-port",
        "engine-host-with-port",
        "peer-host-with-port",
        "peer-host",
        "ipv4-with-port",
    ],
)
async def test_an_engine_address_in_a_rejection_is_scrubbed(
    build, connect, engines, router_two_prefills, address
):
    client = await connect(build(router_two_prefills))
    engines.queue("p0", (400, {"error": {"message": f"cannot fetch from {address} today"}}))

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 400
    assert response.json()["error"]["message"] == "cannot fetch from <engine> today"


@pytest.mark.parametrize(
    "message",
    [
        "requires version 1.2.3 or later",
        "ratio 3:1 is unsupported",
        "starts at 12:30:45",
        "std::vector overflow",
        "stop words must be distinct",
    ],
    ids=["version-number", "ratio", "clock-time", "scope-operator", "plain-words"],
)
async def test_text_that_is_no_address_survives_the_scrub(
    build, connect, engines, router_two_prefills, message
):
    client = await connect(build(router_two_prefills))
    engines.queue("p0", (400, {"error": {"message": message}}))

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 400
    assert response.json()["error"]["message"] == message


@pytest.mark.parametrize(
    ("engine_status", "reply", "status"),
    [
        (
            422,
            {"detail": [{"loc": ["body", "temperature"], "msg": "Input should be a number",
                         "input": "explain kv_transfer_params"}]},
            422,
        ),
        (
            400,
            {"error": {"message": "temperature: input_value='explain kv_transfer_params' "
                                  "is not a number", "param": "temperature"}},
            400,
        ),
        (
            422,
            {"detail": [{"loc": ["body", "kv_transfer_params"], "msg": "Extra inputs are not "
                         "permitted", "input": {}}]},
            502,
        ),
        (400, {"error": {"message": "bad value", "param": "kv_transfer_params"}}, 502),
    ],
    ids=["echoed-input", "echoed-input-value", "router-field-loc", "router-field-param"],
)  # fmt: skip
async def test_a_router_field_is_detected_from_the_error_location(
    build, connect, engines, make_config, engine_status, reply, status
):
    client = await connect(build(make_config(serving=_serving(max_attempts=1))))
    engines.queue("p0", (engine_status, reply))

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == status


async def test_a_long_tokenize_rejection_gives_only_the_engine_message(
    build, connect, make_config, engines
):
    client = await connect(build(make_config(tokenize=True)))
    message = "tools is not a list. " + "x" * 300
    engines.queue("p0", (400, {"error": {"message": message}}))
    engines.queue("d0", (400, {"error": {"message": message}}))

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 400
    assert response.json()["error"]["message"] == message


ABORT_REASON = {"type": "abort", "message": "zebra"}
ABORT = {"choices": [{"index": 0, "text": "", "finish_reason": ABORT_REASON}]}
ENGINE_ERRORS = {
    "text-400": (400, "zebra"),
    "json-400": (400, {"error": {"message": "zebra"}}),
    "text-500": (500, "zebra"),
    "json-500": (500, {"error": {"message": "zebra"}}),
}
STREAM_ERRORS = {
    "error-event": (200, sse({"error": {"message": "zebra"}})),
    "error-after-output": (200, sse(chunk("a", 1), {"error": {"message": "zebra"}})),
    "abort": (200, sse(ABORT)),
}


@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streamed"])
@pytest.mark.parametrize(
    ("host", "phase", "reply"),
    [
        *(pytest.param("p0", "prefill", r, id=f"prefill-{i}") for i, r in ENGINE_ERRORS.items()),
        *(
            pytest.param("d0", "decode", r, id=f"decode-{i}")
            for i, r in (ENGINE_ERRORS | STREAM_ERRORS).items()
        ),
    ],
)
async def test_the_journal_and_the_log_omit_the_message_of_an_engine(
    build, connect, make_config, engines, journal, caplog, tmp_path, host, phase, reply, stream
):
    caplog.set_level("DEBUG")
    client = await connect(build(make_config(serving=_serving(max_attempts=1))))
    engines.queue(host, reply)

    await client.post("/v1/completions", json={"prompt": "zebra", "stream": stream})

    [failure] = journal()[0]["attempt_failures"]
    assert "zebra" not in (tmp_path / "journal.jsonl").read_text() + caplog.text
    assert (failure["phase"], failure[f"{phase}_iid"]) == (phase, host)
    assert failure["reason"]
    assert failure["status"] in ((reply[0],) if reply[0] != 200 else (500, 502))


@pytest.mark.parametrize("reply", ENGINE_ERRORS.values(), ids=ENGINE_ERRORS)
async def test_the_journal_omits_the_message_of_a_tokenize_error(
    build, connect, make_config, engines, journal, caplog, reply
):
    caplog.set_level("DEBUG")
    client = await connect(build(make_config([("p0", Role.PREFILL)], tokenize=True)))
    engines.queue("p0/tokenize", reply)

    await client.post("/v1/completions", json={"prompt": "zebra"})

    [row] = journal()
    assert "zebra" not in json.dumps(row) + caplog.text
    assert f"tokenize leg against http://p0:8000 failed ({reply[0]})" in row["error"]


async def test_the_journal_omits_the_message_of_an_engine_after_a_retry(
    build, connect, engines, journal, router_two_prefills
):
    client = await connect(build(router_two_prefills))
    engines.queue("p0", (500, "zebra"))

    response = await client.post("/v1/completions", json={"prompt": "zebra"})

    [row] = journal()
    assert (response.status_code, row["attempts"]) == (200, 2)
    assert "zebra" not in json.dumps(row)
    assert [f["status"] for f in row["attempt_failures"]] == [500]


async def test_a_body_at_the_nesting_limit_reaches_the_engine(client, engines):
    body = b'{"prompt": "hi", "metadata": ' + b'{"a": ' * 499 + b"1" + b"}" * 500

    response = await client.post("/v1/completions", content=body)

    assert response.status_code == 200
    assert "metadata" in engines.legs("d0")[0]


async def test_an_escaped_emoji_reaches_the_engine(client, engines):
    response = await client.post("/v1/completions", content=b'{"prompt": "\\ud83d\\ude00"}')

    assert response.status_code == 200
    assert engines.legs("d0")[0]["prompt"] == "\U0001f600"


@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streamed"])
async def test_an_empty_chat_completion_on_sglang_answers_200(
    build, connect, make_config, engines, journal, stream
):
    client = await connect(build(make_config(backend="sglang")))
    role = {"choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}}]}
    finish = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
    engines.queue("d0", (200, sse(role, finish)))

    response = await client.post("/v1/chat/completions", json={**CHAT, "stream": stream})

    assert response.status_code == 200
    assert journal()[0]["terminal"] == "completed"


@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streamed"])
async def test_a_request_cancelled_during_an_open_prefill_is_recorded_as_cancelled(
    build, connect, make_config, engines, journal, monkeypatch, stream
):
    waiting = asyncio.Event()
    settle = HandoffLegs.settle

    async def settled(legs, *, cancel):
        if not cancel:
            asyncio.get_running_loop().call_soon(waiting.set)
        return await settle(legs, cancel=cancel)

    monkeypatch.setattr(HandoffLegs, "settle", settled)
    client = await connect(build(make_config(backend="sglang")))
    engines.queue("p0", "hang")
    request = asyncio.create_task(
        client.post("/v1/chat/completions", json={**CHAT, "stream": stream})
    )
    await waiting.wait()

    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request

    assert journal()[0]["terminal"] == "cancelled"


@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streamed"])
async def test_a_request_held_before_its_retry_answers_503(
    build, connect, make_config, engines, journal, monkeypatch, stream
):
    app = build(make_config(serving=_serving(max_attempts=2)))
    client = await connect(app)
    retry = RequestLifecycle.retry

    async def held(state, exc):
        allowed = await retry(state, exc)
        hold(app.state.router, "wave")
        return allowed

    monkeypatch.setattr(RequestLifecycle, "retry", held)
    engines.queue("d0", (500, "boom"))

    response = await client.post("/v1/completions", json={**PROMPT, "stream": stream})

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "not_ready"
    assert journal()[0]["terminal"] == "rejected"


@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streamed"])
@pytest.mark.parametrize("host", ["p0", "d0"], ids=["prefill", "decode"])
async def test_an_engine_rejection_with_an_unpaired_surrogate_keeps_its_status(
    build, connect, make_config, engines, host, stream
):
    client = await connect(build(make_config()))
    engines.queue(host, (400, {"error": {"message": "bad \ud800 text"}}))

    response = await client.post("/v1/completions", json={**PROMPT, "stream": stream})

    assert response.status_code == 400
    assert response.json()["error"]["message"] == "bad ? text"


@pytest.mark.parametrize(
    "choice",
    [
        {"text": "\ud800"},
        {"text": "a", "logprobs": {"token_logprobs": [float("-inf")]}},
    ],
    ids=["surrogate", "infinite-logprob"],
)
async def test_a_buffered_response_that_json_cannot_hold_answers_502(
    build, connect, make_config, engines, journal, choice
):
    client = await connect(build(make_config()))
    frame = {"choices": [{"index": 0, "token_ids": [1], "finish_reason": "stop", **choice}]}
    engines.queue("d0", (200, sse(frame)))

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 502
    [row] = journal()
    assert (row["terminal"], row["status"]) == ("failed", 502)


@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streamed"])
async def test_a_hold_before_the_decode_dispatch_ends_an_open_prefill(
    build, connect, make_config, engines, journal, monkeypatch, stream
):
    app = build(make_config(backend="sglang"))
    client = await connect(app)
    legs = []
    prepare = execution.prepare_attempt

    async def held(*args):
        prepared = await prepare(*args)
        legs.append(prepared.handoff)
        hold(app.state.router, "wave")
        return prepared

    monkeypatch.setattr(execution, "prepare_attempt", held)
    engines.queue("p0", "hang")

    response = await client.post("/v1/chat/completions", json={**CHAT, "stream": stream})

    assert response.status_code == 503
    assert legs[0].task.done()
    assert journal()[0]["terminal"] == "rejected"


@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streamed"])
async def test_a_request_that_both_sglang_engines_reject_answers_400(
    build, connect, make_config, engines, monkeypatch, stream
):
    settle = HandoffLegs.settle

    async def settled(legs, *, cancel):
        await asyncio.wait({legs.task})
        return await settle(legs, cancel=cancel)

    monkeypatch.setattr(HandoffLegs, "settle", settled)
    client = await connect(build(make_config(backend="sglang")))
    for host in ("p0", "d0"):
        engines.queue(host, (400, {"message": "temperature must be non-negative"}))

    response = await client.post("/v1/completions", json={**PROMPT, "stream": stream})

    assert response.status_code == 400
    assert response.json()["error"]["message"] == "temperature must be non-negative"


def media_chat(part: object, *, stream: bool = False) -> dict[str, object]:
    """Chat request with one content part after a text part."""
    content = [{"type": "text", "text": "hi"}, part]
    return {**CHAT, "messages": [{"role": "user", "content": content}], "stream": stream}


WEB = "https://media.example/a"


@pytest.fixture
def all_media(monkeypatch):
    """Dialect of vLLM that takes images, video and audio, for the checks of each media URL."""
    monkeypatch.setattr(VllmDialect, "media_types", ("image", "video", "audio"))


@pytest.mark.usefixtures("all_media")
@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streamed"])
@pytest.mark.parametrize(
    "part",
    [
        pytest.param({"type": "image_url", "image_url": {"url": WEB}}, id="image"),
        pytest.param({"type": "video_url", "video_url": {"url": WEB}}, id="video"),
        pytest.param({"type": "audio_url", "audio_url": {"url": WEB}}, id="audio"),
        pytest.param({"type": "input_image", "image_url": WEB}, id="string"),
        pytest.param({"image_url": WEB}, id="no-type"),
        pytest.param({"type": "text", "text": "a", "video_url": WEB}, id="other-type"),
        pytest.param({"type": "image_url", "image_url": {"url": "file:///a.png"}}, id="file"),
        pytest.param({"image_url": {"url": {"url": WEB}}}, id="nested"),
    ],
)
async def test_media_url_rejected_by_default(build, make_config, connect, engines, part, stream):
    app = build(make_config(tokenize=True))

    client = await connect(app)
    response = await client.post("/v1/chat/completions", json=media_chat(part, stream=stream))

    assert response.status_code == 400
    assert response.json()["error"]["param"] == "messages"
    assert engines.requests == []


async def test_data_url_reaches_engines(client, engines):
    body = media_chat({"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}})

    response = await client.post("/v1/chat/completions", json=body)

    assert response.status_code == 200
    assert [engines.legs(host)[0]["messages"] for host in ("p0", "d0")] == [body["messages"]] * 2


@pytest.mark.parametrize(
    ("url", "status"),
    [
        (WEB, 200),
        ("HTTP://Media.Example:8080?a=1", 200),
        ("https://other.example/a", 400),
        ("https://sub.media.example/a", 400),
        ("https://media.example@other.example/a", 400),
        ("https://other.example\\@media.example/a", 400),
        ("https://media.example\\@other.example/a", 400),
        ("ftp://media.example/a", 400),
        ("file://media.example/a", 400),
        (f" {WEB}", 400),
    ],
)
async def test_media_domains(build, make_config, connect, engines, url, status):
    app = build(make_config(serving=ServingPolicy(media_domains=["media.example"])))

    client = await connect(app)
    body = media_chat({"image_url": {"url": url}})
    response = await client.post("/v1/chat/completions", json=body)

    assert response.status_code == status
    assert bool(engines.requests) is (status == 200)


def b64(data: bytes) -> str:
    """Base64 text of data."""
    return base64.b64encode(data).decode()


WAV = b"RIFF\x24\x00\x00\x00WAVEfmt "
ID3 = b"ID3\x04\x00\x00\x00\x00\x00\x02\x00\x00"
AUDIO = [
    pytest.param(WAV, id="wav"),
    pytest.param(b"fLaC\x00\x00\x00\x22", id="flac"),
    pytest.param(b"OggS\x00\x02", id="ogg"),
    pytest.param(b"\xff\xfb\x90\x00", id="mp3"),
    pytest.param(ID3 + b"\xff\xfb\x90\x00", id="mp3-id3"),
    pytest.param(
        b"ID3\x04\x00\x10\x00\x00\x00\x02\x00\x00" + bytes(10) + b"\xff\xfb\x90\x00",
        id="id3-footer",
    ),
    pytest.param(ID3 + b"fLaC\x00\x00\x00\x22", id="flac-id3"),
    pytest.param(b"RF64\xff\xff\xff\xffWAVEds64", id="rf64"),
]
NOT_AUDIO = [
    pytest.param(b"plain text, not audio", id="text"),
    pytest.param(ID3 + b"text", id="id3-without-frames"),
    pytest.param(b"RIFF\x24\x00\x00\x00AVI LIST", id="riff-video"),
    pytest.param(b"\xff\xe0" + b"plain text", id="reserved-mpeg"),
    pytest.param(
        b"ID3\x04\x00\x00\x00\x00\x7f\x7f" + b"\xff\xfb\x90\x00", id="id3-larger-than-data"
    ),
]


@pytest.mark.usefixtures("all_media")
@pytest.mark.parametrize("data", AUDIO)
async def test_inline_audio_reaches_engines(client, engines, data):
    for part in (
        {"type": "audio_url", "audio_url": {"url": f"data:audio/x;base64,{b64(data)}"}},
        {"type": "input_audio", "input_audio": {"data": b64(data), "format": "wav"}},
    ):
        response = await client.post("/v1/chat/completions", json=media_chat(part))

        assert response.status_code == 200


@pytest.mark.usefixtures("all_media")
@pytest.mark.parametrize("data", NOT_AUDIO)
@pytest.mark.parametrize("field", ["audio_url", "input_audio"])
async def test_other_inline_audio_rejected(client, engines, data, field):
    if field == "audio_url":
        part = {"type": "audio_url", "audio_url": {"url": f"data:audio/wav;base64,{b64(data)}"}}
    else:
        part = {"type": "input_audio", "input_audio": {"data": b64(data), "format": "wav"}}

    response = await client.post("/v1/chat/completions", json=media_chat(part))

    assert response.status_code == 400
    message = response.json()["error"]["message"]
    assert message == f"{field} in messages must be WAV, FLAC, Ogg or MP3 audio in base64"
    assert engines.requests == []


@pytest.mark.usefixtures("all_media")
@pytest.mark.parametrize(
    "part",
    [
        pytest.param({"audio_url": {"url": f"data:audio/wav,{WAV.decode()}"}}, id="not-base64"),
        pytest.param({"audio_url": {"url": "data:audio/wav;base64,UklGR@@@"}}, id="bad-base64"),
        pytest.param({"input_audio": {"data": "UklGR@@@", "format": "wav"}}, id="bad-input-audio"),
        pytest.param({"input_audio": b64(b"plain text")}, id="input-audio-string"),
        pytest.param({"input_audio": {"data": b64(WAV), "format": "wav;base64,AA#"}}, id="format"),
    ],
)
async def test_malformed_inline_audio_rejected(client, engines, part):
    response = await client.post("/v1/chat/completions", json=media_chat(part))

    assert response.status_code == 400
    assert engines.requests == []


@pytest.mark.usefixtures("all_media")
@pytest.mark.parametrize("domains", [[], ["media.example"]], ids=["default", "listed"])
async def test_inline_video_rejected(build, make_config, connect, engines, domains):
    app = build(make_config(serving=ServingPolicy(media_domains=domains)))
    client = await connect(app)
    part = {
        "type": "video_url",
        "video_url": {"url": f"data:video/mp4;base64,{b64(b'....ftypisom')}"},
    }

    response = await client.post("/v1/chat/completions", json=media_chat(part))

    assert response.status_code == 400
    message = response.json()["error"]["message"]
    assert message == "video_url in messages must be a web URL from a host in serving.media_domains"
    assert engines.requests == []


@pytest.mark.usefixtures("all_media")
async def test_video_from_listed_host_reaches_engines(build, make_config, connect, engines):
    app = build(make_config(serving=ServingPolicy(media_domains=["media.example"])))
    client = await connect(app)

    response = await client.post(
        "/v1/chat/completions", json=media_chat({"type": "video_url", "video_url": {"url": WEB}})
    )

    assert response.status_code == 200


@pytest.mark.usefixtures("all_media")
@pytest.mark.parametrize(
    "part",
    [
        pytest.param(
            {"type": "text", "text": "a", "input_audio": {"data": b64(WAV)}}, id="other-type"
        ),
        pytest.param(
            {"audio_url": {"url": f"data:audio/wav;rate=16000;base64,{b64(WAV)}"}}, id="parameters"
        ),
        pytest.param({"audio_url": {"url": f"DATA:audio/wav;BASE64,{b64(WAV)}"}}, id="uppercase"),
    ],
)
async def test_inline_audio_variants_reach_engines(client, engines, part):
    response = await client.post("/v1/chat/completions", json=media_chat(part))

    assert response.status_code == 200


@pytest.mark.usefixtures("all_media")
@pytest.mark.parametrize(
    "part",
    [
        pytest.param({"video_url": f"DATA:video/mp4;base64,{b64(b'....ftypisom')}"}, id="string"),
        pytest.param(
            {"type": "text", "text": "a", "video_url": {"url": "data:video/mp4;base64,AAAA"}},
            id="other-type",
        ),
        pytest.param(
            {"input_audio": {"data": ""}, "audio_url": {"url": "data:,a"}}, id="audio-url"
        ),
    ],
)
async def test_inline_media_variants_rejected(client, engines, part):
    response = await client.post("/v1/chat/completions", json=media_chat(part))

    assert response.status_code == 400
    assert engines.requests == []


@pytest.mark.usefixtures("all_media")
async def test_media_io_kwargs_rejected(client, engines):
    body = media_chat({"input_audio": {"data": b64(WAV), "format": "wav"}})
    body["media_io_kwargs"] = {"audio": {"audio_backend": "pyav"}}

    response = await client.post("/v1/chat/completions", json=body)

    assert response.status_code == 400
    assert response.json()["error"]["param"] == "media_io_kwargs"
    assert engines.requests == []


async def test_first_token_sent_next_turn(build, connect, make_config, engines, monkeypatch):
    app = build(make_config())
    turns, at = 0, {}

    async def tick() -> None:
        nonlocal turns
        while True:
            turns += 1
            await anyio.lowlevel.checkpoint()

    monitor = app.state.router.monitor
    output_token = monitor.output_token

    def first_output(iid: str, rid: str) -> None:
        at.setdefault("token", turns)
        output_token(iid, rid)

    monkeypatch.setattr(monitor, "output_token", first_output)

    class FirstBody:
        """Middleware that records the loop turn of the first body write."""

        def __init__(self, app: ASGIApp) -> None:
            self.app = app

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            async def forward(message: Message) -> None:
                if message["type"] == "http.response.body" and message.get("body"):
                    at.setdefault("body", turns)
                await send(message)

            await self.app(scope, receive, forward)

    app.add_middleware(FirstBody)
    client = await connect(app)
    engines.queue("d0", (200, [sse(chunk("a", 1), chunk("b", 1))]))
    ticker = asyncio.create_task(tick())
    try:
        response = await client.post("/v1/completions", json={**PROMPT, "stream": True})
    finally:
        ticker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await ticker

    assert response.status_code == 200
    assert at["body"] - at["token"] <= 1


class _Client:
    def __init__(self) -> None:
        self.messages: asyncio.Queue[dict] = asyncio.Queue()
        self.scope = {LIFECYCLE: None}
        self.url = SimpleNamespace(path="/v1/completions")

    async def receive(self) -> dict:
        return await self.messages.get()


async def test_disconnect_cancels_serving():
    client, cancelled = _Client(), asyncio.Event()

    async def serve(*_, **__) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    client.messages.put_nowait({"type": "http.disconnect"})

    with pytest.raises(ClientDisconnect):
        await serve_connected(SimpleNamespace(serve=serve), client, {}, {})

    assert cancelled.is_set()


async def test_response_reads_disconnect_after_hand_off():
    client = _Client()

    async def serve(*_, **__) -> str:
        for _ in range(3):
            await anyio.lowlevel.checkpoint()
        return "response"

    response = await serve_connected(SimpleNamespace(serve=serve), client, {}, {})
    client.messages.put_nowait({"type": "http.disconnect"})
    for _ in range(3):
        await anyio.lowlevel.checkpoint()

    assert response == "response"
    assert client.messages.get_nowait()["type"] == "http.disconnect"


async def test_disconnect_as_serving_ends():
    client = _Client()

    async def serve(*_, **__) -> str:
        return "response"

    client.messages.put_nowait({"type": "http.disconnect"})

    with pytest.raises(ClientDisconnect):
        await serve_connected(SimpleNamespace(serve=serve), client, {}, {})


async def test_outer_cancel_with_disconnect_stays_cancelled():
    client, outer = _Client(), None

    async def receive() -> dict:
        outer.cancel()
        return {"type": "http.disconnect"}

    async def serve(*_, **__) -> None:
        await asyncio.Event().wait()

    client.receive = receive
    outer = asyncio.create_task(serve_connected(SimpleNamespace(serve=serve), client, {}, {}))

    with pytest.raises(asyncio.CancelledError):
        await outer


async def test_head_send_error_is_a_disconnect(build, connect, make_config, engines, journal):
    app = build(make_config())
    await connect(app)
    engines.queue("d0", (200, [sse(chunk("a", 1), chunk("b", 1))]))
    body = json.dumps({**PROMPT, "stream": True}).encode()
    headers = [(b"content-type", b"application/json")]
    headers += [(k.lower().encode(), v.encode()) for k, v in AUTH.items()]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/completions",
        "raw_path": b"/v1/completions",
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 1),
        "server": ("router", 80),
    }
    messages = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive() -> Message:
        return messages.pop(0) if messages else await asyncio.Event().wait()

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            raise OSError("client gone")

    await app(scope, receive, send)

    [row] = journal()
    assert row["terminal"] == "cancelled"


async def test_watcher_error_reaches_caller():
    client = _Client()

    async def receive() -> dict:
        raise RuntimeError("receive failed")

    async def serve(*_, **__) -> None:
        await asyncio.Event().wait()

    client.receive = receive

    with pytest.raises(RuntimeError, match="receive failed"):
        await serve_connected(SimpleNamespace(serve=serve), client, {}, {})


async def test_cancel_swallowed_by_serving_stays_cancelled():
    client, started = _Client(), asyncio.Event()

    async def serve(*_, **__) -> str:
        started.set()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.Event().wait()
        return "response"

    outer = asyncio.create_task(serve_connected(SimpleNamespace(serve=serve), client, {}, {}))
    await started.wait()
    outer.cancel()

    with pytest.raises(asyncio.CancelledError):
        await outer


async def test_cancel_counts_from_the_call():
    client, results = _Client(), []

    async def serve(*_, **__) -> str:
        return "response"

    async def call() -> None:
        task = asyncio.current_task()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.Event().wait()
        results.append(await serve_connected(SimpleNamespace(serve=serve), client, {}, {}))

    await asyncio.create_task(call())

    assert results == ["response"]


async def test_disconnect_counts_cancels_from_the_call():
    client = _Client()

    async def serve(*_, **__) -> None:
        await asyncio.Event().wait()

    async def call() -> None:
        asyncio.current_task().cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.Event().wait()
        client.messages.put_nowait({"type": "http.disconnect"})
        await serve_connected(SimpleNamespace(serve=serve), client, {}, {})

    with pytest.raises(ClientDisconnect):
        await asyncio.create_task(call())
