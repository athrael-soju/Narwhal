"""Tests for chat requests with media: tested media types, prompt length and the body limit."""

from __future__ import annotations

import json

import pytest

from narwhal import backends

from .conftest import HANG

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


def chat(*parts: object, text: str = "What is in the picture?") -> dict[str, object]:
    """Chat request with a text part followed by the given parts."""
    content = [{"type": "text", "text": text}, *parts]
    return {"messages": [{"role": "user", "content": content}], "max_tokens": 4}


def image(size: int) -> dict[str, object]:
    """Image part whose data URL holds a number of base64 characters."""
    return {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * size}}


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


async def test_an_image_reaches_vllm_engines(client, engines):
    body = chat(IMAGE)

    response = await client.post("/v1/chat/completions", json=body)

    assert response.status_code == 200
    assert [engines.legs(host)[0]["messages"] for host in ("p0", "d0")] == [body["messages"]] * 2


async def test_the_engine_counts_the_tokens_of_an_image(
    build, connect, make_config, engines, journal
):
    client = await connect(build(make_config(tokenize=True)))
    body = chat(image(400_000))
    engines.queue("d0/tokenize", (200, {"count": 1290}))
    engines.queue("p0/tokenize", (200, {"count": 1290}))

    response = await client.post("/v1/chat/completions", json=body)

    assert response.status_code == 200
    assert journal()[0]["input_len"] == 1290
    sent = [body for _, path, body in engines.requests if path == "/tokenize"]
    assert sent[0]["messages"] == body["messages"]


async def test_the_estimate_leaves_out_inline_media(build, connect, make_config, journal):
    client = await connect(build(make_config()))

    response = await client.post("/v1/chat/completions", json=chat(image(400_000)))

    assert response.status_code == 200
    assert journal()[0]["input_len"] < 100


async def test_a_slow_media_count_falls_back_to_the_learned_estimate(
    build, connect, make_config, engines, journal
):
    app = build(make_config(tokenize=True, tokenize_timeout_s=0.1))
    client = await connect(app)
    for host in ("p0", "d0"):
        engines.queue(f"{host}/tokenize", (200, {"count": 1290}))
    await client.post("/v1/chat/completions", json=chat(image(400_000)))
    engines.queued.clear()
    for host in ("p0", "d0"):
        engines.queue(f"{host}/tokenize", HANG)

    response = await client.post("/v1/chat/completions", json=chat(image(500_000)))

    assert response.status_code == 200
    counted, estimated = (row["input_len"] for row in journal())
    assert counted == 1290
    assert abs(estimated - counted) <= 1
    assert app.state.router.sizer.backoff == {}


async def test_a_slow_text_count_still_fails(build, connect, make_config, engines):
    client = await connect(build(make_config(tokenize=True, tokenize_timeout_s=0.1)))
    for host in ("p0", "d0"):
        engines.queue(f"{host}/tokenize", HANG)

    response = await client.post("/v1/chat/completions", json=chat())

    assert response.status_code == 504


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
