"""Tests for the assembly of a streamed answer into one response."""

from __future__ import annotations

from typing import Any

import pytest

from narwhal.engines.stream import SseEvent
from narwhal.serving.completion import output_cap, reassemble

CHAT = "/v1/chat/completions"
TEXT = "/v1/completions"


def chat(*deltas: dict[str, Any], **choice: Any) -> list[SseEvent]:
    """Chat stream events with one delta each."""
    return [SseEvent("data:", {"choices": [{"index": 0, "delta": d, **choice}]}) for d in deltas]


def tool(index: int, **fields: Any) -> dict[str, Any]:
    """Delta that carries one tool call fragment."""
    return {"tool_calls": [{"index": index, **fields}]}


def test_chat_deltas_concatenate_per_field():
    events = chat(
        {"role": "assistant", "reasoning_content": "think "},
        {"reasoning_content": "hard", "content": "Hel"},
        {"content": "lo"},
    )

    message = reassemble(events, endpoint=CHAT)["choices"][0]["message"]

    assert message == {"role": "assistant", "content": "Hello", "reasoning_content": "think hard"}


def test_tool_calls_merge_by_index_in_index_order():
    events = chat(
        tool(1, id="b", type="function", function={"name": "two", "arguments": "{}"}),
        tool(0, id="a", function={"name": "one", "arguments": '{"x":'}),
        tool(0, function={"arguments": "1}"}),
    )

    calls = reassemble(events, endpoint=CHAT)["choices"][0]["message"]["tool_calls"]

    assert [(c["id"], c["function"]["name"], c["function"]["arguments"]) for c in calls] == [
        ("a", "one", '{"x":1}'),
        ("b", "two", "{}"),
    ]


def test_a_legacy_function_call_concatenates_its_fragments():
    events = chat({"function_call": {"name": "f"}}, {"function_call": {"arguments": "{}"}})

    message = reassemble(events, endpoint=CHAT)["choices"][0]["message"]

    assert message["function_call"] == {"name": "f", "arguments": "{}"}


def test_text_metadata_logprobs_and_token_ids_merge_across_events():
    events = [
        SseEvent(
            "data:",
            {
                "id": "c1",
                "model": "m",
                "choices": [
                    {
                        "index": 0,
                        "text": "a",
                        "token_ids": [1],
                        "logprobs": {"tokens": ["a"], "token_logprobs": None},
                    }
                ],
            },
        ),
        SseEvent(
            "data:",
            {
                "choices": [
                    {
                        "index": 0,
                        "text": "b",
                        "token_ids": [2],
                        "finish_reason": "length",
                        "logprobs": {"tokens": ["b"]},
                    }
                ]
            },
        ),
        SseEvent("data:", {"choices": [], "usage": {"completion_tokens": 2}}),
        SseEvent(": keep-alive"),
    ]

    out = reassemble(events, endpoint=TEXT)

    assert (out["object"], out["id"], out["usage"]) == (
        "text_completion",
        "c1",
        {"completion_tokens": 2},
    )
    assert out["choices"] == [
        {
            "index": 0,
            "finish_reason": "length",
            "text": "ab",
            "token_ids": [1, 2],
            "logprobs": {"tokens": ["a", "b"], "token_logprobs": None},
        }
    ]


def test_a_reply_with_only_tool_calls_has_null_content():
    events = chat(tool(0, id="a", function={"name": "f", "arguments": ""}))

    assert reassemble(events, endpoint=CHAT)["choices"][0]["message"]["content"] is None


@pytest.mark.parametrize(
    ("events", "match"),
    [
        ([SseEvent("data: [", malformed=True)], "object"),
        ([SseEvent("data:", {"choices": [{}, {}]})], "one output sequence"),
        ([SseEvent("data:", {"choices": [{"index": True}]})], "index zero"),
        (chat({"role": "user"}), "assistant role"),
        (chat({"content": 1}), "content must be a string"),
        (chat({"audio": "x"}), "chat delta"),
        (chat({"function_call": "f"}), "function_call must be an object"),
        (chat({"function_call": {"arguments": "{}"}}), "lacks a name"),
        (chat({"tool_calls": {}}), "tool_calls must be an array"),
        (chat({"tool_calls": ["x"]}), "tool call must be an object"),
        (chat(tool(-1, id="a")), "nonnegative index"),
        (chat(tool(0, id="a", type="retrieval")), "type function"),
        (chat(tool(0, id="a", function="f")), "tool function must be an object"),
        (chat(tool(0, function={"name": "f"})), "lacks an ID"),
        (chat("text"), "delta must be an object"),
        (chat({}, logprobs=[]), "logprobs must be an object"),
        (chat({}, logprobs={"content": 1}), "must be arrays"),
        (chat({}, logprobs={"tokens": []}), "logprobs"),
    ],
    ids=[
        "malformed",
        "two-choices",
        "boolean-index",
        "user-role",
        "content-type",
        "unknown-delta-field",
        "function-call-type",
        "function-call-name",
        "tool-calls-type",
        "tool-call-type",
        "negative-index",
        "tool-type",
        "tool-function-type",
        "tool-without-id",
        "delta-type",
        "logprobs-type",
        "logprobs-field-type",
        "text-logprobs-in-chat",
    ],
)
def test_reassemble_rejects_output_it_cannot_represent(events, match):
    with pytest.raises(ValueError, match=match):
        reassemble(events, endpoint=CHAT)


@pytest.mark.parametrize(
    ("body", "cap"),
    [
        ({"max_completion_tokens": 3, "max_tokens": 9}, 3),
        ({"max_completion_tokens": 0, "max_tokens": 9}, 9),
        ({"max_tokens": True}, 0),
        ({}, 0),
    ],
    ids=["completion-tokens-first", "zero-falls-back", "boolean", "unset"],
)
def test_output_cap_reads_the_first_positive_integer_limit(body, cap):
    assert output_cap(body) == cap
