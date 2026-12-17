"""Deploy a fleet on SSH hosts, check it against stated thresholds and tear it down."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

import yaml

DESCRIPTION = (
    "Qualify one engine backend on SSH hosts. make fleet-qualify runs this command. It deploys "
    "the fleet file with the capacity trial as a new run, checks the deployment, the fleet, "
    "Prometheus, the Grafana dashboard and, with --baseline, the trial's median latencies, and "
    "then stops the fleet. It writes result.json, the run directory and the output of each "
    "command to the --out directory, prints one JSON line for each check and exits 1 when a "
    "check fails."
)

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = "narwhal.fleet-qualification"
SCHEMA_VERSION = 1
COMMAND = [sys.executable, "-c", "from narwhal.command import main; raise SystemExit(main())"]
HOLDS = ("holds", "restarted and checked")
WATCHDOG = "NarwhalWatchdog"
DASHBOARD = "narwhal-router"
PROMETHEUS_PORT, GRAFANA_PORT = 9090, 3000
# Scrape job: the live check of the process behind each of its targets.
SCRAPED = {
    "engines": "engine_identity",
    "sidecars": "sidecar_identity",
    "narwhal-router": "router_identity",
    "narwhal-witness": "witness_identity",
}
# Queries, by panel title and refId, that return no data on a healthy fleet: no stage left to pass,
# one engine host, no reused evidence, no alert, no second request class, prefix caching off.
MAY_BE_EMPTY = {
    "": "P",
    "Engine role history": "DZ",
    "Fleet events": "A",
    "Request waiting time": "BC",
    "Stage table": "A",
    "Fabric edges": "AB",
    "Supervisor restarts": "B",
    "Reused evidence": "A",
    "Lease witness": "F",
}
WITNESS_PANEL = "Lease witness"
# Prometheus scrapes the DCGM exporter under this job. The monitoring stage gives the job targets
# only when you set spec.ssh.monitoring.gpuExporterPort.
GPU_JOB = 'job="gpus"'
# The tunnel reaches the monitoring stack on its default addresses, where Grafana needs no login.
MONITORING_ADDRESSES = ("prometheusListenAddress", "grafanaBindAddress")
COMPARED = ("ttft_s", "tpot_s")
# Normal variation between trials: 5% for medians, 12% for p95 TTFT.
MAX_RATIO = 1.10
TUNNEL_SECONDS = 60
STOP_SECONDS = 600
# The routers export the deployment's timestamps only once run ends. A scrape and Grafana's
# rounding of a window's end then take up to 20 seconds to show them.
SETTLE_SECONDS = 60
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

Fetch = Callable[[str, Any], Any]


class Failure(RuntimeError):
    """A check that failed, with its problems."""

    def __init__(self, *problems: str) -> None:
        super().__init__("; ".join(problems))
        self.problems = list(problems)


def hold(signum: int, frame: object) -> None:
    """Ignore a signal. Unlike SIG_IGN, commands that start later do not inherit it."""


def interrupt(signum: int, frame: object) -> None:
    """Interrupt the qualification once, and hold later signals while the fleet stops."""
    handle(hold)
    raise KeyboardInterrupt


def handle(handler: Callable[[int, object], None]) -> None:
    """Handle each signal that this process was not started to ignore."""
    for signum in SIGNALS:
        if signal.getsignal(signum) is not signal.SIG_IGN:
            signal.signal(signum, handler)


@contextmanager
def deferred() -> Iterator[None]:
    """Hold signals until the block ends, then deliver the first one."""
    pending: list[int] = []
    previous = {signum: signal.getsignal(signum) for signum in SIGNALS}
    handle(lambda signum, frame: pending.append(signum))
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    if pending:
        signal.raise_signal(pending[0])


class Narwhal:
    """Runs narwhal commands of this interpreter's environment on one fleet file and run."""

    def __init__(self, fleet: Path, out: Path) -> None:
        self.fleet = fleet
        self.logs = out
        self.run = out / "run"

    def start(
        self, arguments: Sequence[str], stdout: IO[str], stderr: IO[str]
    ) -> subprocess.Popen[str]:
        """Start a command in a session of its own, which a terminal's Ctrl-C does not reach."""
        return subprocess.Popen(
            [*COMMAND, *arguments, "--fleet", str(self.fleet), "--run", str(self.run)],
            cwd=self.fleet.parent,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            text=True,
            start_new_session=True,
        )

    def __call__(self, name: str, arguments: Sequence[str]) -> tuple[int, dict[str, Any]]:
        """Run a command with JSON output, and return its exit status and result document."""
        output, log = self.logs / f"{name}.json", self.logs / f"{name}.log"
        with output.open("w") as stdout, log.open("w") as stderr:
            process = None
            try:
                with deferred():
                    process = self.start([*arguments, "--format", "json"], stdout, stderr)
                code = process.wait()
            except BaseException:
                if process is not None:
                    stop(process)
                raise
        try:
            document = json.loads(output.read_text())
        except ValueError:
            document = None
        return code, document if isinstance(document, dict) else {}

    @contextmanager
    def tunnel(self) -> Iterator[tuple[str, str]]:
        """Forward Prometheus and Grafana, and yield their URLs."""
        prometheus, grafana = free_ports(2)
        forwards = [
            *("--forward", f"{prometheus}:{PROMETHEUS_PORT}"),
            *("--forward", f"{grafana}:{GRAFANA_PORT}"),
        ]
        with (self.logs / "tunnel.log").open("w") as log:
            process = None
            try:
                with deferred():
                    process = self.start(["deploy", "tunnel", *forwards], log, log)
                for port in (prometheus, grafana):
                    await_port(port, process)
                yield f"http://127.0.0.1:{prometheus}", f"http://127.0.0.1:{grafana}"
            finally:
                if process is not None:
                    stop(process)


def stop(process: subprocess.Popen[str]) -> None:
    """Stop a command with SIGTERM and wait for its cleanup, or kill it after STOP_SECONDS."""
    process.terminate()
    try:
        process.wait(STOP_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def free_ports(count: int) -> list[int]:
    """Distinct loopback ports that nothing listens on."""
    sockets = [socket.create_server(("127.0.0.1", 0)) for _ in range(count)]
    try:
        return [int(found.getsockname()[1]) for found in sockets]
    finally:
        for found in sockets:
            found.close()


def await_port(port: int, process: subprocess.Popen[str]) -> None:
    """Wait until the tunnel accepts connections on a port."""
    deadline = time.monotonic() + TUNNEL_SECONDS
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise Failure(f"narwhal deploy tunnel exited {process.returncode}; see tunnel.log")
        try:
            socket.create_connection(("127.0.0.1", port), 1).close()
            return
        except OSError:
            time.sleep(0.5)
    raise Failure(f"narwhal deploy tunnel opened no port within {TUNNEL_SECONDS} seconds")


def fetch(url: str, body: Any = None) -> Any:
    """JSON response of a forwarded service, with a POST when there is a body."""
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data, {"Content-Type": "application/json"})
    # The services are on loopback, so a proxy from the environment does not apply.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=60) as response:
        return json.load(response)


def messages(code: int, document: dict[str, Any]) -> list[str]:
    """Problems of a command that did not succeed."""
    if code == 0:
        return []
    errors = [str(error.get("message")) for error in document.get("errors") or []]
    return [f"exit status {code}", *errors]


def live_states(document: dict[str, Any]) -> dict[str, str]:
    """State of each live check in a deploy status result."""
    live = (document.get("data") or {}).get("live") or []
    return {str(row.get("key")): str(row.get("state")) for row in live}


def status_problems(code: int, document: dict[str, Any]) -> list[str]:
    """Problems of a deployed fleet: a stage not passed, a live check or an unrecorded container."""
    data = document.get("data") or {}
    states = live_states(document)
    problems = messages(code, document)
    problems += [
        f"{row.get('stage')}: {row.get('status')}"
        for row in data.get("stages") or []
        if row.get("status") != "passed"
    ]
    problems += [f"{key}: {state}" for key, state in states.items() if state not in HOLDS]
    if data.get("unrecorded") is None:
        problems.append("the search for containers that the run did not record failed")
    elif data["unrecorded"]:
        problems.append(f"{len(data['unrecorded'])} containers that the run did not record")
    if not states:
        problems.append("status reports no live check")
    return problems


def fleet_problems(code: int, document: dict[str, Any], engines: int) -> list[str]:
    """Problems of the routers and of the engines that they place requests on."""
    data = document.get("data") or {}
    members = (data.get("membership") or {}).get("engines") or []
    problems = messages(code, document)
    problems += [
        f"engine {row.get('engine')} takes no requests (state {row.get('state')})"
        for row in members
        if row.get("state") != "active" or not row.get("accepts_new")
    ]
    if len(members) != engines:
        problems.append(f"{len(members)} engines in the membership, {engines} deployed")
    routers = data.get("routers") or []
    if not any(row.get("ready") for row in routers):
        problems.append("no router is ready")
    problems += [
        f"router {number} did not answer"
        for number, row in enumerate(routers, 1)
        if not row.get("answered")
    ]
    return problems


def prometheus_problems(url: str, states: dict[str, str], since: float, get: Fetch) -> list[str]:
    """Problems of the scrape targets and the rules, and each alert that fired since a time."""
    problems = []
    targets = get(f"{url}/api/v1/targets?state=active", None)["data"]["activeTargets"]
    for target in targets:
        if target["health"] != "up":
            labels = target["labels"]
            name = labels.get("iid") or labels.get("instance")
            problems.append(f"target {labels['job']} {name} is {target['health']}")
    scraped = Counter(target["labels"]["job"] for target in targets)
    for job, identity in SCRAPED.items():
        expected = sum(key.split("[")[0] == identity for key in states)
        if scraped[job] != expected:
            problems.append(f"{scraped[job]} targets in job {job}, {expected} deployed")
    for group in get(f"{url}/api/v1/rules", None)["data"]["groups"]:
        problems += [
            f"rule {rule['name']} is {rule['health']}"
            for rule in group["rules"]
            if rule["health"] != "ok"
        ]
    window = math.ceil(time.time() - since)
    query = urllib.parse.quote(f'max_over_time(ALERTS{{alertstate="firing"}}[{window}s])')
    alerts = get(f"{url}/api/v1/query?query={query}", None)["data"]["result"]
    firing = {alert["metric"]["alertname"] for alert in alerts}
    if WATCHDOG not in firing:
        problems.append(f"{WATCHDOG} did not fire")
    problems += [f"alert {name} fired" for name in sorted(firing - {WATCHDOG})]
    return problems


def panels(items: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """Every panel of a dashboard, with the panels inside rows."""
    for item in items:
        yield item
        yield from panels(item.get("panels") or [])


def has_data(result: dict[str, Any]) -> bool:
    """Whether a query result holds a value."""
    for frame in result.get("frames") or []:
        columns = (frame.get("data") or {}).get("values") or []
        # The first column of a frame with more than one is its time.
        values = columns[1:] if len(columns) > 1 else columns
        if any(value is not None for column in values for value in column):
            return True
    return False


def grafana_problems(url: str, since: float, witness: bool, gpus: bool, get: Fetch) -> list[str]:
    """Dashboard queries that fail, or that return no data since a time."""
    sources = [
        row["uid"] for row in get(f"{url}/api/datasources", None) if row["type"] == "prometheus"
    ]
    if not sources:
        return ["Grafana has no Prometheus data source"]
    dashboard = get(f"{url}/api/dashboards/uid/{DASHBOARD}", None)["dashboard"]
    variables = {
        row["name"]: row.get("allValue") or ".*"
        for row in (dashboard.get("templating") or {}).get("list") or []
        if row.get("type") == "query"
    }

    def expand(expression: str) -> str:
        for name, value in variables.items():
            pattern = rf"\$\{{{name}(?::[a-z]+)?\}}|\${name}\b"
            expression = re.sub(pattern, value.replace("\\", r"\\"), expression)
        return expression

    window = {"from": str(int(since * 1000)), "to": str(int(time.time() * 1000))}
    problems, queried = [], 0
    for panel in panels(dashboard.get("panels") or []):
        queries = [
            {
                "refId": target.get("refId", "A"),
                "datasource": {"type": "prometheus", "uid": sources[0]},
                "expr": expand(target["expr"]),
                "instant": bool(target.get("instant")) and not target.get("range"),
                "range": bool(target.get("range")) or not target.get("instant"),
                "format": target.get("format", "time_series"),
                "intervalMs": 15000,
                "maxDataPoints": 400,
            }
            for target in panel.get("targets") or []
            if target.get("expr")
        ]
        if not queries:
            continue
        queried += 1
        name = f"panel {panel.get('title') or panel.get('id')}"
        try:
            results = get(f"{url}/api/ds/query", {"queries": queries, **window})["results"]
        except urllib.error.HTTPError as error:
            problems.append(f"{name}: query returned HTTP {error.code}")
            continue
        title = panel.get("title", "")
        for query in queries:
            row = results.get(query["refId"]) or {}
            if row.get("error"):
                problems.append(f"{name} query {query['refId']}: {row['error']}")
            elif not (
                has_data(row)
                or query["refId"] in MAY_BE_EMPTY.get(title, "")
                or (title == WITNESS_PANEL and not witness)
                or (GPU_JOB in query["expr"] and not gpus)
            ):
                problems.append(f"{name} query {query['refId']} returned no data")
    if not queried:
        problems.append(f"dashboard {DASHBOARD} has no panel with a query")
    return problems


def read_json(path: Path) -> dict[str, Any]:
    """JSON object of a file."""
    document = json.loads(path.read_text())
    if not isinstance(document, dict):
        raise ValueError(f"{path} holds no JSON object")
    return document


def digest(value: Any) -> str:
    """SHA-256 of a value's JSON form."""
    return "sha256:" + hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def subject(run: Path, record: dict[str, Any]) -> dict[str, Any]:
    """What a run qualified. Two results compare only when their subjects are equal."""
    discover = run / record["stages"]["discover"]["directory"]
    fleet = read_json(discover / "config" / "fleet.json")
    engines = [
        read_json(path)
        for path in sorted((discover / "discovery").glob("engine-*.json"))
        if re.fullmatch(r"engine-\d+\.json", path.name)
    ]
    gpus = {(gpu["uuid"], gpu["name"]) for engine in engines for gpu in engine["gpus"]}
    trial = read_json(run / record["stages"]["trial"]["directory"] / "trial.json")
    return {
        "backend": fleet["engine"]["backend"],
        "engines": len(fleet["engines"]),
        "hardware": digest(sorted(gpus)),
        "model": sorted({engine["model_tree_sha256"] for engine in engines}),
        "trial": digest(trial),
    }


def rates(run: Path, record: dict[str, Any]) -> list[dict[str, Any]]:
    """Attainment and latencies of each rate of the capacity trial."""
    result = read_json(run / record["stages"]["trial"]["directory"] / "trial-result.json")
    if not result.get("passed"):
        raise Failure("the capacity trial did not pass")
    keys = ("rate_rps", "attainment", *COMPARED)
    return [{key: row[key] for key in keys} for row in result["rates"]]


def baseline_problems(
    result: dict[str, Any], baseline: dict[str, Any], max_ratio: float
) -> list[str]:
    """Medians that exceed the baseline's by more than a ratio, or a baseline of another subject."""
    differences = [
        key for key, value in result["subject"].items() if baseline["subject"].get(key) != value
    ]
    if differences:
        return [f"the baseline has another {', '.join(differences)}"]
    problems = []
    for now, before in zip(result["rates"], baseline["rates"], strict=True):
        for metric in COMPARED:
            new, old = now[metric]["p50"], before[metric]["p50"]
            if new > old * max_ratio:
                problems.append(
                    f"{metric} p50 at {now['rate_rps']} req/s is {new:.4g} s, "
                    f"{new / old:.2f} times the baseline's {old:.4g} s"
                )
    return problems


def read_baseline(path: Path) -> dict[str, Any]:
    """Earlier result to compare with. It must have passed."""
    document = read_json(path)
    if (document.get("schema"), document.get("schema_version")) != (SCHEMA, SCHEMA_VERSION):
        raise ValueError(f"{path} is not a {SCHEMA} document of version {SCHEMA_VERSION}")
    if not document.get("passed"):
        raise ValueError(f"{path} is the result of a qualification that failed")
    return document


@dataclass
class Qualification:
    """One qualification, with the checks it ran."""

    narwhal: Narwhal
    trial: Path
    release: list[str] = field(default_factory=list)
    baseline: dict[str, Any] | None = None
    max_ratio: float = MAX_RATIO
    gpus: bool = False
    get: Fetch = fetch
    checks: list[dict[str, Any]] = field(default_factory=list)
    result: dict[str, Any] = field(default_factory=dict)

    def check(self, name: str, problems: Callable[[], list[str]]) -> bool:
        """Run one check, report it and return whether it passed."""
        started = time.monotonic()
        try:
            found = problems()
        except Failure as failure:
            found = failure.problems
        except (OSError, ValueError, KeyError, TypeError) as error:
            found = [f"{type(error).__name__}: {error}"]
        row: dict[str, Any] = {
            "check": name,
            "passed": not found,
            "seconds": round(time.monotonic() - started, 1),
        }
        if found:
            row["problems"] = found
        self.checks.append(row)
        print(json.dumps(row), flush=True)
        return not found

    def run(self) -> bool:
        """Deploy, check and stop the fleet, and return whether every check passed."""
        options = ["--trial", str(self.trial), *self.release]
        if not self.deploy("plan", options):
            return False
        try:
            if self.deploy("run", options):
                self.deployed()
        finally:
            handle(hold)
            # A run refused before its first stage leaves no record and nothing to stop.
            if (self.narwhal.run / "run.json").exists():
                self.deploy("down", [])
        return all(row["passed"] for row in self.checks)

    def deploy(self, action: str, options: list[str]) -> bool:
        """Run a narwhal deploy action as a check."""
        return self.check(
            action, lambda: messages(*self.narwhal(action, ["deploy", action, *options]))
        )

    def deployed(self) -> None:
        """Run every check of a deployed fleet, whichever of them fail."""
        code, status = self.narwhal("status", ["deploy", "status"])
        states = live_states(status)
        engines = sum(key.startswith("engine_identity") for key in states)
        self.check("status", lambda: status_problems(code, status))
        self.check(
            "fleet",
            lambda: fleet_problems(*self.narwhal("fleet", ["fleet", "status"]), engines),
        )
        self.check("monitoring", lambda: self.monitoring(states))
        if self.check("trial", self.measured) and self.baseline:
            baseline = self.baseline
            self.check("baseline", lambda: baseline_problems(self.result, baseline, self.max_ratio))

    def monitoring(self, states: dict[str, str]) -> list[str]:
        """Problems that Prometheus and Grafana show since the trial started."""
        record = read_json(self.narwhal.run / "run.json")
        since = float(record["stages"]["trial"]["started_at"])
        with self.narwhal.tunnel() as (prometheus, grafana):
            problems = prometheus_problems(prometheus, states, since, self.get)
            witness = "witness_identity" in states
            deadline = time.monotonic() + SETTLE_SECONDS
            while found := grafana_problems(grafana, since, witness, self.gpus, self.get):
                if time.monotonic() >= deadline:
                    break
                time.sleep(5)
            return problems + found

    def measured(self) -> list[str]:
        """Record the trial's latencies and what they were measured on."""
        record = read_json(self.narwhal.run / "run.json")
        self.result["narwhal_version"] = record["narwhal_version"]
        self.result["rates"] = rates(self.narwhal.run, record)
        self.result["subject"] = subject(self.narwhal.run, record)
        return []


def monitoring_settings(fleet: Path) -> dict[str, Any]:
    """Settings in the spec.ssh.monitoring section of a fleet file."""
    spec = (yaml.safe_load(fleet.read_text()) or {}).get("spec") or {}
    return (spec.get("ssh") or {}).get("monitoring") or {}


def monitoring_addresses(fleet: Path) -> list[str]:
    """Monitoring address fields that a fleet file sets."""
    monitoring = monitoring_settings(fleet)
    return [f"spec.ssh.monitoring.{name}" for name in MONITORING_ADDRESSES if monitoring.get(name)]


def gpu_exporter(fleet: Path) -> bool:
    """Whether spec.ssh.monitoring.gpuExporterPort has a value in a fleet file."""
    return bool(monitoring_settings(fleet).get("gpuExporterPort"))


def ratio(value: str) -> float:
    """Parse a finite ratio of at least 1."""
    number = float(value)
    if not 1 <= number < math.inf:
        raise argparse.ArgumentTypeError(f"{value} is not a number of at least 1")
    return number


def arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    """Parse the command line."""
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    parser.add_argument(
        "--fleet", type=Path, required=True, help="fleet file of one engine backend"
    )
    parser.add_argument("--trial", type=Path, required=True, help="capacity trial file")
    parser.add_argument(
        "--out",
        type=Path,
        help="new directory for the result (default: runs/qualification/<UTC time>)",
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        help="result.json of an earlier qualification on the same GPUs, model and trial",
    )
    parser.add_argument(
        "--max-ratio",
        type=ratio,
        default=MAX_RATIO,
        help="highest median TTFT and TPOT, as a multiple of the baseline's (default: %(default)s)",
    )
    parser.add_argument("--release-manifest", type=Path, help="passed to narwhal deploy")
    parser.add_argument(
        "--skip-signature-check", action="store_true", help="passed to narwhal deploy"
    )
    args = parser.parse_args(argv)
    for name in ("fleet", "trial", "baseline", "release_manifest"):
        path = getattr(args, name)
        if path is not None and not path.is_file():
            parser.error(f"--{name.replace('_', '-')}: {path} is not a file")
    if addresses := monitoring_addresses(args.fleet):
        parser.error(f"--fleet: remove {' and '.join(addresses)}")
    if args.out is not None and args.out.exists():
        parser.error(f"--out: {args.out} exists")
    if args.baseline is not None:
        try:
            args.baseline = read_baseline(args.baseline)
        except ValueError as error:
            parser.error(f"--baseline: {error}")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    """Qualify a fleet from the command line."""
    args = arguments(argv)
    now = datetime.now(UTC)
    out = (args.out or ROOT / "runs" / "qualification" / now.strftime("%Y%m%dT%H%M%SZ")).resolve()
    out.mkdir(parents=True)
    release = []
    if args.release_manifest is not None:
        release += ["--release-manifest", str(args.release_manifest.resolve())]
    if args.skip_signature_check:
        release.append("--skip-signature-check")
    qualification = Qualification(
        Narwhal(args.fleet.resolve(), out),
        args.trial.resolve(),
        release,
        args.baseline,
        args.max_ratio,
        gpu_exporter(args.fleet),
    )
    handle(interrupt)
    passed = False
    try:
        passed = qualification.run()
    finally:
        document = {
            "schema": SCHEMA,
            "schema_version": SCHEMA_VERSION,
            "passed": passed,
            "started_at": now.isoformat(timespec="seconds"),
            **qualification.result,
            "checks": qualification.checks,
        }
        (out / "result.json").write_text(json.dumps(document, indent=2) + "\n")
        print(json.dumps({"passed": passed, "result": str(out / "result.json")}), flush=True)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
