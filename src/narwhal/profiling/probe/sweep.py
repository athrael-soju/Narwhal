"""Sweep points of a profiling run and their limits on an engine."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from pathlib import Path

# Below about 1000 tokens a prefill can take half the time of the lengths above it, a step
# that the quadratic fit cannot follow, so the sweep starts at 1024.
PREFILL_LENS = (1024, 1300, 2300, 4096, 4300, 8192, 8300, 12300)
DECODE_CONCURRENCY = (1, 4, 16, 48)
DECODE_INPUT_LENS = (512, 4096, 8192)
DECODE_TOKENS = 64
PREFILL_REPEATS = 3
# Concurrent prompts of a burst that measures the cost of a queued prompt.
PREFILL_QUEUE_PROMPTS = 16
# The bursts use the shortest prefill length and the longest one up to this multiple of it.
PREFILL_QUEUE_SPAN = 4
DECODE_REPEATS = 3
CACHED_PREFIX_LENS = (2048, 4096, 8192)
CACHED_SUFFIX_LENS = (700, 1300, 2600)
CACHED_REPEATS = 3
PREFILL_SHARES = (0.0, 0.25, 0.5)


@dataclass(frozen=True)
class Sweep:
    """Input lengths, concurrency points and repeat counts of a profiling sweep."""

    prefill_lens: tuple[int, ...] = PREFILL_LENS
    decode_concurrency: tuple[int, ...] = DECODE_CONCURRENCY
    decode_tokens: int = DECODE_TOKENS
    prefill_repeats: int = PREFILL_REPEATS
    decode_input_lens: tuple[int, ...] = DECODE_INPUT_LENS
    decode_repeats: int = DECODE_REPEATS
    cached_prefix_lens: tuple[int, ...] = CACHED_PREFIX_LENS
    cached_suffix_lens: tuple[int, ...] = CACHED_SUFFIX_LENS
    cached_repeats: int = CACHED_REPEATS
    warmup_requests: int = 0


def sweep_record(sweep: Sweep) -> dict[str, object]:
    """Sweep as recorded in the sample sidecar."""
    record: dict[str, object] = asdict(sweep)
    if not sweep.warmup_requests:
        del record["warmup_requests"]
    return record


def warm_cases(sweep: Sweep, max_model_len: int | None = None) -> list[tuple[int, int]]:
    """Prefix and suffix length pairs of the warm sweep that fit the context limit."""
    return [
        (p, q)
        for p in sweep.cached_prefix_lens
        for q in sweep.cached_suffix_lens
        if max_model_len is None or p + q + 1 < max_model_len
    ]


def decode_concurrency(sweep: Sweep, max_num_seqs: int | None = None) -> tuple[int, ...]:
    """Decode concurrency points up to the sequence limit of the engine."""
    concurrency = sweep.decode_concurrency
    if max_num_seqs is not None:
        concurrency = tuple(n for n in concurrency if n <= max_num_seqs)
        if max_num_seqs not in concurrency:
            concurrency += (max_num_seqs,)
    return concurrency


def bounded_sweep(sweep: Sweep, max_model_len: int, max_num_seqs: int | None = None) -> Sweep:
    """Sweep reduced to the points that fit the context and sequence limits of an engine."""
    prefill = tuple(n for n in sweep.prefill_lens if n + 1 < max_model_len)
    decode = tuple(n for n in sweep.decode_input_lens if n + sweep.decode_tokens < max_model_len)
    if len(set(prefill)) < 3 or len(set(decode)) < 2:
        raise ValueError(
            f"max_model_len {max_model_len} leaves too few sweep points; choose shorter "
            "--prefill-lens and --decode-input-lens"
        )
    concurrency = decode_concurrency(sweep, max_num_seqs)
    if max_num_seqs is not None and len(set(concurrency)) < 2:
        raise ValueError(
            f"max_num_seqs {max_num_seqs} leaves fewer than two decode concurrency "
            "points; adjust the engine launch policy before profiling"
        )
    shortest_suffix = min(sweep.cached_suffix_lens, default=0)
    shortest_prefix = min(sweep.cached_prefix_lens, default=0)
    prefixes = tuple(p for p in sweep.cached_prefix_lens if p + shortest_suffix + 1 < max_model_len)
    suffixes = tuple(s for s in sweep.cached_suffix_lens if shortest_prefix + s + 1 < max_model_len)
    return replace(
        sweep,
        prefill_lens=prefill,
        decode_input_lens=decode,
        decode_concurrency=concurrency,
        cached_prefix_lens=prefixes,
        cached_suffix_lens=suffixes,
    )


def load_sequence_limits(path: Path, engine_ids: set[str]) -> dict[str, int]:
    """Sequence limit of each fleet engine, read from a profiling limits file."""
    document = json.loads(path.read_text())
    if (
        not isinstance(document, dict)
        or document.get("schema") != "narwhal.profiling-limits"
        or document.get("schema_version") != 1
        or not isinstance(document.get("engines"), dict)
    ):
        raise ValueError(f"invalid profiling limits: {path}")
    limits = document["engines"]
    problems = [
        f"{label} {', '.join(sorted(names))}"
        for label, names in (
            ("missing", engine_ids - set(limits)),
            ("not in the fleet", set(limits) - engine_ids),
            (
                "without a positive limit",
                {k for k, v in limits.items() if type(v) is not int or v < 1},
            ),
        )
        if names
    ]
    if problems:
        raise ValueError(
            f"profiling limits {path} must name exactly the fleet's engines, each with a "
            f"positive limit: {'; '.join(problems)}"
        )
    return limits


def queue_lengths(
    sweep: Sweep, kv_tokens: int | None, block_tokens: int | None = None
) -> tuple[int, ...]:
    """Prompt lengths of the prefill queue bursts whose prompts all fit the engine's KV cache.

    The bursts use the shortest prefill length, and the longest one up to `PREFILL_QUEUE_SPAN`
    times it when the engine reports a KV capacity that holds a whole burst of it. A burst that
    overflows the cache makes the engine preempt prompts, which inflates the per-token term.
    """

    def fits(length: int) -> bool:
        if kv_tokens is None:
            return False
        block = block_tokens or 1
        return PREFILL_QUEUE_PROMPTS * -(-(length + 1) // block) * block <= kv_tokens

    shortest = min(sweep.prefill_lens)
    if kv_tokens is not None and not fits(shortest):
        return ()
    longer = [n for n in sweep.prefill_lens if shortest < n <= PREFILL_QUEUE_SPAN * shortest]
    kept = [n for n in longer if fits(n)]
    return (shortest, max(kept)) if kept else (shortest,)
