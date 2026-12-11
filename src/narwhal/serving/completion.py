"""Validation of completion bodies and assembly of a streamed answer into one response."""

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Sequence
from typing import Any

from ..engines.stream import SseEvent
from .media import DECODED_PIXELS, image_size, part_media, part_types

_INTEGER_FIELDS = ("n", "best_of", "max_tokens", "max_completion_tokens")
MAX_INTEGER = 2**63 - 1
MEDIA_FIELDS = ("image_url", "video_url", "audio_url")
INLINE_AUDIO = "WAV, FLAC, Ogg or MP3 audio in base64"
VIDEO_SOURCE = "video_url in messages must be a web URL from a host in serving.media_domains"
# Stricter than URL parsers, so that the engine cannot read another host from the same text.
_WEB_URL = re.compile(r"https?://([a-z0-9.-]+)(?::[0-9]+)?(?:[/?#][^\s\\]*)?", re.ASCII | re.I)
UNCOUNTED_RENDER_FIELDS = ("truncate_prompt_tokens", "documents", "reasoning_effort")


def output_cap(body: dict[str, Any]) -> int:
    """Output token limit of a request body, or 0 when the body sets none."""
    for name in ("max_completion_tokens", "max_tokens"):
        value = body.get(name)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return 0


def _multimodal(body: dict[str, Any]) -> bool:
    for message in body.get("messages") or []:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list) and any(
            not isinstance(part, dict) or part.get("type") != "text" for part in content
        ):
            return True
    return False


def cacheable_render(body: dict[str, Any]) -> bool:
    """Whether the tokenized prompt of a body can be matched against the prefix caches."""
    return not _multimodal(body) and all(
        body.get(field) is None for field in UNCOUNTED_RENDER_FIELDS
    )


def one_prompt(prompt: list[Any]) -> bool:
    """Whether a prompt array contains one prompt."""
    if len(prompt) == 1 and isinstance(prompt[0], str):
        return True
    token_ids = prompt[0] if len(prompt) == 1 and isinstance(prompt[0], list) else prompt
    return set(map(type, token_ids)) == {int}


def _media_allowed(url: Any, domains: Sequence[str]) -> bool:
    if not url:
        return True
    if not isinstance(url, str):
        return False
    web = _WEB_URL.fullmatch(url)
    return web is not None and web[1].lower() in domains


def _decoded(text: Any) -> bytes:
    try:
        return base64.b64decode(text, validate=True) if isinstance(text, str) else b""
    except binascii.Error:
        return b""


def _mpeg_frame(header: bytes) -> bool:
    """Whether 4 bytes are an MPEG audio frame header without reserved or invalid values."""
    if len(header) < 4 or header[0] != 0xFF or header[1] & 0xE0 != 0xE0:
        return False
    version, layer = header[1] >> 3 & 3, header[1] >> 1 & 3
    bitrate, rate = header[2] >> 4, header[2] >> 2 & 3
    return version != 1 and layer != 0 and bitrate != 15 and rate != 3


def _plain_audio(data: bytes) -> bool:
    """Whether data starts as a WAV, FLAC, Ogg or MP3 file."""
    if data[:4] == b"OggS" or (data[:4] in (b"RIFF", b"RF64", b"BW64") and data[8:12] == b"WAVE"):
        return True
    start = 0
    if data[:3] == b"ID3" and len(data) >= 10:
        # An ID3 tag can precede the audio. Its size is 4 bytes of 7 bits, plus any footer.
        size = sum((b & 0x7F) << 7 * (3 - i) for i, b in enumerate(data[6:10]))
        start = 10 + size + (10 if data[5] & 0x10 else 0)
    return data[start : start + 4] == b"fLaC" or _mpeg_frame(data[start : start + 4])


def _inline_error(name: str, value: Any) -> str | None:
    """Message for inline audio in another format or inline video, or None."""
    if name == "input_audio":
        data = value.get("data") if isinstance(value, dict) else value
        kind = value.get("format") if isinstance(value, dict) else None
        if kind is not None and not (isinstance(kind, str) and kind.isascii() and kind.isalnum()):
            return "input_audio.format in messages must contain only ASCII letters and digits"
    elif name == "video_url":
        return VIDEO_SOURCE
    elif name == "audio_url":
        header, _, data = value.partition(",")
        data = data if header.lower().endswith(";base64") else None
    elif name in ("image_url", "input_image"):
        size = image_size(value)
        if size is not None and size[0] * size[1] > DECODED_PIXELS:
            # Engines decode images with Pillow, which refuses this many pixels with an error.
            return (
                f"{name} in messages is an image of {size[0]} by {size[1]} pixels, more than "
                f"the {DECODED_PIXELS:,} that engines decode"
            )
        return None
    else:
        return None
    if _plain_audio(_decoded(data)):
        return None
    return f"{name} in messages must be {INLINE_AUDIO}"


def _media_error(
    messages: list[dict[str, Any]], domains: Sequence[str], media_types: Sequence[str], backend: str
) -> str | None:
    kinds = part_types(media_types)
    for message in messages:
        content = message.get("content")
        for part in content if isinstance(content, list) else [content]:
            if not isinstance(part, dict):
                continue
            if untested := sorted(part_media(part).difference(media_types)):
                return f"{untested[0]} input in messages is not supported by {backend}"
            if part.get("uuid") is not None:
                # An engine takes the media of a part with a uuid from a cache of other requests.
                return "uuid in messages is not supported: engines would reuse cached media"
            kind = part.get("type")
            if kind is not None and (not isinstance(kind, str) or kind not in kinds):
                shown = kind if isinstance(kind, str) else type(kind).__name__
                return f"content part type '{shown[:40]}' in messages is not supported by {backend}"
            # Engines read these fields whatever the type of the part.
            audio = part.get("input_audio")
            if audio is not None and (problem := _inline_error("input_audio", audio)):
                return problem
            for name in MEDIA_FIELDS:
                value = part.get(name)
                url = value.get("url") if isinstance(value, dict) else value
                if isinstance(url, str) and url[:5].lower() == "data:":
                    if problem := _inline_error(name, url):
                        return problem
                elif not _media_allowed(url, domains):
                    if name == "video_url":
                        return VIDEO_SOURCE
                    allowed = " or use a host in serving.media_domains" if domains else ""
                    return f"{name} in messages must be a data: URL{allowed}"
    return None


def completion_body_error(
    body: Any,
    reserved: tuple[str, ...] = (),
    media_domains: Sequence[str] = (),
    media_types: Sequence[str] = (),
    backend: str = "the backend",
) -> tuple[str, str | None] | None:
    """Message and parameter of the first invalid field in a completion body, or None."""
    if not isinstance(body, dict):
        return "the request body must be a JSON object", None
    model = body.get("model")
    if model is not None and not isinstance(model, str):
        return "model must be a string", "model"
    stream = body.get("stream")
    if stream is not None and not isinstance(stream, bool):
        return "stream must be a boolean", "stream"
    for name in _INTEGER_FIELDS:
        value = body.get(name)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
            return f"{name} must be an integer", name
        if value is not None and abs(value) > MAX_INTEGER:
            return f"{name} must fit in 64 bits", name
    prompt = body.get("prompt")
    if prompt is not None and not isinstance(prompt, str | list):
        return "prompt must be a string or an array", "prompt"
    if isinstance(prompt, list) and not one_prompt(prompt):
        return "prompt must contain one string or one array of token IDs", "prompt"
    embeds = body.get("prompt_embeds")
    # OpenAI clients send an empty prompt with prompt_embeds.
    if embeds and (prompt or (isinstance(embeds, list) and len(embeds) > 1)):
        return "prompt_embeds must be the only prompt", "prompt_embeds"
    messages = body.get("messages")
    if messages is not None:
        if not isinstance(messages, list):
            return "messages must be an array", "messages"
        if any(not isinstance(item, dict) for item in messages):
            return "every item in messages must be an object", "messages"
        if problem := _media_error(messages, media_domains, media_types, backend):
            return problem, "messages"
    # Older vLLM servers let this field choose the decoder that reads inline audio.
    if body.get("media_io_kwargs") is not None:
        return "media_io_kwargs is not supported: engines read media with their own settings", (
            "media_io_kwargs"
        )
    # The tokenize route doesn't take this field, so the router would count other media tokens.
    if body.get("mm_processor_kwargs") is not None:
        return (
            "mm_processor_kwargs is not supported: engines process media with their own settings",
            "mm_processor_kwargs",
        )
    for dotted in reserved:
        parent, _, key = dotted.partition(".")
        group = body.get(parent)
        if (not key and parent in body) or (isinstance(group, dict) and key in group):
            return f"{dotted} is reserved for Narwhal", parent
    if not stream:
        if body.get("audio") is not None:
            return "non-streaming audio output is not supported", "audio"
        if body.get("modalities") not in (None, ["text"]):
            return 'non-streaming modalities must be ["text"]', "modalities"
        tools = body.get("tools")
        if tools is not None:
            if not isinstance(tools, list) or any(not isinstance(tool, dict) for tool in tools):
                return "tools must be an array of objects", "tools"
            if any(tool.get("type", "function") != "function" for tool in tools):
                return "non-streaming tools must have type function", "tools"
    return None


def prompt_token_count(payload: dict[str, Any]) -> int | None:
    """Prompt token count that an engine reports in a stream frame, or None."""
    choices = payload.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices else None
    for found in (payload, choice if isinstance(choice, dict) else {}):
        ids = found.get("prompt_token_ids")
        if isinstance(ids, list):
            return len(ids)
    usage = payload.get("usage")
    count = usage.get("prompt_tokens") if isinstance(usage, dict) else None
    return count if type(count) is int and count >= 0 else None


def _fields(obj: dict[str, Any], allowed: set[str], context: str) -> None:
    if any(key not in allowed and value is not None for key, value in obj.items()):
        raise ValueError(f"unsupported field in non-streaming {context}")


def _strings(target: dict[str, Any], delta: dict[str, Any], fields: tuple[str, ...]) -> None:
    for field in fields:
        value = delta.get(field)
        if value is not None:
            if not isinstance(value, str):
                raise ValueError(f"non-streaming {field} must be a string")
            target[field] = (target.get(field) or "") + value


def _chat_delta(
    message: dict[str, Any], delta: dict[str, Any], tools: dict[int, dict[str, Any]]
) -> None:
    strings = ("content", "reasoning", "reasoning_content", "refusal")
    _fields(delta, {*strings, "role", "tool_calls", "function_call"}, "chat delta")
    if delta.get("role") not in (None, "assistant"):
        raise ValueError("non-streaming chat requires an assistant role")
    _strings(message, delta, strings)
    legacy = delta.get("function_call")
    if legacy is not None:
        if not isinstance(legacy, dict):
            raise ValueError("non-streaming function_call must be an object")
        _fields(legacy, {"name", "arguments"}, "function_call")
        _strings(
            message.setdefault("function_call", {"name": "", "arguments": ""}),
            legacy,
            ("name", "arguments"),
        )
    calls = delta.get("tool_calls")
    calls = [] if calls is None else calls
    if not isinstance(calls, list):
        raise ValueError("non-streaming tool_calls must be an array")
    for call in calls:
        if not isinstance(call, dict):
            raise ValueError("non-streaming tool call must be an object")
        _fields(call, {"index", "id", "type", "function"}, "tool call")
        index = call.get("index")
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            raise ValueError("non-streaming tool call requires a nonnegative index")
        if call.get("type") not in (None, "function"):
            raise ValueError("non-streaming tool calls require type function")
        tool = tools.setdefault(
            index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
        )
        _strings(tool, call, ("id",))
        function = call.get("function")
        if function is not None:
            if not isinstance(function, dict):
                raise ValueError("non-streaming tool function must be an object")
            _fields(function, {"name", "arguments"}, "tool function")
            _strings(tool["function"], function, ("name", "arguments"))


def reassemble(
    events: list[SseEvent], *, endpoint: str, choice_fields: tuple[str, ...] = ()
) -> dict[str, Any]:
    """Non-streaming completion response built from the SSE events of the decode stream."""
    chat = endpoint == "/v1/chat/completions"
    merged: dict[str, Any] = {"index": 0, "finish_reason": "stop"}
    message: dict[str, Any] = {"role": "assistant", "content": None}
    tools: dict[int, dict[str, Any]] = {}
    text: list[str] = []
    token_ids: list[int] = []
    out: dict[str, Any] = {}
    for event in events:
        if event.malformed:
            raise ValueError("non-streaming SSE data must be an object")
        obj = event.data
        if obj is None:
            continue
        out.update(
            {k: v for k, v in obj.items() if k not in ("choices", "object") and v is not None}
        )
        choices = obj.get("choices")
        choices = [] if choices is None else choices
        if not isinstance(choices, list) or len(choices) > 1:
            raise ValueError("non-streaming response requires one output sequence")
        for choice in choices:
            if (
                not isinstance(choice, dict)
                or isinstance(choice.get("index"), bool)
                or choice.get("index", 0) != 0
            ):
                raise ValueError("non-streaming choice must have index zero")
            _fields(
                choice,
                {
                    "index",
                    "finish_reason",
                    "stop_reason",
                    "token_ids",
                    "prompt_token_ids",
                    "logprobs",
                    "delta" if chat else "text",
                    *choice_fields,
                },
                "choice",
            )
            for key in ("finish_reason", "stop_reason", "prompt_token_ids", *choice_fields):
                if choice.get(key) is not None:
                    merged[key] = choice[key]
            if chat:
                delta = choice.get("delta")
                delta = {} if delta is None else delta
                if not isinstance(delta, dict):
                    raise ValueError("non-streaming chat delta must be an object")
                _chat_delta(message, delta, tools)
            else:
                piece = choice.get("text")
                if piece is not None:
                    if not isinstance(piece, str):
                        raise ValueError("non-streaming completion text must be a string")
                    text.append(piece)
            logprobs = choice.get("logprobs")
            if logprobs is not None:
                if not isinstance(logprobs, dict):
                    raise ValueError("non-streaming logprobs must be an object")
                allowed = (
                    {"content", "refusal"}
                    if chat
                    else {"tokens", "token_logprobs", "top_logprobs", "text_offset"}
                )
                _fields(logprobs, allowed, "logprobs")
                accumulated = merged.setdefault("logprobs", {})
                for key, values in logprobs.items():
                    if values is None:
                        accumulated.setdefault(key, None)
                    elif isinstance(values, list):
                        if accumulated.get(key) is None:
                            accumulated[key] = []
                        accumulated[key].extend(values)
                    else:
                        raise ValueError("non-streaming logprobs fields must be arrays")
            raw_ids = choice.get("token_ids")
            if isinstance(raw_ids, list):
                token_ids.extend(
                    t for t in raw_ids if isinstance(t, int) and not isinstance(t, bool)
                )
    if tools:
        if any(not tool["id"] or not tool["function"]["name"] for tool in tools.values()):
            raise ValueError("non-streaming tool call lacks an ID or function name")
        message["tool_calls"] = [tools[index] for index in sorted(tools)]
    if "function_call" in message and not message["function_call"]["name"]:
        raise ValueError("non-streaming function_call lacks a name")
    merged["message" if chat else "text"] = message if chat else "".join(text)
    out["object"] = "chat.completion" if chat else "text_completion"
    if token_ids:
        merged["token_ids"] = token_ids
    out["choices"] = [merged]
    return out
