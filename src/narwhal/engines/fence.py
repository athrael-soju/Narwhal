"""Lease-epoch fence of an engine's sidecar and the signed router writes that pass it."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from collections.abc import Callable, Collection, Mapping
from pathlib import Path

import httpx

from ..contracts import CONTRACTS, LEASE_FENCE, validate_document, versioned
from ..files import replace_private

EPOCH_HEADER = "X-Narwhal-Lease-Epoch"
AT_HEADER = "X-Narwhal-Fence-At"
SIGNATURE_HEADER = "X-Narwhal-Fence-Signature"
FENCE_HEADER = "X-Narwhal-Lease-Fence"
FENCE_PATH = "/v1/fence"
WRITE_PATH = "/v1/engine-write"
STALE_EPOCH = "stale_lease_epoch"
MAX_AGE_S = 30.0
EPOCH = re.compile(r"[1-9][0-9]{0,17}")
AT = re.compile(r"[0-9]{1,12}(\.[0-9]{1,6})?")


def sign(key: str, target: str, epoch: int, at: str, body: bytes) -> str:
    """HMAC-SHA256 under the engine key of one router write to a sidecar."""
    digest = hashlib.sha256(body).hexdigest()
    message = "\n".join((CONTRACTS[LEASE_FENCE].schema, "POST", target, str(epoch), at, digest))
    return hmac.new(key.encode(), message.encode(), hashlib.sha256).hexdigest()


def signed_headers(
    key: str, target: str, epoch: int, body: bytes, *, clock: Callable[[], float] = time.time
) -> dict[str, str]:
    """Epoch, time and signature headers of one router write to a sidecar."""
    at = f"{clock():.3f}"
    return {
        EPOCH_HEADER: str(epoch),
        AT_HEADER: at,
        SIGNATURE_HEADER: sign(key, target, epoch, at, body),
    }


def sidecar_base(attestation_url: str) -> str:
    """Scheme and address of the sidecar that serves an attestation URL."""
    url = httpx.URL(attestation_url)
    return str(url.copy_with(path="/", query=None, fragment=None)).rstrip("/")


class StaleLeaseEpoch(Exception):
    """Refusal of a router write whose lease epoch is below the sidecar's fence."""

    def __init__(self, epoch: int, fence: int) -> None:
        super().__init__(f"a sidecar refused lease epoch {epoch}: it has seen epoch {fence}")
        self.epoch = epoch
        self.fence = fence


class FenceRefused(Exception):
    """Refusal of a router write that the sidecar cannot authenticate."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def refusal(response: httpx.Response, epoch: int) -> StaleLeaseEpoch | None:
    """Stale-epoch refusal in a read sidecar response, or None for any other response."""
    if response.status_code != 409:
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict) or body.get("code") != STALE_EPOCH:
        return None
    fence = body.get("epoch")
    if not isinstance(fence, int) or isinstance(fence, bool):
        return None
    return StaleLeaseEpoch(epoch, fence)


class FenceMark:
    """Highest router lease epoch a sidecar has admitted, kept in a file across its restarts."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.epoch = self._load()

    def _load(self) -> int:
        try:
            raw = json.loads(self.path.read_text())
        except FileNotFoundError:
            return 0
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"lease fence {self.path} is unreadable: {exc}") from exc
        validate_document(raw, LEASE_FENCE)
        epoch = raw.get("epoch")
        if not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < 0:
            raise ValueError(f"lease fence {self.path} holds no epoch")
        return epoch

    def admit(self, epoch: int) -> bool:
        """Whether a write of an epoch passes, after the fence rises to a higher epoch on disk."""
        if epoch < self.epoch:
            return False
        if epoch > self.epoch:
            replace_private(self.path, json.dumps(versioned(LEASE_FENCE, {"epoch": epoch})) + "\n")
            self.epoch = epoch
        return True


class FenceGate:
    """Checks of a signed router write: its epoch, time, signature, single use and fence."""

    def __init__(
        self,
        key: str,
        mark: FenceMark,
        *,
        max_age_s: float = MAX_AGE_S,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.key = key
        self.mark = mark
        self.max_age_s = max_age_s
        self._clock = clock
        self._used: dict[str, float] = {}

    def check(self, target: str, headers: Mapping[str, str], body: bytes) -> int:
        """Epoch of a write that passes the fence, raising the fence to it first."""
        sent, at = headers.get(EPOCH_HEADER, ""), headers.get(AT_HEADER, "")
        signature = headers.get(SIGNATURE_HEADER, "")
        if not EPOCH.fullmatch(sent):
            raise FenceRefused(400, f"{EPOCH_HEADER} must be a positive integer")
        if not AT.fullmatch(at):
            raise FenceRefused(400, f"{AT_HEADER} must be a Unix time in seconds")
        epoch, now = int(sent), self._clock()
        expected = sign(self.key, target, epoch, at, body)
        if not hmac.compare_digest(signature.encode(), expected.encode()):
            raise FenceRefused(401, "the write carries no signature under the engine key")
        if abs(now - float(at)) > self.max_age_s:
            raise FenceRefused(401, f"the write was signed more than {self.max_age_s:g}s from now")
        self._used = {seen: until for seen, until in self._used.items() if until > now}
        if signature in self._used:
            raise FenceRefused(401, "the sidecar already accepted this signed write")
        if not self.mark.admit(epoch):
            raise StaleLeaseEpoch(epoch, self.mark.epoch)
        self._used[signature] = now + 2 * self.max_age_s
        return epoch


class FencedWrites(httpx.AsyncBaseTransport):
    """Transport that sends an engine's fenced writes through its sidecar, signed with an epoch.

    A sidecar without the write route answers 404 without the fence header; the write then goes
    to the engine as it is. A stale-epoch refusal raises StaleLeaseEpoch.
    """

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        *,
        engine: str,
        sidecar: str,
        key: str,
        epoch: int,
        paths: Collection[str],
        on_unfenced: Callable[[str], None] | None = None,
    ) -> None:
        self.inner = inner
        self.engine = httpx.URL(engine.rstrip("/") + "/")
        self.sidecar = sidecar.rstrip("/")
        self.key = key
        self.epoch = epoch
        self.paths = frozenset(paths)
        self.on_unfenced = on_unfenced

    def _fenced(self, request: httpx.Request) -> bool:
        url, engine = request.url, self.engine
        return (
            request.method == "POST"
            and (url.scheme, url.host, url.port) == (engine.scheme, engine.host, engine.port)
            and url.path in self.paths
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Relay a fenced write through the sidecar, and send any other request as it is."""
        if not self._fenced(request):
            return await self.inner.handle_async_request(request)
        body = await request.aread()
        target = request.url.raw_path.decode()
        headers = {
            "content-type": request.headers.get("content-type", "application/json"),
            **signed_headers(self.key, target, self.epoch, body),
        }
        extensions = {k: v for k, v in request.extensions.items() if k == "timeout"}
        relay = httpx.Request(
            "POST",
            self.sidecar + WRITE_PATH + target,
            headers=headers,
            content=body,
            extensions=extensions,
        )
        response = await self.inner.handle_async_request(relay)
        if response.status_code == 404 and FENCE_HEADER not in response.headers:
            await response.aclose()
            if self.on_unfenced is not None:
                self.on_unfenced(self.sidecar)
            return await self.inner.handle_async_request(request)
        if response.status_code == 409:
            await response.aread()
            await response.aclose()
            if (stale := refusal(response, self.epoch)) is not None:
                raise stale
        return response

    async def aclose(self) -> None:
        """Close the inner transport."""
        await self.inner.aclose()


async def announce(client: httpx.AsyncClient, sidecar: str, key: str, epoch: int) -> int | None:
    """Raise a sidecar's fence to a lease epoch and return its fence, or None without a fence."""
    body = b""
    response = await client.post(
        sidecar.rstrip("/") + FENCE_PATH,
        content=body,
        headers=signed_headers(key, FENCE_PATH, epoch, body),
    )
    if response.status_code == 404 and FENCE_HEADER not in response.headers:
        return None
    if (stale := refusal(response, epoch)) is not None:
        raise stale
    response.raise_for_status()
    return int(response.json()["epoch"])
