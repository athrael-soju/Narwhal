"""Synthetic workload generation and request submission for the capacity trial."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import os
import platform
import random
import resource
import sys
import time
import uuid
from collections import Counter
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from narwhal import backends
from narwhal import provenance as build
from narwhal.engines.stream import event_choices, event_object
from narwhal.engines.stream import token_ids as event_token_ids
from narwhal.files import digest as file_digest

DESCRIPTION = (
    "Generate a synthetic workload for the model that a router serves, or send an existing "
    "workload at a fixed request rate and report its attainment. prepare writes "
    "workload.json and seed-response.json to --out. run sends the requests of the workload through "
    "the router at --rate and writes one record for each request and a summary to --out. run exits "
    "with status 2 when the attainment is below --attainment or the client missed its schedule."
)

SEED_PROMPT = (
    "List varied ordinary words about geography, science, cooking, music, sports, "
    "transport, history, and nature. Separate the words with spaces."
)


def private_json(path: Path, value: object) -> None:
    """Create a JSON file with mode 0600."""
    with open(path, "x", opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write("\n")


def provenance() -> dict:
    """Host, build and command that identify a trial run."""
    meta = build.stamp()["meta"]
    return {
        "host": platform.node(),
        "narwhal_version": meta["version"],
        "revision": meta["git"],
        "source_sha256": meta["source"],
        "helper_sha256": file_digest(Path(__file__)),
        "python": platform.python_version(),
        "httpx": httpx.__version__,
        "command": sys.argv,
        "started_at": time.time(),
    }


SHARED_PREFIX = "shared-prefix-token-ids"
MIN_SHARED_POOL = 16
# Ordinary subword IDs in the vocabularies of the supported models: below their special tokens
# and above the byte and control tokens that some tokenizers place first.
FIXED_POOL = tuple(range(1000, 2000))


def exact_token_ids(backend: str) -> bool:
    """Whether a backend's streams carry token IDs.

    False means one token in each chunk. A backend that provides neither raises ValueError.
    """
    dialect = backends.load(backend).dialect
    if not dialect.token_ids and not dialect.one_token_chunks:
        raise ValueError(
            f"the {backend} backend streams neither token IDs nor one token in each chunk, so "
            "the trial cannot count output tokens"
        )
    return dialect.token_ids


def load_workload(path: Path) -> dict:
    """Validated workload read from a file."""
    return validate_workload(json.loads(path.read_text()))


def validate_workload(value: dict) -> dict:
    """Check a workload document and return it."""
    if value.get("schema") != 1 or value.get("kind") not in (
        "synthetic-token-length",
        SHARED_PREFIX,
    ):
        raise ValueError(
            "Workload requires schema 1 and a synthetic-token-length or shared-prefix kind"
        )
    if value["kind"] == SHARED_PREFIX:
        prefix, families = value.get("prefix_tokens"), value.get("families")
        if type(prefix) is not int or type(value.get("input_tokens")) is not int:
            raise ValueError("A shared-prefix workload requires integer prefix and input tokens")
        if not 1 <= prefix < value["input_tokens"]:
            raise ValueError("A shared-prefix workload needs a prefix shorter than its input")
        if type(families) is not int or families < 0:
            raise ValueError("A shared-prefix workload requires families >= 0")
    for key, minimum in (("input_tokens", 1), ("output_tokens", 1), ("seed", 0)):
        if type(value.get(key)) is not int or value[key] < minimum:
            raise ValueError(f"Workload requires integer {key} >= {minimum}")
    pool = value.get("token_pool")
    if not isinstance(pool, list) or not pool or any(type(t) is not int or t < 0 for t in pool):
        raise ValueError("Workload requires a nonempty valid token pool")
    if value["kind"] == SHARED_PREFIX and len(set(pool)) < MIN_SHARED_POOL:
        raise ValueError(
            f"A shared-prefix workload requires at least {MIN_SHARED_POOL} distinct pool token IDs"
        )
    if not isinstance(value.get("model"), str) or not value["model"]:
        raise ValueError("Workload requires a model")
    return value


def _tokens(seed: int | str, pool: list[int], count: int) -> list[int]:
    rng = random.Random(seed)
    return [rng.choice(pool) for _ in range(count)]


def prompt_for(workload: dict, sequence: int, run_seed: int = 0) -> list[int]:
    """Prompt token IDs of one request of a workload."""
    pool, seed, length = workload["token_pool"], workload["seed"], workload["input_tokens"]
    if workload["kind"] != SHARED_PREFIX:
        return _tokens(seed + sequence, pool, length)
    prefix_len = workload["prefix_tokens"]
    if workload["families"]:
        family = random.Random(f"{seed}:{run_seed}:family:{sequence}").randrange(
            workload["families"]
        )
        prefix = _tokens(f"{seed}:prefix:{family}", pool, prefix_len)
    else:
        prefix = _tokens(f"{seed}:{run_seed}:prefix:{sequence}", pool, prefix_len)
    return prefix + _tokens(f"{seed}:{run_seed}:suffix:{sequence}", pool, length - prefix_len)


def body_for(workload: dict, sequence: int, run_seed: int = 0, *, token_ids: bool = True) -> dict:
    """Completion request body of one request of a workload."""
    body = {
        "model": workload["model"],
        "prompt": prompt_for(workload, sequence, run_seed),
        "max_tokens": workload["output_tokens"],
        "min_tokens": workload["output_tokens"],
        "ignore_eos": True,
        "add_special_tokens": False,
        "temperature": 0.0,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if token_ids:
        body.update(return_token_ids=True, stream_interval=1)
    return body


def warmup_body(
    workload: dict, sequence: int, run_seed: int = 0, *, token_ids: bool = True
) -> dict:
    """Completion request body of the warmup request, with a prefix outside every family."""
    if workload["kind"] == SHARED_PREFIX:
        workload = {**workload, "families": 0}
    return body_for(workload, sequence, run_seed, token_ids=token_ids)


async def request_one(
    client: httpx.AsyncClient,
    base: str,
    body: dict,
    rid: str,
    scheduled: float,
    timeout: float,
    clock: Callable[[], float] = time.monotonic,
    *,
    token_ids: bool = True,
) -> dict[str, Any]:
    """Send one streamed completion and record its outcome, TTFT and TPOT.

    Without token IDs, each event with a choice counts as one output token.
    """
    started = clock()
    row: dict[str, Any] = {
        "client_rid": rid,
        "scheduled_mono": scheduled,
        "started_at": time.time(),
        "scheduled_at": time.time() - (started - scheduled),
        "schedule_lag_s": max(0.0, started - scheduled),
        "sent": True,
        "status": None,
        "outcome": "invalid_stream",
        "output_tokens": 0,
        "token_events": 0,
        "input_tokens": None,
        "ttft_s": None,
        "tpot_s": None,
    }
    first = last = None
    finished = done = False
    usage = None
    try:
        async with asyncio.timeout(timeout):
            async with client.stream(
                "POST", base + "/v1/completions", json=body, headers={"x-request-id": rid}
            ) as response:
                row["status"] = response.status_code
                if response.status_code != 200:
                    row["outcome"] = "http_error"
                    row["error_body"] = (await response.aread()).decode(errors="replace")[:4096]
                    return row
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    if line[5:].strip() == "[DONE]":
                        done = True
                        break
                    obj = event_object(line)
                    if obj is None:
                        continue
                    if obj.get("error"):
                        row["error_body"] = str(obj["error"])[:4096]
                        raise ValueError("stream_error")
                    choices = event_choices(obj)
                    if len(choices) > 1 or any(c.get("index", 0) != 0 for c in choices):
                        raise ValueError("multiple_choices")
                    ids = event_token_ids(choices) if token_ids else [0] * len(choices)
                    if ids is None:
                        row["invalid_token_event"] = {
                            "choice_keys": [sorted(choice) for choice in choices],
                        }
                        raise ValueError("requires_identified_tokens_per_event")
                    if ids:
                        if finished:
                            raise ValueError("tokens_after_finish")
                        last = clock()
                        if first is None:
                            first = last
                        row["output_tokens"] += len(ids)
                        row["token_events"] += 1
                        if len(ids) > 1:
                            row["batched_token_events"] = row.get("batched_token_events", 0) + 1
                        if row["output_tokens"] > body["max_tokens"]:
                            raise ValueError("output_exceeds_requested_length")
                    for choice in choices:
                        if choice.get("finish_reason") is not None:
                            if finished or choice["finish_reason"] != "length":
                                raise ValueError("invalid_finish_reason")
                            finished = True
                    if obj.get("usage") is not None:
                        usage = obj["usage"]
                if isinstance(usage, dict):
                    row["input_tokens"] = usage.get("prompt_tokens")
                if not (
                    done
                    and finished
                    and row["output_tokens"] == body["max_tokens"]
                    and isinstance(usage, dict)
                    and type(usage.get("prompt_tokens")) is int
                    and usage["prompt_tokens"] == len(body["prompt"])
                    and type(usage.get("completion_tokens")) is int
                    and usage["completion_tokens"] == row["output_tokens"]
                ):
                    raise ValueError("incomplete_stream_or_token_usage_mismatch")
                row["outcome"] = "completed"
    except (httpx.HTTPError, TimeoutError, ValueError) as error:
        row["error"] = str(error)[:4096]
        if isinstance(error, TimeoutError):
            row["outcome"] = "timeout"
        elif isinstance(error, httpx.HTTPError):
            row["outcome"] = "transport_error"
    finally:
        row["elapsed_s"] = clock() - started
        if first is not None:
            row["ttft_s"] = first - started
        if last is not None and first is not None and row["output_tokens"] >= 2:
            row["tpot_s"] = (last - first) / (row["output_tokens"] - 1)
    return row


def idle(state: dict) -> bool:
    """Whether the router state shows no admitted, retained or resident work."""
    admission = state["admission"]
    return (
        all(
            admission[key] == 0
            for key in ("inflight", "queued", "waiting_prefill", "waiting_decode")
        )
        and state["serving"]["http_retained"] == 0
        and all(r["prefill"] == 0 and r["decode"] == 0 for r in state["resident"].values())
    )


async def poll_drain(
    client: httpx.AsyncClient,
    base: str,
    timeout: float,
    poll_s: float = 1,
    *,
    headers: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Poll the router state until it is idle, the deadline passes or a read fails."""
    deadline = time.monotonic() + timeout
    result: dict[str, Any] = {"condition": "timeout", "polls": 0}
    while True:
        try:
            response = await client.get(
                base + "/narwhal/state",
                headers=headers,
                timeout=min(10.0, max(0.1, deadline - time.monotonic())),
            )
            response.raise_for_status()
            state = response.json()
            result["polls"] += 1
            result["last_state"] = state
            if idle(state):
                result["condition"] = "idle"
                break
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
            result["condition"] = "state_error"
            result["error"] = str(error)
            break
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(min(poll_s, max(0.0, deadline - time.monotonic())))
    return result


async def drain(
    client: httpx.AsyncClient,
    base: str,
    timeout: float,
    headers: Mapping[str, str] | None = None,
) -> dict:
    """Wait for the router to drain and return its idle state."""
    result = await poll_drain(client, base, timeout, headers=headers)
    if result["condition"] == "idle":
        return result["last_state"]
    if result["condition"] == "state_error":
        raise ValueError(f"Router drain state error: {result['error']}")
    raise ValueError("Router drain deadline: inspect admission and resident work")


def summary(rows: list[dict], args: argparse.Namespace, elapsed: float) -> dict[str, Any]:
    """Attainment, throughput and latency percentiles of a trial."""
    valid = len(rows) == args.requests and all(
        r["sent"] and r["schedule_lag_s"] <= args.max_lag for r in rows
    )
    completed = [r for r in rows if r["outcome"] == "completed"]
    passed = [
        r
        for r in completed
        if r["ttft_s"] <= args.ttft
        and (r["output_tokens"] == 1 or (r["tpot_s"] is not None and r["tpot_s"] <= args.tpot))
    ]

    def distribution(key: str) -> dict[str, float | None]:
        values = sorted(r[key] for r in completed if r[key] is not None)
        return {
            f"p{p}": values[max(0, math.ceil(len(values) * p / 100) - 1)] if values else None
            for p in (50, 95, 99)
        }

    return {
        "offered": args.requests,
        "sent": sum(r["sent"] for r in rows),
        "terminal": len(rows),
        "outcomes": dict(Counter(r["outcome"] for r in rows)),
        "completed": len(completed),
        "within_candidate_limits": len(passed),
        "attainment": len(passed) / args.requests,
        "required_attainment": args.attainment,
        "client_schedule_valid": valid,
        "candidate_pass": valid and len(passed) / args.requests >= args.attainment,
        "offered_rate_rps": args.rate,
        "offer_window_s": args.requests / args.rate,
        "measurement_window_including_drain_s": elapsed,
        "completed_rps_including_drain": len(completed) / elapsed,
        "completed_output_tokens_per_s_including_drain": sum(r["output_tokens"] for r in completed)
        / elapsed,
        "qualified_rps_including_drain": len(passed) / elapsed,
        "ttft_s": distribution("ttft_s"),
        "tpot_s": distribution("tpot_s"),
        "max_schedule_lag_s": max(r["schedule_lag_s"] for r in rows),
    }


async def prepare(client: httpx.AsyncClient, base: str, args: argparse.Namespace) -> None:
    """Request a seed completion, select the backend's token pool and write the workload files."""
    response = await client.get(base + "/v1/models")
    response.raise_for_status()
    models = response.json()["data"]
    if len(models) != 1:
        raise ValueError("Workload preparation requires the router's single served model")
    model = models[0]["id"]
    exact = exact_token_ids(getattr(args, "backend", backends.DEFAULT_BACKEND))
    response = await client.post(
        base + "/v1/completions",
        json={
            "model": model,
            "prompt": SEED_PROMPT,
            "max_tokens": 32,
            "min_tokens": 32,
            "ignore_eos": True,
            "temperature": 0.0,
            "stream": False,
            **({"return_token_ids": True} if exact else {}),
        },
    )
    response.raise_for_status()
    seed = response.json()
    choices = event_choices(seed)
    if not exact:
        usage = seed.get("usage")
        if seed.get("error") or not isinstance(usage, dict) or usage.get("completion_tokens") != 32:
            raise ValueError("Seed completion must report 32 output tokens in its usage")
        pool: list[int] = list(FIXED_POOL)
    else:
        pool = _seed_pool(seed, choices)
    workload = validate_workload(
        {
            "schema": 1,
            "model": model,
            "input_tokens": args.input_tokens,
            "output_tokens": args.output_tokens,
            "seed": args.seed,
            "token_pool": pool,
            "token_pool_source": "seed" if exact else "fixed",
            "seed_prompt": SEED_PROMPT,
            **_shape(args),
        }
    )
    private_json(args.out / "seed-response.json", seed)
    private_json(args.out / "workload.json", workload)


def _seed_pool(seed: dict, choices: list[dict]) -> list[int]:
    generated_ids = event_token_ids(choices)
    if generated_ids is None or len(generated_ids) != 32 or seed.get("error"):
        raise ValueError("Seed completion must return 32 identified output tokens")
    prompt_ids = choices[0].get("prompt_token_ids") if len(choices) == 1 else None
    if (
        isinstance(prompt_ids, list)
        and prompt_ids
        and all(type(value) is int and value >= 0 for value in prompt_ids)
        and len(set(prompt_ids)) > 1
    ):
        pool = prompt_ids
    else:
        pool = list(generated_ids)
    if len(set(pool)) < 2:
        raise ValueError("Seed response has no diverse token IDs for the workload")
    return list(pool)


def _shape(args: argparse.Namespace) -> dict[str, Any]:
    if args.prefix_tokens is not None:
        return {
            "kind": SHARED_PREFIX,
            "prefix_tokens": args.prefix_tokens,
            "families": args.families,
            "recipe": "family prefix from Random(f'{seed}:prefix:{family}'), family and "
            "suffix from Random(f'{seed}:{run_seed}:...:{sequence}'); zero families use "
            "a run and sequence prefix",
        }
    return {
        "kind": "synthetic-token-length",
        "recipe": "Python random.Random(seed + sequence).choice(token_pool) per input token",
    }


async def run_trial(
    client: httpx.AsyncClient,
    base: str,
    args: argparse.Namespace,
    state: httpx.AsyncClient | None = None,
    state_base: str | None = None,
    router: Mapping[str, str] | None = None,
) -> int:
    """Offer the workload at its rate, record every request and write the summary."""
    state = state or client
    state_base = state_base or base
    run_id = getattr(args, "run_id", uuid.uuid4().hex)
    workload = load_workload(args.workload)
    if args.run_seed and workload["kind"] != SHARED_PREFIX:
        raise ValueError("--run-seed applies only to a shared-prefix workload")
    if getattr(args, "expected_model", None) and workload["model"] != args.expected_model:
        raise ValueError("Workload model differs from --expected-model")
    exact = exact_token_ids(getattr(args, "backend", backends.DEFAULT_BACKEND))
    private_json(args.out / "workload.json", workload)
    private_json(
        args.out / "state-before.json", await drain(state, state_base, args.timeout, router)
    )
    warmup = await request_one(
        client,
        base,
        warmup_body(workload, args.requests, args.run_seed, token_ids=exact),
        f"{run_id}-warmup",
        time.monotonic(),
        args.timeout,
        token_ids=exact,
    )
    private_json(args.out / "warmup.json", warmup)
    if warmup["outcome"] != "completed":
        raise ValueError("Warmup failed; inspect warmup.json before offering trial traffic")
    private_json(
        args.out / "state-after-warmup.json", await drain(state, state_base, args.timeout, router)
    )
    private_json(
        args.out / "network-before.json", {"proc_net_dev": Path("/proc/net/dev").read_text()}
    )
    start, cpu = time.monotonic(), time.process_time()
    rows: list[dict] = []
    pending: set[asyncio.Task[None]] = set()
    tasks: list[asyncio.Task[None]] = []
    with open(
        args.out / "requests.jsonl", "x", opener=lambda p, flags: os.open(p, flags, 0o600)
    ) as output:

        def record(row: dict) -> None:
            rows.append(row)
            output.write(json.dumps(row, allow_nan=False) + "\n")
            output.flush()

        async def send(sequence: int, scheduled: float) -> None:
            row = await request_one(
                client,
                base,
                body_for(workload, sequence, args.run_seed, token_ids=exact),
                f"{run_id}-{sequence}",
                scheduled,
                args.timeout,
                token_ids=exact,
            )
            row["sequence"] = sequence
            record(row)

        for sequence in range(args.requests):
            scheduled = start + sequence / args.rate
            await asyncio.sleep(max(0.0, scheduled - time.monotonic()))
            lag = max(0.0, time.monotonic() - scheduled)
            if lag > args.max_lag or len(pending) >= args.max_inflight:
                record(
                    {
                        "sequence": sequence,
                        "client_rid": f"{run_id}-{sequence}",
                        "scheduled_mono": scheduled,
                        "scheduled_at": time.time() - lag,
                        "schedule_lag_s": lag,
                        "sent": False,
                        "outcome": "client_schedule_miss",
                        "status": None,
                        "output_tokens": 0,
                        "ttft_s": None,
                        "tpot_s": None,
                    }
                )
                continue
            task = asyncio.create_task(send(sequence, scheduled))
            tasks.append(task)
            pending.add(task)
            task.add_done_callback(pending.discard)
        await asyncio.gather(*tasks)
        await asyncio.sleep(max(0.0, start + args.requests / args.rate - time.monotonic()))
    private_json(
        args.out / "state-after.json", await drain(state, state_base, args.timeout, router)
    )
    private_json(
        args.out / "network-after.json", {"proc_net_dev": Path("/proc/net/dev").read_text()}
    )
    report = summary(rows, args, time.monotonic() - start)
    report["client_cpu_s"] = time.process_time() - cpu
    report["client_max_rss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    private_json(args.out / "summary.json", report)
    print(json.dumps(report, indent=2))
    return 0 if report["candidate_pass"] else 2


def build_parser() -> argparse.ArgumentParser:
    """Argument parser of the load trial."""
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument(
        "command",
        choices=("prepare", "run"),
        help="action to take: prepare writes a workload file, run offers a workload to the router",
    )
    parser.add_argument(
        "--base", required=True, help="HTTP origin of the router, with an optional path prefix"
    )
    parser.add_argument(
        "--unix-socket",
        type=Path,
        help="Unix socket used for every request, such as an SSH forwarding socket. "
        "--base then sets the scheme, the Host header and the path",
    )
    parser.add_argument(
        "--state-socket",
        type=Path,
        help="Unix socket used to read the router's /narwhal/state. Applies when "
        "--unix-socket reaches a load balancer that forwards only the serving routes (default: "
        "the connection used for the requests)",
    )
    parser.add_argument(
        "--state-base",
        help="HTTP origin used to read the router's /narwhal/state. Applies when --base is a load "
        "balancer that forwards only the serving routes (default: --base)",
    )
    parser.add_argument(
        "--out",
        required=True,
        type=Path,
        help="directory to create for the output files. It must not exist",
    )
    parser.add_argument(
        "--api-key-env",
        help="name of the environment variable that contains the bearer token of the requests",
    )
    parser.add_argument(
        "--router-token-env",
        help="name of the environment variable that contains the control token for the "
        "requests to /narwhal/state. Applies to run",
    )
    parser.add_argument(
        "--backend",
        choices=backends.names(),
        default=backends.DEFAULT_BACKEND,
        help="engine backend of the fleet. On a backend whose streams carry one token in each "
        "chunk and no token IDs, prepare draws prompts from a fixed token ID pool, and run "
        "counts each streamed choice as one output token. prepare and run refuse a backend "
        "whose streams carry neither (default: %(default)s)",
    )
    parser.add_argument("--workload", type=Path, help="workload file from prepare. run requires it")
    parser.add_argument(
        "--expected-model", help="served model name the workload must contain. Applies to run"
    )
    parser.add_argument(
        "--input-tokens",
        type=int,
        default=8192,
        help="prompt tokens of each request. Applies to prepare (default: %(default)s)",
    )
    parser.add_argument(
        "--output-tokens",
        type=int,
        default=128,
        help="output tokens of each request. Applies to prepare (default: %(default)s)",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=1729,
        help="seed of the workload's prompts. Applies to prepare (default: %(default)s)",
    )
    parser.add_argument(
        "--prefix-tokens",
        type=int,
        help="tokens of the prefix that the prompts of a shared-prefix workload start with. "
        "Applies to prepare, with --families",
    )
    parser.add_argument(
        "--families",
        type=int,
        help="number of distinct prefixes of a shared-prefix workload. With 0, every prompt has "
        "its own prefix. Applies to prepare, with --prefix-tokens",
    )
    parser.add_argument(
        "--run-seed",
        type=int,
        default=0,
        help="seed that varies the prompts between runs of one shared-prefix workload. Applies "
        "to run (default: %(default)s)",
    )
    parser.add_argument(
        "--rate",
        type=float,
        default=0.5,
        help="requests offered per second. Applies to run (default: %(default)s)",
    )
    parser.add_argument(
        "--requests",
        type=int,
        default=200,
        help="number of requests to offer. Applies to run (default: %(default)s)",
    )
    parser.add_argument(
        "--ttft",
        type=float,
        default=2.0,
        help="time to first token limit of a request, in seconds. Applies to run "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "--tpot",
        type=float,
        default=0.0333,
        help="time per output token limit of a request, in seconds. Applies to run "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "--attainment",
        type=float,
        default=0.95,
        help="fraction of the offered requests that must complete within --ttft and --tpot, "
        "above 0 and at most 1. Applies to run (default: %(default)s)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="seconds allowed for each request and for each wait for the router to drain "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "--max-inflight",
        type=int,
        default=64,
        help="requests in flight at once. A request that is due above this limit is not sent "
        "and counts as a schedule miss (default: %(default)s)",
    )
    parser.add_argument(
        "--max-lag",
        type=float,
        default=0.05,
        help="seconds that a request may start after its scheduled time. A later request is not "
        "sent and counts as a schedule miss (default: %(default)s)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Prepare a workload or run a trial from the command line."""
    parser = build_parser()
    args = parser.parse_args(argv)
    for key in (
        "input_tokens",
        "rate",
        "requests",
        "ttft",
        "tpot",
        "timeout",
        "max_inflight",
        "max_lag",
    ):
        if not math.isfinite(getattr(args, key)) or getattr(args, key) <= 0:
            parser.error(f"--{key.replace('_', '-')} must be finite and positive")
    if not 0 < args.attainment <= 1 or args.output_tokens < 1 or args.seed < 0:
        parser.error("Require attainment in (0, 1], output tokens >= 1, and seed >= 0")
    if args.command == "run" and args.workload is None:
        parser.error("run requires --workload")
    if args.prefix_tokens is not None and not 1 <= args.prefix_tokens < args.input_tokens:
        parser.error("--prefix-tokens must be positive and shorter than --input-tokens")
    if (args.prefix_tokens is None) != (args.families is None):
        parser.error("--prefix-tokens and --families prepare a shared-prefix workload together")
    if (args.families is not None and args.families < 0) or args.run_seed < 0:
        parser.error("--families and --run-seed must be nonnegative")
    for option, value in (("--base", args.base), ("--state-base", args.state_base)):
        parsed = urlsplit(value or "http://unset")
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.netloc
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            parser.error(
                f"{option} requires an HTTP origin/path with credentials supplied through "
                "--api-key-env"
            )
    if args.state_base and args.state_socket:
        parser.error("--state-base and --state-socket each name where the drain state is read")
    headers = {}
    if args.api_key_env:
        if not os.environ.get(args.api_key_env):
            parser.error("The named API-key environment variable must be populated")
        headers["authorization"] = "Bearer " + os.environ[args.api_key_env]
    router = None
    if args.router_token_env:
        if not os.environ.get(args.router_token_env):
            parser.error("The named router token environment variable must be populated")
        router = {"authorization": "Bearer " + os.environ[args.router_token_env]}
    args.out = args.out.resolve()
    args.run_id = uuid.uuid4().hex

    async def execute() -> int:
        limits = httpx.Limits(max_connections=args.max_inflight + 1)
        transport = (
            httpx.AsyncHTTPTransport(uds=str(args.unix_socket), limits=limits)
            if args.unix_socket
            else None
        )
        async with contextlib.AsyncExitStack() as stack:
            client = await stack.enter_async_context(
                httpx.AsyncClient(
                    headers=headers,
                    timeout=args.timeout,
                    trust_env=False,
                    limits=limits,
                    transport=transport,
                )
            )
            if args.command == "prepare":
                await prepare(client, args.base.rstrip("/"), args)
                return 0
            state = None
            if args.state_socket or args.state_base:
                state = await stack.enter_async_context(
                    httpx.AsyncClient(
                        headers=headers,
                        timeout=args.timeout,
                        trust_env=False,
                        transport=httpx.AsyncHTTPTransport(uds=str(args.state_socket))
                        if args.state_socket
                        else None,
                    )
                )
            state_base = args.state_base.rstrip("/") if args.state_base else None
            return await run_trial(client, args.base.rstrip("/"), args, state, state_base, router)

    try:
        args.out.mkdir(mode=0o700, parents=True, exist_ok=False)
        private_json(
            args.out / "manifest.json",
            {
                **provenance(),
                "run_id": args.run_id,
                "settings": vars(args)
                | {
                    "out": str(args.out),
                    "workload": str(args.workload),
                    "unix_socket": str(args.unix_socket) if args.unix_socket else None,
                    "state_socket": str(args.state_socket) if args.state_socket else None,
                },
                "workload_sha256": file_digest(args.workload) if args.workload else None,
            },
        )
        return asyncio.run(execute())
    except (OSError, ValueError, KeyError, TypeError, httpx.HTTPError) as error:
        print(f"Load trial blocked: {error}. Retain {args.out} before recovery.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(f"Trial interrupted; retain partial records in {args.out}.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
