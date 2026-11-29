"""`narwhal-witness`: the lease a router pair elects its primary through, from a third host.

The witness holds one lease record: its holder, its epoch, which is the fencing token, and its
expiry on this host's own `CLOCK_BOOTTIME`. One lock orders every request, so two acquisitions
never both win. It compares no other host's clock:

- `acquire` grants a free or expired lease, or the lease its holder already holds. A new holder
  gets `max(epoch, after_epoch) + 1`, written to the state file before the reply.
- `renew` extends the unexpired lease of the holder and epoch it names, in memory only: a
  renewal changes neither, so a restart loses nothing a holder relies on.
- `release` expires the holder's lease, written before the reply.

At start, a state file naming an unreleased holder keeps that lease for its TTL, which the holder
may renew at once. Without a state file the witness cannot know whether it granted a lease
before the file was lost, so it grants nothing for `--max-ttl` seconds.

Every lease request and its answer are signed with HMAC-SHA256 under the router control token,
which never crosses the network: a request over its method, path, body digest, time and nonce,
and the answer over its status, body digest and the request's nonce. The witness refuses a
request whose time is more than `SIGNATURE_WINDOW_S` from its own clock, or whose nonce it has
seen. It forgets the nonces when it restarts, so it also refuses a lease change signed before
it started, and names its start in that signed refusal so that a router whose clock runs behind
signs its next request at the start instead. `/health` and `/metrics` are unsigned. This module
needs only the standard library.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import signal
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ..cli_support import add_version_argument
from ..contracts import WITNESS, ContractVersionError, validate_document, versioned
from ..serving.control_token import read_token
from .lease import FENCE_CLOCK

log = logging.getLogger("narwhal.witness")

DEFAULT_PORT = 8470
DEFAULT_MAX_TTL_S = 30.0
# The longest request body and holder the witness reads.
BODY_LIMIT = 4096
HOLDER_LIMIT = 256
# Seconds a connection may stay silent before the witness closes it.
IDLE_TIMEOUT_S = 5.0
OPERATIONS = ("acquire", "renew", "release", "read")
OUTCOMES = ("granted", "refused", "invalid", "unauthenticated", "error")
METRICS_TYPE = "text/plain; version=0.0.4; charset=utf-8"
# The headers of a signed request, and the header of a signed answer.
TIME_HEADER = "X-Narwhal-Witness-Time"
NONCE_HEADER = "X-Narwhal-Witness-Nonce"
SIGNATURE_HEADER = "X-Narwhal-Witness-Signature"
# Seconds a request's time may differ from the witness's clock. A replay inside the window
# reuses a nonce, which the witness refuses.
SIGNATURE_WINDOW_S = 30.0
# The nonces the witness remembers at most; past it, it refuses requests until old ones age out.
NONCE_LIMIT = 65536
# The refusal of a lease change signed before the witness started, and the field of that signed
# refusal that names the start, as Unix time.
STARTED_REFUSAL = "the request was signed before the witness started: a possible replay"
STARTED_FIELD = "started_at"
_NONCE = re.compile(r"[0-9a-f]{32}")
_TIME = re.compile(r"[0-9]{1,12}\.[0-9]{6}")


def _mac(token: str, *parts: str) -> str:
    message = "\n".join(parts).encode()
    return "sha256=" + hmac.new(token.encode(), message, hashlib.sha256).hexdigest()


def request_signature(token: str, method: str, path: str, body: bytes, at: str, nonce: str) -> str:
    """The signature of one lease request, as `SIGNATURE_HEADER` carries it."""
    digest = hashlib.sha256(body).hexdigest()
    return _mac(token, "narwhal.witness-request", method, path, digest, at, nonce)


def answer_signature(token: str, status: int, body: bytes, nonce: str) -> str:
    """The signature of the witness's answer to the request that carried `nonce`."""
    digest = hashlib.sha256(body).hexdigest()
    return _mac(token, "narwhal.witness-answer", str(status), digest, nonce)


def signed_headers(
    token: str, method: str, path: str, body: bytes, *, at: float | None = None
) -> dict[str, str]:
    """The headers that sign a request, with a fresh nonce."""
    stamp = f"{time.time() if at is None else at:.6f}"
    nonce = secrets.token_hex(16)
    return {
        TIME_HEADER: stamp,
        NONCE_HEADER: nonce,
        SIGNATURE_HEADER: request_signature(token, method, path, body, stamp, nonce),
    }


class Gate:
    """Checks each request's signature, time and nonce, and signs each answer."""

    def __init__(self, token: str, wall_clock: Callable[[], float] = time.time) -> None:
        self.token = token
        self._wall_clock = wall_clock
        self._lock = threading.Lock()
        # Each nonce seen, with the time after which a request carrying it is stale anyway.
        self._nonces: dict[str, float] = {}
        # The nonces of requests heard before this start are lost, so a lease change signed
        # before it may be a replay.
        self.started_at = wall_clock()

    def problem(
        self, method: str, path: str, headers: Mapping[str, str], body: bytes
    ) -> str | None:
        """Why the request is not one the control token signed just now, or None."""
        at, nonce = headers.get(TIME_HEADER, ""), headers.get(NONCE_HEADER, "")
        signature = headers.get(SIGNATURE_HEADER, "")
        if not (_TIME.fullmatch(at) and _NONCE.fullmatch(nonce) and signature):
            return "sign the request with the router control token"
        expected = request_signature(self.token, method, path, body, at, nonce)
        if not hmac.compare_digest(signature, expected):
            return "the request's signature does not match the router control token"
        now = self._wall_clock()
        if abs(now - float(at)) > SIGNATURE_WINDOW_S:
            return (
                f"the request's time is {now - float(at):+.1f}s from the witness's clock, past "
                f"{SIGNATURE_WINDOW_S:g}s; synchronise the hosts' clocks"
            )
        if method == "POST" and float(at) < self.started_at:
            # A read changes nothing, so a replayed one does no harm. A router whose clock runs
            # behind signs its next request at `STARTED_FIELD`, which the refusal names.
            return STARTED_REFUSAL
        with self._lock:
            if nonce in self._nonces:
                return "the request repeats a nonce: a replay"
            if len(self._nonces) >= NONCE_LIMIT:
                self._nonces = {n: until for n, until in self._nonces.items() if until > now}
                if len(self._nonces) >= NONCE_LIMIT:
                    return "the witness holds too many recent nonces"
            self._nonces[nonce] = float(at) + SIGNATURE_WINDOW_S
        return None

    def sign(self, status: int, body: bytes, headers: Mapping[str, str]) -> dict[str, str]:
        """The header that signs an answer to the request with `headers`."""
        nonce = headers.get(NONCE_HEADER, "")
        return {SIGNATURE_HEADER: answer_signature(self.token, status, body, nonce)}


class StateError(OSError):
    """The state file could not be read or written."""


class StateFile:
    """The witness's lease record on local disk, replaced atomically and synced."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict[str, Any] | None:
        """The stored record, or None when there is no state file."""
        try:
            raw = json.loads(self.path.read_text())
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StateError(f"cannot read witness state {self.path}: {exc}") from exc
        try:
            validate_document(raw, WITNESS)
        except ContractVersionError as exc:
            raise StateError(f"witness state {self.path}: {exc}") from exc
        epoch, holder, ttl_s, released = (
            raw.get("epoch"),
            raw.get("holder"),
            raw.get("ttl_s"),
            raw.get("released"),
        )
        if not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < 0:
            raise StateError(f"witness state {self.path}: epoch must be a nonnegative integer")
        if not isinstance(holder, str) or len(holder) > HOLDER_LIMIT:
            raise StateError(f"witness state {self.path}: holder must be a string")
        if not isinstance(ttl_s, int | float) or isinstance(ttl_s, bool) or not ttl_s >= 0:
            raise StateError(f"witness state {self.path}: ttl_s must be a nonnegative number")
        if not math.isfinite(ttl_s) or not isinstance(released, bool):
            raise StateError(f"witness state {self.path}: malformed ttl_s or released")
        return {"epoch": epoch, "holder": holder, "ttl_s": float(ttl_s), "released": released}

    def save(self, record: Mapping[str, Any]) -> None:
        """Replace the state file with `record` once it is on disk, then sync the directory."""
        document = versioned(WITNESS, dict(record))
        directory = self.path.parent
        temporary = directory / f".{self.path.name}.{os.getpid()}.tmp"
        try:
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w") as stream:
                stream.write(json.dumps(document, sort_keys=True) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            handle = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(handle)
            finally:
                os.close(handle)
        except OSError as exc:
            with contextlib.suppress(OSError):
                temporary.unlink()
            raise StateError(f"cannot write witness state {self.path}: {exc}") from exc


@dataclass(frozen=True)
class Answer:
    """An HTTP status and its JSON body."""

    status: int
    body: dict[str, Any]


class Witness:
    """The lease record and its decisions, apart from HTTP."""

    def __init__(
        self,
        state: StateFile,
        *,
        max_ttl_s: float = DEFAULT_MAX_TTL_S,
        clock: Callable[[], float] = FENCE_CLOCK,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        if not math.isfinite(max_ttl_s) or max_ttl_s <= 0:
            raise ValueError("the witness's max ttl must be finite and positive")
        self.state = state
        self.max_ttl_s = max_ttl_s
        self._clock = clock
        self._lock = threading.Lock()
        # Orders the request counts, which change with or without `_lock` held.
        self._counts = threading.Lock()
        self.requests = {(op, outcome): 0 for op in OPERATIONS for outcome in OUTCOMES}
        self.started_at = wall_clock()
        stored = state.load()
        now = clock()
        self.hold_until = now
        if stored is None:
            # A lost state file may hide a holder this witness granted: grant nothing until
            # any such lease has expired. The file is written by the first acquisition, so a
            # restart during the hold holds again.
            self.epoch, self.holder, self.ttl_s, self.released = 0, "", 0.0, True
            self.hold_until = now + max_ttl_s
            self.expires = now
            log.warning(
                "no witness state at %s; granting no lease for %gs, until any lease granted "
                "before has expired",
                state.path,
                max_ttl_s,
            )
            return
        self.epoch = stored["epoch"]
        self.holder = stored["holder"]
        self.ttl_s = stored["ttl_s"]
        self.released = stored["released"] or not self.holder
        # The holder's last renewal may have landed just before the stop: its lease lasts one
        # TTL from now, and it may renew meanwhile.
        self.expires = now if self.released else now + self.ttl_s
        log.info(
            "witness state at %s: epoch %d, %s",
            state.path,
            self.epoch,
            f"held by {self.holder} for {self.ttl_s:g}s" if not self.released else "free",
        )

    # Requests.

    def acquire(self, body: Mapping[str, Any]) -> Answer:
        holder, ttl_s, problem = self._holder_and_ttl(body)
        after = body.get("after_epoch", 0)
        if not problem and (not isinstance(after, int) or isinstance(after, bool) or after < 0):
            problem = "after_epoch must be a nonnegative integer"
        if problem:
            return self._count("acquire", Answer(HTTPStatus.BAD_REQUEST, {"error": problem}))
        with self._lock:
            now = self._clock()
            if now < self.hold_until:
                return self._refuse("acquire", now, "the witness started without its state")
            if self._live(now) and self.holder != holder:
                return self._refuse("acquire", now, "another router holds the lease")
            renewing = self._live(now) and self.holder == holder
            epoch = self.epoch if renewing else max(self.epoch, after) + 1
            if not renewing or ttl_s != self.ttl_s:
                record = {"epoch": epoch, "holder": holder, "ttl_s": ttl_s, "released": False}
                try:
                    self.state.save(record)
                except StateError as exc:
                    log.error("%s", exc)
                    answer = Answer(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc)})
                    return self._count("acquire", answer, "error")
            if not renewing:
                log.info("granted epoch %d to %s", epoch, holder)
            self.epoch, self.holder, self.ttl_s, self.released = epoch, holder, ttl_s, False
            # Counted from after the write, so the lease outlasts the holder's own deadline,
            # which counts from before its request was sent.
            self.expires = self._clock() + ttl_s
            return self._count("acquire", Answer(HTTPStatus.OK, self._view(now)), "granted")

    def renew(self, body: Mapping[str, Any]) -> Answer:
        holder, ttl_s, problem = self._holder_and_ttl(body)
        epoch = body.get("epoch")
        if not problem and (not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < 1):
            problem = "epoch must be a positive integer"
        if problem:
            return self._count("renew", Answer(HTTPStatus.BAD_REQUEST, {"error": problem}))
        with self._lock:
            now = self._clock()
            if not (self._live(now) and self.holder == holder and self.epoch == epoch):
                return self._refuse("renew", now, "the lease is not this holder's epoch")
            if ttl_s != self.ttl_s:
                return self._refuse("renew", now, "renew with the ttl the lease was acquired with")
            self.expires = now + ttl_s
            return self._count("renew", Answer(HTTPStatus.OK, self._view(now)), "granted")

    def release(self, body: Mapping[str, Any]) -> Answer:
        holder, epoch = body.get("holder"), body.get("epoch")
        if not isinstance(holder, str) or not isinstance(epoch, int) or isinstance(epoch, bool):
            answer = Answer(HTTPStatus.BAD_REQUEST, {"error": "give the holder and its epoch"})
            return self._count("release", answer)
        with self._lock:
            now = self._clock()
            if self.released or self.holder != holder or self.epoch != epoch:
                return self._refuse("release", now, "the lease is not this holder's epoch")
            record = {"epoch": epoch, "holder": holder, "ttl_s": self.ttl_s, "released": True}
            try:
                self.state.save(record)
            except StateError as exc:
                # The lease then expires in its own time.
                log.error("%s", exc)
                answer = Answer(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc)})
                return self._count("release", answer, "error")
            self.released = True
            self.expires = now
            log.info("%s released epoch %d", holder, epoch)
            return self._count("release", Answer(HTTPStatus.OK, self._view(now)), "granted")

    def read(self) -> Answer:
        with self._lock:
            return self._count("read", Answer(HTTPStatus.OK, self._view(self._clock())), "granted")

    def unauthenticated(self, operation: str, why: str) -> Answer:
        answer = Answer(HTTPStatus.UNAUTHORIZED, {"error": why})
        return self._count(operation, answer, "unauthenticated")

    def handle(self, operation: str, body: bytes) -> Answer:
        """Answer an authenticated request for `operation` with the JSON `body`."""
        if operation == "read":
            return self.read()
        try:
            fields = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            fields = None
        if not isinstance(fields, dict):
            return self._count(
                operation, Answer(HTTPStatus.BAD_REQUEST, {"error": "send a JSON object"})
            )
        answer: Answer = getattr(self, operation)(fields)
        return answer

    # Metrics.

    def metrics(self) -> str:
        with self._lock:
            now = self._clock()
            view = self._view(now)
            live = self._live(now)
        with self._counts:
            requests = dict(self.requests)
        lines = [
            "# HELP narwhal_witness_lease_epoch The lease's epoch, its fencing token",
            "# TYPE narwhal_witness_lease_epoch gauge",
            f"narwhal_witness_lease_epoch {view['epoch']}",
            "# HELP narwhal_witness_lease_held 1 while a router's lease is unexpired",
            "# TYPE narwhal_witness_lease_held gauge",
            f"narwhal_witness_lease_held {int(live)}",
            "# HELP narwhal_witness_lease_remaining_seconds Seconds until the lease expires",
            "# TYPE narwhal_witness_lease_remaining_seconds gauge",
            f"narwhal_witness_lease_remaining_seconds {max(0.0, view['remaining_s']):.3f}",
            "# HELP narwhal_witness_lease_holder 1 for the router whose lease is unexpired",
            "# TYPE narwhal_witness_lease_holder gauge",
        ]
        if live:
            lines.append(f'narwhal_witness_lease_holder{{router="{_label(view["router"])}"}} 1')
        lines += [
            "# HELP narwhal_witness_hold_seconds Seconds the witness still grants no lease after "
            "starting without its state",
            "# TYPE narwhal_witness_hold_seconds gauge",
            f"narwhal_witness_hold_seconds {view['hold_s']:.3f}",
            "# HELP narwhal_witness_requests_total Lease requests by operation and outcome",
            "# TYPE narwhal_witness_requests_total counter",
        ]
        lines += [
            f'narwhal_witness_requests_total{{operation="{op}",outcome="{outcome}"}} {count}'
            for (op, outcome), count in requests.items()
        ]
        lines += [
            "# HELP narwhal_witness_start_time_seconds When the witness started, as Unix time",
            "# TYPE narwhal_witness_start_time_seconds gauge",
            f"narwhal_witness_start_time_seconds {self.started_at:.3f}",
        ]
        return "\n".join(lines) + "\n"

    # Helpers, called with the lock held.

    def _live(self, now: float) -> bool:
        return not self.released and now < self.expires

    def _view(self, now: float) -> dict[str, Any]:
        held = self.epoch > 0
        return {
            "epoch": self.epoch,
            "holder": self.holder,
            "router": self.holder.rsplit(":", 1)[0],
            "ttl_s": self.ttl_s,
            # Negative once expired, by how long; counted from this start after a restart.
            "remaining_s": round(self.expires - now, 6) if held else 0.0,
            "hold_s": round(max(0.0, self.hold_until - now), 6),
        }

    def _refuse(self, operation: str, now: float, why: str) -> Answer:
        answer = Answer(HTTPStatus.CONFLICT, {**self._view(now), "error": why})
        return self._count(operation, answer, "refused")

    def _count(self, operation: str, answer: Answer, outcome: str = "invalid") -> Answer:
        with self._counts:
            self.requests[(operation, outcome)] += 1
        return answer

    def _holder_and_ttl(self, body: Mapping[str, Any]) -> tuple[str, float, str]:
        holder, ttl_s = body.get("holder"), body.get("ttl_s")
        if not isinstance(holder, str) or not holder or len(holder) > HOLDER_LIMIT:
            return "", 0.0, f"holder must be a nonempty string of at most {HOLDER_LIMIT} characters"
        if not isinstance(ttl_s, int | float) or isinstance(ttl_s, bool):
            return "", 0.0, "ttl_s must be a number"
        if not (math.isfinite(ttl_s) and 0 < ttl_s <= self.max_ttl_s):
            return "", 0.0, f"ttl_s must be positive and at most the witness's {self.max_ttl_s:g}s"
        return holder, float(ttl_s), ""


def _label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


ROUTES = {
    ("POST", "/lease/acquire"): "acquire",
    ("POST", "/lease/renew"): "renew",
    ("POST", "/lease/release"): "release",
    ("GET", "/lease"): "read",
}


def respond(
    witness: Witness, gate: Gate, method: str, path: str, headers: Mapping[str, str], body: bytes
) -> tuple[int, bytes, dict[str, str]]:
    """The status, JSON payload and signature header of a lease route's answer."""
    operation = ROUTES[(method, path)]
    if why := gate.problem(method, path, headers, body):
        answer = witness.unauthenticated(operation, why)
        if why == STARTED_REFUSAL:
            answer = Answer(answer.status, {**answer.body, STARTED_FIELD: gate.started_at})
    else:
        answer = witness.handle(operation, body)
    payload = (json.dumps(answer.body, sort_keys=True) + "\n").encode()
    return answer.status, payload, gate.sign(answer.status, payload, headers)


class Handler(BaseHTTPRequestHandler):
    """The witness's HTTP routes."""

    protocol_version = "HTTP/1.1"
    timeout = IDLE_TIMEOUT_S
    server: WitnessServer

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def _handle(self, method: str) -> None:
        witness = self.server.witness
        path = self.path.split("?", 1)[0]
        if method == "GET" and path == "/health":
            self._send(HTTPStatus.OK, b'{"status": "ok"}\n')
            return
        if method == "GET" and path == "/metrics":
            self._send(HTTPStatus.OK, witness.metrics().encode(), METRICS_TYPE)
            return
        if (method, path) not in ROUTES:
            self._send(HTTPStatus.NOT_FOUND, b'{"error": "no such route"}\n')
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if not 0 <= length <= BODY_LIMIT:
            self.close_connection = True
            self._send(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, b'{"error": "body too long"}\n')
            return
        try:
            body = self.rfile.read(length)
        except OSError:
            self.close_connection = True
            return
        headers = {
            name: self.headers.get(name, "")
            for name in (TIME_HEADER, NONCE_HEADER, SIGNATURE_HEADER)
        }
        status, payload, signature = respond(witness, self.server.gate, method, path, headers, body)
        self._send(status, payload, headers=signature)

    def _send(
        self,
        status: int,
        payload: bytes,
        content_type: str = "application/json",
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: Any) -> None:
        log.debug("%s %s", self.address_string(), format % args)


class WitnessServer(ThreadingHTTPServer):
    """One thread per connection, each closed after `IDLE_TIMEOUT_S` of silence."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], witness: Witness, token: str) -> None:
        super().__init__(address, Handler)
        self.witness = witness
        self.gate = Gate(token)


def main(argv: list[str] | None = None) -> int:
    """Run the witness until SIGTERM or SIGINT."""
    parser = argparse.ArgumentParser(
        prog="narwhal-witness",
        description="Serve the lease a router pair elects its primary through.",
    )
    add_version_argument(parser)
    parser.add_argument(
        "--state",
        required=True,
        help="the lease's state file on local disk, written before each grant and release",
    )
    parser.add_argument("--host", default="127.0.0.1", help="bind address (default: %(default)s)")
    parser.add_argument(
        "--port", type=int, default=DEFAULT_PORT, help="TCP port (default: %(default)s)"
    )
    parser.add_argument(
        "--max-ttl",
        type=float,
        default=DEFAULT_MAX_TTL_S,
        help="longest lease TTL a router may ask for, in seconds, and how long a witness that "
        "starts without its state file grants none (default: %(default)s)",
    )
    parser.add_argument(
        "--log-level",
        default="info",
        choices=("debug", "info", "warning", "error"),
        help="logging threshold (default: %(default)s)",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=args.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    if not 0 <= args.port <= 65535:
        parser.error(f"--port must be between 0 and 65535, got {args.port}")
    if not (math.isfinite(args.max_ttl) and args.max_ttl > 0):
        parser.error("--max-ttl must be finite and positive")
    try:
        token = read_token()
    except ValueError as exc:
        print(f"narwhal-witness: {exc}", file=sys.stderr)
        return 2
    state = Path(args.state)
    try:
        state.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        witness = Witness(StateFile(state), max_ttl_s=args.max_ttl)
    except (OSError, ValueError) as exc:
        print(f"narwhal-witness: {exc}", file=sys.stderr)
        return 2
    try:
        server = WitnessServer((args.host, args.port), witness, token)
    except OSError as exc:
        print(f"narwhal-witness: bind {args.host}:{args.port}: {exc}", file=sys.stderr)
        return 1

    def stop(signum: int, frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log.info("narwhal-witness on %s:%d", *server.server_address[:2])
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
