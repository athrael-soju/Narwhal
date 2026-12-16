"""Handoff document of the router state: snapshot, signature, validation, storage and restore."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import threading
import time
import uuid
from collections import Counter
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..config.loading import read_engine_spec
from ..config.serialization import engine_row
from ..contracts import CONTRACTS, HANDOFF, current, validate_document, versioned
from ..engines.builds import EngineBuilds, fixed_change
from ..profiling.membership import engine_set_problem
from ..profiling.store import ProfileStore
from ..types import Role
from .control_token import signature_matches

if TYPE_CHECKING:
    from ..serving.router.membership import Membership
    from ..serving.router.routing import NarwhalRouter


log = logging.getLogger("narwhal.state")

HANDOFF_COUNTERS = (
    "offered",
    "unsized_offered",
    "served",
    "slo_met",
    "expired",
    "invalid_requests",
    "failed",
    "refused",
    "rejected",
    "cancelled",
)


@dataclass
class HandoffReport:
    """Result of applying a handoff: whether it applied, the reason and the state restored."""

    applied: bool
    why: str = ""
    gap_s: float | None = None
    run: str = ""
    roles_applied: int = 0
    ejected: list[str] = field(default_factory=list)
    served: int = 0
    failed: int = 0
    unserved: int = 0
    epoch: int = 0
    membership_adopted: bool = False
    holder: str = ""


def snapshot(router: NarwhalRouter, nonce: str | None = None) -> dict[str, Any]:
    """Handoff document of the current router state, with the nonce of the request it answers."""
    controller = router.controller
    out = {
        "at": time.time(),
        "nonce": nonce,
        "run": router.journal.run,
        "model": router.cfg.model,
        "epoch": int(router.lease_epoch),
        "holder": str(router.lease_holder),
        "engines": sorted(router.membership.ids),
        "membership": {
            "generation": router.membership.generation,
            "engines": [engine_row(spec) for spec in router.membership],
        },
        "roles": {iid: i.role.value for iid, i in router.monitor.instances.items()},
        "ejected": sorted(router.scheduler.ejected),
        "inference_sources": {
            iid: sorted(router.verifier.sources.get(iid, {""}))
            for iid in sorted(router.scheduler.inference_suspects)
        },
        "counters": _totals(router),
        "outcome_reasons": {
            terminal: dict(counts) for terminal, counts in router.outcome_reasons.items()
        },
        "lifecycle": router.lifecycle.handoff(),
        "builds": router.builds.handoff(),
        "demand_risk": (controller.safety.risk_handoff() if controller is not None else None),
    }
    return versioned(HANDOFF, out)


SIGNATURE_HEADER = "X-Narwhal-Handoff-Signature"
NONCE_HEADER = "X-Narwhal-Handoff-Nonce"
NONCE_BYTES = 16
NONCE = re.compile(r"[0-9a-f]{32}")
# The only version a standby of an earlier release reads. It is signed over no nonce.
NO_NONCE_VERSION = 2


def new_nonce() -> str:
    """Unpredictable nonce, drawn anew for each handoff request."""
    return secrets.token_hex(NONCE_BYTES)


def answer(router: NarwhalRouter, nonce: str | None) -> dict[str, Any]:
    """Handoff that answers a request: the current version with its nonce, version 2 without."""
    doc = snapshot(router, nonce)
    if nonce is None:
        doc["schema_version"] = NO_NONCE_VERSION
    return doc


class HandoffRefused(ValueError):
    """Handoff rejected by the standby."""

    pass


class HandoffIncompatible(HandoffRefused):
    """Handoff written in a schema version that this router cannot read."""

    pass


def incompatibility(doc: dict[str, Any]) -> str:
    """Reason the schema version of a handoff is unreadable, or an empty string."""
    spec = CONTRACTS[HANDOFF]
    version = doc.get("schema_version")
    if (
        doc.get("schema") != spec.schema
        or not isinstance(version, int)
        or isinstance(version, bool)
        or version in spec.reads()
    ):
        return ""
    release = "an earlier" if version < current(HANDOFF) else "a later"
    readable = " or ".join(str(number) for number in spec.reads())
    return (
        f"incompatible handoff version: the primary writes version {version} and this router "
        f"reads version {readable}, so the primary runs {release} release; upgrade both "
        "routers together by stopping both and starting both on the same release"
    )


def _signed(doc: dict[str, Any], body: bytes) -> bytes:
    """Bytes covered by the handoff signature: from version 3 on, they include the nonce."""
    fields = [HANDOFF, doc.get("epoch"), doc.get("holder"), doc.get("at")]
    if doc.get("schema_version") != NO_NONCE_VERSION:
        fields.append(doc.get("nonce"))
    return json.dumps(fields).encode() + b"\n" + body


def sign(doc: dict[str, Any], body: bytes, token: str) -> str:
    """HMAC-SHA256 signature of a handoff body under the control token."""
    if not token:
        raise HandoffRefused("no control token to sign the handoff with")
    digest = hmac.new(token.encode(), _signed(doc, body), hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verified(body: bytes, signature: str | None, token: str, nonce: str) -> dict[str, Any]:
    """Handoff document of the signed answer to the request with this nonce, refused otherwise."""
    try:
        doc = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HandoffRefused(f"handoff is not JSON: {exc}") from exc
    if not isinstance(doc, dict):
        raise HandoffRefused("handoff is not an object")
    if problem := incompatibility(doc):
        raise HandoffIncompatible(problem)
    if not signature_matches(signature, sign(doc, body, token)):
        raise HandoffRefused("handoff signature does not match the control token")
    doc = validate(doc)
    if problem := _replay(doc, nonce):
        raise HandoffRefused(problem)
    return doc


def _replay(doc: dict[str, Any], nonce: str) -> str:
    """Reason a signed handoff does not answer the request with this nonce, or an empty string."""
    if doc["schema_version"] != NO_NONCE_VERSION:
        given = doc.get("nonce")
        if isinstance(given, str) and hmac.compare_digest(given.encode(), nonce.encode()):
            return ""
        return "handoff is not signed over the nonce of this request: a replay"
    if "nonce" in doc:
        # Every handoff that a primary of this release builds has the field, and it answers a
        # request with a nonce in the current version.
        return (
            f"handoff version {NO_NONCE_VERSION} from a primary that signs over a nonce: a "
            f"replay, or {NONCE_HEADER} did not reach the primary"
        )
    return ""


def earlier_release(doc: dict[str, Any]) -> bool:
    """Whether a handoff comes from a primary of an earlier release, which signs over no nonce."""
    return doc.get("schema_version") == NO_NONCE_VERSION and "nonce" not in doc


def validate(doc: Any) -> dict[str, Any]:
    """Handoff document, checked against its schema and field rules."""
    validate_document(doc, HANDOFF)
    epoch = doc.get("epoch", 0)
    holder = doc.get("holder", "")
    if not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < 0:
        raise ValueError("handoff epoch must be a nonnegative integer")
    if not isinstance(holder, str):
        raise ValueError("handoff holder must be a string")
    nonce = doc.get("nonce")
    if nonce is not None and not (isinstance(nonce, str) and NONCE.fullmatch(nonce)):
        raise ValueError("handoff nonce must be null or 32 lowercase hexadecimal digits")
    membership = doc.get("membership")
    if membership is not None:
        _validate_membership(membership)
    if doc.get("builds") is not None:
        EngineBuilds.restore(doc["builds"])
    lifecycle = doc.get("lifecycle")
    if not isinstance(lifecycle, dict):
        raise ValueError("handoff requires lifecycle state")
    if not isinstance(lifecycle.get("records"), list):
        raise ValueError("handoff lifecycle records must be a list")
    if any(
        not isinstance(row, dict) or not isinstance(row.get("iid"), str)
        for row in lifecycle["records"]
    ):
        raise ValueError("handoff lifecycle records must name engines")
    if not isinstance(lifecycle.get("wave_id", ""), str):
        raise ValueError("handoff lifecycle wave_id must be a string")
    if lifecycle.get("engine_restart_policy") not in ("individual", "whole_wave"):
        raise ValueError("handoff lifecycle engine_restart_policy is invalid")
    starts = lifecycle.get("process_starts")
    if not isinstance(starts, dict) or any(
        iid not in doc.get("engines", [])
        or isinstance(start, bool)
        or not isinstance(start, int | float)
        or not math.isfinite(start)
        or start <= 0
        for iid, start in starts.items()
    ):
        raise ValueError("handoff process_starts must map configured engines to positive times")
    sources = doc.get("inference_sources", {})
    engines = doc.get("engines", [])
    if not isinstance(sources, dict) or any(
        iid not in engines
        or not isinstance(peers, list)
        or not peers
        or any(not isinstance(peer, str) or (peer and peer not in engines) for peer in peers)
        for iid, peers in sources.items()
    ):
        raise ValueError("handoff inference_sources must name configured engines and peers")
    risk = doc.get("demand_risk")
    if risk is not None:
        if not isinstance(risk, dict):
            raise ValueError("handoff demand_risk must be an object or null")
        kind = risk.get("kind")
        if not isinstance(kind, str):
            raise ValueError("handoff demand_risk.kind must be a string")
        age_s = risk.get("age_s", 0.0)
        if (
            isinstance(age_s, bool)
            or not isinstance(age_s, (int, float))
            or not math.isfinite(age_s)
            or age_s < 0
        ):
            raise ValueError("handoff demand_risk.age_s must be a nonnegative number")
        events = risk.get("events")
        if not isinstance(events, dict):
            raise ValueError("handoff demand_risk.events must be an object")
        for name, value in events.items():
            if not isinstance(name, str):
                raise ValueError("handoff demand_risk.events keys must be strings")
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError("handoff demand_risk.events values must be nonnegative integers")
    return dict(doc)


def _validate_membership(membership: Any) -> None:
    if not isinstance(membership, dict) or not {"generation", "engines"} <= set(membership):
        raise ValueError("handoff membership must hold generation and engines")
    generation = membership["generation"]
    if not isinstance(generation, int) or isinstance(generation, bool) or generation < 0:
        raise ValueError("handoff membership generation must be a nonnegative integer")
    rows = membership["engines"]
    if not isinstance(rows, list):
        raise ValueError("handoff membership engines must be a list")
    ids = []
    for index, row in enumerate(rows):
        label = f"handoff membership engines[{index}]"
        ids.append(read_engine_spec(row, label, strict=False).iid)
    if len(set(ids)) != len(ids):
        raise ValueError("handoff membership names an engine twice")


def membership_of(doc: dict[str, Any]) -> Membership | None:
    """Engine membership saved in a handoff, or None when the handoff holds none."""
    from ..serving.router.membership import Membership

    saved = doc.get("membership")
    if saved is None:
        return None
    return Membership(
        saved["generation"],
        tuple(read_engine_spec(row, strict=False) for row in saved["engines"]),
    )


def _merged(router: NarwhalRouter, saved: Membership) -> Membership:
    """Saved membership with this router's own entry for each engine that it already serves."""
    from ..serving.router.membership import Membership

    current = router.membership
    specs = []
    for spec in saved:
        if spec.iid in current:
            own = current.spec(spec.iid)
            if own != spec:
                log.warning(
                    "handoff membership: %s keeps this router's engine entry, not the saved one",
                    spec.iid,
                )
            specs.append(own)
        else:
            specs.append(spec)
    return Membership(saved.generation, tuple(specs))


def _adoption_problem(router: NarwhalRouter, saved: Membership) -> tuple[str, ProfileStore | None]:
    """Reason this router cannot adopt a saved membership, with the profile store when it can."""
    current = router.membership
    if saved.generation < current.generation:
        return (
            f"handoff membership generation {saved.generation} precedes this router's "
            f"generation {current.generation}",
            None,
        )
    changed = {
        spec.iid
        for spec in (*current, *saved)
        if (spec.iid not in current or spec.iid not in saved)
        or current.spec(spec.iid) != saved.spec(spec.iid)
    }
    shared = sorted(
        iid
        for iid in changed
        if (iid in current and current.spec(iid).shared_device is not None)
        or (iid in saved and saved.spec(iid).shared_device is not None)
    )
    if shared:
        return f"handoff membership changes shared-device engines {', '.join(shared)}", None
    try:
        store = ProfileStore(router.cfg.profiles_path)
    except (OSError, ValueError) as exc:
        return f"profile store {router.cfg.profiles_path} is unreadable: {exc}", None
    problem = engine_set_problem(store, saved.ids, "saved", exact=False)
    if problem:
        return f"handoff membership lacks profiles: {problem}", None
    return "", store


class HandoffWriter:
    """Handoff file writer that drops a write older than the last one written."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._issued = 0
        self._written = 0

    def take(self) -> int:
        """Next sequence number for a write."""
        self._issued += 1
        return self._issued

    def write(self, sequence: int, doc: dict[str, Any]) -> None:
        """Write a handoff unless a later one is already on disk."""
        with self._lock:
            if sequence <= self._written:
                return
            write(self.path, doc)
            self._written = sequence


def writer(router: NarwhalRouter) -> HandoffWriter:
    """Handoff writer of the router for its state path."""
    found = getattr(router, "handoff_writer", None)
    if found is None or found.path != router.cfg.state_path:
        found = HandoffWriter(router.cfg.state_path)
        router.handoff_writer = found
    return found


def save(router: NarwhalRouter, doc: dict[str, Any]) -> None:
    """Write a handoff document to the state path of the router."""
    handoffs = writer(router)
    handoffs.write(handoffs.take(), doc)


async def publish(router: NarwhalRouter, doc: dict[str, Any] | None = None) -> None:
    """Write the current handoff off the event loop, and finish the write even when cancelled."""
    handoffs = writer(router)
    sequence = handoffs.take()
    written = asyncio.ensure_future(
        asyncio.to_thread(handoffs.write, sequence, snapshot(router) if doc is None else doc)
    )
    try:
        await asyncio.shield(written)
    except asyncio.CancelledError:
        await asyncio.wait([written])
        if not written.cancelled() and written.exception() is not None:
            log.warning("handoff write to %s failed: %s", handoffs.path, written.exception())
        raise


def persist(router: NarwhalRouter) -> None:
    """Save the current handoff and log a failed write."""
    try:
        save(router, snapshot(router))
    except OSError as exc:
        log.warning("handoff write to %s failed: %s", router.cfg.state_path, exc)


def write(path: Path, doc: dict[str, Any]) -> None:
    """Validate a handoff and write it to disk atomically."""
    validate(doc)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w") as handle:
            handle.write(json.dumps(doc) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        with suppress(FileNotFoundError):
            tmp.unlink()


def load(path: Path) -> dict[str, Any] | None:
    """Handoff document at a path, or None when the file is missing or unreadable."""
    try:
        doc = json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return validate(doc)


def _totals(router: NarwhalRouter) -> dict[str, int]:
    return {
        **{name: getattr(router, name) for name in HANDOFF_COUNTERS},
        "unserved": router.scheduler.unserved,
    }


def _restore_reasons(router: NarwhalRouter, saved: Any) -> None:
    """Restore the outcome reason counts and count the remainder as unclassified."""
    for terminal, counts in router.outcome_reasons.items():
        counts.clear()
        entries = saved.get(terminal) if isinstance(saved, dict) else None
        if isinstance(entries, dict):
            counts.update(
                {
                    str(reason): count
                    for reason, count in entries.items()
                    if isinstance(count, int) and not isinstance(count, bool) and count > 0
                }
            )
        missing = getattr(router, terminal) - sum(counts.values())
        if missing > 0:
            counts["unclassified"] += missing


def _adopt_builds(router: NarwhalRouter, raw: Any) -> None:
    """Adopt saved engine builds whose origin or current build matches the fleet file's contract."""
    if raw is None:
        return
    saved = EngineBuilds.restore(raw)
    origin = router.builds.origin
    if origin not in (saved.origin, saved.current and saved.current.fingerprint()):
        log.info("handoff engine builds dropped: the fleet file sets another engine_contract")
        return
    fleet = router.cfg.engine_contract
    for build in (saved.current, saved.next):
        if fleet is not None and build is not None and (change := fixed_change(fleet, build)):
            log.info("handoff engine builds dropped: %s", change)
            return
    if saved.next is not None and (router.standby_peer or router.lease is not None):
        log.warning(
            "handoff next engine build dropped: a router with a lease or a standby peer accepts "
            "only the current build"
        )
        saved.withdraw()
    saved.origin = origin
    router.builds = saved
    router.cfg.engine_contract = saved.current
    router.sync_builds()


def apply(router: NarwhalRouter, doc: dict[str, Any] | None) -> HandoffReport:
    """Restore the router state saved in a handoff and report what was applied."""
    now_wall = time.time()
    if doc is None:
        return HandoffReport(applied=False, why="no handoff file")
    doc = validate(doc)
    declared = sorted(doc.get("engines") or [])
    saved = membership_of(doc)
    if saved is not None and saved.generation == 0:
        saved = None
    if saved is not None:
        saved = _merged(router, saved)
    store: ProfileStore | None = None
    if saved is None:
        actual = sorted(router.membership.ids)
        if declared != actual:
            return HandoffReport(
                applied=False, why=f"handoff names {declared}, this fleet is {actual}"
            )
    else:
        actual = declared
        if sorted(saved.ids) != declared:
            return HandoffReport(
                applied=False, why=f"handoff membership differs from its engine list {declared}"
            )
        why, store = _adoption_problem(router, saved)
        if why:
            return HandoffReport(applied=False, why=why)
    lifecycle = doc.get("lifecycle") or {}
    if lifecycle["engine_restart_policy"] != router.cfg.engine_restart_policy:
        return HandoffReport(applied=False, why="handoff engine restart policy mismatch")
    if router.cfg.engine_contract is not None:
        held = {row["iid"] for row in lifecycle.get("records", []) if row.get("state") != "active"}
        eligible = set(actual) - set(doc.get("ejected", [])) - held
        if not eligible.issubset(lifecycle.get("process_starts", {})):
            return HandoffReport(
                applied=False, why="handoff lacks an available engine's process identity"
            )
    adopted = saved is not None and store is not None
    _adopt_builds(router, doc.get("builds"))
    if saved is not None and store is not None:
        router.adopt_membership(saved)
        router.profiles.adopt(store)
    gap_s = max(0.0, now_wall - float(doc.get("at", now_wall)))
    roles = doc.get("roles") or {}
    applied = 0
    pinned: frozenset[str] = router.scheduler.pinned
    for iid, name in roles.items():
        if iid in pinned:
            continue
        try:
            router.monitor.instances[iid].role = Role(name)
            applied += 1
        except (KeyError, ValueError):
            continue

    now = router._clock()
    ejected = [iid for iid in doc.get("ejected", []) if iid in router.membership]
    for iid in ejected:
        router.scheduler.ejected[iid] = now - 1e9
    for iid, peers in doc.get("inference_sources", {}).items():
        router.scheduler.inference_suspects.add(iid)
        router.verifier.sources[iid] = set(peers)
        if iid not in router.scheduler.ejected and router.scheduler.role_covered_without(iid):
            router.scheduler.ejected[iid] = now - 1e9
            ejected.append(iid)
    router.scheduler.refresh_floor_state()

    before = _totals(router)
    reasons_before = {
        terminal: Counter(counts) for terminal, counts in router.outcome_reasons.items()
    }
    counters = doc.get("counters") or {}
    for name in HANDOFF_COUNTERS:
        setattr(router, name, int(counters.get(name, 0)))
    router.scheduler.unserved = int(counters.get("unserved", 0))
    _restore_reasons(router, doc.get("outcome_reasons"))
    router.adopted.add(before, _totals(router), reasons_before, router.outcome_reasons)
    router.lifecycle.restore(doc.get("lifecycle"))
    controller = router.controller
    risk = doc.get("demand_risk")
    if controller is not None and isinstance(risk, dict):
        events = {str(name): int(count) for name, count in risk.get("events", {}).items()}
        if controller.safety.restore_risk(
            kind=str(risk["kind"]), age_s=float(risk.get("age_s", 0.0)), events=events
        ):
            router.adopted.risk_events.update(events)

    report = HandoffReport(
        applied=True,
        gap_s=gap_s,
        run=str(doc.get("run", "")),
        roles_applied=applied,
        ejected=ejected,
        served=router.served,
        failed=router.failed,
        unserved=router.scheduler.unserved,
        epoch=int(doc.get("epoch", 0)),
        holder=str(doc.get("holder", "")),
        membership_adopted=adopted,
    )
    log.info(
        "handoff applied: gap %.2fs from run %s; %d roles, %d ejected; "
        "counters served=%d failed=%d unserved=%d",
        report.gap_s,
        report.run,
        report.roles_applied,
        len(report.ejected),
        report.served,
        report.failed,
        report.unserved,
    )
    return report
