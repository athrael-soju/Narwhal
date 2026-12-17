"""Live profiling sweep across the engines of a fleet."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import math
import multiprocessing
import sys
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, MutableSequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

import httpx

from ... import command_results as results
from ...backends import load as load_backend
from ...config import EngineSpec, FleetConfig
from ...engines.attestation import EngineIdentityReader
from ...engines.dialect import EngineDialect
from ...engines.engine_key import EngineKey
from ...engines.role_switch import RoleSwitcher, current_roles, restore_roles
from ...observability.tools import ToolActivity
from ...provenance import stamp
from ...types import Role
from ..generation import read_generation
from ..model import Profile, decode_evidence_problems
from ..store import METHOD_VERSION, ProfileStore
from ..tasks import cancel_tasks
from .drain import refuse_undrained
from .engine import engine_context_limit
from .instance import KeptPrefill, profile_instance
from .neighbours import ColocatedWorkload, NeighbourLoad
from .pairing import PairedTransport, paired_transport
from .sweep import (
    PREFILL_QUEUE_PROMPTS,
    Sweep,
    bounded_sweep,
    decode_concurrency,
    load_sequence_limits,
    sweep_record,
)


class _Unhealthy(Exception): ...


PHASE_WAIT_S = 3600.0


def device_key(spec: EngineSpec) -> str:
    """Shared-device group of an engine, or a key of its own for a dedicated device."""
    return spec.shared_device.group if spec.shared_device is not None else f"engine:{spec.iid}"


def _profile_lanes(
    targets: list[EngineSpec], *, colocated: bool, paired: bool = False
) -> list[list[EngineSpec]]:
    """Lanes of engines, profiled in order within a lane and concurrently across lanes."""
    if colocated or (paired and any(spec.shared_device is not None for spec in targets)):
        return [list(targets)]
    if paired:
        pairs = [list(targets[i : i + 2]) for i in range(0, len(targets), 2)]
        if len(pairs) > 1 and len(pairs[-1]) == 1:
            pairs[-2].extend(pairs.pop())
        return pairs
    lanes: dict[str, list[EngineSpec]] = {}
    for spec in targets:
        lanes.setdefault(device_key(spec), []).append(spec)
    return list(lanes.values())


def pool_size(
    sweep: Sweep,
    lanes: int,
    engines: int,
    *,
    paired: bool,
    limits: dict[str, int] | None = None,
    targets: list[EngineSpec] | None = None,
) -> int:
    """HTTP connections needed by the sweep at its largest decode cohort."""
    limits = limits or {}
    largest = max(
        (
            max(decode_concurrency(sweep, limits.get(spec.iid)))
            for spec in targets or []
            if spec.iid in limits
        ),
        default=0,
    )
    legs = 2 if paired else 1
    widest = max(largest, *sweep.decode_concurrency, PREFILL_QUEUE_PROMPTS)
    return widest * legs * lanes + engines


def _peer(spec: EngineSpec, engines: list[EngineSpec]) -> EngineSpec:
    index = next(i for i, engine in enumerate(engines) if engine.iid == spec.iid)
    return engines[(index + 1) % len(engines)]


def _lane_peer(spec: EngineSpec, lane: list[EngineSpec], engines: list[EngineSpec]) -> EngineSpec:
    return _peer(spec, lane) if len(lane) > 1 else _peer(spec, engines)


async def _reset_caches(
    client: httpx.AsyncClient, dialect: EngineDialect, urls: tuple[str, ...], wait_s: float
) -> None:
    path = dialect.cache_reset_path
    if path is None:
        return
    params = dialect.cache_reset_params(wait_s)
    timeout = (
        httpx.Timeout(wait_s + (client.timeout.read or 0.0)) if params else httpx.USE_CLIENT_DEFAULT
    )
    for url in urls:
        try:
            r = await client.post(f"{url}{path}", params=params, timeout=timeout)
        except httpx.HTTPError as exc:
            raise RuntimeError(f"cache reset failed on {url}: {type(exc).__name__}") from exc
        if r.status_code != 200:
            raise RuntimeError(f"cache reset failed on {url} ({r.status_code}): {r.text[:200]}")


def _other(role: Role) -> Role:
    return Role.DECODE if role is Role.PREFILL else Role.PREFILL


def _colocated_peers(
    spec: EngineSpec, engines: list[EngineSpec], *, paired: bool
) -> tuple[str, list[EngineSpec], EngineSpec | None]:
    if spec.shared_device is None:
        raise ValueError(f"{spec.iid}: --colocated requires a shared_device group")
    group = spec.shared_device.group
    neighbours = [
        peer
        for peer in engines
        if peer.iid != spec.iid
        and peer.shared_device is not None
        and peer.shared_device.group == group
    ]
    if not neighbours:
        raise ValueError(f"{spec.iid}: no neighbours in shared_device group {group}")
    if not paired:
        return group, neighbours, None
    partner = next((peer for peer in neighbours if peer.role is not spec.role), None)
    if partner is None:
        raise ValueError(
            f"{spec.iid}: no {_other(spec.role).value} engine in shared_device group {group} "
            "to pair with"
        )
    return group, neighbours, partner


def _pair_roles(
    cfg: FleetConfig,
    dialect: EngineDialect,
    pairing: PairedTransport,
    switcher: RoleSwitcher,
    spec: EngineSpec,
    peer: EngineSpec,
    launches: dict[str, dict],
    phases: Any = None,
    neighbour_load: NeighbourLoad | None = None,
    switched: set[str] | None = None,
    key: EngineKey | None = None,
) -> Callable[[Role], Awaitable[None]]:
    """Callback that places an engine and its peer in the roles of a sweep phase."""
    engine_key = key or EngineKey(cfg)

    async def serve_as(role: Role) -> None:
        if phases is not None:
            await asyncio.to_thread(phases.wait, PHASE_WAIT_S)
        own, other = (spec.url, launches.get(spec.iid)), (peer.url, launches.get(peer.iid))
        producer, consumer = (own, other) if role is Role.PREFILL else (other, own)
        async with engine_key.client(timeout=cfg.health_timeout_s) as control:
            if neighbour_load is not None:
                await neighbour_load.pause()
            if switched is not None:
                switched.update((spec.url, peer.url))
            await switcher.place(control, producer, consumer)
            await _reset_caches(control, dialect, (spec.url, peer.url), cfg.health_timeout_s)
            pairing.pair(spec.url, role, peer.url, producer[1])
            if neighbour_load is not None:
                await neighbour_load.resume({peer.iid: _other(role)})

    return serve_as


def _lane_worker(
    cfg: FleetConfig,
    only: set[str],
    sweep: Sweep | None,
    limits_path: Path | None,
    observation_timeout_s: float | None,
    phases: Any,
    done: MutableSequence[str],
) -> int:
    """Profile one lane in a worker process."""
    lane = run(
        cfg,
        only,
        sweep,
        overwrite=True,
        limits_path=limits_path,
        observation_timeout_s=observation_timeout_s,
        split_lanes=False,
        phases=phases,
        done=done,
        drain_checked=True,
    )
    try:
        return asyncio.run(lane)
    except httpx.HTTPStatusError as error:
        # Pickle cannot restore httpx.HTTPStatusError.
        raise httpx.HTTPError(str(error)) from None


def _stand_in(phases: Any) -> None:
    """Take the place of a finished lane at the phase barrier."""
    with contextlib.suppress(threading.BrokenBarrierError):
        while True:
            phases.wait(PHASE_WAIT_S)


async def _run_lanes_apart(
    cfg: FleetConfig,
    lanes: list[list[EngineSpec]],
    sweep: Sweep | None,
    store: ProfileStore,
    evidence_path: Path,
    measurement_record: dict[str, object],
    evidence_rows: dict[str, object],
    *,
    overwrite: bool,
    limits_path: Path | None,
    observation_timeout_s: float | None,
    activity: ToolActivity,
) -> int:
    """Profile each lane in its own process and merge the results into the store."""
    loop = asyncio.get_running_loop()
    store.path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=store.path.parent) as folder:
        lane_cfgs = []
        for index, _ in enumerate(lanes):
            lane_cfg = copy.copy(cfg)
            lane_cfg.profiles_path = Path(folder) / f"lane-{index}.json"
            lane_cfgs.append(lane_cfg)
        context = multiprocessing.get_context("spawn")
        with (
            context.Manager() as manager,
            ProcessPoolExecutor(max_workers=len(lanes), mp_context=context) as pool,
        ):
            phases = (
                manager.Barrier(len(lanes)) if len({len(lane) for lane in lanes}) == 1 else None
            )
            done = manager.list()
            total = sum(len(lane) for lane in lanes)
            activity.plan(total, lambda: len(done))
            try:
                futures = [
                    loop.run_in_executor(
                        pool,
                        _lane_worker,
                        lane_cfg,
                        {spec.iid for spec in lane},
                        sweep,
                        limits_path,
                        observation_timeout_s,
                        phases,
                        done,
                    )
                    for lane_cfg, lane in zip(lane_cfgs, lanes, strict=True)
                ]
                outcomes: list[BaseException | int] = []
                stand_ins: list[asyncio.Future[None]] = []
                for finished in asyncio.as_completed(futures):
                    try:
                        outcomes.append(await finished)
                    except Exception as error:
                        outcomes.append(error)
                    if phases is None:
                        continue
                    if outcomes[-1] != 0 or len(outcomes) == len(futures):
                        phases.abort()
                    else:
                        stand_ins.append(loop.run_in_executor(None, _stand_in, phases))
                await asyncio.gather(*stand_ins)
            finally:
                activity.freeze()
        profiles: list[Profile] = []
        for lane_cfg in lane_cfgs:
            lane_evidence = lane_cfg.profiles_path.with_suffix(".samples.json")
            if lane_evidence.is_file():
                evidence_rows.update(json.loads(lane_evidence.read_text())["engines"])
            if lane_cfg.profiles_path.is_file():
                profiles.extend(ProfileStore(lane_cfg.profiles_path).all_profiles())
    if evidence_rows:
        with evidence_path.open("w" if overwrite else "x", encoding="utf-8") as output:
            output.write(json.dumps(measurement_record, indent=2) + "\n")
    if profiles and not overwrite:
        with store.path.open("x", encoding="utf-8"):
            pass
    for profile in profiles:
        store.put(profile)
    codes = []
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            raise outcome
        codes.append(outcome)
    failed = next((code for code in codes if code), 0)
    if failed:
        return failed
    print(f"wrote {len(store)} profile(s) to {cfg.profiles_path}")
    return 0


async def run(
    cfg: FleetConfig,
    only: set[str] | None,
    sweep: Sweep | None = None,
    *,
    overwrite: bool = False,
    limits_path: Path | None = None,
    colocated_workload: ColocatedWorkload | None = None,
    observation_timeout_s: float | None = None,
    split_lanes: bool = True,
    phases: Any = None,
    activity: ToolActivity | None = None,
    done: MutableSequence[str] | None = None,
    router_url: str | None = None,
    no_router: bool = False,
    drain_checked: bool = False,
) -> int:
    """Profile the selected engines and write their profiles and the sample sidecar."""
    activity = activity or ToolActivity("profiling")
    if observation_timeout_s is not None and (
        not math.isfinite(observation_timeout_s) or observation_timeout_s <= 0
    ):
        raise ValueError("profile observation timeout must be finite and positive")
    store = ProfileStore(cfg.profiles_path, load=False)
    evidence_path = _evidence_path(store, overwrite=overwrite)
    targets = [e for e in cfg.engines if not only or e.iid in only]
    if not targets:
        results.record_error(
            "engine_selection_empty", "Selection matched zero engines", field="only"
        )
        print("no matching instances", file=sys.stderr)
        return 2
    if cfg.engine_contract is not None and (
        missing := [spec.iid for spec in targets if not spec.attestation_url]
    ):
        raise ValueError(f"profile generation needs an attestation_url: {', '.join(missing)}")
    limits = (
        load_sequence_limits(limits_path, {engine.iid for engine in cfg.engines})
        if limits_path is not None
        else {}
    )

    print(f"profiling {len(targets)} instance(s) against model {cfg.model}")
    backend = load_backend(cfg.backend)
    kv = backend.connector(cfg.connector)
    switcher = backend.role_switcher(cfg.connector)
    paired = kv.concurrent
    _check_role_switching(
        cfg,
        backend.label,
        paired=paired,
        engine_held=switcher.engine_held,
        selected=bool(only),
        router_url=router_url,
        no_router=no_router,
        drain_checked=drain_checked,
    )
    colocated = colocated_workload is not None
    lanes = _profile_lanes(targets, colocated=colocated, paired=paired)
    if colocated and paired and backend.dialect.peerless_fields() is None:
        raise ValueError(
            f"--colocated profiling needs {backend.label} engines that serve a neighbour "
            "request without a KV peer"
        )
    used = _used_engines(cfg, targets, lanes, colocated=colocated, paired=paired)
    evidence_rows: dict[str, object] = {}
    measurement_record = {
        "method_version": METHOD_VERSION,
        **stamp(),
        "model": cfg.model,
        "sweep": sweep_record(sweep or Sweep()),
        "observation_timeout_s": observation_timeout_s,
        "engines": evidence_rows,
    }
    if paired and router_url is not None and not drain_checked:
        await refuse_undrained(
            router_url,
            [spec for spec in cfg.engines if spec.iid in used],
            {spec.iid for spec in targets},
            observation_timeout_s or cfg.health_timeout_s,
            colocated=colocated,
        )
    activity.use(used)
    if split_lanes and len(lanes) > 1:
        return await _run_lanes_apart(
            cfg,
            lanes,
            sweep,
            store,
            evidence_path,
            measurement_record,
            evidence_rows,
            overwrite=overwrite,
            limits_path=limits_path,
            observation_timeout_s=observation_timeout_s,
            activity=activity,
        )
    if done is None:
        done = []
        activity.plan(len(targets), lambda: len(done))
    connections = pool_size(
        sweep or Sweep(),
        len(lanes),
        len(cfg.engines),
        paired=paired,
        limits=limits,
        targets=targets,
    )
    pool = httpx.Limits(max_connections=connections, max_keepalive_connections=connections)
    key = EngineKey(cfg)
    pairing, launches = await paired_transport(
        lambda: key.transport(httpx.AsyncHTTPTransport(limits=pool)),
        kv,
        backend.dialect,
        cfg.engines,
        timeout_s=observation_timeout_s or cfg.health_timeout_s,
    )
    limits = attested_limits(limits, launches, backend.identity)
    kept = _KeptRoles(
        cfg, switcher, [spec for spec in cfg.engines if spec.iid in used], launches, key
    )
    async with (
        kept,
        httpx.AsyncClient(
            timeout=httpx.Timeout(
                observation_timeout_s or 300.0,
                connect=min(10.0, observation_timeout_s or 300.0),
            ),
            limits=pool,
            headers=key.headers,
            event_hooks=None if pairing is not None else key.hooks(),
            transport=pairing,
        ) as client,
    ):
        profiler = _Profiler(
            cfg=cfg,
            client=client,
            key=key,
            dialect=backend.dialect,
            metrics=backend.metrics,
            switcher=switcher,
            pairing=pairing,
            launches=launches,
            kept=kept,
            sweep=sweep or Sweep(),
            limits=limits,
            limits_path=limits_path,
            observation_timeout_s=observation_timeout_s,
            colocated_workload=colocated_workload,
            paired=paired,
            phases=phases,
            store=store,
            evidence_path=evidence_path,
            measurement_record=measurement_record,
            evidence_rows=evidence_rows,
            overwrite=overwrite,
            done=done,
        )

        async def profile_lane(lane: list[EngineSpec]) -> None:
            for spec in lane:
                await profiler.profile_engine(spec, lane)

        tasks = [asyncio.create_task(profile_lane(lane)) for lane in lanes]
        try:
            await asyncio.gather(*tasks)
        except _Unhealthy:
            await cancel_tasks(tasks)
            return 1
        except BaseException:
            await cancel_tasks(tasks)
            raise
    if kept.error is not None:
        return 1
    print(f"wrote {len(store)} profile(s) to {cfg.profiles_path}")
    return 0


def _evidence_path(store: ProfileStore, *, overwrite: bool) -> Path:
    evidence_path = store.path.with_suffix(".samples.json")
    if store.path == evidence_path or (
        store.path.exists() and evidence_path.exists() and store.path.samefile(evidence_path)
    ):
        raise ValueError("profile store and sample sidecar must have distinct paths")
    for path in (store.path, evidence_path):
        if path.is_symlink():
            raise ValueError(f"refusing symlink output: {path}")
        if path.exists() and not overwrite:
            raise FileExistsError(f"output exists: {path}; use a new path or --overwrite")
    return evidence_path


def _check_role_switching(
    cfg: FleetConfig,
    label: str,
    *,
    paired: bool,
    engine_held: bool,
    selected: bool,
    router_url: str | None,
    no_router: bool,
    drain_checked: bool,
) -> None:
    if paired and not engine_held:
        raise ValueError(
            f"profiling measures both roles of each engine, and engine.connector "
            f"{cfg.connector} keeps {label} engine roles fixed"
        )
    if paired and len(cfg.engines) < 2:
        raise ValueError(f"profiling a {label} engine needs a peer engine")
    if router_url is not None and no_router:
        raise ValueError("--router-url and --no-router are mutually exclusive")
    if paired and selected and router_url is None and not no_router and not drain_checked:
        raise ValueError(
            f"a {label} sweep with --only switches engine roles; pass --router-url "
            "with the active router's URL to check that the router has drained them, or "
            "--no-router when no router serves the fleet's engines"
        )


def _used_engines(
    cfg: FleetConfig,
    targets: list[EngineSpec],
    lanes: list[list[EngineSpec]],
    *,
    colocated: bool,
    paired: bool,
) -> set[str]:
    used = {spec.iid for spec in targets}
    if colocated:
        for spec in targets:
            used.update(peer.iid for peer in _colocated_peers(spec, cfg.engines, paired=paired)[1])
    elif paired:
        used.update(_lane_peer(spec, lane, cfg.engines).iid for lane in lanes for spec in lane)
    return used


class ProfileRejected(RuntimeError):
    """A measured profile that fails validation, and whether another measurement may pass.

    `kept` holds the engine generation and the prefill samples that the next measurement keeps
    while the engine runs the same generation.
    """

    def __init__(
        self, message: str, *, remeasure: bool, kept: tuple[str, KeptPrefill] | None = None
    ) -> None:
        super().__init__(message)
        self.remeasure = remeasure
        self.kept = kept

    def __reduce__(self) -> tuple[Any, ...]:
        """Rebuild with the keyword arguments, as a lane process returns it to the parent."""
        return (_rejection, (str(self), self.remeasure, self.kept))


def _rejection(
    message: str, remeasure: bool, kept: tuple[str, KeptPrefill] | None
) -> ProfileRejected:
    return ProfileRejected(message, remeasure=remeasure, kept=kept)


REJECTED_REMEASUREMENTS = 2

# A fit error up to this multiple of its limit is taken for measurement noise.
REMEASURE_WITHIN = 2.0


def _noise(profile: Profile, max_fit_mape: float, max_cv_mape: float) -> bool:
    """Whether a rejected profile spans both decode axes with fit errors near their limits."""
    fit, cv = profile.decode_fit_mape, profile.decode_cv_mape
    return (
        profile.decode_min_requests != profile.decode_max_requests
        and profile.decode_min_kv_tokens != profile.decode_max_kv_tokens
        and fit is not None
        and cv is not None
        and fit <= REMEASURE_WITHIN * max_fit_mape
        and cv <= REMEASURE_WITHIN * max_cv_mape
    )


def attested_limits(
    limits: Mapping[str, int], launches: Mapping[str, dict], identity: EngineIdentityReader
) -> dict[str, int]:
    """Sequence limit of each engine in a limits file, at most the limit in its attested launch."""
    bounded = dict(limits)
    for iid, launch in launches.items():
        attested = identity.sequence_limit({"launch": launch})
        if attested is not None and iid in bounded:
            bounded[iid] = min(bounded[iid], attested)
    return bounded


@dataclass
class _Profiler:
    """State of one sweep and the steps that profile one engine."""

    cfg: FleetConfig
    client: httpx.AsyncClient
    key: EngineKey
    dialect: EngineDialect
    metrics: Any
    switcher: RoleSwitcher
    pairing: PairedTransport | None
    launches: dict[str, dict]
    kept: _KeptRoles
    sweep: Sweep
    limits: dict[str, int]
    limits_path: Path | None
    observation_timeout_s: float | None
    colocated_workload: ColocatedWorkload | None
    paired: bool
    phases: Any
    store: ProfileStore
    evidence_path: Path
    measurement_record: dict[str, object]
    evidence_rows: dict[str, object]
    overwrite: bool
    done: MutableSequence[str]

    async def profile_engine(self, spec: EngineSpec, lane: list[EngineSpec]) -> None:
        """Measure one engine and record its profile or its failure."""
        rejected: list[str] = []
        kept: tuple[str, KeptPrefill] | None = None
        while True:
            try:
                max_model_len, engine_sweep, engine_evidence = await self._engine_sweep(spec)
            except (ValueError, httpx.HTTPError) as exc:
                if rejected:
                    earlier: dict[str, object] = {"rejected_measurements": list(rejected)}
                    await self._record_failure(spec, earlier, None, exc)
                raise
            if rejected:
                engine_evidence["rejected_measurements"] = list(rejected)
            colocation = self._colocation(spec)
            try:
                profile = await self._measure(
                    spec, lane, colocation, max_model_len, engine_sweep, engine_evidence, kept
                )
            except ProfileRejected as exc:
                if not exc.remeasure or len(rejected) == REJECTED_REMEASUREMENTS:
                    await self._record_failure(spec, engine_evidence, colocation.load, exc)
                    raise
                rejected.append(str(exc))
                kept = exc.kept
                print(
                    f"  {spec.iid}: {exc}; measuring again "
                    f"({len(rejected)} of {REJECTED_REMEASUREMENTS})"
                )
                continue
            except (ValueError, RuntimeError, httpx.HTTPError) as exc:
                await self._record_failure(spec, engine_evidence, colocation.load, exc)
                if isinstance(exc, ValueError):
                    detail = str(exc)
                    if not detail.startswith(f"{spec.iid}:"):
                        detail = f"{spec.iid}: {detail}"
                    raise RuntimeError(detail) from exc
                raise
            finally:
                if self.pairing is not None:
                    self.pairing.unpair(spec.url)
            break
        self._record_profile(spec, profile, engine_evidence)

    async def _engine_sweep(self, spec: EngineSpec) -> tuple[int, Sweep, dict[str, object]]:
        timeout_s = self.observation_timeout_s
        r = await self.client.get(
            f"{spec.url}{self.dialect.health_path}", timeout=timeout_s or 10.0
        )
        if r.status_code != 200:
            results.record_error(
                "engine_unhealthy", "Health gate failed", stage="health", engine=spec.iid
            )
            print(f"  {spec.iid}: not healthy, aborting", file=sys.stderr)
            raise _Unhealthy(spec.iid)
        if self.dialect.tokenize_path is None:
            raise ValueError(
                f"{spec.iid}: the {self.dialect.name} dialect needs a tokenization route "
                "that reports max_model_len before profiling"
            )
        max_model_len = await engine_context_limit(
            self.client,
            spec.url,
            self.cfg.model,
            self.dialect,
            timeout_s or 30.0,
            launch=self.launches.get(spec.iid),
        )
        max_num_seqs = self.limits.get(spec.iid)
        engine_sweep = bounded_sweep(self.sweep, max_model_len, max_num_seqs)
        print(
            f"  {spec.iid}: max_model_len {max_model_len}; "
            f"prefill up to {max(engine_sweep.prefill_lens)}, "
            f"decode input up to {max(engine_sweep.decode_input_lens)}, "
            f"decode concurrency up to {max(engine_sweep.decode_concurrency)}"
        )
        engine_evidence: dict[str, object] = {
            "max_model_len": max_model_len,
            "sweep": sweep_record(engine_sweep),
        }
        if max_num_seqs is not None and self.limits_path is not None:
            engine_evidence["max_num_seqs"] = max_num_seqs
            engine_evidence["limits_path"] = str(self.limits_path.resolve())
        return max_model_len, engine_sweep, engine_evidence

    def _colocation(self, spec: EngineSpec) -> _Colocation:
        workload = self.colocated_workload
        if workload is None:
            return _Colocation()
        group, neighbours, partner = _colocated_peers(spec, self.cfg.engines, paired=self.paired)
        load = NeighbourLoad(
            self.client,
            [(peer.iid, peer.url, peer.role) for peer in neighbours],
            self.cfg.model,
            self.dialect,
            self.cfg.chars_per_token,
            workload,
            self.observation_timeout_s,
            peerless=self.paired,
            launches=self.launches,
        )
        return _Colocation(group, [spec, *neighbours], partner, load, peerless=self.paired)

    async def _measure(
        self,
        spec: EngineSpec,
        lane: list[EngineSpec],
        colocation: _Colocation,
        max_model_len: int,
        engine_sweep: Sweep,
        engine_evidence: dict[str, object],
        kept: tuple[str, KeptPrefill] | None = None,
    ) -> Profile:
        cfg, load = self.cfg, colocation.load
        timeout_s = self.observation_timeout_s or cfg.health_timeout_s
        started = time.monotonic()
        if colocation.peerless:
            async with self.key.client(timeout=cfg.health_timeout_s) as control:
                self.kept.switched.update(peer.url for peer in colocation.members)
                await restore_roles(
                    self.switcher,
                    control,
                    {
                        peer.url: (peer.role, self.launches.get(peer.iid))
                        for peer in colocation.members
                    },
                )
        if load is not None:
            await load.start()
        generation = await read_generation(cfg, spec, timeout_s=timeout_s, key=self.key)
        engine_evidence["generation_evidence"] = generation.document
        samples = kept[1] if kept is not None and kept[0] == generation.process_digest else None
        roles = None
        if self.pairing is not None and self.switcher.engine_held:
            peer = colocation.partner or _lane_peer(spec, lane, cfg.engines)
            engine_evidence["peer"] = peer.iid
            roles = _pair_roles(
                cfg,
                self.dialect,
                self.pairing,
                self.switcher,
                spec,
                peer,
                self.launches,
                self.phases,
                load,
                switched=self.kept.switched,
                key=self.key,
            )
        profile, samples_taken = await profile_instance(
            self.client,
            spec.iid,
            spec.url,
            cfg.model,
            self.dialect,
            engine_sweep,
            cfg.chars_per_token,
            metrics=self.metrics,
            evidence=engine_evidence,
            max_model_len=max_model_len,
            observation_timeout_s=self.observation_timeout_s,
            roles=roles,
            prefill_on_decode=cfg.serving.prefill_on_decode,
            kept=samples,
            max_num_seqs=self.limits.get(spec.iid),
        )
        if load is not None:
            measured = await load.stop(drain=colocation.peerless)
            members = colocation.members
            prefill_engines = sum(peer.role is Role.PREFILL for peer in members)
            engine_evidence["colocated_load"] = measured
            profile = replace(
                profile,
                colocated_group=colocation.group,
                colocated_target_role=spec.role.value,
                colocated_prefill_engines=prefill_engines,
                colocated_decode_engines=len(members) - prefill_engines,
                colocated_prefill_rps=float(measured["prefill_rps"]),
                colocated_decode_rps=float(measured["decode_rps"]),
            )
        current = await read_generation(cfg, spec, timeout_s=timeout_s, key=self.key)
        if generation.process_digest != current.process_digest:
            raise ValueError(f"{spec.iid}: engine generation changed during profiling")
        profile = replace(profile, generation_digest=generation.digest)
        seconds = engine_evidence.setdefault("seconds", {})
        if isinstance(seconds, dict):
            seconds["engine"] = round(time.monotonic() - started, 3)
        limits = cfg.profile_validation
        problems = decode_evidence_problems(
            profile,
            max_fit_mape=limits.max_decode_fit_mape,
            max_cv_mape=limits.max_decode_cv_mape,
        )
        if problems:
            raise ProfileRejected(
                "profile rejected: " + "; ".join(problems),
                remeasure=_noise(profile, limits.max_decode_fit_mape, limits.max_decode_cv_mape),
                kept=(generation.process_digest, samples_taken),
            )
        return profile

    async def _record_failure(
        self,
        spec: EngineSpec,
        engine_evidence: dict[str, object],
        load: NeighbourLoad | None,
        exc: Exception,
    ) -> None:
        if load is not None and load.tasks:
            await cancel_tasks(load.tasks)
            engine_evidence["colocated_load"] = load.evidence()
        engine_evidence["error"] = f"{type(exc).__name__}: {exc}"
        self.evidence_rows[spec.iid] = engine_evidence
        self.evidence_path.parent.mkdir(parents=True, exist_ok=True)
        mode = "x" if len(self.evidence_rows) == 1 and not self.overwrite else "w"
        with self.evidence_path.open(mode, encoding="utf-8") as output:
            output.write(json.dumps(self.measurement_record, indent=2) + "\n")

    def _record_profile(
        self, spec: EngineSpec, profile: Profile, engine_evidence: dict[str, object]
    ) -> None:
        engine_evidence["profile"] = asdict(profile)
        self.evidence_rows[spec.iid] = engine_evidence
        self.done.append(spec.iid)
        self.evidence_path.parent.mkdir(parents=True, exist_ok=True)
        first = len(self.evidence_rows) == 1
        if first and not self.overwrite:
            with self.store.path.open("x", encoding="utf-8"):
                pass
        mode = "w" if self.overwrite or not first else "x"
        with self.evidence_path.open(mode, encoding="utf-8") as output:
            output.write(json.dumps(self.measurement_record, indent=2) + "\n")
        self.store.put(profile)
        print(
            f"  {spec.iid} fit: ttft = {profile.ttft_a:.3e}n^2 + {profile.ttft_b:.3e}n "
            f"+ {profile.ttft_c:.4f}"
        )
        print(
            f"         tpot = {profile.tpot_request_slope:.3e}q + "
            f"{profile.tpot_slope:.3e}b + {profile.tpot_intercept:.4f}"
        )
        cv = (
            f"{profile.decode_cv_mape:.1%}" if profile.decode_cv_mape is not None else "unavailable"
        )
        fit_error = profile.decode_fit_mape if profile.decode_fit_mape is not None else 0.0
        print(f"         decode fit MAPE {fit_error:.1%}; cross-validation {cv}")


@dataclass
class _Colocation:
    """Shared-device neighbours and neighbour load of one target engine."""

    group: str | None = None
    members: list[EngineSpec] = field(default_factory=list)
    partner: EngineSpec | None = None
    load: NeighbourLoad | None = None
    peerless: bool = False


class _KeptRoles:
    """Context manager that restores the roles of the engines switched by the sweep."""

    def __init__(
        self,
        cfg: FleetConfig,
        switcher: RoleSwitcher,
        specs: list[EngineSpec],
        launches: dict[str, dict],
        key: EngineKey,
    ) -> None:
        self.cfg = cfg
        self.key = key
        self.switcher = switcher
        self.launches = {spec.url: launches.get(spec.iid) for spec in specs}
        self.roles: dict[str, tuple[Role, Any]] = {}
        self.switched: set[str] = set()
        self.error: str | None = None

    def control(self) -> httpx.AsyncClient:
        """HTTP client for role control requests."""
        return self.key.client(timeout=self.cfg.health_timeout_s)

    async def __aenter__(self) -> _KeptRoles:
        if self.switcher.engine_held and self.launches:
            async with self.control() as control:
                self.roles = await current_roles(self.switcher, control, self.launches)
            if unread := sorted(set(self.launches) - set(self.roles)):
                print(f"role unreadable, not restored: {', '.join(unread)}", file=sys.stderr)
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        roles = {base: role for base, role in self.roles.items() if base in self.switched}
        if not roles:
            return
        try:
            async with self.control() as control:
                await restore_roles(self.switcher, control, roles)
        except (httpx.HTTPError, ValueError) as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            print(f"role restore failed: {self.error}", file=sys.stderr)
