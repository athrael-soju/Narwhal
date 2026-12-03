"""Tests for the replay of cache events into a residency index."""

from __future__ import annotations

import msgpack
import pytest
import zmq

from narwhal.backends.vllm.kv_events import VllmKvEvents
from narwhal.engines.residency import ResidencyIndex
from narwhal.engines.residency_feed import ResidencyFeed

END = (-1).to_bytes(8, "big", signed=True)
STORED = {
    "type": "BlockStored",
    "block_hashes": [11],
    "parent_block_hash": None,
    "token_ids": [1, 2],
    "block_size": 2,
}


@pytest.fixture
def replay():
    """Replay socket and its endpoint."""
    context = zmq.Context()
    router = context.socket(zmq.ROUTER)
    router.setsockopt(zmq.LINGER, 0)
    port = router.bind_to_random_port("tcp://127.0.0.1")
    yield router, f"tcp://127.0.0.1:{port}"
    router.close()
    context.term()


def serve(router, *batches: bytes) -> int:
    """Answer one replay request with batches and return the sequence asked for."""
    assert router.poll(900)
    peer, _, start = router.recv_multipart()
    first = int.from_bytes(start, "big")
    for sequence, payload in enumerate(batches, start=first):
        router.send_multipart([peer, b"", sequence.to_bytes(8, "big"), payload])
    router.send_multipart([peer, b"", END, b""])
    return first


def run(index: ResidencyIndex, replay_endpoint: str | None, *batches: bytes, router=None) -> None:
    """Run a feed against a replay endpoint until it has replayed."""
    feed = ResidencyFeed(
        index, "tcp://127.0.0.1:1", replay_endpoint, decoder=VllmKvEvents(), replay_timeout_s=0.5
    )
    feed.start()
    if router is not None:
        assert serve(router, *batches) == 0
    feed.stop()


def test_a_replay_from_sequence_zero_gives_a_known_history(replay):
    router, endpoint = replay
    index = ResidencyIndex("m", "t")

    run(index, endpoint, msgpack.packb([1.0, [STORED]]), router=router)

    snapshot = index.snapshot()
    assert (snapshot["known"], snapshot["sequence"]) == (True, 0)
    assert len(snapshot["groups"][0]["identities"]) == 1


def test_an_empty_replay_buffer_gives_a_known_empty_history(replay):
    router, endpoint = replay
    index = ResidencyIndex("m", "t")

    run(index, endpoint, router=router)

    assert (index.snapshot()["known"], index.snapshot()["reason"]) == (
        True,
        "no cache events published",
    )


def test_a_feed_without_replay_leaves_residency_unknown():
    index = ResidencyIndex("m", "t")

    run(index, None)

    assert "cache-event replay is unavailable" in index.snapshot()["reason"]
