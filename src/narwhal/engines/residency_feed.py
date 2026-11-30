from __future__ import annotations

import logging
import threading

import zmq

from .kv_events import CacheEvent, KvEventDecoder
from .residency import ResidencyIndex

_END = -1
log = logging.getLogger("narwhal.residency")


def _frames(frames: list[bytes]) -> tuple[bytes, bytes, bytes]:
    if len(frames) != 3 or len(frames[1]) != 8:
        raise ValueError(f"cache-event message has {len(frames)} frames; expected 3")
    return frames[0], frames[1], frames[2]


class ResidencyFeed:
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
    ) -> None:
        self.index = index
        self.decoder = decoder
        self.endpoint = endpoint
        self.replay_endpoint = replay_endpoint
        self.replay_timeout_s = replay_timeout_s
        self.poll_s = poll_s
        self.max_replay_rounds = max_replay_rounds
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="residency-feed", daemon=True)
        self._context = zmq.Context()

    def _decoded(self, payload: bytes) -> list[CacheEvent | None] | None:
        try:
            return self.decoder.decode_batch(payload)
        except ValueError:
            return None

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        self._context.term()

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
                # A long history replays for as long as batches keep arriving.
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
        """Apply the replayed batches from `start`, up to `until`.

        Return True once the replay reached its end marker or `until`, or showed that its buffer
        lost `start`. The index records that loss. Return False for an empty buffer. Return None
        while a replay that stopped short of its end leaves the history incomplete, even after
        some rounds applied batches.
        """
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
                # The buffer no longer holds `expected`. The index records the loss.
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
            # The pre-gap state is stale until the missed batches are applied.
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
            # Live batches can arrive during replay. The index ignores repeats.
            self.index.set_current(False)
            history = self._catch_up(0)
            if history is False and not subscriber.poll(0):
                # An empty replay buffer means the engine has published no batch.
                self.index.mark_empty()
            elif history is None:
                self.index.lose("cache-event replay is unavailable")
            self._drain(subscriber)
            self.index.set_current(True)
            while not self._stop.is_set():
                if not subscriber.poll(int(self.poll_s * 1000)):
                    continue
                _, raw, payload = _frames(subscriber.recv_multipart())
                self._receive(int.from_bytes(raw, "big"), payload)
        except Exception as exc:
            # A dead feed must not leave a stale known state behind it.
            if not self._stop.is_set():
                log.exception("cache-event subscription failed")
                self.index.lose(f"cache-event subscription failed: {type(exc).__name__}")
        finally:
            subscriber.close()
