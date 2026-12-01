"""What `narwhal fleet` does at the router that controls a fleet.

`status` reads the membership, the lease holder and the router readiness, and lists every
engine that differs from the fleet file. `drain` and `readmit` send one lifecycle request for
each engine. A drain holds the running engine out of placement with `restart: false`, and its
readmission accepts the same process once the readmission checks pass. `reset` readmits each
engine that the router holds drained or blocked, joins each fleet-file engine that is not a
member and leaves members that the file does not name. Each action returns a result document,
which the command prints and appends to the action log. Every action goes through
`RouterClient.act`, so it reaches only the router that answered the state read before it. A
router that lost control after that read refuses with HTTP 503, and the command never repeats
the action on the other router.
"""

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
# The `/ready` reason of a standby that shadows the lease holder.
STANDING_BY = "shadowing"
# Seconds each group of reads may take, within the command's timeout.
READ_SECONDS = 10.0
# Seconds between lifecycle reads while a drain is waited for.
POLL_SECONDS = 1.0
# The lifecycle states the router readmits on request, and those a drain ends in.
READMITTABLE = ("drained", "blocked")
DRAINED = ("drained", "deadline_exceeded")
# Outcomes, from best to worst: every change made, a difference left, a refusal, a failure.
OK = "ok"
DEGRADED = "degraded"
REFUSED = "refused"
FAILED = "failed"
# A whole-value ${VARIABLE} endpoint reference, as the fleet file's reader accepts.
REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class FleetError(Exception):
    """A read that did not return the state of the fleet.

    Either no router controls the fleet, or the router that does answered something else.
    """


def _document(response: httpx.Response) -> dict[str, Any]:
    try:
        document = response.json()
    except ValueError:
        return {}
    return document if isinstance(document, dict) else {}


def router_error(response: httpx.Response, iid: str | None = None) -> str:
    """Return the router's own reason for refusing a request.

    It is the `error`, the error of the engine and the checks it passed, or the failed checks of
    a join.
    """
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
    """Return the fleet as the router that controls it reports it.

    The result holds its state, lifecycle and membership documents, and the URL of that router.
    """
    state = await _read(client, STATE_PATH, deadline)
    lifecycle = await _read(client, LIFECYCLE_PATH, deadline)
    membership = await _read(client, MEMBERSHIP_PATH, deadline)
    return {"router": client.url, "state": state, "lifecycle": lifecycle, "membership": membership}


def engine_rows(found: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return each member engine with its role, lifecycle state and placement.

    A row holds the configured and current role, and whether the router places, ejects, drains
    or quarantines the engine.
    """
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
                # Blocked until a new engine process replaces it.
                "relaunch": bool(record.get("relaunch")),
            }
        )
    return rows


def differences(
    found: Mapping[str, Any], fleet_engines: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Return each engine that differs from the fleet file.

    These are a fleet-file engine that is not a member, an engine that the router holds out of
    placement, ejects or quarantines, and a member that the file does not name.
    """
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
            # Out of placement until the router's probe ejects it or its quarantine lapses.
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
    """Return the fleet's membership, the lease holder and the readiness of each router.

    With the engines of the fleet file, it also lists every engine that differs from it. The
    outcome is `degraded` when an engine differs or the lease holder is not ready, and `failed`
    when no router controls the fleet.
    """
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
        # A pair whose other router cannot take over loses the fleet with its holder.
        problems.append(
            "no router stands by to take over: "
            + "; ".join(f"{row['url']} is {row['reason'] or 'not shadowing'}" for row in others)
        )
    problem = "; ".join(problems) or None
    degraded = bool(document["differences"]) or problem is not None
    return {**document, "outcome": DEGRADED if degraded else OK, "error": problem}


def _standing_by(router: Mapping[str, Any]) -> bool:
    """Return whether a router that does not hold the lease shadows the holder and can take over.

    Its `/ready` answers 503 with no reason but `shadowing`.
    """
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
) -> dict[str, Any]:
    """Send one action to the router that controls the fleet. Return the record of the change."""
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
    reason = router_error(response, iid)
    if response.status_code == 503:
        reason = (
            f"router {client.url} no longer controls the fleet ({reason}); the request was "
            "sent to no other router, so run the command again"
        )
    return {**change, "outcome": REFUSED, "error": reason}


def _name_members(change: dict[str, Any], found: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return a refused change for an engine that the fleet does not hold, naming the members.

    It lists the engine IDs that the fleet does hold, such as `n2` where a pod or role name such
    as `engine-2` was given.
    """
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
    """Drain each engine with one request of its own, stopping at the first that is not done.

    With `wait`, wait until each drained engine is `drained` or past its deadline. The drain does
    not ask for a process restart. An engine drained for maintenance, or restarted meanwhile,
    comes back with `readmit` alone.
    """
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
    """Read the lifecycle until each engine is drained or past its deadline, or `timeout_s` passes.

    Return the last state of each engine, the seconds waited and the error of the router.
    """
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


async def readmit(
    client: RouterClient, engines: Sequence[str], *, timeout_s: float
) -> dict[str, Any]:
    """Readmit each engine with one request of its own, stopping at the first refusal.

    Each request waits up to `timeout_s` for the router's readmission checks.
    """
    read = time.monotonic() + min(timeout_s, READ_SECONDS)
    before = await _try_view(client, read)
    changes = []
    for iid in engines:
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
    changes += [
        {"action": "readmit", "engine": iid, "outcome": "not_sent", "error": None}
        for iid in engines[len(changes) :]
    ]
    document, _ = await _finish(client, "readmit", engines, changes, timeout_s)
    return document


def resolve(entry: Mapping[str, Any], env: Mapping[str, str]) -> dict[str, Any]:
    """Return a fleet-file engine entry with its `${VARIABLE}` endpoints resolved from `env`.

    The reader of the fleet file resolves them the same way. The router refuses a reference sent
    over HTTP.
    """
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

    The function readmits each fleet-file member that the router holds `drained` or `blocked`.
    A blocked engine is one whose recovery after an ejection failed. It then joins each
    fleet-file engine that is not a member. A member that the file does not name stays. An
    engine that is still draining, past its drain deadline, under validation, or ejected and
    awaiting the recovery of the router gets no request, and leaves the outcome `degraded`.
    """
    read = time.monotonic() + min(timeout_s, READ_SECONDS)
    found = await view(client, read)
    rows = {row["engine"]: row for row in engine_rows(found)}
    configured = {str(entry.get("iid")): entry for entry in fleet_engines}
    changes: list[dict[str, Any]] = []
    for iid, row in rows.items():
        if iid not in configured:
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
    """Return the action's result document, with each engine's state read after it.

    The second value is that read.
    """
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
