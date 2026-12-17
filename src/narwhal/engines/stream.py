"""Parsing of the SSE streams sent by engines."""

from __future__ import annotations

import codecs
import json
import re
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass
from typing import Any

from .dialect import EngineDialect

_LINE_END = re.compile(r"\r\n|\r|\n")


@dataclass(slots=True)
class SseEvent:
    """One line of an SSE stream with its parsed JSON data."""

    line: str
    data: dict[str, Any] | None = None
    done: bool = False
    malformed: bool = False


def parse_event(line: str) -> SseEvent:
    """SSE event parsed from one line."""
    if not line.startswith("data:"):
        return SseEvent(line)
    payload = line[5:].strip()
    if payload == "[DONE]":
        return SseEvent(line, done=True)
    if not payload:
        return SseEvent(line)
    try:
        obj = json.loads(payload)
    except ValueError:
        return SseEvent(line, malformed=True)
    if not isinstance(obj, dict):
        return SseEvent(line, malformed=True)
    return SseEvent(line, obj)


class SseSplitter:
    """Incremental splitter of an SSE byte stream into lines."""

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._partial = ""
        self._cr = False

    def feed(self, chunk: bytes) -> list[str]:
        """Lines completed by a chunk."""
        return self._split(self._decoder.decode(chunk))

    def finish(self) -> list[str]:
        """Lines left at the end of the stream."""
        lines = self._split(self._decoder.decode(b"", final=True))
        if self._partial:
            lines.append(self._partial)
            self._partial = ""
        return lines

    def _split(self, text: str) -> list[str]:
        if not text:
            return []
        if self._cr and text.startswith("\n"):
            text = text[1:]
        self._cr = text.endswith("\r")
        lines = _LINE_END.split(self._partial + text)
        self._partial = lines.pop()
        return lines


async def sse_batches(chunks: AsyncIterator[bytes]) -> AsyncGenerator[list[SseEvent], None]:
    """SSE events of a byte stream, grouped by the chunk that carried them."""
    splitter = SseSplitter()
    async for chunk in chunks:
        batch = [parse_event(line) for line in splitter.feed(chunk) if line]
        if batch:
            yield batch
    tail = [parse_event(line) for line in splitter.finish() if line]
    if tail:
        yield tail


async def sse_events(chunks: AsyncIterator[bytes]) -> AsyncGenerator[SseEvent, None]:
    """SSE events of a byte stream."""
    async for batch in sse_batches(chunks):
        for event in batch:
            yield event


def event_object(line: str) -> dict[str, Any] | None:
    """JSON object of an SSE data line, or None for a line without one."""
    if not line.startswith("data:"):
        return None
    payload = line[5:].strip()
    if not payload or payload == "[DONE]":
        return None
    obj = json.loads(payload)
    if not isinstance(obj, dict):
        raise ValueError("SSE data must be an object")
    return obj


def event_choices(obj: dict[str, Any]) -> list[dict[str, Any]]:
    """Validated choices of an SSE data object."""
    choices = obj.get("choices", [])
    if not isinstance(choices, list) or any(not isinstance(choice, dict) for choice in choices):
        raise ValueError("SSE choices must be an array of objects")
    for choice in choices:
        delta = choice.get("delta")
        if delta is not None and not isinstance(delta, dict):
            raise ValueError("SSE delta must be an object")
    return choices


def token_ids(choices: list[dict[str, Any]]) -> tuple[int, ...] | None:
    """Token IDs carried by the choices, or None when a choice with output lacks valid IDs.

    An empty `token_ids` list adds no token: an engine can send a token's ID one chunk before
    its text, so the chunk that carries the text has no new ID.
    """
    tokens: list[int] = []
    for choice in choices:
        delta = choice.get("delta") or {}
        output = choice.get("text") or any(
            delta.get(field)
            for field in (
                "content",
                "reasoning",
                "reasoning_content",
                "tool_calls",
                "function_call",
                "refusal",
            )
        )
        raw = choice.get("token_ids")
        if raw is None:
            if output:
                return None
            continue
        if not isinstance(raw, list) or not all(
            isinstance(token, int) and not isinstance(token, bool) and token >= 0 for token in raw
        ):
            return None
        tokens.extend(raw)
    return tuple(tokens)


def _text_parts(event: SseEvent) -> list[str]:
    if event.data is None:
        return []
    parts = []
    for choice in event.data.get("choices", []) or []:
        text = choice.get("text")
        if text is None:
            delta = choice.get("delta") or {}
            text = delta.get("content") or delta.get("reasoning_content") or delta.get("tool_calls")
        if text:
            parts.append(text)
    return parts


def _chat_deltas(event: SseEvent, *, role: bool) -> bool:
    choices = (event.data or {}).get("choices")
    return isinstance(choices, list) and any(
        isinstance(choice, dict)
        and isinstance(choice.get("delta"), dict)
        and (choice["delta"].get("role") is not None) is role
        for choice in choices
    )


def _completion_text(event: SseEvent) -> bool:
    choices = (event.data or {}).get("choices")
    return isinstance(choices, list) and any(
        isinstance(choice, dict) and isinstance(choice.get("text"), str) for choice in choices
    )


def _has_logprobs(event: SseEvent) -> bool:
    choices = (event.data or {}).get("choices") or []
    return any(choice.get("logprobs") for choice in choices if isinstance(choice, dict))


def sse_token_count(event: SseEvent) -> int:
    """Number of choices in an event that carry output."""
    return len(_text_parts(event))


def sse_token_ids(event: SseEvent) -> tuple[int, ...] | None:
    """Token IDs carried by an event, or None when they are missing or invalid."""
    if event.data is None:
        return ()
    try:
        return token_ids(event_choices(event.data))
    except ValueError:
        return None


def sse_finished(event: SseEvent) -> bool:
    """Whether an event carries a finish reason."""
    obj = event.data
    if obj is None:
        return False
    choices = obj.get("choices")
    return isinstance(choices, list) and any(
        isinstance(choice, dict) and choice.get("finish_reason") is not None for choice in choices
    )


def _aborted(event: SseEvent) -> bool:
    return any(
        choice.get("finish_reason") is not None
        and (not isinstance(choice["finish_reason"], str) or choice["finish_reason"] == "abort")
        for choice in (event.data or {})["choices"]
        if isinstance(choice, dict)
    )


def sse_finish_reason(event: SseEvent) -> tuple[str, str] | None:
    """Finish reason and message of the first finished choice."""
    obj = event.data
    choices = obj.get("choices") if obj is not None else None
    if not isinstance(choices, list):
        return None
    for choice in choices:
        reason = choice.get("finish_reason") if isinstance(choice, dict) else None
        if isinstance(reason, str) and reason:
            return reason, ""
        if isinstance(reason, dict) and reason:
            return str(reason.get("type") or "unknown"), str(reason.get("message") or "")
    return None


def sse_token_bearing(event: SseEvent, dialect: EngineDialect, endpoint: str | None = None) -> bool:
    """Whether an event carries output tokens in the dialect of its engine."""
    if dialect.token_ids if endpoint is None else dialect.streams_token_ids(endpoint):
        ids = sse_token_ids(event)
        return ids is None or bool(ids)
    if sse_token_count(event) > 0:
        return True
    # TensorRT-LLM sends a chunk at each decoding step. The text is empty for some tokens, such as
    # a token that holds part of a multi-byte character or one whose text a tool parser holds
    # back. SGLang sends empty chat chunks when logprobs are on.
    if not sse_finished(event):
        chat = _chat_deltas(event, role=False)
        if dialect.empty_token_chunks and (chat or _completion_text(event)):
            return True
        if chat and _has_logprobs(event):
            return True
    # SGLang sends a finish reason without text for an aborted chat stream.
    return sse_finished(event) and (not dialect.token_ids or not _aborted(event))


def sse_role_chunk(event: SseEvent) -> bool:
    """Whether an event starts an assistant message."""
    return _chat_deltas(event, role=True)


def rewrite_sse(event: SseEvent, *, strip: tuple[str, ...]) -> str:
    """SSE line of an event with the named fields removed."""
    obj = event.data
    if obj is None:
        return event.line
    choices = [c for c in obj.get("choices", []) or [] if isinstance(c, dict)]
    for name in strip:
        obj.pop(name, None)
        for choice in choices:
            choice.pop(name, None)
    return "data: " + json.dumps(obj, separators=(",", ":"))


def sse_error(event: SseEvent) -> tuple[int, str] | None:
    """Status and detail of an error reported inside an event."""
    obj = event.data
    if obj is None or obj.get("error") is None:
        return None
    error = obj["error"]
    status = 500
    detail = "engine returned an SSE error"
    if isinstance(error, dict):
        code = error.get("code")
        if isinstance(code, int) and not isinstance(code, bool) and 400 <= code <= 599:
            status = code
        message = error.get("message")
        if isinstance(message, str) and message.strip():
            detail = message.strip()
        elif error:
            detail = json.dumps(error, sort_keys=True, separators=(",", ":"))
    elif isinstance(error, str) and error.strip():
        detail = error.strip()
    else:
        detail = json.dumps(error, sort_keys=True, separators=(",", ":"))
    return status, detail
