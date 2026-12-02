"""The variables a `narwhal deploy` action reads from the workstation and its fleet file."""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping
from pathlib import Path

from . import (
    deploy_init,
    fleet_spec,
    topology,
)
from . import inputs as deploy_inputs
from .command_rows import invalid
from .kubernetes import cli as kubernetes_cli
from .kubernetes import cluster as cluster_client
from .role_env import read_environment
from .ssh.commands import (
    STAGE_COMMANDS,
    unsigned_note,
)

ATTACH_ACTIONS = ("status", "down")
DERIVED_ACTIONS = ("transfer-measure", "fabric", "shell", "tunnel")


def followed_namespace(run: Path) -> str | None:
    """Return the namespace of the fleet a Kubernetes run directory follows, or None."""
    path = run / kubernetes_cli.FLEET_FILE
    try:
        found = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    namespace = found.get("namespace") if isinstance(found, dict) else None
    return namespace if isinstance(namespace, str) else None


def environment(args: argparse.Namespace, environ: Mapping[str, str]) -> dict[str, str] | None:
    """Return the variables the action reads: the workstation's own and those the fleet file gives.

    Return None after reporting every problem of the file.
    """
    env = fleet_spec.workstation(environ)
    if args.action in ("plan", "run") and (problems := fleet_spec.retired(environ)):
        invalid(
            args.action,
            [
                "the environment sets deployment variables, which narwhal deploy no longer "
                "reads; unset them and set their fields in the fleet file",
                *problems,
            ],
        )
        return None
    target = getattr(args, "target", "ssh")
    if args.action in ATTACH_ACTIONS and args.fleet is None:
        if target != "kubernetes":
            invalid(
                args.action,
                [f"--fleet: on SSH hosts, {args.action} reads the hosts from the fleet file"],
            )
            return None
        namespace = args.namespace or followed_namespace(args.run)
        if not namespace:
            invalid(
                args.action,
                [
                    f"--namespace: name the namespace whose fleet {args.action} follows, or "
                    "give --fleet, since the run directory follows no fleet yet"
                ],
            )
            return None
        env[cluster_client.NAMESPACE] = namespace
        return env
    if args.action == "tunnel" and args.fleet is None and Path(deploy_init.FLEET_FILE).is_file():
        args.fleet = Path(deploy_init.FLEET_FILE)
    reads_file = args.action not in ("init", "cache-groups")
    if reads_file and not (args.action == "tunnel" and args.fleet is None):
        if args.fleet is None:
            args.fleet = Path(deploy_init.FLEET_FILE)
            if not args.fleet.is_file():
                invalid(
                    args.action,
                    [
                        f"--fleet: {args.action} reads the fleet from {args.fleet}, which does "
                        "not exist; write it with narwhal deploy init, or name the fleet file"
                    ],
                )
                return None
        try:
            planned = args.action in ("plan", "run")
            skipped = bool(getattr(args, "skip_signature_check", False))
            written = bool(getattr(args, "fleet_written", None))
            loaded = fleet_spec.load(
                args.fleet,
                target=target,
                environ=environ,
                manifest=planned,
                release=getattr(args, "release", None),
                release_file=getattr(args, "release_manifest", None),
                signed=planned and target == "ssh" and not skipped and not written,
            )
            args.fleet_document = loaded.document
            args.release_loaded = loaded.release
            env.update(loaded.env)
            if skipped and not written:
                print(f"Note: {unsigned_note(args)}")
        except fleet_spec.EnvFileRefused as error:
            invalid(args.action, error.problems)
            return None
        except (deploy_inputs.InputError, ValueError) as error:
            problems = getattr(error, "problems", None) or [str(error)]
            invalid(args.action, [fleet_spec.terms(problem) for problem in problems])
            return None
    attached = args.action in ATTACH_ACTIONS and args.namespace
    if attached and args.namespace != env.get(cluster_client.NAMESPACE):
        invalid(
            args.action,
            [
                f"--namespace {args.namespace} differs from the fleet file's "
                f"metadata.namespace; give one of them"
            ],
        )
        return None
    if args.action not in (*STAGE_COMMANDS, "init"):
        env.update(fleet_spec.generated(args.config))
        derived = args.config / "deployment.env"
        if args.action in DERIVED_ACTIONS and derived.is_file():
            env = topology.overlay(env, read_environment(derived))
    return env
