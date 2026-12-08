"""The `narwhal dev ask` command, which sends prompts through the router of a workstation fleet."""

from __future__ import annotations

import asyncio
import json
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from ..observability.journal import journal_files
from . import lifecycle

REQUEST_TIMEOUT_S = 300.0
JOURNAL_WAIT_S = 2.0
JOURNAL_TAIL_BYTES = 1 << 20
PHASES = ("launched", "ready", "degraded")
PROMPTS = (
    "What is the capital of Japan?",
    "Explain in one sentence why the sky is blue.",
    "List three uses of a paperclip.",
    "What is 17 multiplied by 6?",
    "Give a synonym for the word quick.",
    "Describe the taste of a lemon in one sentence.",
    "Name two planets that have rings.",
    "What does a thermometer measure?",
    "Write a one-sentence weather report for a rainy day.",
    "Which is heavier, a kilogram of iron or a kilogram of feathers?",
    "Translate the word water into French.",
    "Why do people sleep? Answer in one sentence.",
)


@dataclass(frozen=True)
class Answer:
    """Outcome of one streamed request: the reply, its timings and its token count."""

    ok: bool
    text: str = ""
    error: str = ""
    request_id: str | None = None
    ttft_s: float | None = None
    tpot_s: float | None = None
    output_tokens: int | None = None
    seconds: float = 0.0


def _body(model: str, prompt: str, max_tokens: int, extra: dict[str, Any]) -> dict[str, Any]:
    """Streaming chat completion request for one prompt."""
    return {
        **extra,
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
    }


def _piece(chunk: dict[str, Any]) -> tuple[str, bool]:
    """Reply text of a stream chunk, and whether the chunk carries output."""
    text, output = "", False
    choices = chunk.get("choices")
    for choice in choices if isinstance(choices, list) else []:
        delta = choice.get("delta") if isinstance(choice, dict) else None
        if not isinstance(delta, dict):
            continue
        content = delta.get("content")
        if isinstance(content, str):
            text += content
        output = output or bool(content or delta.get("reasoning_content"))
    return text, output


async def ask(
    client: httpx.AsyncClient, url: str, body: dict[str, Any], clock: Any = time.monotonic
) -> Answer:
    """Send one streamed chat completion and time its first token and its token interval."""
    started = clock()
    first = last = None
    text, tokens, request_id = "", None, None
    try:
        async with client.stream("POST", url + "/v1/chat/completions", json=body) as response:
            request_id = response.headers.get("x-request-id")
            if response.status_code != 200:
                detail = (await response.aread()).decode(errors="replace")[:200]
                return Answer(False, error=f"HTTP {response.status_code}: {detail}")
            async for line in response.aiter_lines():
                if not line.startswith("data: {"):
                    continue
                chunk = json.loads(line[6:])
                if chunk.get("error"):
                    return Answer(False, error=json.dumps(chunk["error"])[:200])
                piece, output = _piece(chunk)
                text += piece
                if output:
                    last = clock()
                    if first is None:
                        first = last
                usage = chunk.get("usage")
                if isinstance(usage, dict) and type(usage.get("completion_tokens")) is int:
                    tokens = usage["completion_tokens"]
    except (httpx.HTTPError, ValueError) as exc:
        return Answer(False, error=f"{type(exc).__name__}: {exc}"[:200], request_id=request_id)
    ended = clock()
    interval = (
        (last - first) / (tokens - 1)
        if first is not None and last is not None and last > first and tokens and tokens > 1
        else None
    )
    return Answer(
        True,
        text=text,
        request_id=request_id,
        ttft_s=None if first is None else first - started,
        tpot_s=interval,
        output_tokens=tokens,
        seconds=ended - started,
    )


def percentile(values: list[float], fraction: float) -> float | None:
    """Nearest-rank percentile of the values, or None without values."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def _round(value: float | None, digits: int) -> float | None:
    return None if value is None else round(value, digits)


def _spread(values: list[float]) -> dict[str, float | None]:
    """Median and 95th percentile of the values."""
    return {"p50": _round(percentile(values, 0.5), 4), "p95": _round(percentile(values, 0.95), 4)}


def _rows(journal: Path) -> list[dict]:
    """Rows at the tail of the journal, newest first."""
    try:
        with journal.open("rb") as stream:
            stream.seek(0, 2)
            stream.seek(max(0, stream.tell() - JOURNAL_TAIL_BYTES))
            lines = stream.read().decode(errors="replace").splitlines()
    except OSError:
        return []
    rows = []
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _legs(journal: Path, request_id: str | None) -> dict[str, Any]:
    """Engines that served the prefill and the decode of a request, read from the journal."""
    deadline = time.monotonic() + JOURNAL_WAIT_S
    while request_id is not None:
        for file in reversed(journal_files(journal)):
            for row in _rows(file):
                if row.get("rid") == request_id:
                    return {"prefill": row.get("prefill_iid"), "decode": row.get("decode_iid")}
        if time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    return {"prefill": None, "decode": None}


async def _many(
    url: str, bodies: list[dict[str, Any]], concurrency: int, transport: Any
) -> tuple[list[Answer], float]:
    """Send the requests at the given concurrency and return the answers and the elapsed seconds."""
    gate = asyncio.Semaphore(concurrency)
    async with httpx.AsyncClient(
        timeout=REQUEST_TIMEOUT_S,
        trust_env=False,
        transport=transport,
        limits=httpx.Limits(max_connections=concurrency),
    ) as client:

        async def one(body: dict[str, Any]) -> Answer:
            async with gate:
                return await ask(client, url, body)

        started = time.monotonic()
        answers = await asyncio.gather(*(one(body) for body in bodies))
        return list(answers), time.monotonic() - started


def run(
    root: Path,
    *,
    prompt: str | None = None,
    repeat: int | None = None,
    concurrency: int = 1,
    max_tokens: int = 128,
    transport: Any = None,
) -> dict:
    """Send one prompt and report its reply, or send repeated requests and report their spread."""
    if prompt is None and repeat is None:
        raise ValueError("give a prompt, --repeat for the built-in prompts, or both")
    if (repeat is not None and repeat < 1) or concurrency < 1 or max_tokens < 1:
        raise ValueError("--repeat, --concurrency and --max-tokens must be positive")
    config = lifecycle.instance(root)
    state = lifecycle._read_state(root) if (root / "lifecycle.json").exists() else {}
    if state.get("phase") not in PHASES:
        raise ValueError(
            f"dev ask requires a launched instance; this one is {state.get('phase', 'stopped')}"
        )
    run_directory = Path(state["run"])
    model = lifecycle.read(run_directory / "fleet.json")["model"]
    extra = lifecycle.read(root / "template.json").get("request", {})
    url = config["router_url"]
    if repeat is None:
        prompts = [prompt or ""]
    else:
        prompts = [prompt or PROMPTS[i % len(PROMPTS)] for i in range(repeat)]
    if repeat is None:
        extra = {"temperature": 0, **extra}
    bodies = [_body(model, text, max_tokens, extra) for text in prompts]
    answers, seconds = asyncio.run(_many(url, bodies, concurrency, transport))
    if repeat is None:
        answer = answers[0]
        if not answer.ok:
            raise lifecycle.LifecycleOperationError(f"the request failed: {answer.error}")
        return {
            "status": "answered",
            "reply": answer.text,
            "ttft_s": _round(answer.ttft_s, 4),
            "output_tokens": answer.output_tokens,
            "tokens_per_second": _round(None if not answer.tpot_s else 1 / answer.tpot_s, 1),
            "engines": _legs(run_directory / "journal.jsonl", answer.request_id),
        }
    served = [answer for answer in answers if answer.ok]
    failed = len(answers) - len(served)
    counts = [answer.output_tokens for answer in served if answer.output_tokens is not None]
    return {
        "status": "completed",
        "requests": len(answers),
        "failed": failed,
        "concurrency": concurrency,
        "seconds": round(seconds, 2),
        "ttft_s": _spread([a.ttft_s for a in served if a.ttft_s is not None]),
        "tpot_s": _spread([a.tpot_s for a in served if a.tpot_s is not None]),
        "requests_per_second": _round(len(served) / seconds if seconds > 0 else None, 1),
        "output_tokens_per_second": _round(
            sum(counts) / seconds if counts and seconds > 0 else None, 1
        ),
        "replies_without_token_count": len(served) - len(counts),
        **({"errors": sorted({a.error for a in answers if not a.ok})[:5]} if failed else {}),
    }
