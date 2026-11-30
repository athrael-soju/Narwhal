"""`narwhal fleet`: read and change a deployed fleet at the router that controls it.

On SSH hosts the workstation calls the routers itself: those the fleet file names, or each
`--router` URL, such as a tunnel's or one of a fleet started by hand. Its actions carry the
router control token from the fleet file's secrets file, or from `NARWHAL_ROUTER_TOKEN`
without one. The run directory gives the fleet file the routers loaded. On Kubernetes the
command sets the fleet's `<GROUP>/fleet-request` annotation and reads the controller's answer
from the fleet's status.

Each drain, readmit and reset appends its result document to `<run>/fleet/actions.jsonl`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .. import command_results as results
from ..cli_errors import failure
from ..deployment.kubernetes_fleet import MAX_DEADLINE_SECONDS
from ..serving.control_token import ROUTER_TOKEN_ENV, headers, read_token, token_problem
from . import actions, record
from .routers import RouterClient

TIMEOUT_SECONDS = 600.0
DESCRIPTIONS = {
    "status": "Print the fleet's membership, the router that holds the lease, whether each "
    "router is ready, and every engine that differs from the fleet file.",
    "drain": "Take each engine out of placement with the router's lifecycle drain, one request "
    "per engine, at the router that controls the fleet.",
    "readmit": "Return each drained or blocked engine to placement once the router's "
    "readmission checks pass, one request per engine.",
    "reset": "Return the fleet to its fleet file: readmit each drained or blocked engine and "
    "join each engine the file names that is not a member, reporting each change. Members the "
    "file does not name stay.",
}
# Each outcome's command status, exit code and error code.
OUTCOMES: dict[str, tuple[str, int, str | None]] = {
    actions.OK: ("success", 0, None),
    actions.DEGRADED: ("degraded", 3, "fleet_differs"),
    actions.REFUSED: ("failed_gate", 1, "router_refused"),
    actions.FAILED: ("error", 4, "operation_failed"),
}


def _seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Use a number of seconds") from None
    if not (math.isfinite(seconds) and 0 < seconds < 10**7):
        raise argparse.ArgumentTypeError("Use a positive number of seconds")
    return seconds


def _deadline(value: str) -> float:
    seconds = _seconds(value)
    # A Kubernetes request holds the same bound, so a deadline means the same on either target.
    if seconds > MAX_DEADLINE_SECONDS:
        raise argparse.ArgumentTypeError(f"Use at most {MAX_DEADLINE_SECONDS:g} seconds")
    return seconds


def _router(value: str) -> str:
    if not value.startswith(("http://", "https://")) or "@" in value:
        raise argparse.ArgumentTypeError("Use the router's base URL, such as http://host:8000")
    return value.rstrip("/")


def add_commands(commands: Any) -> None:
    """Register `fleet` beneath the installed root command."""
    fleet = commands.add_parser(
        "fleet",
        help="Read, drain, readmit and reset a deployed fleet at the router that controls it",
        description="Act on a deployed fleet at the router that holds the lease. status reports "
        "the fleet against its fleet file, drain and readmit take engines out of placement and "
        "back, and reset returns the fleet to its fleet file. On SSH hosts the routers come from "
        "the fleet file, or from --router; on Kubernetes the fleet controller runs each "
        "request.",
        epilog="Documentation: https://athrael-soju.github.io/Narwhal/cli/Fleet/",
    )
    verbs = fleet.add_subparsers(dest="action", required=True)
    for name, description in DESCRIPTIONS.items():
        verb = verbs.add_parser(name, help=description, description=description)
        results.add_format(verb)
        if name in ("drain", "readmit"):
            verb.add_argument("engines", nargs="+", metavar="ENGINE", help="engine ID")
        verb.add_argument(
            "--target",
            choices=("ssh", "kubernetes"),
            default="ssh",
            help="where the fleet runs: SSH hosts, whose routers this command calls, or a "
            "Kubernetes cluster, whose fleet controller runs the request (default: %(default)s)",
        )
        verb.add_argument(
            "--fleet",
            type=Path,
            metavar="FILE",
            help="the fleet file narwhal deploy reads: on SSH hosts it names the routers and its "
            "secrets file holds the control token; on Kubernetes its metadata.namespace names "
            "the fleet (default: narwhal-fleet.yaml, where it exists and neither --router, "
            "--namespace nor --run is given)",
        )
        verb.add_argument(
            "--run",
            type=Path,
            help="run directory of narwhal deploy run: the fleet file its routers loaded, which "
            "status compares and reset returns to, and where the action log goes (default: the "
            "one narwhal deploy keeps for the fleet, where it exists)",
        )
        verb.add_argument(
            "--router",
            type=_router,
            action="append",
            default=[],
            metavar="URL",
            help="on SSH hosts, a router to call in place of those the fleet file names, such as "
            "a tunnel's or one of a fleet started by hand; repeat for each router of a pair",
        )
        verb.add_argument(
            "--namespace",
            metavar="NAME",
            help="on Kubernetes without --fleet, the namespace whose fleet to act on (default: "
            "the one the run directory follows)",
        )
        if name == "drain":
            verb.add_argument(
                "--deadline",
                type=_deadline,
                metavar="SECONDS",
                help="the router's drain deadline for each engine (default: the router's 300)",
            )
            verb.add_argument(
                "--wait",
                action="store_true",
                help="on SSH hosts, wait until each engine is drained or past its deadline",
            )
        verb.add_argument(
            "--timeout",
            type=_seconds,
            metavar="SECONDS",
            help=f"how long each request, wait or controller answer may take (default: "
            f"{TIMEOUT_SECONDS:g})",
        )


def _defaults(args: argparse.Namespace) -> None:
    """The fleet file and run directory narwhal deploy uses by default, where they exist and
    nothing else names the fleet: `narwhal-fleet.yaml`, and the run directory under
    `.narwhal/runs` that deploy keeps for it."""
    from ..deployment import cli as deploy_cli
    from ..deployment import deploy_init

    named = args.router or getattr(args, "namespace", None) or args.run is not None
    if args.fleet is None and not named and Path(deploy_init.FLEET_FILE).is_file():
        args.fleet = Path(deploy_init.FLEET_FILE)
    if args.run is None and args.fleet is not None and args.fleet.is_file():
        run = deploy_cli._default_run(args)
        if run.is_dir():
            args.run = run


def _check(args: argparse.Namespace) -> None:
    """Refuse options that do not go together."""
    _defaults(args)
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
    """The engines of the fleet file the SSH run's `fleet-limits` stage wrote, which its
    routers loaded."""
    from ..deployment import run_record
    from ..deployment.runner import check_directory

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
    """The variables the SSH run's `discover` stage derived, such as each engine's
    `NARWHAL_NODE_<n>_URL`, which the run resolved its fleet file's references with."""
    from ..deployment import run_record
    from ..deployment.role_env import read_environment

    entry = run_record.read(directory)["stages"].get("discover")
    if entry is None or entry["status"] != run_record.PASSED:
        return {}
    path = directory / entry["directory"] / "config" / "deployment.env"
    return read_environment(path) if path.is_file() else {}


def _loaded(args: argparse.Namespace) -> dict[str, str]:
    """The variables the fleet file gives its target, or {} without one."""
    from ..deployment import fleet_spec
    from ..deployment.deploy import InputError

    if args.fleet is None:
        return {}
    try:
        return fleet_spec.load(args.fleet, target=args.target, environ=os.environ).env
    except InputError as error:
        problems = [fleet_spec.terms(problem) for problem in error.problems]
        raise ValueError(f"{args.fleet}: " + "; ".join(problems)) from None


async def _perform(
    args: argparse.Namespace,
    urls: Sequence[str],
    fleet_engines: Sequence[Mapping[str, Any]] | None,
    token: str,
    timeout: float,
    env: Mapping[str, str],
) -> dict[str, Any]:
    async with RouterClient(
        urls, timeout_s=timeout, headers=headers(token) if token else None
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
    from ..deployment import run_record

    loaded = _loaded(args)
    token = loaded.get(ROUTER_TOKEN_ENV) if args.fleet is not None else None
    if token is None:
        token = os.environ.get(ROUTER_TOKEN_ENV, "")
    if args.action != "status" or not token_problem(token):
        token = read_token({ROUTER_TOKEN_ENV: token})
    urls = list(args.router) or [
        loaded[name].rstrip("/")
        for name in ("NARWHAL_ROUTER_URL", "NARWHAL_STANDBY_ROUTER_URL")
        if loaded.get(name)
    ]
    if args.run is None:
        return asyncio.run(_perform(args, urls, None, token, timeout, os.environ))
    directory = args.run.resolve()
    engines = run_engines(directory)
    # Resolve the fleet file's references as the deploy did: discovery's derived variables
    # over the fleet file's over the shell's.
    env = {**os.environ, **loaded, **run_variables(directory)}
    if args.action == "status":
        return asyncio.run(_perform(args, urls, engines, token, timeout, env))
    # An action never interleaves with narwhal deploy run on the same run.
    with run_record.locked(directory):
        return asyncio.run(_perform(args, urls, engines, token, timeout, env))


def _kubernetes(args: argparse.Namespace, timeout: float) -> dict[str, Any]:
    from ..deployment import fleet_resource, fleet_spec, kubernetes_cli, kubernetes_target
    from ..deployment.runner import check_directory

    env = fleet_spec.workstation(os.environ)
    namespace = _loaded(args).get(kubernetes_target.NAMESPACE)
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
        followed = kubernetes_cli.Session(directory, {**env, kubernetes_target.NAMESPACE: ""})
        bound = followed.binding()
        if bound is None:
            raise ValueError(
                f"{directory} follows no {fleet_resource.KIND}; leave out --run, or name the run "
                "directory narwhal deploy run --target kubernetes made"
            )
        namespace = namespace or str(bound.get("namespace") or "")
        session = kubernetes_cli.Session(directory, {**env, kubernetes_target.NAMESPACE: namespace})
        session.check_bound(session.live())
    else:
        # Without a run directory, each kubectl call logs where narwhal deploy status logs.
        logs = Path("runs") / f"access-{uuid.uuid4().hex}" / kubernetes_cli.KUBECTL_LOGS
        session = kubernetes_cli.Session(
            Path("runs"), {**env, kubernetes_target.NAMESPACE: str(namespace)}, logs=logs.resolve()
        )
    request, document = session.fleet_request(
        args.action,
        list(getattr(args, "engines", [])),
        getattr(args, "deadline", None),
        timeout,
    )
    return {**document, "nonce": request.nonce, "namespace": namespace}


def relaunch_hint(document: Mapping[str, Any], engine: str) -> str:
    """What brings back an engine whose KV transfers fail under its own process: a new
    process, which registers a new transfer agent with its peers."""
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


def _print(document: Mapping[str, Any]) -> None:
    """Print the result for a person: the routers and engines for status, each change for an
    action."""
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
                    name for name in ("ejected", "draining", "quarantined", "leaving") if row[name]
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
    """Run one `narwhal fleet` verb and return its exit code."""
    results.set_operation("fleet " + args.action)
    context = f"fleet {args.action}"
    timeout = args.timeout or TIMEOUT_SECONDS
    started = datetime.now(UTC).isoformat()
    from ..deployment import kubernetes_cli, kubernetes_target
    from ..deployment.runner import RunLocked

    try:
        _check(args)
        if args.run is not None and args.action != "status":
            results.add_artifact("action_log", record.path(args.run.resolve()))
        if args.target == "kubernetes":
            document = _kubernetes(args, timeout)
        else:
            document = _ssh(args, timeout)
    except RunLocked as error:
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
