"""Tests for the check of chat requests whose image carries a random code."""

from __future__ import annotations

import json
import random
import struct
import zlib

import httpx
import pytest

from narwhal.config import SLO, EngineSpec, FleetConfig
from narwhal.diagnostics.check import output
from narwhal.types import Role
from tools.measurement import media_check
from tools.measurement.media_check import GLYPHS, MediaCheck, code_png, sizes, stream_usage

ROUTER = "http://router:8000"

pytestmark = pytest.mark.anyio


def pixels(png: bytes) -> tuple[int, int, bytes]:
    """Width, height and filtered RGB rows of a PNG that the check renders."""
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", png[16:24])
    start = png.index(b"IDAT") + 4
    (length,) = struct.unpack(">I", png[start - 8 : start - 4])
    return width, height, zlib.decompress(png[start : start + length])


class FakeFleet:
    """Engine and router that answer with the code of each image, and a journal of the router."""

    def __init__(self, journal, monkeypatch) -> None:
        self.journal = journal
        journal.touch()
        self.codes: dict[str, str] = {}
        self.alone = True
        self.routed = True
        self.split = {"prefill_iid": "p0", "decode_iid": "d0", "attempts": 1}
        self.counted = 1.0
        made = media_check.media_prompt

        def recorded(*args, **kwargs):
            prompt = made(*args, **kwargs)
            self.codes[prompt.messages[0]["content"][1]["image_url"]["url"]] = prompt.code
            return prompt

        monkeypatch.setattr(media_check, "media_prompt", recorded)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Response of the engine or the router."""
        body = json.loads(request.content)
        content = body["messages"][0]["content"]
        code = self.codes[content[1]["image_url"]["url"]]
        if request.url.host != "router":
            text = code if self.alone else "I can't read it."
            return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})
        rid = request.headers["x-request-id"]
        tokens = 100 + len(content[1]["image_url"]["url"]) // 1000
        row = {"client_rid": rid, "input_len": round(tokens * self.counted), **self.split}
        with self.journal.open("a") as journal:
            journal.write(json.dumps(row) + "\n")
        text = code if self.routed else "00000000"
        if body.get("stream"):
            usage = {"usage": {"prompt_tokens": tokens}, "choices": []}
            chunk = {"choices": [{"delta": {"content": text}}]}
            events = [f"data: {json.dumps(item)}\n\n" for item in (chunk, usage)]
            return httpx.Response(200, text="".join(events) + "data: [DONE]\n\n")
        return httpx.Response(200, json={"choices": [{"message": {"content": f"{text}."}}]})


@pytest.fixture
def fake(tmp_path, monkeypatch):
    """Fleet whose answers contain the codes of the images."""
    monkeypatch.setattr(output, "JOURNAL_WAIT_S", 0.0)
    return FakeFleet(tmp_path / "journal.jsonl", monkeypatch)


@pytest.fixture
def check(fake):
    """Media check of a two-engine fleet against the fake fleet."""
    engines = [
        EngineSpec("p0", "http://p0:8000", Role.PREFILL),
        EngineSpec("d0", "http://d0:8000", Role.DECODE),
    ]
    cfg = FleetConfig(model="m", engines=engines, slo=SLO(2.0, 0.1))
    return MediaCheck(cfg, ROUTER, fake.journal, transport=httpx.MockTransport(fake))


def test_png_shows_the_digits_in_black():
    png = code_png("10", 120, 40, random.Random(1))

    width, height, rows = pixels(png)

    assert (width, height) == (120, 40)
    assert len(rows) == height * (1 + width * 3)
    stride = 1 + width * 3
    black = sum(
        rows[y * stride + 1 + x * 3 : y * stride + 4 + x * 3] == bytes(3)
        for y in range(height)
        for x in range(width)
    )
    scale = min((width * 9 // 10) // 11, (height * 9 // 10) // 7)
    ink = sum(row.count("1") for digit in "10" for row in GLYPHS[digit])
    assert black == ink * scale * scale
    assert min(rows[1:stride]) >= 192


def test_sizes_grow_and_fit_the_default_body_limit():
    shapes = sizes(20)

    assert [width for width, _ in shapes] == sorted(width for width, _ in shapes)
    assert len(set(shapes)) == 20
    largest = code_png("12345678", *shapes[-1], random.Random(1))
    assert len(largest) * 4 // 3 < 4 * 2**20


async def test_codes_pass_when_each_answer_has_its_code(check, capsys):
    assert await check.run("codes", 8, 0.05) == 0

    assert "8 of 8 split requests returned their codes" in capsys.readouterr().out


async def test_a_wrong_code_through_the_router_fails(check, fake, capsys):
    fake.routed = False

    assert await check.run("codes", 8, 0.05) == 1

    assert "8 of 8 requests through the router did not return" in capsys.readouterr().out


async def test_a_missing_code_on_one_engine_is_an_invalid_run(check, fake, capsys):
    fake.alone = False

    assert await check.run("codes", 8, 0.05) == 1

    assert "invalid run: 8 of 8 requests to p0 alone" in capsys.readouterr().out


async def test_requests_on_one_engine_do_not_count(check, fake, capsys):
    fake.split = {"prefill_iid": "p0", "decode_iid": "p0", "attempts": 1}

    assert await check.run("codes", 8, 0.05) == 1

    assert "only 0 of 8 requests used two engines" in capsys.readouterr().out


async def test_cache_pairs_pass_with_their_own_codes(check, capsys):
    assert await check.run("cache", 3, 0.05) == 0

    assert "3 pairs returned their own codes, 6 requests on two engines" in capsys.readouterr().out


@pytest.mark.parametrize(("counted", "status"), [(1.04, 0), (1.06, 1)], ids=["within", "beyond"])
async def test_lengths_compare_the_journal_with_the_engine(check, fake, capsys, counted, status):
    fake.counted = counted

    assert await check.run("lengths", 4, 0.05) == status

    assert capsys.readouterr().out.count(" bytes: router ") == 4


def test_stream_usage_reads_the_last_usage_frame():
    text = 'data: {"choices": []}\n\ndata: {"usage": {"prompt_tokens": 12}}\n\ndata: [DONE]\n\n'

    assert stream_usage(text) == 12
    assert stream_usage("data: [DONE]\n\n") is None
