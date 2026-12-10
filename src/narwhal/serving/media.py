"""Media parts of chat requests: their types, image sizes and token estimates."""

from __future__ import annotations

import base64
import binascii
import json
import struct
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

# Media type of each content part type, and of each field that engines read whatever the type.
PART_MEDIA = {
    "image_url": "image",
    "input_image": "image",
    "image_pil": "image",
    "video_url": "video",
    "audio_url": "audio",
    "input_audio": "audio",
    "image_embeds": "embedding",
    "audio_embeds": "embedding",
    "video_embeds": "embedding",
    "prompt_embeds": "embedding",
}
# Content part types without media that vLLM parses, as text or as a tool name.
TEXT_PARTS = frozenset(
    {"text", "input_text", "output_text", "refusal", "thinking", "tool_reference"}
)
# One token for each 28 by 28 pixel patch, as in the Qwen2-VL and InternVL image processors.
PIXELS_PER_TOKEN = 784
# Tokens of a media part whose size the router can't read, such as an image at a web URL.
PART_TOKENS = 1000
# Weight of the latest engine count in the learned tokens per pixel and per part.
LEARNING_WEIGHT = 0.2
# Base64 characters of a data: URL that the router decodes to find the image size.
HEADER_CHARS = 1 << 18
_JPEG_FRAMES = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}


def part_media(part: dict[str, Any]) -> set[str]:
    """Media types that an engine can read from a content part."""
    found = {
        PART_MEDIA[name] for name, value in part.items() if name in PART_MEDIA and value is not None
    }
    kind = part.get("type")
    if isinstance(kind, str) and kind in PART_MEDIA:
        found.add(PART_MEDIA[kind])
    return found


def part_types(media_types: Iterable[str]) -> frozenset[str]:
    """Content part types of text and of the given media types."""
    tested = set(media_types)
    return TEXT_PARTS | {name for name, media in PART_MEDIA.items() if media in tested}


def _png(data: bytes) -> tuple[int, int] | None:
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        return struct.unpack(">II", data[16:24])
    return None


def _gif(data: bytes) -> tuple[int, int] | None:
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return struct.unpack("<HH", data[6:10])
    return None


def _webp(data: bytes) -> tuple[int, int] | None:
    if data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    kind = data[12:16]
    if kind == b"VP8 " and len(data) >= 30:
        width, height = struct.unpack("<HH", data[26:30])
        return width & 0x3FFF, height & 0x3FFF
    if kind == b"VP8L" and len(data) >= 25:
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3FFF) + 1, (bits >> 14 & 0x3FFF) + 1
    if kind == b"VP8X" and len(data) >= 30:
        return int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1
    return None


def _jpeg(data: bytes) -> tuple[int, int] | None:
    if data[:2] != b"\xff\xd8":
        return None
    at = 2
    while at + 4 <= len(data):
        if data[at] != 0xFF:
            return None
        marker = data[at + 1]
        if marker == 0xFF:
            at += 1
            continue
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            at += 2
            continue
        (length,) = struct.unpack(">H", data[at + 2 : at + 4])
        if marker in _JPEG_FRAMES and at + 9 <= len(data):
            height, width = struct.unpack(">HH", data[at + 5 : at + 9])
            return width, height
        at += 2 + length
    return None


def image_size(url: Any) -> tuple[int, int] | None:
    """Width and height of a PNG, JPEG, GIF or WebP image in a base64 data: URL, or None."""
    if not isinstance(url, str) or url[:5].lower() != "data:":
        return None
    header, _, text = url.partition(",")
    if not header.lower().endswith(";base64"):
        return None
    head = text[:HEADER_CHARS]
    try:
        data = base64.b64decode(head[: len(head) // 4 * 4])
    except (binascii.Error, ValueError):
        return None
    for read in (_png, _jpeg, _webp, _gif):
        if (size := read(data)) is not None:
            return size if min(size) > 0 else None
    return None


def _part_pixels(part: dict[str, Any]) -> int | None:
    for name in ("image_url", "input_image"):
        value = part.get(name)
        size = image_size(value.get("url") if isinstance(value, dict) else value)
        if size is not None:
            return size[0] * size[1]
    return None


@dataclass(frozen=True)
class PromptParts:
    """Text of the messages and tools of a chat body, and the pixels of each media part."""

    text: str
    pixels: tuple[int | None, ...]


def prompt_parts(body: dict[str, Any]) -> PromptParts:
    """Text and media parts of a chat body. A media part without a readable size has None."""
    text: list[str] = []
    pixels: list[int | None] = []
    for message in body.get("messages") or []:
        content = message.get("content", "") if isinstance(message, dict) else ""
        for part in content if isinstance(content, list) else [content]:
            if isinstance(part, dict) and part_media(part):
                pixels.append(_part_pixels(part))
            elif isinstance(part, dict) and isinstance(part.get("text"), str):
                text.append(part["text"])
            elif part is not None:
                text.append(part if isinstance(part, str) else str(part))
    tools = body.get("tools")
    if tools:
        text.append(json.dumps(tools, separators=(",", ":"), default=str))
    return PromptParts("".join(text), tuple(pixels))


class MediaTokens:
    """Tokens per pixel and per media part without a size, learned from engine counts."""

    def __init__(self) -> None:
        self.per_pixel = 1 / PIXELS_PER_TOKEN
        self.per_part = float(PART_TOKENS)
        self.pixel_counts = 0
        self.part_counts = 0

    def estimate(self, parts: PromptParts) -> float:
        """Tokens of the media parts of a prompt."""
        return sum(self.per_part if p is None else p * self.per_pixel for p in parts.pixels)

    def learn(self, parts: PromptParts, tokens: float) -> None:
        """Update a rate from the tokens that an engine counted for the media of a prompt."""
        known = sum(p for p in parts.pixels if p is not None)
        unsized = sum(p is None for p in parts.pixels)
        tokens = max(0.0, tokens)
        # The first count replaces the prior, and each later one moves the rate by a fraction.
        if unsized:
            seen = max(0.0, tokens - known * self.per_pixel) / unsized
            weight = LEARNING_WEIGHT if self.part_counts else 1.0
            self.per_part += weight * (seen - self.per_part)
            self.part_counts += 1
        elif known:
            weight = LEARNING_WEIGHT if self.pixel_counts else 1.0
            self.per_pixel += weight * (tokens / known - self.per_pixel)
            self.pixel_counts += 1
