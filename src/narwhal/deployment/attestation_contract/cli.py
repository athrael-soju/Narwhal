"""Command line of narwhal-attest: capture, serve, verify, fetch and finalize-fleet."""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

import httpx

from ..launch_engine.plan import launch_headers
from . import pod_evidence
from .capture import capture
from .evidence import read_json
from .fleet import finalize_fleet
from .sidecar import serve, verify


def main(argv: list[str] | None = None) -> int:
    """Run the attestation command line and return its exit status."""
    parser = argparse.ArgumentParser(
        description="Capture engine attestation evidence, serve and verify the attestation, and "
        "derive the router contract."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    captured = commands.add_parser(
        "capture",
        help="run every attestation capture of a started engine and write its document",
    )
    captured.add_argument("--run", required=True, type=Path, help="engine launch directory")
    captured.add_argument(
        "--representative-layout",
        help="cache layout of the engine whose fabric budget this engine inherits",
    )
    served = commands.add_parser("serve", help="serve the engine's attestation document")
    served.add_argument("--run", required=True, type=Path, help="engine launch directory")
    verified = commands.add_parser(
        "verify", help="check the running sidecar against the live engine"
    )
    verified.add_argument("--run", required=True, type=Path, help="engine launch directory")
    verified.add_argument(
        "--into",
        type=Path,
        help="the directory to keep the check in, in place of the attestation's own directory",
    )
    for command in (captured, served, verified):
        command.add_argument(
            "--pod-evidence",
            type=Path,
            help="the engine pod's own directory, which holds its records and attestation, or a "
            "copy that fetch made. Required for a Kubernetes plan. Refused for other plans",
        )
    fetched = commands.add_parser(
        "fetch",
        help="copy a Kubernetes engine pod's evidence from its attestation sidecar, once it "
        "holds what this waits for",
    )
    fetched.add_argument(
        "--run",
        required=True,
        type=Path,
        help="launch directory whose plan names the sidecar",
    )
    fetched.add_argument(
        "--into", required=True, type=Path, help="the directory to write the pod's evidence to"
    )
    fetched.add_argument(
        "--published",
        metavar="CONTAINER_ID",
        help="wait for this engine container's published attestation. Without this option, wait "
        "for the pod's checkpoint and runtime-check records",
    )
    fetched.add_argument("--seconds", type=float, default=900.0, help="how long to wait")
    fleet = commands.add_parser("finalize-fleet", help="write or check the fleet's engine contract")
    fleet.add_argument("--fleet", required=True, type=Path, help="router fleet file")
    args = parser.parse_args(argv)
    try:
        if args.command == "capture":
            result = capture(args.run, args.representative_layout, pod_evidence=args.pod_evidence)
            print(f"Generated private engine attestation in {result}")
        elif args.command == "serve":
            return serve(args.run, args.pod_evidence)
        elif args.command == "verify":
            result = verify(args.run, args.pod_evidence, args.into)
            print(f"Sidecar attestation matches the live engine and contract; captures in {result}")
        elif args.command == "fetch":
            plan = read_json(args.run / "launch.json")
            url = pod_evidence.evidence_url(plan["attestation_url"])
            ready = (
                pod_evidence.published_ready(args.published)
                if args.published
                else pod_evidence.records_ready
            )
            pod_evidence.fetch(
                url,
                args.into,
                ready,
                headers=launch_headers(args.run, plan),
                seconds=args.seconds,
            )
            print(f"Copied the pod's evidence from {url} into {args.into}")
        else:
            contract = finalize_fleet(args.fleet)
            print(f"Router fleet contract verified across live sidecars: {contract.fingerprint()}")
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.CalledProcessError,
        httpx.HTTPError,
    ) as error:
        parser.exit(1, f"{error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
