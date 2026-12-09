"""Output check for requests that are split between two engines."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

import httpx

from ... import command_results as results
from ...backends import load as load_backend
from ...config import EngineSpec, FleetConfig
from ...engines.engine_key import EngineKey
from ...engines.validation import can_produce
from ...profiling.calibration import verify_calibration
from ...profiling.probe.drain import router_headers
from ...profiling.probe.engine import cache_block_tokens
from ...types import Role

REQUESTS = 300
CONCURRENCY = 4
CODE_DIGITS = 8
OUTPUT_TOKENS = 64
MIN_PROMPT_TOKENS = 256
ROUNDS = 4
REFUSAL_WAIT_S = 1.0
JOURNAL_WAIT_S = 30.0
COMPLETIONS = "/v1/completions"
FILLER = (
    "The harbor was quiet in the morning. A baker opened the shop and swept the floor. "
    "Two boats left the pier, and a train crossed the bridge behind the old mill. "
)
QUESTION = "\nQuestion: What is the secret code?\nAnswer: The secret code is"


@dataclass(frozen=True)
class Prompt:
    """Prompt token IDs and the code that the response must contain."""

    tokens: list[int]
    code: str


Ask = Callable[[Prompt], Awaitable[str]]


def prompt_lengths(block: int, longest: int) -> tuple[int, ...]:
    """Prompt lengths around a KV block boundary, and one that fills the calibrated length."""
    # A multiple of the block size, which SGLang can report as one token.
    boundary = -(-MIN_PROMPT_TOKENS // block) * block
    # The calibration leaves room for two output tokens after its longest prompt.
    return boundary - 1, boundary, boundary + 1, longest + 2 - OUTPUT_TOKENS


class PromptMaker:
    """Generator for exact-length prompts with a code at a random position."""

    def __init__(self, tokenize: Callable[..., Awaitable[list[int]]]) -> None:
        self.tokenize = tokenize
        self.start: list[int] = []
        self.filler: list[int] = []
        self.question: list[int] = []

    async def make(self, length: int) -> Prompt:
        """Prompt with a new code."""
        if not self.filler:
            self.filler = await self.tokenize(FILLER)
            self.question = await self.tokenize(QUESTION)
            special = await self.tokenize(FILLER, special=True)
            if special[-len(self.filler) :] == self.filler:
                self.start = special[: -len(self.filler)]
        code = "".join(secrets.choice("0123456789") for _ in range(CODE_DIGITS))
        sentence = await self.tokenize(f"\nThe secret code is {code}.\n")
        room = length - len(self.start) - len(sentence) - len(self.question)
        if room < 0:
            raise ValueError(f"a prompt of {length} tokens is too short for a code")
        filler = (self.filler * (room // len(self.filler) + 1))[:room]
        at = secrets.randbelow(room + 1)
        tokens = [*self.start, *filler[:at], *sentence, *filler[at:], *self.question]
        return Prompt(tokens, code)


def has_code(text: str, code: str) -> bool:
    """Whether a text contains a code, with or without separators between the digits."""
    return code in re.sub(r"[\s,-]", "", text)


def split(row: dict[str, Any]) -> bool:
    """Whether the first attempt of a request used two engines."""
    pair = row.get("prefill_iid"), row.get("decode_iid")
    return None not in pair and pair[0] != pair[1] and row.get("attempts") == 1


def journal_rows(journal: Path, wanted: set[str]) -> dict[str, dict[str, Any]]:
    """Request rows of the current and the rotated journal, by client request ID."""
    rows = {}
    for path in (journal.with_name(journal.name + ".1"), journal):
        if not path.exists():
            continue
        for line in path.read_text(errors="replace").splitlines():
            if '"client_rid"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("client_rid") in wanted:
                rows[row["client_rid"]] = row
    return rows


async def await_rows(journal: Path, wanted: set[str]) -> dict[str, dict[str, Any]]:
    """Journal rows for the requests, read until all are written or the wait ends."""
    deadline = time.monotonic() + JOURNAL_WAIT_S
    while len(rows := journal_rows(journal, wanted)) < len(wanted):
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.5)
    return rows


class OutputCheck:
    """Code prompts sent to one engine, then through the router to pairs of engines."""

    def __init__(
        self,
        cfg: FleetConfig,
        router_url: str,
        journal: Path,
        requests: int = REQUESTS,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.cfg = cfg
        self.router_url = router_url.rstrip("/")
        self.journal = journal
        self.requests = requests
        self.transport = transport
        self.backend = load_backend(cfg.backend)
        self.prompts = PromptMaker(self.tokenize)
        self.engine: EngineSpec = cfg.engines[0]

    async def run(self) -> int:
        """Run the check and return the exit status."""
        if not self.journal.is_file():
            raise ValueError(f"{self.journal} is not a journal file")
        key = EngineKey(self.cfg, transport=self.transport)
        async with (
            key.client(
                timeout=self.cfg.request_timeout_s, transport=self.transport
            ) as self.engines,
            httpx.AsyncClient(
                timeout=self.cfg.request_timeout_s, transport=self.transport
            ) as self.router,
        ):
            self.engine = await self.prefill_engine()
            lengths = await self.lengths(key)
            print(f"output: prompts of {', '.join(map(str, lengths))} tokens")
            return await self.compare(lengths)

    async def compare(self, lengths: tuple[int, ...]) -> int:
        """Send the prompts to one engine and through the router, and report missing codes."""
        alone = await self.missing(await self.make(lengths, self.requests), self.ask_engine)
        if alone:
            if self.engine.iid not in await self.prefill_engines():
                raise RuntimeError(
                    f"{self.engine.iid} left the prefill role, so run the check again"
                )
            return self.failed(
                "output_check_invalid",
                f"invalid run: {len(alone)} of {self.requests} prompts to {self.engine.iid} alone "
                f"did not return their code ({alone[0]})",
            )
        print(f"  ok    {self.engine.iid} alone returned {self.requests} of {self.requests} codes")
        counted = 0
        for _ in range(ROUNDS):
            prompts = await self.make(lengths, self.requests - counted)
            served: set[str] = set()
            if wrong := await self.missing(prompts, partial(self.ask_router, served=served)):
                return self.failed(
                    "output_check_failed",
                    f"{len(wrong)} of {len(prompts)} prompts through the router did not return "
                    f"their code ({wrong[0]})",
                )
            rows = await await_rows(self.journal, served)
            if unknown := len(served) - len(rows):
                noun = "request" if unknown == 1 else "requests"
                return self.failed(
                    "output_check_failed", f"{self.journal} has no row for {unknown} {noun}"
                )
            counted += sum(map(split, rows.values()))
            if counted >= self.requests:
                print(f"  ok    {counted} of {counted} split requests returned their codes")
                results.set_data({"requests": counted, "prompt_tokens": list(lengths)})
                return 0
        return self.failed(
            "output_check_failed",
            f"only {counted} of {self.requests} requests used two engines without a retry",
        )

    async def make(self, lengths: tuple[int, ...], count: int) -> list[Prompt]:
        """Prompts that use each length in turn."""
        return [await self.prompts.make(lengths[n % len(lengths)]) for n in range(count)]

    def failed(self, code: str, problem: str) -> int:
        """Report a problem and return the exit status."""
        print(f"  FAIL  {problem}")
        results.record_error(code, problem, stage="output")
        return 1

    async def prefill_engines(self) -> list[str]:
        """Engines in service that the router holds in the prefill role."""
        url = f"{self.router_url}/narwhal/state"
        response = await self.router.get(url, headers=router_headers())
        response.raise_for_status()
        try:
            state = response.json()
            held, ejected = state["pools"][Role.PREFILL.value], state["ejected"]
        except (ValueError, LookupError, TypeError) as error:
            raise RuntimeError(f"{url} didn't return engine pools") from error
        return [iid for iid in held if iid not in ejected]

    async def prefill_engine(self) -> EngineSpec:
        """First engine of the fleet file that can prefill and has the prefill role."""
        held = await self.prefill_engines()
        for spec in self.cfg.engines:
            if spec.iid in held and can_produce(spec):
                return spec
        raise RuntimeError("none of the prefill engines in the fleet file are in service")

    async def lengths(self, key: EngineKey) -> tuple[int, ...]:
        """Prompt lengths for the engine's KV block size and the fleet's calibration."""
        block = await cache_block_tokens(self.engines, self.engine.url, self.backend.metrics)
        if block is None:
            raise RuntimeError(f"{self.engine.iid} didn't report a KV block size")
        calibration = await verify_calibration(self.cfg, key=key, transport=self.transport)
        if calibration.longest_input_tokens is None:
            problems = "; ".join(calibration.problems) or calibration.status
            raise ValueError(f"the output check requires a first-token calibration: {problems}")
        return prompt_lengths(block, calibration.longest_input_tokens)

    async def tokenize(self, text: str, *, special: bool = False) -> list[int]:
        """Token IDs of a text, with or without the special tokens of a prompt."""
        dialect = self.backend.dialect
        body = {"prompt": text, "add_special_tokens": special}
        response = await self.engines.post(
            f"{self.engine.url}{dialect.tokenize_path}",
            json=dialect.tokenize_request(self.cfg.model, body),
        )
        if response.status_code != 200:
            raise RuntimeError(
                f"{self.engine.iid} did not tokenize a prompt: "
                f"HTTP {response.status_code}: {response.text[:300]}"
            )
        payload = response.json()
        found = dialect.tokenize_token_ids(payload) if isinstance(payload, dict) else None
        if found is None:
            raise RuntimeError(f"{self.engine.iid} didn't return token IDs")
        return found

    async def missing(self, prompts: Iterable[Prompt], ask: Ask) -> list[str]:
        """Description of each response that is missing its code."""
        slots = asyncio.Semaphore(CONCURRENCY)

        async def one(prompt: Prompt) -> str | None:
            async with slots:
                try:
                    text = await ask(prompt)
                except (httpx.HTTPError, ValueError) as error:
                    return f"{len(prompt.tokens)} tokens: {type(error).__name__}: {error}"
            if has_code(text, prompt.code):
                return None
            return f"{len(prompt.tokens)} tokens: expected {prompt.code}, received {text!r}"

        answers = await asyncio.gather(*(one(prompt) for prompt in prompts))
        return [answer for answer in answers if answer is not None]

    async def ask_engine(self, prompt: Prompt) -> str:
        """Response from one engine without a KV transfer."""
        dialect = self.backend.dialect
        url = self.engine.url + COMPLETIONS
        alone = dialect.peerless_fields()
        if alone is None:
            body = {**self.body(prompt.tokens, OUTPUT_TOKENS), **dialect.cold_probe_extras()}
            return output_text(await self.engines.post(url, json=body))
        # SGLang prefill engines return one token per request.
        tokens = list(prompt.tokens)
        text = ""
        while len(tokens) < len(prompt.tokens) + OUTPUT_TOKENS and not has_code(text, prompt.code):
            body = {**self.body(tokens, 1), **alone, **dialect.token_id_fields()}
            response = await self.engines.post(url, json=body)
            text += output_text(response)
            if not (written := response.json()["choices"][0].get("token_ids")):
                raise ValueError(f"{self.engine.iid} didn't return token IDs")
            tokens += written
        return text

    async def ask_router(self, prompt: Prompt, served: set[str]) -> str:
        """Response from the router, retried while it is overloaded."""
        body = self.body(prompt.tokens, OUTPUT_TOKENS)
        deadline = time.monotonic() + self.cfg.request_timeout_s
        while True:
            rid = f"output-check-{uuid.uuid4().hex}"
            response = await self.router.post(
                self.router_url + COMPLETIONS, json=body, headers={"x-request-id": rid}
            )
            if response.status_code not in (429, 503) or time.monotonic() >= deadline:
                break
            await asyncio.sleep(REFUSAL_WAIT_S)
        text = output_text(response)
        served.add(rid)
        return text

    def body(self, tokens: list[int], output: int) -> dict[str, Any]:
        """Completion request with greedy sampling."""
        return {
            "model": self.cfg.model,
            "prompt": tokens,
            "max_tokens": output,
            "temperature": 0.0,
            "add_special_tokens": False,
        }


def output_text(response: httpx.Response) -> str:
    """Text of a completion response."""
    if response.status_code != 200:
        raise ValueError(f"HTTP {response.status_code}: {response.text[:300]}")
    try:
        text = response.json()["choices"][0]["text"]
    except (ValueError, LookupError, TypeError):
        text = None
    if not isinstance(text, str):
        raise ValueError(f"no completion text in {response.text[:300]}")
    return text
