"""Tests for the tokenize requests of the default dialect and the engine metric readers."""

from __future__ import annotations

import pytest

from narwhal.backends.vllm.dialect import VllmDialect
from narwhal.backends.vllm.metrics import VllmMetrics
from narwhal.engines.metrics import Series
from narwhal.observability.metrics.families import samples

DIALECT = VllmDialect()


def test_a_chat_count_sends_the_messages_and_the_passthrough_fields():
    body = {"messages": [{"role": "user"}], "tools": [], "temperature": 1, "prompt": "x"}

    assert DIALECT.tokenize_request("m", body) == {
        "model": "m",
        "messages": [{"role": "user"}],
        "tools": [],
    }


def test_a_completion_count_sends_the_prompt_and_its_special_token_flag():
    body = {"prompt": "hi", "add_special_tokens": False}

    assert DIALECT.tokenize_request("m", body) == {
        "model": "m",
        "prompt": "hi",
        "add_special_tokens": False,
    }
    assert DIALECT.tokenize_request(None, {}) == {"model": None, "prompt": ""}


@pytest.mark.parametrize(
    ("payload", "count", "ids", "limit"),
    [
        ({"count": 2, "tokens": [4, 5], "max_model_len": 8}, 2, [4, 5], 8),
        ({"count": 3, "tokens": [4, 5], "max_model_len": True}, 3, None, None),
        ({"count": "x", "tokens": [-1]}, None, None, None),
        ({"count": True}, None, None, None),
        ({"count": False}, None, None, None),
        ({"count": 2.7}, None, None, None),
        ({"count": -1}, None, None, None),
    ],
    ids=["valid", "mismatch", "invalid", "bool-true", "bool-false", "fractional", "negative"],
)
def test_the_tokenize_reply_gives_the_count_ids_and_context_limit(payload, count, ids, limit):
    assert DIALECT.tokenize_response(payload) == count
    assert DIALECT.tokenize_token_ids(payload) == ids
    assert DIALECT.context_limit(payload, "m") == limit


def test_a_rendered_prompt_is_counted_without_special_tokens():
    assert DIALECT.render_response({"prompt": "<s>hi"}) == "<s>hi"
    assert DIALECT.render_response({"prompt": 3}) is None
    assert DIALECT.rendered_tokenize_request("m", "<s>hi", {})["add_special_tokens"] is False


def test_each_cold_probe_takes_a_new_cache_salt():
    assert DIALECT.cold_probe_extras() != DIALECT.cold_probe_extras()


METRICS = """\
# TYPE vllm:cache_config_info gauge
vllm:cache_config_info{block_size="16",kv_cache_size_tokens="1000"} 1
other{kv_cache_size_tokens="800"} 1
other{kv_cache_size_tokens="x"} 1
vllm:prefix_cache_hits_total{engine="0"} 10
vllm:prefix_cache_hits_total{engine="1"} 5.4
vllm:prefix_cache_hits_total{engine="2"} NaN
vllm:nixl_xfer_time_seconds_count 3
vllm:nixl_xfer_time_seconds_sum 0.5
"""


def test_engine_metrics_read_capacity_block_size_hits_and_transfers():
    metrics = VllmMetrics()

    assert metrics.kv_capacity(METRICS) == 800
    assert metrics.cache_block_tokens(METRICS) == 16
    assert metrics.prefix_cache_hits(METRICS) == 15
    assert metrics.transfer_totals(METRICS) == (3.0, 0.5)


def test_engine_metrics_are_none_where_the_engine_reports_nothing():
    metrics = VllmMetrics()
    two_sizes = (
        'vllm:cache_config_info{block_size="16"} 1\nvllm:cache_config_info{block_size="32"} 1'
    )

    assert metrics.cache_block_tokens(two_sizes) is None
    assert metrics.kv_capacity("") is None
    assert metrics.prefix_cache_hits("") is None
    assert metrics.transfer_totals("") is None


def test_a_series_reads_sample_values_or_label_values():
    found = samples('a{n="2"} 1\nb{n="3"} +Inf\nb 4')

    assert Series("b").values(found) == [4.0]
    assert Series(label="n").values(found) == [2.0, 3.0]
