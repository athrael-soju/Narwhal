"""The `narwhal fleet` command for fleets on SSH hosts and on Kubernetes."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import json
import os
import re
import sys
import uuid
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .. import command_results as results
from ..cli_support import documentation, failure, positive_seconds
from ..deployment.kubernetes.fleet import MAX_DEADLINE_SECONDS
from ..runtime.control_token import ROUTER_TOKEN_ENV, headers, read_token
from . import actions, record
from .routers import NoController, RouterClient
from .watch import READ_SECONDS, Reader

TIMEOUT_SECONDS = 600.0
DESCRIPTIONS = {
    "status": "Print the readiness of each router, the router that holds the lease, the "
    "membership and every engine that differs from the fleet file.",
    "drain": "Take one engine out of placement with a drain request to the router that controls "
    "the fleet. The router drains one engine at a time.",
    "readmit": "Return each named engine that is drained or blocked to placement with one "
    "request per engine. The router readmits an engine when its readmission checks pass.",
    "reset": "Readmit each drained or blocked engine and join each engine that is in the fleet "
    "file and missing from the membership. Report each change. Members that the file "
    "does not name stay.",
    "watch": "Redraw the role and the requests in flight of each engine of a fleet on SSH "
    "hosts, from the state and metrics of its router. Each frame also shows the time to first "
    "token and the time per output token at the median and the 95th percentile, the throughput "
    "and the role switches. After a takeover, the view reads the router that holds the lease.",
}
OUTCOMES: dict[str, tuple[str, int, str | None]] = {
    actions.OK: ("success", 0, None),
    actions.DEGRADED: ("degraded", 3, "fleet_differs"),
    actions.REFUSED: ("failed_gate", 1, "router_refused"),
    actions.FAILED: ("error", 4, "operation_failed"),
}


def _deadline(value: str) -> float:
    """Drain deadline in seconds parsed from a command-line value."""
    seconds = positive_seconds(value)
    if seconds > MAX_DEADLINE_SECONDS:
        raise argparse.ArgumentTypeError(f"Use at most {MAX_DEADLINE_SECONDS:g} seconds")
    return seconds


def _router(value: str) -> str:
    """Router base URL parsed from a command-line value."""
    if not value.startswith(("http://", "https://")) or "@" in value:
        raise argparse.ArgumentTypeError("Use the router's base URL, such as http://host:8000")
    return value.rstrip("/")


def add_commands(commands: Any) -> None:
    """Add `narwhal fleet` and its actions to the parser."""
    fleet = commands.add_parser(
        "fleet",
        help="Report, drain, readmit, reset and watch a deployed fleet at the router that holds "
        "the lease",
        description="Report, drain, readmit, reset and watch a deployed fleet at the router that "
        "holds the lease. status compares the fleet with its fleet file. drain takes engines out "
        "of placement and readmit returns them. reset returns the fleet to its fleet file. watch "
        "redraws the live view of a fleet on SSH hosts. On SSH hosts, the command connects to "
        "each router that the fleet file lists through an SSH forward to its host, and calls a "
        "router from --router directly. On Kubernetes, the fleet controller runs each request.",
        epilog=documentation("reference/cli/fleet.md"),
    )
    verbs = fleet.add_subparsers(dest="action", required=True)
    for name, description in DESCRIPTIONS.items():
        verb = verbs.add_parser(name, help=description, description=description)
        results.add_format(verb)
        if name == "drain":
            verb.add_argument("engines", nargs=1, metavar="ENGINE", help="engine ID")
        if name == "readmit":
            verb.add_argument("engines", nargs="+", metavar="ENGINE", help="engine ID")
        verb.add_argument(
            "--target",
            choices=("ssh", "kubernetes"),
            default="ssh",
            help="target that runs the fleet. With ssh, the command calls the routers over SSH. "
            "With kubernetes, the fleet controller runs the request (default: %(default)s)",
        )
        verb.add_argument(
            "--fleet",
            type=Path,
            metavar="FILE",
            help="fleet file that narwhal deploy reads. On SSH hosts, it lists the routers and "
            "its secrets file has the control token. On Kubernetes, its metadata.namespace "
            "identifies the fleet (default: narwhal-fleet.yaml when it exists and --router, "
            "--namespace and --run are absent)",
        )
        verb.add_argument(
            "--run",
            type=Path,
            help="run directory of narwhal deploy run. On SSH hosts, it contains the fleet file "
            "the routers loaded, which status compares with the fleet and reset returns the "
            "fleet to. drain, readmit and reset append to its action log (default: the run "
            "directory that narwhal deploy creates for the fleet, when it exists)",
        )
        verb.add_argument(
            "--router",
            type=_router,
            action="append",
            default=[],
            metavar="URL",
            help="base URL of a router to call directly, such as the local end of a tunnel. "
            "Applies on SSH hosts and replaces the routers in the fleet file. Repeat the "
            "option for each router of a pair",
        )
        if name == "watch":
            verb.add_argument(
                "--interval",
                type=positive_seconds,
                default=1.0,
                metavar="SECONDS",
                help="seconds between redraws (default: %(default)s)",
            )
            verb.add_argument(
                "--once",
                action="store_true",
                help="print one frame from two readings one interval apart and exit",
            )
            verb.set_defaults(namespace=None, timeout=None)
            continue
        verb.add_argument(
            "--namespace",
            metavar="NAME",
            help="Kubernetes namespace of the fleet. Applies with --target kubernetes (default: "
            "the namespace of the fleet file or of the run directory)",
        )
        if name == "drain":
            verb.add_argument(
                "--deadline",
                type=_deadline,
                metavar="SECONDS",
                help=f"seconds that the router allows the engine to drain, at most "
                f"{MAX_DEADLINE_SECONDS:g} (default: 300)",
            )
            verb.add_argument(
                "--wait",
                action="store_true",
                help="wait until the engine is drained or past its deadline. Applies on SSH hosts",
            )
        verb.add_argument(
            "--timeout",
            type=positive_seconds,
            metavar="SECONDS",
            help="seconds allowed for each router request"
            + (", for the drain to finish with --wait" if name == "drain" else "")
            + " and for the response of the fleet controller "
            f"(default: {TIMEOUT_SECONDS:g})",
        )


def _defaults(args: argparse.Namespace) -> None:
    """Fill in the default fleet file and the run directory that `narwhal deploy` keeps for it."""
    from ..deployment.pipeline import command_rows
    from ..deployment.spec import deploy_init

    named = args.router or getattr(args, "namespace", None) or args.run is not None
    if args.fleet is None and not named and Path(deploy_init.FLEET_FILE).is_file():
        args.fleet = Path(deploy_init.FLEET_FILE)
    if args.run is None and args.fleet is not None and args.fleet.is_file():
        run = command_rows.default_run(args)
        if run.is_dir():
            args.run = run


def _check(args: argparse.Namespace) -> None:
    """Reject options that do not fit the target or the action."""
    _defaults(args)
    if args.action == "watch" and args.target == "kubernetes":
        raise ValueError(
            "watch reads each router's /narwhal/state and /metrics, which the workstation does "
            "not reach on Kubernetes. Watch a Kubernetes fleet in Grafana"
        )
    if args.target == "kubernetes":
        if args.router:
            raise ValueError(
                "--router names a router on SSH hosts; on Kubernetes the controller reaches the "
                "routers"
            )
        if getattr(args, "wait", False):
            raise ValueError(
                "--wait follows a drain on SSH hosts; on Kubernetes run narwhal fleet status "
                "--target kubernetes"
            )
        if args.fleet is None and args.namespace is None and args.run is None:
            raise ValueError(
                "name the fleet with --fleet, --namespace or the --run directory that follows it"
            )
        return
    if args.namespace is not None:
        raise ValueError("--namespace names a Kubernetes fleet; use it with --target kubernetes")
    if args.fleet is None and not args.router:
        raise ValueError(
            "name the fleet with --fleet, or its routers with --router for a fleet started by hand"
        )
    if args.run is not None and args.fleet is None:
        raise ValueError("--run goes with --fleet, the fleet file the run deployed")
    if args.action == "reset" and args.run is None:
        raise ValueError("reset needs --run, whose fleet file the routers loaded")


def _json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def run_engines(directory: Path) -> list[dict[str, Any]]:
    """Engines of the fleet file loaded by the routers of an SSH run."""
    from ..deployment.pipeline import run_record
    from ..deployment.pipeline.runner.contract import check_directory

    check_directory(directory)
    found = run_record.read(directory)
    if found["target"] != "ssh":
        raise ValueError(
            f"{directory} holds a {found['target']} run; give --target {found['target']}"
            if found["target"] == "kubernetes"
            else f"{directory} holds a {found['target']} run, not an SSH one"
        )
    entry = found["stages"].get("fleet-limits")
    if entry is None or entry["status"] != run_record.PASSED:
        raise ValueError(
            f"{directory} records no fleet file the routers loaded; run narwhal deploy run "
            f"--run {directory}"
        )
    return list(_json(directory / entry["directory"] / "fleet.json")["engines"])


def run_variables(directory: Path) -> dict[str, str]:
    """Deployment variables recorded by the `discover` stage of a run."""
    from ..deployment.pipeline import run_record
    from ..deployment.spec.role_env import read_environment

    entry = run_record.read(directory)["stages"].get("discover")
    if entry is None or entry["status"] != run_record.PASSED:
        return {}
    path = directory / entry["directory"] / "config" / "deployment.env"
    return read_environment(path) if path.is_file() else {}


def _loaded(args: argparse.Namespace) -> dict[str, str]:
    """Deployment variables of the fleet file, or none without a fleet file."""
    from ..deployment.spec import fleet_spec
    from ..deployment.spec.inputs import InputError

    if args.fleet is None:
        return {}
    try:
        return fleet_spec.load(args.fleet, target=args.target, environ=os.environ).env
    except InputError as error:
        problems = [fleet_spec.terms(problem) for problem in error.problems]
        raise ValueError(f"{args.fleet}: " + "; ".join(problems)) from None


ROUTERS = (("NARWHAL_ROUTER_URL", "router"), ("NARWHAL_STANDBY_ROUTER_URL", "standby-router"))


def _urls(args: argparse.Namespace, loaded: Mapping[str, str]) -> list[str]:
    """Router URLs from `--router`, or from the fleet file."""
    return list(args.router) or [
        loaded[name].rstrip("/") for name, _ in ROUTERS if loaded.get(name)
    ]


def _logs(directory: Path | None) -> Path:
    """Directory for the logs of the SSH forwards."""
    if directory is None:
        return Path("runs") / f"access-{uuid.uuid4().hex}"
    return directory / "live" / "fleet"


_FORWARD_CAUSE = re.compile(r": (ssh exited -?\d+|no forward listened within [0-9.]+s); inspect ")


class Unreachable(Exception):
    """Error for a router that the SSH forward cannot reach."""

    pass


@dataclasses.dataclass(frozen=True)
class Reach:
    """SSH forwards to the routers and the local socket of each router URL."""

    sockets: Mapping[str, Path]
    held: Sequence[Any]

    def check(self) -> None:
        """Raise when an SSH forward has ended."""
        from ..deployment.pipeline.commands import RemoteError

        for item in self.held:
            try:
                item.check()
            except RemoteError as error:
                raise _unreachable(error) from None


def _unreachable(error: Exception) -> Unreachable:
    """Error that names the host, the cause from the forward log and the log to inspect."""
    context = getattr(error, "context", {})
    host, log = context.get("host", "a router's host"), context.get("log", "")
    ended = _FORWARD_CAUSE.search(str(error))
    said = ""
    with contextlib.suppress(OSError):
        lines = Path(log).read_text(errors="replace").splitlines() if log else []
        last = max(
            (n for n, line in enumerate(lines) if line.startswith("[forwards of ")), default=-1
        )
        written = [
            line.strip()
            for line in lines[last + 2 :]
            if line.strip() and not line.startswith("exit=")
        ]
        said = written[-1] if last >= 0 and written else ""
    cause = "; ".join(part for part in (said, ended[1] if ended else "") if part)
    return Unreachable(
        f"cannot reach the router on {host} over SSH: {cause or error}"
        + (f"; inspect {log}" if log else "")
    )


@contextlib.contextmanager
def forwarded(env: Mapping[str, str], logs: Path) -> Iterator[Reach]:
    """Hold an SSH forward to each router that the fleet file names."""
    from ..deployment.pipeline.commands import RemoteError
    from ..deployment.provision import discovery
    from ..deployment.spec.hosts import SSH

    hosts = discovery.derive_hosts(env)
    ssh = SSH(env, logs)
    sockets: dict[str, Path] = {}
    held = []
    with contextlib.ExitStack() as stack:
        for name, role in ROUTERS:
            url = env.get(name, "").rstrip("/")
            if not url:
                continue
            host = next((found for found in hosts if role in found.roles), None)
            origin = urlsplit(url)
            if host is None or not origin.hostname:
                raise ValueError(f"the fleet file names no host for the {role} at {url}")
            port = origin.port or (443 if origin.scheme == "https" else 80)
            try:
                item = stack.enter_context(
                    ssh.forward(host, "fleet", {role: (origin.hostname, port)})
                )
            except RemoteError as error:
                raise _unreachable(error) from None
            held.append(item)
            sockets[url] = item.sockets[role]
        yield Reach(sockets, held)


def _token(args: argparse.Namespace, loaded: Mapping[str, str]) -> str:
    """Control token from the fleet's secrets file, or else from the environment."""
    token = loaded.get(ROUTER_TOKEN_ENV) if args.fleet is not None else None
    if token is None:
        token = os.environ.get(ROUTER_TOKEN_ENV, "")
    return read_token({ROUTER_TOKEN_ENV: token})


async def _perform(
    args: argparse.Namespace,
    urls: Sequence[str],
    fleet_engines: Sequence[Mapping[str, Any]] | None,
    token: str,
    timeout: float,
    env: Mapping[str, str],
    sockets: Mapping[str, Path] | None = None,
) -> dict[str, Any]:
    """Run the action through a router client."""
    async with RouterClient(
        urls, timeout_s=timeout, headers=headers(token), sockets=sockets
    ) as client:
        return await actions.perform(
            args.action,
            client,
            engines=list(getattr(args, "engines", [])),
            fleet_engines=fleet_engines,
            deadline_s=getattr(args, "deadline", None),
            wait=bool(getattr(args, "wait", False)),
            timeout_s=timeout,
            env=env,
        )


def _ssh(args: argparse.Namespace, timeout: float) -> dict[str, Any]:
    """Run the action at the routers of a fleet on SSH hosts."""
    from ..deployment.pipeline import run_record
    from ..deployment.spec import fleet_spec

    loaded = _loaded(args)
    token = _token(args, loaded)
    urls = _urls(args, loaded)
    directory = None if args.run is None else args.run.resolve()
    engines = None if directory is None else run_engines(directory)
    env: Mapping[str, str] = (
        os.environ if directory is None else {**os.environ, **loaded, **run_variables(directory)}
    )

    def perform() -> dict[str, Any]:
        if args.router:
            return asyncio.run(_perform(args, urls, engines, token, timeout, env))
        logs = _logs(directory)
        with forwarded({**fleet_spec.workstation(os.environ), **loaded}, logs) as reach:
            document = asyncio.run(
                _perform(args, urls, engines, token, timeout, env, reach.sockets)
            )
            if document.get("outcome") == actions.FAILED:
                reach.check()
            return document

    if directory is None or args.action == "status":
        return perform()
    with run_record.locked(directory):
        return perform()


def _kubernetes(args: argparse.Namespace, timeout: float) -> dict[str, Any]:
    """Send the action as a request to the fleet controller of a Kubernetes fleet."""
    from ..deployment.kubernetes import cli as kubernetes_cli
    from ..deployment.kubernetes import cluster as cluster_client
    from ..deployment.pipeline.runner.contract import check_directory
    from ..deployment.spec import fleet_spec
    from ..deployment.spec.fleet_resource import identity as fleet_resource

    env = fleet_spec.workstation(os.environ)
    namespace = _loaded(args).get(cluster_client.NAMESPACE)
    if args.namespace and namespace and args.namespace != namespace:
        raise ValueError(
            f"--namespace {args.namespace} differs from the fleet file's metadata.namespace; "
            "give one of them"
        )
    namespace = namespace or args.namespace
    session: kubernetes_cli.Session | None = None
    if args.run is not None:
        directory = args.run.resolve()
        check_directory(directory)
        followed = kubernetes_cli.Session(directory, {**env, cluster_client.NAMESPACE: ""})
        bound = followed.binding()
        if bound is None:
            raise ValueError(
                f"{directory} follows no {fleet_resource.KIND}; leave out --run, or name the run "
                "directory narwhal deploy run --target kubernetes made"
            )
        namespace = namespace or str(bound.get("namespace") or "")
        session = kubernetes_cli.Session(directory, {**env, cluster_client.NAMESPACE: namespace})
        session.check_bound(session.live())
    else:
        logs = Path("runs") / f"access-{uuid.uuid4().hex}" / kubernetes_cli.KUBECTL_LOGS
        session = kubernetes_cli.Session(
            Path("runs"), {**env, cluster_client.NAMESPACE: str(namespace)}, logs=logs.resolve()
        )
    request, document = session.fleet_request(
        args.action,
        list(getattr(args, "engines", [])),
        getattr(args, "deadline", None),
        timeout,
    )
    return {**document, "nonce": request.nonce, "namespace": namespace}


def _follow(args: argparse.Namespace, once: bool) -> dict[str, Any]:
    """Show the live view of the router in control and return the last frame."""
    from ..deployment.spec import fleet_spec
    from ..dev import watch

    loaded = _loaded(args)
    token = _token(args, loaded)
    urls = _urls(args, loaded)
    directory = None if args.run is None else args.run.resolve()
    with contextlib.ExitStack() as stack:
        sockets: Mapping[str, Path] | None = None
        check = None
        if not args.router:
            env = {**fleet_spec.workstation(os.environ), **loaded}
            reach = stack.enter_context(forwarded(env, _logs(directory)))
            sockets, check = reach.sockets, reach.check
        client = RouterClient(urls, timeout_s=READ_SECONDS, headers=headers(token), sockets=sockets)
        reader = stack.enter_context(Reader(client, check=check))
        context = watch.Context(
            instance=directory or args.fleet,
            router=reader.url,
            model=loaded.get("NARWHAL_ENGINE_MODEL_NAME"),
            slots=None,
            interval=args.interval,
        )
        shown = watch.follow(
            reader.url,
            context,
            once=once,
            fetch=reader.fetch,
            title="narwhal fleet watch",
            source=lambda: reader.url,
        )
        return {"router": reader.url, **shown}


def _watch(args: argparse.Namespace) -> int:
    """Run `narwhal fleet watch` and return its exit status."""
    from ..dev import watch

    context = "fleet watch"
    once = args.once or results.json_mode()
    try:
        _check(args)
        shown = _follow(args, once)
    except KeyboardInterrupt:
        if results.json_mode():
            raise
        return 130
    except Unreachable as error:
        return _failed("operation_failed", error)
    except httpx.HTTPError as error:
        return _failed(
            "no_controller" if isinstance(error, NoController) else "operation_failed", error
        )
    except (ValueError, KeyError, TypeError, FileNotFoundError) as error:
        if results.json_mode():
            raise
        return failure("narwhal", context, error, 2)
    except OSError as error:
        if results.json_mode():
            raise
        return failure("narwhal", context, error, 4)
    document = {
        "target": args.target,
        "run": None if args.run is None else str(args.run.resolve()),
        **shown,
    }
    results.set_data(document)
    if once:
        print(watch.render(shown, document["router"], "narwhal fleet watch"), end="")
    return 0


def _failed(code: str, error: Exception) -> int:
    """Record a failed `watch` and return its exit status."""
    results.record_error(code, str(error), stage="watch")
    results.set_status("error")
    print(f"narwhal: fleet watch: {error}", file=sys.stderr)
    return 4


def relaunch_hint(document: Mapping[str, Any], engine: str) -> str:
    """Instruction to relaunch an engine whose peers cannot transfer KV to it."""
    if document.get("target") == "kubernetes":
        return (
            f"{engine} needs a relaunch: its peers' KV transfers to its process fail, as after "
            "a long freeze. Delete its engine pod; the controller's next pass starts it "
            "again and readmits it."
        )
    run = document.get("run") or "<run>"
    return (
        f"{engine} needs a relaunch: its peers' KV transfers to its process fail, as after a "
        f"long freeze. Stop its container on its host, then run narwhal deploy run --run {run}."
    )


# The router keeps a drained engine in its draining set, which the state already names.
DRAIN_STATES = ("draining", "drained", "deadline_exceeded")


def _print(document: Mapping[str, Any]) -> None:
    """Print an action document as text."""
    if document["action"] == "status":
        for router in document.get("routers") or []:
            state = "ready" if router["ready"] else f"not ready ({router['reason'] or 'no reason'})"
            holder = " holds the lease," if router["url"] == document.get("router") else ""
            print(f"Router {router['url']}:{holder} {state}")
        membership = document.get("membership")
        if membership is not None:
            lease = document.get("lease") or {}
            generation = membership["generation"]
            print(f"Lease epoch {lease.get('epoch')}; membership generation {generation}")
            for row in membership["engines"]:
                flags = [
                    name
                    for name in ("ejected", "draining", "quarantined", "leaving")
                    if row[name] and not (name == "draining" and row["state"] in DRAIN_STATES)
                ]
                placed = "in placement" if row["accepts_new"] else "out of placement"
                extra = f", {', '.join(flags)}" if flags else ""
                print(f"  {row['engine']}: {row['role']}, {row['state']}, {placed}{extra}")
        found = document.get("differences")
        if found:
            print("Differs from the fleet file:")
            for row in found:
                detail = f": {row['error']}" if row.get("error") else ""
                print(f"  {row['engine']}: {row['difference'].replace('_', ' ')}{detail}")
                if row.get("relaunch"):
                    print(f"    {relaunch_hint(document, row['engine'])}")
        elif found is not None and membership is not None:
            print("Every engine matches the fleet file.")
        return
    for change in document.get("changes") or []:
        where = f" at {change['router']}" if change.get("router") else ""
        line = f"{change['action']} {change['engine']}{where}: {change['outcome']}"
        if change.get("reason"):
            line += f" ({change['reason']})"
        if change.get("error"):
            line += f": {change['error']}"
        print(line)
    for row in document.get("differences") or []:
        print(f"  {row['engine']} still differs from the fleet file: {row['difference']}")


def run(args: argparse.Namespace) -> int:
    """Run the selected `narwhal fleet` action, log it and return its exit status."""
    results.set_operation("fleet " + args.action)
    if args.action == "watch":
        return _watch(args)
    context = f"fleet {args.action}"
    timeout = args.timeout or TIMEOUT_SECONDS
    started = datetime.now(UTC).isoformat()
    from ..deployment.kubernetes import cli as kubernetes_cli
    from ..deployment.kubernetes.target import deployment as kubernetes_target
    from ..deployment.pipeline.run_record import RunLocked

    try:
        _check(args)
        if args.run is not None and args.action != "status":
            results.add_artifact("action_log", record.path(args.run.resolve()))
        if args.target == "kubernetes":
            document = _kubernetes(args, timeout)
        else:
            document = _ssh(args, timeout)
    except (RunLocked, Unreachable) as error:
        results.record_error("operation_failed", str(error), stage=args.action)
        results.set_status("error")
        print(f"narwhal: {context}: {error}", file=sys.stderr)
        return 4
    except kubernetes_cli.FleetRequestError as error:
        kind = "follow_timeout" if error.timeout else "operation_failed"
        results.record_error(kind, str(error), stage=args.action)
        results.set_status("error")
        print(f"narwhal: {context}: {error}", file=sys.stderr)
        return 4
    except kubernetes_target.ClusterError as error:
        if results.json_mode():
            raise
        return failure("narwhal", context, error, 4)
    except (ValueError, KeyError, TypeError, FileNotFoundError) as error:
        if results.json_mode():
            raise
        return failure("narwhal", context, error, 2)
    except OSError as error:
        if results.json_mode():
            raise
        return failure("narwhal", context, error, 4)
    document = {
        "target": args.target,
        "run": None if args.run is None else str(args.run.resolve()),
        "at": started,
        **document,
        "finished_at": datetime.now(UTC).isoformat(),
    }
    if args.run is not None and args.action != "status":
        record.append(args.run.resolve(), document)
    _print(document)
    results.set_data(document)
    status, code, error_code = OUTCOMES[str(document.get("outcome"))]
    if error_code is not None:
        if status == "error" and document.get("router") is None:
            error_code = "no_controller"
        message = document.get("error") or "the fleet differs from its fleet file"
        results.record_error(error_code, str(message), stage=args.action)
        print(f"narwhal: {context}: {message}", file=sys.stderr)
    results.set_status(status)
    return code
