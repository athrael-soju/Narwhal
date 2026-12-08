"""First-token calibration run over every engine pair of a fleet."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Coroutine, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar
from uuid import uuid4

import httpx

from narwhal.files import write_private

from ...backends import load as load_backend
from ...config import FleetConfig
from ...engines.attestation import attested_launches
from ...engines.client import EngineClient, EngineError, client_options, first_output_timeout
from ...engines.dialect import EngineDialect
from ...engines.engine_key import EngineKey
from ...engines.handoff import HandoffLegs
from ...engines.role_switch import RoleSwitcher, current_roles, restore_roles
from ...engines.stream import sse_token_bearing
from ...engines.validation import validation_pairs
from ...observability.tools import ToolActivity
from ...types import Role
from ..calibration import (
    MIN_OUTPUT_TOKENS,
    MIN_SAMPLES_PER_GROUP,
    SCHEMA,
    candidate_deadline,
    group_key,
    is_finite,
)
from ..generation import read_generation
from ..tasks import cancel_tasks
from .drain import refuse_undrained
from .engine import engine_context_limit, make_prompt
from .fleet import device_key

_ATTEMPT_ERRORS = (EngineError, httpx.HTTPError, TimeoutError, ValueError, RuntimeError)

T = TypeVar("T")
Pair = tuple[str, str]


def calibration_rounds(pairs: list[Pair], slots: Mapping[str, str]) -> list[list[Pair]]:
    """Rounds of engine pairs in which each device produces once and consumes once at most."""
    produced: dict[str, dict[int, Pair]] = {}
    consumed: dict[str, dict[int, Pair]] = {}
    color: dict[Pair, int] = {}
    for pair in pairs:
        at_producer = produced.setdefault(slots[pair[0]], {})
        at_consumer = consumed.setdefault(slots[pair[1]], {})
        free = min(set(range(len(at_producer) + 1)) - at_producer.keys())
        if free in at_consumer:
            other = min(set(range(len(at_consumer) + 1)) - at_consumer.keys())
            path: list[Pair] = []
            consumer_side, slot, wanted = True, slots[pair[1]], free
            while (edge := (consumed if consumer_side else produced)[slot].get(wanted)) is not None:
                path.append(edge)
                slot = slots[edge[0]] if consumer_side else slots[edge[1]]
                consumer_side = not consumer_side
                wanted = other if wanted == free else free
            for edge in path:
                del produced[slots[edge[0]]][color[edge]]
                del consumed[slots[edge[1]]][color[edge]]
            for edge in path:
                color[edge] = other if color[edge] == free else free
                produced[slots[edge[0]]][color[edge]] = edge
                consumed[slots[edge[1]]][color[edge]] = edge
        color[pair] = free
        at_producer[free] = pair
        at_consumer[free] = pair
    rounds: dict[int, list[Pair]] = {}
    for pair in pairs:
        rounds.setdefault(color[pair], []).append(pair)
    return [rounds[index] for index in sorted(rounds)]


def role_phases(pairs: list[Pair]) -> list[list[Pair]]:
    """Groups of engine pairs in which each engine holds one role."""
    index = {iid: n for n, iid in enumerate(sorted({iid for pair in pairs for iid in pair}))}
    phases: dict[tuple[int, int], list[Pair]] = {}
    for src, dst in pairs:
        bit = (index[src] ^ index[dst]) & -(index[src] ^ index[dst])
        phases.setdefault((bit, index[src] & bit), []).append((src, dst))
    return [phases[key] for key in sorted(phases)]


def exclusive_rounds(pairs: list[Pair], slots: Mapping[str, str]) -> list[list[Pair]]:
    """Rounds of engine pairs in which each device appears at most once."""
    rounds: list[tuple[set[str], list[Pair]]] = []
    for pair in pairs:
        used = {slots[pair[0]], slots[pair[1]]}
        for taken, members in rounds:
            if not taken & used:
                taken.update(used)
                members.append(pair)
                break
        else:
            rounds.append((used, [pair]))
    return [members for _, members in rounds]


async def _together(coroutines: list[Coroutine[Any, Any, T]]) -> list[T]:
    tasks = [asyncio.create_task(coroutine) for coroutine in coroutines]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        await cancel_tasks(tasks)
        raise


@dataclass
class _Attempt:
    src: str
    dst: str
    target: int
    output_tokens: int
    context_limit: int
    row: dict[str, Any]
    phase: str = "sizing"
    elapsed: float = 0.0
    body: dict[str, Any] = field(default_factory=dict)
    handoff: HandoffLegs | None = None

    def fail(self, exc: Exception, deadline: asyncio.Timeout) -> None:
        """Record the failure status of the attempt."""
        expired = first_output_timeout(exc) and exc.status == 504
        message = exc.with_reply if isinstance(exc, EngineError) else str(exc)
        self.row.update(
            status=(
                "request_expired"
                if deadline.expired()
                else "observation_expired"
                if expired
                else "failed_sizing"
                if self.phase == "sizing"
                else "failed_prefill"
                if self.phase == "prefill"
                else "failed_transfer"
            ),
            error=f"{type(exc).__name__}: {message}",
        )


class _Lockstep:
    """Runner that prefills the pairs of a round together and then decodes them together."""

    def __init__(
        self,
        cfg: FleetConfig,
        client: EngineClient,
        sizing: httpx.AsyncClient,
        dialect: EngineDialect,
        observation_timeout_s: float,
        context_limits: dict[str, int],
        launches: Mapping[str, Mapping[str, Any]],
        switcher: RoleSwitcher,
        key: EngineKey,
    ) -> None:
        self.key = key
        self.launches = launches
        self.switcher = switcher
        self.cfg = cfg
        self.client = client
        self.sizing = sizing
        self.dialect = dialect
        self.observation_timeout_s = observation_timeout_s
        self.context_limits = context_limits
        self.urls = {spec.iid: spec.url for spec in cfg.engines}
        self.rows: dict[tuple[str, str, int, int], dict[str, Any]] = {}
        self.seconds = {"role_switch": 0.0, "prefill": 0.0, "decode": 0.0}

    def _lap(self, phase: str, began: float) -> float:
        now = time.monotonic()
        self.seconds[phase] += now - began
        return now

    async def step(
        self, pairs: list[Pair], target: int, index: int, round_number: int | None
    ) -> None:
        """Run one attempt of each pair at an input length."""
        attempts = []
        for src, dst in pairs:
            context_limit = min(self.context_limits[src], self.context_limits[dst])
            output_tokens = min(4, context_limit - target)
            row: dict[str, Any] = {
                "producer": src,
                "consumer": dst,
                "target_input_tokens": target,
                "requested_output_tokens": output_tokens,
                "attempt": index,
                "round": round_number,
            }
            self.rows[(src, dst, target, index)] = row
            attempts.append(_Attempt(src, dst, target, output_tokens, context_limit, row))
        began = time.monotonic()
        if self.switcher.engine_held:
            async with self.key.client(timeout=self.cfg.health_timeout_s) as control:
                for src, dst in pairs:
                    await self.switcher.place(
                        control,
                        (self.urls[src], self.launches.get(src)),
                        (self.urls[dst], self.launches.get(dst)),
                    )
        began = self._lap("role_switch", began)
        prefilled = await _together([self._prefill(attempt) for attempt in attempts])
        began = self._lap("prefill", began)
        await _together(
            [
                self._decode(attempt)
                for attempt, ready in zip(attempts, prefilled, strict=True)
                if ready
            ]
        )
        self._lap("decode", began)

    async def _prefill(self, attempt: _Attempt) -> bool:
        began = time.monotonic()
        deadline = asyncio.timeout(self.cfg.request_timeout_s)
        try:
            async with deadline:
                async with asyncio.timeout(self.observation_timeout_s):
                    prompt, actual = await make_prompt(
                        self.sizing,
                        self.urls[attempt.src],
                        self.cfg.model,
                        attempt.target,
                        self.dialect,
                        timeout_s=self.observation_timeout_s,
                        prefix=uuid4().hex + " ",
                        max_input_tokens=attempt.target,
                    )
                attempt.row["actual_input_tokens"] = actual
                if actual + attempt.output_tokens > attempt.context_limit:
                    raise ValueError(
                        f"sized input {actual} plus {attempt.output_tokens} output tokens "
                        f"exceed live context limit {attempt.context_limit}"
                    )
                attempt.body = {
                    "model": self.cfg.model,
                    "prompt": prompt,
                    "max_tokens": attempt.output_tokens,
                    "temperature": 0.0,
                    **self.dialect.decode_probe_extras(attempt.output_tokens),
                }
                attempt.phase = "prefill"
                attempt.handoff = await self.client.start_handoff(
                    self.urls[attempt.src],
                    "/v1/completions",
                    attempt.body,
                    {},
                    producer=self.launches.get(attempt.src),
                )
                if attempt.handoff.prefill_seconds is not None:
                    attempt.row["prefill_seconds"] = attempt.handoff.prefill_seconds
        except _ATTEMPT_ERRORS as exc:
            attempt.fail(exc, deadline)
            return False
        attempt.elapsed = time.monotonic() - began
        return True

    async def _decode(self, attempt: _Attempt) -> None:
        attempt.phase = "decode"
        handoff = attempt.handoff
        if handoff is None:
            return
        deadline = asyncio.timeout(self.cfg.request_timeout_s - attempt.elapsed)
        try:
            async with deadline:
                began = time.monotonic()
                first: float | None = None
                async for batch in self.client.decode_handoff(
                    handoff,
                    self.urls[attempt.dst],
                    "/v1/completions",
                    attempt.body,
                    {},
                    first_token_timeout_s=self.observation_timeout_s,
                ):
                    if first is None and any(
                        sse_token_bearing(event, self.dialect) for event in batch
                    ):
                        first = time.monotonic() - max(began, handoff.prefilled_at or began)
                        attempt.row["first_token_seconds"] = first
                if first is None:
                    raise ValueError("decode completed without a generated token")
                if "prefill_seconds" not in attempt.row:
                    attempt.row["prefill_seconds"] = handoff.prefill_seconds
                attempt.row.update(status="completed", first_token_seconds=first)
        except _ATTEMPT_ERRORS as exc:
            attempt.fail(exc, deadline)


Group = tuple[str, str, int]


def _completed(row: Any, key: Group) -> bool:
    return (
        group_key(row) == key
        and row.get("status") == "completed"
        and is_finite(row.get("first_token_seconds"))
        and row["first_token_seconds"] >= 0
        and type(row.get("actual_input_tokens")) is int
    )


def reusable_groups(
    cfg: FleetConfig,
    base: dict[str, Any],
    groups: list[Group],
    input_tokens: tuple[int, ...],
    samples_per_group: int,
    generations: Mapping[str, str],
    process_starts: Mapping[str, float],
) -> dict[Group, tuple[list[dict[str, Any]], float]]:
    """Groups of a base calibration kept by this run, with their attempts and capture times."""
    if base.get("schema") != SCHEMA or base.get("schema_version") != 1:
        raise ValueError("calibration base has an unknown schema or version")
    contract = cfg.engine_contract.fingerprint() if cfg.engine_contract else None
    for name, value in (
        ("model", cfg.model),
        ("contract_fingerprint", contract),
        ("input_tokens", list(input_tokens)),
        ("samples_per_group", samples_per_group),
    ):
        if base.get(name) != value:
            raise ValueError(f"calibration base {name} differs from this run")
    urls = base.get("engine_urls") or {}
    saved = base.get("generations") or {}
    starts = base.get("process_starts") or {}
    errors = base.get("generation_errors") or []
    stale = set(base.get("changed_generations") or []) | {
        spec.iid
        for spec in cfg.engines
        if urls.get(spec.iid) != spec.url
        or saved.get(spec.iid) != generations[spec.iid]
        or starts.get(spec.iid) != process_starts[spec.iid]
        or any(str(error).startswith(f"{spec.iid}: ") for error in errors)
    }
    captured = base.get("captured_at_unix")
    summaries = {group_key(row): row for row in base.get("groups") or []}
    attempts = [row for row in base.get("attempts") or [] if isinstance(row, dict)]
    kept: dict[Group, tuple[list[dict[str, Any]], float]] = {}
    for key in groups:
        if key[0] in stale or key[1] in stale:
            continue
        rows = sorted(
            (row for row in attempts if _completed(row, key)),
            key=lambda row: row.get("attempt", 0),
        )
        if [row.get("attempt") for row in rows] != list(range(1, samples_per_group + 1)):
            continue
        at = (summaries.get(key) or {}).get("captured_at_unix", captured)
        if is_finite(at) and at > 0:
            kept[key] = (rows, at)
    return kept


async def calibrate(
    cfg: FleetConfig,
    *,
    input_tokens: tuple[int, ...],
    samples_per_group: int,
    observation_timeout_s: float,
    out: Path,
    base: Path | None = None,
    activity: ToolActivity | None = None,
    router_url: str | None = None,
    pairs_with: str | None = None,
) -> int:
    """Measure the first-token time of every engine pair and write the calibration file."""
    activity = activity or ToolActivity("calibration")
    if not input_tokens or any(value < 1 for value in input_tokens):
        raise ValueError("--input-tokens requires positive token counts")
    if len(set(input_tokens)) != len(input_tokens):
        raise ValueError("--input-tokens contains duplicate counts")
    if samples_per_group < 1:
        raise ValueError("--samples must be positive")
    if not cfg.first_token_timeout_s < observation_timeout_s <= cfg.request_timeout_s:
        raise ValueError(
            "--observation-timeout-s must exceed engine.first_token_timeout_s "
            "and stay within serving.request_timeout_s"
        )
    if out.exists():
        raise ValueError(f"calibration output already exists: {out}")
    base_document = None if base is None else json.loads(base.read_text())
    if base_document is not None and not isinstance(base_document, dict):
        raise ValueError("calibration base must be a JSON object")
    pairs = validation_pairs(cfg.engines, mesh=True)
    if not pairs:
        raise ValueError("first-token calibration requires a role-permitted engine pair")
    backend = load_backend(cfg.backend)
    switcher = backend.role_switcher(cfg.connector)
    slots = {spec.iid: device_key(spec) for spec in cfg.engines}
    groups: list[Group] = [
        (src, dst, target)
        for source in sorted({src for src, _ in pairs})
        for target in input_tokens
        for src, dst in pairs
        if src == source
    ]
    by_id = {spec.iid: spec for spec in cfg.engines}
    if pairs_with is not None and pairs_with not in by_id:
        raise ValueError(f"--pairs-with names {pairs_with}, which is not in the fleet file")
    dialect = load_backend(cfg.backend).dialect
    if dialect.tokenize_path is None:
        raise ValueError("first-token calibration requires an exact-count tokenizer route")
    began = time.monotonic()
    key = EngineKey(cfg)
    started = {
        spec.iid: await read_generation(cfg, spec, timeout_s=observation_timeout_s, key=key)
        for spec in cfg.engines
    }
    generations = {iid: generation.digest for iid, generation in started.items()}
    process_starts = {
        iid: generation.process_start_time_seconds for iid, generation in started.items()
    }
    reused = (
        {}
        if base_document is None
        else reusable_groups(
            cfg,
            base_document,
            groups,
            input_tokens,
            samples_per_group,
            generations,
            process_starts,
        )
    )
    missing = [key for key in groups if key not in reused]
    needed = {key for key in missing if pairs_with is None or pairs_with in key[:2]}
    unmeasured = [key for key in missing if key not in needed]
    batches: dict[tuple[Pair, ...], list[int]] = {}
    for target in input_tokens:
        if batch := tuple(pair for pair in pairs if (*pair, target) in needed):
            batches.setdefault(batch, []).append(target)
    schedule = [
        (
            targets,
            [(list(batch), calibration_rounds(list(batch), slots))]
            if not switcher.engine_held
            else [(phase, exclusive_rounds(phase, slots)) for phase in role_phases(list(batch))],
        )
        for batch, targets in batches.items()
    ]
    used = {iid for src, dst, _ in needed for iid in (src, dst)}
    if router_url is not None and used:
        await refuse_undrained(
            router_url,
            [by_id[iid] for iid in sorted(used)],
            used,
            observation_timeout_s,
            action="measure",
        )
    activity.use(used)
    activity.plan(
        sum(
            len(phase) * len(targets) + (samples_per_group - 1) * len(targets) * len(rounds)
            for targets, phases in schedule
            for phase, rounds in phases
        )
    )
    if base is not None:
        print(f"calibration base: {base}; reused groups: {len(reused)} of {len(groups)}")
    measured: dict[tuple[str, str, int, int], dict[str, Any]] = {}
    seconds: dict[str, float] = {}
    client = EngineClient(**client_options(cfg), **key.engine_options())
    roles: dict[str, tuple[Role, Mapping[str, Any] | None]] = {}
    restore_error: str | None = None
    try:
        if needed:
            async with key.client(timeout=observation_timeout_s) as sizing:
                context_limits: dict[str, int] = {}
                attested = (
                    await attested_launches(
                        [by_id[iid] for iid in sorted(used)], timeout_s=observation_timeout_s
                    )
                    if dialect.context_limit_flag is not None
                    else {}
                )
                for iid in sorted(used):
                    spec = by_id[iid]
                    async with asyncio.timeout(observation_timeout_s):
                        context_limit = await engine_context_limit(
                            sizing,
                            spec.url,
                            cfg.model,
                            dialect,
                            observation_timeout_s,
                            launch=attested.get(iid),
                        )
                    for target in input_tokens:
                        if target + MIN_OUTPUT_TOKENS > context_limit:
                            raise ValueError(
                                f"{iid}: requested {target} input tokens plus "
                                f"{MIN_OUTPUT_TOKENS} output tokens exceed live context limit "
                                f"{context_limit}"
                            )
                    context_limits[iid] = context_limit
                launches = (
                    await attested_launches(cfg.engines, timeout_s=observation_timeout_s)
                    if switcher.engine_held or client.kv.concurrent
                    else {}
                )
                if switcher.engine_held:
                    roles = await current_roles(
                        switcher,
                        sizing,
                        {by_id[iid].url: launches.get(iid) for iid in sorted(used)},
                    )
                lockstep = _Lockstep(
                    cfg,
                    client,
                    sizing,
                    dialect,
                    observation_timeout_s,
                    context_limits,
                    launches,
                    switcher,
                    key,
                )
                rounds_per_length = max(
                    sum(len(rounds) for _, rounds in phases) for _, phases in schedule
                )
                print(
                    f"calibration groups: {len(needed)}; concurrent rounds per input length: "
                    f"{rounds_per_length}; sweep 1 runs each group alone"
                )
                first = 1
                for targets, phases in schedule:
                    for phase, rounds in phases:
                        members_of = set(phase)
                        for src, dst, target in groups:
                            if (src, dst) in members_of and target in targets:
                                await lockstep.step([(src, dst)], target, 1, None)
                                activity.advance()
                        for index in range(2, samples_per_group + 1):
                            for target in targets:
                                for number, members in enumerate(rounds, first):
                                    await lockstep.step(members, target, index, number)
                                    activity.advance()
                        first += len(rounds)
                measured = lockstep.rows
                seconds = {phase: round(value, 3) for phase, value in lockstep.seconds.items()}
    finally:
        try:
            if switcher.engine_held and roles:
                async with key.client(timeout=cfg.health_timeout_s) as control:
                    await restore_roles(switcher, control, roles)
        except (httpx.HTTPError, ValueError) as exc:
            restore_error = f"{type(exc).__name__}: {exc}"
            print(f"role restore failed: {restore_error}")
        finally:
            await client.aclose()
    captured_at = time.time()
    rows: list[dict[str, Any]] = []
    summaries: list[dict[str, Any]] = []
    for src, dst, target in groups:
        if (src, dst, target) in unmeasured:
            continue
        kept = reused.get((src, dst, target))
        group_rows, group_captured = kept or (
            [measured[(src, dst, target, index)] for index in range(1, samples_per_group + 1)],
            captured_at,
        )
        completed = [row for row in group_rows if row["status"] == "completed"]
        timings = [row["first_token_seconds"] for row in completed]
        actual_lengths = [row["actual_input_tokens"] for row in completed]
        failures = len(group_rows) - len(completed)
        summary: dict[str, Any] = {
            "producer": src,
            "consumer": dst,
            "target_input_tokens": target,
            "actual_input_tokens_min": min(actual_lengths) if actual_lengths else None,
            "actual_input_tokens_max": max(actual_lengths) if actual_lengths else None,
            "completed": len(timings),
            "failed": failures,
            "captured_at_unix": group_captured,
        }
        if timings:
            p99, maximum, candidate = candidate_deadline(timings)
            summary.update(
                p99_seconds=p99,
                maximum_seconds=maximum,
                candidate_deadline_s=candidate,
            )
        summaries.append(summary)
        rows.extend(group_rows)
        print(
            f"{src} -> {dst}, target {target} tokens: "
            f"{len(timings)}/{samples_per_group} completed, {failures} failed"
            + (", reused" if kept else "")
        )
    changed: list[str] = []
    generation_errors: list[str] = []
    for spec in cfg.engines:
        try:
            current = await read_generation(cfg, spec, timeout_s=observation_timeout_s, key=key)
        except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
            generation_errors.append(f"{spec.iid}: {type(exc).__name__}: {exc}")
        else:
            if current.process_digest != started[spec.iid].process_digest:
                changed.append(spec.iid)
    complete = (
        samples_per_group >= MIN_SAMPLES_PER_GROUP
        and not unmeasured
        and not changed
        and not generation_errors
        and all(row["failed"] == 0 and row["completed"] == samples_per_group for row in summaries)
    )
    candidates = [row["candidate_deadline_s"] for row in summaries if "candidate_deadline_s" in row]
    if not candidates or max(candidates) >= cfg.request_timeout_s:
        complete = False
    duration_s = time.monotonic() - began
    document = {
        "schema": SCHEMA,
        "schema_version": 1,
        "captured_at_unix": captured_at,
        "duration_s": duration_s,
        "seconds": seconds,
        "calibration_base": None if base is None else str(base),
        "status": "complete" if complete else "incomplete",
        "model": cfg.model,
        "contract_fingerprint": cfg.engine_contract.fingerprint() if cfg.engine_contract else None,
        "engine_urls": {spec.iid: spec.url for spec in cfg.engines},
        "generations": generations,
        "process_starts": process_starts,
        "changed_generations": changed,
        "generation_errors": generation_errors,
        "input_tokens": list(input_tokens),
        "samples_per_group": samples_per_group,
        "observation_timeout_s": observation_timeout_s,
        "configured_deadline_s": cfg.first_token_timeout_s,
        "candidate_deadline_s": max(candidates) if candidates else None,
        "groups": summaries,
        "unmeasured_groups": [list(key) for key in unmeasured],
        "attempts": rows,
    }
    out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_private(out, json.dumps(document, indent=2) + "\n")
    print(f"first-token calibration: {out}")
    if candidates:
        print(f"candidate deadline: above {max(candidates):.3f}s")
    if changed:
        print(f"process generation changed during calibration: {', '.join(changed)}")
    for error in generation_errors:
        print(f"process generation check failed: {error}")
    if unmeasured:
        print(
            f"left {len(unmeasured)} groups without {pairs_with} for a later run; pass this "
            "artifact as --calibration-base"
        )
    print(
        f"duration {duration_s:.0f}s"
        + "".join(f"; {phase} {value:.0f}s" for phase, value in seconds.items())
    )
    return 0 if complete and restore_error is None else 1
