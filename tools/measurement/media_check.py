"""Checks of chat requests whose image carries a random code, sent to one engine and the router."""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import random
import secrets
import struct
import sys
import time
import uuid
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[2]
for entry in (ROOT, ROOT / "src"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from narwhal.config import EngineSpec, FleetConfig
from narwhal.diagnostics.check.output import FILLER, await_rows, has_code, split
from narwhal.engines.engine_key import EngineKey

DESCRIPTION = (
    "Send chat requests with a PNG image that shows a random 8-digit code, and ask the model to "
    "read it. codes: send --requests requests to one engine, then send requests through the "
    "router until --requests of them ran on two engines without a retry. When an answer through "
    "the router lacks its code, ask the one engine about the same image to tell a misread from a "
    "transfer failure. lengths: send --requests requests with images from 128 by 128 to 2400 by "
    "1600 pixels through the router, one at a time, and compare the engine's "
    "usage.prompt_tokens with input_len in the journal, which must come from an engine count, "
    "and with input_estimate, the router's estimate, which the check reports without a limit. "
    "Images up to 1024 pixels wide have light noise, and larger ones are plain white, so that "
    "each request stays below the default 4 MiB body limit. cache: send pairs of requests with "
    "the same text and different images, one after the other, until --requests pairs ran on the "
    "same prefill and decode engines. When the engines report "
    "usage.prompt_tokens_details.cached_tokens, as vLLM does with "
    "--enable-prompt-tokens-details, the second request of each pair must have cached tokens. "
    "The check sends a request that the router refuses with HTTP 429 or 503 again, and reports "
    "the refusals. With --load-rps, each mode runs while the command also sends uncounted image "
    "requests to the router at that average rate, and fails if one of them, or a refusal, fails. "
    "Exit 1 when an answer lacks its own code, when the router answers with an error, or when a "
    "counted length differs by more than --tolerance."
)

CODE_DIGITS = 8
CONCURRENCY = 4
OUTPUT_TOKENS = 32
ROUNDS = 4
REFUSAL_WAIT_S = 1.0
CHAT = "/v1/chat/completions"
# Repeats of the filler text in the text that both requests of a pair share: about 2,500 tokens,
# more than two cache blocks of a hybrid attention model, which caches blocks of up to 896 tokens.
CACHE_FILLERS = 72
# Part of the name of an engine metric that counts prefix cache hits, as vLLM reports them.
PREFIX_HITS = "prefix_cache_hits"
QUESTION = "Read the 8-digit number in the image. Reply with the digits only."
# Shortest and longest image widths. The largest noisy image takes about 1.8 MB.
SIDES = (448, 1024)
# Image sizes of the lengths check besides SIDES: below the smallest image of Qwen-style image
# processors that make one token of each 32 by 32 pixels, and above one megapixel.
SMALL_SIZES = ((128, 128), (200, 150))
LARGE_SIZES = ((1600, 1200), (2400, 1600))
LENGTH_QUESTION = "Describe the image in one word."
# Pixels for each pixel of a 5 by 7 glyph, so that the digits are at least 56 pixels high.
MIN_SCALE = 8
# A vision model misreads larger digits more often, so the digits keep this size in large images.
MAX_SCALE = 10
WHITE = b"\xff\xff\xff"
# Maps random bytes to the light values 192 to 255, so that the black digits stand out.
LIGHT = bytes(value | 0xC0 for value in range(256))
# 5 by 7 bitmaps of the digits, one string of 5 pixels per row.
GLYPHS = {
    "0": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
    "2": ("01110", "10001", "00001", "00010", "00100", "01000", "11111"),
    "3": ("11111", "00010", "00100", "00010", "00001", "10001", "01110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "11110", "00001", "00001", "10001", "01110"),
    "6": ("00110", "01000", "10000", "11110", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00010", "01100"),
}


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def plain_png(width: int, height: int, noise: random.Random | None = None) -> bytes:
    """RGB PNG of light noise, or of white without noise."""
    rows = bytearray()
    for _ in range(height):
        rows.append(0)
        rows += noise.randbytes(width * 3).translate(LIGHT) if noise else WHITE * width
    return _png(width, height, bytes(rows))


def _png(width: int, height: int, rows: bytes) -> bytes:
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(rows, 6))
        + _chunk(b"IEND", b"")
    )


def code_png(code: str, width: int, height: int, noise: random.Random | None = None) -> bytes:
    """RGB PNG that shows the digits of a code in black on a white band, over light noise."""
    columns = len(code) * 6 - 1
    scale = min((width * 9 // 10) // columns, (height * 9 // 10) // 7, MAX_SCALE)
    if scale < MIN_SCALE:
        raise ValueError(f"a {width} by {height} image is too small for {len(code)} digits")
    left, top = (width - columns * scale) // 2, (height - 7 * scale) // 2
    band = (left - scale, top - scale, left + (columns + 1) * scale, top + 8 * scale)
    rows = bytearray()
    for y in range(height):
        rows.append(0)
        line = bytearray(noise.randbytes(width * 3).translate(LIGHT) if noise else WHITE * width)
        if band[1] <= y < band[3]:
            line[band[0] * 3 : band[2] * 3] = WHITE * (band[2] - band[0])
        glyph_row = (y - top) // scale
        if y >= top and glyph_row < 7:
            for index, digit in enumerate(code):
                for x, bit in enumerate(GLYPHS[digit][glyph_row]):
                    if bit == "1":
                        start = (left + (index * 6 + x) * scale) * 3
                        line[start : start + scale * 3] = bytes(scale * 3)
        rows += line
    return _png(width, height, bytes(rows))


@dataclass(frozen=True)
class MediaPrompt:
    """Chat messages with an image and the code that the image shows."""

    messages: list[dict[str, Any]]
    code: str
    image_bytes: int


def new_code() -> str:
    """Random code without two equal digits in a row, which models can read as one digit."""
    digits = [secrets.choice("0123456789")]
    while len(digits) < CODE_DIGITS:
        digits.append(secrets.choice([d for d in "0123456789" if d != digits[-1]]))
    return "".join(digits)


def media_prompt(
    width: int, height: int, *, prefix: str = "", noise: bool = True, image_first: bool = False
) -> MediaPrompt:
    """Prompt with a new code in an image of a size, after an optional text or before it."""
    code = new_code()
    png = code_png(code, width, height, random.Random(secrets.randbits(64)) if noise else None)
    url = "data:image/png;base64," + base64.b64encode(png).decode()
    content = [
        {"type": "text", "text": prefix + QUESTION},
        {"type": "image_url", "image_url": {"url": url}},
    ]
    if image_first:
        content.reverse()
    return MediaPrompt([{"role": "user", "content": content}], code, len(png))


def image_prompt(width: int, height: int) -> MediaPrompt:
    """Prompt with an image of a size without a code: noisy up to 1024 pixels wide, else plain."""
    noise = random.Random(secrets.randbits(64)) if width <= SIDES[1] else None
    png = plain_png(width, height, noise)
    url = "data:image/png;base64," + base64.b64encode(png).decode()
    content = [
        {"type": "text", "text": LENGTH_QUESTION},
        {"type": "image_url", "image_url": {"url": url}},
    ]
    return MediaPrompt([{"role": "user", "content": content}], "", len(png))


def length_sizes(count: int) -> list[tuple[int, int]]:
    """Image sizes of the lengths check: small ones, the code sizes and large ones."""
    extra = len(SMALL_SIZES) + len(LARGE_SIZES)
    if count <= extra:
        return sizes(count)
    return [*SMALL_SIZES, *sizes(count - extra), *LARGE_SIZES]


def sizes(count: int) -> list[tuple[int, int]]:
    """Image sizes from the shortest to the longest width, with two aspect ratios."""
    low, high = SIDES
    step = (high - low) / max(1, count - 1)
    shapes = []
    for n in range(count):
        width = int(low + step * n)
        shapes.append((width, width * 3 // 4 if n % 2 else width // 2))
    return shapes


def answer(payload: dict[str, Any]) -> str:
    """Message text of a chat completion."""
    text = payload["choices"][0]["message"]["content"]
    if not isinstance(text, str):
        raise ValueError(f"no message text in {json.dumps(payload)[:300]}")
    return text


def stream_usage(text: str) -> int | None:
    """Prompt token count in the usage frame of an SSE stream."""
    found = None
    for line in text.splitlines():
        if not line.startswith("data: ") or line == "data: [DONE]":
            continue
        try:
            usage = json.loads(line[6:]).get("usage")
        except (ValueError, AttributeError):
            continue
        if isinstance(usage, dict) and isinstance(usage.get("prompt_tokens"), int):
            found = usage["prompt_tokens"]
    return found


def cached_tokens(payload: dict[str, Any]) -> int | None:
    """Cached prompt tokens that a chat completion reports, or None."""
    usage = payload.get("usage")
    details = usage.get("prompt_tokens_details") if isinstance(usage, dict) else None
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    return cached if isinstance(cached, int) else None


def same_engines(rows: list[dict[str, Any] | None]) -> bool:
    """Whether the requests of a pair ran on two engines, the same two for both."""
    if any(row is None or not split(row) for row in rows):
        return False
    return len({(row["prefill_iid"], row["decode_iid"]) for row in rows if row}) == 1


def failed(problem: str, details: list[str] | None = None) -> int:
    """Print a problem, and each detail after the first, and return the exit status."""
    print(f"  FAIL  {problem}")
    for detail in (details or [])[1:]:
        print(f"        {detail}")
    return 1


Ask = Callable[["MediaPrompt"], Awaitable[str]]


class RouterError(ValueError):
    """Error response of the router."""


@dataclass(frozen=True)
class Miss:
    """Prompt whose answer lacked its code, with a description, and whether the router failed."""

    prompt: MediaPrompt
    problem: str
    error: bool = False


class MediaCheck:
    """Requests with a code in their image, sent to one engine and through the router."""

    def __init__(
        self,
        cfg: FleetConfig,
        router_url: str,
        journal: Path,
        engine: str | None = None,
        *,
        load_rps: float = 0.0,
        extra_body: dict[str, Any] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.cfg = cfg
        self.router_url = router_url.rstrip("/")
        self.journal = journal
        self.load_rps = load_rps
        self.extra_body = extra_body or {}
        self.transport = transport
        found = [spec for spec in cfg.engines if engine in (None, spec.iid)]
        if not found:
            raise ValueError(f"the fleet file has no engine {engine}")
        self.engine: EngineSpec = found[0]
        self.load_sent = 0
        self.load_failed = 0
        self.refusals = 0
        self.cached: dict[str, int | None] = {}

    async def run(self, mode: str, requests: int, tolerance: float) -> int:
        """Run a check and return the exit status."""
        if not self.journal.is_file():
            raise ValueError(f"{self.journal} is not a journal file")
        key = EngineKey(self.cfg, transport=self.transport)
        async with (
            key.client(timeout=self.cfg.request_timeout_s, transport=self.transport) as engines,
            httpx.AsyncClient(
                timeout=self.cfg.request_timeout_s, transport=self.transport
            ) as self.router,
            self.load(),
        ):
            self.engines = engines
            if mode == "codes":
                status = await self.codes(requests)
            elif mode == "lengths":
                status = await self.lengths(requests, tolerance)
            else:
                status = await self.cache(requests)
        if self.refusals:
            print(f"  info  the router refused {self.refusals} requests with HTTP 429 or 503")
        if self.load_rps > 0 and self.load_failed:
            status = failed(f"{self.load_failed} of {self.load_sent} uncounted requests failed")
        if self.load_rps > 0 and self.refusals:
            status = failed(f"the router refused {self.refusals} requests under load")
        return status

    @contextlib.asynccontextmanager
    async def load(self) -> AsyncIterator[None]:
        """Uncounted image requests to the router at --load-rps while the check runs."""
        if self.load_rps <= 0:
            yield
            return
        pending: set[asyncio.Task[None]] = set()
        shapes = sizes(8)

        async def one() -> None:
            body = self.body(media_prompt(*random.choice(shapes)))
            try:
                response = await self.router.post(self.router_url + CHAT, json=body)
                self.load_failed += response.status_code != 200
            except httpx.HTTPError:
                self.load_failed += 1

        async def offer() -> None:
            while True:
                await asyncio.sleep(random.expovariate(self.load_rps))
                self.load_sent += 1
                task = asyncio.create_task(one())
                pending.add(task)
                task.add_done_callback(pending.discard)

        offering = asyncio.create_task(offer())
        try:
            yield
        finally:
            offering.cancel()
            for task in [offering, *pending]:
                task.cancel()
            await asyncio.gather(offering, *pending, return_exceptions=True)
            print(f"  load  {self.load_sent} uncounted requests, {self.load_failed} not 200")

    def body(self, prompt: MediaPrompt, *, stream: bool = False) -> dict[str, Any]:
        """Greedy chat request of a prompt."""
        body: dict[str, Any] = {
            **self.extra_body,
            "model": self.cfg.model,
            "messages": prompt.messages,
            "max_tokens": OUTPUT_TOKENS,
            "temperature": 0.0,
        }
        if stream:
            body |= {"stream": True, "stream_options": {"include_usage": True}}
        return body

    async def ask_engine(self, prompt: MediaPrompt) -> str:
        """Answer of one engine without a KV transfer."""
        response = await self.engines.post(self.engine.url + CHAT, json=self.body(prompt))
        if response.status_code != 200:
            raise ValueError(f"HTTP {response.status_code}: {response.text[:300]}")
        return answer(response.json())

    async def post_router(self, body: dict[str, Any], rid: str) -> httpx.Response:
        """Router response to a body, sent again while the router is overloaded."""
        deadline = time.monotonic() + self.cfg.request_timeout_s
        while True:
            response = await self.router.post(
                self.router_url + CHAT, json=body, headers={"x-request-id": rid}
            )
            if response.status_code not in (429, 503) or time.monotonic() >= deadline:
                return response
            self.refusals += 1
            await asyncio.sleep(REFUSAL_WAIT_S)

    async def ask_router(self, prompt: MediaPrompt, served: dict[str, MediaPrompt]) -> str:
        """Answer through the router, with the request ID of the prompt recorded in served."""
        rid = f"media-check-{uuid.uuid4().hex}"
        response = await self.post_router(self.body(prompt), rid)
        served[rid] = prompt
        if response.status_code != 200:
            raise RouterError(f"HTTP {response.status_code}: {response.text[:300]}")
        payload = response.json()
        self.cached[rid] = cached_tokens(payload)
        return answer(payload)

    async def missing(self, prompts: list[MediaPrompt], ask: Ask, slots: int) -> list[Miss]:
        """Each prompt whose answer lacks its code, with a description of the answer."""
        limit = asyncio.Semaphore(slots)

        async def one(prompt: MediaPrompt) -> Miss | None:
            async with limit:
                try:
                    text = await ask(prompt)
                except (httpx.HTTPError, ValueError, LookupError, TypeError) as error:
                    problem = f"{prompt.image_bytes} bytes: {type(error).__name__}: {error}"
                    return Miss(prompt, problem, isinstance(error, RouterError | httpx.HTTPError))
            if has_code(text, prompt.code):
                return None
            problem = f"{prompt.image_bytes} bytes: expected {prompt.code}, received {text!r}"
            return Miss(prompt, problem)

        found = await asyncio.gather(*(one(prompt) for prompt in prompts))
        return [item for item in found if item is not None]

    def prompts(self, count: int) -> list[MediaPrompt]:
        """Prompts whose images take each size in turn."""
        shapes = sizes(8)
        return [media_prompt(*shapes[n % len(shapes)]) for n in range(count)]

    async def codes(self, requests: int) -> int:
        """Check the codes of requests on one engine, then of split requests."""
        alone = await self.missing(self.prompts(requests), self.ask_engine, CONCURRENCY)
        if alone:
            return failed(
                f"invalid run: {len(alone)} of {requests} requests to {self.engine.iid} alone "
                f"did not return their code ({alone[0].problem})",
                [miss.problem for miss in alone],
            )
        print(f"  ok    {self.engine.iid} alone returned {requests} of {requests} codes")
        counted = 0
        for _ in range(ROUNDS):
            served: dict[str, MediaPrompt] = {}
            prompts = self.prompts(requests - counted)
            ask = partial(self.ask_router, served=served)
            if wrong := await self.missing(prompts, ask, CONCURRENCY):
                return await self.explain(wrong, len(prompts))
            rows = await await_rows(self.journal, set(served))
            if unknown := len(served) - len(rows):
                return failed(f"{self.journal} has no row for {unknown} requests")
            counted += sum(map(split, rows.values()))
            if counted >= requests:
                print(f"  ok    {counted} of {counted} split requests returned their codes")
                return 0
        return failed(f"only {counted} of {requests} requests used two engines without a retry")

    async def explain(self, wrong: list[Miss], sent: int) -> int:
        """Ask the one engine about each image that the router's answer missed, and report.

        A router error fails the check. An image that the engine alone reads is a transfer
        failure, and one that it misreads again is a misread, which alone makes the run invalid.
        """
        errors = [miss.problem for miss in wrong if miss.error]
        answered = [miss for miss in wrong if not miss.error]
        again = await self.missing([m.prompt for m in answered], self.ask_engine, CONCURRENCY)
        misread_ids = {id(miss.prompt) for miss in again}
        misreads = [m.problem for m in answered if id(m.prompt) in misread_ids]
        transfers = [m.problem for m in answered if id(m.prompt) not in misread_ids]
        for problem in misreads if errors or transfers else []:
            print(f"  info  misread by {self.engine.iid} alone too: {problem}")
        if errors:
            failed(
                f"{len(errors)} of {sent} requests through the router failed ({errors[0]})", errors
            )
        if transfers:
            failed(
                f"{len(transfers)} of {sent} requests through the router did not return their "
                f"code, which {self.engine.iid} alone read in the same images ({transfers[0]})",
                transfers,
            )
        if errors or transfers:
            return 1
        return failed(
            f"invalid run: {len(misreads)} of {sent} requests through the router did not return "
            f"their code, and {self.engine.iid} alone misread the same images ({misreads[0]})",
            misreads,
        )

    async def prefix_hits(self) -> int | None:
        """Prefix cache hits that the engines' metrics report in total, or None without any."""
        total = None
        for engine in self.cfg.engines:
            try:
                response = await self.engines.get(engine.url + "/metrics")
            except httpx.HTTPError:
                continue
            if response.status_code != 200:
                continue
            for line in response.text.splitlines():
                name, _, value = line.rpartition(" ")
                if not line.startswith("#") and PREFIX_HITS in name.split("{")[0]:
                    with contextlib.suppress(ValueError):
                        total = (total or 0) + int(float(value))
        return total

    async def cache(self, pairs: int) -> int:
        """Check pairs with the same text and different images until enough share two engines."""
        hits_before = await self.prefix_hits()
        counted = sent = reported = 0
        while counted < pairs and sent < pairs * ROUNDS:
            prefix = f"Request pair {sent}. " + FILLER * CACHE_FILLERS
            shape = sizes(8)[sent % 8]
            # With the image first, every cached block of the text follows a different image.
            first = sent % 2 == 1
            pair = [media_prompt(*shape, prefix=prefix, image_first=first) for _ in range(2)]
            served: dict[str, MediaPrompt] = {}
            ask = partial(self.ask_router, served=served)
            sent += 1
            if wrong := await self.missing(pair, ask, 1):
                return failed(
                    f"pair {sent}: a request did not return its own code ({wrong[0].problem})"
                )
            rows = await await_rows(self.journal, set(served))
            if not same_engines([rows.get(rid) for rid in served]):
                continue
            counted += 1
            second = self.cached.get(list(served)[-1])
            if second is not None:
                reported += 1
                if second <= 0:
                    return failed(f"pair {sent}: the second request had no cached tokens")
        if counted < pairs:
            return failed(f"only {counted} of {sent} pairs ran on the same two engines")
        if reported:
            print(f"  ok    the second request of {reported} pairs had cached tokens")
        hits_after = await self.prefix_hits()
        if hits_before is not None and hits_after is not None:
            if hits_after <= hits_before:
                return failed("the engines' prefix cache metrics show no hits during the pairs")
            print(f"  ok    the engines' prefix caches had {hits_after - hits_before} hits")
        elif not reported:
            print(
                "  info  the engines reported no cached tokens or prefix cache hits, "
                "so cache hits are not confirmed"
            )
        print(f"  ok    {counted} pairs on the same two engines returned their own codes")
        return 0

    async def lengths(self, requests: int, tolerance: float) -> int:
        """Compare the router's counted and estimated prompt lengths with the engine's."""
        reported: dict[str, tuple[int, int]] = {}
        for prompt in (image_prompt(*shape) for shape in length_sizes(requests)):
            rid = f"media-check-{uuid.uuid4().hex}"
            response = await self.post_router(self.body(prompt, stream=True), rid)
            if response.status_code != 200:
                return failed(f"router HTTP {response.status_code}: {response.text[:300]}")
            usage = stream_usage(response.text)
            if usage is None:
                return failed(f"the stream of {rid} has no usage.prompt_tokens")
            reported[rid] = (prompt.image_bytes, usage)
        rows = await await_rows(self.journal, set(reported))
        worst = worst_estimate = 0.0
        estimated = 0
        for rid, (size, engine) in reported.items():
            row = rows.get(rid)
            if row is None:
                return failed(f"{self.journal} has no row for {rid}")
            source = row.get("input_len_source")
            estimated += source != "engine"
            error = abs(row["input_len"] - engine) / engine
            guess = row.get("input_estimate")
            guess_error = abs(guess - engine) / engine if isinstance(guess, int) else None
            if source == "engine":
                worst = max(worst, error)
            if guess_error is not None:
                worst_estimate = max(worst_estimate, guess_error)
            mark = "ok" if source == "engine" and error <= tolerance else "FAIL"
            shown = "none" if guess_error is None else f"{guess} ({guess_error:.1%})"
            print(
                f"  {mark:5} {size} bytes: engine {engine}, router {row['input_len']} from "
                f"{source} ({error:.1%}), estimate {shown}"
            )
        print(f"  info  largest estimate difference {worst_estimate:.1%}, without a limit")
        if estimated:
            return failed(f"the router estimated {estimated} of {requests} prompt lengths")
        if worst > tolerance:
            return failed(f"a counted prompt length differs from the engine's by {worst:.1%}")
        print(f"  ok    {requests} counted prompt lengths within {tolerance:.0%} of the engine's")
        return 0


def json_object(text: str) -> dict[str, Any]:
    """JSON object of an option."""
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not JSON: {exc}") from None
    if not isinstance(value, dict):
        raise argparse.ArgumentTypeError("must be a JSON object")
    return value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Options of the media check."""
    options = argparse.ArgumentParser(description=DESCRIPTION)
    options.add_argument("mode", choices=("codes", "lengths", "cache"), help="check to run")
    options.add_argument("--fleet", type=Path, required=True, help="router fleet file")
    options.add_argument("--router-url", required=True, help="URL of the router that serves")
    options.add_argument(
        "--journal", type=Path, required=True, help="request journal of the router"
    )
    options.add_argument(
        "--engine", help="engine ID in the fleet file for requests to one engine, the first one"
    )
    options.add_argument(
        "--requests",
        type=int,
        help="number of requests, or of pairs for cache: 300 for codes, 20 for lengths, 100 "
        "for cache",
    )
    options.add_argument(
        "--tolerance", type=float, default=0.05, help="largest relative length difference"
    )
    options.add_argument(
        "--load-rps",
        type=float,
        default=0.0,
        help="average rate of uncounted background image requests to the router, 0 for none",
    )
    options.add_argument(
        "--extra-body",
        type=json_object,
        default={},
        help="JSON object of more fields for each request body, such as "
        '\'{"chat_template_kwargs": {"enable_thinking": false}}\' for a model that thinks first',
    )
    return options.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run the media check from the command line."""
    args = parse_args(argv)
    requests = args.requests or {"codes": 300, "lengths": 20, "cache": 100}[args.mode]
    cfg = FleetConfig.load(args.fleet)
    check = MediaCheck(
        cfg,
        args.router_url,
        args.journal,
        args.engine,
        load_rps=args.load_rps,
        extra_body=args.extra_body,
    )
    return asyncio.run(check.run(args.mode, requests, args.tolerance))


if __name__ == "__main__":
    raise SystemExit(main())
