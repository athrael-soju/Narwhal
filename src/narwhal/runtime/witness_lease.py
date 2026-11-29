"""A router lease held at `narwhal-witness`, for a router pair on SSH hosts without shared storage.

The witness is the one place a claim is decided, and it compares no clock with another host's:

- A holder is `valid` until its own monotonic time when it sent its last granted request, plus
  `ttl_s - safety_margin_s`. Past that deadline it stops controlling the fleet whether or not the
  witness answers. The witness counts the lease's TTL from when it granted that request, which is
  later, so the holder stops first while the clocks' rates differ by less than the margin allows.
- Another router takes the lease only through the witness, which grants a new holder only once
  the old holder's lease has expired on the witness's own clock.
- Every request is signed with the control token, which never crosses the network, and an
  answer counts only once its signature proves the witness answered this very request.
- A refusal, HTTP 409, is a lost or held lease. A request that gets no answer changes nothing
  here: a claim raises `LeaseError`, and a renewal keeps the lease while its deadline holds.
"""

from __future__ import annotations

import hmac
import json
import logging
import math
import threading
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import httpx

from .lease import DEFAULT_SAFETY_MARGIN_S, FENCE_CLOCK, LeaseError, LeaseRecord
from .witness import (
    NONCE_HEADER,
    SIGNATURE_HEADER,
    SIGNATURE_WINDOW_S,
    STARTED_FIELD,
    STARTED_REFUSAL,
    answer_signature,
    signed_headers,
)

log = logging.getLogger("narwhal.witness_lease")


def check_url(url: str) -> str:
    """The witness origin `url` names, without a trailing slash; raises `ValueError` otherwise."""
    address = urlsplit(url)
    try:
        port = address.port
    except ValueError:
        port = None
    if (
        address.scheme != "http"
        or not address.hostname
        or port is None
        or address.path.strip("/")
        or address.query
        or address.username is not None
    ):
        raise ValueError(f"the witness URL {url!r} must be http://HOST:PORT")
    return url.rstrip("/")


def check_settings(ttl_s: float, safety_margin_s: float) -> None:
    """Refuse a timing the witness lease cannot fence on."""
    if not math.isfinite(ttl_s) or ttl_s <= 0:
        raise ValueError("a witness lease's ttl must be finite and positive")
    if not math.isfinite(safety_margin_s) or not 0 < safety_margin_s < ttl_s:
        raise ValueError(
            "a witness lease's safety margin must be positive and less than the ttl: it "
            "separates the holder's deadline from the witness's expiry"
        )


class _SignedBeforeStart(Exception):
    """The witness's signed refusal of a request signed before it started."""

    def __init__(self, why: str, started_at: float) -> None:
        super().__init__(why)
        self.started_at = started_at


class WitnessLease:
    """Coordinate one active router through the lease `narwhal-witness` holds.

    It offers `FileLease`'s interface. Its methods block on the witness for at most the request
    timeout, so the router calls them off its event loop; `valid` never blocks. One lock orders
    the calls of every thread.
    """

    # A standby may start the pair cold: every claim is decided at the one witness.
    cold_start = True

    def __init__(
        self,
        url: str,
        holder: str,
        ttl_s: float,
        token: str,
        *,
        safety_margin_s: float = DEFAULT_SAFETY_MARGIN_S,
        transport: httpx.BaseTransport | None = None,
        wall_clock: Callable[[], float] = time.time,
        monotonic_clock: Callable[[], float] = FENCE_CLOCK,
        timeout_s: float | None = None,
    ) -> None:
        if not holder:
            raise ValueError("lease holder must not be empty")
        check_settings(ttl_s, safety_margin_s)
        self.url = check_url(url)
        self.holder = holder
        self.ttl_s = float(ttl_s)
        self.safety_margin_s = safety_margin_s
        self.epoch = 0
        self._wall_clock = wall_clock
        self._monotonic_clock = monotonic_clock
        if timeout_s is None:
            timeout_s = min(1.0, (ttl_s - safety_margin_s) / 4)
        self._token = token
        self._client = httpx.Client(base_url=self.url, timeout=timeout_s, transport=transport)
        self._lock = threading.Lock()
        self._owned = False
        self._valid_until = 0.0
        # The highest epoch this router has seen, so the witness never grants a lower one.
        self._seen_epoch = 0
        # The witness's last start, from its signed refusal: no request is signed before it.
        self._stamp_floor = 0.0

    def close(self) -> None:
        self._client.close()

    # The fence.

    @property
    def owned(self) -> bool:
        """Return whether this process last claimed or renewed the lease."""
        return self._owned

    def valid(self) -> bool:
        """Return whether this router may control the fleet now, on its monotonic clock."""
        return self._owned and self._monotonic_clock() < self._valid_until

    def serving_delay(self) -> float:
        """A granted claim is valid at once: the witness holds back a lease it cannot vouch for."""
        return 0.0

    # Requests.

    def read(self) -> LeaseRecord | None:
        """Read the lease. Its expiry is this router's estimate, on its own wall clock."""
        with self._lock:
            status, body = self._send("GET", "/lease", None)
            if status != 200:
                raise LeaseError(f"the witness answered HTTP {status} to a read")
            view = self._view(body)
            if view["epoch"] == 0 and view["hold_s"] <= 0:
                return None
            now = self._wall_clock()
            remaining = view["remaining_s"]
            if view["hold_s"] > 0:
                # A witness on its start hold grants nothing until the hold ends.
                remaining = max(remaining, view["hold_s"])
            return LeaseRecord(view["epoch"], view["holder"], now + remaining, now)

    def claim(self) -> bool:
        """Take the lease if it is free or expired at the witness, or keep this router's own."""
        with self._lock:
            body = {"holder": self.holder, "ttl_s": self.ttl_s, "after_epoch": self._seen_epoch}
            sent = self._monotonic_clock()
            try:
                status, answer = self._send("POST", "/lease/acquire", body)
            except LeaseError:
                self._owned = False
                raise
            if status == 409:
                self._view(answer)
                self._owned = False
                return False
            if status != 200:
                self._owned = False
                raise LeaseError(f"the witness answered HTTP {status} to a claim: {answer}")
            view = self._view(answer)
            if view["holder"] != self.holder:
                self._owned = False
                raise LeaseError("the witness granted a claim to another holder")
            self.epoch = view["epoch"]
            self._valid_until = sent + self.ttl_s - self.safety_margin_s
            self._owned = True
            return True

    def renew(self) -> bool:
        """Keep the lease, and return whether this router still holds it.

        A renewal the witness does not answer returns True while the deadline lasts. The deadline
        moves only with a granted renewal, counted from when it was sent.
        """
        with self._lock:
            if not self._live():
                return False
            body = {"holder": self.holder, "epoch": self.epoch, "ttl_s": self.ttl_s}
            sent = self._monotonic_clock()
            try:
                status, answer = self._send("POST", "/lease/renew", body)
            except LeaseError as exc:
                log.warning("witness lease renewal failed: %s", exc)
                return self._live()
            if status == 409:
                self._view(answer)
                log.error("witness lease lost at epoch %d: %s", self.epoch, answer.get("error"))
                self._owned = False
                self._valid_until = 0.0
                return False
            if status != 200:
                log.warning("witness lease renewal answered HTTP %d", status)
                return self._live()
            self._valid_until = sent + self.ttl_s - self.safety_margin_s
            return True

    def release(self) -> None:
        """Free the lease after this router stopped controlling the fleet."""
        with self._lock:
            if not self._owned:
                return
            self._owned = False
            self._valid_until = 0.0
            try:
                self._send("POST", "/lease/release", {"holder": self.holder, "epoch": self.epoch})
            except LeaseError as exc:
                log.warning("witness lease release failed: %s", exc)

    # Helpers.

    def _live(self) -> bool:
        """Whether the deadline still holds; past it this router no longer owns the lease."""
        if self._owned and self._monotonic_clock() < self._valid_until:
            return True
        self._owned = False
        return False

    def _send(
        self, method: str, path: str, body: dict[str, Any] | None
    ) -> tuple[int, dict[str, Any]]:
        try:
            return self._send_once(method, path, body)
        except _SignedBeforeStart as refused:
            # This clock runs behind the restarted witness's: sign from its start instead. A
            # request signed then cannot have been heard before the start, so no replay of one
            # signed earlier becomes possible.
            if refused.started_at - self._wall_clock() > SIGNATURE_WINDOW_S:
                raise LeaseError(
                    f"the witness at {self.url} refused the request: {refused}"
                ) from None
            self._stamp_floor = refused.started_at
            try:
                return self._send_once(method, path, body)
            except _SignedBeforeStart as again:
                raise LeaseError(
                    f"the witness at {self.url} refused the request: {again}"
                ) from None

    def _send_once(
        self, method: str, path: str, body: dict[str, Any] | None
    ) -> tuple[int, dict[str, Any]]:
        content = b"" if body is None else json.dumps(body, sort_keys=True).encode()
        at = max(self._wall_clock(), self._stamp_floor)
        signed = signed_headers(self._token, method, path, content, at=at)
        if body is not None:
            signed["Content-Type"] = "application/json"
        try:
            response = self._client.request(method, path, content=content, headers=signed)
        except httpx.HTTPError as exc:
            raise LeaseError(f"cannot reach the witness at {self.url}: {exc}") from exc
        expected = answer_signature(
            self._token, response.status_code, response.content, signed[NONCE_HEADER]
        )
        if not hmac.compare_digest(response.headers.get(SIGNATURE_HEADER, ""), expected):
            # Not the witness's answer to this request: a forgery, a replay or another token.
            raise LeaseError(
                f"the answer from {self.url} carries no signature of this request under the "
                "control token; give both routers and the witness the same NARWHAL_ROUTER_TOKEN"
            )
        if response.status_code == 401:
            try:
                refusal = response.json()
                why = refusal.get("error")
            except (ValueError, AttributeError):
                refusal, why = {}, None
            started = refusal.get(STARTED_FIELD)
            if (
                why == STARTED_REFUSAL
                and isinstance(started, int | float)
                and not isinstance(started, bool)
                and math.isfinite(started)
            ):
                raise _SignedBeforeStart(why, float(started))
            raise LeaseError(f"the witness at {self.url} refused the request: {why}")
        try:
            answer = response.json()
        except ValueError as exc:
            raise LeaseError(f"the witness at {self.url} answered no JSON") from exc
        if not isinstance(answer, dict):
            raise LeaseError(f"the witness at {self.url} answered no JSON object")
        return response.status_code, answer

    def _view(self, body: dict[str, Any]) -> dict[str, Any]:
        """The lease fields of a witness answer, checked; records the epoch it names."""
        epoch, holder = body.get("epoch"), body.get("holder")
        remaining, hold = body.get("remaining_s"), body.get("hold_s")
        if not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < 0:
            raise LeaseError("the witness answered an invalid epoch")
        if not isinstance(holder, str):
            raise LeaseError("the witness answered an invalid holder")
        for value in (remaining, hold):
            if not isinstance(value, int | float) or isinstance(value, bool):
                raise LeaseError("the witness answered an invalid expiry")
            if not math.isfinite(value):
                raise LeaseError("the witness answered an invalid expiry")
        self._seen_epoch = max(self._seen_epoch, epoch)
        return {"epoch": epoch, "holder": holder, "remaining_s": remaining, "hold_s": hold}
