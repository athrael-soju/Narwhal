"""Prompt sizing and prefix cache evidence of a request."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

import httpx

from ...engines.client import EngineError
from ...engines.prefix import CacheNamespace, non_negative_ints, prefix_identities
from ...types import Instance, Request
from ..completion import cacheable_render, message_text
from ..retry import transient

if TYPE_CHECKING:
    from ...config.model import EngineContract
    from .routing import NarwhalRouter

log = logging.getLogger("narwhal.router")

HASH_THREAD_TOKENS = 8192
TOKENIZE_BACKOFF_S = 1.0
TOKENIZE_BACKOFF_MAX_S = 30.0
# Weight of the latest engine count in the tokens per media part.
MEDIA_TOKENS_WEIGHT = 0.2


def _slow(exc: EngineError) -> bool:
    """Whether a count failed because the engine answered too late."""
    return isinstance(exc.__cause__, TimeoutError | httpx.ReadTimeout | httpx.WriteTimeout)


def _hash_prompt(
    namespace: CacheNamespace | None, token_ids: Sequence[int], sizes: set[int]
) -> dict[int, list[bytes]]:
    if namespace is None:
        return {}
    try:
        return prefix_identities(namespace, token_ids, len(token_ids) - 1, sizes)
    except ValueError:
        return {}


class RequestSizer:
    """Sizer that counts prompt tokens and matches the prompt against the engine caches."""

    def __init__(self, router: NarwhalRouter) -> None:
        self.router = router
        self._turn = 0
        self.backoff: dict[str, tuple[int, float]] = {}
        self._contract: EngineContract | None = None
        self._fingerprint = ""
        self.media_tokens: float | None = None

    async def size(
        self, body: dict[str, Any]
    ) -> tuple[int, dict[str, int], dict[str, int], dict[int, list[bytes]]]:
        """Prompt token count of a body and its prefix cache evidence on each engine."""
        prompt = body.get("prompt")
        if (
            "messages" not in body
            and isinstance(prompt, list)
            and prompt
            and non_negative_ints(prompt)
        ):
            return len(prompt), *(await self._cache_evidence(body, prompt))
        media = message_text(body)[1] if "messages" in body else 0
        if self.router.cfg.tokenize:
            live = self.router.scheduler.live_instances()
            attempts = min(len(live), self.router.cfg.serving.max_attempts)
            tried: set[str] = set()
            for attempt in range(1, attempts + 1):
                live = [inst for inst in live if inst.iid in self.router.membership]
                engine = self._tokenize_engine(live, tried)
                tried.add(engine.iid)
                try:
                    got = await self.router.engines.tokenize(
                        engine.url, body, self.router.cfg.tokenize_timeout_s, strict=True
                    )
                except EngineError as exc:
                    if media and _slow(exc):
                        # Engines process the media to count its tokens, which can take longer.
                        log.warning("estimated a media prompt: %s", exc)
                        break
                    self._count_failed(engine, exc)
                    untried = [
                        inst
                        for inst in live
                        if inst.iid in self.router.membership and inst.iid not in tried
                    ]
                    if attempt == attempts or not transient(exc) or not untried:
                        raise
                    continue
                if got is None:
                    break
                self.backoff.pop(engine.iid, None)
                if media:
                    self._learn_media(body, got.count, media)
                if got.token_ids is None:
                    return got.count, {}, {}, {}
                return got.count, *(await self._cache_evidence(body, got.token_ids))
        return self.estimate_length(body), {}, {}, {}

    def _count_failed(self, engine: Instance, exc: EngineError) -> None:
        if engine.iid not in self.router.membership:
            return
        failures = self.backoff.get(engine.iid, (0, 0.0))[0] + 1
        delay = min(TOKENIZE_BACKOFF_S * 2 ** min(failures - 1, 16), TOKENIZE_BACKOFF_MAX_S)
        self.backoff[engine.iid] = (failures, self.router._clock() + delay)
        cause = exc.__cause__
        evidence = cause if isinstance(cause, httpx.HTTPError | TimeoutError) else exc
        self.router.verifier.leg_failed(engine.iid, evidence)

    def _tokenize_engine(self, live: list[Instance], tried: set[str]) -> Instance:
        now = self.router._clock()
        live = [i for i in live if i.iid not in tried]
        candidates = [i for i in live if self.backoff.get(i.iid, (0, 0.0))[1] <= now] or live
        self._turn += 1
        start = self._turn % len(candidates)
        ordered = candidates[start:] + candidates[:start]
        return min(ordered, key=lambda i: len(i.prefill) + len(i.decode))

    def prefix_cache_evidence(
        self, body: dict[str, Any], token_ids: Sequence[int]
    ) -> tuple[dict[str, int], dict[str, int], dict[int, list[bytes]]]:
        """Cached tokens, view sequences and matched identities of a tokenized prompt."""
        return self.router.residency.match(_hash_prompt(*self._evidence_inputs(body, token_ids)))

    async def _cache_evidence(
        self, body: dict[str, Any], token_ids: Sequence[int]
    ) -> tuple[dict[str, int], dict[str, int], dict[int, list[bytes]]]:
        inputs = self._evidence_inputs(body, token_ids)
        if len(inputs[1]) > HASH_THREAD_TOKENS:
            by_size = await asyncio.to_thread(_hash_prompt, *inputs)
        else:
            by_size = _hash_prompt(*inputs)
        return self.router.residency.match(by_size)

    def _evidence_inputs(
        self, body: dict[str, Any], token_ids: Sequence[int]
    ) -> tuple[CacheNamespace | None, Sequence[int], set[int]]:
        contract = self.router.cfg.engine_contract
        sizes = self.router.residency.block_sizes()
        if (
            contract is None
            or not sizes
            or len(token_ids) < 2
            or not cacheable_render(body)
            or contract.speculative_config not in ("", "disabled")
        ):
            return None, (), set()
        if contract is not self._contract:
            self._contract, self._fingerprint = contract, contract.fingerprint()
        salt = body.get("cache_salt")
        namespace = CacheNamespace(
            self.router.cfg.model,
            self._fingerprint,
            None,
            salt if isinstance(salt, str) else None,
        )
        return namespace, token_ids, sizes

    def recheck_cache_evidence(self, request: Request, fresh_s: float = 0.0) -> None:
        """Match a request against the cache views again unless its last check is fresh."""
        now = self.router._clock()
        checked = request.cache_checked_at
        if (
            checked is not None
            and 0.0 <= now - checked < fresh_s
            and all(
                (view := self.router.residency.views.get(iid)) is not None and view.known
                for iid in request.cached_tokens
            )
        ):
            return
        request.cache_checked_at = now
        before = dict(request.cached_tokens)
        cached, sequences, _ = self.router.residency.match(
            request.cache_identities, engines=request.cached_tokens.keys()
        )
        for iid in list(request.cached_tokens):
            if iid in cached:
                request.cached_tokens[iid] = cached[iid]
                if iid in sequences:
                    request.cache_sequences[iid] = sequences[iid]
            else:
                del request.cached_tokens[iid]
                request.cache_sequences.pop(iid, None)
        if request.cached_tokens != before:
            self.router.controller.demand.reprice_arrival(request)

    def _learn_media(self, body: dict[str, Any], count: int, media: int) -> None:
        text = message_text(body)[0]
        seen = max(0.0, count - len(text) / self.router.cfg.chars_per_token) / media
        last = self.media_tokens
        self.media_tokens = seen if last is None else last + MEDIA_TOKENS_WEIGHT * (seen - last)

    def estimate_length(self, body: dict[str, Any]) -> int:
        """Prompt token count estimated from the text and the media parts of a body."""
        raw = body.get("prompt")
        media = 0
        if raw is None:
            raw, media = message_text(body)
        if isinstance(raw, list):
            return len(raw)
        text = int(len(str(raw)) / self.router.cfg.chars_per_token)
        return max(1, text + round(media * (self.media_tokens or 0.0)))
