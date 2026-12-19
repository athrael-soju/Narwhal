"""HTTP client for the prefill, decode, tokenize, health and probe requests sent to engines."""

from __future__ import annotations

import asyncio
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterator,
    Mapping,
)
from contextlib import AsyncExitStack, aclosing, contextmanager, suppress
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, TypeGuard, TypeVar
from uuid import uuid4

import httpx

from ..backends import load as load_backend
from ..types import (
    LEG_CONNECTION,
    LEG_INFERENCE_STATUS,
    LEG_KV_HANDOFF,
    LEG_OVERLOAD,
    LEG_STREAM,
    LEG_TIMEOUT,
)
from .connector import HandoffPhase, HandoffStepError, KvHandoff, PrefillResult
from .dialect import EngineDialect
from .handoff import HandoffLegs, prefill_leg
from .stream import (
    SseEvent,
    sse_batches,
    sse_error,
    sse_events,
    sse_finish_reason,
    sse_role_chunk,
    sse_token_bearing,
)
from .trust import EngineTrust, ProcessRead, Trace, check_process, endpoint, on_connect
from .wire import (
    Dial,
    LocalResourceError,
    Vouch,
    WireClient,
    WireResponse,
    dial_tcp,
    local_failure,
    local_resource_failure,
)

if TYPE_CHECKING:
    from ..config import FleetConfig

T = TypeVar("T")


class EngineError(RuntimeError):
    """Engine request error."""

    def __init__(self, leg: str, url: str, status: int, detail: str = "", reply: str = "") -> None:
        failure = f"{leg} leg against {url} failed ({status})"
        super().__init__(f"{failure}: {detail[:240]}" if detail else failure)
        self.leg = leg
        self.url = url
        self.status = status
        self.detail = detail
        self.reply = reply

    @property
    def with_reply(self) -> str:
        """Error message with the engine response."""
        return f"{self}: {self.reply[:240]}" if self.reply else str(self)


class _GapBoundStream(httpx.AsyncByteStream):
    def __init__(
        self,
        stream: httpx.AsyncByteStream | httpx.SyncByteStream,
        timeout: Callable[[], float | None],
    ) -> None:
        if not isinstance(stream, httpx.AsyncByteStream):
            raise TypeError("decode requires an asynchronous response stream")
        self.stream = stream
        self.timeout = timeout

    async def __aiter__(self) -> AsyncIterator[bytes]:
        chunks = self.stream.__aiter__()
        while True:
            try:
                async with asyncio.timeout(self.timeout()):
                    chunk = await anext(chunks)
            except StopAsyncIteration:
                return
            except TimeoutError as exc:
                raise httpx.ReadTimeout("decode transport gap exceeded its deadline") from exc
            yield chunk

    async def aclose(self) -> None:
        await self.stream.aclose()


FIRST_OUTPUT_DETAIL = "no first token within"
# A queued decode leg waits up to this many first-token limits, and rechecks its queue this often.
QUEUED_LIMITS = 3.0
QUEUED_RECHECK_S = 0.1
STREAM_SILENCE_DETAIL = "engine went silent between tokens"
STREAM_UNTERMINATED_DETAIL = "stream ended before the [DONE] terminator"
STREAM_EMPTY_DETAIL = "stream ended with [DONE] before any token arrived"
NO_HANDOFF_DETAIL = "no handoff"
PREFILL_FAILED_DETAIL = "the concurrent prefill leg failed before the first token"
LATE_TIMEOUT_FACTOR = 1.5

_PROBE_ENDPOINT = "/v1/completions"
_PROBE_PROMPT = "breaker verification"


def first_output_timeout(exc: BaseException) -> TypeGuard[EngineError]:
    """Whether an error is a first-token timeout of a streamed call."""
    return isinstance(exc, EngineError) and exc.detail.startswith(FIRST_OUTPUT_DETAIL)


def leg_failure_class(exc: BaseException) -> str | None:
    """Failure class of a leg error, or None when the error does not count against the engine."""
    if isinstance(exc, httpx.PoolTimeout) or local_resource_failure(exc):
        return None
    if isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout):
        return LEG_CONNECTION
    if isinstance(exc, httpx.TimeoutException | TimeoutError):
        return LEG_TIMEOUT
    if isinstance(exc, EngineError):
        if exc.status == 401:
            return LEG_INFERENCE_STATUS
        if 400 <= exc.status < 500:
            return LEG_OVERLOAD if exc.status in (408, 429) else None
        detail = exc.detail
        if detail.startswith(FIRST_OUTPUT_DETAIL) or detail.startswith(STREAM_SILENCE_DETAIL):
            return LEG_STREAM
        if exc.status == 200 and detail.startswith(NO_HANDOFF_DETAIL):
            return LEG_KV_HANDOFF
        if detail.startswith(STREAM_UNTERMINATED_DETAIL) or detail.startswith(STREAM_EMPTY_DETAIL):
            return LEG_STREAM
        return LEG_INFERENCE_STATUS
    return LEG_TIMEOUT


@dataclass(frozen=True)
class Tokenization:
    """Token count of a prompt, with the token IDs when the engine returns them."""

    count: int
    token_ids: tuple[int, ...] | None


@dataclass(frozen=True)
class ProbeLeg:
    """Outcome of one leg of an inference probe."""

    failed: str | None = None
    inconclusive: bool = False


@dataclass(frozen=True)
class InferenceProbe:
    """Outcomes of the prefill and decode legs of an inference probe."""

    prefill: ProbeLeg
    decode: ProbeLeg


def _status_class(status: int) -> str:
    return LEG_OVERLOAD if status in (408, 429) else LEG_INFERENCE_STATUS


async def _bounded(leg: Awaitable[ProbeLeg], limit: float | None, late: str) -> ProbeLeg:
    try:
        async with asyncio.timeout(limit):
            return await leg
    except TimeoutError:
        return ProbeLeg(failed=late)


class _HandoffCalls:
    def __init__(self, client: EngineClient) -> None:
        self._client = client

    @staticmethod
    def _payload(status: int, text: str, read: Callable[[], Any]) -> dict[str, Any]:
        if status != 200:
            raise HandoffStepError(status, f"step status {status}", text)
        try:
            payload = read()
        except ValueError as exc:
            raise HandoffStepError(502, f"unreadable reply: {exc}") from exc
        if not isinstance(payload, dict):
            raise HandoffStepError(502, "reply is not an object")
        return payload

    async def get(self, url: str, path: str, *, timeout_s: float) -> dict[str, Any]:
        client = self._client
        headers = client._auth(None, url)
        with client._watched(url):
            r = await client._control.get(
                f"{url}{path}",
                timeout=client._phase_timeout(timeout_s),
                headers=headers,
                extensions=client.guard(url, headers),
            )
        return self._payload(r.status_code, r.text, r.json)

    async def post(
        self, url: str, path: str, body: dict[str, Any], *, timeout_s: float
    ) -> dict[str, Any]:
        client = self._client
        headers = client._auth(None, url)
        with client._watched(url):
            r = await client._wire.post(
                f"{url}{path}",
                body,
                headers,
                timeout_s=timeout_s,
                vouch=client._voucher(url, headers),
            )
        return self._payload(r.status_code, r.text, r.json)


class EngineClient:
    """Client that runs the prefill and decode legs of a request and checks engines."""

    def __init__(
        self,
        *,
        timeout_s: float = 600.0,
        prefill_timeout_s: float = 120.0,
        read_timeout_s: float = 10.0,
        max_connections: int = 768,
        control_connections: int = 2,
        pool_timeout_s: float = 5.0,
        connect_timeout_s: float = 10.0,
        health_timeout_s: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
        kv: KvHandoff,
        dialect: EngineDialect,
        model: str = "",
        engine_api_key: str | None = None,
        dial: Dial = dial_tcp,
        trust: EngineTrust | None = None,
        on_refused: Callable[[str], None] | None = None,
        process_start: ProcessRead | None = None,
    ) -> None:
        self.kv = kv
        self.dialect = dialect
        self.model = model
        self._read_timeout = read_timeout_s if read_timeout_s > 0 else None
        control_connections = control_connections if control_connections > 0 else 2
        self.control_connections = control_connections
        self._data_timeout = httpx.Timeout(
            timeout_s, connect=connect_timeout_s, read=self._read_timeout, pool=pool_timeout_s
        )
        self._wire = WireClient(
            max_connections=max_connections,
            max_keepalive=max(1, max_connections // 2),
            connect_timeout_s=connect_timeout_s,
            pool_timeout_s=pool_timeout_s,
            dial=dial,
            keepalive_expiry_s=dialect.keepalive_expiry_s,
        )
        self._control = httpx.AsyncClient(
            timeout=self._data_timeout,
            limits=httpx.Limits(
                max_connections=control_connections,
                max_keepalive_connections=max(1, control_connections // 2),
                keepalive_expiry=dialect.keepalive_expiry_s,
            ),
            transport=transport,
        )
        self._prefill_timeout = prefill_timeout_s
        self._health_timeout = health_timeout_s
        self._connect_timeout = connect_timeout_s
        self._pool_timeout = pool_timeout_s
        self._engine_api_key = engine_api_key
        self.trust = trust
        self.on_refused = on_refused
        self.process_start = process_start
        self._checks: dict[str, tuple[float, asyncio.Future[None]]] = {}
        self._calls = _HandoffCalls(self)

    def _auth(self, headers: dict[str, str] | None, url: str) -> dict[str, str]:
        out = dict(headers) if headers else {}
        if (
            self._engine_api_key is not None
            and (self.trust is None or self.trust.allows(url))
            and "authorization" not in (name.lower() for name in out)
        ):
            out["authorization"] = f"Bearer {self._engine_api_key}"
        return out

    def _gate(self) -> tuple[EngineTrust, ProcessRead] | None:
        if self._engine_api_key is None or self.trust is None or not self.trust.attested:
            return None
        return None if self.process_start is None else (self.trust, self.process_start)

    def _voucher(self, url: str, headers: Mapping[str, str]) -> Vouch | None:
        gate = self._gate()
        if gate is None or headers.get("authorization") != f"Bearer {self._engine_api_key}":
            return None
        return partial(self._vouch, url)

    async def _vouch(self, url: str, opened_at: float) -> None:
        gate = self._gate()
        if gate is None:
            return
        key = endpoint(url)
        found = self._checks.get(key)
        if found is None or found[0] < opened_at:
            check = asyncio.ensure_future(check_process(url, *gate))
            check.add_done_callback(lambda done: done.cancelled() or done.exception())
            found = self._checks[key] = (asyncio.get_running_loop().time(), check)
        await asyncio.shield(found[1])

    def guard(self, url: str, headers: dict[str, str]) -> dict[str, Any]:
        """Request extensions that check the engine process on each new connection."""
        gate = self._gate()
        if gate is None:
            return {}
        if not gate[0].allows(url):
            headers["connection"] = "close"
            return {}
        return {"trace": on_connect(lambda: self._vouch(url, asyncio.get_running_loop().time()))}

    def request_hook(self, url: str) -> Callable[[httpx.Request], Awaitable[None]]:
        """Request hook that applies the process check of an engine."""

        async def hook(request: httpx.Request) -> None:
            headers: dict[str, str] = {}
            extensions = self.guard(url, headers)
            request.headers.update(headers)
            if "trace" in extensions:
                request.extensions["trace"] = extensions["trace"]

        return hook

    def _refused(self, url: str, exc: BaseException) -> None:
        if isinstance(exc, httpx.ConnectError) and self.trust is not None and self.trust.attested:
            self.trust.revoke(url)
            if self.on_refused is not None:
                self.on_refused(url)

    @contextmanager
    def _watched(self, url: str) -> Iterator[None]:
        try:
            yield
        except httpx.ConnectError as exc:
            if local_failure(exc):
                self._wire.local_faults.note(exc)
                raise LocalResourceError(str(exc)) from exc
            self._refused(url, exc)
            raise

    async def aclose(self) -> None:
        """Close the connections to the engines."""
        await self._wire.aclose()
        await self._control.aclose()

    def _phase_timeout(self, budget_s: float) -> httpx.Timeout:
        return httpx.Timeout(
            budget_s,
            connect=min(self._connect_timeout, budget_s),
            pool=min(self._pool_timeout, budget_s),
        )

    async def healthy(self, url: str) -> bool | None:
        """Health of an engine, or None when the check is inconclusive."""
        loop = asyncio.get_running_loop()
        started = [loop.time()]

        headers: dict[str, str] = {}
        guard: Trace | None = self.guard(url, headers).get("trace")

        async def trace(event: str, info: dict[str, Any]) -> None:
            if len(started) == 1:
                started.append(loop.time())
            if guard is not None:
                await guard(event, info)

        try:
            with self._watched(url):
                r = await self._control.get(
                    f"{url}{self.dialect.health_path}",
                    timeout=self._phase_timeout(self._health_timeout),
                    headers=headers,
                    extensions={"trace": trace},
                )
        except (httpx.PoolTimeout, LocalResourceError):
            return None
        except httpx.TimeoutException:
            if loop.time() - started[-1] > self._health_timeout * LATE_TIMEOUT_FACTOR:
                return None
            return False
        except httpx.HTTPError:
            return False
        return r.status_code == 200

    async def token_count(
        self, url: str, body: dict[str, Any], timeout_s: float, *, strict: bool = False
    ) -> int | None:
        """Prompt token count of a request, counted by an engine."""
        result = await self.tokenize(url, body, timeout_s, strict=strict)
        return None if result is None else result.count

    async def tokenize(
        self, url: str, body: dict[str, Any], timeout_s: float, *, strict: bool = False
    ) -> Tokenization | None:
        """Tokenization of a request's prompt by an engine."""
        dialect = self.dialect
        if dialect.tokenize_path is None:
            return None
        if "messages" in body and dialect.render_path is None and not dialect.tokenize_messages:
            return None
        model = body.get("model")
        connected = False

        def reached() -> None:
            nonlocal connected
            connected = True

        try:
            async with asyncio.timeout(timeout_s):
                if dialect.render_path is not None and "messages" in body:
                    rendered = await self._tokenize_call(
                        url,
                        dialect.render_path,
                        dialect.render_request(model, body),
                        timeout_s,
                        reached,
                    )
                    prompt = (
                        dialect.render_response(rendered) if isinstance(rendered, dict) else None
                    )
                    if prompt is None:
                        raise EngineError(
                            "tokenize", url, 502, f"{dialect.render_path} gave no rendered prompt"
                        )
                    request = dialect.rendered_tokenize_request(model, prompt, body)
                else:
                    request = dialect.tokenize_request(model, body)
                payload = await self._tokenize_call(
                    url, dialect.tokenize_path, request, timeout_s, reached
                )
        except (httpx.TimeoutException, TimeoutError) as exc:
            if not strict:
                return None
            if not connected and not isinstance(exc, httpx.TimeoutException):
                late = httpx.ConnectTimeout(f"no connection within {timeout_s:g}s")
                raise EngineError(
                    "tokenize", url, 504, f"connect exceeded {timeout_s:g}s"
                ) from late
            raise EngineError("tokenize", url, 504, f"exact count exceeded {timeout_s:g}s") from exc
        except httpx.HTTPError as exc:
            if strict:
                raise EngineError("tokenize", url, 502, str(exc)) from exc
            return None
        except EngineError:
            if strict:
                raise
            return None
        count = dialect.tokenize_response(payload)
        if count is None:
            if strict:
                raise EngineError("tokenize", url, 502, "response has no valid token count")
            return None
        token_ids = dialect.tokenize_token_ids(payload)
        return Tokenization(count, None if token_ids is None else tuple(token_ids))

    async def _tokenize_call(
        self,
        url: str,
        path: str,
        request: dict[str, Any],
        timeout_s: float,
        on_connected: Callable[[], None] | None = None,
    ) -> Any:
        headers = self._auth(None, url)
        with self._watched(url):
            r = await self._wire.post(
                f"{url}{path}",
                request,
                headers,
                timeout_s=timeout_s,
                on_connected=on_connected,
                vouch=self._voucher(url, headers),
            )
        if r.status_code != 200:
            raise EngineError("tokenize", url, r.status_code, reply=r.text)
        try:
            return r.json()
        except ValueError:
            raise EngineError("tokenize", url, 502, "invalid JSON response") from None

    def _prefill_leg(
        self, body: dict[str, Any], rendezvous: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        return prefill_leg(body, self.kv, self.dialect, rendezvous)

    def _tag(
        self, leg: dict[str, Any], headers: dict[str, str], request_id: str | None
    ) -> tuple[dict[str, Any], dict[str, str]]:
        if request_id is None:
            return leg, headers
        extra_headers, fields = self.dialect.request_id(request_id)
        names = {name.lower() for name in extra_headers}
        kept = {k: v for k, v in headers.items() if k.lower() not in names}
        return {**leg, **fields}, {**kept, **extra_headers}

    async def prefill(
        self,
        url: str,
        endpoint: str,
        body: dict[str, Any],
        headers: dict[str, str],
        *,
        request_id: str | None = None,
    ) -> PrefillResult:
        """Run the prefill leg and return its handoff descriptor."""
        result = await self.run_prefill(url, endpoint, body, headers, request_id=request_id)
        if result is None:
            raise TypeError(f"connector {self.kv.name!r} has no prefill descriptor")
        return result

    async def run_prefill(
        self,
        url: str,
        endpoint: str,
        body: dict[str, Any],
        headers: dict[str, str],
        rendezvous: dict[str, Any] | None = None,
        *,
        request_id: str | None = None,
    ) -> PrefillResult | None:
        """Run the prefill leg and return the handoff descriptor when the connector produces one."""
        leg = self._prefill_leg(body, rendezvous)
        if not self.kv.staged:
            r = await self._post_prefill(url, endpoint, leg, headers, request_id)
            if self.kv.concurrent:
                return None
            return self._prefill_result(r, url, endpoint, request_id)
        deadline = asyncio.get_running_loop().time() + self._prefill_timeout
        seat = await self._staged_step(
            "prefill", url, deadline, lambda _: self._claim(url, "prefill")
        )
        try:
            r = await self._post_prefill(url, endpoint, {**leg, **seat}, headers, request_id)
            result = self._prefill_result(r, url, endpoint, request_id)
            return await self._staged_step(
                "prefill",
                url,
                deadline,
                lambda left: self.kv.export(self._calls, url, seat, result, timeout_s=left),
            )
        finally:
            self.kv.release(url, "prefill", seat)

    def _prefill_result(
        self, r: WireResponse, url: str, endpoint: str, request_id: str | None
    ) -> PrefillResult:
        try:
            result = self.kv.prefill_result(
                r.json(), url=url, endpoint=endpoint, request_id=request_id
            )
            if result is None:
                raise ValueError("missing handoff parameters")
            return result
        except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
            raise EngineError(
                "prefill",
                url,
                200,
                f"{NO_HANDOFF_DETAIL}: invalid {self.kv.name} descriptor: {exc}",
            ) from exc

    def _claim(self, url: str, phase: HandoffPhase) -> Awaitable[dict[str, Any]]:
        return self.kv.claim(self._calls, url, phase)

    async def _staged_step(
        self,
        phase: HandoffPhase,
        url: str,
        deadline: float | None,
        step: Callable[[float], Awaitable[T]],
    ) -> T:
        left = self._prefill_timeout
        if deadline is not None:
            left = deadline - asyncio.get_running_loop().time()
        try:
            if left <= 0:
                raise TimeoutError
            async with asyncio.timeout(left):
                return await step(left)
        except TimeoutError as exc:
            if phase == "decode":
                raise
            raise httpx.ReadTimeout(
                f"prefill exceeded its {self._prefill_timeout:g}s elapsed deadline"
            ) from exc
        except HandoffStepError as exc:
            status = exc.status if exc.status >= 500 else 502
            detail = f"{NO_HANDOFF_DETAIL}: {exc.detail}"
            raise EngineError(phase, url, status, detail, exc.reply) from exc

    async def start_handoff(
        self,
        url: str,
        endpoint: str,
        body: dict[str, Any],
        headers: dict[str, str],
        *,
        producer: Mapping[str, Any] | None = None,
    ) -> HandoffLegs:
        """Start the prefill leg of a request and return its handoff."""

        def leg(rendezvous: dict[str, Any] | None) -> Awaitable[PrefillResult | None]:
            if rendezvous is None:
                return self.prefill(url, endpoint, body, headers)
            return self.run_prefill(url, endpoint, body, headers, rendezvous)

        return await HandoffLegs(self.kv, producer).start(leg)

    async def decode_handoff(
        self,
        handoff: HandoffLegs,
        url: str,
        endpoint: str,
        body: dict[str, Any],
        headers: dict[str, str],
        first_token_timeout_s: float | None = None,
        *,
        trailer: bool = False,
    ) -> AsyncGenerator[list[SseEvent], None]:
        """Stream the decode leg of a handoff as batches of SSE events."""
        leg = partial(
            self.decode,
            url,
            endpoint,
            body,
            headers,
            handoff.result,
            first_token_timeout_s=handoff.first_token_bound(first_token_timeout_s),
            rendezvous=handoff.rendezvous,
        )
        task = handoff.task
        extra: dict[str, Any] = {} if task is None else {"prefill": task}
        decode = leg(trailer=True, **extra) if trailer else leg(**extra)
        if task is None:
            try:
                async for batch in decode:
                    yield batch
            finally:
                handoff.close()
            return
        finished = False
        try:
            async for batch in decode:
                yield batch
            finished = True
        except EngineError as exc:
            failure = handoff.failure()
            if failure is not None:
                raise failure from exc
            raise
        finally:
            if not finished:
                await handoff.settle(cancel=True)
        await task

    async def _post_prefill(
        self,
        url: str,
        endpoint: str,
        leg: dict[str, Any],
        headers: dict[str, str],
        request_id: str | None,
    ) -> WireResponse:
        leg, headers = self._tag(leg, headers, request_id)
        headers = self._auth(headers, url)
        io_started = False

        def started() -> None:
            nonlocal io_started
            io_started = True

        try:
            async with asyncio.timeout(self._prefill_timeout):
                with self._watched(url):
                    r = await self._wire.post(
                        f"{url}{endpoint}",
                        leg,
                        headers,
                        timeout_s=self._prefill_timeout,
                        on_connection=started,
                        vouch=self._voucher(url, headers),
                    )
        except TimeoutError as exc:
            if not io_started:
                raise httpx.PoolTimeout(
                    f"prefill waited for a connection until its {self._prefill_timeout:g}s "
                    "elapsed deadline"
                ) from exc
            raise httpx.ReadTimeout(
                f"prefill exceeded its {self._prefill_timeout:g}s elapsed deadline"
            ) from exc
        if r.status_code != 200:
            raise EngineError("prefill", url, r.status_code, reply=r.text)
        return r

    async def decode(
        self,
        url: str,
        endpoint: str,
        body: dict[str, Any],
        headers: dict[str, str],
        kv_params: PrefillResult | None,
        first_token_timeout_s: float | None = None,
        *,
        request_id: str | None = None,
        rendezvous: dict[str, Any] | None = None,
        trailer: bool = False,
        prefill: asyncio.Future[Any] | None = None,
        lost: Callable[[], bool] | None = None,
        queued: Callable[[], bool] | None = None,
        on_queued_wait: Callable[[float], None] | None = None,
        leg_label: str = "decode",
    ) -> AsyncGenerator[list[SseEvent], None]:
        """Stream a decode leg or a one-token call as batches of SSE events.

        Past its first-token limit, a leg for which `queued` returns true keeps waiting, up to
        `QUEUED_LIMITS` limits in all. `on_queued_wait` then receives the seconds that the leg
        waited past its limit, once its first output arrives or the leg ends.
        """
        try:
            leg = self.kv.decode_body(
                body, result=kv_params, rendezvous=rendezvous, url=url, endpoint=endpoint
            )
        except (ValueError, TypeError) as exc:
            raise EngineError(leg_label, url, 502, f"invalid continuation: {exc}") from exc
        loop = asyncio.get_running_loop()
        budget_s = first_token_timeout_s or 0.0
        waiting = prefill is not None and not prefill.done()
        wait_s = getattr(self.kv, "decode_wait_s", 0.0) if waiting else 0.0
        if waiting:
            deadline = loop.time() + wait_s if wait_s > 0 else None
        else:
            deadline = loop.time() + budget_s if budget_s > 0 else None
        queue_end = (
            None if waiting or deadline is None else deadline + (QUEUED_LIMITS - 1) * budget_s
        )
        first = True
        limit_at: float | None = None

        def check_prefill(leg: asyncio.Future[Any]) -> None:
            if leg.cancelled() or leg.exception() is not None:
                raise EngineError(leg_label, url, 502, PREFILL_FAILED_DETAIL)

        def prefill_finished(leg: asyncio.Future[Any]) -> None:
            nonlocal waiting, deadline, queue_end
            check_prefill(leg)
            waiting = False
            deadline = loop.time() + budget_s if budget_s > 0 else None
            queue_end = None if deadline is None else deadline + (QUEUED_LIMITS - 1) * budget_s

        def extend() -> bool:
            """Move a queued leg's deadline on, or return False to time the leg out."""
            nonlocal deadline, limit_at
            now = loop.time()
            if waiting or queued is None or queue_end is None or now >= queue_end or not queued():
                return False
            if limit_at is None:
                limit_at = deadline
            deadline = min(queue_end, now + QUEUED_RECHECK_S)
            return True

        def end_queued_wait() -> None:
            nonlocal limit_at
            if limit_at is not None and on_queued_wait is not None:
                on_queued_wait(loop.time() - limit_at)
            limit_at = None

        async def first_batch(batches: AsyncIterator[list[SseEvent]]) -> list[SseEvent]:
            pending = asyncio.ensure_future(anext(batches))
            try:
                while True:
                    remaining = None if deadline is None else deadline - loop.time()
                    if remaining is not None and remaining <= 0:
                        if not extend():
                            raise TimeoutError
                        continue
                    watched: set[asyncio.Future[Any]] = {pending}
                    if waiting and prefill is not None:
                        watched.add(prefill)
                    await asyncio.wait(
                        watched, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
                    )
                    if pending.done():
                        return pending.result()
                    if waiting and prefill is not None and prefill.done():
                        prefill_finished(prefill)
            finally:
                if not pending.done():
                    pending.cancel()
                    with suppress(asyncio.CancelledError, StopAsyncIteration, httpx.HTTPError):
                        await pending

        started = False
        silent_tools = lost is not None and self.dialect.silent_tools(endpoint, leg)

        def gap() -> float | None:
            if (first and deadline is not None) or (silent_tools and (started or not first)):
                return None
            return self._read_timeout

        async def tool_batch(batches: AsyncIterator[list[SseEvent]]) -> list[SseEvent]:
            pending = asyncio.ensure_future(anext(batches))
            try:
                while True:
                    await asyncio.wait({pending}, timeout=self._read_timeout)
                    if pending.done():
                        return pending.result()
                    if lost is not None and lost():
                        detail = f"{STREAM_SILENCE_DETAIL} and was ejected as lost"
                        raise EngineError(leg_label, url, 504, detail)
            finally:
                if not pending.done():
                    pending.cancel()
                    with suppress(asyncio.CancelledError, StopAsyncIteration, httpx.HTTPError):
                        await pending

        async with AsyncExitStack() as stack:
            stack.callback(end_queued_wait)
            if self.kv.staged:
                try:
                    seat = await self._staged_step(
                        "decode", url, deadline, lambda _: self._claim(url, "decode")
                    )
                    stack.callback(self.kv.release, url, "decode", seat)
                    leg = {**leg, **seat}
                    if kv_params is not None and kv_params.producer_url != url:
                        await self._staged_step(
                            "decode",
                            url,
                            deadline,
                            lambda left: self.kv.restore(
                                self._calls, url, seat, kv_params, timeout_s=left
                            ),
                        )
                except TimeoutError as exc:
                    raise EngineError(
                        leg_label, url, 504, _first_token_detail(budget_s, 0)
                    ) from exc
            leg, headers = self._tag(leg, headers, request_id)
            headers = self._auth(headers, url)
            opening = stack.enter_async_context(
                self._wire.stream(
                    f"{url}{endpoint}", leg, headers, gap=gap, vouch=self._voucher(url, headers)
                )
            )
            try:
                # On Python 3.11, asyncio.wait_for can suppress a cancellation.
                async def connect() -> WireResponse:
                    task = asyncio.ensure_future(opening)
                    try:
                        while True:
                            remaining = None if deadline is None else deadline - loop.time()
                            if remaining is not None and remaining <= 0:
                                if not extend():
                                    raise TimeoutError
                                continue
                            await asyncio.wait({task}, timeout=remaining)
                            if task.done():
                                return task.result()
                    finally:
                        if not task.done():
                            task.cancel()
                            with suppress(asyncio.CancelledError, httpx.HTTPError):
                                await task

                with self._watched(url):
                    opened = asyncio.ensure_future(connect())
                    try:
                        if waiting and prefill is not None:
                            await asyncio.wait(
                                {opened, prefill}, return_when=asyncio.FIRST_COMPLETED
                            )
                            if not opened.done():
                                check_prefill(prefill)
                        r = await opened
                    finally:
                        if not opened.done():
                            opened.cancel()
                            with suppress(asyncio.CancelledError, TimeoutError, httpx.HTTPError):
                                await opened
            except TimeoutError as exc:
                raise EngineError(leg_label, url, 504, _first_token_detail(budget_s, 0)) from exc
            if r.status_code != 200:
                first = False
                detail = (await r.aread()).decode("utf-8", "replace")
                raise EngineError(leg_label, url, r.status_code, reply=detail)
            batches = await stack.enter_async_context(aclosing(sse_batches(r.aiter_bytes())))
            metadata = 0
            ended: tuple[str, str] | None = None
            while True:
                try:
                    if first and (deadline is not None or waiting):
                        batch = await first_batch(batches)
                    elif silent_tools and (started or not first):
                        batch = await tool_batch(batches)
                    else:
                        try:
                            batch = await anext(batches)
                        except httpx.ReadTimeout as exc:
                            if first and not started:
                                raise
                            if first:
                                raise EngineError(
                                    leg_label,
                                    url,
                                    504,
                                    _first_token_detail(self._read_timeout or 0.0, metadata),
                                ) from exc
                            detail = STREAM_SILENCE_DETAIL
                            if self._read_timeout is not None:
                                detail += (
                                    f": nothing arrived "
                                    f"within the {self._read_timeout:g}s read timeout"
                                )
                            raise EngineError(leg_label, url, 504, detail) from exc
                except StopAsyncIteration:
                    raise EngineError(leg_label, url, 502, STREAM_UNTERMINATED_DETAIL) from None
                except TimeoutError as exc:
                    raise EngineError(
                        leg_label,
                        url,
                        504,
                        _first_token_detail(wait_s if waiting else budget_s, metadata),
                    ) from exc
                relayed: list[SseEvent] = []
                for event in batch:
                    upstream_error = sse_error(event)
                    if upstream_error is not None:
                        if relayed:
                            yield relayed
                        status, detail = upstream_error
                        raise EngineError(leg_label, url, status, reply=detail)
                    if event.done:
                        if first:
                            if relayed:
                                yield relayed
                            detail = STREAM_EMPTY_DETAIL
                            kind, message = ended or ("", "")
                            if kind:
                                detail += f"; finish_reason {kind}"
                            raise EngineError(leg_label, url, 502, detail, message)
                        relayed.append(event)
                        if trailer:
                            relayed.extend(batch[batch.index(event) + 1 :])
                        yield relayed
                        if trailer:
                            async for rest in batches:
                                yield rest
                        return
                    if first:
                        if sse_token_bearing(event, self.dialect, endpoint):
                            first = False
                            end_queued_wait()
                        else:
                            metadata += 1
                            ended = sse_finish_reason(event) or ended
                            # SGLang tool parsers can hold back text after this chunk.
                            if self.dialect.role_chunk_with_output and sse_role_chunk(event):
                                started, waiting, deadline = True, False, None
                                end_queued_wait()
                    relayed.append(event)
                yield relayed

    async def probe_inference(
        self,
        url: str,
        *,
        prefill_url: str | None = None,
        deadline_s: float | None = None,
        producer: Mapping[str, Any] | None = None,
    ) -> InferenceProbe | None:
        """Send a one-token request through prefill and decode and return both outcomes."""
        if not self.model:
            return None
        prompt = f"{uuid4().hex} {_PROBE_PROMPT}"
        handoff = HandoffLegs(self.kv, producer)
        prefills: list[ProbeLeg] = []

        async def prefill_leg(rendezvous: dict[str, Any] | None) -> PrefillResult | None:
            found: list[PrefillResult] = []
            leg = self._probe_prefill(
                prefill_url or url, handoff=found, prompt=prompt, rendezvous=rendezvous
            )
            prefills.append(await _bounded(leg, deadline_s, LEG_TIMEOUT))
            return found[0] if found else None

        await handoff.start(prefill_leg)
        if handoff.task is None:
            prefill = prefills[0]
            if prefill_url is not None and (prefill.failed or prefill.inconclusive):
                handoff.close()
                return InferenceProbe(prefill=prefill, decode=ProbeLeg(inconclusive=True))
            try:
                decode = await _bounded(
                    self._probe_decode(url, kv_params=handoff.result, prompt=prompt),
                    deadline_s,
                    LEG_STREAM,
                )
            finally:
                handoff.close()
            return InferenceProbe(prefill=prefill, decode=decode)
        try:
            decode = await _bounded(
                self._probe_decode(url, prompt=prompt, rendezvous=handoff.rendezvous),
                handoff.first_token_bound(deadline_s),
                LEG_STREAM,
            )
            await handoff.settle(cancel=False)
        except BaseException:
            await handoff.settle(cancel=True)
            raise
        prefill = prefills[0]
        if prefill.failed or prefill.inconclusive:
            decode = ProbeLeg(inconclusive=True)
        return InferenceProbe(prefill=prefill, decode=decode)

    async def _probe_prefill(
        self,
        url: str,
        *,
        handoff: list[PrefillResult] | None = None,
        prompt: str = _PROBE_PROMPT,
        rendezvous: dict[str, Any] | None = None,
    ) -> ProbeLeg:
        body = self._prefill_leg({"model": self.model, "prompt": prompt}, rendezvous)
        seat: dict[str, Any] = {}
        try:
            if self.kv.staged:
                seat = await self._claim(url, "prefill")
                body = {**body, **seat}
            headers = self._auth(None, url)
            with self._watched(url):
                r = await self._control.post(
                    f"{url}{_PROBE_ENDPOINT}",
                    json=body,
                    timeout=self._phase_timeout(self._prefill_timeout),
                    headers=headers,
                    extensions=self.guard(url, headers),
                )
            if r.status_code != 200:
                return ProbeLeg(failed=_status_class(r.status_code))
            if self.kv.concurrent:
                return ProbeLeg()
            try:
                result = self.kv.prefill_result(
                    r.json(), url=url, endpoint=_PROBE_ENDPOINT, request_id=None
                )
                if result is None:
                    raise ValueError("missing handoff parameters")
            except (ValueError, TypeError, KeyError, IndexError, AttributeError):
                return ProbeLeg(failed=LEG_KV_HANDOFF)
            if self.kv.staged:
                result = await self.kv.export(
                    self._calls, url, seat, result, timeout_s=self._prefill_timeout
                )
        except (httpx.PoolTimeout, LocalResourceError):
            return ProbeLeg(inconclusive=True)
        except httpx.HTTPError as exc:
            return ProbeLeg(failed=leg_failure_class(exc))
        except HandoffStepError:
            return ProbeLeg(failed=LEG_KV_HANDOFF)
        finally:
            if self.kv.staged:
                self.kv.release(url, "prefill", seat)
        if handoff is not None:
            handoff.append(result)
        return ProbeLeg()

    async def _probe_decode(
        self,
        url: str,
        *,
        kv_params: PrefillResult | None = None,
        prompt: str = _PROBE_PROMPT,
        rendezvous: dict[str, Any] | None = None,
    ) -> ProbeLeg:
        body = {
            "model": self.model,
            "prompt": prompt,
            "max_tokens": 1,
            "stream": True,
            **self.dialect.decode_probe_extras(1),
        }
        body = self.kv.decode_body(
            body, result=kv_params, rendezvous=rendezvous, url=url, endpoint=_PROBE_ENDPOINT
        )
        timeouts = self._control.timeout.as_dict()
        timeouts["read"] = None
        seat: dict[str, Any] = {}
        try:
            if self.kv.staged:
                seat = await self._claim(url, "decode")
                body = {**body, **seat}
                if kv_params is not None and kv_params.producer_url != url:
                    await self.kv.restore(
                        self._calls, url, seat, kv_params, timeout_s=self._prefill_timeout
                    )
            headers = self._auth(None, url)
            async with self._control.stream(
                "POST",
                f"{url}{_PROBE_ENDPOINT}",
                json=body,
                headers=headers,
                timeout=httpx.Timeout(**timeouts),
                extensions=self.guard(url, headers),
            ) as r:
                if r.status_code != 200:
                    return ProbeLeg(failed=_status_class(r.status_code))
                bearing = False
                r.stream = _GapBoundStream(
                    r.stream, lambda: None if not bearing else self._read_timeout
                )
                async with aclosing(sse_events(r.aiter_bytes())) as events:
                    async for event in events:
                        if not bearing and sse_token_bearing(event, self.dialect):
                            bearing = True
                        if event.done:
                            return ProbeLeg() if bearing else ProbeLeg(failed=LEG_STREAM)
                return ProbeLeg(failed=LEG_STREAM)
        except (httpx.PoolTimeout, LocalResourceError):
            return ProbeLeg(inconclusive=True)
        except httpx.HTTPError as exc:
            if local_failure(exc):
                self._wire.local_faults.note(exc)
                return ProbeLeg(inconclusive=True)
            self._refused(url, exc)
            return ProbeLeg(failed=leg_failure_class(exc))
        except HandoffStepError:
            return ProbeLeg(failed=LEG_KV_HANDOFF)
        finally:
            if self.kv.staged:
                self.kv.release(url, "decode", seat)


def client_options(cfg: FleetConfig) -> dict[str, Any]:
    """Engine client options from a fleet configuration."""
    backend = load_backend(cfg.backend)
    return {
        "timeout_s": cfg.request_timeout_s,
        "prefill_timeout_s": cfg.prefill_timeout_s,
        "read_timeout_s": cfg.decode_read_timeout_s,
        "max_connections": cfg.max_connections,
        "control_connections": cfg.resolved_control_connections(),
        "pool_timeout_s": cfg.pool_timeout_s,
        "connect_timeout_s": cfg.connect_timeout_s,
        "health_timeout_s": cfg.health_timeout_s,
        "kv": backend.connector(cfg.connector),
        "dialect": backend.dialect,
        "model": cfg.model,
        "engine_api_key": cfg.resolve_engine_key(),
    }


def _first_token_detail(budget_s: float, metadata: int) -> str:
    if metadata:
        frames = f"{metadata} metadata frame" + ("s" if metadata != 1 else "")
        return f"{FIRST_OUTPUT_DETAIL} {budget_s:g}s: {frames} but no token"
    return f"{FIRST_OUTPUT_DETAIL} {budget_s:g}s: no frames at all"
