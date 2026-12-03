"""Entry point and parser of the `narwhal` command."""

from __future__ import annotations

import argparse
import sys

from . import command_results as results
from .cli_support import add_version_argument, documentation


def main(argv: list[str] | None = None) -> int:
    """Run the `narwhal` command and return its exit status."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    selected, _ = results.output_arguments(arguments)
    return results.invoke(
        "narwhal",
        arguments,
        _main,
        operation="dev",
        capture_child_stdout=selected[:1] not in (["config"], ["diagnostics"]),
    )


def build_parser() -> argparse.ArgumentParser:
    """Parser of the `narwhal` command with every subcommand."""
    parser = argparse.ArgumentParser(
        prog="narwhal",
        description="Deploy a fleet to SSH hosts, a Kubernetes cluster or this workstation. Act on "
        "a deployed fleet, exercise a workstation's fleet, validate router fleet files and "
        "collect diagnostics.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            documentation("reference/cli/narwhal.md") + "\n\n"
            "Installed commands:\n"
            "  narwhal          Deploy a fleet to SSH hosts, a Kubernetes cluster or this "
            "workstation\n"
            "  narwhal-engine   Inspect an engine host, write and check the launch directory of "
            "an engine, and start, probe and stop engines\n"
            "  narwhal-check    Run the preflight gates on the running engines of a fleet and on "
            "their measured profiles\n"
            "  narwhal-attest   Serve the attestation of one engine process, with its process "
            "start, cache residency, HCA counter and metrics routes\n"
            "  narwhal-serve    Run a router over the engines of a router fleet file\n"
            "  narwhal-profile  Measure the prefill and decode curves of running engines and "
            "write a profile for each to the profiles.path of the fleet config\n"
            "  narwhal-witness  Serve the lease through which a pair of routers elects its primary"
        ),
    )
    add_version_argument(parser)
    results.add_format(parser)
    commands = parser.add_subparsers(dest="command", required=True)
    from .config import cli as config_cli
    from .deployment import cli as deploy_cli
    from .dev import cli as dev_cli
    from .diagnostics import bundle
    from .fleet import cli as fleet_cli

    config_cli.configure_parser(
        commands.add_parser("config", help=config_cli.DESCRIPTION.removesuffix("."))
    )
    bundle.add_commands(commands)
    deploy_cli.add_commands(commands)
    fleet_cli.add_commands(commands)
    dev_cli.add_commands(commands)
    return parser


def _main(argv: list[str]) -> int:
    """Parse the arguments and run the selected subcommand."""
    from .config import cli as config_cli
    from .deployment import cli as deploy_cli
    from .dev import cli as dev_cli
    from .diagnostics import bundle
    from .fleet import cli as fleet_cli

    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "dev":
        dev_cli.check_arguments(parser, args)
    if args.command == "config":
        return config_cli.run(args)
    if args.command == "diagnostics":
        return bundle.run(args)
    if args.command == "deploy":
        return deploy_cli.run(args)
    if args.command == "fleet":
        return fleet_cli.run(args)
    return dev_cli.run(args)


if __name__ == "__main__":
    raise SystemExit(main())
