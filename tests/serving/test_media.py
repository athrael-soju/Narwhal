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
from narwhal.serving.policy import ServingPolicy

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
# Image limits of a processor with 16 by 16 patches merged 2 by 2, from its size setting.
LARGE_MODEL = {"serving": ServingPolicy(media_min_pixels=65536, media_max_pixels=16777216)}
# Pixels of an image whose size the router can't read, without serving.media_max_pixels.
UNKNOWN = 1024 * 1024
# Image sizes of tools/measurement/media_check.py, from 448 to 1024 pixels wide.
SIZES = [(448, 224), (530, 397), (612, 306), (694, 520), (777, 388), (859, 644), (941, 470)]
SIZES.append((1024, 768))
# Largest factor by which one count may change an estimate, give or take a token for each image
# and each megapixel.
STEP = 1.5


def chat(*parts: object, text: str = TEXT) -> dict[str, object]:
    """Chat request with a text part followed by the given parts."""
    content = [{"type": "text", "text": text}, *parts]
    return {"messages": [{"role": "user", "content": content}], "max_tokens": 4}


def image(size: int) -> dict[str, object]:
    """Image part whose data URL holds a number of base64 characters."""
    return {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * size}}


def png(width: int, height: int, pad: int = 0) -> dict[str, object]:
    """Image part with the header of a PNG of a size, and about pad more base64 characters."""
    head = (
        b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", width, height)
    )
    # Padding characters can only end base64 data: Python 3.14 refuses data after them.
    url = "data:image/png;base64," + base64.b64encode(head + bytes(8 + pad * 3 // 4)).decode()
    return {"type": "image_url", "image_url": {"url": url}}


def qwen(*pixels: int, overhead: int = 20) -> float:
    """Media tokens of a Qwen2-VL engine: a template overhead, 2 tokens and 1 per 784 pixels."""
    return overhead + sum(2 + min(max(p, MIN_PIXELS), MAX_PIXELS) / 784 for p in pixels)


def large(*pixels: int, overhead: int = 20) -> float:
    """Media tokens of an engine whose processor makes one token of each 32 by 32 pixels."""
    return overhead + sum(2 + min(max(p, 65536), 16777216) / 1024 for p in pixels)


def prior(*pixels: int) -> float:
    """Media tokens that the router estimates before any count, without pixel limits."""
    return sum(2 + p / 784 for p in pixels)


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
    assert row["input_len"] == int(len(TEXT) / 3.8) + round(prior(640 * 480, 28 * 28))
    assert "usage" not in response.json()


async def test_the_estimate_clamps_images_to_the_pixel_limits(build, connect, make_config, journal):
    client = await connect(build(make_config(**LARGE_MODEL)))

    await client.post("/v1/chat/completions", json=chat(png(100, 100), png(5000, 4000), image(9)))

    # The processor scales the small image up and the large one down, and an image of unknown
    # size counts as the largest.
    expected = prior(65536, 16777216, 16777216)
    assert journal()[0]["input_len"] == int(len(TEXT) / 3.8) + round(expected)


async def test_a_text_estimate_keeps_its_usage(client, journal):
    response = await client.post("/v1/chat/completions", json=chat())

    assert response.json()["usage"]["prompt_tokens"] == journal()[0]["input_len"]
    assert journal()[0]["input_len_source"] == "estimate"


@pytest.mark.parametrize(
    ("width", "height", "status"),
    [(13_000, 13_000, 200), (20_000, 10_000, 400)],
    ids=["below", "above"],
)
async def test_an_image_beyond_what_engines_decode_answers_400(
    client, engines, width, height, status
):
    response = await client.post("/v1/chat/completions", json=chat(png(width, height)))

    assert response.status_code == status
    if status == 400:
        assert response.json()["error"]["message"] == (
            "image_url in messages is an image of 20000 by 10000 pixels, more than the "
            "178,956,970 that engines decode"
        )
        assert engines.requests == []


async def test_an_image_of_unknown_size_counts_as_a_megapixel(build, connect, make_config, journal):
    client = await connect(build(make_config()))

    await client.post("/v1/chat/completions", json=chat(image(400_000)))

    assert journal()[0]["input_len"] == int(len(TEXT) / 3.8) + round(prior(UNKNOWN))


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


async def test_the_estimate_learns_a_model_with_larger_patches(
    build, connect, make_config, engines, journal
):
    client = await connect(build(make_config(tokenize=True, **LARGE_MODEL)))
    shapes = [(1, 1), (128, 128), *SIZES, (1600, 900), (2048, 1536), (3000, 2000), (200, 150)]

    for width, height in shapes * 2:
        count = round(len(TEXT) / 3.8 + large(width * height))
        engines.queued.clear()
        for host in ("p0", "d0"):
            engines.queue(f"{host}/tokenize", (200, {"count": count}))
        response = await client.post("/v1/chat/completions", json=chat(png(width, height)))
        assert response.status_code == 200

    for row in journal()[3:]:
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
    counts = [((w * h,), 20.0 + 256) for w, h in [(1, 1), *SIZES * 8]]

    found = errors(MediaTokens(), counts)

    assert max(found[48:]) <= 0.25


def test_the_estimate_follows_a_new_model():
    media = MediaTokens()
    errors(media, [((w * h,), qwen(w * h)) for w, h in SIZES * 5])

    found = errors(media, [((w * h,), 22 + 2 * w * h / 784) for w, h in SIZES * 4])

    assert max(found[16:]) <= 0.25


def test_no_part_of_the_estimate_goes_below_0():
    media = MediaTokens()

    errors(media, [((w * h,), 600 - w * h / 1000) for w, h in SIZES * 10])

    assert min(media.coef) >= 0
    assert media.estimate(PromptParts("", (40_000_000,))) > 0


@pytest.mark.parametrize("tokens", [float("nan"), float("inf"), float("-inf")])
def test_a_count_that_is_not_finite_is_ignored(tokens):
    media = MediaTokens()
    errors(media, [((w * h,), qwen(w * h)) for w, h in SIZES])
    before = list(media.coef)

    media.learn(PromptParts("", (300_000,)), tokens)

    assert media.coef == before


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
        pytest.param((MIN_PIXELS,) * 8, 2000.0, id="many-small-images"),
    ],
)
def test_one_unusual_count_moves_the_estimate_a_bounded_factor(pixels, extra):
    media = MediaTokens()
    errors(media, [((w * h,), qwen(w * h)) for w, h in SIZES * 3])
    before = [media.estimate(PromptParts("", probe)) for probe in PROBES]

    media.learn(PromptParts("", pixels), qwen(*pixels) + extra)

    for probe, old in zip(PROBES, before, strict=True):
        slack = len(probe) + sum(probe) / 1e6 + 1e-6
        assert old / STEP - slack <= media.estimate(PromptParts("", probe)) <= old * STEP + slack
    assert max(errors(media, [((w * h,), qwen(w * h)) for w, h in SIZES])[2:]) <= 0.25


async def slow(router, cause: BaseException) -> None:
    """Make every count of the router's engines fail with a cause."""

    async def tokenize(url, body, timeout_s, *, strict=False):
        raise EngineError("tokenize", url, 504, "late") from cause

    router.engines.tokenize = tokenize


def evidence(router, monkeypatch) -> list[tuple[str, str]]:
    """Engine and error type of each failure that the router records against an engine."""
    found: list[tuple[str, str]] = []
    monkeypatch.setattr(
        router.verifier, "leg_failed", lambda iid, exc, **_: found.append((iid, type(exc).__name__))
    )
    return found


def counts(engines) -> list[str]:
    """Engine of each tokenize request."""
    return [host for host, path, _ in engines.requests if path == "/tokenize"]


async def test_a_slow_count_falls_back_to_the_learned_rate(
    build, connect, make_config, engines, journal, caplog, monkeypatch
):
    app = build(make_config(tokenize=True, tokenize_timeout_s=0.1))
    client = await connect(app)
    router = app.state.router
    failures = evidence(router, monkeypatch)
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
    # Each estimated request asked one engine, and the second avoided the engine that was late.
    assert sorted(counts(engines)[1:]) == ["d0", "p0"]
    assert set(router.sizer.backoff) == {"p0", "d0"}
    assert failures == []
    assert router.state()["ejected"] == []
    assert router.state()["admission"]["media_length_estimates"] == 2
    assert len([r for r in caplog.records if "estimated the length" in r.message]) == 1
    metrics = (await client.get("/metrics")).text
    assert "narwhal_media_length_estimates_total 2.0" in metrics


async def test_the_counts_of_a_media_request_share_one_deadline(
    build, connect, make_config, engines, journal
):
    client = await connect(build(make_config(tokenize=True, tokenize_timeout_s=0.2)))
    for host in ("p0", "d0"):
        engines.queue(f"{host}/tokenize", HANG)

    response = await client.post("/v1/chat/completions", json=chat(png(640, 480)))

    assert response.status_code == 200
    assert len(counts(engines)) == 1
    assert journal()[0]["input_len_source"] == "estimate"


@pytest.mark.parametrize(
    "cause",
    [TimeoutError(), httpx.ReadTimeout("late"), httpx.WriteTimeout("late")],
    ids=["deadline", "read", "write"],
)
async def test_a_late_media_count_is_estimated(
    build, connect, make_config, journal, monkeypatch, cause
):
    app = build(make_config(tokenize=True))
    client = await connect(app)
    failures = evidence(app.state.router, monkeypatch)
    await slow(app.state.router, cause)

    response = await client.post("/v1/chat/completions", json=chat(png(640, 480)))

    assert response.status_code == 200
    assert journal()[0]["input_len_source"] == "estimate"
    assert failures == []


async def test_an_engine_that_takes_no_connection_counts_as_failed(
    build, connect, make_config, engines, journal, monkeypatch
):
    app = build(make_config(tokenize=True, tokenize_timeout_s=0.1))
    client = await connect(app)
    failures = evidence(app.state.router, monkeypatch)
    engines.stalls = 1

    response = await client.post("/v1/chat/completions", json=chat(png(640, 480)))

    assert response.status_code == 200
    assert journal()[0]["input_len_source"] == "estimate"
    [(iid, error)] = failures
    assert error == "ConnectTimeout"
    assert iid in app.state.router.sizer.backoff


@pytest.mark.parametrize(
    "reply", [(500, {"error": "busy"}), None, (503, {})], ids=["500", "closed", "503"]
)
async def test_a_failed_media_count_is_estimated_after_each_engine(
    build, connect, make_config, engines, journal, monkeypatch, reply
):
    app = build(make_config(tokenize=True))
    client = await connect(app)
    failures = evidence(app.state.router, monkeypatch)
    for host in ("p0", "d0"):
        engines.queue(f"{host}/tokenize", reply)

    response = await client.post("/v1/chat/completions", json=chat(png(640, 480)))

    assert response.status_code == 200
    assert journal()[0]["input_len_source"] == "estimate"
    assert sorted(iid for iid, _ in failures) == ["d0", "p0"]


async def test_a_failed_text_count_still_fails(build, connect, make_config, engines):
    client = await connect(build(make_config(tokenize=True)))
    for host in ("p0", "d0"):
        engines.queue(f"{host}/tokenize", (500, {"error": "busy"}))

    response = await client.post("/v1/chat/completions", json=chat())

    assert response.status_code == 502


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
