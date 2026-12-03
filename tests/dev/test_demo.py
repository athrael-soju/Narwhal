"""Test the `narwhal dev demo` load against a launched fleet."""

from __future__ import annotations

import io

import httpx
import pytest

from narwhal.dev import demo

from .conftest import Terminal, clock, metrics, stream, token

SPLIT = {"pools": {"prefill": ["n1"], "decode": ["n2", "n3"]}, "control": {"flips": {"n2": 4}}}


def fetch(url):
    """Answer with a 1P:2D split after four role switches."""
    return SPLIT, metrics()


def served(body: dict) -> httpx.Response:
    """Answer with one token."""
    return httpx.Response(200, content=stream(token("a")))


def test_demo_sends_long_replies_then_long_prompts_and_reports_the_split(launched, router):
    transport = router(served)

    found = demo.run(
        launched(), seconds=1.0, concurrency=1, fetch=fetch, transport=transport,
        out=io.StringIO(), clock=clock(0.6), sleep=lambda s: None,
    )  # fmt: skip

    assert found["status"] == "completed"
    assert found["phases"] == [
        {"name": "long replies", "requests": 1, "failed": 0},
        {"name": "long prompts", "requests": 1, "failed": 0},
    ]
    assert (found["role_switches"], found["split"]) == (4, {"prefill": 1, "decode": 2})
    assert [body["max_tokens"] for body in transport.bodies] == [
        demo.REPLY_TOKENS,
        demo.PROMPT_TOKENS,
    ]
    assert transport.bodies[1]["messages"][0]["content"] == demo.LONG_PROMPT


def test_demo_counts_the_requests_each_phase_failed(launched, router):
    reply = lambda body: (
        served(body) if body["max_tokens"] == demo.REPLY_TOKENS else httpx.Response(429)
    )

    found = demo.run(
        launched(), seconds=1.0, concurrency=1, fetch=fetch, transport=router(reply),
        out=io.StringIO(), clock=clock(0.6), sleep=lambda s: None,
    )  # fmt: skip

    assert [phase["failed"] for phase in found["phases"]] == [0, 1]
    assert (found["requests"], found["failed"]) == (2, 1)


def test_demo_draws_the_live_view_until_the_load_settles(launched, router):
    out = Terminal()

    found = demo.run(
        launched(), seconds=1.0, concurrency=1, fetch=fetch, transport=router(served),
        out=out, clock=clock(2.0), sleep=lambda s: None,
    )  # fmt: skip

    assert found["status"] == "completed"
    assert "narwhal dev demo" in out.getvalue()


def test_demo_raises_the_error_that_stopped_the_load(launched):
    def broken(request):
        raise RuntimeError("transport broke")

    with pytest.raises(RuntimeError, match="transport broke"):
        demo.run(
            launched(), seconds=1.0, concurrency=1, fetch=fetch,
            transport=httpx.MockTransport(broken), out=io.StringIO(), clock=clock(0.6),
        )  # fmt: skip


def test_demo_refuses_a_fleet_that_is_not_launched(launched):
    with pytest.raises(ValueError, match="this one is stopped"):
        demo.run(launched(phase=None))


@pytest.mark.parametrize(
    "arguments", [{"seconds": 0}, {"concurrency": 0}], ids=["seconds", "concurrency"]
)
def test_demo_refuses_a_load_that_is_not_positive(tmp_path, arguments):
    with pytest.raises(ValueError, match="must be positive"):
        demo.run(tmp_path, **arguments)


def test_load_note_names_the_phase_and_the_seconds_left():
    load = demo.Load("http://r", "m", {}, seconds=30, concurrency=4, clock=clock(10))
    load.current = load.phases[1]
    load.current.started = 0

    assert load.note() == "phase 2 of 2: long prompts, 20 s left, 4 in flight"
