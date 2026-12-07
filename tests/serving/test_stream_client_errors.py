"""Tests for engine rejections of the client request that arrive after a stream starts."""

from __future__ import annotations

import json

import pytest

from narwhal.serving.policy import ServingPolicy

from .conftest import chunk, sse

pytestmark = pytest.mark.anyio

PROMPT = {"prompt": "hi", "max_tokens": 4, "stream": True}


@pytest.mark.parametrize(
    "error",
    [
        {"error": {"message": "temperature must be at least 0", "code": 400}},
        {"error": {"message": "payload too large", "code": 413}},
        {"error": {"message": "top_p must be at most 1", "code": 422}},
    ],
    ids=["400", "413", "422"],
)
async def test_a_client_error_after_output_keeps_the_stream_failure_record(
    build, connect, make_config, engines, journal, error
):
    serving = ServingPolicy(retry_base_s=0.001, retry_cap_s=0.001, max_attempts=1)
    client = await connect(build(make_config(serving=serving)))
    engines.queue("d0", (200, sse(chunk("a", 1), error)))

    response = await client.post("/v1/completions", json=PROMPT)

    assert response.status_code == 200
    payloads = [line.removeprefix("data: ") for line in response.text.split("\n\n") if line]
    first, last = (json.loads(payload) for payload in payloads)
    assert first["choices"][0]["text"] == "a"
    assert last["error"] == {
        "message": "Upstream request failed",
        "type": "decode",
        "code": "failed",
    }
    [row] = journal()
    assert (row["terminal"], row["status"]) == ("failed", 200)
    assert (row["error_type"], row["error_code"]) == ("decode", "failed")
