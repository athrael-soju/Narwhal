"""Preflight gates for engine reachability, calibration, contract, model, pace and tokenization."""

from __future__ import annotations

import asyncio
import contextlib
import math
from urllib.parse import urlsplit

import httpx

from ...backends import load as load_backend
from ...config import EngineSpec, FleetConfig
from ...engines.attestation import (
    attested_launch,
    fetch_spec_identity,
    model_disagreement,
    model_identity,
    verify_attestation,
)
from ...engines.client import EngineClient, EngineError
from ...engines.engine_key import EngineKey
from ...engines.validation import can_consume, can_produce
from ...profiling.calibration import CalibrationCheck, verify_calibration
from ...profiling.probe.engine import engine_context_limit, make_prompt
from ...profiling.probe.pairing import paired_transport
from ...profiling.store import ProfileStore
from ...types import Role
from .report import Report

PROBE_PROMPT = "benchmark " * 64


async def colocated_restart_risk(
    cfg: FleetConfig, transport: httpx.AsyncBaseTransport | None = None
) -> str:
    """Warning for engines that need a whole-wave restart after a crash, or an empty string."""
    contract = cfg.engine_contract
    if cfg.engine_restart_policy != "individual" or contract is None or not contract.connector:
        return ""
    if not load_backend(cfg.backend).fabric.release_after_s:
        return ""
    hosts: dict[str, list[EngineSpec]] = {}
    for spec in cfg.engines:
        hosts.setdefault(urlsplit(spec.url).hostname or "", []).append(spec)
    shared = [spec for specs in hosts.values() if len(specs) > 1 for spec in specs]
    released: dict[str, bool] = {}
    async with httpx.AsyncClient(timeout=cfg.health_timeout_s, transport=transport) as client:
        for spec in shared:
            release = None
            if spec.attestation_url:
                with contextlib.suppress(httpx.HTTPError, ValueError, AttributeError):
                    response = await client.get(spec.attestation_url)
                    response.raise_for_status()
                    release = response.json().get("launch", {}).get("peer_release")
            released[spec.iid] = release is True
    unreleased: set[str] = set()
    unprobed: set[str] = set()
    for specs in hosts.values():
        for stopped in specs:
            if len(specs) < 2 or not can_produce(stopped):
                continue
            for peer in specs:
                if peer is stopped or not can_consume(peer):
                    continue
                if not released[peer.iid]:
                    unreleased.add(stopped.iid)
                if not any(
                    can_produce(other) and other.iid not in (stopped.iid, peer.iid)
                    for other in cfg.engines
                ):
                    unprobed.add(stopped.iid)
    causes = [
        f"{', '.join(sorted(iids))} {cause}"
        for iids, cause in (
            (unreleased, "share a host with a KV consumer without attested peer release"),
            (unprobed, "share a host with a KV consumer that has no other producer to probe"),
        )
        if iids
    ]
    if not causes:
        return ""
    return (
        f"engines {'; '.join(causes)}; that peer keeps a stopped engine's GPU memory mapped, "
        "so recover a crashed engine with a whole-wave restart"
    )


async def gate_reach(cfg: FleetConfig, client: EngineClient, rep: Report) -> set[str]:
    """Check the health route of each engine and return the engines that answer."""
    print("reach")
    live: set[str] = set()
    for spec in cfg.engines:
        if await client.healthy(spec.url):
            rep.ok(f"{spec.iid} /health")
            live.add(spec.iid)
        else:
            rep.fail(f"{spec.iid} /health did not answer 200")
    return live


async def gate_calibration(
    cfg: FleetConfig,
    rep: Report,
    transport: httpx.AsyncBaseTransport | None = None,
    *,
    key: EngineKey | None = None,
) -> CalibrationCheck:
    """Check the first-token calibration evidence of the fleet and return the result."""
    print("calibration")
    check = await verify_calibration(
        cfg, transport=transport, key=key or EngineKey(cfg, transport=transport)
    )
    if check.status == "uncalibrated":
        rep.warn(
            "first-token deadline has no calibration evidence; run "
            "narwhal-check --calibrate-first-token and set "
            "engine.first_token_calibration_path"
        )
    elif check.status == "rejected":
        for problem in check.problems:
            rep.fail(problem)
    else:
        rep.ok(check.summary(cfg.first_token_timeout_s))
    rep.calibration = {**check.view(), "path": None if check.path is None else str(check.path)}
    return check


async def gate_contract(
    cfg: FleetConfig,
    live: set[str],
    rep: Report,
    transport: httpx.AsyncBaseTransport | None = None,
    *,
    key: EngineKey | None = None,
) -> set[str]:
    """Check each live engine against the engine contract and return the engines that fail."""
    print("contract")
    key = key or EngineKey(cfg, transport=transport)
    backend = load_backend(cfg.backend)
    label = backend.label
    declared = cfg.engine_contract
    if declared is None:
        rep.skip(f"no engine_contract declared; checking live {label} versions only")
    else:
        rep.ok(f"declared engine contract {declared.fingerprint()}")
        missing = cfg.contract_missing()
        if missing:
            rep.skip(f"contract {declared.fingerprint()} undeclared: {', '.join(missing)}")

    observed: dict[str, str] = {}
    unsafe: set[str] = set()
    models: dict[str, dict] = {}
    async with httpx.AsyncClient(
        timeout=cfg.health_timeout_s, transport=transport, event_hooks=key.hooks()
    ) as client:
        for spec in cfg.engines:
            if spec.iid not in live:
                rep.skip(f"{spec.iid} contract: unreachable")
                continue
            try:
                if declared is None:
                    version = await backend.identity.version(client, spec.url, key.headers)
                    identity = None
                else:
                    identity = await fetch_spec_identity(
                        cfg, spec, transport=transport, event_hooks=key.hooks()
                    )
                    version = identity.version
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                subject = "identity" if declared is not None else "version"
                message = f"{spec.iid} {label} {subject} unreadable: {type(exc).__name__}"
                if declared is not None:
                    rep.fail(message)
                    unsafe.add(spec.iid)
                else:
                    rep.skip(message)
                continue
            observed[spec.iid] = version
            rep.ok(f"{spec.iid} {label} {version}")
            if declared is not None and version != declared.engine_version:
                rep.fail(
                    f"{spec.iid} {label} {version}, expected {declared.engine_version} "
                    f"from contract {declared.fingerprint()}"
                )
                unsafe.add(spec.iid)
                continue
            if declared is None or identity is None:
                continue
            if not spec.attestation_url:
                rep.fail(f"{spec.iid} has no attestation_url")
                unsafe.add(spec.iid)
                continue
            try:
                attestation = await client.get(spec.attestation_url)
                attestation.raise_for_status()
                payload = attestation.json()
            except (httpx.HTTPError, ValueError, TypeError) as exc:
                rep.fail(f"{spec.iid} attestation unreadable: {type(exc).__name__}")
                unsafe.add(spec.iid)
                continue
            failures = verify_attestation(payload, declared, identity)
            if failures:
                rep.fail(f"{spec.iid} attestation: {'; '.join(failures)}")
                unsafe.add(spec.iid)
            else:
                rep.ok(
                    f"{spec.iid} contract {declared.fingerprint()} attested for process "
                    f"{identity.process_start_time_seconds:.6f}"
                )
                models[spec.iid] = model_identity(attested_launch(payload))

    versions = set(observed.values())
    if len(versions) > 1:
        version_detail = ", ".join(f"{iid}={version}" for iid, version in sorted(observed.items()))
        rep.fail(f"mixed {label} versions before KV transfer: {version_detail}")
        unsafe.update(observed)
    if disagreement := model_disagreement(models):
        rep.fail(f"engines attest different model files before KV transfer: {disagreement}")
        unsafe.update(models)
    return unsafe


async def gate_model(
    cfg: FleetConfig,
    live: set[str],
    rep: Report,
    transport: httpx.AsyncBaseTransport | None = None,
    *,
    key: EngineKey | None = None,
) -> set[str]:
    """Check that each live engine serves the fleet model and return the engines that do not."""
    print("model")
    incompatible: set[str] = set()
    key = key or EngineKey(cfg, transport=transport)
    async with key.client(timeout=15.0, transport=transport) as c:
        for spec in cfg.engines:
            if spec.iid not in live:
                rep.skip(f"{spec.iid} model: unreachable")
                continue
            try:
                r = await c.get(f"{spec.url}/v1/models")
                names = [m["id"] for m in r.json().get("data", [])]
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                rep.fail(f"{spec.iid} /v1/models unreadable: {type(exc).__name__}")
                incompatible.add(spec.iid)
                continue
            if cfg.model in names:
                rep.ok(f"{spec.iid} serves {cfg.model}")
            else:
                rep.fail(f"{spec.iid} serves {names}; expected {cfg.model}")
                incompatible.add(spec.iid)
    return incompatible


PACE_PROMPT = "benchmark " * 4096


def _pace_peer(
    spec: EngineSpec, engines: list[EngineSpec], live: set[str], *, fixed_roles: bool
) -> EngineSpec | None:
    """Live engine that receives the KV of a pace probe sent to an engine."""
    if fixed_roles and not can_produce(spec):
        return None
    peers = [
        peer
        for peer in engines
        if peer.iid != spec.iid
        and peer.iid in live
        and (not fixed_roles or (peer.pin and peer.role is Role.DECODE))
    ]
    return peers[0] if peers else None


async def gate_pace(
    cfg: FleetConfig,
    live: set[str],
    rep: Report,
    store: ProfileStore | None = None,
    tolerance: float = 1.5,
    repeats: int = 2,
    transport: httpx.AsyncBaseTransport | None = None,
    *,
    key: EngineKey | None = None,
) -> set[str]:
    """Time a prefill on each live engine and return the engines that are too slow."""
    print("pace")
    key = key or EngineKey(cfg, transport=transport)
    backend = load_backend(cfg.backend)
    dialect = backend.dialect
    kv = backend.connector(cfg.connector)
    switcher = backend.role_switcher(cfg.connector)
    pairing, launches = await paired_transport(
        lambda: key.transport(transport or httpx.AsyncHTTPTransport()),
        kv,
        dialect,
        [spec for spec in cfg.engines if spec.iid in live],
        timeout_s=cfg.health_timeout_s,
    )
    base_body = {
        "model": cfg.model,
        "prompt": PACE_PROMPT,
        "max_tokens": 1,
        "temperature": 0.0,
        "stream": False,
    }
    times: dict[str, float] = {}
    lens: dict[str, int] = {}
    failed_probes: set[str] = set()
    async with httpx.AsyncClient(
        timeout=cfg.prefill_timeout_s,
        transport=pairing or transport,
        headers=key.headers,
        event_hooks=None if pairing is not None else key.hooks(),
    ) as c:
        for spec in cfg.engines:
            if spec.iid not in live:
                rep.skip(f"{spec.iid} pace: unreachable")
                continue
            if pairing is not None:
                peer = _pace_peer(spec, cfg.engines, live, fixed_roles=not switcher.engine_held)
                if peer is None:
                    rep.skip(f"{spec.iid} pace: no live {backend.label} decode peer")
                    continue
                if switcher.engine_held:
                    await switcher.place(
                        c,
                        (spec.url, launches.get(spec.iid)),
                        (peer.url, launches.get(peer.iid)),
                    )
                pairing.pair(spec.url, Role.PREFILL, peer.url, launches.get(spec.iid))
            body = base_body.copy()
            best = None
            for _ in range(repeats):
                start = asyncio.get_event_loop().time()
                try:
                    r = await c.post(
                        f"{spec.url}/v1/completions", json={**body, **dialect.cold_probe_extras()}
                    )
                except httpx.HTTPError as exc:
                    rep.fail(f"{spec.iid} pace probe: {type(exc).__name__}")
                    failed_probes.add(spec.iid)
                    best = None
                    break
                if r.status_code == 400 and body["prompt"] == PACE_PROMPT:
                    try:
                        limit = await engine_context_limit(
                            c, spec.url, cfg.model, dialect, launch=launches.get(spec.iid)
                        )
                        if limit < 2:
                            raise ValueError(f"engine context limit {limit} leaves no output token")
                        prompt, count = await make_prompt(
                            c, spec.url, cfg.model, min(4096, limit - 1), dialect
                        )
                        if count + 1 > limit:
                            raise ValueError(
                                f"pace prompt {count} plus one output exceeds context {limit}"
                            )
                        body["prompt"] = prompt
                        start = asyncio.get_event_loop().time()
                        r = await c.post(
                            f"{spec.url}/v1/completions",
                            json={**body, **dialect.cold_probe_extras()},
                        )
                    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
                        rep.fail(f"{spec.iid} pace probe: 400; context adaptation failed: {exc}")
                        failed_probes.add(spec.iid)
                        best = None
                        break
                elapsed = asyncio.get_event_loop().time() - start
                if r.status_code != 200:
                    rep.fail(f"{spec.iid} pace probe: {r.status_code}")
                    failed_probes.add(spec.iid)
                    best = None
                    break
                if best is None or elapsed < best:
                    best = elapsed
                    lens.pop(spec.iid, None)
                    with contextlib.suppress(ValueError, KeyError, TypeError):
                        count = r.json()["usage"]["prompt_tokens"]
                        if isinstance(count, int) and not isinstance(count, bool) and count > 0:
                            lens[spec.iid] = count
            if best is not None:
                times[spec.iid] = best

    slow: set[str] = set(failed_probes)
    if len(times) >= 3:
        ordered = sorted(times.values())
        median = ordered[len(ordered) // 2]
        for iid, t in sorted(times.items()):
            if t > tolerance * median:
                slow.add(iid)
                rep.fail(
                    f"{iid} pace: {t:.2f}s against a fleet median of {median:.2f}s "
                    f"(> {tolerance:g}x) - throttle or degradation exceeds observed fleet pace"
                )
            else:
                rep.ok(f"{iid} pace {t:.2f}s (median {median:.2f}s)")

    profiled: set[str] = set()
    if store is not None and len(store):
        for iid, t in sorted(times.items()):
            profile = store.get(iid)
            if profile is None:
                continue
            if iid not in lens:
                slow.add(iid)
                rep.fail(f"{iid} pace: profile comparison requires exact usage.prompt_tokens")
                continue
            want = profile.prefill_time(lens[iid])
            if not math.isfinite(want) or want <= 0:
                slow.add(iid)
                rep.fail(f"{iid} pace: profile prediction must be positive and finite")
                continue
            profiled.add(iid)
            if t > tolerance * want:
                slow.add(iid)
                rep.fail(
                    f"{iid} pace: {t:.2f}s against its own profile's {want:.2f}s "
                    f"(> {tolerance:g}x) - the fit no longer describes this engine"
                )
            else:
                rep.ok(f"{iid} pace {t:.2f}s (own profile {want:.2f}s)")
    if 0 < len(times) < 3 and (missing := set(times) - profiled):
        rep.skip(
            "pace needs 3 engines or individual profiles with exact prompt lengths; "
            f"missing evidence for {', '.join(sorted(missing))}"
        )
    return slow


async def gate_tokenize(
    cfg: FleetConfig, live: set[str], client: EngineClient, rep: Report
) -> None:
    """Check that each live engine returns an exact token count."""
    print("tokenize")
    if not cfg.tokenize:
        rep.skip("tokenize: engine.tokenize is disabled; prefill cost uses the character estimate")
        return
    route = client.dialect.tokenize_path
    body = {"model": cfg.model, "prompt": PROBE_PROMPT}
    for spec in cfg.engines:
        if spec.iid not in live:
            rep.skip(f"{spec.iid} tokenize: unreachable")
            continue
        if route is None:
            rep.skip(
                f"{spec.iid} the {client.dialect.name} dialect has no exact-count route; "
                "prefill cost uses the character estimate"
            )
            continue
        try:
            n = await client.token_count(spec.url, body, cfg.tokenize_timeout_s, strict=True)
        except EngineError as exc:
            rep.fail(f"{spec.iid} {route} exact count failed: {exc.with_reply}")
            continue
        if n:
            rep.ok(f"{spec.iid} {route} -> {n} tokens")
        else:
            rep.fail(f"{spec.iid} {route} returned no count")
