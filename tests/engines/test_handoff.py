"""Tests for handoff descriptors and the sequential and concurrent handoff legs."""

from __future__ import annotations

import asyncio
import json

import pytest

from narwhal.backends.sglang.connector import MooncakeConnector
from narwhal.backends.vllm.connector import NixlConnector
from narwhal.backends.vllm.dialect import VllmDialect
from narwhal.engines.connector import PrefillResult
from narwhal.engines.handoff import HandoffLegs

PARAMS = {"remote_engine_id": "p0", "remote_block_ids": [1]}


def result(descriptor: object = PARAMS, connector: str = "nixl") -> PrefillResult:
    """Prefill result with a descriptor."""
    return PrefillResult(connector, "http://p0", "/v1/completions", "r1", json.dumps(descriptor))


class Discarding(NixlConnector):
    """NIXL connector that records each discarded result."""

    def __init__(self) -> None:
        self.discarded: list[PrefillResult] = []

    def discard(self, result: PrefillResult) -> None:
        """Record the discarded result."""
        self.discarded.append(result)


@pytest.mark.parametrize("descriptor", [{}, [1]], ids=["empty", "not-object"])
def test_prefill_result_parameters_must_be_a_nonempty_object(descriptor):
    with pytest.raises(ValueError, match="nonempty object"):
        result(descriptor).parameters()


def test_a_prefill_reply_without_handoff_parameters_is_rejected():
    with pytest.raises(ValueError, match="missing handoff parameters"):
        NixlConnector().prefill_result({}, url="http://p0", endpoint="/x", request_id=None)


@pytest.mark.parametrize(
    ("handoff", "endpoint"),
    [(PARAMS, "/v1/completions"), (result(connector="other"), "/v1/completions"), (result(), "/x")],
    ids=["untyped", "connector", "endpoint"],
)
def test_decode_refuses_a_handoff_from_another_connector_or_endpoint(handoff, endpoint):
    with pytest.raises(ValueError, match=r"handoff|typed result"):
        NixlConnector().decode_body({}, result=handoff, url="http://d0", endpoint=endpoint)


@pytest.mark.anyio
async def test_sequential_legs_run_the_prefill_first_and_discard_its_result_once():
    kv = Discarding()
    prefilled = result()

    async def leg(rendezvous):
        return prefilled

    legs = await HandoffLegs(kv).start(leg)
    legs.close()
    legs.close()

    assert (legs.task, legs.rendezvous, legs.parameters) == (None, None, PARAMS)
    assert legs.diagnostics()["remote_engine_id"] == "p0"
    assert json.loads(legs.descriptor_json) == PARAMS
    assert kv.discarded == [prefilled]
    assert legs.first_token_bound(2.0) == 2.0


def test_the_prefill_leg_takes_one_token_without_the_fields_prefill_refuses():
    body = {"prompt": "p", "max_tokens": 9, "stream": True, "n": 2, "min_tokens": 3}

    leg = HandoffLegs(NixlConnector()).prefill_body(body, VllmDialect())

    assert leg == {
        "prompt": "p",
        "max_tokens": 1,
        "stream": False,
        "kv_transfer_params": {"do_remote_decode": True},
    }


@pytest.mark.anyio
async def test_concurrent_legs_share_a_rendezvous_and_bound_the_first_token_wait():
    legs = HandoffLegs(MooncakeConnector(), {"bootstrap": {"bootstrap_host": "10.0.0.1"}})
    seen = []

    async def leg(rendezvous):
        seen.append(rendezvous)

    await legs.start(leg)
    await legs.settle(cancel=False)
    decode = legs.decode_body({"max_completion_tokens": 4}, url="http://d0", endpoint="/x")

    assert seen == [legs.rendezvous]
    assert legs.rendezvous["bootstrap_host"] == "10.0.0.1"
    assert decode["bootstrap_room"] == legs.rendezvous["bootstrap_room"]
    assert (decode["max_tokens"], decode["stream"]) == (4, True)
    assert json.loads(legs.descriptor_json) == legs.rendezvous
    assert (legs.first_token_bound(None), legs.first_token_bound(5.0)) == (30.0, 5.0)


@pytest.mark.anyio
async def test_a_failed_concurrent_prefill_reports_its_error():
    async def leg(rendezvous):
        raise RuntimeError("prefill down")

    legs = await HandoffLegs(MooncakeConnector()).start(leg)

    assert legs.failure() is None
    assert isinstance(await legs.settle(cancel=False), RuntimeError)
    assert isinstance(legs.failure(), RuntimeError)


@pytest.mark.anyio
async def test_settle_cancels_a_concurrent_prefill_that_is_still_running():
    async def leg(rendezvous):
        await asyncio.Event().wait()

    legs = await HandoffLegs(MooncakeConnector()).start(leg)

    assert await legs.settle(cancel=True) is None
    assert (legs.task.cancelled(), legs.failure()) == (True, None)


@pytest.mark.parametrize(
    ("limits", "max_tokens"),
    [
        ({"max_completion_tokens": None, "max_tokens": 4}, 4),
        ({"max_completion_tokens": 0, "max_tokens": 4}, 4),
        ({"max_completion_tokens": 2, "max_tokens": 4}, 2),
        ({"max_completion_tokens": -5}, -5),
    ],
    ids=["null", "zero", "set", "negative"],
)
def test_the_sglang_decode_leg_takes_the_limit_that_is_set(limits, max_tokens):
    leg = HandoffLegs(MooncakeConnector()).decode_body(limits, url="http://d0", endpoint="/x")

    assert leg["max_tokens"] == max_tokens
    assert "max_completion_tokens" not in leg
