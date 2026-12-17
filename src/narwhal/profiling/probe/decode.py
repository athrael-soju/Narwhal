"""Decode probes for the token interval by batch and for the slowdown under prefill."""

from __future__ import annotations

import asyncio
import math
import random
import statistics
import time
from contextlib import aclosing, nullcontext

import httpx

from ...engines.dialect import EngineDialect
from ...engines.stream import event_choices, sse_events, token_ids
from ..model import Profile
from ..tasks import cancel_tasks
from .engine import completion_body, make_prompt
from .sweep import DECODE_CONCURRENCY, DECODE_INPUT_LENS, DECODE_TOKENS, PREFILL_SHARES

DECODE_RETRIES = 3
LARGEST_FIT_KV_SHARE = 0.8
ENGINE_ERROR_RETRIES = 2


class DecodeEngineError(RuntimeError):
    """Error returned by an engine during a decode probe."""

    pass


async def _one_decode_stream(
    client: httpx.AsyncClient,
    url: str,
    model: str,
    prompt: str,
    input_len: int,
    state: dict[str, float],
    samples: list[tuple[float, float, float]],
    dialect: EngineDialect,
    tokens: int = DECODE_TOKENS,
) -> None:
    """Stream one decode request and record the token gaps while the whole cohort is resident."""
    exact = dialect.token_ids
    if not exact and not dialect.one_token_chunks:
        raise RuntimeError("decode profiling requires exact output token IDs")
    body = {
        "model": model,
        "prompt": prompt,
        "max_tokens": tokens,
        "temperature": 0.0,
        "stream": True,
        **dialect.decode_probe_extras(tokens),
        **dialect.cold_probe_extras(),
        **(
            {"return_token_ids": True, "stream_interval": 1}
            if exact
            else {"stream_options": {"include_usage": True}}
        ),
    }
    reported: int | None = None
    mine = 0
    last: float | None = None
    last_epoch = -1.0
    done = False
    finished = False
    try:
        async with client.stream("POST", f"{url}/v1/completions", json=body) as r:
            if r.status_code != 200:
                detail = (await r.aread()).decode("utf-8", "replace")
                raise DecodeEngineError(
                    f"decode probe failed on {url} ({r.status_code}): {detail[:200]}"
                )
            async with aclosing(sse_events(r.aiter_bytes())) as events:
                async for event in events:
                    if not event.line.startswith("data:"):
                        continue
                    if event.done:
                        done = True
                        break
                    if event.malformed:
                        raise RuntimeError("decode probe returned malformed SSE")
                    obj = event.data
                    if obj is None or obj.get("error"):
                        detail = str(obj.get("error"))[:200] if obj is not None else "no data"
                        raise DecodeEngineError(
                            f"decode probe returned an error on {url}: {detail}"
                        )
                    try:
                        choices = event_choices(obj)
                    except ValueError as exc:
                        raise RuntimeError("decode probe returned invalid choices") from exc
                    if len(choices) > 1:
                        raise RuntimeError("decode probe returned invalid choices")
                    if not exact:
                        usage = obj.get("usage")
                        if isinstance(usage, dict) and not choices:
                            count = usage.get("completion_tokens")
                            reported = count if type(count) is int else -1
                    ids = token_ids(choices) if exact else [0] * len(choices)
                    if ids is None:
                        raise RuntimeError("decode probe SSE event lacks exact token IDs")
                    if any(choice.get("finish_reason") is not None for choice in choices):
                        if choices[0]["finish_reason"] != "length":
                            raise RuntimeError("decode probe stopped before its forced token limit")
                        if finished or mine + len(ids) != tokens:
                            raise RuntimeError("decode probe has an invalid terminal token count")
                        finished = True
                    if not ids:
                        continue
                    if mine + len(ids) > tokens:
                        raise RuntimeError("decode probe exceeded its forced token limit")
                    now = time.monotonic()
                    if mine == 0:
                        state["resident"] += input_len
                        state["requests"] += 1
                        state["epoch"] += 1
                        state["joined"] = state.get("joined", 0) + 1
                        state.setdefault("first_at", now)
                        if state["joined"] == state["cohort"]:
                            state["last_join_at"] = now
                            state["join_delivered"] = len(ids)
                    elif len(ids) > 1 and state["requests"] == state["cohort"]:
                        state["bundles"] = state.get("bundles", 0) + 1
                    mine += len(ids)
                    state["resident"] += len(ids)
                    if "last_join_at" in state:
                        state["delivered"] = state.get("delivered", 0) + len(ids)
                    if (
                        len(ids) == 1
                        and last is not None
                        and last_epoch == state["epoch"]
                        and state["requests"] == state["cohort"]
                        and now > last
                    ):
                        samples.append(
                            (float(state["requests"]), float(state["resident"]), now - last)
                        )
                    last = now if len(ids) == 1 else None
                    last_epoch = state["epoch"]
        if not done or not finished or mine != tokens:
            raise RuntimeError(
                f"decode probe incomplete: tokens={mine}/{tokens}, done={done}, finished={finished}"
            )
        if not exact and reported != tokens:
            raise RuntimeError(
                f"decode probe counted {mine} one-token chunks, and the engine reported {reported}"
            )
    finally:
        if mine:
            state.setdefault("left_at", time.monotonic())
            state.setdefault("left_delivered", state.get("delivered", 0))
            state["resident"] -= input_len + mine
            state["requests"] -= 1
            state["epoch"] += 1


class PrefillLegs:
    """Random stream of one-token prefill requests sent to an engine while a decode cohort runs."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        url: str,
        model: str,
        prompt: str,
        dialect: EngineDialect,
        rate: float,
        *,
        seed: int,
        timeout_s: float | None = None,
    ) -> None:
        self.client = client
        self.url = url
        self.model = model
        self.prompt = prompt
        self.dialect = dialect
        self.rate = rate
        self.seed = seed
        self.timeout_s = timeout_s
        self.sent: list[float] = []
        self.done: list[float] = []
        self._legs: list[asyncio.Task[None]] = []
        self._run: asyncio.Task[None] | None = None

    async def __aenter__(self) -> PrefillLegs:
        self.sent, self.done, self._legs = [], [], []
        self._run = asyncio.create_task(self._send())
        return self

    async def __aexit__(self, kind: object, error: BaseException | None, trace: object) -> None:
        failed = next(
            (
                failure
                for task in self._legs
                if task.done() and not task.cancelled() and (failure := task.exception())
            ),
            None,
        )
        await cancel_tasks([*([self._run] if self._run is not None else []), *self._legs])
        if error is None and failed is not None:
            raise failed

    async def _send(self) -> None:
        rng = random.Random(self.seed)  # noqa: S311
        while True:
            await asyncio.sleep(rng.expovariate(self.rate))
            self.sent.append(time.monotonic())
            self._legs.append(asyncio.create_task(self._leg()))

    async def _leg(self) -> None:
        body = completion_body(
            self.model, self.prompt, 1, self.dialect, self.dialect.cold_probe_extras()
        )
        r = await self.client.post(
            f"{self.url}/v1/completions", json=body, timeout=self.timeout_s or 300.0
        )
        if r.status_code != 200:
            raise DecodeEngineError(
                f"prefill leg failed on {self.url} ({r.status_code}): {r.text[:200]}"
            )
        self.done.append(time.monotonic())


async def _decode_cohort(
    client: httpx.AsyncClient,
    url: str,
    model: str,
    prompt: str,
    input_len: int,
    cohort: int,
    tokens: int,
    dialect: EngineDialect,
) -> tuple[list[tuple[float, float, float]], dict[str, float]]:
    state: dict[str, float] = {"resident": 0, "requests": 0, "epoch": 0, "cohort": cohort}
    observed: list[tuple[float, float, float]] = []
    tasks = [
        asyncio.create_task(
            _one_decode_stream(
                client, url, model, prompt, input_len, state, observed, dialect, tokens
            )
        )
        for _ in range(cohort)
    ]
    try:
        await asyncio.gather(*tasks)
    finally:
        await cancel_tasks(tasks)
    return observed, state


async def _retried_cohort(
    client: httpx.AsyncClient,
    url: str,
    model: str,
    prompt: str,
    input_len: int,
    cohort: int,
    tokens: int,
    dialect: EngineDialect,
    beside: PrefillLegs | None = None,
) -> tuple[list[tuple[float, float, float]], dict[str, float]]:
    for attempt in range(ENGINE_ERROR_RETRIES + 1):
        try:
            async with beside or nullcontext():
                return await _decode_cohort(
                    client, url, model, prompt, input_len, cohort, tokens, dialect
                )
        except (DecodeEngineError, httpx.TransportError) as exc:
            if attempt == ENGINE_ERROR_RETRIES:
                raise
            detail = str(exc) or type(exc).__name__
            print(
                f"    decode  isl={input_len:<6} c={cohort:<3} rerun after engine error: {detail}"
            )
    raise AssertionError("unreachable")


def stream_kv_tokens(input_len: int, tokens: int, block_tokens: int | None, reserved: int) -> int:
    """KV tokens held by one decode stream, rounded up to whole blocks."""
    need = input_len + max(tokens, reserved)
    if block_tokens:
        need = math.ceil(need / block_tokens) * block_tokens
    return need


def usable_kv_tokens(
    kv_capacity_tokens: int, block_tokens: int | None, reserved_blocks: int = 0
) -> int:
    """KV capacity left after the blocks reserved by the engine."""
    return kv_capacity_tokens - reserved_blocks * (block_tokens or 0)


def decode_cells(
    input_len: int,
    concurrency: tuple[int, ...],
    tokens: int,
    kv_capacity_tokens: int | None,
    *,
    block_tokens: int | None = None,
    reserved: int = 0,
    reserved_blocks: int = 0,
) -> tuple[int, ...]:
    """Concurrency points at an input length that fit the KV cache, or none below two points."""
    if kv_capacity_tokens is None:
        return concurrency
    cells = _fitting_cells(
        input_len, concurrency, tokens, kv_capacity_tokens, block_tokens, reserved, reserved_blocks
    )
    return cells if len(cells) >= 2 else ()


def _fitting_cells(
    input_len: int,
    concurrency: tuple[int, ...],
    tokens: int,
    kv_capacity_tokens: int,
    block_tokens: int | None,
    reserved: int,
    reserved_blocks: int,
) -> tuple[int, ...]:
    need = stream_kv_tokens(input_len, tokens, block_tokens, reserved)
    usable = usable_kv_tokens(kv_capacity_tokens, block_tokens, reserved_blocks)
    cells = tuple(c for c in concurrency if c * need <= usable)
    if len(cells) < len(concurrency):
        largest = int(usable * LARGEST_FIT_KV_SHARE) // need
        if largest > max(cells, default=0):
            cells += (largest,)
    return cells


def _retry_kv_limit(
    kv_capacity_tokens: int,
    cohort: int,
    input_len: int,
    block_tokens: int | None,
    reserved_blocks: int,
) -> int:
    """Longest output at which every stream of a cohort fits the KV cache."""
    per_stream = usable_kv_tokens(kv_capacity_tokens, block_tokens, reserved_blocks) // cohort
    if block_tokens:
        per_stream -= per_stream % block_tokens
    return per_stream - input_len


def _too_few_lengths(
    url: str, kv_capacity_tokens: int | None, tokens: int, dropped: list[str] | None = None
) -> ValueError:
    if dropped:
        return ValueError(
            f"{url} measured two decode concurrency points at fewer than two decode input "
            f"lengths after dropping {'; '.join(dropped)}; choose shorter --decode-input-lens "
            "or lower --decode-concurrency"
        )
    return ValueError(
        f"{url} holds {kv_capacity_tokens} KV tokens, which fit two decode concurrency points "
        f"at fewer than two decode input lengths with {tokens} output tokens; choose shorter "
        "--decode-input-lens or lower --decode-concurrency"
    )


def _overlapping_tokens(state: dict[str, float], tokens: int, limit: int | None) -> int | None:
    """Output length at which a cohort overlaps, or None without full timing or above the limit."""
    first, joined, left = state.get("first_at"), state.get("last_join_at"), state.get("left_at")
    if first is None or joined is None or left is None or left <= first:
        return None
    if joined < left:
        sized = 2 * tokens
    else:
        sized = tokens + math.ceil(tokens * (joined - first) / (left - first))
    if limit is not None and sized > limit:
        return None
    return sized


LEVEL_MIN_CELLS = 3


def pass_levels(gaps: dict[tuple[int, int], list[float]]) -> list[float]:
    """Relative speed of each sweep pass, as the median ratio of its gaps to the cell medians."""
    counts = {len(values) for values in gaps.values()}
    if len(counts) > 1:
        raise ValueError("every decode cell must hold one gap from each pass")
    passes = counts.pop() if counts else 0
    if passes < 2 or len(gaps) < LEVEL_MIN_CELLS:
        return [1.0] * passes
    medians = {cell: statistics.median(values) for cell, values in gaps.items()}
    return [
        statistics.median(values[index] / medians[cell] for cell, values in gaps.items())
        for index in range(passes)
    ]


def _median_evidence(
    intervals: list[dict[str, object]],
    replicates: list[tuple[float, float, float]],
    levels: list[float],
) -> list[dict[str, object]]:
    """Evidence rows of a cell, with raw intervals kept for the median pass only."""
    kept = sorted(range(len(replicates)), key=lambda i: replicates[i][2] / levels[i])[
        (len(replicates) - 1) // 2
    ]
    return [
        {
            **(row if index == kept else {k: v for k, v in row.items() if k != "intervals"}),
            "mean_interval_s": replicate[2],
            "pass_level": level,
        }
        for index, (row, replicate, level) in enumerate(
            zip(intervals, replicates, levels, strict=True)
        )
    ]


async def probe_decode(
    client: httpx.AsyncClient,
    url: str,
    model: str,
    dialect: EngineDialect,
    concurrency: tuple[int, ...] = DECODE_CONCURRENCY,
    tokens: int = DECODE_TOKENS,
    chars_per_token: float = 3.8,
    input_lens: tuple[int, ...] = DECODE_INPUT_LENS,
    *,
    evidence: list[dict[str, object]] | None = None,
    max_model_len: int | None = None,
    repeats: int = 1,
    observation_timeout_s: float | None = None,
    kv_capacity_tokens: int | None = None,
    block_tokens: int | None = None,
    skipped: list[dict[str, object]] | None = None,
    max_num_seqs: int | None = None,
) -> list[tuple[float, float, float]]:
    """Token-interval samples measured on an engine at each decode input length and concurrency."""
    reserved = dialect.decode_reserved_tokens
    reserved_blocks = dialect.kv_reserved_blocks
    repeated = [f"isl={n}" for n in input_lens if input_lens.count(n) > 1] + [
        f"c={c}" for c in concurrency if concurrency.count(c) > 1
    ]
    if repeated:
        print("    decode  measuring repeated " + ", ".join(dict.fromkeys(repeated)) + " once")
    input_lens = tuple(dict.fromkeys(input_lens))
    concurrency = tuple(dict.fromkeys(concurrency))

    def cells_at(input_len: int) -> tuple[int, ...]:
        return decode_cells(
            input_len,
            concurrency,
            tokens,
            kv_capacity_tokens,
            block_tokens=block_tokens,
            reserved=reserved,
            reserved_blocks=reserved_blocks,
        )

    if kv_capacity_tokens is not None and sum(bool(cells_at(n)) for n in input_lens) < 2:
        raise _too_few_lengths(url, kv_capacity_tokens, tokens)
    plans: list[tuple[int, str, tuple[int, ...], list[dict[str, object]]]] = []
    for target in input_lens:
        prompt, input_len = await make_prompt(
            client,
            url,
            model,
            target,
            dialect,
            chars_per_token,
            timeout_s=observation_timeout_s or 30.0,
        )
        if max_model_len is not None and input_len + tokens > max_model_len:
            raise ValueError(
                f"decode input {input_len} plus {tokens} output tokens exceeds {url} "
                f"max_model_len {max_model_len}; choose shorter --decode-input-lens"
            )
        if any(planned == input_len for planned, *_ in plans):
            print(f"    decode  isl={input_len:<6} input {target} tokenizes to a measured length")
            continue
        cells = cells_at(input_len)
        alone: tuple[int, ...] = ()
        if not cells and kv_capacity_tokens is not None:
            alone = _fitting_cells(
                input_len,
                concurrency,
                tokens,
                kv_capacity_tokens,
                block_tokens,
                reserved,
                reserved_blocks,
            )
        alone_reason = f"fewer than two cohorts fit at isl={input_len}"
        unmeasured: list[dict[str, object]] = [
            {
                "input_tokens": input_len,
                "concurrency": c,
                "kv_tokens": c * stream_kv_tokens(input_len, tokens, block_tokens, reserved),
                "kv_capacity_tokens": kv_capacity_tokens,
                **({"reason": alone_reason} if c in alone else {}),
            }
            for c in dict.fromkeys((*concurrency, *alone))
            if c not in cells
        ]
        missing = [c for c in concurrency if c not in cells and c not in alone]
        if missing:
            largest = [c for c in cells if c not in concurrency]
            print(
                f"    decode  isl={input_len:<6} skipped c="
                + ",".join(str(c) for c in missing)
                + f": cohorts exceed {kv_capacity_tokens} KV tokens"
                + (f"; measuring c={largest[0]}" if largest else "")
            )
        if alone:
            print(
                f"    decode  isl={input_len:<6} skipped c="
                + ",".join(str(c) for c in alone)
                + f": {alone_reason}"
            )
        plans.append((input_len, prompt, cells, unmeasured))
    measured: dict[tuple[int, int], list[tuple[dict[str, object], tuple[float, float, float]]]]
    measured = {}
    dropped: dict[tuple[int, int], str] = {}
    warmed: set[int] = set()
    for repeat in range(repeats):
        for input_len, prompt, cells, _ in plans:
            for c in cells:
                if c not in warmed:
                    await _retried_cohort(client, url, model, prompt, input_len, c, tokens, dialect)
                    warmed.add(c)
            for c in cells:
                if (input_len, c) in dropped:
                    continue
                used = tokens
                observed, state = await _retried_cohort(
                    client, url, model, prompt, input_len, c, used, dialect
                )
                context = max_model_len - input_len if max_model_len is not None else None
                limit = context
                if kv_capacity_tokens is not None:
                    fits = _retry_kv_limit(
                        kv_capacity_tokens, c, input_len, block_tokens, reserved_blocks
                    )
                    limit = fits if limit is None else min(limit, fits)
                exceeds_kv = False
                past_context: int | None = None
                for _ in range(DECODE_RETRIES):
                    if len(observed) >= 2 * c:
                        break
                    retry = _overlapping_tokens(state, used, limit)
                    if retry is None:
                        exceeds_kv = _overlapping_tokens(state, used, context) is not None
                        if not exceeds_kv and max_num_seqs is not None and c <= max_num_seqs:
                            past_context = _overlapping_tokens(state, used, None)
                        break
                    used = retry
                    observed, state = await _retried_cohort(
                        client, url, model, prompt, input_len, c, used, dialect
                    )
                if len(observed) < 2 * c:
                    problem = (
                        f"decode probe has insufficient complete-cohort intervals: "
                        f"got {len(observed)}, need {2 * c}, isl={input_len}, c={c}, "
                        f"tokens={used}"
                    )
                    if past_context is not None:
                        problem += (
                            f"; the cohort overlaps only after about {past_context} output "
                            f"tokens, more than the {context} that fit the context"
                        )
                    elif not observed and c > 1:
                        problem += (
                            f"; no interval had all {c} streams decoding, as on an engine that "
                            f"runs fewer than {c} sequences at once: pass --limits with the "
                            "max_num_seqs of each engine"
                        )
                    if c in concurrency and not exceeds_kv and past_context is None:
                        raise RuntimeError(problem)
                    dropped[(input_len, c)] = problem
                    measured.pop((input_len, c), None)
                    continue
                measured.setdefault((input_len, c), []).append(
                    (
                        {
                            "input_tokens": input_len,
                            "concurrency": c,
                            "repeat": repeat,
                            "tokens": used,
                            "intervals": observed,
                        },
                        (
                            statistics.median(s[0] for s in observed),
                            statistics.median(s[1] for s in observed),
                            statistics.mean(s[2] for s in observed),
                        ),
                    )
                )
    levels = pass_levels({cell: [rep[2] for _, rep in rows] for cell, rows in measured.items()})
    scale = statistics.median(levels) if levels else 1.0
    if repeats > 1:
        print("    decode  pass levels " + ", ".join(f"{level:.3f}" for level in levels))
    samples: list[tuple[float, float, float]] = []
    measured_lengths: set[int] = set()
    dropped_lengths: list[str] = []
    for input_len, _, cells, skips in plans:
        if skipped is not None:
            skipped.extend(skips)
        length_samples: list[tuple[float, float, float]] = []
        length_cohorts: list[int] = []
        length_evidence: list[dict[str, object]] = []
        length_dropped: list[tuple[int, str]] = []
        for c in cells:
            if (failure := dropped.get((input_len, c))) is not None:
                if skipped is not None:
                    skipped.append(
                        {
                            "input_tokens": input_len,
                            "concurrency": c,
                            "kv_tokens": c
                            * stream_kv_tokens(input_len, tokens, block_tokens, reserved),
                            "kv_capacity_tokens": kv_capacity_tokens,
                            "reason": failure,
                        }
                    )
                print(f"    decode  isl={input_len:<6} dropped c={c}: {failure}")
                length_dropped.append((c, failure))
                continue
            rows = measured[(input_len, c)]
            replicates = [rep for _, rep in rows]
            length_evidence.extend(_median_evidence([row for row, _ in rows], replicates, levels))
            requests, batch = (statistics.median(rep[i] for rep in replicates) for i in range(2))
            gap = scale * statistics.median(
                rep[2] / level for rep, level in zip(replicates, levels, strict=True)
            )
            length_samples.append((requests, batch, gap))
            length_cohorts.append(c)
            print(
                f"    decode  isl={input_len:<6} c={c:<3} "
                f"batch~{batch:>7.0f} tok, seq~{requests:>4.0f} "
                f"-> {gap * 1000:6.2f} ms/token"
            )
        if length_dropped and len(length_samples) < 2:
            reason = f"fewer than two cohorts remain at isl={input_len} after dropping " + (
                ", ".join(f"c={c}" for c, _ in length_dropped)
            )
            if skipped is not None:
                skipped.extend(
                    {
                        "input_tokens": input_len,
                        "concurrency": c,
                        "kv_tokens": c
                        * stream_kv_tokens(input_len, tokens, block_tokens, reserved),
                        "kv_capacity_tokens": kv_capacity_tokens,
                        "reason": reason,
                    }
                    for c in length_cohorts
                )
            print(
                f"    decode  isl={input_len:<6} dropped c="
                + ",".join(str(c) for c in length_cohorts)
                + f": {reason}"
            )
            dropped_lengths.extend(
                f"c={c} at isl={input_len} ({problem})" for c, problem in length_dropped
            )
            continue
        if evidence is not None:
            evidence.extend(length_evidence)
        samples.extend(length_samples)
        if length_samples:
            measured_lengths.add(input_len)
    if (kv_capacity_tokens is not None or dropped_lengths) and len(measured_lengths) < 2:
        raise _too_few_lengths(url, kv_capacity_tokens, tokens, dropped_lengths)
    return samples


def share_cohort(profile: Profile, max_model_len: int | None = None) -> tuple[int, int, int]:
    """Cohort size, input length and output length of the streams in the prefill share probe."""
    requests, low, high = (
        profile.decode_max_requests,
        profile.decode_min_kv_tokens,
        profile.decode_max_kv_tokens,
    )
    if requests is None or low is None or high is None:
        raise ValueError(f"{profile.iid}: the prefill share step needs measured decode bounds")
    cohort = max(1, requests // 2)
    stream = (low + high) // 2 // cohort
    if max_model_len is not None:
        stream = min(stream, max_model_len)
    if stream < 6:
        raise ValueError(
            f"{profile.iid}: {cohort} streams in {(low + high) // 2} KV tokens leave "
            f"{stream} tokens per stream; the prefill share step needs at least 6"
        )
    input_len = stream // 2
    return cohort, input_len, stream - input_len


async def probe_prefill_share(
    client: httpx.AsyncClient,
    url: str,
    model: str,
    dialect: EngineDialect,
    profile: Profile,
    prefill_len: int,
    *,
    shares: tuple[float, ...] = PREFILL_SHARES,
    chars_per_token: float = 3.8,
    max_model_len: int | None = None,
    observation_timeout_s: float | None = None,
    evidence: list[dict[str, object]] | None = None,
) -> list[tuple[float, float, float]]:
    """Stall, window and token interval of a decode cohort at each offered prefill share."""
    cohort, target, tokens = share_cohort(profile, max_model_len)
    timeout = observation_timeout_s or 30.0
    prompt, input_len = await make_prompt(
        client, url, model, target, dialect, chars_per_token, timeout_s=timeout
    )
    leg_prompt, leg_len = await make_prompt(
        client, url, model, prefill_len, dialect, chars_per_token, timeout_s=timeout
    )
    if max_model_len is not None and (
        input_len + tokens > max_model_len or leg_len + 1 > max_model_len
    ):
        raise ValueError(
            f"prefill share streams of {input_len}+{tokens} tokens or legs of {leg_len}+1 "
            f"tokens exceed {url} max_model_len {max_model_len}"
        )
    leg_s = profile.prefill_time(leg_len)
    if leg_s <= 0:
        raise ValueError(f"{profile.iid}: the prefill fit prices a {leg_len}-token leg at 0 s")
    await _retried_cohort(client, url, model, prompt, input_len, cohort, tokens, dialect)
    runs: list[tuple[float, float, float]] = []
    for index, offered in enumerate(shares):
        legs = (
            PrefillLegs(
                client,
                url,
                model,
                leg_prompt,
                dialect,
                offered / leg_s,
                seed=index,
                timeout_s=observation_timeout_s,
            )
            if offered > 0
            else None
        )
        observed, state = await _retried_cohort(
            client, url, model, prompt, input_len, cohort, tokens, dialect, legs
        )
        start, end = state.get("last_join_at"), state.get("left_at")
        delivered = state.get("left_delivered", 0) - state.get("join_delivered", 0)
        if start is None or end is None or end <= start or delivered < 2 * cohort:
            raise RuntimeError(
                f"prefill share probe delivered {delivered} tokens with the whole cohort "
                f"resident, need {2 * cohort}: share={offered}, c={cohort}, tokens={tokens}"
            )
        completed = sum(start <= at < end for at in legs.done) if legs is not None else 0
        stall = completed * leg_s
        interval = (end - start) * cohort / delivered
        if evidence is not None:
            evidence.append(
                {
                    "offered_share": offered,
                    "legs_sent": len(legs.sent) if legs is not None else 0,
                    "legs": completed,
                    "leg_tokens": leg_len,
                    "leg_prefill_s": leg_s,
                    "stall_s": stall,
                    "window_s": end - start,
                    "window_tokens": delivered,
                    "bundles": state.get("bundles", 0),
                    "input_tokens": input_len,
                    "concurrency": cohort,
                    "tokens": tokens,
                    "interval_s": interval,
                    "intervals": observed,
                }
            )
        print(
            f"    share   u={offered:<4.2f} c={cohort:<3} {completed} legs in "
            f"{end - start:.1f} s -> {interval * 1000:6.2f} ms/token"
        )
        runs.append((stall, end - start, interval))
    return runs
