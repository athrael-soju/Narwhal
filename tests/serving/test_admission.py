"""Tests for request validation, readiness refusals, the admission queue and admission pricing."""

from __future__ import annotations

import asyncio
import dataclasses
import json

import pytest

from narwhal.profiling.store import ProfileStore
from narwhal.scheduling.prefill import prefill_seconds
from narwhal.serving.admission import PlacementRefused, QueueExpired
from narwhal.serving.execution import price_waiting
from narwhal.serving.lifecycle import RequestLifecycle
from narwhal.serving.policy import ServingPolicy
from narwhal.serving.records import refuse_request
from narwhal.types import Phase, Request, Role

from .conftest import MODEL, TRTLLM, hold, one_token, profile, trtllm_predictive

pytestmark = pytest.mark.anyio

PROMPT = {"prompt": "hi", "max_tokens": 4}


@pytest.mark.parametrize(
    ("body", "param"),
    [
        (b"{", None),
        (b"\xff", None),
        (b"[1]", None),
        (b'{"model": 1}', "model"),
        (b'{"stream": "yes"}', "stream"),
        (b'{"max_tokens": 1.5}', "max_tokens"),
        (b'{"n": true}', "n"),
        (b'{"prompt": 3}', "prompt"),
        (b'{"messages": {}}', "messages"),
        (b'{"messages": ["hi"]}', "messages"),
        (b'{"vllm_xargs": {"kv_transfer_params": {}}}', "vllm_xargs"),
        (b'{"audio": {"voice": "x"}}', "audio"),
        (b'{"modalities": ["audio"]}', "modalities"),
        (b'{"tools": {}}', "tools"),
        (b'{"tools": [{"type": "retrieval"}]}', "tools"),
        (b'{"prompt": "hi", "temperature": NaN}', None),
        (b'{"prompt": "hi", "temperature": -Infinity}', None),
        (b'{"prompt": "hi", "temperature": 1e999}', None),
        (b'{"prompt": "\\ud800"}', None),
        (b'{"prompt": "\\uD83D"}', None),
        (b'{"prompt": "\xed\xa0\x80"}', None),
        (b'{"prompt": ' + b"[" * 200_000, None),
        (b'{"metadata": ' + b'{"a": ' * 500 + b"1" + b"}" * 501, None),
        (b'{"max_tokens": 1' + b"0" * 400 + b"}", "max_tokens"),
        (b'{"prompt": "hi", "seed": ' + b"1" * 5000 + b"}", None),
    ],
    ids=[
        "truncated-json",
        "not-utf8",
        "array",
        "model",
        "stream",
        "max-tokens",
        "boolean-n",
        "prompt",
        "messages-object",
        "messages-item",
        "reserved-field",
        "audio",
        "modalities",
        "tools-object",
        "tool-type",
        "nan",
        "infinity",
        "overflow",
        "surrogate",
        "upper-case-surrogate",
        "encoded-surrogate",
        "deep-nesting",
        "nesting-above-limit",
        "long-max-tokens",
        "long-number",
    ],
)
async def test_an_invalid_body_answers_400_naming_the_field(client, journal, body, param):
    response = await client.post("/v1/completions", content=body)

    assert response.status_code == 400
    error = response.json()["error"]
    assert (error["type"], error["param"], error["code"]) == ("invalid_request_error", param, None)
    [row] = journal()
    assert row["terminal"] == "invalid"


@pytest.mark.parametrize("field", ["n", "best_of"])
async def test_a_sampling_width_above_one_answers_400(client, field):
    response = await client.post("/v1/completions", json={**PROMPT, field: 2})

    assert response.status_code == 400
    assert field in response.json()["error"]["message"]


async def test_a_streamed_tool_request_reaches_the_engine(client, engines):
    tools = [{"type": "retrieval"}]
    body = {**PROMPT, "stream": True, "tools": tools}

    response = await client.post("/v1/completions", json=body)

    assert response.status_code == 200
    assert engines.legs("d0")[0]["tools"] == tools


async def test_another_model_answers_404_model_not_found(client):
    response = await client.post("/v1/completions", json={**PROMPT, "model": "other"})

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"


async def test_the_configured_model_by_name_is_served(client):
    response = await client.post("/v1/completions", json={**PROMPT, "model": MODEL})

    assert response.status_code == 200


async def test_a_body_over_max_request_bytes_answers_413(build, connect, make_config, journal):
    client = await connect(build(make_config(serving=ServingPolicy(max_request_bytes=16))))

    response = await client.post("/v1/completions", json={"prompt": "x" * 32})

    assert response.status_code == 413
    assert response.json()["error"]["type"] == "request_too_large"
    assert journal()[0]["terminal"] == "invalid"


@pytest.mark.parametrize(
    ("state", "error_type", "reason"),
    [
        ("standby", "standby", "standby: the primary router is serving"),
        ("fenced", "standby", "lease renewal failed"),
        ("wave", "not_ready", "whole-wave drain w1"),
        ("degraded", "not_ready", "monitoring degraded: health RuntimeError"),
        ("no-engines", "backend_unavailable", "no available engines"),
    ],
)
async def test_a_router_that_is_not_ready_refuses_with_its_reason(
    client, router, journal, state, error_type, reason
):
    hold(router, state)

    response = await client.post("/v1/chat/completions", json=PROMPT)

    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    error = response.json()["error"]
    assert (error["type"], error["code"], error["reason"]) == (error_type, error_type, reason)
    [row] = journal()
    assert (row["terminal"], row["reason"], row["readiness_reason"]) == (
        "rejected",
        "not_ready",
        reason,
    )


async def test_a_request_waits_while_the_primary_validates_engine_identities(client, router):
    router.lifecycle.identities_ready = False
    loop = asyncio.get_running_loop()
    loop.call_later(0.2, setattr, router.lifecycle, "identities_ready", True)

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 200


async def test_a_request_refused_after_one_health_timeout_of_identity_validation(
    build, connect, make_config
):
    app = build(make_config(health_timeout_s=0.1))
    client = await connect(app)
    app.state.router.lifecycle.identities_ready = False

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 503
    assert response.json()["error"]["reason"] == "engine identity validation pending"


async def test_a_standby_that_saw_its_primary_counts_refusals_apart(client, router):
    hold(router, "standby")
    router.primary_seen = True

    await client.post("/v1/completions", json=PROMPT)

    state = await client.get("/narwhal/state", headers={"X-Narwhal-Diagnostic": "true"})
    admission = state.json()["admission"]
    assert admission["standby_refusals"]["not_ready"] == 1
    assert (state.json()["offered"], admission["rejected"]) == (0, 0)


async def test_a_saturated_router_answers_429(client, router, journal):
    router.loop_lag_s = 1.0

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 429
    assert response.headers["retry-after"] == "1"
    assert journal()[0]["reason"] == "saturated"


async def test_the_in_flight_limit_answers_429_while_a_request_holds_the_seat(
    build, connect, engines, journal
):
    client = await connect(build(max_concurrent=1))
    engines.queue("p0", "hang")
    first = asyncio.create_task(client.post("/v1/completions", json=PROMPT))
    await engines.arrived(1)

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 429
    assert response.json()["error"]["message"] == "router in-flight limit reached"
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    rows = {row["terminal"]: row for row in journal()}
    assert rows["rejected"]["reason"] == "inflight_limit"
    assert rows["cancelled"]["cancelled_phase"] == "prefill"


async def test_a_queued_request_is_served_once_the_seat_frees(build, connect, make_config, engines):
    cfg = make_config(serving=ServingPolicy(queue_capacity=1, queue_timeout_s=5.0))
    client = await connect(build(cfg, max_concurrent=1))
    gate = asyncio.Event()
    engines.queue("p0", gate)
    first = asyncio.create_task(client.post("/v1/completions", json=PROMPT))
    await engines.arrived(1)
    second = asyncio.create_task(client.post("/v1/completions", json=PROMPT))

    gate.set()

    assert [r.status_code for r in await asyncio.gather(first, second)] == [200, 200]


async def test_a_queue_wait_past_queue_timeout_answers_504_queue_expired(
    build, connect, make_config, engines, journal
):
    cfg = make_config(serving=ServingPolicy(queue_capacity=1, queue_timeout_s=0.05))
    client = await connect(build(cfg, max_concurrent=1))
    gate = asyncio.Event()
    engines.queue("p0", gate)
    first = asyncio.create_task(client.post("/v1/completions", json=PROMPT))
    await engines.arrived(1)

    response = await client.post("/v1/completions", json=PROMPT)

    gate.set()
    await first
    assert response.status_code == 504
    assert response.json()["error"]["type"] == "queue_expired"
    assert any(row["reason"] == "queue_timeout" for row in journal())


@pytest.mark.parametrize("stream", [False, True], ids=["buffered", "streamed"])
async def test_a_prompt_over_the_budget_on_every_engine_returns_400(
    build, connect, make_config, journal, stream
):
    cfg = make_config(admission="predictive")
    store = ProfileStore(cfg.profiles_path)
    for iid in ("p0", "d0"):
        store.put(dataclasses.replace(profile(iid), ttft_c=5.0))
    client = await connect(build(cfg))

    response = await client.post("/v1/completions", json={**PROMPT, "stream": stream})

    error = response.json()["error"]
    assert (response.status_code, error["type"]) == (400, "invalid_request_error")
    assert "retry-after" not in response.headers
    assert "shorten the prompt" in error["message"]
    [row] = journal()
    assert (row["terminal"], row["reason"], row["status"]) == ("refused", "prompt", 400)


@pytest.mark.parametrize("state", ["drained", "ejected", "decode"])
async def test_a_prompt_that_fits_an_unavailable_engine_is_retryable(
    build, connect, make_config, journal, state
):
    roles = (("fast", Role.PREFILL), ("slow", Role.PREFILL), ("d0", Role.DECODE))
    cfg = make_config(roles, admission="predictive")
    store = ProfileStore(cfg.profiles_path)
    for iid in ("slow", "d0"):
        store.put(dataclasses.replace(profile(iid), ttft_c=5.0))
    app = build(cfg)
    client = await connect(app)
    scheduler = app.state.router.scheduler
    fast = scheduler.monitor.instances["fast"]
    if state == "drained":
        scheduler.availability.drain("fast")
    elif state == "ejected":
        scheduler.eject("fast", "test")
    else:
        fast.role = Role.DECODE

    refused = await client.post("/v1/completions", json=PROMPT)

    if state == "drained":
        scheduler.availability.finish_drain("fast")
    elif state == "ejected":
        scheduler.availability.ejected.pop("fast")
    else:
        fast.role = Role.PREFILL
    served = await client.post("/v1/completions", json=PROMPT)
    assert (refused.status_code, refused.headers["retry-after"]) == (429, "1")
    assert refused.json()["error"]["type"] == "server_overloaded_error"
    assert (journal()[0]["terminal"], journal()[0]["reason"]) == ("refused", "prompt")
    assert served.status_code == 200


async def test_a_long_prompt_in_the_admission_queue_is_retryable(
    build, connect, make_config, engines
):
    serving = ServingPolicy(queue_capacity=1, queue_timeout_s=5.0)
    client = await connect(
        build(make_config(admission="predictive", serving=serving), max_concurrent=1)
    )
    gate = asyncio.Event()
    engines.queue("p0", gate)
    first = asyncio.create_task(client.post("/v1/completions", json=PROMPT))
    await engines.arrived(1)

    response = await client.post("/v1/completions", json={"prompt": "x" * 100_000})

    gate.set()
    await first
    assert (response.status_code, response.headers["retry-after"]) == (429, "1")
    assert "retry after the router measures the prompt" in response.json()["error"]["message"]


@pytest.mark.parametrize("queue_capacity", [0, 2], ids=["no-queue", "queue"])
async def test_predictive_admission_serves_a_request_inside_the_budget(
    build, connect, make_config, journal, queue_capacity
):
    serving = ServingPolicy(queue_capacity=queue_capacity, queue_timeout_s=1.0)
    client = await connect(build(make_config(admission="predictive", serving=serving)))

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 200
    price = journal()[0]["admission_price"]
    assert price["own_prefill_s"] == pytest.approx(0.0101)
    assert price["decode_wait_s"] == 0.0


@pytest.mark.parametrize(
    ("pin", "status", "advice"),
    [(True, 400, "shorten the prompt"), (False, 429, "another engine is available")],
    ids=["every-engine", "unpinned-decode-engine"],
)
async def test_a_prompt_past_the_budget_at_its_corrected_price_is_refused(
    build, connect, make_config, journal, pin, status, advice
):
    cfg = make_config(
        admission="predictive",
        pin=pin,
        reactive_prefill_correction_alpha=1.0,
        reactive_prefill_correction_min_samples=1,
    )
    slow = dataclasses.replace(profile("p0"), ttft_c=1.8)
    ProfileStore(cfg.profiles_path).put(slow)
    app = build(cfg)
    client = await connect(app)
    admitted = await client.post("/v1/completions", json=PROMPT)
    monitor = app.state.router.monitor
    monitor.roll_interval()
    leg = Request("served", 1)
    monitor.dispatched("p0", leg)
    monitor.prefill_sent("p0", leg.rid)
    monitor.prefill_served("p0", leg.rid, 1.2 * prefill_seconds(slow, leg), attempt=1)
    monitor.first_token("p0", leg.rid)
    monitor.roll_interval()

    refused = await client.post("/v1/completions", json=PROMPT)

    assert admitted.status_code == 200
    assert (refused.status_code, refused.json()["error"]["type"]) == (
        status,
        "invalid_request_error" if status == 400 else "server_overloaded_error",
    )
    assert advice in refused.json()["error"]["message"]
    row = journal()[-1]
    assert (row["terminal"], row["reason"], row["status"]) == ("refused", "prompt", status)
    assert row["admission_price"]["prefill_correction"] == pytest.approx(1.2)
    assert row["admission_price"]["own_prefill_s"] == pytest.approx(1.2 * 1.8001)


@pytest.mark.parametrize(
    ("fault", "corrections"),
    [(False, (2.0, 1.0)), (True, (1.0, 1.0))],
    ids=["first-attempt", "retried"],
)
async def test_a_slow_first_attempt_prefill_raises_its_engines_prefill_correction(
    build, connect, make_config, engines, fault, corrections
):
    cfg = make_config(
        [("p0", Role.PREFILL), ("p1", Role.PREFILL), ("d0", Role.DECODE)],
        serving=ServingPolicy(retry_base_s=0.001, retry_cap_s=0.001),
        reactive_prefill_correction_alpha=1.0,
        reactive_prefill_correction_min_samples=1,
    )
    app = build(cfg)
    client = await connect(app)
    gate = asyncio.Event()
    if fault:
        engines.queue("p0", (503, "busy"))
    engines.queue("p1" if fault else "p0", gate)
    asyncio.get_running_loop().call_later(0.1, gate.set)

    response = await client.post("/v1/completions", json=PROMPT)

    monitor = app.state.router.monitor
    monitor.roll_interval()
    assert response.status_code == 200
    assert (monitor.prefill_correction("p0"), monitor.prefill_correction("p1")) == corrections


async def test_predictive_admission_prices_queued_prefills_with_one_curve_constant(
    build, connect, make_config, engines, journal
):
    cfg = make_config(admission="predictive")
    # With 0.7 s per prompt, two queued prefills and this one would price at 2.1 s against
    # the 2 s budget; the queued pair shares one constant.
    ProfileStore(cfg.profiles_path).put(dataclasses.replace(profile("p0"), ttft_c=0.7))
    client = await connect(build(cfg))
    gate = asyncio.Event()
    engines.queue("p0", gate, gate)
    queued = [asyncio.create_task(client.post("/v1/completions", json=PROMPT)) for _ in range(2)]
    await engines.arrived(2)

    response = await client.post("/v1/completions", json=PROMPT)

    gate.set()
    await asyncio.gather(*queued)
    assert response.status_code == 200
    backlogs = sorted(row["admission_price"]["backlog_s"] for row in journal())
    assert backlogs == [0.0, pytest.approx(0.7, abs=0.01), pytest.approx(0.7, abs=0.01)]


@pytest.mark.parametrize(
    ("cause", "retry_after", "refused_cause", "words"),
    [
        ("queue", "2", "queue", "cheapest placement prices TTFT at 3.50s"),
        ("prompt", "1", "prompt", "retry after the router measures the prompt"),
        ("aggregate_unpriced", "1", "aggregate_unpriced", "zero resident decode work"),
        ("slot_wait", "1", "decode", "retry as decode work drains"),
        ("kv_capacity", "1", "decode", "measured decode concurrency"),
        ("tpot", "1", "decode", "TPOT budget"),
    ],
)
async def test_a_predictive_refusal_explains_its_cause(
    router, journal, cause, retry_after, refused_cause, words
):
    state = RequestLifecycle.offered(router, {})

    response = refuse_request(state, PlacementRefused(3.5, cause=cause))

    assert response.status_code == 429
    assert response.headers.get("retry-after") == retry_after
    assert words in json.loads(response.body)["error"]["message"]
    [row] = journal()
    assert (row["terminal"], row["reason"], row["refused_cause"]) == (
        "refused",
        cause,
        refused_cause,
    )


async def test_prefill_on_decode_keeps_a_queued_prefill_on_its_producer(
    build, connect, make_config, journal
):
    serving = ServingPolicy(prefill_on_decode=True, queue_capacity=2, queue_timeout_s=1.0)
    client = await connect(build(make_config(admission="predictive", serving=serving)))

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 200
    assert (journal()[0]["prefill_iid"], journal()[0]["prefill_role"]) == ("p0", "prefill")


@pytest.mark.parametrize(
    ("lent_tokens", "status", "decode_wait_s"),
    [
        pytest.param(5000, 200, 0.51, id="inside-the-budget"),
        pytest.param(25_000, 429, 2.51, id="past-the-budget"),
    ],
)
async def test_admission_prices_wait_behind_lent_prefill(
    build, connect, make_config, journal, lent_tokens, status, decode_wait_s
):
    serving = ServingPolicy(prefill_on_decode=True)
    app = build(make_config(admission="predictive", serving=serving))
    client = await connect(app)
    # The nominal profile prefills 5,000 tokens in 0.51 s; the only decode engine lends them.
    lent = Request("lent", lent_tokens, Phase.PREFILL, borrowed=True)
    app.state.router.monitor.dispatched("d0", lent)

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == status
    price = journal()[0]["admission_price"]
    assert price["decode_wait_s"] == pytest.approx(decode_wait_s, abs=0.01)
    assert price["price_s"] >= decode_wait_s


async def test_a_queued_decode_leg_takes_a_stalled_engine_when_the_others_are_full(
    build, make_config
):
    cfg = make_config(
        (("p0", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE)),
        serving=ServingPolicy(queue_capacity=4, queue_timeout_s=1.0),
    )
    router = build(cfg).state.router
    monitor = router.monitor
    for n in range(profile("d1").decode_max_requests or 0):
        monitor.dispatched("d1", Request(f"s{n}", 10, Phase.DECODE, prefill_instance="p0"))
        monitor.output_token("d1", f"s{n}")
    monitor.dispatched("d0", Request("w0", 10, Phase.DECODE, prefill_instance="p0"))
    monitor.missed_first_token("d0")
    leg = Request("r1", 10, Phase.DECODE, prefill_instance="p0")

    placed = await router.dispatcher.place(
        leg, deadline=router._clock() + 1.0, claim=lambda inst: None
    )

    assert placed.iid == "d0"


@pytest.mark.parametrize(
    ("resident_tokens", "placed"),
    [
        pytest.param(100, None, id="lending-gains-too-little"),
        pytest.param(10_000, "d0", id="lending-pays"),
    ],
)
async def test_prefill_waits_when_lending_cannot_beat_full_prefill(
    build, make_config, resident_tokens, placed
):
    cfg = make_config(
        (("p0", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE)),
        serving=ServingPolicy(prefill_on_decode=True, queue_capacity=4, queue_timeout_s=1.0),
    )
    store = ProfileStore(cfg.profiles_path)
    for iid in ("d0", "d1"):
        store.put(
            dataclasses.replace(
                profile(iid), decode_prefill_slowdown=0.5, decode_prefill_max_share=0.9
            )
        )
    router = build(cfg).state.router
    # With a 10,000-token mean prompt, p0 seats one prompt.
    router.input_lengths.add(10_000)
    router.monitor.dispatched("p0", Request("r0", resident_tokens, Phase.PREFILL))
    request = Request("r1", 100, Phase.PREFILL)

    if placed is None:
        with pytest.raises(QueueExpired):
            await router.dispatcher.place(
                request, deadline=router._clock() + 0.05, claim=lambda inst: None
            )
    else:
        chosen = await router.dispatcher.place(
            request, deadline=router._clock() + 0.05, claim=lambda inst: None
        )
        assert (chosen.iid, request.borrowed) == (placed, True)


async def test_queued_prefill_starts_before_earliest_first_token(build, make_config):
    cfg = make_config(
        (("p0", Role.PREFILL), ("d0", Role.DECODE), ("d1", Role.DECODE)),
        admission="predictive",
        serving=ServingPolicy(prefill_on_decode=True, queue_capacity=4, queue_timeout_s=1.0),
    )
    store = ProfileStore(cfg.profiles_path)
    for iid in ("d0", "d1"):
        store.put(
            dataclasses.replace(
                profile(iid), decode_prefill_slowdown=0.5, decode_prefill_max_share=0.9
            )
        )
    router = build(cfg).state.router
    # p0 holds 1.01 s of prefill. Each lender decodes one short stream, so p0 has the lowest
    # placement cost, but a lender projects the earlier first token.
    router.monitor.dispatched("p0", Request("r0", 10_000, Phase.PREFILL))
    for iid in ("d0", "d1"):
        stream = Request(f"{iid}-s", 10, Phase.DECODE, prefill_instance="p0", wanted_len=4)
        router.monitor.dispatched(iid, stream)
        router.monitor.output_token(iid, stream.rid)
    now = router._clock()
    state = RequestLifecycle(router, Request("r1", 100, Phase.PREFILL, arrived_at=now), now)

    start_by = price_waiting(state)

    # The lender prefills the 100-token prompt in 0.02 s, within the 2 s budget.
    assert start_by == pytest.approx(now + 2.0 - 0.02, abs=0.01)


async def test_invalid_one_token_request_is_not_single_leg(build, connect, make_config, journal):
    client = await connect(build(make_config(**TRTLLM)))

    response = await client.post("/v1/completions", json={**PROMPT, "max_tokens": 1, "n": 2})

    assert response.status_code == 400
    assert journal()[0]["single_leg"] is False


@pytest.mark.parametrize(("field", "value"), [("leg_order", "concurrent"), ("staged", True)])
async def test_joined_legs_refuse_one_token(
    build, connect, make_config, engines, monkeypatch, field, value
):
    app = build(make_config(**TRTLLM))
    monkeypatch.setattr(app.state.router.engines.kv, field, value)
    client = await connect(app)

    response = await client.post("/v1/completions", json={**PROMPT, "max_tokens": 1})

    assert response.status_code == 400
    assert "the decode leg returns at least 2" in response.json()["error"]["message"]
    assert engines.requests == []


async def test_one_token_skips_the_decode_seat_check(
    build, connect, make_config, engines, full_decode
):
    engines.queue("p0", (200, one_token()))
    client = await connect(build(trtllm_predictive(make_config)))

    response = await client.post("/v1/completions", json={**PROMPT, "max_tokens": 1})

    assert response.status_code == 200


async def test_one_token_price_skips_handoff_and_decode_wait(
    build, connect, make_config, engines, journal
):
    engines.queue("p0", (200, one_token()))
    app = build(trtllm_predictive(make_config))
    app.state.router.scheduler.handoff_s = lambda: 10.0
    app.state.router.scheduler.decode_wait_s = lambda *_: 10.0
    client = await connect(app)

    response = await client.post("/v1/completions", json={**PROMPT, "max_tokens": 1})

    assert response.status_code == 200
    price = journal()[0]["admission_price"]
    assert (price["handoff_s"], price["decode_wait_s"]) == (0.0, 0.0)


def test_queued_one_token_skips_the_decode_seat_check(build, make_config, full_decode):
    router = build(make_config(admission="predictive", **TRTLLM)).state.router
    state = RequestLifecycle.offered(router, {})
    state.request.input_len, state.request.single_leg = 10, True

    assert price_waiting(state) is not None


def test_queued_one_token_counts_its_wait(build, make_config):
    router = build(make_config(admission="predictive", **TRTLLM)).state.router
    state = RequestLifecycle.offered(router, {}, arrived=router._clock() - 5.0)
    state.request.input_len, state.request.single_leg = 10, True

    with pytest.raises(PlacementRefused):
        price_waiting(state)


async def test_one_token_refused_past_the_ttft_budget(build, connect, make_config, engines):
    cfg = trtllm_predictive(make_config)
    ProfileStore(cfg.profiles_path).put(dataclasses.replace(profile("p0"), ttft_c=3.0))
    client = await connect(build(cfg))

    response = await client.post("/v1/completions", json={**PROMPT, "max_tokens": 1})

    assert response.status_code == 429
    assert engines.requests == []
