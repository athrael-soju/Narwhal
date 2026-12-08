"""HTTP checks made on a host by `narwhal deploy run`, from the host image."""

from __future__ import annotations

import argparse
import asyncio
import base64
import http.client
import json
import os
import socket
import ssl
import statistics
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urlsplit

from prometheus_client.samples import Sample

from narwhal.observability.metrics import families
from narwhal.runtime.control_token import (
    headers,
    read_token,
    signature_matches,
)
from narwhal.runtime.witness import NONCE_HEADER, SIGNATURE_HEADER, answer_signature, signed_headers

DESCRIPTION = (
    "Run one HTTP check of narwhal deploy run against a router or the witness, from the host "
    "image. A command that returns files prints each one as a narwhal-file line with its name "
    "and its base64 content. A failure prints its cause on standard error after narwhal-host:."
)
DESCRIPTIONS = {
    "wait": "Wait for a URL to return HTTP 200.",
    "responses": "Return the health, readiness, state, metrics and lifecycle responses of a "
    "router. Fail when a route answers a status other than HTTP 200.",
    "status": "Print the HTTP status of a URL, or 0 when it does not respond.",
    "controls": "Print true when the router at a base URL reports controls_fleet in /ready, and "
    "false otherwise.",
    "control": "Wait until exactly one router reports controls_fleet in /ready, and print its "
    "base URL. Fail when more than one router reports it.",
    "overhead": "Measure the time that the router adds before the first token and return "
    "overhead.json. The result is the median of the rounds, and overhead.json names the problem "
    "when the median exceeds --limit.",
    "witness": "Print the lease in narwhal-witness.",
    "readmit": "Request the readmission of restarted engines at a router and wait until the "
    "router serves the new process of each engine. Return readmission.json.",
    "fleet": "Run one narwhal fleet request at the routers and return result.json.",
}

CAUSE = "narwhal-host: "
ROUTES = (
    ("health.json", "/health"),
    ("ready.json", "/ready"),
    ("state.json", "/narwhal/state"),
    ("metrics.txt", "/metrics"),
    ("lifecycle.json", "/narwhal/lifecycle"),
)
SERVING = ("/health", "/ready")
RESTART_WAVE = "https://athrael-soju.github.io/Narwhal/operate/restart-engines/#restart-the-entire-fleet-under-whole_wave"

READMIT_SECONDS = 30.0


def _fail(message: str) -> int:
    print(CAUSE + message, file=sys.stderr)
    return 1


def _emit(name: str, content: bytes) -> None:
    print(f"narwhal-file {name} {base64.b64encode(content).decode()}")


def trusting(ca: str) -> ssl.SSLContext:
    """TLS context that trusts the system's authorities and the certificates of a PEM file."""
    context = ssl.create_default_context()
    context.load_verify_locations(cafile=ca)
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    return context


def _request(
    url: str,
    data: bytes | None = None,
    timeout: float = 30,
    token: str | None = None,
    context: ssl.SSLContext | None = None,
) -> tuple[int, bytes]:
    sent = {"content-type": "application/json", **(headers(token) if token else {})}
    request = urllib.request.Request(url, data=data, headers=sent)
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


class _Redirected(http.client.HTTPSConnection):
    """HTTPS connection to another address than the URL's, verified against the URL's host."""

    def __init__(self, url: str, address: str, context: ssl.SSLContext) -> None:
        parts = urlsplit(url)
        super().__init__(parts.hostname or "", parts.port, timeout=2, context=context)
        target = urlsplit(f"https://{address}")
        self.address = (target.hostname or "", target.port or 443)
        self.tls = context

    def connect(self) -> None:
        """Open the TCP connection to the address and verify the URL's host on it."""
        raw = socket.create_connection(self.address, self.timeout)
        self.sock = self.tls.wrap_socket(raw, server_hostname=self.host)


def _redirected_status(url: str, address: str, context: ssl.SSLContext) -> int:
    connection = _Redirected(url, address, context)
    try:
        connection.request("GET", urlsplit(url).path or "/")
        return connection.getresponse().status
    finally:
        connection.close()


def wait(url: str, seconds: float, ca: str | None = None, connect: str | None = None) -> int:
    """Wait for a route to return HTTP 200, over TLS verified with a PEM file when one is given.

    With connect, an https URL is requested at that HOST:PORT and verified against its own host.
    """
    context = trusting(ca) if ca else None
    deadline = time.monotonic() + seconds
    problem = ""
    while time.monotonic() < deadline:
        try:
            if connect:
                code = _redirected_status(url, connect, context or ssl.create_default_context())
            else:
                code = _request(url, timeout=2, context=context)[0]
            if code == 200:
                return 0
        except OSError as error:
            problem = f": {error}"
        time.sleep(0.5)
    return _fail(f"{url} did not answer HTTP 200 within {seconds:g} seconds{problem}")


def status(url: str) -> int:
    """Print the HTTP status of a route."""
    print(_answer(url))
    return 0


READY = "/ready"


def witness(base: str) -> int:
    """Print the lease held by narwhal-witness."""
    token = read_token()
    sent = signed_headers(token, "GET", "/lease", b"")
    request = urllib.request.Request(base + "/lease", headers=sent)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            code, body, signature = response.status, response.read(), response.headers
    except urllib.error.HTTPError as error:
        code, body, signature = error.code, error.read(), error.headers
    expected = answer_signature(token, code, body, sent[NONCE_HEADER])
    if not signature_matches(signature.get(SIGNATURE_HEADER), expected):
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
    try:
        return _request(url, timeout=5)[0]
    except OSError:
        return 0


def _controls(base: str) -> tuple[bool, str]:
    """Whether a router reports controls_fleet in /ready, with the status it returned."""
    try:
        code, content = _request(base + READY, timeout=5)
    except OSError:
        return False, "nothing"
    try:
        controls = json.loads(content).get("controls_fleet") is True
    except (ValueError, AttributeError):
        controls = False
    return controls, f"HTTP {code}"


def controls(base: str) -> int:
    """Print whether the router at a base URL controls the fleet."""
    print("true" if _controls(base)[0] else "false")
    return 0


def control(seconds: float, bases: list[str]) -> int:
    """Wait until exactly one router controls the fleet, and print its base URL."""
    deadline = time.monotonic() + seconds
    while True:
        answers = {base: _controls(base) for base in bases}
        serving = [base for base, (controlling, _) in answers.items() if controlling]
        if len(serving) == 1:
            print(serving[0])
            return 0
        if len(serving) > 1:
            return _fail(
                f"{' and '.join(serving)} all report controls_fleet in {READY}; read each "
                f"router's lease epoch and holder in {READY}"
            )
        if time.monotonic() >= deadline:
            detail = ", ".join(f"{base} answered {answer}" for base, (_, answer) in answers.items())
            return _fail(
                f"no router controls the fleet at {', '.join(bases)} after {seconds:g} seconds: "
                f"{detail}; read each router's /ready reason"
            )
        time.sleep(1)


def _metrics(base: str, token: str) -> list[Sample]:
    code, content = _request(base + "/metrics", token=token)
    if code != 200:
        raise OSError(f"GET /metrics answered HTTP {code}")
    return families.samples(content.decode())


def overhead_terms(before: list[Sample], after: list[Sample]) -> dict[str, float]:
    """Router overhead per first token between two metric scrapes, with its counter deltas."""

    def delta(name: str, **labels: str) -> float:
        return sum(families.values(after, name, labels)) - sum(
            families.values(before, name, labels)
        )

    terms = {
        "requests": delta("narwhal_ttft_seconds_count"),
        "ttft_seconds": delta("narwhal_ttft_seconds_sum"),
        "prefill_upstream_seconds": delta("narwhal_upstream_seconds_total", phase="prefill"),
        "admission_wait_seconds": delta("narwhal_queue_wait_seconds_sum", stage="admission"),
        "prefill_wait_seconds": delta("narwhal_queue_wait_seconds_sum", stage="prefill"),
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
    """Error for router counters that went back during a measurement window."""

    pass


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
    """Measure the time added by the router before the first token and emit overhead.json."""
    body = completion.encode()
    token = read_token()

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
        before = _metrics(base, token)
        counts = batch(requests)
        after = _metrics(base, token)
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
    _emit("overhead.json", json.dumps(result, indent=2).encode())
    return 0


def responses(base: str, completion: str | None, *, serving: bool = False) -> int:
    """Emit the health, readiness, state, metrics and lifecycle answers of a router."""
    routes: list[tuple[str, str, bytes | None]] = [
        (n, p, None) for n, p in ROUTES if not serving or p in SERVING
    ]
    if completion:
        routes.append(("completion.json", "/v1/completions", completion.encode()))
    token = None if serving else read_token()
    failed = []
    for name, path, data in routes:
        status, content = _request(base + path, data, timeout=120, token=token)
        _emit(name, content)
        if status != 200:
            failed.append(f"{path} answered HTTP {status}")
    return _fail("; ".join(failed)) if failed else 0


def readmit(base: str, engines: list[str], seconds: float) -> int:
    """Wait until the router serves the new process of each restarted engine."""
    from narwhal.fleet import actions
    from narwhal.fleet.routers import RouterClient

    baseline: dict[str, float | None] = {}
    for item in engines:
        iid, _, start = item.partition("=")
        baseline[iid] = float(start) if start else None
    result: dict[str, Any] = {"baseline": baseline, "readmissions": []}

    def failed(message: str) -> int:
        _emit("readmission.json", json.dumps(result, indent=2).encode())
        return _fail(message)

    async def run() -> int:
        pending = list(baseline)
        waiting: dict[str, str] = {}
        deadline = time.monotonic() + seconds
        wave_sent = False
        async with RouterClient(
            [base], timeout_s=READMIT_SECONDS, headers=headers(read_token())
        ) as client:
            while True:
                try:
                    lifecycle = await actions.lifecycle(
                        client, time.monotonic() + actions.READ_SECONDS
                    )
                except actions.FleetError as error:
                    return failed(str(error))
                result.setdefault("lifecycle_before", lifecycle)
                result["lifecycle_after"] = lifecycle
                engines_now = lifecycle.get("engines", {})
                if unknown := [iid for iid in pending if iid not in engines_now]:
                    return failed(f"the router's fleet has no engine {unknown[0]}")
                members = actions.wave_members(lifecycle)
                if set(members) - set(baseline) and not any(
                    engines_now[iid].get("restart_required") for iid in members
                ):
                    # The router recovers the fleet itself, with the restarted engines.
                    held = members = []
                elif lifecycle.get("wave", {}).get("active"):
                    if wave_sent or not members:
                        return failed(
                            "the router holds a whole-wave restart; restart the engine wave as "
                            f"{RESTART_WAVE} describes"
                        )
                    held = [iid for iid in baseline if iid in members]
                else:
                    held = [
                        iid
                        for iid in pending
                        if engines_now[iid].get("state") in actions.READMITTABLE
                    ]
                if held or members:
                    document = await actions.readmit(client, held, timeout_s=READMIT_SECONDS)
                    result["readmissions"].append(document)
                    if document["outcome"] != actions.OK:
                        return failed(document["error"])
                    wave_sent = wave_sent or bool(members)
                    if time.monotonic() > deadline:
                        break
                    if not members:
                        await asyncio.sleep(1)
                    continue
                starts = lifecycle.get("process_starts", {})
                for iid in list(pending):
                    engine = engines_now[iid]
                    state = engine.get("state")
                    start = starts.get(iid)
                    replaced = baseline[iid] is None or (
                        start is not None and start != baseline[iid]
                    )
                    if state == "active" and engine.get("accepts_new") and replaced:
                        pending.remove(iid)
                        waiting.pop(iid, None)
                    elif not replaced:
                        waiting[iid] = "the router has not yet seen its restarted process"
                    else:
                        accepting = "accepting" if engine.get("accepts_new") else "out of placement"
                        waiting[iid] = f"{state}, {accepting}"
                        if engine.get("error"):
                            waiting[iid] += f": {engine['error']}"
                if not pending or time.monotonic() > deadline:
                    break
                await asyncio.sleep(1)
        if pending:
            details = "; ".join(f"{iid}: {waiting.get(iid, 'pending')}" for iid in pending)
            return failed(
                f"engines {', '.join(pending)} are not back in placement after {seconds:g} "
                f"seconds ({details}); read engines.<id> in GET /narwhal/lifecycle"
            )
        _emit("readmission.json", json.dumps(result, indent=2).encode())
        return 0

    return asyncio.run(run())


def fleet(request: dict[str, Any], bases: list[str]) -> int:
    """Run one `narwhal fleet` request at the routers and emit its result."""
    from narwhal.fleet import actions
    from narwhal.fleet.routers import RouterClient

    verb = str(request["verb"])
    token = read_token()
    timeout = float(request["timeout_s"])

    async def run() -> dict[str, Any]:
        async with RouterClient(bases, timeout_s=timeout, headers=headers(token)) as client:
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


def build_parser() -> argparse.ArgumentParser:
    """Argument parser of the host HTTP checks."""
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name: str) -> argparse.ArgumentParser:
        return commands.add_parser(name, help=DESCRIPTIONS[name], description=DESCRIPTIONS[name])

    waiting = add("wait")
    waiting.add_argument("url", help="URL to request")
    waiting.add_argument("seconds", type=float, help="seconds to wait")
    waiting.add_argument(
        "--ca", help="PEM file of certificates to trust for an https URL, beside the system's"
    )
    waiting.add_argument(
        "--connect", help="HOST:PORT to connect to for an https URL, verified against its host"
    )
    kept = add("responses")
    kept.add_argument("base", help="base URL of the router")
    kept.add_argument(
        "--completion",
        help="JSON body of one completion request to send and return as completion.json",
    )
    kept.add_argument(
        "--serving", action="store_true", help="return only the /health and /ready responses"
    )
    answered = add("status")
    answered.add_argument("url", help="URL to request")
    controlled = add("controls")
    controlled.add_argument("base", help="base URL of the router")
    controlling = add("control")
    controlling.add_argument("seconds", type=float, help="seconds to wait")
    controlling.add_argument("bases", nargs="+", metavar="BASE", help="base URL of each router")
    measured = add("overhead")
    measured.add_argument("base", help="base URL of the router")
    measured.add_argument(
        "--completion", required=True, help="JSON body of the completion request to send"
    )
    measured.add_argument("--requests", type=int, required=True, help="requests in each round")
    measured.add_argument(
        "--concurrency", type=int, required=True, help="requests in flight at once"
    )
    measured.add_argument(
        "--limit", type=float, required=True, help="limit of the median overhead, in seconds"
    )
    measured.add_argument("--rounds", type=int, required=True, help="number of measured rounds")
    measured.add_argument(
        "--warmup", type=int, required=True, help="requests to send before the first round"
    )
    witnessed = add("witness")
    witnessed.add_argument("base", help="base URL of the witness")
    readmitted = add("readmit")
    readmitted.add_argument("base", help="base URL of the router that controls the fleet")
    readmitted.add_argument("seconds", type=float, help="seconds to wait")
    readmitted.add_argument(
        "engines",
        nargs="*",
        metavar="IID[=START]",
        help="ID of a restarted engine, with the process start that the engine had before its "
        "restart when one is known",
    )
    requested = add("fleet")
    requested.add_argument("--request", required=True, help="fleet request, as JSON")
    requested.add_argument("bases", nargs="+", metavar="BASE", help="base URL of each router")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the host HTTP check named on the command line."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "wait":
            return wait(args.url, args.seconds, args.ca, args.connect)
        if args.command == "status":
            return status(args.url)
        if args.command == "controls":
            return controls(args.base.rstrip("/"))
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
