"""Tests for the parsing of engine SSE streams."""

from __future__ import annotations

import pytest

from narwhal.backends.llamacpp.dialect import LlamacppDialect
from narwhal.backends.sglang.dialect import SglangDialect
from narwhal.backends.trtllm.dialect import TrtllmDialect
from narwhal.backends.vllm.dialect import VllmDialect
from narwhal.engines.stream import (
    SseEvent,
    event_choices,
    event_object,
    parse_event,
    rewrite_sse,
    sse_batches,
    sse_error,
    sse_events,
    sse_token_bearing,
    sse_token_count,
    token_ids,
)


async def chunks(*parts: bytes):
    """Byte stream of the parts."""
    for part in parts:
        yield part


@pytest.mark.parametrize(
    ("line", "event"),
    [
        ("data: [DONE]", SseEvent("data: [DONE]", done=True)),
        ('data: {"a": 1}', SseEvent('data: {"a": 1}', {"a": 1})),
        ("data:", SseEvent("data:")),
        (": keep-alive", SseEvent(": keep-alive")),
        ("data: {bad", SseEvent("data: {bad", malformed=True)),
        ("data: [1]", SseEvent("data: [1]", malformed=True)),
    ],
    ids=["done", "object", "empty", "comment", "invalid-json", "not-object"],
)
def test_parse_event_classifies_one_line(line, event):
    assert parse_event(line) == event


@pytest.mark.anyio
async def test_sse_batches_split_lines_across_chunks_and_line_endings():
    stream = chunks(b'data: {"a"', b": 1}\r", b'\ndata: {"b": 2}\rdata: \xc3', b"\xa9")

    batches = [[event.line for event in batch] async for batch in sse_batches(stream)]

    assert batches == [['data: {"a": 1}'], ['data: {"b": 2}'], ["data: é"]]


@pytest.mark.anyio
async def test_sse_events_flatten_the_batches():
    found = [
        event.data async for event in sse_events(chunks(b'data: {"a": 1}\n\ndata: {"b": 2}\n'))
    ]

    assert found == [{"a": 1}, {"b": 2}]


def test_event_object_reads_a_data_line_and_rejects_a_non_object():
    assert event_object('data: {"a": 1}') == {"a": 1}
    assert event_object("data: [DONE]") is None
    assert event_object("event: x") is None
    with pytest.raises(ValueError, match="object"):
        event_object("data: 3")


@pytest.mark.parametrize(
    "obj",
    [{"choices": {}}, {"choices": [1]}, {"choices": [{"delta": "x"}]}],
    ids=["not-list", "not-object", "delta"],
)
def test_event_choices_rejects_a_malformed_choice_list(obj):
    with pytest.raises(ValueError, match="SSE"):
        event_choices(obj)


@pytest.mark.parametrize(
    ("choices", "ids"),
    [
        ([{"text": "a", "token_ids": [1, 2]}, {"text": "b", "token_ids": [3]}], (1, 2, 3)),
        ([{"finish_reason": "stop"}], ()),
        ([{"text": "a"}], None),
        ([{"delta": {"content": "a"}, "token_ids": []}], ()),
        ([{"text": "a", "token_ids": [True]}], None),
        ([{"text": "a", "token_ids": [-1]}], None),
    ],
    ids=["two-choices", "no-output", "missing-ids", "held-back-text", "bool-id", "negative-id"],
)
def test_token_ids_collects_the_ids_of_every_choice_with_output(choices, ids):
    assert token_ids(choices) == ids


@pytest.mark.parametrize(
    ("data", "dialect", "bearing"),
    [
        ({"choices": [{"text": "a", "token_ids": [1]}]}, VllmDialect(), True),
        ({"choices": [{"text": "", "token_ids": []}]}, VllmDialect(), False),
        ({"choices": [{"text": "a"}]}, VllmDialect(), True),
        ({"usage": {}}, VllmDialect(), False),
        ({"choices": [{"delta": {"content": "a"}}]}, TrtllmDialect(), True),
        ({"choices": [{"delta": {}, "finish_reason": "stop"}]}, TrtllmDialect(), True),
        ({"choices": [{"delta": {"role": "assistant"}}]}, TrtllmDialect(), False),
        ({"choices": [{"delta": {"content": None}}]}, TrtllmDialect(), True),
        ({"choices": [{"text": "", "finish_reason": None}]}, TrtllmDialect(), True),
        ({"choices": [], "usage": {"completion_tokens": 3}}, TrtllmDialect(), False),
        ({"choices": [{"text": "", "finish_reason": None}]}, LlamacppDialect(), False),
    ],
    ids=[
        "ids",
        "empty-ids",
        "unreadable-ids",
        "usage",
        "text",
        "finish",
        "role-frame",
        "held-back",
        "text-free-token",
        "usage-frame",
        "llamacpp-empty-text",
    ],
)
def test_sse_token_bearing_detects_a_frame_with_output(data, dialect, bearing):
    assert sse_token_bearing(SseEvent("", data), dialect) is bearing


@pytest.mark.parametrize(
    ("reason", "bearing"),
    [("stop", True), ("length", True), ("abort", False), ({"type": "abort"}, False), (None, False)],
    ids=["stop", "length", "abort", "abort-object", "open"],
)
def test_an_sglang_chat_frame_that_ends_the_answer_counts_as_output(reason, bearing):
    event = SseEvent("", {"choices": [{"delta": {}, "finish_reason": reason}]})

    assert sse_token_bearing(event, SglangDialect(), "/v1/chat/completions") is bearing


def test_aborted_sglang_chunk_with_logprobs_is_not_output():
    choice = {"delta": {}, "logprobs": {"content": [{}]}, "finish_reason": "abort"}

    assert not sse_token_bearing(
        SseEvent("", {"choices": [choice]}), SglangDialect(), "/v1/chat/completions"
    )


def test_empty_sglang_chunk_with_logprobs_counts_as_output():
    event = SseEvent("", {"choices": [{"delta": {"content": None}, "logprobs": {"content": [{}]}}]})

    assert sse_token_bearing(event, SglangDialect(), "/v1/chat/completions")


def test_sse_token_count_counts_the_choices_with_text():
    data = {"choices": [{"text": "a"}, {"delta": {"reasoning_content": "b"}}, {"delta": {}}]}

    assert sse_token_count(SseEvent("", data)) == 2


def test_rewrite_sse_strips_fields_from_the_frame_and_its_choices():
    event = SseEvent("", {"token_ids": [1], "choices": [{"text": "a", "token_ids": [1]}]})

    assert rewrite_sse(event, strip=("token_ids",)) == 'data: {"choices":[{"text":"a"}]}'
    assert rewrite_sse(SseEvent("data: [DONE]", done=True), strip=("x",)) == "data: [DONE]"


@pytest.mark.parametrize(
    ("error", "result"),
    [
        ({"code": 429, "message": " busy "}, (429, "busy")),
        ({"code": 200, "message": "odd"}, (500, "odd")),
        ({"code": True, "type": "x"}, (500, '{"code":true,"type":"x"}')),
        ({}, (500, "engine returned an SSE error")),
        (" overloaded ", (500, "overloaded")),
        (7, (500, "7")),
    ],
    ids=["code", "code-out-of-range", "no-message", "empty", "string", "number"],
)
def test_sse_error_reads_the_status_and_detail(error, result):
    assert sse_error(SseEvent("", {"error": error})) == result


def test_sse_error_is_none_for_a_frame_without_an_error():
    assert sse_error(SseEvent("", {"error": None})) is None
    assert sse_error(SseEvent("data: [DONE]", done=True)) is None
