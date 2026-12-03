"""Tests for the handoff connectors of each backend."""

from __future__ import annotations

import asyncio

import pytest

from narwhal.backends import load
from narwhal.backends.llamacpp.connector import SlotFileConnector
from narwhal.engines.connector import HandoffStepError, PrefillResult

PRODUCER = "http://p0:8000"
CONSUMER = "http://d0:8000"
ENDPOINT = "/v1/completions"
NIXL_PARAMS = {"remote_engine_id": "engine-a", "remote_block_ids": [0, 1, 2]}


def nixl():
    """NIXL connector of the vLLM backend."""
    return load("vllm").connector("nixl")


def transceiver():
    """UCX transceiver connector of the TensorRT-LLM backend."""
    return load("trtllm").connector("ucx")


def slot_file():
    """New slot file connector."""
    return SlotFileConnector()


def nixl_reply(**params):
    """Prefill reply with NIXL transfer parameters."""
    return {"kv_transfer_params": {**NIXL_PARAMS, **params}}


def prefill(connector, payload):
    """Prefill result of a connector for a reply from the producer."""
    return connector.prefill_result(payload, url=PRODUCER, endpoint=ENDPOINT, request_id="r")


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"choices": [{"kv_transfer_params": NIXL_PARAMS}]}, id="choice"),
        pytest.param({"choices": [], "kv_transfer_params": NIXL_PARAMS}, id="top-level"),
        pytest.param(nixl_reply(remote_block_ids=[[0], [1]]), id="grouped"),
    ],
)
def test_nixl_prefill_result_carries_the_producers_transfer_parameters(payload):
    result = prefill(nixl(), payload)

    assert result.parameters()["remote_engine_id"] == "engine-a"
    assert (result.connector, result.producer_url) == ("nixl", PRODUCER)


@pytest.mark.parametrize(
    ("payload", "problem"),
    [
        pytest.param([], "prefill response", id="not-an-object"),
        pytest.param({"choices": ["text"]}, "choices", id="choice-not-object"),
        pytest.param({"kv_transfer_params": ["x"]}, "handoff parameters", id="params-not-object"),
        pytest.param(nixl_reply(remote_engine_id=None), "remote_engine_id", id="no-engine"),
        pytest.param(nixl_reply(remote_block_ids=[-1]), "remote_block_ids", id="negative"),
        pytest.param(nixl_reply(remote_block_ids=[True]), "remote_block_ids", id="bool"),
        pytest.param({"choices": [{}]}, "missing handoff parameters", id="no-params"),
    ],
)
def test_nixl_prefill_result_rejects_malformed_transfer_parameters(payload, problem):
    with pytest.raises(ValueError, match=problem):
        prefill(nixl(), payload)


def test_nixl_prefill_body_asks_the_producer_for_a_remote_decode():
    body = nixl().prefill_body({"prompt": "hi"}, None)

    assert body == {"prompt": "hi", "kv_transfer_params": {"do_remote_decode": True}}


@pytest.mark.parametrize(("url", "attached"), [(CONSUMER, NIXL_PARAMS), (PRODUCER, None)])
def test_nixl_decode_body_attaches_the_handoff_on_another_engine_only(url, attached):
    connector = nixl()
    result = prefill(connector, {"kv_transfer_params": NIXL_PARAMS})
    body = {"prompt": "hi", "kv_transfer_params": {"client": "value"}}

    leg = connector.decode_body(body, result=result, url=url, endpoint=ENDPOINT)

    assert leg["stream"] is True
    assert leg.get("kv_transfer_params") == attached


@pytest.mark.parametrize(
    ("connector", "endpoint"),
    [("sglang", ENDPOINT), ("nixl", "/v1/chat/completions")],
    ids=["other-connector", "other-endpoint"],
)
def test_decode_body_refuses_a_handoff_from_another_connector_or_endpoint(connector, endpoint):
    result = PrefillResult(connector, PRODUCER, endpoint, None, '{"remote_engine_id": "e"}')

    with pytest.raises(ValueError, match="connector or endpoint"):
        nixl().decode_body({}, result=result, url=CONSUMER, endpoint=ENDPOINT)


@pytest.mark.parametrize(
    ("backend", "connector", "lease", "bound"),
    [("vllm", "nixl", 30, 25.0), ("trtllm", "ucx", 60, 50.0), ("sglang", "mooncake", 30, 30.0),
     ("llamacpp", "slot-file", 30, 30.0)],
)  # fmt: skip
def test_handoff_bound_follows_the_producer_lease(backend, connector, lease, bound):
    assert load(backend).connector(connector).handoff_bound(lease) == bound


def test_mooncake_rendezvous_keeps_the_producers_bootstrap_and_draws_a_room():
    connector = load("sglang").connector("mooncake")
    producer = {"bootstrap": {"bootstrap_host": "10.0.0.1", "bootstrap_port": 8998}}

    first, second = connector.rendezvous(producer), connector.rendezvous(producer)

    assert first["bootstrap_host"] == "10.0.0.1"
    assert first["bootstrap_port"] == 8998
    assert 0 <= first["bootstrap_room"] < 2**63
    assert first["bootstrap_room"] != second["bootstrap_room"]


def test_mooncake_legs_carry_the_rendezvous_and_decode_honours_the_output_limit():
    connector = load("sglang").connector("mooncake")
    rendezvous = {"bootstrap_room": 7}
    body = {"prompt": "hi", "max_completion_tokens": 9}

    prefill = connector.prefill_body(body, rendezvous)
    decode = connector.decode_body(body, rendezvous=rendezvous)

    assert prefill == {**body, "bootstrap_room": 7}
    assert decode == {"prompt": "hi", "max_tokens": 9, "bootstrap_room": 7, "stream": True}


@pytest.mark.parametrize(("limit", "bound"), [(None, 30.0), (5.0, 5.0), (90.0, 30.0)])
def test_mooncake_first_token_bound_stays_within_the_bootstrap_timeout(limit, bound):
    assert load("sglang").connector("mooncake").first_token_bound(limit) == bound


def test_transceiver_prefill_asks_for_a_context_only_leg_with_a_positive_id():
    params = transceiver().prefill_params()["disaggregated_params"]

    assert params["request_type"] == "context_only"
    assert 1 <= params["disagg_request_id"] < 2**63


def context_reply(**exported):
    """Context-only reply of a TensorRT-LLM engine."""
    params = {"ctx_request_id": 11, "first_gen_tokens": [5], **exported}
    return {"choices": [{"disaggregated_params": params}], "prompt_token_ids": [1, 2, 3]}


@pytest.mark.parametrize(
    ("body", "prompt_field"),
    [({"prompt": "hi"}, "prompt"), ({"messages": []}, "prompt_token_ids")],
    ids=["completion", "chat"],
)
def test_transceiver_generation_leg_continues_from_the_context_legs_prompt(body, prompt_field):
    connector = transceiver()
    result = prefill(connector, context_reply())

    leg = connector.decode_body(body, result=result, url=CONSUMER, endpoint=ENDPOINT)

    assert leg[prompt_field] == [1, 2, 3]
    exported = {"ctx_request_id": 11, "first_gen_tokens": [5], "request_type": "generation_only"}
    assert leg["disaggregated_params"] == exported


def test_transceiver_decode_on_the_producer_computes_the_prompt_again():
    connector = transceiver()
    result = prefill(connector, context_reply())
    body = {"prompt": "hi", "disaggregated_params": {"client": 1}, "prompt_token_ids": [9]}

    leg = connector.decode_body(body, result=result, url=PRODUCER, endpoint=ENDPOINT)

    assert leg == {"prompt": "hi", "stream": True}


def test_transceiver_hands_over_a_recompute_marker_when_the_context_leg_finished():
    connector = transceiver()
    reply = {"choices": [{"finish_reason": "stop", "disaggregated_params": {}}]}

    result = prefill(connector, reply)
    leg = connector.decode_body({"prompt": "hi"}, result=result, url=CONSUMER, endpoint=ENDPOINT)

    assert result.parameters() == {"recompute": True}
    assert leg == {"prompt": "hi", "stream": True}


@pytest.mark.parametrize(
    ("reply", "problem"),
    [
        pytest.param({"choices": []}, "choices", id="no-choice"),
        pytest.param({"choices": [{"disaggregated_params": 3}]}, "object", id="params-not-object"),
        pytest.param(context_reply(ctx_request_id="11"), "ctx_request_id", id="string-id"),
        pytest.param(context_reply(first_gen_tokens=[]), "first_gen_tokens", id="no-first-token"),
        pytest.param(context_reply(encoded_opaque_state=1), "encoded_opaque_state", id="state"),
        pytest.param({**context_reply(), "prompt_token_ids": None}, "prompt_token", id="prompt"),
        pytest.param({"choices": [{}]}, "missing handoff parameters", id="nothing-exported"),
    ],
)  # fmt: skip
def test_transceiver_rejects_a_malformed_context_reply(reply, problem):
    with pytest.raises(ValueError, match=problem):
        prefill(transceiver(), reply)


def test_slot_file_legs_keep_prompt_caching_and_drop_a_client_slot():
    connector = slot_file()
    result = prefill(connector, {})

    body = connector.prefill_body({"prompt": "hi"}, None)
    leg = connector.decode_body(
        {"prompt": "hi", "id_slot": 3}, result=result, url=CONSUMER, endpoint=ENDPOINT
    )

    assert body["cache_prompt"] is True
    assert leg == {"prompt": "hi", "stream": True, "cache_prompt": True}
    assert connector.extract({"id_slot": {"x": 1}}) == {"x": 1}


@pytest.mark.anyio
async def test_slot_file_claim_reads_the_slot_count_once_and_reuses_a_freed_slot(engine_calls):
    connector = slot_file()

    first = await connector.claim(engine_calls, PRODUCER, "prefill")
    second = await connector.claim(engine_calls, PRODUCER, "decode")
    connector.release(PRODUCER, "prefill", first)
    third = await connector.claim(engine_calls, PRODUCER, "decode")

    assert (first, second, third) == ({"id_slot": 0}, {"id_slot": 1}, {"id_slot": 0})
    assert engine_calls.gets == [(PRODUCER, "/props")]


@pytest.mark.anyio
async def test_slot_file_claim_fails_when_the_engine_reports_no_slots(engine_calls):
    engine_calls.props = {"total_slots": 0}

    with pytest.raises(HandoffStepError, match="total_slots") as error:
        await slot_file().claim(engine_calls, PRODUCER, "prefill")

    assert error.value.status == 502


@pytest.mark.anyio
async def test_slot_file_claim_waits_for_a_slot_while_every_slot_is_in_use(engine_calls):
    connector = slot_file()
    seats = [await connector.claim(engine_calls, PRODUCER, "prefill") for _ in range(2)]

    waiting = asyncio.ensure_future(connector.claim(engine_calls, PRODUCER, "decode"))
    await asyncio.wait([waiting], timeout=0)
    assert not waiting.done()
    connector.release(PRODUCER, "prefill", seats[1])

    assert await waiting == {"id_slot": 1}


@pytest.mark.anyio
async def test_slot_file_cancelled_wait_leaves_the_released_slot_free(engine_calls):
    connector = slot_file()
    seats = [await connector.claim(engine_calls, PRODUCER, "prefill") for _ in range(2)]
    waiting = asyncio.ensure_future(connector.claim(engine_calls, PRODUCER, "decode"))
    await asyncio.wait([waiting], timeout=0)

    waiting.cancel()
    await asyncio.wait([waiting])
    connector.release(PRODUCER, "prefill", seats[0])

    assert await connector.claim(engine_calls, PRODUCER, "decode") == {"id_slot": 0}


async def export(connector, calls, seat=None):
    """Export slot 0 of the producer through a connector."""
    seat = seat or {"id_slot": 0}
    return await connector.export(calls, PRODUCER, seat, prefill(connector, {}), timeout_s=1.0)


@pytest.mark.anyio
async def test_slot_file_export_saves_the_slot_and_names_the_file(engine_calls):
    connector = slot_file()

    result = await export(connector, engine_calls, {"id_slot": 1})

    url, path, body = engine_calls.posts[0]
    assert (url, path) == (PRODUCER, "/slots/1?action=save")
    assert result.parameters() == {"filename": body["filename"], "file": 0, "tokens": 42}
    assert body["filename"].endswith("-0.bin")


@pytest.mark.anyio
async def test_slot_file_export_holds_each_file_until_its_handoff_is_discarded(engine_calls):
    connector = slot_file()
    seat = {"id_slot": 0}

    first = await export(connector, engine_calls, seat)
    second = await export(connector, engine_calls, seat)
    connector.discard(first)
    connector.discard(first)
    third = await export(connector, engine_calls, seat)

    files = [result.parameters()["file"] for result in (first, second, third)]
    assert files == [0, 1, 0]


@pytest.mark.anyio
async def test_slot_file_failed_export_frees_its_file_number(engine_calls):
    connector = slot_file()
    engine_calls.failure = HandoffStepError(500, "disk full")

    with pytest.raises(HandoffStepError):
        await export(connector, engine_calls)
    engine_calls.failure = None
    result = await export(connector, engine_calls)

    assert result.parameters()["file"] == 0


@pytest.mark.anyio
async def test_slot_file_restore_loads_the_saved_file_into_the_consumer_slot(engine_calls):
    connector = slot_file()
    result = await export(connector, engine_calls)

    await connector.restore(engine_calls, CONSUMER, {"id_slot": 1}, result, timeout_s=1.0)

    assert engine_calls.posts[1] == (
        CONSUMER,
        "/slots/1?action=restore",
        {"filename": result.parameters()["filename"]},
    )


@pytest.mark.anyio
async def test_slot_file_restore_refuses_a_handoff_with_no_saved_file(engine_calls):
    connector = slot_file()

    with pytest.raises(HandoffStepError, match="slot file"):
        await connector.restore(
            engine_calls, CONSUMER, {"id_slot": 0}, prefill(connector, {}), timeout_s=1
        )


@pytest.mark.anyio
async def test_slot_file_forgets_a_departed_engine_once_its_last_handoff_ends(engine_calls):
    connector = slot_file()
    seat = await connector.claim(engine_calls, PRODUCER, "prefill")
    result = await export(connector, engine_calls, seat)

    connector.forget(PRODUCER)
    connector.release(PRODUCER, "prefill", seat)
    await connector.claim(engine_calls, PRODUCER, "prefill")
    reads_while_held = len(engine_calls.gets)
    connector.discard(result)
    await connector.claim(engine_calls, PRODUCER, "prefill")

    assert reads_while_held == 1
    assert len(engine_calls.gets) == 2
