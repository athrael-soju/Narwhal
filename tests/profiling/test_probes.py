"""Tests for the engine queries, the prefill, decode and warm probes, and the paired transport."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from narwhal.backends import load as load_backend
from narwhal.profiling.model import Profile
from narwhal.profiling.probe import decode
from narwhal.profiling.probe.decode import (
    DecodeEngineError,
    decode_cells,
    pass_levels,
    probe_decode,
    share_cohort,
    stream_kv_tokens,
)
from narwhal.profiling.probe.engine import (
    cache_block_tokens,
    count_tokens,
    engine_context_limit,
    kv_capacity,
    make_prompt,
    prefix_cache_hits,
)
from narwhal.profiling.probe.fleet import attested_limits, pool_size
from narwhal.profiling.probe.instance import queue_samples
from narwhal.profiling.probe.pairing import PairedTransport
from narwhal.profiling.probe.prefill import probe_prefill, probe_prefill_queue
from narwhal.profiling.probe.prime import prime_engine
from narwhal.profiling.probe.sweep import PREFILL_QUEUE_PROMPTS, Sweep, queue_lengths
from narwhal.profiling.probe.warm import apply_cached_fit, probe_cached_prefill
from narwhal.types import Role

from .conftest import measured

VLLM = load_backend("vllm")
URL = "http://e0:8000"


@pytest.fixture
async def client(engines):
    """HTTP client served by the fake engines."""
    async with httpx.AsyncClient(transport=engines.transport) as opened:
        yield opened


def answer(status: int = 200, **body):
    """HTTP client that answers every request with one response."""
    response = (
        httpx.Response(status, content=body["raw"])
        if "raw" in body
        else httpx.Response(status, json=body.get("json", body))
    )
    return httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response))


@pytest.mark.anyio
async def test_metric_probes_read_the_engine_metrics(engines, client):
    engine = engines["e0"]
    engine.kv_capacity, engine.block_size, engine.prefix_cache, engine.hits = 4096, 16, True, 7

    assert await kv_capacity(client, URL, VLLM.metrics) == 4096
    assert await cache_block_tokens(client, URL, VLLM.metrics) == 16
    assert await prefix_cache_hits(client, URL, VLLM.metrics) == 7


@pytest.mark.anyio
async def test_metric_probes_read_none_from_failed_metrics(engines, client):
    engines["e0"].statuses["/metrics"] = 500
    assert await kv_capacity(client, URL, VLLM.metrics) is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status", "body", "message"),
    [
        (500, {"json": {}}, "tokenize probe failed on http://e0:8000 \\(500\\)"),
        (200, {"raw": b"{"}, "tokenize probe returned no count"),
        (200, {"json": [1]}, "invalid response"),
        (200, {"json": {"tokens": []}}, "returned no count"),
        (200, {"json": {"count": 0}}, "counted 0 tokens"),
    ],
    ids=["status", "not-json", "not-an-object", "no-count", "zero"],
)
async def test_count_tokens_rejects_an_unusable_answer(status, body, message):
    async with answer(status, **body) as engine:
        with pytest.raises(RuntimeError, match=message):
            await count_tokens(engine, URL, "m", "hello", VLLM.dialect)


@pytest.mark.anyio
async def test_count_tokens_names_an_unreachable_engine():
    def refuse(request):
        raise httpx.ConnectError("refused", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as engine:
        with pytest.raises(RuntimeError, match="tokenize probe failed on http://e0:8000"):
            await count_tokens(engine, URL, "m", "hello", VLLM.dialect)


@pytest.mark.anyio
async def test_context_limit_comes_from_the_tokenize_route(engines, client):
    engines["e0"].max_model_len = 2048
    assert await engine_context_limit(client, URL, "m", VLLM.dialect) == 2048


SERVER_INFO = {"served_model_name": "m", "context_length": 4096, "max_req_input_len": 4090}


@pytest.mark.anyio
async def test_context_limit_comes_from_the_sglang_server_info():
    async with answer(json=SERVER_INFO) as engine:
        limit = await engine_context_limit(engine, URL, "m", load_backend("sglang").dialect)
    assert limit == 4090


@pytest.mark.anyio
async def test_context_limit_rejects_server_info_for_another_model():
    async with answer(json=SERVER_INFO | {"served_model_name": "other"}) as engine:
        with pytest.raises(RuntimeError, match="no valid max_model_len for m"):
            await engine_context_limit(engine, URL, "m", load_backend("sglang").dialect)


@pytest.mark.anyio
async def test_context_limit_comes_from_the_attested_trtllm_launch():
    launch = {"args": ["--max_seq_len", "8192"]}
    async with answer() as engine:
        limit = await engine_context_limit(
            engine, URL, "m", load_backend("trtllm").dialect, launch=launch
        )
    assert limit == 8192


@pytest.mark.anyio
@pytest.mark.parametrize("args", [["--max_seq_len=0"], []], ids=["zero", "absent"])
async def test_context_limit_rejects_a_launch_without_a_valid_flag(args):
    async with answer() as engine:
        with pytest.raises(RuntimeError, match="sets no valid --max_seq_len"):
            await engine_context_limit(
                engine, URL, "m", load_backend("trtllm").dialect, launch={"args": args}
            )


@pytest.mark.anyio
async def test_make_prompt_sizes_a_prompt_to_its_target(client):
    prompt, tokens = await make_prompt(client, URL, "m", 50, VLLM.dialect)
    assert tokens == 50
    assert prompt.split()[0] == "benchmark"


@pytest.mark.anyio
async def test_make_prompt_cuts_a_prompt_to_its_input_bound(client):
    prompt, tokens = await make_prompt(
        client, URL, "m", 10, VLLM.dialect, prefix="cached prefix ", max_input_tokens=10
    )
    assert tokens <= 10
    assert prompt.startswith("cached prefix ")


@pytest.mark.anyio
async def test_make_prompt_rejects_a_prefix_beyond_the_input_bound(client):
    with pytest.raises(RuntimeError, match="prompt prefix requires"):
        await make_prompt(
            client, URL, "m", 2, VLLM.dialect, prefix="a b c d e ", max_input_tokens=2
        )


@pytest.mark.anyio
async def test_make_prompt_rejects_an_input_bound_below_one(client):
    with pytest.raises(ValueError, match="max_input_tokens must be positive"):
        await make_prompt(client, URL, "m", 2, VLLM.dialect, max_input_tokens=0)


@pytest.mark.anyio
async def test_prefill_probe_times_each_length_in_every_pass(client):
    samples = await probe_prefill(client, URL, "m", VLLM.dialect, (10, 20, 30), 3)
    assert sorted(n for n, _ in samples) == [10.0] * 3 + [20.0] * 3 + [30.0] * 3


@pytest.mark.anyio
async def test_prefill_queue_probe_sends_each_burst_prompt_once(engines, client):
    samples = await probe_prefill_queue(client, URL, "m", VLLM.dialect, (10, 40), 4, 2)

    assert [count for count, _, _ in samples] == [4] * 4
    assert [n for _, n, _ in samples] == pytest.approx([10, 10, 40, 40], abs=1)
    prompts = [
        json.loads(request.content)["prompt"]
        for request in engines["e0"].requests
        if request.url.path == "/v1/completions"
    ]
    assert len(prompts) == len(set(prompts)) == 16


@pytest.mark.anyio
async def test_failed_burst_prompt_cancels_others(engines):
    cancelled = []

    async def handle(request):
        if request.url.path == "/tokenize":
            return await engines["e0"].handle(request)
        if json.loads(request.content)["prompt"].startswith("burst 10.0.0:"):
            return httpx.Response(500, text="failed")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(request)
            raise
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as engine:
        with pytest.raises(ExceptionGroup):
            await probe_prefill_queue(engine, URL, "m", VLLM.dialect, (10,), 4, 1)

    assert len(cancelled) == 3


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("hits", "fails", "lengths", "measured"),
    [
        pytest.param(0, False, (10, 20), True, id="cold"),
        pytest.param(None, False, (10, 20), True, id="no-hit-counter"),
        pytest.param(12, False, (10, 20), False, id="cache-hits"),
        pytest.param(0, True, (10, 20), False, id="failed-prompt"),
        pytest.param(0, False, (), False, id="no-length-fits-the-kv-cache"),
    ],
)
async def test_queue_samples_dropped_on_failure_or_cache_hit(
    engines, client, hits, fails, lengths, measured
):
    if fails:
        engines["e0"].statuses["/v1/completions"] = 500

    async def cold() -> int | None:
        return hits

    sweep = Sweep(prefill_lens=(10, 20, 80), prefill_repeats=1)
    samples = await queue_samples(client, URL, "m", VLLM.dialect, sweep, 3.8, None, cold, lengths)

    assert (samples is not None) is measured


@pytest.mark.parametrize(
    ("lens", "kv_tokens", "lengths"),
    [
        pytest.param((1024, 2048, 4096, 8192), 100_000, (1024, 4096), id="four-times-fits"),
        pytest.param((1024, 8192), 1_000_000, (1024,), id="nothing-within-four-times"),
        pytest.param((1024, 2048, 4096), 40_000, (1024, 2048), id="longest-that-fits"),
        pytest.param((1024, 2048, 4096), 20_000, (1024,), id="only-the-shortest-fits"),
        pytest.param((1024, 2048, 4096), 10_000, (), id="nothing-fits"),
        pytest.param((1024, 2048, 4096), None, (1024,), id="unknown-capacity"),
    ],
)
def test_queue_bursts_fit_kv_cache_and_span(lens, kv_tokens, lengths):
    assert queue_lengths(Sweep(prefill_lens=lens), kv_tokens, 16) == lengths


def test_profiling_pool_fits_prefill_queue_burst():
    sweep = Sweep(decode_concurrency=(1, 2))

    assert pool_size(sweep, 1, 1, paired=False) >= PREFILL_QUEUE_PROMPTS


@pytest.mark.anyio
async def test_prefill_probe_rejects_a_prompt_beyond_the_context(client):
    with pytest.raises(ValueError, match="choose shorter --prefill-lens"):
        await probe_prefill(client, URL, "m", VLLM.dialect, (10, 20, 30), 3, max_model_len=20)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "usage",
    [{"prompt_tokens": 9, "completion_tokens": 1}, {"prompt_tokens": 10, "completion_tokens": 2}],
    ids=["prompt", "output"],
)
async def test_prefill_probe_requires_exact_token_usage(engines, usage):
    async def handle(request):
        if request.url.path == "/tokenize":
            return await engines["e0"].handle(request)
        choice = {"text": "x", "finish_reason": "length"}
        return httpx.Response(200, json={"choices": [choice], "usage": usage})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as engine:
        with pytest.raises(RuntimeError, match="exact token usage"):
            await probe_prefill(engine, URL, "m", VLLM.dialect, (10,), 1)


@pytest.mark.anyio
async def test_a_failed_warm_up_request_stops_the_sweep(engines, client):
    engines["e0"].statuses["/v1/completions"] = 503
    with pytest.raises(RuntimeError, match="warm-up request failed on http://e0:8000 \\(503\\)"):
        await prime_engine(client, URL, "m", VLLM.dialect, 2, 10, 4)


@pytest.mark.anyio
async def test_decode_probe_measures_each_cohort_that_fits_the_kv_cache(client):
    skipped: list[dict] = []

    samples = await probe_decode(
        client,
        URL,
        "m",
        VLLM.dialect,
        (1, 2, 4),
        6,
        input_lens=(50, 200),
        kv_capacity_tokens=700,
        skipped=skipped,
    )

    assert [round(requests) for requests, _, _ in samples] == [1, 2, 4, 1, 2]
    assert [(row["input_tokens"], row["concurrency"]) for row in skipped] == [(200, 4)]


@pytest.mark.anyio
async def test_decode_probe_rejects_a_kv_cache_with_room_for_one_length(client):
    with pytest.raises(ValueError, match="fit two decode concurrency points"):
        await probe_decode(
            client, URL, "m", VLLM.dialect, (1, 2), 6, input_lens=(50, 400), kv_capacity_tokens=500
        )


def sse(*events) -> bytes:
    """SSE body of the events."""
    lines = [f"data: {e if isinstance(e, str) else json.dumps(e)}\n\n" for e in events]
    return "".join(lines).encode()


def token(index, finish=None, **extra):
    """Stream event that carries one output token."""
    return {"choices": [{"text": "x", "token_ids": [index], "finish_reason": finish, **extra}]}


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("body", "error", "message"),
    [
        (sse("{bad"), RuntimeError, "malformed SSE"),
        (sse({"error": "overloaded"}), DecodeEngineError, "returned an error"),
        (sse(token(0, "stop"), "[DONE]"), RuntimeError, "stopped before its forced token limit"),
        (sse(token(0, "length"), "[DONE]"), RuntimeError, "invalid terminal token count"),
        (sse({"choices": [{"text": "x"}, {"text": "y"}]}), RuntimeError, "invalid choices"),
        (sse({"choices": [{"text": "x"}]}), RuntimeError, "lacks exact token IDs"),
        (sse(token(0), token(1)), RuntimeError, "decode probe incomplete"),
        (sse(*[token(i) for i in range(4)]), RuntimeError, "exceeded its forced token limit"),
    ],
    ids=["malformed", "error", "stop", "short", "choices", "no-ids", "no-done", "too-long"],
)
async def test_decode_probe_rejects_a_broken_stream(engines, client, body, error, message):
    engines["e0"].stream_body = body
    with pytest.raises(error, match=message):
        await probe_decode(client, URL, "m", VLLM.dialect, (1, 2), 3, input_lens=(5, 10))


@pytest.mark.anyio
async def test_decode_probe_reruns_a_refused_cohort_then_fails(engines, client):
    engines["e0"].statuses["/v1/completions"] = 503
    with pytest.raises(DecodeEngineError, match="decode probe failed on http://e0:8000 \\(503\\)"):
        await probe_decode(client, URL, "m", VLLM.dialect, (1, 2), 3, input_lens=(5, 10))
    streams = [r for r in engines["e0"].requests if r.url.path == "/v1/completions"]
    assert len(streams) == 3


@pytest.mark.anyio
async def test_a_cohort_that_never_decodes_together_names_the_sequence_limit(client, monkeypatch):
    async def apart(client, url, model, prompt, input_len, c, tokens, dialect):
        return ([(0.01, 0.0, 0.0)] * 2 * c if c == 1 else []), {}

    monkeypatch.setattr(decode, "_retried_cohort", apart)

    cohort = r"got 0, need 4, isl=5, c=2.*pass --limits with the max_num_seqs"
    with pytest.raises(RuntimeError, match=cohort):
        await probe_decode(client, URL, "m", VLLM.dialect, (1, 2), 3, input_lens=(5, 10))


def staggered_beyond(cohort: int, length: int | None = None):
    """Decode cohorts that overlap, except those of `cohort` or more streams at `length`.

    Those cohorts start staggered, at any length when `length` is None.
    """

    async def run(client, url, model, prompt, input_len, c, tokens, dialect):
        if c < cohort or (length is not None and input_len != length):
            return [(float(c), float(c * input_len), 0.01)] * 2 * c, {}
        return [], {"first_at": 0.0, "last_join_at": 2.0, "left_at": 1.0}

    return run


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("max_model_len", "kv_capacity_tokens", "max_num_seqs", "reason"),
    [
        (1000, 270, None, "pass --limits with the max_num_seqs"),
        (70, 10_000, 4, "overlaps only after about 54 output tokens, more than the 20 that fit"),
    ],
    ids=["kv-cache", "context"],
)
async def test_decode_probe_drops_cohort_overlapping_past_kv_or_context(
    client, monkeypatch, max_model_len, kv_capacity_tokens, max_num_seqs, reason
):
    monkeypatch.setattr(decode, "_retried_cohort", staggered_beyond(4))
    skipped: list[dict] = []

    samples = await probe_decode(
        client, URL, "m", VLLM.dialect, (1, 2, 4), 6, input_lens=(50, 60),
        max_model_len=max_model_len, kv_capacity_tokens=kv_capacity_tokens,
        max_num_seqs=max_num_seqs, skipped=skipped,
    )  # fmt: skip

    assert [requests for requests, _, _ in samples] == [1, 2, 1, 2]
    assert [(row["input_tokens"], row["concurrency"]) for row in skipped] == [(50, 4), (60, 4)]
    assert reason in skipped[0]["reason"]


@pytest.mark.anyio
@pytest.mark.parametrize("concurrency", [(1, 2, 4), (1, 4)], ids=["three-points", "two-points"])
async def test_decode_probe_names_limits_for_overlap_past_context(client, monkeypatch, concurrency):
    monkeypatch.setattr(decode, "_retried_cohort", staggered_beyond(3))

    cohort = r"c=4, tokens=18; no interval had all 4 streams decoding.*pass --limits"
    with pytest.raises(RuntimeError, match=cohort):
        await probe_decode(
            client, URL, "m", VLLM.dialect, concurrency, 6, input_lens=(50, 60), max_model_len=70
        )


@pytest.mark.anyio
async def test_decode_probe_stops_when_retries_leave_cohort_apart(client, monkeypatch):
    monkeypatch.setattr(decode, "_retried_cohort", staggered_beyond(2))

    with pytest.raises(RuntimeError, match=r"c=2, tokens=162.*pass --limits"):
        await probe_decode(
            client, URL, "m", VLLM.dialect, (1, 2), 6, input_lens=(50, 60), max_model_len=1000
        )


@pytest.mark.anyio
async def test_decode_probe_rejects_one_length_left_by_overlap_drops(client, monkeypatch):
    monkeypatch.setattr(decode, "_retried_cohort", staggered_beyond(2, length=60))

    with pytest.raises(ValueError, match="fewer than two decode input lengths after dropping c=2"):
        await probe_decode(
            client, URL, "m", VLLM.dialect, (1, 2), 6, input_lens=(50, 60),
            max_model_len=70, max_num_seqs=2,
        )  # fmt: skip


@pytest.mark.parametrize(
    ("capacity", "cells"),
    [(None, (1, 2, 8)), (10_000, (1, 2, 8)), (900, (1, 2, 6)), (150, ())],
    ids=["unknown", "all", "largest-fit", "too-few"],
)
def test_decode_cells_keep_the_cohorts_that_fit_the_kv_cache(capacity, cells):
    assert decode_cells(100, (1, 2, 8), 20, capacity) == cells


def test_stream_kv_tokens_round_up_to_whole_blocks_and_reserved_tokens():
    assert stream_kv_tokens(100, 20, None, 0) == 120
    assert stream_kv_tokens(100, 20, 16, 0) == 128
    assert stream_kv_tokens(100, 20, None, 64) == 164


def test_pass_levels_scale_each_pass_by_its_median_ratio():
    gaps = {(1, 1): [1.0, 2.0], (1, 2): [2.0, 4.0], (2, 1): [3.0, 6.0]}
    assert pass_levels(gaps) == pytest.approx([2 / 3, 4 / 3])
    assert pass_levels({(1, 1): [1.0, 2.0]}) == [1.0, 1.0]


def test_pass_levels_require_one_gap_per_pass_in_every_cell():
    with pytest.raises(ValueError, match="one gap from each pass"):
        pass_levels({(1, 1): [1.0], (1, 2): [1.0, 2.0]})


def test_share_cohort_halves_the_measured_decode_domain():
    profile = Profile(**measured(decode_max_requests=8, decode_min_kv_tokens=100))
    assert share_cohort(profile) == (4, 3131, 3131)
    assert share_cohort(profile, max_model_len=1000) == (4, 500, 500)


def test_share_cohort_rejects_streams_shorter_than_six_tokens():
    profile = Profile(**measured(decode_min_kv_tokens=10, decode_max_kv_tokens=20))
    with pytest.raises(ValueError, match=r"e0: .*needs at least 6"):
        share_cohort(profile)


WARM = Sweep(cached_prefix_lens=(20, 40), cached_suffix_lens=(5, 10, 15), cached_repeats=1)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("cache", "limit", "reason"),
    [
        (False, None, "hit counter became unreadable"),
        (True, 20, "every warm case exceeds the engine context"),
    ],
    ids=["no-counter", "no-room"],
)
async def test_warm_probe_reports_why_it_measured_no_case(engines, client, cache, limit, reason):
    engines["e0"].prefix_cache = cache

    samples, found = await probe_cached_prefill(
        client, URL, "m", WARM, VLLM.dialect, metrics=VLLM.metrics, max_model_len=limit
    )

    assert samples == []
    assert reason in found


@pytest.mark.anyio
async def test_warm_probe_pads_the_primer_past_a_block_boundary(engines, client):
    engines["e0"].prefix_cache = True

    samples, reason = await probe_cached_prefill(
        client, URL, "m", WARM, VLLM.dialect, metrics=VLLM.metrics, block_tokens=21
    )

    assert reason is None
    assert {s["prefix_tokens"] for s in samples if s["state"] == "warm"} == {22, 41}


def test_apply_cached_fit_rejects_an_unknown_sample_state():
    sample = {"target_prefix": 1, "target_suffix": 1, "state": "hot"}
    with pytest.raises(ValueError, match="state 'hot' is unknown"):
        apply_cached_fit(Profile(**measured()), [sample])


@pytest.mark.anyio
async def test_paired_transport_sends_each_leg_to_its_engine():
    sent: list[httpx.Request] = []

    async def done():
        yield b"data: [DONE]\n\n"

    def handle(request):
        sent.append(request)
        return httpx.Response(200, content=done())

    sglang = load_backend("sglang")
    pairing = PairedTransport(
        httpx.MockTransport(handle), sglang.connector("mooncake"), sglang.dialect
    )
    pairing.pair(
        "http://e0:8000", Role.PREFILL, "http://e1:8000", {"bootstrap": {"bootstrap_port": 8998}}
    )
    async with httpx.AsyncClient(transport=pairing) as paired:
        await paired.post("http://e0:8000/v1/completions", json={"prompt": "hi", "max_tokens": 1})
        await paired.get("http://e0:8000/health")
        pairing.unpair("http://e0:8000")
        await paired.post("http://e0:8000/v1/completions", json={"prompt": "hi"})

    posts = [request for request in sent if request.method == "POST"]
    legs = {request.url.host: json.loads(request.content) for request in posts[:2]}
    assert legs["e0"]["bootstrap_port"] == legs["e1"]["bootstrap_port"] == 8998
    assert legs["e0"]["bootstrap_room"] == legs["e1"]["bootstrap_room"]
    assert legs["e1"]["stream"] is True
    assert [request.url.host for request in sent[2:]] == ["e0", "e0"]


def test_attested_limits_bound_every_listed_engine():
    launches = {iid: {"args": ["--max-num-seqs", "2"]} for iid in ("e0", "e1")}

    limits = attested_limits({"e0": 4, "e1": 4}, launches, VLLM.identity)

    assert limits == {"e0": 2, "e1": 2}
