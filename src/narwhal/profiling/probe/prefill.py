"""Cold prefill probe."""

from __future__ import annotations

import asyncio
import statistics
import time

import httpx

from ...engines.dialect import EngineDialect
from .engine import completion_body, make_prompt
from .sweep import PREFILL_LENS, PREFILL_QUEUE_PROMPTS, PREFILL_REPEATS


async def probe_prefill(
    client: httpx.AsyncClient,
    url: str,
    model: str,
    dialect: EngineDialect,
    lens: tuple[int, ...] = PREFILL_LENS,
    repeats: int = PREFILL_REPEATS,
    chars_per_token: float = 3.8,
    max_model_len: int | None = None,
    observation_timeout_s: float | None = None,
) -> list[tuple[float, float]]:
    """Input length and elapsed time of each cold one-token completion on an engine."""
    prompts: list[tuple[str, int]] = []
    for target in lens:
        prompt, n = await make_prompt(
            client,
            url,
            model,
            target,
            dialect,
            chars_per_token,
            timeout_s=observation_timeout_s or 30.0,
        )
        if max_model_len is not None and n + 1 > max_model_len:
            raise ValueError(
                f"prefill input {n} plus one output token exceeds {url} max_model_len "
                f"{max_model_len}; choose shorter --prefill-lens"
            )
        prompts.append((prompt, n))
    samples: list[tuple[float, float]] = []
    for _ in range(repeats):
        for prompt, n in prompts:
            start = time.monotonic()
            await _prefill_once(client, url, model, dialect, prompt, n, observation_timeout_s)
            samples.append((float(n), time.monotonic() - start))
    for _, n in prompts:
        median = statistics.median(elapsed for length, elapsed in samples if length == n)
        print(f"    prefill {n:>6} tok -> {median * 1000:7.1f} ms median")
    return samples


async def probe_prefill_queue(
    client: httpx.AsyncClient,
    url: str,
    model: str,
    dialect: EngineDialect,
    targets: tuple[int, ...],
    count: int = PREFILL_QUEUE_PROMPTS,
    repeats: int = PREFILL_REPEATS,
    chars_per_token: float = 3.8,
    observation_timeout_s: float | None = None,
) -> list[tuple[float, float, float]]:
    """Prompt count, mean prompt length and elapsed time of each burst of concurrent prompts.

    Each prompt of a burst starts with its own text, so that no prompt reuses another's prefix.
    """
    samples: list[tuple[float, float, float]] = []
    for target in targets:
        bursts = []
        for repeat in range(repeats):
            prompts = [
                await make_prompt(
                    client,
                    url,
                    model,
                    target,
                    dialect,
                    chars_per_token,
                    timeout_s=observation_timeout_s or 30.0,
                    prefix=f"burst {target}.{repeat}.{index}: ",
                )
                for index in range(count)
            ]
            start = time.monotonic()
            async with asyncio.TaskGroup() as group:
                for prompt, n in prompts:
                    group.create_task(
                        _prefill_once(client, url, model, dialect, prompt, n, observation_timeout_s)
                    )
            elapsed = time.monotonic() - start
            bursts.append(elapsed)
            samples.append((float(count), sum(n for _, n in prompts) / count, elapsed))
        median = statistics.median(bursts)
        print(f"    prefill queue {count} x {target} tok -> {median * 1000:7.1f} ms median")
    return samples


async def _prefill_once(
    client: httpx.AsyncClient,
    url: str,
    model: str,
    dialect: EngineDialect,
    prompt: str,
    n: int,
    observation_timeout_s: float | None,
) -> None:
    """Send one cold one-token completion and check its token usage."""
    body = completion_body(model, prompt, 1, dialect, dialect.cold_probe_extras())
    timeout = observation_timeout_s or 300.0
    r = await client.post(f"{url}/v1/completions", json=body, timeout=timeout)
    if r.status_code != 200:
        raise RuntimeError(f"prefill probe failed on {url} ({r.status_code}): {r.text[:200]}")
    try:
        result = r.json()
        usage = result["usage"]
        choices = result["choices"]
        valid = (
            not result.get("error")
            and isinstance(usage, dict)
            and type(usage.get("prompt_tokens")) is int
            and usage["prompt_tokens"] == n
            and type(usage.get("completion_tokens")) is int
            and usage["completion_tokens"] == 1
            and isinstance(choices, list)
            and len(choices) == 1
            and choices[0]["finish_reason"] == "length"
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        valid = False
    if not valid:
        raise RuntimeError("prefill probe lacks a complete response with exact token usage")
