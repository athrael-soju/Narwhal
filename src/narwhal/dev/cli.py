"""The `narwhal dev` command: `ask`, `watch` and `demo` on the fleet of a workstation."""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
from importlib import metadata
from pathlib import Path
from typing import Any

import httpx

from .. import command_results as results
from ..cli_support import documentation, failure
from ..deployment.spec.inputs import InputError
from . import ask, demo, lifecycle, watch
from . import target as local_target


def add_commands(commands: Any) -> None:
    """Add `narwhal dev` and its `ask`, `watch` and `demo` commands to the parser."""
    dev = commands.add_parser(
        "dev",
        help="Exercise a fleet that narwhal deploy runs on this workstation",
        description="Exercise a fleet that narwhal deploy run --target local runs on this "
        "workstation. ask sends prompts through the router of the fleet. watch shows the role and "
        "load of each engine. demo writes the fleet file, starts the fleet if it is not up and "
        "shows roles change under load.",
        epilog=documentation("reference/cli/dev.md"),
    )
    actions = dev.add_subparsers(dest="action", required=True)
    descriptions = {
        "ask": "Send one prompt through the router of a launched fleet and report the reply and "
        "the engines that served it. The report holds the time to first token and the tokens per "
        "second. With --repeat, send that many requests at --concurrency and report the spread.",
        "watch": "Redraw the role and the requests in flight of each engine of a launched fleet, "
        "from the state and metrics of the router. Each frame also shows the time to first token "
        "and the time per output token at the median and the 95th percentile, the throughput and "
        "the role switches.",
        "demo": "Send long replies and then long prompts through a local fleet while the live "
        "view shows the engines change roles. Write the fleet file first when the run directory "
        "holds none, and start the fleet when it is not up. Each phase sends at --concurrency for "
        "--phase-seconds. Report the requests that each phase sent and failed, the role switches "
        "and the final split.",
    }
    for name, description in descriptions.items():
        action = actions.add_parser(name, help=description, description=description)
        results.add_format(action)
        action.add_argument(
            "--run",
            type=Path,
            default=local_target.DEFAULT_RUN,
            help="run directory of the fleet (default: %(default)s)",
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
                help="seconds of the long-reply phase and of the long-prompt phase "
                "(default: %(default)s)",
            )
            action.add_argument(
                "--model-name",
                help="served name of the model, from an installed template whose engines start "
                "directly. Applies when demo writes the fleet file (default: the model of the "
                "default template)",
            )
            action.add_argument(
                "--accelerator",
                help="engine build to download: auto for a build that fits the devices of the "
                "host, none to keep the model on the CPU, or the name of a build that the template "
                "pins. Applies when demo writes the fleet file (default: auto)",
            )
            action.add_argument(
                "--engine-count",
                type=int,
                help="number of engines, from 2 to 8. Applies when demo writes the fleet file "
                "(default: the template's count, 4)",
            )
            action.add_argument(
                "--port-base",
                type=int,
                help="TCP port of the router. Engine ports start one above it. Applies when demo "
                "writes the fleet file (default: the template's ports, router 18000 and engines "
                "from 18101)",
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
                help="number of requests to send. Each request uses the prompt when one is given, "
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


def check_arguments(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Reject `narwhal dev` arguments that are out of range."""
    if args.action in ("watch", "demo") and not (
        math.isfinite(args.interval) and args.interval > 0
    ):
        parser.error("--interval must be a positive number")
    if args.action == "demo" and not (
        args.concurrency >= 1 and math.isfinite(args.phase_seconds) and args.phase_seconds > 0
    ):
        parser.error("--concurrency and --phase-seconds must be positive")
    if args.action == "ask":
        if args.prompt is None and args.repeat is None:
            parser.error("dev ask takes a prompt, --repeat for the built-in prompts, or both")
        if min(1 if args.repeat is None else args.repeat, args.concurrency, args.max_tokens) < 1:
            parser.error("--repeat, --concurrency and --max-tokens must be positive")


def run(args: argparse.Namespace) -> int:
    """Run the selected `narwhal dev` command and return its exit status."""
    results.set_operation("dev " + args.action)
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


def _demo(root: Path, args: argparse.Namespace) -> dict:
    """Write the fleet file and start the fleet when needed, then run the demo."""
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
    if not local_target.prepared(fleet, root) or lifecycle.status(root)["status"] != "ready":
        print("starting the fleet ...", file=sys.stderr, flush=True)
        local_target.run(fleet, root)
    return demo.run(
        root, seconds=args.phase_seconds, concurrency=args.concurrency, interval=args.interval
    )
