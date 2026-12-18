"""Subscription that feeds the cache events of an engine into its residency index."""

from __future__ import annotations

import logging
import threading
import time

import zmq

from .kv_events import CacheEvent, KvEventDecoder
from .residency import ResidencyIndex
from .residency_state import SAVE_INTERVAL_S, ResidencyState

_END = -1
# The feed applies no event while it writes the saved index, so it waits at least 20 times as long
# as the last write took before the next one.
SAVE_SHARE = 20
log = logging.getLogger("narwhal.residency")


def _frames(frames: list[bytes]) -> tuple[bytes, bytes, bytes]:
    if len(frames) != 3 or len(frames[1]) != 8:
        raise ValueError(f"cache-event message has {len(frames)} frames; expected 3")
    return frames[0], frames[1], frames[2]


class ResidencyFeed:
    """Background subscriber that applies live and replayed cache events to a residency index."""

    def __init__(
        self,
        index: ResidencyIndex,
        endpoint: str,
        replay_endpoint: str | None,
        *,
        decoder: KvEventDecoder,
        replay_timeout_s: float = 5.0,
        poll_s: float = 0.2,
        max_replay_rounds: int = 100,
        state: ResidencyState | None = None,
        save_every_s: float = SAVE_INTERVAL_S,
    ) -> None:
        self.index = index
        self.decoder = decoder
        self.endpoint = endpoint
        self.replay_endpoint = replay_endpoint
        self.replay_timeout_s = replay_timeout_s
        self.poll_s = poll_s
        self.max_replay_rounds = max_replay_rounds
        self.state = state
        self.save_every_s = save_every_s
        self._save_at = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="residency-feed", daemon=True)
        self._context = zmq.Context()

    def _decoded(self, payload: bytes) -> list[CacheEvent | None] | None:
        try:
            return self.decoder.decode_batch(payload)
        except ValueError:
            return None

    def start(self) -> None:
        """Start the subscriber thread."""
        self._thread.start()

    def stop(self) -> None:
        """Stop the subscriber thread, close its sockets and save the index."""
        self._stop.set()
        self._thread.join(timeout=5)
        self._context.term()
        # A thread that is still running could apply an event while the index is copied.
        if self.state is not None and not self._thread.is_alive():
            self.state.save(self.index)

    def _save(self) -> None:
        if self.state is None or time.monotonic() < self._save_at:
            return
        started = time.monotonic()
        self.state.save(self.index)
        spent = time.monotonic() - started
        self._save_at = started + max(self.save_every_s, SAVE_SHARE * spent)

    def _replay(self, start: int) -> tuple[list[tuple[int, bytes]], bool] | None:
        if self.replay_endpoint is None:
            return None
        dealer = self._context.socket(zmq.DEALER)
        dealer.setsockopt(zmq.LINGER, 0)
        dealer.setsockopt(zmq.RCVHWM, 0)
        dealer.connect(self.replay_endpoint)
        try:
            dealer.send_multipart([b"", start.to_bytes(8, "big")])
            batches: list[tuple[int, bytes]] = []
            while True:
                if not dealer.poll(int(self.replay_timeout_s * 1000)):
                    return (batches, False) if batches else None
                frames = dealer.recv_multipart()
                if len(frames) < 2:
                    return (batches, False) if batches else None
                sequence = int.from_bytes(frames[-2], "big", signed=True)
                if sequence == _END:
                    return batches, True
                batches.append((sequence, frames[-1]))
        finally:
            dealer.close()

    def _catch_up(self, start: int, until: int | None = None) -> bool | None:
        expected = start
        applied = False
        for _ in range(self.max_replay_rounds):
            if until is not None and expected >= until:
                return True
            result = self._replay(expected)
            if result is None:
                return None
            batches, ended = result
            batches = sorted(b for b in batches if until is None or b[0] < until)
            batches = [b for b in batches if b[0] >= expected]
            if not batches:
                if not ended:
                    return None
                return applied
            if batches[0][0] != expected:
                for sequence, payload in batches:
                    self.index.apply(sequence, self._decoded(payload))
                return True
            for sequence, payload in batches:
                if sequence != expected:
                    break
                self.index.apply(sequence, self._decoded(payload))
                expected += 1
                applied = True
            if ended and expected > batches[-1][0]:
                return True
        return True if until is not None and expected >= until else None

    def _drain(self, subscriber: zmq.Socket) -> None:
        while subscriber.poll(0):
            _, raw, payload = _frames(subscriber.recv_multipart())
            self._receive(int.from_bytes(raw, "big"), payload)

    def _receive(self, sequence: int, payload: bytes) -> None:
        last = self.index.sequence
        start = 0 if last is None else last + 1
        if sequence > start:
            current = self.index.current
            self.index.set_current(False)
            try:
                self._catch_up(start, until=sequence)
            finally:
                self.index.set_current(current)
        self.index.apply(sequence, self._decoded(payload))

    def _run(self) -> None:
        subscriber = self._context.socket(zmq.SUB)
        subscriber.setsockopt(zmq.LINGER, 0)
        subscriber.setsockopt(zmq.RCVHWM, 0)
        subscriber.setsockopt(zmq.SUBSCRIBE, b"")
        try:
            subscriber.connect(self.endpoint)
            self.index.set_current(False)
            last = self.index.sequence
            history = self._catch_up(0 if last is None else last + 1)
            if history is False and not subscriber.poll(0):
                self.index.mark_empty()
            elif history is None:
                self.index.lose("cache-event replay is unavailable")
            self._drain(subscriber)
            self.index.set_current(True)
            while not self._stop.is_set():
                self._save()
                if not subscriber.poll(int(self.poll_s * 1000)):
                    continue
                _, raw, payload = _frames(subscriber.recv_multipart())
                self._receive(int.from_bytes(raw, "big"), payload)
        except Exception as exc:
            if not self._stop.is_set():
                log.exception("cache-event subscription failed")
                self.index.lose(f"cache-event subscription failed: {type(exc).__name__}")
        finally:
            subscriber.close()
