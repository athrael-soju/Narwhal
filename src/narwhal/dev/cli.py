from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
from importlib import metadata
from pathlib import Path

import httpx

from .. import command_results as results
from ..cli_errors import failure
from ..cli_support import add_version_argument
from ..deployment.deploy import InputError
from . import ask, demo, lifecycle, watch
from . import target as local_target


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    selected, _ = results.output_arguments(arguments)
    return results.invoke(
        "narwhal",
        arguments,
        _main,
        operation="dev",
        capture_child_stdout=selected[:1] not in (["config"], ["diagnostics"]),
    )


def _main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="narwhal",
        description="Deploy a fleet to SSH hosts, a Kubernetes cluster or this workstation. Act on "
        "a deployed fleet. Exercise a workstation's fleet. Inspect fleet files and collect "
        "diagnostics",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Documentation: https://athrael-soju.github.io/Narwhal/CLI-Reference/\n\n"
            "Installed commands:\n"
            "  narwhal          Deploy and act on a fleet, exercise a workstation's fleet, inspect "
            "fleet files and collect diagnostics\n"
            "  narwhal-engine   Prepare and launch checked engine processes\n"
            "  narwhal-check    Run deployment preflight gates\n"
            "  narwhal-attest   Serve engine identity and attestation for one engine\n"
            "  narwhal-serve    Run a Narwhal router\n"
            "  narwhal-profile  Measure engine service curves and write router profiles\n"
            "  narwhal-witness  Hold the lease a router pair on SSH hosts elects through"
        ),
    )
    add_version_argument(parser)
    results.add_format(parser)
    commands = parser.add_subparsers(dest="command", required=True)
    from ..config import cli as config_cli
    from ..deployment import cli as deploy_cli
    from ..diagnostics import bundle
    from ..fleet import cli as fleet_cli

    config_cli.configure_parser(commands.add_parser("config", help="Inspect fleet files offline"))
    bundle.add_commands(commands)
    deploy_cli.add_commands(commands)
    fleet_cli.add_commands(commands)
    dev = commands.add_parser(
        "dev",
        help="Exercise a fleet that narwhal deploy runs on this workstation",
        description="Exercise a fleet that narwhal deploy run --target local runs on this "
        "workstation. ask sends prompts through the router of the fleet. watch shows the role and "
        "load of each engine. demo writes the fleet file, starts the fleet if it is not up and "
        "shows roles change under load. setup, init, up, verify, status and down are retired. "
        "Each names the narwhal deploy command that replaces it and exits 2.",
        epilog="Documentation: https://athrael-soju.github.io/Narwhal/cli/Dev/",
    )
    actions = dev.add_subparsers(dest="action", required=True)
    descriptions = {
        "ask": "Send one prompt through a launched fleet's router and report the reply, its "
        "time to first token, its tokens per second and the engines that served it; or send "
        "--repeat built-in prompts at --concurrency and report the spread.",
        "watch": "Redraw each engine's role and requests in flight, the time to first token and "
        "time per output token at the median and the 95th percentile, the throughput and the "
        "role switches of a launched fleet, from the router's state and metrics.",
        "demo": "Write the fleet file when the run directory holds none, start the fleet when "
        "it is not up, then send long replies and then long prompts at --concurrency for "
        "--phase-seconds each while the live view shows the engines change roles; reports the "
        "requests each phase sent and failed, the role switches and the final split.",
    }
    for name, description in descriptions.items():
        action = actions.add_parser(name, help=description, description=description)
        results.add_format(action)
        action.add_argument(
            "--run",
            type=Path,
            default=local_target.DEFAULT_RUN,
            help="the fleet's run directory (default: %(default)s)",
        )
        action.add_argument(
            "--instance", type=Path, help="retired: name the run directory with --run"
        )
        if name == "demo":
            action.add_argument(
                "--concurrency",
                type=int,
                default=demo.CONCURRENCY,
                help="requests in flight at once (default: %(default)s)",
            )
            action.add_argument(
                "--phase-seconds",
                type=float,
                default=demo.PHASE_SECONDS,
                help="seconds of long replies, then of long prompts (default: %(default)s)",
            )
            action.add_argument(
                "--model-name",
                help="when demo writes the fleet file, the served name of the model. Choose one of "
                "the installed templates whose engines start directly (default: the default "
                "template's model)",
            )
            action.add_argument(
                "--accelerator",
                help="when demo writes the fleet file, the engine build to download. auto selects "
                "a build by the host's devices. none keeps the model on the CPU. Another value "
                "names a build that the template pins (default: auto)",
            )
            action.add_argument(
                "--engine-count",
                type=int,
                help="when demo writes the fleet file, the number of engines, from 2 to 8 "
                "(default: the template's, 4)",
            )
            action.add_argument(
                "--port-base",
                type=int,
                help="when demo writes the fleet file, the TCP port of the router. Engine ports "
                "start one above it (default: router 18000, engines from 18101)",
            )
        if name in ("watch", "demo"):
            action.add_argument(
                "--interval",
                type=float,
                default=1.0,
                help="seconds between redraws (default: %(default)s)",
            )
        if name == "watch":
            action.add_argument(
                "--once", action="store_true", help="print one frame as the result and exit"
            )
        if name == "ask":
            action.add_argument("prompt", nargs="?", help="one prompt to send")
            action.add_argument(
                "--repeat",
                type=int,
                help="send this many requests. Each request uses the prompt when one is given, "
                "and the built-in prompts otherwise",
            )
            action.add_argument(
                "--concurrency",
                type=int,
                default=1,
                help="requests in flight at once with --repeat (default: %(default)s)",
            )
            action.add_argument(
                "--max-tokens",
                type=int,
                default=128,
                help="output token limit of each request (default: %(default)s)",
            )
    for name, replacement in RETIRED.items():
        retired = actions.add_parser(
            name,
            help=f"Retired: use {replacement}",
            description=f"Retired. Use {replacement}.",
            add_help=False,
        )
        retired.add_argument("rest", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
    if (found := _retired_action(argv)) is not None:
        return _retired(*found)
    args = parser.parse_args(argv)
    watching = args.command == "dev" and args.action in ("watch", "demo")
    if watching and not (math.isfinite(args.interval) and args.interval > 0):
        parser.error("--interval must be a positive number")
    demoing = args.command == "dev" and args.action == "demo"
    if demoing and not (
        args.concurrency >= 1 and math.isfinite(args.phase_seconds) and args.phase_seconds > 0
    ):
        parser.error("--concurrency and --phase-seconds must be positive")
    if args.command == "dev" and args.action == "ask":
        if args.prompt is None and args.repeat is None:
            parser.error("dev ask takes a prompt, --repeat for the built-in prompts, or both")
        if min(1 if args.repeat is None else args.repeat, args.concurrency, args.max_tokens) < 1:
            parser.error("--repeat, --concurrency and --max-tokens must be positive")
    if args.command == "config":
        return config_cli.run(args)
    if args.command == "diagnostics":
        return bundle.run(args)
    if args.command == "deploy":
        return deploy_cli.run(args)
    if args.command == "fleet":
        return fleet_cli.run(args)
    results.set_operation("dev " + args.action)
    if args.instance is not None:
        return _refused(
            args.action,
            f"--instance is retired; name the run directory with --run {args.instance}",
        )
    root = args.run.expanduser().absolute()
    results.set_data({"run": str(root)})
    for name in ("instance.json", "lifecycle.json", "fleet.json"):
        results.add_artifact(name.removesuffix(".json"), root / name)
    context = f"dev {args.action} {root}"
    if args.action != "demo":
        try:
            try:
                lifecycle.instance(root)
            except FileNotFoundError:
                if (root / "instance.json").exists():
                    raise
                raise FileNotFoundError(
                    f"no fleet here; start one with narwhal deploy run --target local --run {root}"
                ) from None
        except (OSError, ValueError, KeyError, TypeError) as exc:
            if results.json_mode():
                raise
            return failure("narwhal", f"{context}: load instance", exc, 2)
    try:
        if args.action == "watch":
            # A result document describes one frame, so a JSON result takes a single reading.
            once = args.once or results.json_mode()
            result = watch.run(root, interval=args.interval, once=once)
            results.set_data(result)
            if once:
                print(json.dumps(result, indent=2))
            return 0
        if args.action == "ask":
            result = ask.run(
                root,
                prompt=args.prompt,
                repeat=args.repeat,
                concurrency=args.concurrency,
                max_tokens=args.max_tokens,
            )
        else:
            result = _demo(root, args)
        results.set_data(result)
        failed = result.get("failed")
        if failed:
            results.set_status("failed_gate")
            results.record_error("gate_failed", f"{failed} of {result['requests']} requests failed")
        print(json.dumps(result, indent=2))
        return 1 if failed else 0
    except metadata.PackageNotFoundError as exc:
        results.record_error("runtime_package_missing", str(exc), stage="runtime-package")
        return failure("narwhal", f"{context}: load runtime package", exc, 2)
    except InputError as exc:
        if results.json_mode():
            raise
        return failure(
            "narwhal", f"{context}: read the fleet file", ValueError("; ".join(exc.problems)), 2
        )
    except lifecycle.LifecycleDocumentError as exc:
        if results.json_mode():
            raise
        return failure("narwhal", f"{context}: load lifecycle", exc, 2)
    except (KeyError, TypeError) as exc:
        if results.json_mode():
            raise
        return failure("narwhal", f"{context}: read instance input", exc, 2)
    except (
        OSError,
        ValueError,
        lifecycle.LifecycleOperationError,
        httpx.HTTPError,
        subprocess.SubprocessError,
    ) as exc:
        if results.json_mode():
            raise
        return failure("narwhal", context, exc, 1)


# Each retired subcommand, and the command that replaces it.
RETIRED = {
    "setup": "narwhal deploy init --target local",
    "init": "narwhal deploy init --target local --template NAME",
    "up": "narwhal deploy run --target local",
    "verify": "narwhal deploy run --target local, whose last stage verifies the fleet",
    "status": "narwhal deploy status --target local",
    "down": "narwhal deploy down --target local",
}


def _retired_action(argv: list[str]) -> tuple[str, list[str]] | None:
    """Return a retired `narwhal dev` subcommand and the arguments after it, or None.

    Only the --format option of the root command may come before `dev`.
    """
    if "dev" not in argv:
        return None
    start = argv.index("dev")
    if not set(argv[:start]) <= {"--format", "json", "text"} or start + 1 >= len(argv):
        return None
    action = argv[start + 1]
    return (action, argv[start + 2 :]) if action in RETIRED else None


def _refused(action: str, message: str) -> int:
    results.record_error("invalid_input", message)
    results.set_status("invalid_input")
    print(f"narwhal: dev {action}: {message}", file=sys.stderr)
    return 2


def _retired(action: str, rest: list[str]) -> int:
    """Name the command that replaces a retired subcommand, and refuse it."""
    results.set_operation("dev " + action)
    replacement = RETIRED[action]
    if action == "down" and "--remove" in rest:
        replacement += " --delete"
    if "--instance" in rest and rest.index("--instance") + 1 < len(rest):
        replacement += f" --run {rest[rest.index('--instance') + 1]}"
    return _refused(action, f"narwhal dev {action} is retired; run {replacement}")


def _demo(root: Path, args: argparse.Namespace) -> dict:
    """Write the fleet file if there is none, start the fleet if it is down, and run the demo load.

    The load runs under the live view.
    """
    path = root / local_target.FLEET_FILE
    fields = {
        field: value
        for field, value in (
            ("accelerator", args.accelerator),
            ("engineCount", args.engine_count),
            ("portBase", args.port_base),
        )
        if value is not None
    }
    if not path.exists():
        name = local_target.template_for_model(args.model_name) if args.model_name else None
        print(f"writing {path} ...", file=sys.stderr, flush=True)
        local_target.init(root, template_name=name, local=fields)
    elif fields or args.model_name:
        raise InputError(
            [
                f"{path} already sets the fleet; edit its spec.local in place of --model-name, "
                "--accelerator, --engine-count and --port-base"
            ]
        )
    fleet = local_target.load(path)
    # The recorded phase stays `ready` after the processes end, so the live status decides.
    if not local_target.prepared(fleet, root) or lifecycle.status(root)["status"] != "ready":
        print("starting the fleet ...", file=sys.stderr, flush=True)
        local_target.run(fleet, root)
    return demo.run(
        root, seconds=args.phase_seconds, concurrency=args.concurrency, interval=args.interval
    )


if __name__ == "__main__":
    raise SystemExit(main())
