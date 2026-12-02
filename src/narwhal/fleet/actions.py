"""What `narwhal fleet` does at the router that controls a fleet."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Mapping, Sequence
from typing import Any

import httpx

from .routers import STATE_PATH, NoController, RouterClient, refusal

VERBS = ("status", "drain", "readmit", "reset")
LIFECYCLE_PATH = "/narwhal/lifecycle"
DRAIN_PATH = "/narwhal/lifecycle/drain"
READMIT_PATH = "/narwhal/lifecycle/readmit"
MEMBERSHIP_PATH = "/narwhal/engines"
READY_PATH = "/ready"
STANDING_BY = "shadowing"
# Seconds each group of reads may take, within the command's timeout.
READ_SECONDS = 10.0
# Seconds between lifecycle reads while a drain is waited for.
POLL_SECONDS = 1.0
READMITTABLE = ("drained", "blocked")
DRAINED = ("drained", "deadline_exceeded")
# Outcomes, from best to worst: every change made, a difference left, a refusal, a failure.
OK = "ok"
DEGRADED = "degraded"
REFUSED = "refused"
FAILED = "failed"
REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class FleetError(Exception):
    """A read that did not return the state of the fleet."""


def _document(response: httpx.Response) -> dict[str, Any]:
    try:
        document = response.json()
    except ValueError:
        return {}
    return document if isinstance(document, dict) else {}


def router_error(response: httpx.Response, iid: str | None = None) -> str:
    """Return the router's own reason for refusing a request."""
    document = _document(response)
    error = document.get("error")
    if isinstance(error, dict):
        return refusal(response)
    parts = [error] if isinstance(error, str) and error else []
    engines = document.get("engines")
    engine = engines.get(iid) if iid and isinstance(engines, dict) else None
    if isinstance(engine, dict):
        if engine.get("error"):
            parts.append(str(engine["error"]))
        if engine.get("checks"):
            parts.append("passed checks: " + ", ".join(map(str, engine["checks"])))
    join = document.get("join")
    if isinstance(join, dict) and join.get("failures"):
        parts.append("failed checks: " + ", ".join(map(str, join["failures"])))
    detail = document.get("detail")
    if not parts and detail is not None:
        parts.append(detail if isinstance(detail, str) else json.dumps(detail)[:500])
    return "; ".join(parts) or f"HTTP {response.status_code}"


async def _read(client: RouterClient, path: str, deadline: float) -> dict[str, Any]:
    """GET `path` from the router that controls the fleet, or raise `FleetError`."""
    try:
        response = await client.read(path, deadline)
    except httpx.HTTPError as error:
        raise FleetError(f"no router answered {path}: {type(error).__name__}: {error}") from None
    if response.status_code == 503:
        raise FleetError(f"no router controls the fleet: {refusal(response)}")
    if response.status_code != 200:
        raise FleetError(f"router {client.url} answered {path} with HTTP {response.status_code}")
    document = _document(response)
    if not document:
        raise FleetError(f"router {client.url} answered {path} with no JSON object")
    return document


async def view(client: RouterClient, deadline: float) -> dict[str, Any]:
    """Return the fleet as the router that controls it reports it."""
    state = await _read(client, STATE_PATH, deadline)
    lifecycle = await _read(client, LIFECYCLE_PATH, deadline)
    membership = await _read(client, MEMBERSHIP_PATH, deadline)
    return {"router": client.url, "state": state, "lifecycle": lifecycle, "membership": membership}


def engine_rows(found: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return each member engine with its role, lifecycle state and placement."""
    state, lifecycle = found["state"], found["lifecycle"]
    membership = found["membership"]
    pools = state.get("pools") or {}
    leaving = set(membership.get("leaving") or [])
    rows = []
    for entry in membership.get("engines") or []:
        iid = str(entry.get("iid"))
        record = (lifecycle.get("engines") or {}).get(iid) or {}
        rows.append(
            {
                "engine": iid,
                "role": next(
                    (role for role in ("prefill", "decode") if iid in pools.get(role, [])), None
                )
                or entry.get("role"),
                "state": record.get("state", "active"),
                "accepts_new": bool(record.get("accepts_new", iid not in state.get("ejected", []))),
                "ejected": iid in (state.get("ejected") or []),
                "draining": iid in (state.get("draining") or []),
                "quarantined": iid in (state.get("quarantined") or []),
                "leaving": iid in leaving,
                "error": record.get("error") or None,
                "relaunch": bool(record.get("relaunch")),
            }
        )
    return rows


def differences(
    found: Mapping[str, Any], fleet_engines: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Return each engine that differs from the fleet file."""
    rows = {row["engine"]: row for row in engine_rows(found)}
    configured = [str(entry.get("iid")) for entry in fleet_engines]
    found_rows: list[dict[str, Any]] = []
    for iid in configured:
        row = rows.get(iid)
        if row is None:
            found_rows.append({"engine": iid, "difference": "not_a_member"})
        elif row["state"] != "active":
            found_rows.append(
                {
                    "engine": iid,
                    "difference": row["state"],
                    "error": row["error"],
                    **({"relaunch": True} if row["relaunch"] else {}),
                }
            )
        elif row["ejected"]:
            found_rows.append({"engine": iid, "difference": "ejected", "error": row["error"]})
        elif row["quarantined"]:
            found_rows.append({"engine": iid, "difference": "quarantined", "error": row["error"]})
    found_rows += [
        {"engine": iid, "difference": "not_in_fleet_file"} for iid in rows if iid not in configured
    ]
    return found_rows


def _lease(found: Mapping[str, Any]) -> dict[str, Any]:
    ha = found["state"].get("ha") or {}
    return {"router": found["router"], "epoch": ha.get("epoch"), "holder": ha.get("holder")}


async def status(
    client: RouterClient,
    fleet_engines: Sequence[Mapping[str, Any]] | None,
    *,
    timeout_s: float,
) -> dict[str, Any]:
    """Return the fleet's membership, the lease holder and the readiness of each router."""
    deadline = time.monotonic() + min(timeout_s, READ_SECONDS)
    routers = []
    for url, response in await client.each(READY_PATH, min(timeout_s, READ_SECONDS)):
        body = _document(response) if response is not None else {}
        routers.append(
            {
                "url": url,
                "answered": response is not None,
                "ready": response is not None and response.status_code == 200,
                "control_ready": bool(body.get("control_ready")),
                "reason": body.get("reason") or (None if response is not None else "no answer"),
            }
        )
    document: dict[str, Any] = {"action": "status", "routers": routers}
    try:
        found = await view(client, deadline)
    except FleetError as error:
        return {**document, "router": None, "outcome": FAILED, "error": str(error)}
    rows = engine_rows(found)
    membership = found["membership"]
    document |= {
        "router": found["router"],
        "lease": _lease(found),
        "membership": {"generation": membership.get("generation"), "engines": rows},
        "differences": None if fleet_engines is None else differences(found, fleet_engines),
    }
    holder = next((row for row in routers if row["url"] == found["router"]), None)
    problems = []
    if holder is not None and not holder["ready"]:
        problems.append(
            f"the lease holder {holder['url']} is not ready: {holder['reason'] or 'no reason'}"
        )
    others = [row for row in routers if row is not holder]
    if holder is not None and others and not any(_standing_by(row) for row in others):
        problems.append(
            "no router stands by to take over: "
            + "; ".join(f"{row['url']} is {row['reason'] or 'not shadowing'}" for row in others)
        )
    problem = "; ".join(problems) or None
    degraded = bool(document["differences"]) or problem is not None
    return {**document, "outcome": DEGRADED if degraded else OK, "error": problem}


def _standing_by(router: Mapping[str, Any]) -> bool:
    """Return whether a router that does not hold the lease shadows the holder and can take over."""
    return bool(router["answered"]) and not router["ready"] and router["reason"] == STANDING_BY


def _engine_state(found: Mapping[str, Any] | None, iid: str) -> dict[str, Any] | None:
    if found is None:
        return None
    return next((row for row in engine_rows(found) if row["engine"] == iid), None)


async def _try_view(client: RouterClient, deadline: float) -> dict[str, Any] | None:
    try:
        return await view(client, deadline)
    except FleetError:
        return None


async def _send(
    client: RouterClient,
    method: str,
    path: str,
    body: Mapping[str, Any],
    *,
    timeout_s: float,
    iid: str,
    members: Sequence[str] = (),
) -> dict[str, Any]:
    """Send one action to the router that controls the fleet. Return the record of the change.

    A refusal names the router's reason for `iid`, or for each of `members` when given. A
    refusal that gives each member's reason also maps them under `reasons`.
    """
    change: dict[str, Any] = {"engine": iid, "path": path, "body": dict(body)}
    deadline = time.monotonic() + min(timeout_s, READ_SECONDS)
    try:
        response = await client.act(method, path, deadline, json=dict(body), timeout=timeout_s)
    except NoController as error:
        return {**change, "outcome": FAILED, "router": None, "status": None, "error": str(error)}
    except httpx.HTTPError as error:
        message = f"router {client.url} {path} failed: {type(error).__name__}: {error}"
        return {**change, "outcome": FAILED, "router": client.url, "status": None, "error": message}
    change |= {"router": client.url, "status": response.status_code}
    if response.status_code in (200, 202):
        return {**change, "outcome": OK, "error": None}
    reasons = {member: router_error(response, member) for member in members}
    reason = "; ".join(f"{m}: {r}" for m, r in reasons.items()) or router_error(response, iid)
    router = _document(response).get("router")
    controls = isinstance(router, dict) and router.get("controls_fleet") is True
    if response.status_code == 503 and not controls:
        reason = (
            f"router {client.url} no longer controls the fleet ({reason}); the request was "
            "sent to no other router, so run the command again"
        )
        reasons = {}
    return {
        **change,
        "outcome": REFUSED,
        "error": reason,
        **({"reasons": reasons} if reasons else {}),
    }


def _name_members(change: dict[str, Any], found: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return a refused change for an engine that the fleet does not hold, naming the members."""
    if change["outcome"] != REFUSED or found is None:
        return change
    members = [row["engine"] for row in engine_rows(found)]
    if change["engine"] in members:
        return change
    return {**change, "error": f"{change['error']}; the fleet's engines are {', '.join(members)}"}


def _worst(outcomes: Sequence[str]) -> str:
    order = (OK, DEGRADED, REFUSED, FAILED)
    return max(outcomes, key=order.index, default=OK)


async def drain(
    client: RouterClient,
    engines: Sequence[str],
    *,
    deadline_s: float | None,
    wait: bool,
    timeout_s: float,
) -> dict[str, Any]:
    """Drain each engine with one request of its own, stopping at the first that is not done."""
    read = time.monotonic() + min(timeout_s, READ_SECONDS)
    before = await _try_view(client, read)
    body: dict[str, Any] = {"restart": False}
    if deadline_s is not None:
        body["deadline_s"] = deadline_s
    changes = []
    for iid in engines:
        change = await _send(
            client, "POST", DRAIN_PATH, {"engines": [iid], **body}, timeout_s=timeout_s, iid=iid
        )
        change = _name_members(
            {"action": "drain", **change, "before": _engine_state(before, iid)}, before
        )
        changes.append(change)
        if change["outcome"] != OK:
            break
    changes += [
        {"action": "drain", "engine": iid, "outcome": "not_sent", "error": None}
        for iid in engines[len(changes) :]
    ]
    drained = [c["engine"] for c in changes if c["outcome"] == OK]
    if wait and drained:
        waited = await _wait_drained(client, drained, timeout_s)
        for change in changes:
            last = waited.get(change["engine"])
            if last is None:
                continue
            change["waited"] = last
            if last["state"] == "deadline_exceeded":
                change["outcome"] = DEGRADED
                change["error"] = f"{change['engine']} passed its drain deadline: {last['error']}"
            elif last["state"] != "drained":
                change["outcome"] = FAILED
                change["error"] = (
                    f"{change['engine']} was {last['state'] or 'unread'} after {timeout_s:g} s"
                    + (f": {last['error']}" if last["error"] else "")
                )
    document, _ = await _finish(client, "drain", engines, changes, timeout_s)
    return document


async def _wait_drained(
    client: RouterClient, engines: Sequence[str], timeout_s: float
) -> dict[str, dict[str, Any]]:
    """Read the lifecycle until each engine is drained or past its deadline, or `timeout_s` ends."""
    started = time.monotonic()
    end = started + timeout_s
    last: dict[str, dict[str, Any]] = {}
    while True:
        reason = ""
        try:
            lifecycle = await _read(
                client, LIFECYCLE_PATH, min(end, time.monotonic() + READ_SECONDS)
            )
        except FleetError as error:
            lifecycle, reason = {}, str(error)
        for iid in engines:
            record = (lifecycle.get("engines") or {}).get(iid) or {}
            last[iid] = {
                "state": record.get("state"),
                "waited_s": round(time.monotonic() - started, 3),
                "error": record.get("error") or reason or None,
            }
        if all(last[iid]["state"] in DRAINED for iid in engines) or time.monotonic() >= end:
            return last
        await asyncio.sleep(min(POLL_SECONDS, max(end - time.monotonic(), 0.0)))


def wave_members(lifecycle: Mapping[str, Any]) -> list[str]:
    """Return the members of the whole-wave restart a lifecycle document holds, if one is active."""
    wave = lifecycle.get("wave") or {}
    if not wave.get("active"):
        return []
    return sorted(
        iid
        for iid, engine in (lifecycle.get("engines") or {}).items()
        if engine.get("wave_id") == wave.get("id")
    )


async def lifecycle(client: RouterClient, deadline: float) -> dict[str, Any]:
    """Return the lifecycle document of the router that controls the fleet, or raise FleetError."""
    return await _read(client, LIFECYCLE_PATH, deadline)


async def _readmit_wave(
    client: RouterClient,
    members: Sequence[str],
    before: Mapping[str, Any] | None,
    timeout_s: float,
) -> list[dict[str, Any]]:
    """Readmit a held whole-wave restart with one request. Return one change per member."""
    change = await _send(
        client,
        "POST",
        READMIT_PATH,
        {"wave": True, "engines": list(members)},
        timeout_s=timeout_s,
        iid=members[0],
        members=members,
    )
    reasons = change.pop("reasons", {})
    changes = []
    for member in members:
        record = {"action": "readmit", **change, "engine": member, "wave": list(members)}
        record["before"] = _engine_state(before, member)
        if reasons:
            record["error"] = reasons[member]
        elif member != members[0]:
            record["error"] = None
        changes.append(record)
    return changes


async def readmit(
    client: RouterClient, engines: Sequence[str], *, timeout_s: float
) -> dict[str, Any]:
    """Readmit `engines`, stopping at the first refusal.

    A whole-wave restart the router holds returns as one set. When `engines` names every member,
    one wave readmission returns them; otherwise nothing is sent and the outcome is `refused`.
    The engines outside the wave then get one readmission each.
    """
    read = time.monotonic() + min(timeout_s, READ_SECONDS)
    before = await _try_view(client, read)
    if before is not None:
        members = wave_members(before["lifecycle"])
    else:
        # A wave member readmitted alone is refused, so the wave is read even without a view.
        try:
            members = wave_members(
                await lifecycle(client, time.monotonic() + min(timeout_s, READ_SECONDS))
            )
        except FleetError:
            members = []
    changes: list[dict[str, Any]] = []
    if members:
        missing = sorted(set(members) - set(engines))
        if missing:
            error = (
                f"the router holds a whole-wave restart whose members {', '.join(missing)} "
                "this readmission does not name; readmit every member of the wave, as "
                "docs/operate/03-Restart-Engines.md describes"
            )
            changes.append(
                {
                    "action": "readmit",
                    "engine": next((iid for iid in engines if iid in members), missing[0]),
                    "wave": members,
                    "outcome": REFUSED,
                    "router": None,
                    "status": None,
                    "error": error,
                }
            )
        else:
            changes += await _readmit_wave(client, members, before, timeout_s)
    if all(change["outcome"] == OK for change in changes):
        for iid in [iid for iid in engines if iid not in members]:
            change = await _send(
                client, "POST", READMIT_PATH, {"engines": [iid]}, timeout_s=timeout_s, iid=iid
            )
            changes.append(
                _name_members(
                    {"action": "readmit", **change, "before": _engine_state(before, iid)}, before
                )
            )
            if change["outcome"] != OK:
                break
    sent = {change["engine"] for change in changes}
    changes += [
        {"action": "readmit", "engine": iid, "outcome": "not_sent", "error": None}
        for iid in engines
        if iid not in sent
    ]
    document, _ = await _finish(client, "readmit", engines, changes, timeout_s)
    return document


def resolve(entry: Mapping[str, Any], env: Mapping[str, str]) -> dict[str, Any]:
    """Return a fleet-file engine entry with its `${VARIABLE}` endpoints resolved from `env`."""
    resolved = dict(entry)
    for name in ("url", "attestation_url"):
        value = resolved.get(name)
        if not isinstance(value, str) or "${" not in value:
            continue
        match = REFERENCE.fullmatch(value)
        found = env.get(match[1], "") if match else ""
        if not found.strip() or "${" in found:
            raise ValueError(f"{name} {value} does not resolve in this environment")
        resolved[name] = found
    return resolved


async def reset(
    client: RouterClient,
    fleet_engines: Sequence[Mapping[str, Any]],
    *,
    timeout_s: float,
    env: Mapping[str, str],
) -> dict[str, Any]:
    """Return the fleet to its fleet file, reporting each change.

    A whole-wave restart that the router holds returns as one set, as `readmit` returns it, once
    every member is drained or blocked.
    """
    read = time.monotonic() + min(timeout_s, READ_SECONDS)
    found = await view(client, read)
    rows = {row["engine"]: row for row in engine_rows(found)}
    configured = {str(entry.get("iid")): entry for entry in fleet_engines}
    members = wave_members(found["lifecycle"])
    changes: list[dict[str, Any]] = []
    whole = bool(members) and all(
        iid in rows and rows[iid]["state"] in READMITTABLE for iid in members
    )
    if whole:
        changes += await _readmit_wave(client, members, found, timeout_s)
    for iid, row in rows.items():
        if whole and iid in members:
            continue
        if iid in members:
            changes.append(
                {
                    "action": "none",
                    "engine": iid,
                    "outcome": DEGRADED,
                    "error": row["error"],
                    "reason": f"{row['state']}: a member of the held whole-wave restart, which "
                    "is readmittable once every member is drained; run reset again then",
                    "before": row,
                }
            )
        elif iid not in configured:
            changes.append(
                {
                    "action": "none",
                    "engine": iid,
                    "outcome": OK,
                    "error": None,
                    "reason": "a member the fleet file does not name; reset leaves it",
                }
            )
        elif row["state"] in READMITTABLE:
            change = await _send(
                client, "POST", READMIT_PATH, {"engines": [iid]}, timeout_s=timeout_s, iid=iid
            )
            changes.append({"action": "readmit", **change, "before": row})
        elif row["state"] != "active" or row["ejected"]:
            held = row["state"] if row["state"] != "active" else "ejected"
            changes.append(
                {
                    "action": "none",
                    "engine": iid,
                    "outcome": DEGRADED,
                    "error": row["error"],
                    "reason": f"{held}: "
                    + (
                        "the router's own recovery readmits it, or holds it blocked for reset"
                        if held in ("ejected", "validating")
                        else "it is readmittable once drained; run reset again then"
                    ),
                    "before": row,
                }
            )
    for iid, entry in configured.items():
        if iid in rows:
            continue
        try:
            body = resolve(entry, env)
        except ValueError as error:
            changes.append(
                {"action": "join", "engine": iid, "outcome": REFUSED, "error": str(error)}
            )
            continue
        change = await _send(client, "POST", MEMBERSHIP_PATH, body, timeout_s=timeout_s, iid=iid)
        changes.append({"action": "join", **change})
    document, after = await _finish(client, "reset", sorted(configured), changes, timeout_s)
    if after is not None:
        left = [
            row
            for row in differences(after, fleet_engines)
            if row["difference"] != "not_in_fleet_file"
        ]
        document["differences"] = left
        if left and document["outcome"] == OK:
            document["outcome"] = DEGRADED
    return document


async def _finish(
    client: RouterClient,
    action: str,
    engines: Sequence[str],
    changes: list[dict[str, Any]],
    timeout_s: float,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Return the action's result document, with each engine's state read after it."""
    read = time.monotonic() + min(timeout_s, READ_SECONDS)
    after = await _try_view(client, read)
    for change in changes:
        change["after"] = _engine_state(after, change["engine"])
    outcomes = [c["outcome"] for c in changes if c["outcome"] != "not_sent"]
    errors = [f"{c['action']} {c['engine']}: {c['error']}" for c in changes if c.get("error")]
    acted = next((c.get("router") for c in changes if c.get("router")), None)
    document = {
        "action": action,
        "engines": list(engines),
        "router": acted or (after or {}).get("router"),
        "outcome": _worst(outcomes),
        "changes": changes,
        "error": "; ".join(errors) or None,
    }
    return document, after


async def perform(
    verb: str,
    client: RouterClient,
    *,
    engines: Sequence[str] = (),
    fleet_engines: Sequence[Mapping[str, Any]] | None = None,
    deadline_s: float | None = None,
    wait: bool = False,
    timeout_s: float,
    env: Mapping[str, str],
) -> dict[str, Any]:
    """Run one verb and return its result document.

    A read the action needs that fails makes the outcome `failed`, with its reason in `error`.
    """
    try:
        if verb == "status":
            return await status(client, fleet_engines, timeout_s=timeout_s)
        if verb == "drain":
            document = await drain(
                client, engines, deadline_s=deadline_s, wait=wait, timeout_s=timeout_s
            )
        elif verb == "readmit":
            document = await readmit(client, engines, timeout_s=timeout_s)
        elif verb == "reset":
            if fleet_engines is None:
                raise ValueError("reset needs the fleet file")
            document = await reset(client, fleet_engines, timeout_s=timeout_s, env=env)
        else:
            raise ValueError(f"narwhal fleet has no verb {verb!r}")
    except FleetError as error:
        return {
            "action": verb,
            "engines": list(engines),
            "router": None,
            "outcome": FAILED,
            "changes": [],
            "error": str(error),
        }
    return document
