"""Tests for the check of chat requests whose image carries a random code."""

from __future__ import annotations

import asyncio
import itertools
import json
import random
import struct
import zlib

import anyio
import httpx
import pytest

from narwhal.config import SLO, EngineSpec, FleetConfig
from narwhal.diagnostics.check import output
from narwhal.serving.media import image_size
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


def image_url(content: list[dict]) -> str:
    """URL of the image part of a message."""
    return next(part["image_url"]["url"] for part in content if part["type"] == "image_url")


class FakeFleet:
    """Engine and router that answer with the code of each image, and a journal of the router."""

    def __init__(self, journal, monkeypatch) -> None:
        self.journal = journal
        journal.touch()
        self.codes: dict[str, str] = {}
        self.alone = True
        self.alone_after_router = True
        self.rereads = None
        self.routed = True
        self.previous = False
        self.split = {"prefill_iid": "p0", "decode_iid": "d0", "attempts": 1}
        self.counted = 1.0
        self.source = "engine"
        self.last = ""
        self.unnamed = 0
        self.hits: int | None = None
        self.hits_per_request = 1
        self.bodies: list[dict] = []
        self.router_status = 200
        self.refuse = 0
        self.cached: list[int | None] = []
        made = media_check.media_prompt

        def recorded(*args, **kwargs):
            prompt = made(*args, **kwargs)
            self.codes[image_url(prompt.messages[0]["content"])] = prompt.code
            return prompt

        monkeypatch.setattr(media_check, "media_prompt", recorded)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Response of the engine or the router."""
        if request.url.path == "/metrics":
            if self.hits is None:
                return httpx.Response(404)
            text = (
                "# TYPE vllm:prefix_cache_hits_total counter\n"
                f'vllm:prefix_cache_hits_total{{engine="0"}} {self.hits}.0\n'
            )
            return httpx.Response(200, text=text)
        body = json.loads(request.content)
        self.bodies.append(body)
        content = body["messages"][0]["content"]
        code = self.codes.get(image_url(content), "")
        if request.url.host != "router":
            read = self.alone
            if self.last or self.unnamed:
                read = next(self.rereads) if self.rereads else self.alone_after_router
            text = code if read else "I can't read it."
            return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})
        rid = request.headers.get("x-request-id")
        if self.hits is not None:
            self.hits += self.hits_per_request
        if rid is not None and self.refuse:
            self.refuse -= 1
            return httpx.Response(429, json={"error": "saturated"})
        if rid is not None and self.router_status != 200:
            return httpx.Response(self.router_status, json={"error": "failed"})
        self.unnamed += rid is None
        if rid is None:
            return httpx.Response(200, json={"choices": [{"message": {"content": code}}]})
        tokens = 100 + len(image_url(content)) // 1000
        row = {
            "client_rid": rid,
            "input_len": round(tokens * self.counted),
            "input_len_source": self.source,
            "input_estimate": tokens * 2,
            **self.split,
        }
        with self.journal.open("a") as journal:
            journal.write(json.dumps(row) + "\n")
        text = code if self.routed else "00000000"
        if self.previous and self.last:
            text, self.last = self.last, ""
        else:
            self.last = code
        if body.get("stream"):
            usage = {"usage": {"prompt_tokens": tokens}, "choices": []}
            chunk = {"choices": [{"delta": {"content": text}}]}
            events = [f"data: {json.dumps(item)}\n\n" for item in (chunk, usage)]
            return httpx.Response(200, text="".join(events) + "data: [DONE]\n\n")
        payload: dict = {"choices": [{"message": {"content": f"{text}."}}]}
        if self.cached:
            payload["usage"] = {"prompt_tokens_details": {"cached_tokens": self.cached.pop(0)}}
        return httpx.Response(200, json=payload)


@pytest.fixture
def fake(tmp_path, monkeypatch):
    """Fleet whose answers contain the codes of the images."""
    monkeypatch.setattr(output, "JOURNAL_WAIT_S", 0.0)
    return FakeFleet(tmp_path / "journal.jsonl", monkeypatch)


@pytest.fixture(autouse=True)
def no_refusal_wait(monkeypatch):
    """Send a refused request again at once."""
    monkeypatch.setattr(media_check, "REFUSAL_WAIT_S", 0.0)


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
    png = code_png("10", 120, 80, random.Random(1))

    width, height, rows = pixels(png)

    assert (width, height) == (120, 80)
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


async def test_a_code_that_the_engine_reads_alone_is_a_transfer_failure(check, fake, capsys):
    fake.routed = False

    assert await check.run("codes", 8, 0.05) == 1

    out = capsys.readouterr().out
    assert "8 of 8 requests through the router did not return their code, which p0" in out


async def test_a_code_that_the_engine_misreads_again_is_an_invalid_run(check, fake, capsys):
    fake.routed = False
    fake.alone_after_router = False

    assert await check.run("codes", 8, 0.05) == 1

    assert "invalid run: 8 of 8 requests through the router" in capsys.readouterr().out


async def test_a_missing_code_on_one_engine_is_an_invalid_run(check, fake, capsys):
    fake.alone = False

    assert await check.run("codes", 8, 0.05) == 1

    out = capsys.readouterr().out
    assert "invalid run: 8 of 8 requests to p0 alone" in out
    assert out.count('received "I can\'t read it."') == 8


async def test_requests_on_one_engine_do_not_count(check, fake, capsys):
    fake.split = {"prefill_iid": "p0", "decode_iid": "p0", "attempts": 1}

    assert await check.run("codes", 8, 0.05) == 1

    assert "only 0 of 8 requests used two engines" in capsys.readouterr().out


async def test_cache_pairs_pass_with_their_own_codes(check, capsys):
    assert await check.run("cache", 3, 0.05) == 0

    assert "3 pairs on the same two engines returned their own codes" in capsys.readouterr().out


async def test_a_pair_whose_second_answer_has_the_first_code_fails(check, fake, capsys):
    fake.previous = True

    assert await check.run("cache", 3, 0.05) == 1

    assert "pair 1: a request did not return its own code" in capsys.readouterr().out


async def test_pairs_on_other_engines_do_not_count(check, fake, capsys):
    fake.split = {"prefill_iid": "p0", "decode_iid": "p0", "attempts": 1}

    assert await check.run("cache", 2, 0.05) == 1

    assert "only 0 of 8 pairs ran on the same two engines" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("counted", "source", "status"),
    [(1.04, "engine", 0), (1.06, "engine", 1), (1.0, "estimate", 1)],
    ids=["within", "beyond", "estimated"],
)
async def test_lengths_compare_the_journal_with_the_engine(
    check, fake, capsys, counted, source, status
):
    fake.counted, fake.source = counted, source

    assert await check.run("lengths", 4, 0.05) == status

    out = capsys.readouterr().out
    assert out.count(" bytes: engine ") == 4
    assert "largest estimate difference 100.0%, without a limit" in out


async def test_load_sends_uncounted_requests(check, fake):
    check.load_rps = 1000.0
    arrived = asyncio.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        if "x-request-id" not in request.headers:
            arrived.set()
        return fake(request)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as check.router, check.load():
        await arrived.wait()

    assert fake.unnamed > 0
    assert check.load_failed == 0


async def test_a_router_error_is_not_a_transfer_failure(check, fake, capsys):
    fake.router_status = 502

    assert await check.run("codes", 4, 0.05) == 1

    out = capsys.readouterr().out
    assert "4 of 4 requests through the router failed (" in out
    assert "RouterError: HTTP 502" in out
    assert "alone read in the same images" not in out


async def test_misreads_stay_in_the_report_of_transfer_failures(check, fake, capsys):
    fake.routed = False
    fake.rereads = iter([True, False, True, False])

    assert await check.run("codes", 4, 0.05) == 1

    out = capsys.readouterr().out
    assert "2 of 4 requests through the router did not return their code, which p0" in out
    assert out.count("misread by p0 alone too") == 2


async def test_refusals_are_sent_again_and_reported(check, fake, capsys):
    fake.refuse = 2

    assert await check.run("codes", 4, 0.05) == 0

    assert "the router refused 2 requests with HTTP 429 or 503" in capsys.readouterr().out


async def test_refusals_under_load_fail(check, fake, capsys):
    fake.refuse = 1
    check.load_rps = 0.001

    assert await check.run("codes", 4, 0.05) == 1

    assert "the router refused 1 requests under load" in capsys.readouterr().out


async def test_a_failed_load_request_fails_the_check(check, fake, capsys):
    check.load_rps = 1000.0

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "router" and "x-request-id" not in request.headers:
            return httpx.Response(500, json={"error": "failed"})
        return fake(request)

    async def counted(request: httpx.Request) -> httpx.Response:
        if request.url.host == "router" and "x-request-id" in request.headers:
            while not check.load_failed:
                await anyio.lowlevel.checkpoint()
        return handler(request)

    check.transport = httpx.MockTransport(counted)

    assert await check.run("lengths", 2, 0.05) == 1

    assert "uncounted requests failed" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("cached", "status", "message"),
    [
        ([0, 12] * 3, 0, "the second request of 3 pairs had cached tokens"),
        ([0, 0] * 3, 1, "pair 1: the second request had no cached tokens"),
        ([], 0, "cache hits are not confirmed"),
    ],
    ids=["cached", "not-cached", "not-reported"],
)
async def test_cache_pairs_need_cached_tokens_when_engines_report_them(
    check, fake, capsys, cached, status, message
):
    fake.cached = cached

    assert await check.run("cache", 3, 0.05) == status

    assert message in capsys.readouterr().out


@pytest.mark.parametrize("value", ["[1]", '"text"', "{nope"], ids=["list", "string", "not-json"])
def test_extra_body_must_be_a_json_object(value, capsys):
    args = ["codes", "--fleet", "f", "--router-url", ROUTER, "--journal", "j", "--extra-body"]

    with pytest.raises(SystemExit):
        media_check.parse_args([*args, value])

    assert "--extra-body" in capsys.readouterr().err


async def test_lengths_send_images_below_256_by_256_and_above_a_megapixel(check, fake):
    assert await check.run("lengths", 6, 0.05) == 0

    sent = [
        image_size(body["messages"][0]["content"][1]["image_url"]["url"]) for body in fake.bodies
    ]
    assert min(w * h for w, h in sent) < 256 * 256
    assert max(w * h for w, h in sent) > 1_000_000


def test_length_sizes_span_small_and_large_images_within_the_body_limit():
    shapes = media_check.length_sizes(20)

    assert len(shapes) == 20
    assert min(w * h for w, h in shapes) < 256 * 256
    assert max(w * h for w, h in shapes) > 1_000_000
    for width, height in shapes:
        prompt = media_check.image_prompt(width, height)
        assert prompt.image_bytes * 4 // 3 < 4 * 2**20 - 4096


def test_a_small_image_is_refused():
    with pytest.raises(ValueError, match="too small"):
        code_png("12345678", 256, 128)


def test_stream_usage_reads_the_last_usage_frame():
    text = 'data: {"choices": []}\n\ndata: {"usage": {"prompt_tokens": 12}}\n\ndata: [DONE]\n\n'

    assert stream_usage(text) == 12
    assert stream_usage("data: [DONE]\n\n") is None


async def test_extra_body_fields_reach_each_request(check, fake):
    check.extra_body = media_check.parse_args(
        [
            "codes",
            "--fleet",
            "f",
            "--router-url",
            ROUTER,
            "--journal",
            "j",
            "--extra-body",
            '{"chat_template_kwargs": {"enable_thinking": false}, "model": "other"}',
        ]
    ).extra_body
    assert await check.run("codes", 4, 0.05) == 0
    assert fake.bodies
    for body in fake.bodies:
        assert body["chat_template_kwargs"] == {"enable_thinking": False}
        assert body["model"] == "m"


def test_codes_have_no_equal_digits_in_a_row():
    codes = [media_check.new_code() for _ in range(2000)]

    assert all(len(code) == 8 and code.isdigit() for code in codes)
    assert not any(a == b for code in codes for a, b in itertools.pairwise(code))
    # About 48 million codes are possible, so a few of 2000 can repeat by chance.
    assert len(set(codes)) > 1990


@pytest.mark.parametrize(("per_request", "status"), [(1, 0), (0, 1)])
async def test_cache_pairs_need_prefix_hits_when_engines_count_them(
    check, fake, capsys, per_request, status
):
    fake.hits, fake.hits_per_request = 0, per_request

    assert await check.run("cache", 4, 0.05) == status

    out = capsys.readouterr().out
    if status:
        assert "prefix cache metrics show no hits" in out
    else:
        # Each of the two engines reports the fake's total of 8 hits.
        assert "prefix caches had 16 hits" in out


async def test_cache_pairs_share_long_text_and_put_the_image_first_in_half(check, fake):
    assert await check.run("cache", 4, 0.05) == 0

    routed = [body for body in fake.bodies if body["messages"][0]["content"]]
    orders = [[part["type"] for part in body["messages"][0]["content"]] for body in routed]
    assert ["image_url", "text"] in orders
    assert ["text", "image_url"] in orders
    texts = [
        part["text"]
        for body in routed
        for part in body["messages"][0]["content"]
        if part["type"] == "text"
    ]
    # Longer than two 896-token cache blocks at about four characters a token.
    assert min(len(text) for text in texts) > 2 * 896 * 4
