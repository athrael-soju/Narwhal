"""Tests for `narwhal dev ask`: one prompt, repeated requests and the request timings."""

from __future__ import annotations

import itertools
import json

import httpx
import pytest

from narwhal.dev import ask, lifecycle

from .conftest import stream, token

USAGE = {"choices": [], "usage": {"completion_tokens": 3}}


def answered(body: dict) -> httpx.Response:
    """Streamed reply with a request ID, reasoning output and a token count."""
    chunks = stream(token("Tok"), {"choices": [{"delta": {"reasoning_content": "x"}}]}, token("yo"))
    return httpx.Response(200, headers={"x-request-id": "r1"}, content=chunks + stream(USAGE))


def unnamed(body: dict) -> httpx.Response:
    """Streamed reply without a request ID."""
    return httpx.Response(200, content=stream(token("a")))


def test_ask_returns_the_reply_and_the_engines_that_served_it(launched, router):
    root = launched()
    rows = [
        {"rid": "r0", "prefill_iid": "n9"},
        {"rid": "r1", "prefill_iid": "n1", "decode_iid": "n2"},
    ]
    (root / "run-1" / "journal.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows) + "{")

    found = ask.run(root, prompt="Hi", transport=router(answered))

    assert (found["status"], found["reply"], found["output_tokens"]) == ("answered", "Tokyo", 3)
    assert found["engines"] == {"prefill": "n1", "decode": "n2"}
    assert found["ttft_s"] >= 0


def test_ask_sends_the_prompt_greedily_with_the_templates_request_fields(launched, router):
    transport = router(unnamed)
    root = launched(request={"top_k": 1})

    ask.run(root, prompt="Hi", max_tokens=7, transport=transport)

    body = transport.bodies[0]
    assert (body["model"], body["max_tokens"], body["temperature"], body["top_k"]) == (
        "test-model",
        7,
        0,
        1,
    )
    assert body["messages"] == [{"role": "user", "content": "Hi"}]


def test_a_template_temperature_overrides_greedy_decoding(launched, router):
    transport = router(unnamed)

    ask.run(launched(request={"temperature": 0.7}), prompt="Hi", transport=transport)

    assert transport.bodies[0]["temperature"] == 0.7


def test_ask_reports_no_engines_when_the_router_names_no_request(launched, router):
    found = ask.run(launched(), prompt="Hi", transport=router(unnamed))

    assert found["engines"] == {"prefill": None, "decode": None}
    assert found["tokens_per_second"] is None


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx.Response(503, text="overloaded"), "HTTP 503: overloaded"),
        (httpx.Response(200, content=stream({"error": {"message": "boom"}})), "boom"),
        (httpx.Response(200, content=b"data: {broken\n\n"), "JSONDecodeError"),
    ],
    ids=["http-status", "stream-error", "malformed-chunk"],
)
def test_a_failed_request_fails_ask_with_the_routers_error(launched, router, response, error):
    with pytest.raises(lifecycle.LifecycleOperationError, match=error):
        ask.run(launched(), prompt="Hi", transport=router(lambda body: response))


def test_repeat_cycles_through_the_built_in_prompts(launched, router):
    transport = router(answered)

    found = ask.run(launched(), repeat=len(ask.PROMPTS) + 1, concurrency=3, transport=transport)

    prompts = [body["messages"][0]["content"] for body in transport.bodies]
    assert sorted(prompts) == sorted([*ask.PROMPTS, ask.PROMPTS[0]])
    assert (found["status"], found["requests"], found["failed"]) == ("completed", 13, 0)
    assert "temperature" not in transport.bodies[0]
    assert found["output_tokens_per_second"] > 0


def test_repeat_counts_failed_requests_and_names_their_errors(launched, router):
    count = itertools.count()
    reply = lambda body: answered(body) if next(count) % 2 else httpx.Response(500, text="down")

    found = ask.run(launched(), prompt="Hi", repeat=4, transport=router(reply))

    assert (found["requests"], found["failed"]) == (4, 2)
    assert found["errors"] == ["HTTP 500: down"]


def test_repeat_counts_replies_without_a_token_count(launched, router):
    found = ask.run(launched(), repeat=2, transport=router(unnamed))

    assert (found["replies_without_token_count"], found["output_tokens_per_second"]) == (2, None)


@pytest.mark.parametrize(
    ("phase", "named"), [(None, "stopped"), ("failed", "failed")], ids=["no-lifecycle", "failed"]
)
def test_ask_refuses_a_fleet_that_is_not_launched(launched, phase, named):
    with pytest.raises(ValueError, match=f"this one is {named}"):
        ask.run(launched(phase=phase), prompt="Hi")


@pytest.mark.parametrize(
    ("arguments", "named"),
    [
        ({}, "give a prompt"),
        ({"repeat": 0}, "--repeat"),
        ({"prompt": "a", "concurrency": 0}, "--concurrency"),
        ({"prompt": "a", "max_tokens": 0}, "--max-tokens"),
    ],
    ids=["nothing-to-send", "repeat", "concurrency", "max-tokens"],
)
def test_ask_refuses_arguments_out_of_range(tmp_path, arguments, named):
    with pytest.raises(ValueError, match=named):
        ask.run(tmp_path, **arguments)


@pytest.mark.anyio
async def test_ask_measures_the_first_token_and_the_interval_after_it(router):
    clock = iter([10.0, 10.5, 11.5, 12.0]).__next__
    content = stream(token("a"), token("b"), {"choices": [], "usage": {"completion_tokens": 3}})
    transport = router(lambda body: httpx.Response(200, content=content))

    async with httpx.AsyncClient(transport=transport) as client:
        found = await ask.ask(client, "http://router", {}, clock=clock)

    assert (found.ttft_s, found.tpot_s, found.seconds) == (0.5, 0.5, 2.0)


@pytest.mark.parametrize(
    ("values", "fraction", "expected"),
    [([], 0.5, None), ([3.0, 1.0, 2.0], 0.5, 2.0), ([1.0, 2.0], 0.95, 2.0), ([4.0], 0.01, 4.0)],
    ids=["empty", "median", "high", "single"],
)
def test_percentile_takes_the_nearest_rank(values, fraction, expected):
    assert ask.percentile(values, fraction) == expected


def test_ask_reads_the_engines_from_a_rotated_journal(launched, router):
    root = launched()
    (root / "run-1" / "journal.jsonl.1").write_text(
        json.dumps({"rid": "r1", "prefill_iid": "n1", "decode_iid": "n2"}) + "\n"
    )
    (root / "run-1" / "journal.jsonl").write_text(json.dumps({"rid": "r2"}) + "\n")

    found = ask.run(root, prompt="Hi", transport=router(answered))

    assert found["engines"] == {"prefill": "n1", "decode": "n2"}
