"""Tests for the workload, requests and summary of the load trial."""

from __future__ import annotations

import argparse
import asyncio
import itertools
import json

import httpx
import pytest

from narwhal.deployment import load_trial

BASE = "http://router"
WORKLOAD = {
    "schema": 1,
    "kind": "synthetic-token-length",
    "model": "m",
    "input_tokens": 4,
    "output_tokens": 2,
    "seed": 1,
    "token_pool": [1, 2, 3, 4, 5],
}
SHARED = {
    **WORKLOAD,
    "kind": load_trial.SHARED_PREFIX,
    "input_tokens": 8,
    "prefix_tokens": 5,
    "families": 1,
    "token_pool": list(range(16)),
}
IDLE = {
    "admission": {"inflight": 0, "queued": 0, "waiting_prefill": 0, "waiting_decode": 0},
    "serving": {"http_retained": 0},
    "resident": {"e1": {"prefill": 0, "decode": 0}},
}
BUSY = {**IDLE, "serving": {"http_retained": 1}}


def sse(*events: dict | str) -> bytes:
    """Server-sent event stream of the given events."""
    return b"".join(
        f"data: {event if isinstance(event, str) else json.dumps(event)}\n\n".encode()
        for event in events
    )


def token(ids: list[int], finish: str | None = None) -> dict:
    """Stream event that carries output token IDs."""
    return {"choices": [{"index": 0, "text": "t", "token_ids": ids, "finish_reason": finish}]}


def usage(prompt: int, completion: int) -> dict:
    """Stream event that carries the token usage."""
    return {"choices": [], "usage": {"prompt_tokens": prompt, "completion_tokens": completion}}


def complete(body: dict) -> bytes:
    """Complete stream for a request body."""
    count = body["max_tokens"]
    tokens = [token([7]) for _ in range(count - 1)]
    return sse(*tokens, token([7], "length"), usage(len(body["prompt"]), count), "[DONE]")


AUTH = "Bearer " + "ab" * 32


def router(state: dict = IDLE, failing: frozenset[str] = frozenset()) -> httpx.MockTransport:
    """Fake router transport that serves state, models and completions."""

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/narwhal/state":
            return httpx.Response(200, json=state)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "m"}]})
        body = json.loads(request.content)
        if request.headers.get("x-request-id") in failing:
            return httpx.Response(503, text="overloaded")
        return httpx.Response(200, content=complete(body))

    return httpx.MockTransport(handle)


def ticking():
    """Clock that advances 0.1 s on each reading."""
    return itertools.count(0.0, 0.1).__next__


async def offer(handler, body: dict | None = None, timeout: float = 5) -> dict:
    """Send one request to a handler and return its row."""
    body = body or load_trial.body_for(WORKLOAD, 0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await load_trial.request_one(client, BASE, body, "r-0", 0.0, timeout, ticking())


@pytest.mark.parametrize(
    ("change", "named"),
    [
        ({"schema": 2}, "schema 1"),
        ({"kind": "chat"}, "schema 1"),
        ({"input_tokens": 0}, "input_tokens"),
        ({"output_tokens": 1.5}, "output_tokens"),
        ({"seed": -1}, "seed"),
        ({"token_pool": []}, "token pool"),
        ({"token_pool": [1, -2]}, "token pool"),
        ({"model": ""}, "model"),
    ],
    ids=["schema", "kind", "input", "output", "seed", "empty-pool", "negative-token", "model"],
)
def test_validate_workload_rejects_a_field_out_of_range(change, named):
    with pytest.raises(ValueError, match=named):
        load_trial.validate_workload({**WORKLOAD, **change})


@pytest.mark.parametrize(
    ("change", "named"),
    [
        ({"prefix_tokens": 8}, "prefix shorter"),
        ({"prefix_tokens": "5"}, "integer prefix"),
        ({"families": -1}, "families"),
        ({"token_pool": [1, 2] * 10}, "distinct"),
    ],
    ids=["prefix-length", "prefix-type", "families", "pool"],
)
def test_validate_workload_rejects_a_shared_prefix_field_out_of_range(change, named):
    with pytest.raises(ValueError, match=named):
        load_trial.validate_workload({**SHARED, **change})


def test_prompt_for_repeats_a_sequence_and_varies_between_sequences():
    first = load_trial.prompt_for(WORKLOAD, 3)

    assert first == load_trial.prompt_for(WORKLOAD, 3)
    assert first != load_trial.prompt_for(WORKLOAD, 4)
    assert len(first) == 4
    assert set(first) <= set(WORKLOAD["token_pool"])


def test_one_family_shares_its_prefix_and_a_warmup_prefix_belongs_to_none():
    prompts = [load_trial.prompt_for(SHARED, n, run_seed=2) for n in range(3)]
    warmup = load_trial.warmup_body(SHARED, 3, run_seed=2)["prompt"]

    assert {tuple(p[:5]) for p in prompts} == {tuple(prompts[0][:5])}
    assert len({tuple(p[5:]) for p in prompts}) == 3
    assert warmup[:5] != prompts[0][:5]


def test_zero_families_give_each_request_its_own_prefix():
    workload = {**SHARED, "families": 0}

    prefixes = {tuple(load_trial.prompt_for(workload, n)[:5]) for n in range(3)}

    assert len(prefixes) == 3


def test_body_for_asks_for_exactly_the_output_length_as_a_stream():
    body = load_trial.body_for(WORKLOAD, 0)

    assert (body["max_tokens"], body["min_tokens"], body["ignore_eos"]) == (2, 2, True)
    assert body["stream"] is True


def test_body_for_a_backend_without_token_ids_leaves_out_the_token_id_fields():
    body = load_trial.body_for(WORKLOAD, 0, token_ids=False)

    assert "return_token_ids" not in body
    assert "stream_interval" not in body
    assert (body["min_tokens"], body["stream_options"]) == (2, {"include_usage": True})


def test_body_for_has_no_field_the_simulated_tensorrt_llm_server_refuses():
    from tools.measurement.simulated_engine import TrtllmWire

    body = load_trial.body_for(WORKLOAD, 0, token_ids=False)

    assert not set(TrtllmWire.REFUSED) & set(body)


@pytest.mark.parametrize(
    ("backend", "exact"), [("vllm", True), ("sglang", True), ("trtllm", False)]
)
def test_exact_token_ids_follows_the_backend_dialect(backend, exact):
    assert load_trial.exact_token_ids(backend) is exact


def test_exact_token_ids_refuses_a_backend_whose_output_it_cannot_count():
    with pytest.raises(ValueError, match="cannot count output tokens"):
        load_trial.exact_token_ids("llamacpp")


def chunk(finish: str | None = None) -> dict:
    """Stream event of one token without token IDs."""
    return {"choices": [{"index": 0, "text": "t", "finish_reason": finish}]}


@pytest.mark.parametrize(
    ("events", "outcome", "tokens"),
    [
        ((chunk(), chunk("length"), usage(4, 2), "[DONE]"), "completed", 2),
        ((chunk(), chunk(), chunk("length"), usage(4, 3), "[DONE]"), "invalid_stream", 3),
        ((chunk(), chunk("length"), usage(4, 3), "[DONE]"), "invalid_stream", 2),
    ],
    ids=["counted", "too-long", "usage-mismatch"],
)
@pytest.mark.anyio
async def test_request_one_counts_each_choice_as_a_token_without_token_ids(events, outcome, tokens):
    body = load_trial.body_for(WORKLOAD, 0, token_ids=False)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, content=sse(*events)))
    ) as client:
        row = await load_trial.request_one(
            client, BASE, body, "r-0", 0.0, 5, ticking(), token_ids=False
        )

    assert (row["outcome"], row["output_tokens"]) == (outcome, tokens)


@pytest.mark.anyio
async def test_request_one_times_a_completed_stream():
    row = await offer(
        lambda request: httpx.Response(200, content=complete(json.loads(request.content)))
    )

    assert row["outcome"] == "completed"
    assert (row["output_tokens"], row["input_tokens"]) == (2, 4)
    assert row["ttft_s"] == pytest.approx(0.1)
    assert row["tpot_s"] == pytest.approx(0.1)


@pytest.mark.parametrize(
    ("stream", "error"),
    [
        pytest.param(sse({"error": "engine down"}), "stream_error", id="error-event"),
        pytest.param(
            sse({"choices": [{"index": 1, "token_ids": [1]}]}), "multiple_choices", id="choices"
        ),
        pytest.param(
            sse({"choices": [{"index": 0, "text": "t"}]}), "identified_tokens", id="no-ids"
        ),
        pytest.param(sse(token([1, 2, 3])), "exceeds", id="too-long"),
        pytest.param(sse(token([1], "stop")), "invalid_finish_reason", id="stop"),
        pytest.param(
            sse(token([1], "length"), token([2])), "tokens_after_finish", id="after-finish"
        ),
        pytest.param(
            sse(token([1]), token([2], "length"), usage(4, 2)), "incomplete", id="no-done"
        ),
        pytest.param(
            sse(token([1]), token([2], "length"), usage(9, 2), "[DONE]"), "mismatch", id="usage"
        ),
    ],
)
@pytest.mark.anyio
async def test_request_one_records_an_invalid_stream(stream, error):
    row = await offer(lambda request: httpx.Response(200, content=b": ping\n\n" + stream))

    assert row["outcome"] == "invalid_stream"
    assert error in row["error"]


@pytest.mark.anyio
async def test_request_one_keeps_the_body_of_an_http_error():
    row = await offer(lambda request: httpx.Response(429, text="slow down"))

    assert (row["outcome"], row["status"], row["error_body"]) == ("http_error", 429, "slow down")


@pytest.mark.anyio
async def test_request_one_records_a_transport_error():
    def refuse(request):
        raise httpx.ConnectError("refused")

    assert (await offer(refuse))["outcome"] == "transport_error"


@pytest.mark.anyio
async def test_request_one_records_a_timeout():
    async def hang(request):
        await asyncio.Event().wait()

    row = await offer(hang, timeout=0.01)

    assert row["outcome"] == "timeout"


@pytest.mark.parametrize(
    ("transport", "timeout", "named"),
    [
        (httpx.MockTransport(lambda request: httpx.Response(503)), 1, "drain state error"),
        (router(state=BUSY), 0, "drain deadline"),
    ],
    ids=["standby", "busy"],
)
@pytest.mark.anyio
async def test_drain_fails_without_an_idle_router(transport, timeout, named):
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(ValueError, match=named):
            await load_trial.drain(client, BASE, timeout)


@pytest.mark.anyio
async def test_drain_returns_the_idle_state():
    async with httpx.AsyncClient(transport=router()) as client:
        assert await load_trial.drain(client, BASE, 1) == IDLE


def guarded(transport: httpx.MockTransport) -> httpx.MockTransport:
    """Fake router that requires the control token for /narwhal/state."""

    async def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/narwhal/state" and request.headers.get("authorization") != AUTH:
            return httpx.Response(401)
        return await transport.handle_async_request(request)

    return httpx.MockTransport(handle)


@pytest.mark.anyio
async def test_run_trial_sends_the_router_token_with_the_state_reads(tmp_path, capsys):
    async with httpx.AsyncClient(transport=guarded(router())) as client:
        status = await load_trial.run_trial(
            client, BASE, settings(tmp_path), router={"authorization": AUTH}
        )

    assert status == 0


def settings(tmp_path, **changes) -> argparse.Namespace:
    """Trial settings with a workload file and an output directory in the test directory."""
    (tmp_path / "out").mkdir(exist_ok=True)
    workload = tmp_path / "workload.json"
    if not workload.exists():
        workload.write_text(json.dumps(WORKLOAD))
    values = {
        "workload": workload,
        "out": tmp_path / "out",
        "run_id": "r",
        "run_seed": 0,
        "requests": 3,
        "rate": 1000.0,
        "timeout": 1.0,
        "max_lag": 10.0,
        "max_inflight": 64,
        "ttft": 1.0,
        "tpot": 1.0,
        "attainment": 1.0,
        "expected_model": None,
        "input_tokens": 4,
        "output_tokens": 2,
        "seed": 1,
        "prefix_tokens": None,
        "families": None,
    }
    return argparse.Namespace(**{**values, **changes})


def row(outcome="completed", ttft=0.5, tpot=0.5, lag=0.0, tokens=2) -> dict:
    """Request row of a trial."""
    return {
        "sent": True,
        "schedule_lag_s": lag,
        "outcome": outcome,
        "ttft_s": ttft,
        "tpot_s": tpot,
        "output_tokens": tokens,
    }


def test_summary_counts_the_requests_within_both_limits(tmp_path):
    rows = [row(), row(ttft=2.0), row(tpot=None, tokens=1), row("http_error", None, None)]

    report = load_trial.summary(rows, settings(tmp_path, requests=4, attainment=0.5), 2.0)

    assert (report["completed"], report["within_candidate_limits"]) == (3, 2)
    assert report["attainment"] == 0.5
    assert report["candidate_pass"] is True
    assert report["ttft_s"]["p50"] == 0.5
    assert report["ttft_s"]["p99"] == 2.0


def test_summary_fails_a_schedule_that_lagged(tmp_path):
    report = load_trial.summary([row(lag=11.0)] * 3, settings(tmp_path), 1.0)

    assert report["client_schedule_valid"] is False
    assert report["candidate_pass"] is False


@pytest.mark.anyio
async def test_run_trial_passes_when_every_request_completes_in_time(tmp_path, capsys):
    args = settings(tmp_path)

    async with httpx.AsyncClient(transport=router()) as client:
        status = await load_trial.run_trial(client, BASE, args)

    rows = [json.loads(line) for line in (args.out / "requests.jsonl").read_text().splitlines()]
    assert status == 0
    assert sorted(r["sequence"] for r in rows) == [0, 1, 2]
    assert json.loads((args.out / "summary.json").read_text())["candidate_pass"] is True
    assert json.loads((args.out / "state-after.json").read_text()) == IDLE
    assert json.loads(capsys.readouterr().out)["completed"] == 3


@pytest.mark.anyio
async def test_run_trial_misses_the_candidate_when_a_request_fails(tmp_path, capsys):
    async with httpx.AsyncClient(transport=router(failing=frozenset({"r-1"}))) as client:
        status = await load_trial.run_trial(client, BASE, settings(tmp_path))

    assert status == 2
    assert json.loads(capsys.readouterr().out)["outcomes"] == {"completed": 2, "http_error": 1}


@pytest.mark.anyio
async def test_run_trial_records_a_schedule_miss_past_the_inflight_limit(tmp_path, capsys):
    args = settings(tmp_path, max_inflight=0)

    async with httpx.AsyncClient(transport=router()) as client:
        status = await load_trial.run_trial(client, BASE, args)

    report = json.loads((args.out / "summary.json").read_text())
    assert status == 2
    assert report["outcomes"] == {"client_schedule_miss": 3}
    assert report["client_schedule_valid"] is False


@pytest.mark.anyio
async def test_run_trial_reads_the_drain_state_from_the_state_origin(tmp_path, capsys):
    balancer = router(state={"detail": "not served"})

    async with (
        httpx.AsyncClient(transport=balancer) as client,
        httpx.AsyncClient(transport=router()) as state,
    ):
        status = await load_trial.run_trial(
            client, BASE, settings(tmp_path), state, "http://holder"
        )

    assert status == 0


@pytest.mark.parametrize(
    ("changes", "named"),
    [
        ({"run_seed": 1}, "--run-seed"),
        ({"expected_model": "other"}, "--expected-model"),
    ],
    ids=["run-seed", "expected-model"],
)
@pytest.mark.anyio
async def test_run_trial_refuses_settings_that_do_not_fit_the_workload(tmp_path, changes, named):
    async with httpx.AsyncClient(transport=router()) as client:
        with pytest.raises(ValueError, match=named):
            await load_trial.run_trial(client, BASE, settings(tmp_path, **changes))


@pytest.mark.anyio
async def test_run_trial_stops_after_a_failed_warmup(tmp_path):
    async with httpx.AsyncClient(transport=router(failing=frozenset({"r-warmup"}))) as client:
        with pytest.raises(ValueError, match="Warmup failed"):
            await load_trial.run_trial(client, BASE, settings(tmp_path))

    assert json.loads((tmp_path / "out/warmup.json").read_text())["outcome"] == "http_error"


def seeding(choice: dict, models: int = 1) -> httpx.MockTransport:
    """Fake router transport that answers the seed completion with one choice."""

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": f"m{n}"} for n in range(models)]})
        return httpx.Response(200, json={"choices": [choice]})

    return httpx.MockTransport(handle)


GENERATED = {"index": 0, "text": "words", "token_ids": list(range(32))}


@pytest.mark.parametrize(
    ("choice", "changes", "pool", "kind"),
    [
        ({**GENERATED, "prompt_token_ids": [9, 8, 9]}, {}, [9, 8, 9], "synthetic-token-length"),
        (GENERATED, {"prefix_tokens": 2, "families": 1}, list(range(32)), load_trial.SHARED_PREFIX),
    ],
    ids=["prompt-pool", "generated-pool"],
)
@pytest.mark.anyio
async def test_prepare_writes_a_workload_from_the_seed_tokens(
    tmp_path, choice, changes, pool, kind
):
    args = settings(tmp_path, **changes)

    async with httpx.AsyncClient(transport=seeding(choice)) as client:
        await load_trial.prepare(client, BASE, args)

    workload = json.loads((args.out / "workload.json").read_text())
    assert (workload["model"], workload["kind"], workload["token_pool"]) == ("m0", kind, pool)
    assert (args.out / "seed-response.json").is_file()


@pytest.mark.parametrize(
    ("completion_tokens", "error"), [(32, None), (31, "32 output tokens")], ids=["ok", "short"]
)
@pytest.mark.anyio
async def test_prepare_on_a_backend_without_token_ids_uses_the_fixed_pool(
    tmp_path, completion_tokens, error
):
    seen = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "m"}]})
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [{"index": 0, "text": "words"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": completion_tokens},
            },
        )

    args = settings(tmp_path, backend="trtllm")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        if error:
            with pytest.raises(ValueError, match=error):
                await load_trial.prepare(client, BASE, args)
            return
        await load_trial.prepare(client, BASE, args)

    workload = json.loads((args.out / "workload.json").read_text())
    assert "return_token_ids" not in seen[0]
    assert workload["token_pool"] == list(load_trial.FIXED_POOL)
    assert workload["token_pool_source"] == "fixed"


@pytest.mark.parametrize(
    ("choice", "models", "named"),
    [
        (GENERATED, 2, "single served model"),
        ({**GENERATED, "token_ids": [1] * 31}, 1, "32 identified"),
        ({**GENERATED, "token_ids": [1] * 32}, 1, "diverse"),
    ],
    ids=["two-models", "short", "one-token"],
)
@pytest.mark.anyio
async def test_prepare_refuses_a_router_it_cannot_seed_from(tmp_path, choice, models, named):
    async with httpx.AsyncClient(transport=seeding(choice, models)) as client:
        with pytest.raises(ValueError, match=named):
            await load_trial.prepare(client, BASE, settings(tmp_path))


@pytest.mark.parametrize(
    "argv",
    [
        ["run", "--base", BASE, "--out", "o"],
        ["prepare", "--base", BASE, "--out", "o", "--rate", "0"],
        ["prepare", "--base", BASE, "--out", "o", "--attainment", "1.5"],
        ["prepare", "--base", BASE, "--out", "o", "--prefix-tokens", "9000"],
        ["prepare", "--base", BASE, "--out", "o", "--prefix-tokens", "4"],
        ["prepare", "--base", BASE, "--out", "o", "--families", "-1", "--prefix-tokens", "4"],
        ["prepare", "--base", "http://user:pw@router", "--out", "o"],
        ["prepare", "--base", BASE, "--state-base", "ftp://x", "--out", "o"],
        ["prepare", "--base", BASE, "--state-base", BASE, "--state-socket", "s", "--out", "o"],
        ["prepare", "--base", BASE, "--out", "o", "--api-key-env", "NARWHAL_TEST_UNSET_KEY"],
        ["prepare", "--base", BASE, "--out", "o", "--router-token-env", "NARWHAL_TEST_UNSET_KEY"],
    ],
    ids=[
        "no-workload",
        "rate",
        "attainment",
        "prefix-length",
        "prefix-alone",
        "families",
        "credentials",
        "state-base",
        "two-state-sources",
        "unset-key",
        "unset-router-token",
    ],
)
def test_main_rejects_settings_with_a_usage_error(tmp_path, monkeypatch, capsys, argv):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("NARWHAL_TEST_UNSET_KEY", raising=False)

    with pytest.raises(SystemExit) as excinfo:
        load_trial.main(argv)

    assert excinfo.value.code == 2
    assert not (tmp_path / "o").exists()


def test_main_blocks_on_an_existing_output_directory(tmp_path, capsys):
    status = load_trial.main(["prepare", "--base", BASE, "--out", str(tmp_path)])

    assert status == 1
    assert f"Retain {tmp_path}" in capsys.readouterr().err
