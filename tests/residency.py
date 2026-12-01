import threading
import time
from collections import deque

import zmq

from narwhal.engines.residency_feed import ResidencyFeed


def wait_for(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


class FakePublisher:
    def __init__(self, directory, *, buffer=100, replay=True, replay_gap_s=0.0, replay_limit=None):
        self.replay_gap_s = replay_gap_s
        # Emulate a ROUTER that drops a long replay's tail and its end marker.
        self.replay_limit = replay_limit
        self.endpoint = f"ipc://{directory}/events.sock"
        self.replay_endpoint = f"ipc://{directory}/replay.sock" if replay else None
        self.context = zmq.Context()
        self.pub = self.context.socket(zmq.PUB)
        self.pub.bind(self.endpoint)
        self.buffer = deque(maxlen=buffer)
        self.sequence = 0
        self.requests = []
        # Frames sent for each replay request, in the order the requests arrived.
        self.replies = []
        self.replied = threading.Condition()
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.thread = None
        if replay:
            self.router = self.context.socket(zmq.ROUTER)
            self.router.bind(self.replay_endpoint)
            self.thread = threading.Thread(target=self.serve_replay, daemon=True)
            self.thread.start()

    def publish(self, payload, *, deliver=True):
        with self.lock:
            sequence = self.sequence
            self.sequence += 1
            self.buffer.append((sequence, payload))
            if deliver:
                self.pub.send_multipart([b"", sequence.to_bytes(8, "big"), payload])

    def serve_replay(self):
        while not self.stopped.is_set():
            if not self.router.poll(50):
                continue
            client, *request = self.router.recv_multipart()
            with self.lock:
                self.requests.append([frame.hex() for frame in request])
                start = int.from_bytes(request[-1], "big")
                sent = 0
                for sequence, payload in list(self.buffer):
                    if sequence >= start:
                        if self.replay_limit is not None and sent == self.replay_limit:
                            break
                        time.sleep(self.replay_gap_s)
                        self.router.send_multipart(
                            [client, b"", sequence.to_bytes(8, "big"), payload]
                        )
                        sent += 1
                else:
                    self.router.send_multipart(
                        [client, b"", (-1).to_bytes(8, "big", signed=True), b""]
                    )
                    sent += 1
            with self.replied:
                self.replies.append(sent)
                self.replied.notify_all()

    def reply_frames(self, request, timeout=30.0):
        """Wait until replay request number `request` is served, then return the frames it sent."""
        with self.replied:
            self.replied.wait_for(lambda: len(self.replies) > request, timeout)
            return self.replies[request] if len(self.replies) > request else 0

    def close(self):
        self.stopped.set()
        if self.thread is not None:
            self.thread.join()
            self.router.close(0)
        self.pub.close(0)
        self.context.term()


class PacedDealer:
    """A replay socket whose poll times out exactly when the fake has nothing more to send.

    The feed detects a reply that lost its tail by its replay timeout. On a loaded host, a real
    timeout can also expire before the first frame of a reply arrives. A paced feed instead waits
    for every frame the fake sent, then reports the timeout at once.
    """

    def __init__(self, socket, publisher, request):
        self._socket = socket
        self._publisher = publisher
        self._request = request
        self._received = 0

    def __getattr__(self, name):
        return getattr(self._socket, name)

    def poll(self, timeout=None, flags=zmq.POLLIN):
        if self._received >= self._publisher.reply_frames(self._request):
            return 0
        # A frame is on its way. The bound stops a broken test from hanging.
        return self._socket.poll(30_000, flags)

    def recv_multipart(self, *args, **kwargs):
        frames = self._socket.recv_multipart(*args, **kwargs)
        self._received += 1
        return frames


class PacedContext:
    """Hand a feed paced replay sockets. Each replay round opens one socket for one request."""

    def __init__(self, context, publisher):
        self._context = context
        self._publisher = publisher
        self._requests = 0

    def socket(self, kind):
        socket = self._context.socket(kind)
        if kind != zmq.DEALER:
            return socket
        self._requests += 1
        return PacedDealer(socket, self._publisher, self._requests - 1)

    def term(self):
        self._context.term()


def run_feed(case, publisher, index, decoder, *, replay_timeout_s=1, paced=False):
    feed = ResidencyFeed(
        index,
        publisher.endpoint,
        publisher.replay_endpoint,
        replay_timeout_s=replay_timeout_s,
        poll_s=0.02,
        decoder=decoder,
    )
    if paced:
        feed._context = PacedContext(feed._context, publisher)
    feed.start()
    case.addCleanup(feed.stop)
