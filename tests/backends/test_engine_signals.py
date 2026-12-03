"""Tests for the cache event decoders and metric readers of each backend."""

from __future__ import annotations

import msgpack
import pytest

from narwhal.backends import load
from narwhal.engines.kv_events import CacheCleared, RemovedBlocks, StoredBlocks


def batch(*events, extra=()):
    """Packed cache event batch."""
    return msgpack.packb([1.5, list(events), *extra])


def stored(**fields):
    """Stored-blocks item of two blocks of two tokens."""
    return {
        "type": "BlockStored",
        "block_hashes": [11, 12],
        "parent_block_hash": None,
        "token_ids": [1, 2, 3, 4],
        "block_size": 2,
        **fields,
    }


def test_vllm_decodes_stored_removed_and_cleared_events():
    block = stored(lora_name="adapter", extra_keys=[["salt"], None], group_idx=1, medium="GPU",
                   kv_cache_spec_kind="window", kv_cache_spec_sliding_window=128)  # fmt: skip
    removed = {"type": "BlockRemoved", "block_hashes": [11], "group_idx": 1, "medium": "CPU"}

    events = load("vllm").kv_events.decode_batch(
        batch(block, removed, {"type": "AllBlocksCleared"}, {"type": "Unknown"})
    )

    assert events == [
        StoredBlocks((11, 12), None, (1, 2, 3, 4), 2, "adapter", (("salt",), None), 1,
                     "window", "GPU", 128),
        RemovedBlocks((11,), 1, "CPU"),
        CacheCleared(),
        None,
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("fields", "problem"),
    [
        ({"extra_keys": "salt"}, "extra keys"),
        ({"lora_name": 3}, "LoRA name"),
        ({"block_hashes": "ab"}, "block hashes"),
        ({"token_ids": [1, "2"]}, "token IDs"),
        ({"parent_block_hash": 1.5}, "parent block hash"),
    ],
)
def test_vllm_rejects_a_malformed_stored_event(fields, problem):
    with pytest.raises(ValueError, match=problem):
        load("vllm").kv_events.decode_batch(batch(stored(**fields)))


@pytest.mark.parametrize(
    ("fields", "parent", "adapter", "extras"),
    [
        pytest.param({"cache_salt": "s"}, None, None, (("s",), ()), id="salted-root"),
        pytest.param({"cache_salt": "s"}, 9, None, None, id="salted-child"),
        pytest.param({"lora_id": 7}, None, "7", (("7",), ("7",)), id="adapter"),
        pytest.param({}, None, None, None, id="plain"),
    ],
)
def test_sglang_keys_the_salt_on_a_roots_first_block_and_the_adapter_on_every_block(
    fields, parent, adapter, extras
):
    [event] = load("sglang").kv_events.decode_batch(
        batch(stored(parent_block_hash=parent, medium="GPU", **fields), extra=[0])
    )

    assert (event.adapter, event.extra_keys, event.medium) == (adapter, extras, "GPU")


@pytest.mark.parametrize(
    ("fields", "problem"), [({"lora_id": 1.5}, "LoRA ID"), ({"cache_salt": 3}, "cache salt")]
)
def test_sglang_rejects_a_malformed_stored_event(fields, problem):
    with pytest.raises(ValueError, match=problem):
        load("sglang").kv_events.decode_batch(batch(stored(**fields)))


@pytest.mark.parametrize("payload", [b"\xc1", msgpack.packb({"a": 1})], ids=["unpackable", "map"])
def test_a_malformed_event_batch_fails(payload):
    with pytest.raises(ValueError, match="batch"):
        load("sglang").kv_events.decode_batch(payload)


@pytest.mark.parametrize(
    ("name", "engine"), [("trtllm", "TensorRT-LLM"), ("llamacpp", "llama.cpp")]
)
def test_backends_without_an_event_stream_refuse_to_decode_one(name, engine):
    with pytest.raises(ValueError, match=engine):
        load(name).kv_events.decode_batch(batch())


HITS = 'sglang:cached_tokens_total{type="device"} 5\n'
BLOCKS = "trtllm_kv_cache_max_blocks"
BLOCK_TOKENS = "trtllm_kv_cache_tokens_per_block 32\n"


def metrics(name):
    """Metric reader of a backend."""
    return load(name).metrics


VLLM_METRICS = """
vllm:cache_config_info{block_size="16",num_gpu_blocks="100"} 1
vllm:kv_cache_info{kv_cache_size_tokens="1600"} 1
vllm:kv_cache_info{kv_cache_size_tokens="1200"} 1
vllm:prefix_cache_hits_total 40
vllm:nixl_xfer_time_seconds_count{engine="0"} 3
vllm:nixl_xfer_time_seconds_sum{engine="0"} 0.6
"""


def test_vllm_metrics_read_capacity_block_size_hits_and_transfers():
    reader = metrics("vllm")

    assert reader.kv_capacity(VLLM_METRICS) == 1200
    assert reader.cache_block_tokens(VLLM_METRICS) == 16
    assert reader.prefix_cache_hits(VLLM_METRICS) == 40
    assert reader.transfer_totals(VLLM_METRICS) == (3, 0.6)


@pytest.mark.parametrize(
    ("text", "hits"),
    [
        pytest.param(HITS + HITS.replace("device", "host"), 10, id="summed"),
        pytest.param("sglang:num_running_reqs 0\n", 0, id="no-hit-yet"),
        pytest.param("", None, id="no-metrics"),
    ],
)
def test_sglang_prefix_hits_count_zero_before_the_first_hit(text, hits):
    assert metrics("sglang").prefix_cache_hits(text) == hits


def test_sglang_transfer_totals_count_completed_receives_only():
    text = (
        'sglang:per_stage_req_latency_seconds_count{stage="decode_transferred"} 4\n'
        'sglang:per_stage_req_latency_seconds_sum{stage="decode_transferred"} 2.0\n'
        'sglang:per_stage_req_latency_seconds_count{stage="prefill_forward"} 9\n'
    )

    assert metrics("sglang").transfer_totals(text) == (4, 2.0)


@pytest.mark.parametrize(
    ("text", "capacity"),
    [
        pytest.param(f"{BLOCKS} 100\n{BLOCKS} 80\n{BLOCK_TOKENS}", 2560, id="blocks"),
        pytest.param(f"{BLOCKS} 100\n", None, id="no-block-size"),
        pytest.param(f"{BLOCKS} 0\n{BLOCK_TOKENS}", None, id="no-blocks"),
    ],
)
def test_trtllm_kv_capacity_is_the_smallest_block_count_times_tokens_per_block(text, capacity):
    assert metrics("trtllm").kv_capacity(text) == capacity


def test_llamacpp_reports_cache_hits_and_no_capacity():
    text = "llamacpp:prompt_tokens_cached_total 12\n"

    assert metrics("llamacpp").prefix_cache_hits(text) == 12
    assert metrics("llamacpp").kv_capacity(text) is None
    assert metrics("llamacpp").transfer_totals(text) is None
