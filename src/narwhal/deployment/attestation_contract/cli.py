"""Command line of the attestation contract: capture, serve, verify, fetch and finalize-fleet."""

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

DESCRIPTIONS = {
    "capture": "Run every attestation capture of a started engine and publish its attestation "
    "document.",
    "serve": "Start the attestation sidecar of an engine once its attestation document matches "
    "the current evidence, signing with the fleet's attestation key.",
    "verify": "Check the running sidecar against the live engine and its contract, and keep the "
    "responses.",
    "fetch": "Copy the evidence of a Kubernetes engine pod from its attestation sidecar once the "
    "evidence is ready.",
    "finalize-fleet": "Verify the sidecar attestation of every engine and write the engine "
    "contract to the router fleet file. When the file already holds a contract, check it against "
    "the sidecars.",
}


def build_parser() -> argparse.ArgumentParser:
    """Argument parser of the attestation command line."""
    parser = argparse.ArgumentParser(
        description="Capture the attestation of a started engine, serve and verify it, and write "
        "the engine contract of the fleet."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    added = {
        name: commands.add_parser(name, help=description, description=description)
        for name, description in DESCRIPTIONS.items()
    }
    captured, served, verified = added["capture"], added["serve"], added["verify"]
    fetched, fleet = added["fetch"], added["finalize-fleet"]
    captured.add_argument("--run", required=True, type=Path, help="launch directory of the engine")
    captured.add_argument(
        "--representative-layout",
        help="cache layout of the representative engine. capture fails when this engine resolves "
        "another layout",
    )
    served.add_argument("--run", required=True, type=Path, help="launch directory of the engine")
    served.add_argument(
        "--key-file",
        required=True,
        type=Path,
        help="file that contains the fleet's attestation key, which the sidecar signs with",
    )
    verified.add_argument("--run", required=True, type=Path, help="launch directory of the engine")
    verified.add_argument(
        "--into",
        type=Path,
        help="directory to create the check directory in (default: the directory that contains "
        "the attestation)",
    )
    for command in (captured, served, verified):
        command.add_argument(
            "--pod-evidence",
            type=Path,
            help="directory of the engine pod with its records and attestation, or a copy from "
            "fetch. A Kubernetes plan requires it, and other plans reject it",
        )
    fetched.add_argument(
        "--run",
        required=True,
        type=Path,
        help="launch directory whose plan defines the sidecar",
    )
    fetched.add_argument(
        "--into", required=True, type=Path, help="directory to write the evidence of the pod to"
    )
    fetched.add_argument(
        "--published",
        metavar="CONTAINER_ID",
        help="ID of the engine container whose published attestation fetch waits for (default: "
        "wait for the checkpoint and runtime-check records of the pod)",
    )
    fetched.add_argument(
        "--seconds",
        type=float,
        default=900.0,
        help="seconds to wait for the evidence (default: %(default)s)",
    )
    fleet.add_argument("--fleet", required=True, type=Path, help="router fleet file")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the attestation command line and return its exit status."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "capture":
            result = capture(args.run, args.representative_layout, pod_evidence=args.pod_evidence)
            print(f"Generated private engine attestation in {result}")
        elif args.command == "serve":
            return serve(args.run, args.key_file, args.pod_evidence)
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
