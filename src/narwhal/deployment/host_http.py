"""HTTP checks that `narwhal deploy run` runs on a host, from the host image.

`wait` waits for a route to answer HTTP 200, and `status` prints the HTTP status a route
answers. `control` waits until exactly one router of a pair controls the fleet, and prints its
base URL. `responses` retains the router's health, readiness, state, metrics and lifecycle,
and optionally one completion. `readmit` waits until a running router serves each restarted
engine's new process, readmitting a held engine with the router's control token from
`NARWHAL_ROUTER_TOKEN`. `overhead` measures the time the router adds
before the first token while it serves concurrent completions, over several rounds.
`fleet` runs one `narwhal fleet` request at the router that controls the fleet and returns its
result document as `result.json`. `witness` reads the lease `narwhal-witness` holds, signing
the request with the token from `NARWHAL_ROUTER_TOKEN` and checking the answer's signature, and
prints its holder, epoch and expiry with this host's clock as JSON. Each prints the files it
returns as `narwhal-file <name> <base64>` lines, and a failure's cause on standard error after
`narwhal-host: `.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hmac
import json
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from narwhal.runtime.witness import NONCE_HEADER, SIGNATURE_HEADER, answer_signature, signed_headers
from narwhal.serving.control_token import ROUTER_TOKEN_ENV, headers, read_token, token_problem

CAUSE = "narwhal-host: "
ROUTES = (
    ("health.json", "/health"),
    ("ready.json", "/ready"),
    ("state.json", "/narwhal/state"),
    ("metrics.txt", "/metrics"),
    ("lifecycle.json", "/narwhal/lifecycle"),
)
# What the load balancer forwards of `ROUTES`; it answers 404 on every other route.
SERVING = ("/health", "/ready")


def _fail(message: str) -> int:
    print(CAUSE + message, file=sys.stderr)
    return 1


def _emit(name: str, content: bytes) -> None:
    print(f"narwhal-file {name} {base64.b64encode(content).decode()}")


def _request(
    url: str, data: bytes | None = None, timeout: float = 30, token: str | None = None
) -> tuple[int, bytes]:
    sent = {"content-type": "application/json", **(headers(token) if token else {})}
    request = urllib.request.Request(url, data=data, headers=sent)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def wait(url: str, seconds: float) -> int:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if _request(url, timeout=2)[0] == 200:
                return 0
        except OSError:
            pass
        time.sleep(0.5)
    return _fail(f"{url} did not answer HTTP 200 within {seconds:g} seconds")


def status(url: str) -> int:
    """Print the HTTP status `url` answers, or 0 when nothing answers."""
    print(_answer(url))
    return 0


# What a router answers on this route while it holds the Lease, and HTTP 503 while it does not.
CONTROLLED = "/narwhal/targets"


def witness(base: str) -> int:
    """Print the witness's lease: the holder, or null for a lease never held, its epoch, and
    its expiry and `now` on this host's clock, with the seconds the witness still grants
    nothing after starting without its state."""
    token = read_token()
    sent = signed_headers(token, "GET", "/lease", b"")
    request = urllib.request.Request(base + "/lease", headers=sent)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            code, body, signature = response.status, response.read(), response.headers
    except urllib.error.HTTPError as error:
        code, body, signature = error.code, error.read(), error.headers
    expected = answer_signature(token, code, body, sent[NONCE_HEADER])
    if not hmac.compare_digest(signature.get(SIGNATURE_HEADER) or "", expected):
        return _fail(
            f"{base}/lease answered HTTP {code} without the witness's signature under this "
            "host's NARWHAL_ROUTER_TOKEN; give the witness the routers' token"
        )
    if code != 200:
        return _fail(f"{base}/lease answered HTTP {code}: {body.decode(errors='replace')}")
    lease = json.loads(body)
    now = time.time()
    held = lease["epoch"] > 0
    print(
        json.dumps(
            {
                "holder": lease["holder"] if held else None,
                "epoch": lease["epoch"],
                "expires_at": now + lease["remaining_s"],
                "now": now,
                "hold_s": lease["hold_s"],
            }
        )
    )
    return 0


def _answer(url: str) -> int:
    """The HTTP status `url` answers, or 0 when nothing answers."""
    try:
        return _request(url, timeout=5)[0]
    except OSError:
        return 0


def control(seconds: float, bases: list[str]) -> int:
    """Print the one router of `bases` that controls the fleet: the only one whose
    `CONTROLLED` route answers HTTP 200.

    A router that claims a fresh Lease waits for any unseen holder's lease to lapse before it
    serves, while the standby already answers 503, so the routers are asked again each second
    for up to `seconds`. Two routers that both answer 200 fail at once: the pair has two
    primaries.
    """
    deadline = time.monotonic() + seconds
    while True:
        answers = {base: _answer(base + CONTROLLED) for base in bases}
        serving = [base for base, code in answers.items() if code == 200]
        if len(serving) == 1:
            print(serving[0])
            return 0
        if len(serving) > 1:
            return _fail(
                f"{' and '.join(serving)} all answer {CONTROLLED} as the router that controls "
                "the fleet; read each router's lease epoch and holder in /narwhal/state"
            )
        if time.monotonic() >= deadline:
            detail = ", ".join(
                f"{base} answered {f'HTTP {code}' if code else 'nothing'}"
                for base, code in answers.items()
            )
            return _fail(
                f"no router controls the fleet at {', '.join(bases)} after {seconds:g} seconds: "
                f"{detail}; read each router's /ready reason"
            )
        time.sleep(1)


_SAMPLE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})? (\S+)$")


def _metrics(base: str) -> dict[tuple[str, str], float]:
    """The router's samples by name and label set."""
    code, content = _request(base + "/metrics")
    if code != 200:
        raise OSError(f"GET /metrics answered HTTP {code}")
    samples = {}
    for line in content.decode().splitlines():
        if match := _SAMPLE.match(line):
            samples[(match[1], match[2] or "")] = float(match[3])
    return samples


def _total(samples: dict[tuple[str, str], float], name: str, *labels: str) -> float:
    """The sum of `name`'s samples whose label set holds every one of `labels`."""
    return sum(
        value
        for (sample, series), value in samples.items()
        if sample == name and all(label in series for label in labels)
    )


def overhead_terms(
    before: dict[tuple[str, str], float], after: dict[tuple[str, str], float]
) -> dict[str, float]:
    """The router's own first-token time over a window, from two scrapes of its `/metrics`.

    Over the requests that reached their first token in the window, the router overhead is
    the router's time to first token less the prefill legs' upstream time and the waits for
    an admission seat and a prefill seat, divided by the number of those requests.
    """

    def delta(name: str, *labels: str) -> float:
        return _total(after, name, *labels) - _total(before, name, *labels)

    terms = {
        "requests": delta("narwhal_ttft_seconds_count"),
        "ttft_seconds": delta("narwhal_ttft_seconds_sum"),
        "prefill_upstream_seconds": delta("narwhal_upstream_seconds_total", 'phase="prefill"'),
        "admission_wait_seconds": delta("narwhal_queue_wait_seconds_sum", 'stage="admission"'),
        "prefill_wait_seconds": delta("narwhal_queue_wait_seconds_sum", 'stage="prefill"'),
    }
    own = (
        terms["ttft_seconds"]
        - terms["prefill_upstream_seconds"]
        - terms["admission_wait_seconds"]
        - terms["prefill_wait_seconds"]
    )
    reset = sorted(name for name, value in terms.items() if value < 0)
    if reset:
        raise CounterReset(f"the router's counters went back over the window: {', '.join(reset)}")
    terms["overhead_seconds"] = own / terms["requests"] if terms["requests"] else 0.0
    return terms


class CounterReset(ValueError):
    """The router's counters restarted between the two scrapes of a measurement window."""


# Windows the overhead check discards for a counter reset before it gives up.
OVERHEAD_RESETS = 3


def overhead(
    base: str,
    completion: str,
    requests: int,
    concurrency: int,
    limit: float,
    *,
    rounds: int,
    warmup: int,
) -> int:
    """Measure the router overhead in `rounds` windows of `requests` completions at
    `concurrency`, and compare the median window to `limit`.

    `warmup` completions go first and are not measured, so connection setup and the engines'
    first requests do not count. A window in which the router's counters reset, or count
    fewer first tokens than the completions that succeeded, measured a restarted router; it
    is discarded and measured again. A failed completion ends the measurement.
    """
    body = completion.encode()

    def send(_: int) -> int:
        try:
            return _request(base + "/v1/completions", body, timeout=300)[0]
        except OSError:
            return 0

    def batch(count: int) -> dict[str, int]:
        with ThreadPoolExecutor(concurrency) as pool:
            statuses = list(pool.map(send, range(count)))
        counts: dict[str, int] = {}
        for code in statuses:
            counts[str(code)] = counts.get(str(code), 0) + 1
        return counts

    result: dict[str, Any] = {
        "requests_sent": requests,
        "concurrency": concurrency,
        "rounds_planned": rounds,
        "warmup": {"requests_sent": warmup, "statuses": batch(warmup) if warmup else {}},
        "rounds": [],
        "limit_seconds": limit,
        "resets": [],
        "problem": None,
    }
    measured: list[dict[str, Any]] = result["rounds"]
    resets: list[str] = result["resets"]
    problem = None
    while len(measured) < rounds and len(resets) < OVERHEAD_RESETS:
        before = _metrics(base)
        counts = batch(requests)
        after = _metrics(base)
        try:
            terms = overhead_terms(before, after)
        except CounterReset as reset:
            resets.append(str(reset))
            continue
        if terms["requests"] < counts.get("200", 0):
            resets.append(
                f"the router counted {terms['requests']:g} first tokens for "
                f"{counts.get('200', 0)} completed requests"
            )
            continue
        measured.append({"statuses": counts, **terms})
        failed = requests - counts.get("200", 0)
        if failed:
            problem = (
                f"{failed} of {requests} measurement requests failed in round "
                f"{len(measured)}: {counts}"
            )
            break
        if not terms["requests"]:
            problem = (
                f"the router's time to first token counted no measurement request in round "
                f"{len(measured)}"
            )
            break
    if problem is None and len(resets) >= OVERHEAD_RESETS:
        problem = (
            f"the router's counters reset in {OVERHEAD_RESETS} measurement windows: "
            + "; ".join(resets)
        )
    if problem is None:
        median = statistics.median(entry["overhead_seconds"] for entry in measured)
        result["overhead_seconds"] = median
        result["requests"] = sum(entry["requests"] for entry in measured)
        if median > limit:
            each = ", ".join(f"{entry['overhead_seconds']:.4f}s" for entry in measured)
            problem = (
                f"median router overhead {median:.4f}s over {len(measured)} rounds of "
                f"{requests} requests at concurrency {concurrency} exceeds "
                f"NARWHAL_ROUTER_OVERHEAD_S {limit:g}s (rounds: {each})"
            )
    result["problem"] = problem
    # The verdict is in the file; the command fails only when it cannot measure.
    _emit("overhead.json", json.dumps(result, indent=2).encode())
    return 0


def responses(base: str, completion: str | None, *, serving: bool = False) -> int:
    """Keep the router's answers at `base`; with `serving`, only the routes a load balancer
    forwards."""
    routes: list[tuple[str, str, bytes | None]] = [
        (n, p, None) for n, p in ROUTES if not serving or p in SERVING
    ]
    if completion:
        routes.append(("completion.json", "/v1/completions", completion.encode()))
    failed = []
    for name, path, data in routes:
        status, content = _request(base + path, data, timeout=120)
        _emit(name, content)
        if status != 200:
            failed.append(f"{path} answered HTTP {status}")
    return _fail("; ".join(failed)) if failed else 0


def _lifecycle(base: str) -> dict[str, Any]:
    status, content = _request(base + "/narwhal/lifecycle")
    if status != 200:
        raise OSError(f"GET /narwhal/lifecycle answered HTTP {status}")
    document: dict[str, Any] = json.loads(content)
    return document


def _reason(document: Any, iid: str) -> str:
    """The router's own cause for refusing `iid`, from a lifecycle document."""
    if not isinstance(document, dict):
        return "the router gave no reason"
    engine = document.get("engines", {}).get(iid, {})
    parts = [document.get("error") or "", engine.get("error") or ""]
    checks = engine.get("checks") or []
    if checks:
        parts.append("passed checks: " + ", ".join(checks))
    return "; ".join(part for part in parts if part) or "the router gave no reason"


def readmit(base: str, engines: list[str], seconds: float) -> int:
    """Wait until the router serves each restarted engine's new process, readmitting it.

    Each of `engines` is `IID=START`, START being the process start the router had accepted
    for the engine before its restart, or a bare `IID` when none was retained. The router
    finds a restarted process itself: its liveness sweep ejects the engine for
    `process_identity`, and recovery returns it to placement when its checks pass. An
    engine the router holds `blocked` or `drained` is readmitted with one request of its own,
    and a held whole wave with one request for every member, once all of them are among
    `engines`. A refused readmission fails with the router's reason. An engine is back once it is
    `active`, accepts new requests and the router's accepted process start differs from START.
    A readmission carries the router's control token from `NARWHAL_ROUTER_TOKEN`.
    """
    token = read_token()
    baseline: dict[str, float | None] = {}
    for item in engines:
        iid, _, start = item.partition("=")
        baseline[iid] = float(start) if start else None
    result: dict[str, Any] = {"baseline": baseline, "requests": []}
    pending = list(baseline)
    waiting: dict[str, str] = {}
    deadline = time.monotonic() + seconds
    wave_sent = False
    while True:
        lifecycle = _lifecycle(base)
        result.setdefault("lifecycle_before", lifecycle)
        result["lifecycle_after"] = lifecycle
        wave = lifecycle.get("wave", {})
        if wave.get("active"):
            members = sorted(
                iid
                for iid, engine in lifecycle.get("engines", {}).items()
                if engine.get("wave_id") == wave.get("id")
            )
            # A held wave returns as one set, once every member runs a restarted process.
            if wave_sent or not members or set(members) - set(baseline):
                _emit("readmission.json", json.dumps(result, indent=2).encode())
                missing = ", ".join(sorted(set(members) - set(baseline)))
                return _fail(
                    "the router holds a whole-wave restart"
                    + (f" whose members {missing} this run did not restart" if missing else "")
                    + "; restart the engine wave as docs/operate/03-Restart-Engines.md describes"
                )
            status, content = _request(
                base + "/narwhal/lifecycle/readmit",
                json.dumps({"wave": True, "engines": members}).encode(),
                token=token,
            )
            body = json.loads(content or b"null")
            result["requests"].append({"wave": members, "status": status, "body": body})
            if status != 200:
                _emit("readmission.json", json.dumps(result, indent=2).encode())
                reasons = "; ".join(f"{iid}: {_reason(body, iid)}" for iid in members)
                return _fail(
                    f"the router refused to readmit the wave {', '.join(members)} with HTTP "
                    f"{status}: {reasons}"
                )
            wave_sent = True
            continue
        starts = lifecycle.get("process_starts", {})
        for iid in list(pending):
            engine = lifecycle.get("engines", {}).get(iid)
            if engine is None:
                _emit("readmission.json", json.dumps(result, indent=2).encode())
                return _fail(f"the router's fleet has no engine {iid}")
            state = engine.get("state")
            if state in ("blocked", "drained"):
                status, content = _request(
                    base + "/narwhal/lifecycle/readmit",
                    json.dumps({"engines": [iid]}).encode(),
                    token=token,
                )
                body = json.loads(content or b"null")
                result["requests"].append({"engine": iid, "status": status, "body": body})
                if status != 200:
                    _emit("readmission.json", json.dumps(result, indent=2).encode())
                    return _fail(
                        f"the router refused to readmit {iid} with HTTP {status}: "
                        f"{_reason(body, iid)}"
                    )
                continue
            start = starts.get(iid)
            replaced = baseline[iid] is None or (start is not None and start != baseline[iid])
            if state == "active" and engine.get("accepts_new") and replaced:
                pending.remove(iid)
                waiting.pop(iid, None)
            elif not replaced:
                waiting[iid] = "the router has not yet seen its restarted process"
            else:
                waiting[iid] = (
                    f"{state}, {'accepting' if engine.get('accepts_new') else 'out of placement'}"
                )
                if engine.get("error"):
                    waiting[iid] += f": {engine['error']}"
        if not pending or time.monotonic() > deadline:
            break
        time.sleep(1)
    _emit("readmission.json", json.dumps(result, indent=2).encode())
    if pending:
        details = "; ".join(f"{iid}: {waiting.get(iid, 'pending')}" for iid in pending)
        return _fail(
            f"engines {', '.join(pending)} are not back in placement after {seconds:g} "
            f"seconds ({details}); read engines.<id> in GET /narwhal/lifecycle"
        )
    return 0


def fleet(request: dict[str, Any], bases: list[str]) -> int:
    """Run one fleet request at the router of `bases` that controls the fleet, and return its
    result document. The request holds `verb`, `engines`, `deadline_s`, `timeout_s` and, for
    `status` and `reset`, the fleet file's `fleet_engines`. Its actions carry the control token
    from `NARWHAL_ROUTER_TOKEN`; a status needs none."""
    from narwhal.fleet import actions
    from narwhal.fleet.routers import RouterClient

    verb = str(request["verb"])
    token = os.environ.get(ROUTER_TOKEN_ENV, "")
    if verb != "status" or not token_problem(token):
        token = read_token()
    timeout = float(request["timeout_s"])

    async def run() -> dict[str, Any]:
        async with RouterClient(
            bases, timeout_s=timeout, headers=headers(token) if token else None
        ) as client:
            return await actions.perform(
                verb,
                client,
                engines=[str(iid) for iid in request.get("engines") or []],
                fleet_engines=request.get("fleet_engines"),
                deadline_s=request.get("deadline_s"),
                timeout_s=timeout,
                env=os.environ,
            )

    _emit("result.json", json.dumps(asyncio.run(run()), sort_keys=True).encode())
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    waiting = commands.add_parser("wait")
    waiting.add_argument("url")
    waiting.add_argument("seconds", type=float)
    kept = commands.add_parser("responses")
    kept.add_argument("base")
    kept.add_argument("--completion")
    kept.add_argument("--serving", action="store_true")
    answered = commands.add_parser("status")
    answered.add_argument("url")
    controlling = commands.add_parser("control")
    controlling.add_argument("seconds", type=float)
    controlling.add_argument("bases", nargs="+", metavar="BASE")
    measured = commands.add_parser("overhead")
    measured.add_argument("base")
    measured.add_argument("--completion", required=True)
    measured.add_argument("--requests", type=int, required=True)
    measured.add_argument("--concurrency", type=int, required=True)
    measured.add_argument("--limit", type=float, required=True)
    measured.add_argument("--rounds", type=int, required=True)
    measured.add_argument("--warmup", type=int, required=True)
    witnessed = commands.add_parser("witness")
    witnessed.add_argument("base")
    readmitted = commands.add_parser("readmit")
    readmitted.add_argument("base")
    readmitted.add_argument("seconds", type=float)
    readmitted.add_argument("engines", nargs="*", metavar="IID[=START]")
    requested = commands.add_parser("fleet")
    requested.add_argument("--request", required=True, help="the fleet request, as JSON")
    requested.add_argument("bases", nargs="+", metavar="BASE")
    args = parser.parse_args(argv)
    try:
        if args.command == "wait":
            return wait(args.url, args.seconds)
        if args.command == "status":
            return status(args.url)
        if args.command == "control":
            return control(args.seconds, [base.rstrip("/") for base in args.bases])
        if args.command == "overhead":
            return overhead(
                args.base.rstrip("/"),
                args.completion,
                args.requests,
                args.concurrency,
                args.limit,
                rounds=args.rounds,
                warmup=args.warmup,
            )
        if args.command == "witness":
            return witness(args.base.rstrip("/"))
        if args.command == "responses":
            return responses(args.base.rstrip("/"), args.completion, serving=args.serving)
        if args.command == "fleet":
            return fleet(json.loads(args.request), [base.rstrip("/") for base in args.bases])
        return readmit(args.base.rstrip("/"), args.engines, args.seconds)
    except (OSError, ValueError) as error:
        return _fail(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
