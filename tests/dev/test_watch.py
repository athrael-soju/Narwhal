"""Tests for the figures and frames of `narwhal dev watch`."""

from __future__ import annotations

import io
import math

import httpx
import pytest
from rich.console import Console

from narwhal.dev import watch

from .conftest import Terminal, clock, metrics

DECISION = {
    "result": "held",
    "prefill": 2,
    "decode": 2,
    "current_prefill": 1,
    "current_decode": 3,
    "reason": "cooldown",
}


def readings(*answers):
    """Fetch that returns each answer in turn and raises an answer that is an exception."""
    queue = iter(answers)

    def fetch(url):
        answer = next(queue)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return fetch


@pytest.mark.parametrize(
    ("counts", "fraction", "expected"),
    [
        ({}, 0.5, None),
        ({0.1: 0, math.inf: 0}, 0.5, None),
        ({0.1: 0, 0.2: 10, math.inf: 10}, 0.5, 0.15),
        ({0.1: 10, 0.2: 10, math.inf: 10}, 0.95, 0.095),
        ({0.1: 0, 0.2: 0, math.inf: 4}, 0.5, 0.2),
    ],
    ids=["empty", "zero", "interpolated", "first-bucket", "unbounded"],
)
def test_quantile_interpolates_inside_the_bucket_that_holds_it(counts, fraction, expected):
    assert watch.quantile(counts, fraction) == pytest.approx(expected)


def test_parse_sums_each_counter_and_bucket_across_its_labels():
    text = (
        'narwhal_served_total{engine="n1"} 2\nnarwhal_served_total{engine="n2"} 3\n'
        'narwhal_tpot_seconds_bucket{le="0.5",role="a"} 1\n'
        'narwhal_tpot_seconds_bucket{le="0.5",role="b"} 2\nother_total 9\n'
    )

    sample = watch.parse(1.0, {}, text)

    assert sample.counters == {watch.SERVED: 5.0}
    assert sample.buckets["tpot"] == {0.5: 3.0}


@pytest.mark.parametrize(
    ("router", "served", "ttft"),
    [
        ("http://other", 5, {"0.1": 1, "+Inf": 1}),
        ("http://r", 4, {"0.1": 1, "+Inf": 1}),
        ("http://r", 5, {"0.1": 0, "+Inf": 1}),
        ("http://r", 5, {"+Inf": 1}),
    ],
    ids=["other-router", "counter-fell", "bucket-fell", "buckets-changed"],
)
def test_restarted_detects_a_takeover_or_counters_that_began_again(router, served, ttft):
    old = watch.parse(0, {}, metrics(served=5, ttft={"0.1": 1, "+Inf": 1}), "http://r")

    assert watch.restarted(old, watch.parse(1, {}, metrics(served=served, ttft=ttft), router))


def test_restarted_holds_for_counters_that_grew():
    old = watch.parse(0, {}, metrics(served=5), "http://r")

    assert not watch.restarted(old, watch.parse(1, {}, metrics(served=6), "http://r"))


def test_view_shows_each_engine_with_its_role_load_and_state(state):
    shown = watch.view(None, watch.parse(0, {**state, "ejected": ["n4"]}, metrics()))

    assert shown["engines"] == [
        {"iid": "n1", "role": "prefill", "requests": 1, "state": "live"},
        {"iid": "n2", "role": "decode", "requests": 3, "state": "live"},
        {"iid": "n3", "role": "decode", "requests": 0, "state": "draining"},
    ]
    assert (shown["role_switches"], shown["recent_switches"]) == (1, state["flips"])


def test_view_reports_rates_and_latency_over_the_window(state):
    old = watch.parse(0, state, metrics(served=10, tokens=100, ttft={"0.1": 5, "+Inf": 5}))
    new = watch.parse(
        10,
        {**state, "control": {"flips": {"n1": 2, "n2": 3}, "last_decision": DECISION}},
        metrics(served=30, tokens=300, ttft={"0.1": 5, "+Inf": 15}, failed=1, refused=2, expired=1),
    )

    shown = watch.view(old, new)

    assert (shown["requests_per_second"], shown["output_tokens_per_second"]) == (2.0, 20.0)
    assert shown["ttft_s"] == {"p50": 0.1, "p95": 0.1}
    assert (shown["served"], shown["failed"], shown["unserved"]) == (30, 1, 3)
    assert (shown["role_switches"], shown["window_s"]) == (5, 10)
    assert shown["controller"] == DECISION


@pytest.mark.parametrize(
    ("decision", "line"),
    [
        (None, None),
        ({"result": None}, None),
        ({**DECISION, "result": "applied", "reason": None}, "moved to 2P:2D"),
        (DECISION, "held at 1P:3D instead of 2P:2D: cooldown"),
        ({**DECISION, "current_decode": None}, "held at 2P:2D: cooldown"),
    ],
    ids=["none", "no-result", "applied", "held-elsewhere", "no-current-split"],
)
def test_decision_text_states_the_controllers_last_decision(decision, line):
    assert watch.decision_text(decision) == line


@pytest.mark.parametrize(
    ("values", "ticks"),
    [([1.0, 2.0, None, 3.0], "▁▅ █"), ([2.0, 2.0], "▄▄"), ([None], " ")],
    ids=["spread", "flat", "unread"],
)
def test_trend_draws_one_tick_per_frame_between_the_lowest_and_highest(values, ticks):
    assert watch.trend(values) == ticks


def test_history_cells_mark_the_frame_where_an_engine_switched_role():
    cells = watch.history_cells(["prefill", "prefill", "decode", None])

    assert [text for text, _ in cells] == ["█", "█", "┃", " "]


def test_follow_once_compares_two_readings_one_interval_apart(state):
    pauses = []
    fetch = readings((state, metrics(served=1)), (state, metrics(served=11)))
    context = watch.Context(None, "http://r", None, None, interval=2.0)

    shown = watch.follow(
        "http://r", context, once=True, fetch=fetch, clock=clock(), sleep=pauses.append
    )

    assert pauses == [2.0]
    assert shown["requests_per_second"] == 1.0


def test_follow_once_starts_the_figures_again_after_a_restart(state):
    fetch = readings((state, metrics(served=9)), (state, metrics(served=1)))
    context = watch.Context(None, "http://r", None, None)

    shown = watch.follow("http://r", context, once=True, fetch=fetch, sleep=lambda s: None)

    assert (shown["window_s"], shown["served"]) == (None, 1)


def test_follow_draws_each_frame_and_survives_an_unreachable_router(state):
    out = io.StringIO()
    pauses = []
    fetch = readings(
        (state, metrics(served=1)), httpx.ConnectError("refused"), (state, metrics(served=21))
    )
    context = watch.Context(None, "http://r", None, None)

    shown = watch.follow(
        "http://r", context, frames=3, fetch=fetch, out=out, clock=clock(), sleep=pauses.append
    )

    assert out.getvalue().count("narwhal dev watch  http://r") == 3
    assert "router unreachable: refused" in out.getvalue()
    assert len(pauses) == 2
    assert (shown["served"], shown["requests_per_second"]) == (21, 1.0)


def test_follow_draws_the_live_view_in_a_terminal(state):
    out = Terminal()
    flipped = {
        "pools": {"prefill": ["n1", "n2"], "decode": ["n3"]},
        "flips": [*state["flips"], {"iid": "n2", "to": "prefill"}],
        "control": {"last_decision": DECISION},
    }
    fetch = readings(
        (state, metrics(served=1)),
        (flipped, metrics(served=5)),
        httpx.ConnectError("refused"),
        (flipped, metrics(served=0)),
    )
    context = watch.Context(None, "http://r", "test-model", 4)

    shown = watch.follow(
        "http://r", context, frames=4, fetch=fetch, out=out, clock=clock(), sleep=lambda s: None
    )

    assert (shown["served"], shown["window_s"]) == (0, None)
    assert "router unreachable" in out.getvalue()


def test_panel_shows_the_engines_the_figures_and_the_last_decision(state):
    shown = watch.view(None, watch.parse(0, {**state, "control": {"last_decision": DECISION}}, ""))
    context = watch.Context(None, "http://r", "test-model", 4)
    console = Console(file=io.StringIO(), width=120)

    console.print(watch.panel(shown, context, [], {"n2"}, [5.0], emblem=True, note="phase 1"))

    text = console.file.getvalue()
    assert all(iid in text for iid in ("n1", "n2", "n3"))
    assert "n2 → decode 5 s ago" in text
    assert "held at 1P:3D instead of 2P:2D" in text


def test_run_follows_the_router_of_a_launched_fleet(launched, state):
    fetch = readings((state, metrics()), (state, metrics()))

    shown = watch.run(launched(), once=True, fetch=fetch, sleep=lambda s: None)

    assert shown["status"] == "observed"


@pytest.mark.parametrize("interval", [0.0, math.nan], ids=["zero", "nan"])
def test_run_refuses_an_interval_that_is_not_positive(tmp_path, interval):
    with pytest.raises(ValueError, match="--interval"):
        watch.run(tmp_path, interval=interval)


def test_run_refuses_a_fleet_that_is_not_launched(launched):
    with pytest.raises(ValueError, match="this one is stopped"):
        watch.run(launched(phase="stopped"))


def test_the_fetch_of_a_local_fleet_sends_the_token_of_its_run_directory(
    launched, state, monkeypatch
):
    root = launched()
    (root / "router-token").write_text("ab" * 32 + "\n")
    sent = []

    def handle(request):
        sent.append(request.headers.get("authorization"))
        if request.url.path == "/metrics":
            return httpx.Response(200, text=metrics())
        return httpx.Response(200, json=state)

    client = httpx.Client
    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(httpx, "Client", lambda **options: client(transport=transport, **options))

    watch.local_fetch(root)("http://r")

    assert sent == ["Bearer " + "ab" * 32] * 2
