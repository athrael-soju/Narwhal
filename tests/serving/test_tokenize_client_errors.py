"""Tests for engine rejections of the tokenize request."""

import time

import pytest

from narwhal.engines.client import EngineError
from narwhal.serving.outcomes import client_rejection

URL = "http://10.0.0.5:8000"


@pytest.mark.parametrize(
    ("status", "detail", "expected"),
    [
        pytest.param(
            400,
            '{"error": {"message": "chat_template_kwargs must be an object"}}',
            "chat_template_kwargs must be an object",
            id="bad-request",
        ),
        pytest.param(413, '{"detail": "prompt is too long"}', "prompt is too long", id="too-large"),
        pytest.param(
            422, '{"message": "tools is not a list"}', "tools is not a list", id="unprocessable"
        ),
        pytest.param(502, "response has no valid token count", None, id="bad-gateway"),
        pytest.param(400, "kv_transfer_params is invalid", None, id="router-field"),
        pytest.param(400, "Request received without KV transfer params", None, id="spaced-field"),
        pytest.param(400, '{"message": "bad \\ud800 text"}', "bad ? text", id="surrogate"),
        pytest.param(
            400,
            '{"message": ' + "[" * 5000 + "]" * 5000 + "}",
            "The engine rejected the request",
            id="nested",
        ),
        pytest.param(
            400,
            "[" * 200_000,
            "The engine rejected the request",
            id="nested-too-deep-to-parse",
        ),
        pytest.param(
            400,
            '["1 error for Request\\nkv_transfer_params", ' + "[" * 5000 + "]" * 5000 + "]",
            None,
            id="nested-router-field",
        ),
        pytest.param(400, "engine at 10.0.0.5. Retry", "engine at <engine>. Retry", id="address"),
    ],
)
def test_tokenize_client_errors(status: int, detail: str, expected: str | None) -> None:
    exc = EngineError("tokenize", URL, status, reply=detail)
    assert client_rejection(exc, {"kv_transfer_params"}) == expected


def test_tokenize_transport_error_is_not_client() -> None:
    exc = EngineError("tokenize", URL, 400, reply="connection reset")
    exc.__cause__ = OSError("reset")
    assert client_rejection(exc, ()) is None


@pytest.mark.parametrize("text", ["a-", "a."])
def test_a_long_rejection_does_not_block_the_router(text: str) -> None:
    exc = EngineError("prefill", URL, 400, reply=f"Tool '{text * 20_000}' not found")
    start = time.perf_counter()

    reason = client_rejection(exc, {"kv_transfer_params"})

    assert reason is not None
    assert len(reason) <= 500
    assert time.perf_counter() - start < 1
