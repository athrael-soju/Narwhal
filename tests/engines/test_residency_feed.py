"""Tests for the replay of cache events into a residency index."""

from __future__ import annotations

import threading
from collections import deque

import msgpack
import pytest
import zmq

from narwhal.backends.vllm.kv_events import VllmKvEvents
from narwhal.engines.attestation import EngineIdentity
from narwhal.engines.kv_events import StoredBlocks
from narwhal.engines.prefix import CacheNamespace, block_identities
from narwhal.engines.residency import ResidencyIndex
from narwhal.engines.residency_feed import ResidencyFeed
from narwhal.engines.residency_state import ResidencyState

END = (-1).to_bytes(8, "big", signed=True)
ENGINE = EngineIdentity("0.34.0", 1500.0)
STORED = {
    "type": "BlockStored",
    "block_hashes": [11],
    "parent_block_hash": None,
    "token_ids": [1, 2],
    "block_size": 2,
}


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


def chained(number: int) -> dict:
    """Stored event of block `number` of a prompt, after the blocks before it."""
    return {
        "type": "BlockStored",
        "block_hashes": [bytes([number]) * 32],
        "parent_block_hash": None if number == 0 else bytes([number - 1]) * 32,
        "token_ids": [number, number],
        "block_size": 2,
    }


class Engine:
    """Fake vLLM engine that keeps its latest cache-event batches for replay."""

    def __init__(self, router: zmq.Socket, keep: int) -> None:
        self.router = router
        self.buffer: deque[tuple[int, bytes]] = deque(maxlen=keep)
        self.published = 0

    def publish(self, count: int) -> None:
        """Publish one batch with one stored block for each of the next numbers."""
        for _ in range(count):
            payload = msgpack.packb([1.0, [chained(self.published)]])
            self.buffer.append((self.published, payload))
            self.published += 1

    def replay(self) -> int:
        """Answer one replay request with the kept batches and return the sequence asked for."""
        assert self.router.poll(900)
        peer, _, start = self.router.recv_multipart()
        first = int.from_bytes(start, "big")
        for sequence, payload in self.buffer:
            if sequence >= first:
                self.router.send_multipart([peer, b"", sequence.to_bytes(8, "big"), payload])
        self.router.send_multipart([peer, b"", END, b""])
        return first


def start(engine: Engine, endpoint: str, path) -> tuple[ResidencyFeed, int]:
    """Feed of a sidecar started from its saved index, with the sequence of its first replay."""
    index = ResidencyIndex("m", "t")
    state = ResidencyState(path, ENGINE)
    state.restore(index)
    feed = ResidencyFeed(
        index,
        "tcp://127.0.0.1:1",
        endpoint,
        decoder=VllmKvEvents(),
        replay_timeout_s=0.5,
        state=state,
    )
    feed.start()
    return feed, engine.replay()


def resident(snapshot: dict) -> list[str]:
    """Resident identities of a snapshot."""
    return [i for group in snapshot["groups"] for i in group["identities"]]


def test_a_restarted_sidecar_replays_from_its_saved_sequence(replay, tmp_path):
    router, endpoint = replay
    engine = Engine(router, keep=4)
    engine.publish(3)
    start(engine, endpoint, tmp_path / "state")[0].stop()
    engine.publish(4)

    feed, asked = start(engine, endpoint, tmp_path / "state")
    feed.stop()

    found = feed.index.snapshot()
    tokens = [number for number in range(7) for _ in range(2)]
    assert asked == 3
    assert (found["known"], found["sequence"], found["reason"]) == (
        True,
        6,
        "restored at sequence 2",
    )
    assert sorted(resident(found)) == sorted(
        i.hex() for i in block_identities(CacheNamespace("m", "t"), tokens, 2)
    )


def test_a_restarted_sidecar_past_the_kept_batches_waits_for_a_cache_reset(replay, tmp_path):
    router, endpoint = replay
    engine = Engine(router, keep=2)
    engine.publish(2)
    start(engine, endpoint, tmp_path / "state")[0].stop()
    engine.publish(4)

    feed, asked = start(engine, endpoint, tmp_path / "state")
    feed.stop()

    assert (asked, feed.index.snapshot()["known"]) == (2, False)
    assert feed.index.snapshot()["reason"] == "sequence gap after 1; waiting for a cache reset"


class Watched(ResidencyState):
    """Saved index that signals each write."""

    def __init__(self, path) -> None:
        super().__init__(path, ENGINE)
        self.written = threading.Event()

    def save(self, index: ResidencyIndex) -> None:
        """Write the index and signal the write."""
        super().save(index)
        if self.saved is not None:
            self.written.set()


def test_a_running_feed_saves_the_index_before_it_stops(replay, tmp_path):
    router, endpoint = replay
    engine = Engine(router, keep=4)
    engine.publish(3)
    state = Watched(tmp_path / "state")
    feed = ResidencyFeed(
        ResidencyIndex("m", "t"),
        "tcp://127.0.0.1:1",
        endpoint,
        decoder=VllmKvEvents(),
        replay_timeout_s=0.5,
        state=state,
    )
    feed.start()
    engine.replay()
    written = state.written.wait(2)
    saved = ResidencyIndex("m", "t")

    restored = ResidencyState(tmp_path / "state", ENGINE).restore(saved)
    feed.stop()

    assert (written, restored, saved.snapshot()["sequence"]) == (True, True, 2)


class Thread:
    """Feed thread that is or is not still running after its join timeout."""

    def __init__(self, alive: bool) -> None:
        self.alive = alive

    def join(self, timeout: float | None = None) -> None:
        """Return at once, as a join that timed out does."""

    def is_alive(self) -> bool:
        """Whether the thread still runs."""
        return self.alive


@pytest.mark.parametrize(("alive", "written"), [(False, True), (True, False)])
def test_stop_saves_the_index_only_after_the_feed_thread_ends(tmp_path, alive, written):
    index = ResidencyIndex("m", "t")
    index.apply(0, [StoredBlocks((11,), None, (1, 2), 2)])
    feed = ResidencyFeed(
        index,
        "tcp://127.0.0.1:1",
        None,
        decoder=VllmKvEvents(),
        state=ResidencyState(tmp_path / "state", ENGINE),
    )
    feed._thread = Thread(alive)  # type: ignore[assignment]

    feed.stop()

    assert (tmp_path / "state").exists() is written
