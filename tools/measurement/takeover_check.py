"""Check of client errors through the shipped HAProxy configuration across router takeovers."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path

import httpx

DESCRIPTION = (
    "Count client errors through the shipped HAProxy configuration across router takeovers. Start "
    "two simulated engines, a router pair on one lease and HAProxy in Docker with "
    "deploy/ha/haproxy.cfg. Offer open-loop Poisson load through HAProxy and stop the active "
    "router with a signal. Restart that router on the same port as a standby of the other router, "
    "as soon as it exits or --restart-after seconds after the new holder is ready. With --both, "
    "also stop the standby with SIGTERM and restart both routers at once, each a standby of the "
    "other. Print one JSON report. Exit 1 when a client request got a status other than 200 or "
    "429, when a stream did not complete, when both routers reported ready at once, or when a "
    "takeover had no request in its --interval. A stream that started before a SIGKILL may fail."
)

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from narwhal.deployment import balancer
from narwhal.deployment import load_trial as trial
from narwhal.deployment.spec.release_manifest import HAPROXY_IMAGE
from tools.measurement.router_benchmark.client import client_bodies
from tools.measurement.router_benchmark.fleet import Shape, write_fleet
from tools.measurement.router_benchmark.processes import (
    child_env,
    free_port,
    ready_line,
    router_env,
)

SHIPPED_CONFIG = ROOT / "deploy" / "ha" / "haproxy.cfg"
SIMULATED_ENGINE = ROOT / "tools" / "measurement" / "simulated_engine.py"
DEFAULT_IMAGE = HAPROXY_IMAGE
SHAPE = Shape(
    engines=2,
    prefill_engines=1,
    input_tokens=64,
    output_tokens=32,
    token_interval_s=0.01,
    frames_per_write=1,
    prefill_s=0.005,
    ttft_slo_s=10.0,
    tpot_slo_s=1.0,
)
ACCEPTED = {200, 429}
POLL_S = 0.02


def haproxy_config(text: str, port: int, routers: dict[str, int]) -> str:
    """Shipped HAProxy configuration rendered for the local routers, with request logging."""
    addresses = (f"127.0.0.1:{routers['router-a']}", f"127.0.0.1:{routers['router-b']}")
    rendered = balancer.render(text, f"127.0.0.1:{port}", addresses)
    logging = "defaults\n    log global\n    option httplog"
    rendered, defaults = re.subn(r"(?m)^defaults$", logging, rendered)
    if defaults != 1:
        raise ValueError(f"{SHIPPED_CONFIG} needs one `defaults` section")
    return rendered


class Routers:
    """Router pair on one lease, run as local processes."""

    def __init__(
        self, out: Path, ports: dict[str, int], lease_ttl: float, takeover_after: int
    ) -> None:
        self.out = out
        self.ports = ports
        self.lease_ttl = lease_ttl
        self.takeover_after = takeover_after
        self.processes: dict[str, subprocess.Popen] = {}
        self.starts: Counter[str] = Counter()

    def url(self, name: str) -> str:
        """Local URL of a router."""
        return f"http://127.0.0.1:{self.ports[name]}"

    def start(self, name: str, standby_of: str | None) -> subprocess.Popen:
        """Start a router process as the holder or as a standby of the other router."""
        self.starts[name] += 1
        tag = f"{name}-{self.starts[name]}"
        argv = [
            sys.executable,
            "-m",
            "narwhal.cli",
            "--fleet",
            str(self.out / name / "fleet.json"),
            "--host",
            "127.0.0.1",
            "--port",
            str(self.ports[name]),
            "--router-id",
            name,
            "--lease-path",
            str(self.out / "router.lease"),
            "--lease-ttl",
            repr(self.lease_ttl),
            "--journal",
            str(self.out / f"{tag}.journal.jsonl"),
        ]
        if standby_of is not None:
            argv += [
                "--standby-of",
                self.url(standby_of),
                "--standby-takeover-after",
                str(self.takeover_after),
            ]
        with open(self.out / f"{tag}.log", "xb") as log:
            process = subprocess.Popen(
                argv,
                stdout=log,
                stderr=subprocess.STDOUT,
                cwd=self.out,
                env=router_env(str(ROOT / "src")),
            )
        self.processes[name] = process
        return process


class Timeline:
    """Readiness history of both routers, polled during the check."""

    def __init__(self, routers: Routers) -> None:
        self.routers = routers
        self.events: list[tuple[float, str, str]] = []
        self.state: dict[str, str] = {}

    async def poll(self, http: httpx.AsyncClient, stop: asyncio.Event) -> None:
        """Record each change in a router's /ready answer until stopped."""
        while not stop.is_set():
            for name in self.routers.ports:
                try:
                    response = await http.get(self.routers.url(name) + "/ready", timeout=0.5)
                    reason = response.json().get("reason") or "ready"
                    state = f"{response.status_code} {reason}"
                except httpx.ConnectError:
                    state = "refused"
                except httpx.HTTPError as exc:
                    state = type(exc).__name__
                if self.state.get(name) != state:
                    self.state[name] = state
                    self.events.append((time.time(), name, state))
            await asyncio.sleep(POLL_S)

    def both_ready(self) -> list[float]:
        """Times at which both routers reported ready at once."""
        state: dict[str, str] = {}
        moments = []
        for moment, name, value in self.events:
            state[name] = value
            if len(state) == len(self.routers.ports) and all(
                item == "200 ready" for item in state.values()
            ):
                moments.append(moment)
        return moments

    def first(self, name: str, after: float, predicate: Callable[[str], bool]) -> float | None:
        """Time of a router's first state after a moment that satisfies the predicate."""
        for moment, router, state in self.events:
            if router == name and moment >= after and predicate(state):
                return moment
        return None


async def wait_ready(http: httpx.AsyncClient, url: str, timeout: float) -> None:
    """Wait until a URL answers /ready with HTTP 200."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if (await http.get(url + "/ready")).status_code == 200:
                return
        except httpx.TransportError:
            pass
        await asyncio.sleep(0.1)
    raise RuntimeError(f"{url} was not ready within {timeout:g} s")


async def wait_standby(http: httpx.AsyncClient, url: str, timeout: float) -> None:
    """Wait until a router reports that it shadows the holder."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            response = await http.get(url + "/ready")
            if response.status_code == 503 and response.json().get("reason") == "shadowing":
                return
        except httpx.TransportError:
            pass
        await asyncio.sleep(0.1)
    raise RuntimeError(f"{url} did not report shadowing within {timeout:g} s")


async def wait_exit(process: subprocess.Popen, timeout: float) -> None:
    """Wait until a router process exits."""
    deadline = time.monotonic() + timeout
    while process.poll() is None:
        if time.monotonic() > deadline:
            raise RuntimeError(f"router {process.pid} did not exit within {timeout:g} s")
        await asyncio.sleep(0.005)


async def offer(
    http: httpx.AsyncClient, base: str, rate: float, stop: asyncio.Event, seed: int
) -> list[dict]:
    """Send open-loop Poisson load until the stop event and return one row for each request."""
    arrivals = random.Random(seed)
    moment = time.monotonic()
    rows: list[dict] = []

    async def send(sequence: int, scheduled: float) -> None:
        [(_, body)] = client_bodies(
            SHAPE.input_tokens, SHAPE.output_tokens, sequence + 1, sequence + 1, sequence
        )
        row = await trial.request_one(http, base, body, f"t-{sequence}", scheduled, 60.0)
        row["ended_at"] = time.time()
        rows.append(row)

    tasks: list[asyncio.Task[None]] = []
    while True:
        moment += arrivals.expovariate(rate)
        await asyncio.sleep(max(0.0, moment - time.monotonic()))
        if stop.is_set():
            break
        tasks.append(asyncio.create_task(send(len(tasks), moment)))
    await asyncio.gather(*tasks)
    return rows


def haproxy_lines(name: str) -> list[str]:
    """Request log lines of the HAProxy container."""
    logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True, check=False)
    return [line for line in (logs.stdout + logs.stderr).splitlines() if " narwhal" in line]


async def wait_holder(http: httpx.AsyncClient, routers: Routers, names: list[str]) -> str:
    """Wait for one of the named routers to become ready and return its name."""
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        for name in names:
            try:
                if (await http.get(routers.url(name) + "/ready")).status_code == 200:
                    return name
            except httpx.TransportError:
                pass
        await asyncio.sleep(0.02)
    raise RuntimeError(f"none of {names} was ready within 30 s")


async def current_holder(http: httpx.AsyncClient, routers: Routers) -> str:
    """Wait for the lease holder and return its name, failing when both routers answer ready."""
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        ready = []
        for name in ("router-a", "router-b"):
            try:
                if (await http.get(routers.url(name) + "/ready")).status_code == 200:
                    ready.append(name)
            except httpx.TransportError:
                pass
        if len(ready) == 2:
            raise RuntimeError("both routers answer /ready as the holder")
        if ready:
            return ready[0]
        await asyncio.sleep(0.02)
    raise RuntimeError("no router was ready within 30 s")


async def takeovers(
    args: argparse.Namespace,
    http: httpx.AsyncClient,
    routers: Routers,
    timeline: Timeline,
) -> list[dict]:
    """Stop the active router the requested number of times and return a record of each takeover."""
    records = []
    await asyncio.sleep(args.warmup)
    for _ in range(args.takeovers):
        active = await current_holder(http, routers)
        standby = "router-b" if active == "router-a" else "router-a"
        old = routers.processes[active]
        signaled = time.time()
        old.send_signal(signal.SIGKILL if args.signal == "KILL" else signal.SIGTERM)
        record: dict = {"stopped": active, "signal": args.signal, "signaled_at": signaled}
        if args.both:
            shadow = routers.processes[standby]
            shadow.send_signal(signal.SIGTERM)
            await wait_exit(old, 60.0)
            await wait_exit(shadow, 60.0)
            record["exited_s"] = round(time.time() - signaled, 3)
            routers.start(active, standby_of=standby)
            routers.start(standby, standby_of=active)
            holder = await wait_holder(http, routers, [active, standby])
            record["holder"] = holder
            record["holder_ready_s"] = round(time.time() - signaled, 3)
            other = standby if holder == active else active
            await wait_standby(http, routers.url(other), 30.0)
            records.append(record)
            active = holder
            await asyncio.sleep(args.interval)
            continue
        if args.restart_after is None:
            await wait_exit(old, 60.0)
            record["exited_s"] = round(time.time() - signaled, 3)
            routers.start(active, standby_of=standby)
        candidates = [standby]
        if args.restart_after is None or args.signal == "KILL":
            candidates.append(active)
        holder = await wait_holder(http, routers, candidates)
        record["holder"] = holder
        if args.restart_after is not None and holder != standby:
            raise RuntimeError(f"{holder} took over, not the standby {standby}")
        record["holder_ready_s"] = round(time.time() - signaled, 3)
        if args.restart_after is not None:
            await wait_exit(old, 60.0)
            record["exited_s"] = round(time.time() - signaled, 3)
            await asyncio.sleep(args.restart_after)
            routers.start(active, standby_of=standby)
        other = standby if holder == active else active
        await wait_standby(http, routers.url(other), 30.0)
        records.append(record)
        active = holder
        await asyncio.sleep(args.interval)
    for record in records:
        start = record["signaled_at"]
        name = record["stopped"]
        refused = timeline.first(name, start, lambda state: state != "200 ready")
        answering = timeline.first(name, start, lambda state: state.startswith("503"))
        ready = timeline.first(record["holder"], start, lambda state: state == "200 ready")
        record["old_refused_s"] = refused and round(refused - start, 3)
        record["restarted_answered_s"] = answering and round(answering - start, 3)
        record["holder_ready_polled_s"] = ready and round(ready - start, 3)
    return records


def window_of(row: dict, records: list[dict], span: float) -> int | None:
    """Index of the takeover whose window holds the start of a request."""
    for index, record in enumerate(records):
        if record["signaled_at"] - 1.0 <= row["started_at"] <= record["signaled_at"] + span:
            return index
    return None


def idle_takeovers(rows: list[dict], records: list[dict], span: float) -> list[int]:
    """Indexes of the takeovers without a request in the interval after the signal."""
    return [
        index
        for index, record in enumerate(records)
        if not any(0 <= row["started_at"] - record["signaled_at"] <= span for row in rows)
    ]


async def run(args: argparse.Namespace) -> int:
    """Run the check, write the report and return 1 for a failed or untested takeover."""
    out = args.out.resolve()
    out.mkdir(mode=0o700, parents=True)
    engine_processes: list[subprocess.Popen] = []
    ports = {"router-a": free_port(), "router-b": free_port()}
    routers = Routers(out, ports, args.lease_ttl, args.takeover_after)
    container = f"narwhal-takeover-check-{os.getpid()}"
    lb_port = free_port()
    try:
        engines = []
        for index in range(SHAPE.engines):
            argv = [
                sys.executable,
                str(SIMULATED_ENGINE),
                "--iid",
                f"e{index}",
                "--token-interval",
                repr(SHAPE.token_interval_s),
                "--prefill-seconds",
                repr(SHAPE.prefill_s),
            ]
            with open(out / f"engine-e{index}.log", "xb") as log:
                process = subprocess.Popen(
                    argv, stdout=subprocess.PIPE, stderr=log, cwd=out, env=child_env(None)
                )
            engine_processes.append(process)
            engines.append(await ready_line(process, time.monotonic() + 30.0))
        for name in routers.ports:
            (out / name).mkdir()
            write_fleet(out / name, engines, SHAPE)
        config = haproxy_config(args.config.read_text(), lb_port, routers.ports)
        (out / "haproxy.cfg").write_text(config)
        (out / "haproxy.cfg").chmod(0o644)
        async with httpx.AsyncClient(
            trust_env=False, timeout=60.0, limits=httpx.Limits(max_connections=None)
        ) as http:
            routers.start("router-a", standby_of=None)
            await wait_ready(http, routers.url("router-a"), 60.0)
            routers.start("router-b", standby_of="router-a")
            await wait_standby(http, routers.url("router-b"), 60.0)
            subprocess.run(
                [
                    "docker",
                    "run",
                    "-d",
                    "--rm",
                    "--name",
                    container,
                    "--network",
                    "host",
                    "-v",
                    f"{out / 'haproxy.cfg'}:/usr/local/etc/haproxy/haproxy.cfg:ro",
                    args.image,
                ],
                check=True,
                capture_output=True,
            )
            await wait_ready(http, f"http://127.0.0.1:{lb_port}", 30.0)
            timeline = Timeline(routers)
            stop = asyncio.Event()
            poller = asyncio.create_task(timeline.poll(http, stop))
            finished = asyncio.Event()
            load = asyncio.create_task(
                offer(http, f"http://127.0.0.1:{lb_port}", args.rate, finished, args.seed)
            )
            records = await takeovers(args, http, routers, timeline)
            finished.set()
            rows = await load
            stop.set()
            await poller
    finally:
        if shutil.which("docker"):
            lines = haproxy_lines(container)
            (out / "haproxy.log").write_text("\n".join(lines) + "\n")
            subprocess.run(["docker", "rm", "-f", container], capture_output=True, check=False)
        for process in [*routers.processes.values(), *engine_processes]:
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
        for process in [*routers.processes.values(), *engine_processes]:
            try:
                process.wait(timeout=35)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            if process.stdout is not None:
                process.stdout.close()
    idle = idle_takeovers(rows, records, args.interval)
    errors = []
    statuses: Counter[str] = Counter()
    for row in rows:
        statuses[str(row["status"])] += 1
        found = window_of(row, records, args.interval)
        if row["status"] in ACCEPTED and row["outcome"] in ("completed", "http_error"):
            continue
        started = row["started_at"] - records[found]["signaled_at"] if found is not None else None
        errors.append(
            {
                "takeover": found,
                "started_s": started is not None and round(started, 3),
                "duration_s": round(row["ended_at"] - row["started_at"], 3),
                "status": row["status"],
                "outcome": row["outcome"],
                "cut": args.signal == "KILL" and started is not None and started < 0,
                "body": row.get("error_body", row.get("error", ""))[:200],
            }
        )
    for record in records:
        record["signaled_at"] = round(record["signaled_at"], 3)
    report = {
        "config": str(args.config),
        "image": args.image,
        "rate": args.rate,
        "requests": len(rows),
        "statuses": dict(statuses),
        "takeovers": records,
        "takeovers_without_requests": idle,
        "errors": errors,
        "both_ready": [
            round(moment - records[0]["signaled_at"], 3) for moment in timeline.both_ready()
        ]
        if records
        else [],
        "timeline": [
            [round(moment - records[0]["signaled_at"], 3), name, state]
            for moment, name, state in timeline.events
        ]
        if records
        else [],
        "out": str(out),
    }
    (out / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    with open(out / "requests.jsonl", "w") as stream:
        for row in rows:
            stream.write(json.dumps(row) + "\n")
    print(json.dumps({key: report[key] for key in report if key != "timeline"}, indent=2))
    failed = any(not error["cut"] for error in errors) or report["both_ready"] or idle
    return 1 if failed else 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parsed options of the takeover check."""
    options = argparse.ArgumentParser(description=DESCRIPTION)
    options.add_argument(
        "--config",
        type=Path,
        default=SHIPPED_CONFIG,
        help="HAProxy configuration file (default: deploy/ha/haproxy.cfg of the checkout)",
    )
    options.add_argument(
        "--image",
        default=DEFAULT_IMAGE,
        help="HAProxy image (default: %(default)s)",
    )
    options.add_argument(
        "--out",
        type=Path,
        required=True,
        help="directory for the logs, the report and the request rows. Must not exist",
    )
    options.add_argument(
        "--rate", type=float, default=2.0, help="offered requests per second (default: %(default)s)"
    )
    options.add_argument(
        "--takeovers",
        type=int,
        default=2,
        help="number of takeovers (default: %(default)s)",
    )
    options.add_argument(
        "--signal",
        choices=("TERM", "KILL"),
        default="TERM",
        help="signal that stops the active router (default: %(default)s)",
    )
    options.add_argument(
        "--restart-after",
        type=float,
        help="seconds between the readiness of the new holder and the restart of the stopped "
        "router (default: restart when the router exits)",
    )
    options.add_argument(
        "--both",
        action="store_true",
        help="also stop the standby with SIGTERM and restart both routers at once, each a "
        "standby of the other",
    )
    options.add_argument(
        "--warmup",
        type=float,
        default=5.0,
        help="seconds of load before the first takeover (default: %(default)s)",
    )
    options.add_argument(
        "--interval",
        type=float,
        default=12.0,
        help="seconds between takeovers (default: %(default)s)",
    )
    options.add_argument(
        "--lease-ttl",
        type=float,
        default=5.0,
        help="lease TTL of the routers in seconds (default: %(default)s)",
    )
    options.add_argument(
        "--takeover-after",
        type=int,
        default=4,
        help="failed probes before the standby takes over (default: %(default)s)",
    )
    options.add_argument(
        "--seed",
        type=int,
        default=1,
        help="seed of the Poisson arrivals (default: %(default)s)",
    )
    args = options.parse_args(argv)
    if args.both and args.restart_after is not None:
        options.error("--both restarts both routers at once; drop --restart-after")
    return args


def main(argv: list[str] | None = None) -> int:
    """Run the takeover check from the command line."""
    return asyncio.run(run(parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
