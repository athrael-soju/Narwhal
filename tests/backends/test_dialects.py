"""Tests for the HTTP dialect of each backend."""

from __future__ import annotations

import pytest

from narwhal.backends import load


def dialect(name):
    """Dialect of a backend."""
    return load(name).dialect


@pytest.mark.parametrize(
    ("name", "headers", "fields"),
    [
        ("vllm", {"x-request-id": "r1"}, {}),
        ("sglang", {}, {"rid": "r1"}),
        ("trtllm", {"x-request-id": "r1"}, {}),
        ("llamacpp", {"x-request-id": "r1"}, {}),
    ],
)
def test_request_id_travels_where_the_engine_reads_it(name, headers, fields):
    assert dialect(name).request_id("r1") == (headers, fields)


@pytest.mark.parametrize(
    ("name", "fields"),
    [
        ("vllm", {"return_token_ids": True, "stream_interval": 1}),
        ("sglang", {"return_token_ids": True}),
        ("trtllm", {}),
        ("llamacpp", {}),
    ],
)
def test_token_id_fields_ask_for_per_chunk_token_ids_where_the_engine_streams_them(name, fields):
    assert dialect(name).token_id_fields() == fields


@pytest.mark.parametrize(
    ("endpoint", "refused", "streams"),
    [
        ("/v1/chat/completions",
         ("return_token_ids", "return_prompt_token_ids", "return_meta_info"), False),
        ("/v1/completions", (), True),
    ],
)  # fmt: skip
def test_sglang_streams_token_ids_on_completions_and_refuses_them_on_chat(
    endpoint, refused, streams
):
    assert dialect("sglang").stream_refused_fields(endpoint) == refused
    assert dialect("sglang").streams_token_ids(endpoint) is streams


def server_info(model="m", context=4096, inputs=4090):
    """SGLang server information of a model."""
    return {"served_model_name": model, "context_length": context, "max_req_input_len": inputs}


@pytest.mark.parametrize(
    ("payload", "limit"),
    [
        pytest.param(server_info(), 4090, id="input-cap"),
        pytest.param(server_info(context=2048), 2048, id="context"),
        pytest.param(server_info(model="other"), None, id="other-model"),
        pytest.param(server_info(context=0), None, id="zero"),
        pytest.param(server_info(context="4096"), None, id="string"),
    ],
)
def test_sglang_context_limit_is_the_smaller_of_context_and_input_cap(payload, limit):
    assert dialect("sglang").context_limit(payload, "m") == limit


def test_sglang_peerless_fields_name_the_fake_bootstrap_host_and_a_fresh_room():
    first, second = dialect("sglang").peerless_fields(), dialect("sglang").peerless_fields()

    assert first["bootstrap_host"] == "2.2.2.2"
    assert first["bootstrap_room"] != second["bootstrap_room"]


@pytest.mark.parametrize(
    ("payloads", "seconds"),
    [
        pytest.param([{"Server-Timing": "gen_kv_transfer;dur=250"}], 0.25, id="duration"),
        pytest.param([{}, {"Server-Timing": "q;dur=5, ctx_kv_transfer;desc=x;dur=40"}], 0.04,
                     id="among-others"),
        pytest.param([{"Server-Timing": "gen_kv_transfer;dur=abc, kv_transfer;dur=0"}], None,
                     id="unreadable"),
        pytest.param([{"Server-Timing": "gen_kv_transfer;desc=1"}], None, id="no-duration"),
        pytest.param([{"Server-Timing": 3}], None, id="not-text"),
    ],
)  # fmt: skip
def test_trtllm_leg_transfer_seconds_reads_the_kv_transfer_timing(payloads, seconds):
    assert dialect("trtllm").leg_transfer_seconds(payloads) == seconds


@pytest.mark.parametrize(
    ("name", "payload", "count"),
    [
        ("trtllm", {"usage": {"completion_tokens": 12}}, 12),
        ("trtllm", {"usage": {"completion_tokens": -1}}, None),
        ("trtllm", {"choices": []}, None),
        ("llamacpp", {"timings": {"predicted_n": 16}}, 16),
        ("llamacpp", {"timings": {"predicted_n": 1.5}}, None),
        ("llamacpp", {}, None),
    ],
)
def test_stream_output_tokens_reads_the_engines_own_count(name, payload, count):
    assert dialect(name).stream_output_tokens(payload) == count


def test_llamacpp_tokenize_requests_parse_special_tokens_as_a_completion_does():
    expected = {"content": "hi", "add_special": True, "parse_special": True}

    assert dialect("llamacpp").tokenize_request("m", {"prompt": "hi"}) == expected
    assert dialect("llamacpp").rendered_tokenize_request("m", "hi", {}) == expected


@pytest.mark.parametrize(
    ("payload", "count"), [({"tokens": [1, 2, 3]}, 3), ({"tokens": 3}, None), ([], None)]
)
def test_llamacpp_tokenize_response_counts_the_returned_tokens(payload, count):
    assert dialect("llamacpp").tokenize_response(payload) == count


@pytest.mark.parametrize(
    ("props", "limit"),
    [
        ({"default_generation_settings": {"n_ctx": 2048}}, 2048),
        ({"default_generation_settings": {"n_ctx": 0}}, None),
        ({"default_generation_settings": []}, None),
        ([], None),
    ],
)
def test_llamacpp_context_limit_is_the_context_of_one_slot(props, limit):
    assert dialect("llamacpp").context_limit(props, "m") == limit


def test_trtllm_refuses_named_tool_choice_only_on_chat_completions():
    body = {"tool_choice": {"type": "function", "function": {"name": "weather"}}}

    assert dialect("trtllm").refused_request("/v1/chat/completions", body) is not None
    assert dialect("trtllm").refused_request("/v1/completions", body) is None
