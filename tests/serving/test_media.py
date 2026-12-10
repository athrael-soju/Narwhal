"""Tests for chat requests with media: tested media types, prompt length and the body limit."""

from __future__ import annotations

import base64
import json
import logging
import struct

import httpx
import pytest

from narwhal import backends
from narwhal.engines.client import EngineError
from narwhal.serving.media import MediaTokens, PromptParts, image_size

from .conftest import HANG, chunk, sse

pytestmark = pytest.mark.anyio

IMAGE = {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}
VIDEO = {"type": "video_url", "video_url": {"url": "https://media.example/a.mp4"}}
AUDIO = {"type": "input_audio", "input_audio": {"data": "UklGRiQAAABXQVZF", "format": "wav"}}
EMBEDDING = {"type": "image_embeds", "image_embeds": "AAAA"}
UNTESTED = [
    pytest.param(name, part, media, id=f"{name}-{media}")
    for name in backends.names()
    for media, part in (
        ("image", IMAGE),
        ("video", VIDEO),
        ("audio", AUDIO),
        ("embedding", EMBEDDING),
    )
    if media not in backends.load(name).dialect.media_types
]
TEXT = "What is in the picture?"
# Smallest and largest image of the Qwen2-VL image processor in transformers 5, in pixels.
MIN_PIXELS, MAX_PIXELS = 56 * 56, 28 * 28 * 1280
# Image sizes of tools/measurement/media_check.py, from 448 to 1024 pixels wide.
SIZES = [(448, 224), (530, 397), (612, 306), (694, 520), (777, 388), (859, 644), (941, 470)]
SIZES.append((1024, 768))
# Largest factor by which one count may change an estimate.
STEP = 1.5


def chat(*parts: object, text: str = TEXT) -> dict[str, object]:
    """Chat request with a text part followed by the given parts."""
    content = [{"type": "text", "text": text}, *parts]
    return {"messages": [{"role": "user", "content": content}], "max_tokens": 4}


def image(size: int) -> dict[str, object]:
    """Image part whose data URL holds a number of base64 characters."""
    return {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * size}}


def png(width: int, height: int, pad: int = 0) -> dict[str, object]:
    """Image part with the header of a PNG of a size, padded with base64 characters."""
    head = (
        b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", width, height)
    )
    url = "data:image/png;base64," + base64.b64encode(head + bytes(8)).decode() + "A" * pad
    return {"type": "image_url", "image_url": {"url": url}}


def qwen(*pixels: int, overhead: int = 20) -> float:
    """Media tokens of a Qwen2-VL engine: a template overhead, 2 tokens and 1 per 784 pixels."""
    return overhead + sum(2 + min(max(p, MIN_PIXELS), MAX_PIXELS) / 784 for p in pixels)


def prior(*pixels: int) -> float:
    """Media tokens that the router estimates before any count."""
    return qwen(*pixels, overhead=0)


def text_tokens(body: dict[str, object]) -> float:
    """Tokens that the router estimates for the text and tools of a chat body."""
    tools = json.dumps(body["tools"], separators=(",", ":")) if body.get("tools") else ""
    return len(TEXT + tools) / 3.8


@pytest.mark.parametrize(("backend", "part", "media"), UNTESTED)
async def test_untested_media_answers_400(
    build, connect, make_config, engines, journal, backend, part, media
):
    client = await connect(build(make_config(backend=backend, tokenize=True)))

    response = await client.post("/v1/chat/completions", json=chat(part))

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["message"] == f"{media} input in messages is not supported by {backend}"
    assert error["param"] == "messages"
    assert engines.requests == []
    assert journal()[0]["terminal"] == "invalid"


@pytest.mark.parametrize(
    "part",
    [
        pytest.param({"type": "text", "text": "a", "video_url": {"url": "data:,a"}}, id="text"),
        pytest.param({"video_url": {"url": "https://media.example/a.mp4"}}, id="no-type"),
        pytest.param({"type": "image_url", "image_url": None, "input_audio": {}}, id="image"),
    ],
)
async def test_media_fields_count_whatever_the_part_type(client, engines, part):
    response = await client.post("/v1/chat/completions", json=chat(part))

    assert response.status_code == 400
    assert response.json()["error"]["message"].endswith(
        "input in messages is not supported by vllm"
    )
    assert engines.requests == []


@pytest.mark.parametrize("backend", backends.names())
async def test_null_media_fields_on_a_text_part_reach_the_engines(
    build, connect, make_config, engines, backend
):
    client = await connect(build(make_config(backend=backend)))
    part = {"type": "text", "text": "hi", "image_url": None, "input_audio": None}

    response = await client.post("/v1/chat/completions", json=chat(part))

    # The fake engines answer in the vLLM format, which some backends' parsers refuse.
    assert response.status_code != 400
    assert engines.requests


@pytest.mark.parametrize("kind", ["input_text", "output_text", "refusal", "thinking"])
async def test_text_part_types_pass(client, kind):
    response = await client.post("/v1/chat/completions", json=chat({"type": kind, "text": "a"}))

    assert response.status_code == 200


@pytest.mark.parametrize(
    "part",
    [
        pytest.param({"type": "file", "file": {"file_data": "data:,a"}}, id="file"),
        pytest.param({"type": "input_video", "video_url": None}, id="input-video"),
        pytest.param({"type": "video", "video": "data:video/mp4;base64,AAAA"}, id="video"),
        pytest.param({"type": ["text"], "text": "a"}, id="not-a-string"),
    ],
)
async def test_other_part_types_answer_400(client, engines, part):
    response = await client.post("/v1/chat/completions", json=chat(part))

    assert response.status_code == 400
    assert response.json()["error"]["message"].startswith("content part type ")
    assert engines.requests == []


@pytest.mark.parametrize(
    "part",
    [
        pytest.param({**IMAGE, "uuid": "x"}, id="with-data"),
        pytest.param({"type": "image_url", "image_url": None, "uuid": "another"}, id="cached"),
        pytest.param({"type": "text", "text": "a", "uuid": "x"}, id="text"),
    ],
)
async def test_a_part_with_a_uuid_answers_400(client, engines, part):
    response = await client.post("/v1/chat/completions", json=chat(part))

    assert response.status_code == 400
    message = response.json()["error"]["message"]
    assert message == "uuid in messages is not supported: engines would reuse cached media"
    assert engines.requests == []


async def test_mm_processor_kwargs_answers_400(client, engines):
    body = {**chat(IMAGE), "mm_processor_kwargs": {"min_pixels": 4_000_000}}

    response = await client.post("/v1/chat/completions", json=body)

    assert response.status_code == 400
    assert response.json()["error"]["param"] == "mm_processor_kwargs"
    assert engines.requests == []


async def test_an_image_reaches_vllm_engines(client, engines):
    body = chat(IMAGE)

    response = await client.post("/v1/chat/completions", json=body)

    assert response.status_code == 200
    assert [engines.legs(host)[0]["messages"] for host in ("p0", "d0")] == [body["messages"]] * 2


async def test_one_untested_part_refuses_a_request_with_several_images(client, engines):
    response = await client.post("/v1/chat/completions", json=chat(IMAGE, IMAGE, VIDEO))

    assert response.status_code == 400
    assert engines.requests == []


async def test_the_engine_counts_the_tokens_of_an_image(
    build, connect, make_config, engines, journal
):
    client = await connect(build(make_config(tokenize=True)))
    body = chat(png(640, 480, 400_000))
    for host in ("p0", "d0"):
        engines.queue(f"{host}/tokenize", (200, {"count": 400}))

    response = await client.post("/v1/chat/completions", json=body)

    assert response.status_code == 200
    [row] = journal()
    assert (row["input_len"], row["input_len_source"]) == (400, "engine")
    assert row["input_estimate"] == int(len(TEXT) / 3.8) + round(prior(640 * 480))
    sent = [body for _, path, body in engines.requests if path == "/tokenize"]
    assert sent[0]["messages"] == body["messages"]


async def test_the_estimate_reads_the_image_sizes(build, connect, make_config, journal):
    client = await connect(build(make_config()))

    response = await client.post("/v1/chat/completions", json=chat(png(640, 480), png(28, 28)))

    assert response.status_code == 200
    [row] = journal()
    assert row["input_len_source"] == "estimate"
    # The processor scales the 28 by 28 image up to its smallest size.
    assert row["input_len"] == int(len(TEXT) / 3.8) + round(prior(640 * 480, MIN_PIXELS))
    assert "usage" not in response.json()


async def test_an_image_of_unknown_size_counts_as_the_largest(build, connect, make_config, journal):
    client = await connect(build(make_config()))

    await client.post("/v1/chat/completions", json=chat(image(400_000)))

    assert journal()[0]["input_len"] == int(len(TEXT) / 3.8) + round(prior(MAX_PIXELS))


async def test_the_estimate_learns_past_a_tiny_first_image(
    build, connect, make_config, engines, journal
):
    client = await connect(build(make_config(tokenize=True)))
    shapes = [(1, 1), *SIZES, *SIZES]

    for n, (width, height) in enumerate(shapes):
        text = "Describe it." if n == 0 else TEXT
        count = round(len(text) / 3.8 + qwen(width * height))
        engines.queued.clear()
        for host in ("p0", "d0"):
            engines.queue(f"{host}/tokenize", (200, {"count": count}))
        response = await client.post(
            "/v1/chat/completions", json=chat(png(width, height), text=text)
        )
        assert response.status_code == 200

    rows = journal()
    assert [row["input_len_source"] for row in rows] == ["engine"] * len(shapes)
    for row in rows[3:]:
        assert abs(row["input_estimate"] - row["input_len"]) <= 0.25 * row["input_len"]


def errors(media: MediaTokens, counts: list[tuple[tuple[int, ...], float]]) -> list[float]:
    """Relative error of the estimate of each count before the estimator learns it."""
    found = []
    for pixels, tokens in counts:
        parts = PromptParts("", pixels)
        found.append(abs(media.estimate(parts) - tokens) / tokens)
        media.learn(parts, tokens)
    return found


def test_a_model_with_a_fixed_number_of_tokens_per_image_converges():
    counts = [((w * h,), 20.0 + 256) for w, h in [(1, 1), *SIZES * 5]]

    found = errors(MediaTokens(), counts)

    assert max(found[32:]) <= 0.25


def test_several_images_in_a_request_converge():
    shapes = [(SIZES[n % 8][0] * SIZES[n % 8][1],) * (1 + n % 3) for n in range(24)]

    found = errors(MediaTokens(), [(pixels, qwen(*pixels)) for pixels in shapes])

    assert max(found[8:]) <= 0.1


PROBES = [(MIN_PIXELS,), (300_000,), (MAX_PIXELS,), (100_000, 800_000), (MIN_PIXELS,) * 4]


@pytest.mark.parametrize(
    ("pixels", "extra"),
    [
        pytest.param((1,), 0.0, id="tiny-image"),
        pytest.param((40_000_000,), 0.0, id="huge-image"),
        pytest.param((300_000,), 1500.0, id="ten-tools"),
        pytest.param((300_000,), 4000.0, id="undercounted-system-prompt"),
        pytest.param((300_000,), -4000.0, id="overcounted-system-prompt"),
        pytest.param((MAX_PIXELS,), -1000.0, id="fixed-tokens-per-image"),
    ],
)
def test_one_unusual_count_moves_the_estimate_a_bounded_factor(pixels, extra):
    media = MediaTokens()
    errors(media, [((w * h,), qwen(w * h)) for w, h in SIZES * 3])
    before = [media.estimate(PromptParts("", probe)) for probe in PROBES]

    media.learn(PromptParts("", pixels), qwen(*pixels) + extra)

    bound = STEP * (1 + 1e-9)
    for probe, old in zip(PROBES, before, strict=True):
        assert old / bound <= media.estimate(PromptParts("", probe)) <= old * bound
    assert max(errors(media, [((w * h,), qwen(w * h)) for w, h in SIZES])[2:]) <= 0.25


async def slow(router, cause: BaseException) -> None:
    """Make every count of the router's engines fail with a cause."""

    async def tokenize(url, body, timeout_s, *, strict=False):
        raise EngineError("tokenize", url, 504, "late") from cause

    router.engines.tokenize = tokenize


async def test_a_slow_count_falls_back_to_the_learned_rate(
    build, connect, make_config, engines, journal, caplog
):
    app = build(make_config(tokenize=True, tokenize_timeout_s=0.1))
    client = await connect(app)
    body = chat(png(640, 480))
    body["tools"] = [{"type": "function", "function": {"name": "f", "parameters": {}}}]
    for host in ("p0", "d0"):
        engines.queue(f"{host}/tokenize", (200, {"count": round(text_tokens(body)) + 600}))
    await client.post("/v1/chat/completions", json=body)
    engines.queued.clear()
    for host in ("p0", "d0"):
        engines.queue(f"{host}/tokenize", HANG, HANG)
    caplog.set_level(logging.WARNING, logger="narwhal.router")

    for _ in range(2):
        response = await client.post("/v1/chat/completions", json=chat(png(1280, 480)))
        assert response.status_code == 200
        assert "usage" not in response.json()

    counted, *estimated = journal()
    assert counted["input_len_source"] == "engine"
    assert [row["input_len_source"] for row in estimated] == ["estimate", "estimate"]
    # The estimate learned from the count, which is above the starting estimate.
    for row in estimated:
        assert row["input_len"] == row["input_estimate"]
        assert row["input_len"] > int(len(TEXT) / 3.8) + prior(1280 * 480)
    tried = [host for host, path, _ in engines.requests if path == "/tokenize"]
    assert sorted(tried[1:3]) == ["d0", "p0"]
    router = app.state.router
    assert set(router.sizer.backoff) == {"p0", "d0"}
    assert router.state()["ejected"] == []
    assert router.state()["admission"]["media_length_estimates"] == 2
    assert len([r for r in caplog.records if "estimated the length" in r.message]) == 1
    metrics = (await client.get("/metrics")).text
    assert "narwhal_media_length_estimates_total 2.0" in metrics


@pytest.mark.parametrize(
    "cause",
    [TimeoutError(), httpx.ReadTimeout("late"), httpx.WriteTimeout("late")],
    ids=["deadline", "read", "write"],
)
async def test_a_late_media_count_is_estimated(build, connect, make_config, journal, cause):
    app = build(make_config(tokenize=True))
    client = await connect(app)
    await slow(app.state.router, cause)

    response = await client.post("/v1/chat/completions", json=chat(png(640, 480)))

    assert response.status_code == 200
    assert journal()[0]["input_len_source"] == "estimate"


async def test_a_media_count_that_cannot_connect_fails(build, connect, make_config):
    app = build(make_config(tokenize=True))
    client = await connect(app)
    await slow(app.state.router, httpx.ConnectTimeout("down"))

    response = await client.post("/v1/chat/completions", json=chat(png(640, 480)))

    assert response.status_code == 504


async def test_a_slow_text_count_still_fails(build, connect, make_config, engines):
    client = await connect(build(make_config(tokenize=True, tokenize_timeout_s=0.1)))
    for host in ("p0", "d0"):
        engines.queue(f"{host}/tokenize", HANG)

    response = await client.post("/v1/chat/completions", json=chat())

    assert response.status_code == 504


async def test_usage_takes_the_prompt_count_of_the_decode_engine(client, engines, journal):
    first = {**chunk("Hel", 0, chat=True), "prompt_token_ids": list(range(1290))}
    engines.queue("d0/v1/chat/completions", (200, sse(first, chunk("lo", 1, chat=True))))

    response = await client.post("/v1/chat/completions", json=chat(png(640, 480)))

    assert response.json()["usage"] == {
        "prompt_tokens": 1290,
        "completion_tokens": 2,
        "total_tokens": 1292,
    }
    assert journal()[0]["input_len_source"] == "estimate"


@pytest.mark.parametrize(("extra", "status"), [(0, 200), (1, 413)], ids=["at-limit", "over"])
async def test_a_media_body_one_byte_over_the_limit_answers_413(
    client, router, engines, extra, status
):
    limit = router.cfg.serving.max_request_bytes
    empty = len(json.dumps(chat(image(0))).encode())
    raw = json.dumps(chat(image(limit - empty + extra))).encode()
    assert len(raw) == limit + extra

    response = await client.post(
        "/v1/chat/completions", content=raw, headers={"content-type": "application/json"}
    )

    assert response.status_code == status
    assert bool(engines.requests) is (status == 200)


def header(data: bytes) -> str:
    """Base64 data: URL of image bytes."""
    return "data:image/x;base64," + base64.b64encode(data).decode()


@pytest.mark.parametrize(
    ("data", "size"),
    [
        pytest.param(
            b"\xff\xd8\xff\xe0\x00\x04ab\xff\xc0\x00\x11\x08\x01\xe0\x02\x80\x03",
            (640, 480),
            id="jpeg",
        ),
        pytest.param(
            b"\xff\xd8\xff\xff\xc2\x00\x11\x08\x00\x10\x00\x20\x03", (32, 16), id="jpeg-fill"
        ),
        pytest.param(b"GIF89a\x40\x01\xf0\x00", (320, 240), id="gif"),
        pytest.param(
            b"RIFF\x00\x00\x00\x00WEBPVP8X" + bytes(8) + b"\x7f\x02\x00\xdf\x01\x00",
            (640, 480),
            id="webp-extended",
        ),
        pytest.param(
            b"RIFF\x00\x00\x00\x00WEBPVP8L\x00\x00\x00\x00\x2f\x7f\xc0\x77\x00",
            (128, 480),
            id="webp-lossless",
        ),
        pytest.param(b"\xff\xd8\xff\xd9", None, id="jpeg-without-frame"),
        pytest.param(b"not an image", None, id="other"),
    ],
)
def test_image_size_reads_the_header(data, size):
    assert image_size(header(data)) == size


def test_image_size_needs_a_base64_data_url():
    assert image_size("https://media.example/a.png") is None
    assert image_size("data:image/png,abc") is None
