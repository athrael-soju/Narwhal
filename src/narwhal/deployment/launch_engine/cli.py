"""The narwhal-engine command."""

from __future__ import annotations

import argparse
import os
import subprocess
from pathlib import Path
from typing import cast

from ... import command_results as results
from ...backends import load as load_backend
from ...backends import names
from ...cli_support import add_version_argument
from ..attestation_contract.evidence import model_dimensions
from ..provision import native_engine
from . import kubernetes, validation
from .backend import (
    CacheCapture,
    CacheMeasurement,
    engine_backend,
    plan_launcher,
)
from .check import check
from .plan import BACKENDS, load, prepare
from .start import FAILURE_LOG_LINES, READY_SECONDS, print_output, start, start_shared


def main(argv: list[str] | None = None) -> int:
    """Run narwhal-engine and return its exit code."""
    return results.invoke("narwhal-engine", argv, _main, operation="engine")


CAPTURE_ACTIONS: dict[str, tuple[str, str, type]] = {
    "measure-cache": (
        "Run a temporary sizing container from a checked plan that has no container, write "
        "cache-layout.json and remove the sizing container.",
        "Applies to container plans.",
        CacheMeasurement,
    ),
    "capture-cache": (
        "Write cache-layout.json from the cache layout that the serving engine of a checked "
        "plan recorded.",
        "Applies to container plans, and to native plans of TensorRT-LLM.",
        CacheCapture,
    ),
}


ACTIONS = (
    "inspect-host",
    "prepare",
    "check",
    "measure-cache",
    "model-dimensions",
    "start",
    "logs",
    "probe",
    "capture-cache",
    "start-shared",
    "start-native",
    "stop-native",
)


def capture_backends(capability: type) -> list[str]:
    """Labels of the engine backends that support a capture action."""
    backends = [load_backend(name) for name in names()]
    return [
        backend.label
        for backend in backends
        if backend.launcher is not None and isinstance(backend.launcher(), capability)
    ]


def build_parser() -> argparse.ArgumentParser:
    """Parser of narwhal-engine and its subcommands."""
    parser = argparse.ArgumentParser(
        description="Inspect an engine host, write and check the launch directory of an engine, "
        "and start, probe and stop engines. The launch backend of a plan is container, "
        "kubernetes or native."
    )
    parser.add_argument("--format", choices=("text", "json"), default="text", help="output format")
    add_version_argument(parser)
    descriptions = {
        "prepare": "Write a new launch directory with the launch plan, environment file and "
        "hooks of one engine. The inputs are the launch record that "
        "NARWHAL_ENGINE_LAUNCH_CONFIG names and the environment. With the kubernetes backend, "
        "also write the engine pod to kubernetes.json.",
        "check": "Run the runtime check of a prepared plan and write checked.json. The check "
        "covers the model, tokenizer, runtime packages and connector. For a Kubernetes plan, "
        "check the records of the engine pod that --pod-evidence names.",
        "model-dimensions": "Read the model dimensions of a checked plan and write "
        "model-dimensions.json. Applies to container plans.",
        "start": "Start the serving container of a checked plan and write its ID to "
        "container.id. With --ready-seconds, wait for the health endpoint of the engine. "
        "Applies to container plans.",
        "logs": f"Print the last {FAILURE_LOG_LINES} lines of output of the container that start "
        "recorded. The output has the engine key and the control token of the routers redacted. "
        "Applies to container plans.",
        "start-shared": "Start two to eight checked plans on one shared GPU and write "
        "shared-start.json to each launch directory. Check that each engine becomes ready and "
        "that the GPU memory in use stays within the device allowance. Stop every started "
        "engine when one fails. Applies to container and native plans.",
        "start-native": "Start one to eight checked native plans, each on the GPU that its "
        "CUDA_VISIBLE_DEVICES names, and write native-start.json to each launch directory. "
        "Check the free GPU memory before each start and wait for each engine to become ready. "
        "Stop every started engine when one fails.",
        "stop-native": "Stop the process group of the native engine that a launch directory "
        "recorded and write native-stop.json. Fail when the recorded PID or start time differs "
        "from the running process.",
        **validation.DESCRIPTIONS,
    }
    for name, (text, plans, capability) in CAPTURE_ACTIONS.items():
        if backends := capture_backends(capability):
            descriptions[name] = f"{text} {plans} Engine backends: {', '.join(backends)}."
    descriptions = {name: descriptions[name] for name in ACTIONS if name in descriptions}
    sub = parser.add_subparsers(dest="command", required=True)
    public = {
        name: sub.add_parser(name, help=description, description=description)
        for name, description in descriptions.items()
    }
    capture_actions = [name for name in CAPTURE_ACTIONS if name in public]
    preparation = public["prepare"]
    preparation.add_argument(
        "--out",
        type=Path,
        required=True,
        help="launch directory to create. The path must not exist",
    )
    preparation.add_argument(
        "--backend",
        choices=BACKENDS,
        default="container",
        help="launch backend of the plan (default: %(default)s)",
    )
    public["check"].add_argument(
        "--pod-evidence",
        type=Path,
        help="directory with checkpoint.json and runtime-check.json of the engine pod. Required "
        "for a Kubernetes plan and rejected for any other plan",
    )
    for command in ("check", "model-dimensions", "start", "logs", *capture_actions):
        public[command].add_argument(
            "--run", type=Path, required=True, help="launch directory that prepare wrote"
        )
    public["start"].add_argument(
        "--ready-seconds",
        type=int,
        help="seconds to wait for the health endpoint of the engine, at least 1 (default: no wait)",
    )
    public["start"].add_argument(
        "--replace-unrecorded",
        action="store_true",
        help="remove the container that an interrupted start of this launch directory left and "
        "set its start records aside, then start. Rejected once a later stage used the engine",
    )
    shared = public["start-shared"]
    shared.add_argument(
        "--run",
        type=Path,
        action="append",
        required=True,
        help="checked launch directory. Repeat for two to eight engines on one GPU. The memory "
        "fractions of the engines sum to at most device_allowance",
    )
    shared.add_argument(
        "--ready-seconds",
        type=int,
        default=READY_SECONDS,
        help="seconds to wait for each engine to become ready, at least 1 (default: %(default)s)",
    )
    shared.add_argument(
        "--backend",
        choices=("container", "native"),
        default="container",
        help="launch backend of every plan (default: %(default)s)",
    )
    own = public["start-native"]
    own.add_argument(
        "--run",
        type=Path,
        action="append",
        required=True,
        help="checked native launch directory. Repeat for one to eight engines, each on its "
        "own GPU",
    )
    own.add_argument(
        "--ready-seconds",
        type=int,
        default=READY_SECONDS,
        help="seconds to wait for each engine to become ready, at least 1 (default: %(default)s)",
    )
    public["stop-native"].add_argument(
        "--run",
        type=Path,
        required=True,
        help="native launch directory that holds native-process.json",
    )
    validation.add_arguments(public)
    return parser


def _main(argv: list[str]) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if (
        args.command in ("start", "start-shared", "start-native")
        and args.ready_seconds is not None
        and args.ready_seconds < 1
    ):
        parser.error(f"--ready-seconds must be positive, got {args.ready_seconds}")
    results.set_operation(args.command)
    if args.command in validation.DESCRIPTIONS:
        return validation.run(args, parser)
    roots = [args.out] if args.command == "prepare" else args.run
    if not isinstance(roots, list):
        roots = [roots]
    results.set_data({"runs": [str(root.resolve()) for root in roots]})
    for root in roots:
        for name in (
            "launch.json",
            kubernetes.MANIFESTS,
            "checked.json",
            "runtime-check.log",
            "container.id",
            "native-process.json",
            "shared-start.json",
            "native-start.json",
            "cache-layout.json",
            "model-dimensions.json",
        ):
            results.add_artifact(name.removesuffix(".json"), root / name)
    os.umask(0o077)
    target = getattr(args, "run", getattr(args, "out", ""))
    context = f"narwhal-engine: {args.command}"
    try:
        if args.command == "prepare":
            try:
                prepare(args.out, dict(os.environ), backend=args.backend)
            except (KeyError, TypeError) as error:
                if results.json_mode():
                    raise
                input_source = os.environ.get("NARWHAL_ENGINE_LAUNCH_CONFIG", "role environment")
                parser.exit(2, f"{context}: invalid input in {input_source}: {error}\n")
        elif args.command == "start-shared":
            runs = [run.resolve() for run in args.run]
            if args.backend == "native":
                native_engine.start_shared(runs, args.ready_seconds)
            else:
                start_shared(runs, args.ready_seconds)
        elif args.command == "start-native":
            native_engine.start_each([run.resolve() for run in args.run], args.ready_seconds)
        elif args.command == "stop-native":
            native_engine.stop(args.run.resolve())
        else:
            run = args.run.resolve()
            try:
                plan = load(run)
            except (OSError, ValueError) as error:
                if results.json_mode():
                    raise
                parser.exit(2, f"{context}: load run {run}: {error}\n")
            pod = plan.get("backend") == "kubernetes"
            if (args.command == "check") and pod != (args.pod_evidence is not None):
                raise ValueError(
                    "--pod-evidence names the records of a Kubernetes plan's engine pod; "
                    + ("pass it" if pod else "this plan runs its check on this host")
                )
            if pod and args.command != "check":
                raise ValueError(
                    f"{args.command} does not apply to a Kubernetes plan; the kubelet starts "
                    "its engine pod"
                )
            if pod:
                kubernetes.check(run, plan, args.pod_evidence.resolve())
                return 0
            native_capture = args.command == "capture-cache" and getattr(
                plan_launcher(plan), "native_capture", False
            )
            if plan.get("backend") == "native" and not native_capture and args.command != "check":
                raise ValueError(
                    f"{args.command} is container-only; use native shared start or stop"
                )
            if args.command in CAPTURE_ACTIONS:
                engine = plan_launcher(plan)
                if not isinstance(engine, CAPTURE_ACTIONS[args.command][2]):
                    label = engine_backend(plan.get("engine")).label
                    raise ValueError(
                        f"{label} does not support {args.command}; it applies to "
                        f"{', '.join(capture_backends(CAPTURE_ACTIONS[args.command][2]))}"
                    )
                if args.command == "measure-cache":
                    cast(CacheMeasurement, engine).measure_cache(run, plan)
                else:
                    cast(CacheCapture, engine).capture_cache(run, plan)
                return 0
            if args.command == "start":
                start(run, plan, args.ready_seconds, replace_unrecorded=args.replace_unrecorded)
                return 0
            {
                "check": check,
                "model-dimensions": model_dimensions,
                "logs": print_output,
            }[args.command](run, plan)
    except (
        ValueError,
        OSError,
        KeyError,
        TypeError,
        AttributeError,
        subprocess.SubprocessError,
    ) as error:
        if results.json_mode():
            raise
        if isinstance(error, FileExistsError):
            parser.exit(1, f"{context}: artifact already exists: {error.filename or error}\n")
        status = 2 if args.command == "prepare" else 1
        if isinstance(error, subprocess.TimeoutExpired):
            parser.exit(status, f"{context}: {target}: timed out after {error.timeout} seconds\n")
        parser.exit(status, f"{context}: {target}: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
