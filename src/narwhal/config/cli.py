"""The `narwhal config` command, which validates and inspects fleet files offline."""

from __future__ import annotations

import argparse
import json
import sys

from ..command_results import add_format, invoke, json_mode, set_data, set_operation
from .inspection import inspect_config
from .model import FleetConfig

DESCRIPTION = "Validate a router fleet file and print its effective configuration."


def main(argv: list[str] | None = None) -> int:
    """Run `narwhal config` and return its exit status."""
    return invoke("narwhal", argv, _main, operation="config", capture_child_stdout=False)


def build_parser() -> argparse.ArgumentParser:
    """Parser of the `narwhal config` command."""
    parser = argparse.ArgumentParser(prog="narwhal config")
    configure_parser(parser)
    return parser


def _main(argv: list[str] | None = None) -> int:
    return run(build_parser().parse_args(argv))


def configure_parser(parser: argparse.ArgumentParser) -> None:
    """Add the `validate` and `inspect` actions to the `narwhal config` parser."""
    parser.description = DESCRIPTION
    parser.epilog = "Run narwhal-check --fleet PATH after profiling to check live fleet readiness."
    actions = parser.add_subparsers(dest="action", required=True)
    for name, help_text in (
        (
            "validate",
            "Validate the schema version, fields, endpoint references and cross-field limits of a "
            "router fleet file and print its engine count.",
        ),
        (
            "inspect",
            "Validate a router fleet file and print its settings with defaults, its derived "
            "limits and its artifact paths as JSON.",
        ),
    ):
        action = actions.add_parser(name, help=help_text, description=help_text)
        action.add_argument("--fleet", required=True, help="path of the router fleet file")
        add_format(action)


def run(args: argparse.Namespace) -> int:
    """Load the fleet file and print the validation result or the effective configuration."""
    set_operation(f"config {args.action}")
    try:
        config = FleetConfig.load(args.fleet)
    except (OSError, ValueError) as exc:
        if json_mode():
            raise
        cause = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
        if not cause.startswith(f"{args.fleet}: "):
            cause = f"{args.fleet}: {cause}"
        print(f"narwhal: config {args.action}: {cause}", file=sys.stderr)
        return 2
    result = inspect_config(config, args.fleet)
    set_data(result)
    if json_mode():
        return 0
    if args.action == "inspect":
        print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(f"Validated {result['source']}: {len(config.engines)} engines")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
