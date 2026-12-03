"""Test cache event decoding and the identities of stored blocks."""

from __future__ import annotations

import msgpack
import pytest

from narwhal.backends.vllm.kv_events import VllmKvEvents
from narwhal.engines.kv_events import (
    CacheCleared,
    RemovedBlocks,
    StoredBlocks,
    stored_identities,
)
from narwhal.engines.prefix import CacheNamespace, block_identities


def batch(*events: object) -> bytes:
    """Pack `events` as one cache event batch."""
    return msgpack.packb([1.0, list(events)])


STORED = {
    "type": "BlockStored",
    "block_hashes": [11, 12],
    "parent_block_hash": None,
    "token_ids": [1, 2, 3, 4],
    "block_size": 2,
    "group_idx": 1,
    "kv_cache_spec_kind": "full_attention",
}


def test_decode_batch_reads_store_remove_and_clear_events():
    removed = {"type": "BlockRemoved", "block_hashes": [b"h"], "group_idx": 1, "medium": "GPU"}

    events = VllmKvEvents().decode_batch(
        batch(STORED, removed, {"type": "AllBlocksCleared"}, {"type": "Other"})
    )

    assert events == [
        StoredBlocks((11, 12), None, (1, 2, 3, 4), 2, group=1, kind="full_attention"),
        RemovedBlocks((b"h",), 1, "GPU"),
        CacheCleared(),
        None,
    ]


@pytest.mark.parametrize(
    ("payload", "named"),
    [
        pytest.param(b"\xc1", "malformed", id="not-msgpack"),
        pytest.param(msgpack.packb({"a": 1}), "timestamp, events", id="not-list"),
        pytest.param(batch(1), "map", id="event-not-map"),
        pytest.param(batch({"type": "BlockStored"}), "malformed", id="missing-field"),
        pytest.param(batch(STORED | {"token_ids": [1.5]}), "token IDs", id="token"),
        pytest.param(batch(STORED | {"parent_block_hash": "p"}), "parent", id="parent"),
        pytest.param(batch(STORED | {"block_hashes": "h"}), "block hashes", id="hashes"),
    ],
)
def test_decode_batch_rejects_a_malformed_batch(payload, named):
    with pytest.raises(ValueError, match=named):
        VllmKvEvents().decode_batch(payload)


def stored(**fields) -> StoredBlocks:
    """Build a root store event of two blocks, with `fields` replaced."""
    base = {
        "block_hashes": (11, 12),
        "parent_hash": None,
        "token_ids": (1, 2, 3, 4),
        "block_size": 2,
    }
    return StoredBlocks(**(base | fields))


@pytest.mark.parametrize(
    ("event", "namespace"),
    [
        pytest.param(stored(), CacheNamespace("m", "t"), id="plain"),
        pytest.param(
            stored(extra_keys=(("salt",), None)),
            CacheNamespace("m", "t", cache_salt="salt"),
            id="salted",
        ),
        pytest.param(
            stored(adapter="lora", extra_keys=(("lora",), ("lora",))),
            CacheNamespace("m", "t", adapter="lora"),
            id="adapter",
        ),
    ],
)
def test_stored_identities_name_a_root_event_in_its_namespace(event, namespace):
    assert stored_identities(event, "m", "t", None) == block_identities(namespace, [1, 2, 3, 4], 2)


def test_stored_identities_chain_a_child_event_from_its_parent_identity():
    parent = block_identities(CacheNamespace("m", "t"), [9, 9], 2)[0]

    found = stored_identities(stored(parent_hash=10), "m", "t", parent)

    assert found == block_identities(CacheNamespace("m", "t"), [1, 2, 3, 4], 2, parent=parent)


@pytest.mark.parametrize(
    ("event", "parent"),
    [
        pytest.param(stored(token_ids=(1, 2, 3)), None, id="partial-block"),
        pytest.param(stored(block_hashes=(11,)), None, id="hash-count"),
        pytest.param(stored(parent_hash=10), None, id="unnamed-parent"),
        pytest.param(stored(extra_keys=(("mm-hash", 3), None)), None, id="multimodal"),
        pytest.param(stored(extra_keys=((5,), None)), None, id="non-string-salt"),
        pytest.param(stored(extra_keys=(None,)), None, id="extra-count"),
        pytest.param(stored(adapter="lora"), None, id="adapter-missing-from-keys"),
    ],
)
def test_stored_identities_are_none_for_an_event_without_a_narwhal_identity(event, parent):
    assert stored_identities(event, "m", "t", parent) is None
