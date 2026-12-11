"""Media parts of chat requests: their types, image sizes and token estimates."""

from __future__ import annotations

import base64
import binascii
import json
import math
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
# Starting tokens of an image: one for each 28 by 28 pixels, as the Qwen2-VL image processor
# makes, and a vision start and a vision end token around them. Counts correct both.
PIXELS_PER_TOKEN = 784
IMAGE_TOKENS = 2
# Pixels of an image whose size the router can't read, when serving.media_max_pixels is 0.
UNKNOWN_PIXELS = 1024 * 1024
# Most pixels that Pillow decodes: above twice Image.MAX_IMAGE_PIXELS, which is 89,478,485 in
# Pillow 12, it raises DecompressionBombError instead of decoding the image.
DECODED_PIXELS = 178_956_970
# Pixels of one unit of the per-pixel feature, which keeps the features of a similar size.
MEGAPIXEL = 1_000_000
# Weight that each engine count keeps for the next one, so that the last 20 or so counts matter.
FORGETTING = 0.95
# Weight of the starting estimate against the counts, in counts. It is small, so that counts of
# images of a few sizes outweigh it, and not 0, so that it settles what the counts leave open.
PRIOR_WEIGHT = 0.1
# Largest factor between a count and the estimate of its request, beyond which the count is cut.
SAMPLE_BAND = 2.0
# Largest factor by which one engine count can change the estimate of any request with images,
# give or take STEP_TOKENS for each image and each megapixel, so that a part at 0 can grow.
STEP_FACTOR = 1.5
STEP_TOKENS = 1.0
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


def has_media(body: dict[str, Any]) -> bool:
    """Whether the messages of a chat body have a media part."""
    for message in body.get("messages") or []:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list) and any(
            isinstance(part, dict) and part_media(part) for part in content
        ):
            return True
    return False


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


def _solve(matrix: list[list[float]], vector: list[float]) -> list[float] | None:
    """Solution of a small linear system by Gaussian elimination, or None if it is singular."""
    size = len(vector)
    rows = [[*matrix[i], vector[i]] for i in range(size)]
    for col in range(size):
        pivot = max(range(col, size), key=lambda r: abs(rows[r][col]))
        if abs(rows[pivot][col]) < 1e-12:
            return None
        rows[col], rows[pivot] = rows[pivot], rows[col]
        for r in range(size):
            if r != col:
                factor = rows[r][col] / rows[col][col]
                rows[r] = [a - factor * b for a, b in zip(rows[r], rows[col], strict=True)]
    return [rows[i][size] / rows[i][i] for i in range(size)]


def _dot(a: Iterable[float], b: Iterable[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


# Tokens of a request with media: a part per request, a part per image, and a part per megapixel.
PRIOR = (0.0, float(IMAGE_TOKENS), MEGAPIXEL / PIXELS_PER_TOKEN)


class MediaTokens:
    """Tokens of the media of a prompt, learned from engine counts.

    The estimate is `request + images * image + megapixels * pixel`, where `megapixels` sums the
    pixels of each image clamped to the sizes that the image processor makes. The router fits
    the three coefficients by least squares over the engine counts of requests whose image sizes
    it read: recent counts weigh more, the starting values weigh as a tenth of a count, and no
    coefficient goes below 0. Until counts span different sizes and numbers of images, the
    starting values decide how the fit splits a count between the parts. Two bounds keep one
    unusual request, such as a tiny image or many tools, from moving the estimate far: a count
    beyond twice or half its estimate counts as that limit, and one count changes the estimate of
    any request with images by at most `STEP_FACTOR`, give or take `STEP_TOKENS` for each image
    and each megapixel.
    """

    def __init__(self, min_pixels: int = 0, max_pixels: int = 0) -> None:
        self.min_pixels = min_pixels
        self.max_pixels = max_pixels
        self.coef = list(PRIOR)
        self._gram = [[0.0] * 3 for _ in range(3)]
        self._moment = [0.0] * 3
        floor = min_pixels / MEGAPIXEL
        # Every request with n images and P megapixels is (1, 1, floor) + (n - 1) * (0, 1, floor)
        # + (P - n * floor) * (0, 0, 1), so the change of its estimate lies within the changes
        # of these three, with the request part, the image part and the pixel part.
        self._corners = ((1.0, 1.0, floor), (0.0, 1.0, floor), (0.0, 0.0, 1.0))
        # The starting values count as requests with one or two images of a quarter and of one
        # megapixel, clamped to the sizes that the image processor makes.
        sizes = [self._clamp(n) / MEGAPIXEL for n in (MEGAPIXEL // 4, MEGAPIXEL)]
        self._prior_points = [(1.0, n, n * size) for n in (1.0, 2.0) for size in sizes]

    def _clamp(self, pixels: int | None) -> int:
        if pixels is None:
            return self.max_pixels or UNKNOWN_PIXELS
        pixels = max(pixels, self.min_pixels)
        return min(pixels, self.max_pixels) if self.max_pixels else pixels

    def _features(self, pixels: Iterable[int | None]) -> tuple[float, float, float]:
        clamped = [self._clamp(p) for p in pixels]
        return 1.0, float(len(clamped)), sum(clamped) / MEGAPIXEL

    def estimate(self, parts: PromptParts) -> float:
        """Tokens of the media parts of a prompt, with the tokens that a request with media adds."""
        return _dot(self.coef, self._features(parts.pixels)) if parts.pixels else 0.0

    def learn(self, parts: PromptParts, tokens: float) -> None:
        """Update the estimate from the tokens that an engine counted beyond the text estimate."""
        if not parts.pixels or None in parts.pixels or not math.isfinite(tokens):
            return
        features = self._features(parts.pixels)
        estimate = _dot(self.coef, features)
        tokens = min(max(tokens, estimate / SAMPLE_BAND), estimate * SAMPLE_BAND)
        for i in range(3):
            self._moment[i] = FORGETTING * self._moment[i] + features[i] * tokens
            for j in range(3):
                self._gram[i][j] = FORGETTING * self._gram[i][j] + features[i] * features[j]
        self.coef = self._bounded(self._fit())

    def _fit(self) -> list[float]:
        """Non-negative coefficients of the weighted least squares fit with the prior."""
        weight = PRIOR_WEIGHT / len(self._prior_points)
        points = self._prior_points
        matrix = [
            [self._gram[i][j] + weight * sum(x[i] * x[j] for x in points) for j in range(3)]
            for i in range(3)
        ]
        vector = [
            self._moment[i] + weight * sum(x[i] * _dot(PRIOR, x) for x in points) for i in range(3)
        ]
        best, lowest = [0.0] * 3, 0.0
        # The fit is convex, so the best of the solutions with each set of coefficients at 0
        # that keep the others non-negative is the constrained optimum.
        for mask in range(1, 8):
            free = [i for i in range(3) if mask >> i & 1]
            found = _solve([[matrix[i][j] for j in free] for i in free], [vector[i] for i in free])
            if found is None or min(found) < 0:
                continue
            coef = [0.0] * 3
            for i, value in zip(free, found, strict=True):
                coef[i] = value
            cost = _dot(coef, [_dot(row, coef) for row in matrix]) - 2 * _dot(coef, vector)
            if cost < lowest:
                best, lowest = coef, cost
        return best

    def _bounded(self, fit: list[float]) -> list[float]:
        """Coefficients the largest part of the way to a fit that changes no corner too much."""
        share = 1.0
        for corner in self._corners:
            old, new = _dot(self.coef, corner), _dot(fit, corner)
            high, low = old * STEP_FACTOR + STEP_TOKENS, old / STEP_FACTOR - STEP_TOKENS
            if new > high:
                share = min(share, (high - old) / (new - old))
            elif new < low:
                share = min(share, (old - low) / (old - new))
        return [a + share * (b - a) for a, b in zip(self.coef, fit, strict=True)]
