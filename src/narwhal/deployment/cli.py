"""The `narwhal deploy` commands for SSH hosts, Kubernetes clusters and this workstation."""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .. import command_results as results
from ..cli_support import failure, positive_seconds
from ..dev import target as local_target
from ..dev.deploy_commands import local_command
from . import (
    deploy_init,
    fabric,
    fleet_resource,
    fleet_spec,
    release_manifest,
    remote,
    run_record,
    supervision,
    topology,
)
from . import inputs as deploy_inputs
from .command_rows import (
    RUNS,
    default_run,
    invalid,
)
from .deploy_graph import DEPLOY_GRAPH
from .hosts import RemoteError, RemoteTimeout
from .kubernetes import cli as kubernetes_cli
from .kubernetes import cluster as cluster_client
from .kubernetes import target as kubernetes_target
from .kubernetes.commands import CLUSTER_COMMANDS
from .kubernetes.graph import KUBERNETES_GRAPH
from .role_env import read_environment
from .runner import (
    HelpersSurvived,
    RunLocked,
    stale_notice,
)
from .ssh import commands as ssh_commands
from .ssh import target as stage_run
from .ssh.commands import (
    STAGE_COMMANDS,
    access_command,
    cache_groups_command,
    check_signature,
    check_trial,
    discover_command,
    fabric_command,
    first_run,
    fleet_hosts,
    init_command,
    shell_command,
    transfer_measure_command,
    tunnel_command,
    unsigned_note,
)

# Kubernetes stages share the SSH stages' names; `install` exists only on Kubernetes.
RUN_STAGES = DEPLOY_GRAPH.order()[: DEPLOY_GRAPH.order().index(stage_run.TRIAL_STAGE) + 1] + tuple(
    stage for stage in KUBERNETES_GRAPH.order() if stage not in DEPLOY_GRAPH.stages
)

DESCRIPTIONS = {
    "init": "On each SSH host, pull the release's host image and inspect the host from it. "
    "Read the model's config.json and checkpoint digest there. For a hf:// or s3:// model, "
    "fetch it once to learn its digest. Write a commented NarwhalFleet, ready for plan as "
    "written. Write a secrets file beside it with a generated router token, and with an "
    "engine key when --engine-key is set. With --target local, write a NarwhalFleet that "
    "names a dev template into the run directory. Download the engine build, model and "
    "tokenizer files that the template pins. A Kubernetes fleet needs no init.",
    "plan": "Check every deployment input and each host's Docker daemon. Print each stage up "
    "to the monitoring stack, or up to the capacity trial with --trial. For each stage, say "
    "whether run would run or skip it, and why.",
    "run": "On SSH hosts with no fleet file yet, write one from --hosts, --known-hosts and "
    "--model, as init does. Check each host as plan does. Then run the stages from host "
    "access to a ready router pair in the run directory. With --trial, also run the capacity "
    "trial. Skip each stage whose recorded result still holds. Stop at the first stage that "
    "fails.",
    "status": "Print each stage's state and evidence from the run record. Check whether each "
    "engine, sidecar, router and container that the run started still runs or has stopped.",
    "down": "Stop the monitoring stack, load balancer, routers, sidecars and engines that the "
    "run started. Stop each one only while its recorded identity still matches. Print each "
    "as stopped or not running.",
    "discover": "Log in to every host named in the loaded environment, with its pinned host "
    "key. Inspect the GPUs, the engine image and the checkpoint. Write the host inventory, "
    "launch records, fleet and deployment.env.",
    "access": "Check the inventory. Then log in once to each host with its pinned host key and "
    "record its hostname in a private log.",
    "transfer-measure": "Measure the KV handoffs of every engine whose backend sizes its "
    "fabric budget from them. Measure each handoff to the next idle engine with the same "
    "launch inputs.",
    "cache-groups": "Group the engine roles of the launch records into cache-equivalence "
    "groups. Group them by image, model, allocation, runtime and transport, and by each "
    "engine's captured cache layout or measured KV handoff. Write cache-groups.json.",
    "fabric": "Size each cache group's KV budget. Qualify every directed edge between engine "
    "hosts against it with iperf3 or ib_write_bw. Reuse a retained sample whose link record "
    "is unchanged.",
    "shell": "Open an interactive shell on a role's host. With --run, open a shell in the host "
    "image in the run's deployment directory, with the role environment loaded.",
    "tunnel": "Forward workstation loopback ports to a role's host until interrupted.",
}
FILE_ACTIONS = tuple(name for name in DESCRIPTIONS if name not in ("init", "cache-groups"))
STAGE_ACTIONS = ("plan", "run", "status", "down")
LOCAL_RUN = local_target.DEFAULT_RUN
LOCAL_FLEET = local_target.FLEET_FILE
ATTACH_ACTIONS = ("status", "down")
DERIVED_ACTIONS = ("transfer-measure", "fabric", "shell", "tunnel")


def forward_ports(value: str) -> tuple[int, int]:
    """Parse LOCAL_PORT:REMOTE_PORT into a port pair."""
    if not re.fullmatch(r"[0-9]{1,5}:[0-9]{1,5}", value):
        raise argparse.ArgumentTypeError("Use LOCAL_PORT:REMOTE_PORT")
    local, remote = map(int, value.split(":"))
    if not all(1 <= port <= 65535 for port in (local, remote)):
        raise argparse.ArgumentTypeError("Ports must be between 1 and 65535")
    return local, remote


def _concurrency(value: str) -> int:
    """Parse how many stage instances run at once: a positive whole number."""
    try:
        count = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Use a whole number of instances") from None
    if count < 1:
        raise argparse.ArgumentTypeError("Use at least 1")
    return count


def _gpus_per_engine(value: str) -> int:
    """How many GPUs each engine takes."""
    try:
        count = int(value)
    except ValueError:
        count = 0
    if count < 1:
        raise argparse.ArgumentTypeError(f"{value!r}: give a whole number of GPUs, 1 or more")
    return count


def role_file(value: str) -> tuple[str, Path]:
    """Parse ROLE=PATH into an engine role and a file path."""
    role, separator, path = value.partition("=")
    if not separator or not re.fullmatch(r"engine-[1-9][0-9]*", role) or not path:
        raise argparse.ArgumentTypeError("Use ROLE=PATH with an engine-<n> role")
    return role, Path(path)


def add_commands(commands: Any) -> None:
    """Register `deploy` beneath the installed root command."""
    deploy = commands.add_parser(
        "deploy",
        help="Deploy a fleet on SSH hosts or a Kubernetes cluster, or run one of its stages alone",
        description="Deploy a fleet on SSH hosts, or on a Kubernetes cluster with --target "
        "kubernetes. plan checks the inputs and prints what run would do. run takes the fleet "
        "to a ready router pair and resumes at the stage that did not pass. status reports the "
        "run. down stops what the run started. On SSH hosts, discover inspects the hosts and "
        "writes the generated configuration. access checks every login. From a run directory "
        "whose roles stage passed, transfer-measure measures KV handoffs. cache-groups groups "
        "the engines that share a fabric budget. fabric qualifies every directed edge between "
        "engine hosts. shell opens a role shell. tunnel forwards router ports to the "
        "workstation.",
        epilog="Documentation: https://athrael-soju.github.io/Narwhal/cli/Deploy/",
    )
    actions = deploy.add_subparsers(dest="action", required=True)
    for name, description in DESCRIPTIONS.items():
        action = actions.add_parser(name, help=description, description=description)
        if name not in ("shell", "tunnel"):
            results.add_format(action)
        if name == "init":
            _init_options(action)
            continue
        if name in FILE_ACTIONS:
            attaches = name in ATTACH_ACTIONS
            action.add_argument(
                "--fleet",
                type=Path,
                metavar="FILE",
                help=f"the fleet file, a {fleet_resource.KIND} manifest in YAML such as "
                "init writes"
                + (
                    f" (default: {deploy_init.FLEET_FILE}"
                    + (
                        ", except for status and down with --target kubernetes)"
                        if name in STAGE_ACTIONS
                        else ")"
                    )
                )
                + (
                    ". With --target kubernetes, it is optional, because the cluster holds "
                    "the fleet"
                    if attaches
                    else ""
                )
                + (
                    f". With --target local, the default is {LOCAL_FLEET} in the run directory"
                    if name in STAGE_ACTIONS
                    else ""
                ),
            )
        if name in ATTACH_ACTIONS:
            action.add_argument(
                "--namespace",
                metavar="NAME",
                help="with --target kubernetes and no --fleet, the namespace whose fleet to "
                "follow (default: the one the run directory follows)",
            )
        if name not in ("plan", "run", "status", "down"):
            action.add_argument(
                "--config",
                type=Path,
                default=Path("config"),
                metavar="DIR",
                help="directory of the files discover generates: hosts.local.json, fleet.json, "
                "engine-launch.local.json and deployment.env (default: %(default)s)",
            )
        if name in ("plan", "run", "status", "down"):
            action.add_argument(
                "--run",
                type=Path,
                help="run directory that holds the run record. run creates it (default: "
                f"{RUNS}/NAME, where NAME is the fleet's spec.ssh.monitoring.fleetName on SSH "
                "hosts or its metadata.namespace on Kubernetes. With --target local, the "
                f"default is {LOCAL_RUN})",
            )
            action.add_argument(
                "--target",
                choices=("ssh", "kubernetes", "local"),
                default="ssh",
                help="where the fleet runs: on SSH hosts, on a Kubernetes cluster, or on this "
                "workstation from a dev template. On Kubernetes, the run applies the "
                "NarwhalFleet and follows its controller (default: %(default)s)",
            )
            if name == "run":
                action.add_argument(
                    "--alongside",
                    action="store_true",
                    help="with --target local, start this fleet while another local fleet is "
                    "up. Each fleet takes its own memory",
                )
                _first_run_options(action)
            if name in ("run", "down"):
                action.add_argument(
                    "--timeout",
                    type=positive_seconds,
                    metavar="SECONDS",
                    help="with --target kubernetes, how long run follows the fleet until it is "
                    "ready, and how long down waits until it stops (default: "
                    f"{kubernetes_cli.FOLLOW_SECONDS} for run, {kubernetes_cli.STOP_SECONDS} "
                    "for down)",
                )
            if name == "down":
                action.add_argument(
                    "--concurrency",
                    type=_concurrency,
                    metavar="N",
                    help="on SSH hosts, how many processes of one kind down stops at once, such "
                    "as one per engine, or 1 to stop them one at a time (default: "
                    f"{stage_run.CONCURRENCY})",
                )
                action.add_argument(
                    "--delete",
                    action="store_true",
                    help="with --target kubernetes, delete the NarwhalFleet after it stops. "
                    "With --target local, delete the run directory with its downloads and logs",
                )
            if name == "plan":
                action.add_argument(
                    "--model",
                    metavar="PATH",
                    help="the model directory, or its config.json, on the workstation. plan "
                    "estimates from it, before any GPU work, whether the first-token budget can "
                    "fit slo.ttft_s (default: on SSH hosts, the config.json that engine 1's "
                    "host holds)",
                )
            if name in ("plan", "run"):
                release = action.add_mutually_exclusive_group()
                release.add_argument(
                    "--release",
                    metavar="VERSION",
                    help="the Narwhal release whose manifest to read from its GitHub release "
                    "over HTTPS. It must equal spec.release.version (default: "
                    "spec.release.version)",
                )
                release.add_argument(
                    "--release-manifest",
                    type=Path,
                    metavar="FILE",
                    help="read the release manifest from FILE instead of the GitHub release. "
                    f"FILE is a {release_manifest.FILE_NAME} copied for an air-gapped or "
                    "pre-release deploy. Its SHA-256 must equal spec.release.manifestSha256, "
                    "and on SSH hosts cosign checks its signature with the bundle "
                    "FILE.sigstore.json beside it",
                )
                action.add_argument(
                    "--skip-signature-check",
                    action="store_true",
                    help="on SSH hosts, deploy the --release-manifest FILE without checking its "
                    "signature, for a manifest a maintainer built locally. plan and run print "
                    "a note each time",
                )
                action.add_argument(
                    "--until",
                    choices=RUN_STAGES,
                    metavar="STAGE",
                    help=f"stop after this stage (default: {stage_run.LAST_STAGE}, "
                    f"{stage_run.TRIAL_STAGE} with --trial, or "
                    f"{kubernetes_target.LAST_STAGE} with --target kubernetes)",
                )
                action.add_argument(
                    "--trial",
                    type=Path,
                    metavar="WORKLOAD",
                    help="narwhal.capacity-trial file. On SSH hosts, run the capacity trial of "
                    "this workload against its thresholds after the monitoring stack",
                )
                action.add_argument(
                    "--concurrency",
                    type=_concurrency,
                    metavar="N",
                    help="on SSH hosts, how many instances of a concurrent stage run at once, "
                    "such as one per engine. The same number applies to their live checks. 1 "
                    f"runs them one at a time (default: {stage_run.CONCURRENCY})",
                )
                action.add_argument(
                    "--reuse-from",
                    metavar="RUN",
                    help="earlier run whose profiles and calibration to copy while every input "
                    "they depend on matches. On SSH hosts, give its run directory. With "
                    "--target kubernetes, give an earlier fleet's UID from status.previousRuns. "
                    f"The UID sets the {fleet_resource.KIND}'s spec.reuseFrom",
                )
            continue
        if name not in ("discover", "cache-groups"):
            action.add_argument(
                "--hosts",
                type=Path,
                help="host inventory (default: hosts.local.json in --config)",
            )
        if name in ("discover", "transfer-measure", "fabric"):
            action.add_argument(
                "--out", type=Path, required=True, help="fresh private output directory"
            )
        if name == "cache-groups":
            action.add_argument(
                "--out",
                type=Path,
                required=True,
                help="evidence directory for cache-groups.json. The command creates it when absent",
            )
            action.add_argument(
                "--run",
                type=Path,
                required=True,
                help="run directory whose roles stage wrote the launch records",
            )
            action.add_argument(
                "--cache-layout",
                type=role_file,
                action="append",
                default=[],
                metavar="ROLE=PATH",
                help="an engine role's captured cache-layout.json. Repeat for every engine "
                "that captures its cache layout",
            )
            action.add_argument(
                "--transfer-record",
                type=role_file,
                action="append",
                default=[],
                metavar="ROLE=PATH",
                help="an engine role's measured transfer.json. Repeat for every engine whose "
                "KV handoffs are measured",
            )
        if name in ("transfer-measure", "fabric"):
            action.add_argument(
                "--run",
                type=Path,
                help="run directory whose roles stage passed on every host (default: "
                f"{RUNS}/NAME, where NAME is the fleet's spec.ssh.monitoring.fleetName)",
            )
        if name == "fabric":
            action.add_argument(
                "--groups",
                type=Path,
                required=True,
                help="cache-groups.json that cache-groups derived from this run's launch records",
            )
            action.add_argument(
                "--retained",
                type=Path,
                help="earlier fabric output whose samples to reuse while their links hold",
            )
        if name == "shell":
            action.add_argument(
                "--role", required=True, help="router or engine-<n> role whose host to open"
            )
            action.add_argument(
                "--run",
                type=Path,
                help="run directory whose roles stage passed. With it, open the shell in the "
                "host image with the role environment loaded (default: the fleet's run "
                f"directory under {RUNS}, where its record exists)",
            )
        if name == "tunnel":
            action.add_argument("--role", default="router", help="role whose host to forward to")
            action.add_argument(
                "--run",
                type=Path,
                help="without --hosts, the run directory whose record names the role's host "
                f"(default: {RUNS}/NAME, where NAME is the fleet's spec.ssh.monitoring.fleetName)",
            )
            action.add_argument(
                "--forward",
                type=forward_ports,
                action="append",
                required=True,
                metavar="LOCAL_PORT:REMOTE_PORT",
                help="forward workstation 127.0.0.1:LOCAL_PORT to REMOTE_PORT (repeatable)",
            )
            action.add_argument(
                "--remote-address",
                type=ipaddress.ip_address,
                default="127.0.0.1",
                help="address the forwarded ports listen on at the host (default: %(default)s)",
            )


def _first_run_options(action: argparse.ArgumentParser) -> None:
    """Return the options with which `run` writes a missing fleet file, as `init` does."""
    first = action.add_argument_group(
        "a first run",
        f"On SSH hosts with no fleet file yet, run writes {deploy_init.FLEET_FILE} and its "
        "secrets file from these options, as init does. Then run checks and deploys the fleet. "
        "With a fleet file, run deploys it as written and refuses these options.",
    )
    first.add_argument(
        "--hosts",
        action="append",
        default=[],
        metavar="HOST[,HOST...]",
        help="each engine host's SSH destination, such as deploy@host-a; repeatable",
    )
    first.add_argument(
        "--known-hosts",
        metavar="FILE",
        help="the known-hosts file that holds each host's key",
    )
    first.add_argument(
        "--jump", metavar="DESTINATION", help="the jump host to reach the hosts through"
    )
    first.add_argument(
        "--model",
        metavar="PATH",
        help="the checkpoint directory every engine host holds, at one absolute path, or the "
        "hf://OWNER/NAME or s3://BUCKET/PREFIX source to fetch",
    )
    first.add_argument(
        "--engine-key",
        action="store_true",
        help="also generate an engine API key, in the secrets file",
    )
    first.add_argument(
        "--backend",
        metavar="NAME",
        help="the engine backend (default: the launch policy's own)",
    )
    first.add_argument(
        "--transport",
        choices=(deploy_init.TCP, deploy_init.RDMA),
        help="how the engines send KV (default: discover derives it from the hosts)",
    )
    first.add_argument(
        "--name",
        help=f"the fleet's name, which names its run directory (default: {deploy_init.FLEET_NAME})",
    )
    first.add_argument(
        "--router-pair",
        action="store_true",
        help="run a standby router on the second host. Run HAProxy and the witness that "
        "grants the pair's lease on the third. The routers then survive the loss of either "
        "router host, and the fleet file names the host losses the fleet survives. This needs "
        "three hosts or more (default: one router, with no failover)",
    )
    first.add_argument(
        "--model-token-env",
        metavar="NAME",
        help="the variable on this workstation that holds a private hf:// or s3:// source's token",
    )
    first.add_argument(
        "--gpus-per-engine",
        type=_gpus_per_engine,
        metavar="N",
        help="how many GPUs each engine takes. Every host then runs as many engines as its "
        "GPUs hold. The fleet names each engine in spec.engines.nodes. N must divide each "
        "host's GPUs (default: discover derives the engines. It derives two on one host, or "
        "one on each of several hosts. Each gets an equal share of its host's GPUs)",
    )
    first.add_argument(
        "--interface",
        metavar="NAME",
        help="the network interface every host serves on: the routers, HAProxy, the engines "
        "and their sidecars take its address on their host. Each host must hold one address "
        "on it (default: the default route's interface)",
    )


def _init_options(action: argparse.ArgumentParser) -> None:
    action.add_argument(
        "--target",
        choices=("ssh", "local"),
        default="ssh",
        help="where the fleet runs: on SSH hosts or on this workstation. On SSH hosts, init "
        "inspects each host from the release's host image. A Kubernetes fleet needs no init "
        "(default: %(default)s)",
    )
    action.add_argument(
        "--out",
        type=Path,
        help="with --target ssh, the NarwhalFleet file to write. init also writes FILE's "
        "-secrets file beside it. init refuses to overwrite either file (default: "
        f"{deploy_init.FLEET_FILE})",
    )
    release = action.add_mutually_exclusive_group()
    release.add_argument(
        "--release",
        metavar="VERSION",
        help="with --target ssh, the Narwhal release whose manifest to read from its GitHub "
        "release over HTTPS. It must be this Narwhal's (default: this Narwhal's version)",
    )
    release.add_argument(
        "--release-manifest",
        type=Path,
        metavar="FILE",
        help="with --target ssh, read the release manifest from FILE. FILE is a "
        f"{release_manifest.FILE_NAME} copied for an air-gapped or pre-release deploy. cosign "
        "checks its signature with the bundle FILE.sigstore.json beside it",
    )
    action.add_argument(
        "--skip-signature-check",
        action="store_true",
        help="with --target ssh, write the fleet from the --release-manifest FILE without "
        "checking its signature, for a manifest a maintainer built locally. init prints a note",
    )
    action.add_argument(
        "--name",
        help="with --target ssh, the fleet's name, written as spec.ssh.monitoring.fleetName. "
        "The name is the fleet label of its series and the name of its run directory (default: "
        f"{deploy_init.FLEET_NAME})",
    )
    action.add_argument(
        "--router-pair",
        action="store_true",
        help="with --target ssh, run a standby router on the second host. Run HAProxy and the "
        "witness that grants the pair's lease on the third. The routers then survive the loss "
        "of either router host, and the fleet file names the host losses the fleet survives. "
        "This needs three hosts or more (default: one router, with no failover)",
    )
    action.add_argument(
        "--model-token-env",
        metavar="NAME",
        help="with --target ssh and a private hf:// or s3:// source, the variable on this "
        "workstation that holds the source's token. init fetches with it and writes it to the "
        "secrets file as modelToken",
    )
    action.add_argument(
        "--gpus-per-engine",
        type=_gpus_per_engine,
        metavar="N",
        help="with --target ssh, how many GPUs each engine takes. Every host then runs as "
        "many engines as its GPUs hold. The fleet names each engine in spec.engines.nodes. N "
        "must divide each host's GPUs (default: discover derives the engines. It derives two "
        "on one host, or one on each of several hosts. Each gets an equal share of its "
        "host's GPUs)",
    )
    action.add_argument(
        "--interface",
        metavar="NAME",
        help="with --target ssh, the network interface every host serves on, written as "
        "spec.engines.fabricInterface. The routers, HAProxy, the engines and their sidecars "
        "take its address on their host. Over ucx_tcp, init writes no fabricInterface for a "
        "bridge, which UCX does not list. Each host must hold one address on it (default: the "
        "default route's interface)",
    )
    action.add_argument(
        "--run",
        type=Path,
        help=f"with --target local, the run directory to write {LOCAL_FLEET} and the downloads "
        f"into (default: {LOCAL_RUN})",
    )
    action.add_argument(
        "--template",
        metavar="NAME",
        help="with --target local, the installed dev template, by file name, or a template "
        "file's path (default: direct-ernie45-03b-v1.json)",
    )
    action.add_argument(
        "--engine-count",
        type=int,
        metavar="N",
        help="with --target local, the number of engines, 2 to 8, written as "
        "spec.local.engineCount (default: the template's)",
    )
    action.add_argument(
        "--port-base",
        type=int,
        metavar="PORT",
        help="with --target local, the router's port, written as spec.local.portBase "
        "(default: the template's, 18000 in the installed templates)",
    )
    action.add_argument(
        "--accelerator",
        metavar="BUILD",
        help="with --target local and a template whose engines start directly, the engine "
        "build to download: auto, none for the CPU, or a build the template pins (default: auto)",
    )
    action.add_argument(
        "--hosts",
        action="append",
        default=[],
        metavar="HOST[,HOST...]",
        help="with --target ssh, each engine host's SSH destination, such as deploy@host-a; "
        "repeatable",
    )
    action.add_argument(
        "--known-hosts",
        metavar="FILE",
        help="with --target ssh, the known-hosts file that holds each host's key. init checks "
        "the hosts against it and writes it as spec.ssh.knownHosts",
    )
    action.add_argument(
        "--jump",
        metavar="DESTINATION",
        help="with --target ssh, the jump host to reach the hosts through, written as "
        "spec.ssh.jump",
    )
    action.add_argument(
        "--model",
        metavar="PATH",
        help="with --target ssh, the checkpoint directory every engine host holds, at one "
        "absolute path, or the hf://OWNER/NAME or s3://BUCKET/PREFIX source to fetch. init "
        "reads config.json and the tree digest from it and names the served model after it. "
        "With --target local, the GGUF file or checkpoint directory matching the template's "
        "checksums, written as spec.local.model",
    )
    action.add_argument(
        "--engine-key",
        action="store_true",
        help="also generate an engine API key, in the secrets file",
    )
    action.add_argument(
        "--backend",
        metavar="NAME",
        help="the engine backend, which init writes as the launch entry "
        "NARWHAL_ENGINE_BACKEND (default: the launch policy's own)",
    )
    action.add_argument(
        "--transport",
        choices=(deploy_init.TCP, deploy_init.RDMA),
        help="how the engines send KV. init writes it as the launch entry "
        f"NARWHAL_TRANSFER_TRANSPORT. {deploy_init.TCP} caps the context at "
        f"{deploy_init.TCP_CONTEXT} tokens (default: none written. discover then derives "
        f"{deploy_init.RDMA} when the engines span machines that each have an HCA, and "
        f"{deploy_init.TCP} otherwise)",
    )


def _check_options(args: argparse.Namespace) -> None:
    """Refuse the options of another target."""
    if args.target == "local":
        for option in (
            "timeout",
            "namespace",
            "until",
            "trial",
            "model",
            "reuse_from",
            "release",
            "release_manifest",
            "skip_signature_check",
            "concurrency",
        ):
            if getattr(args, option, None):
                name = option.replace("_", "-")
                raise ValueError(f"--{name} does not apply to --target local")
        return
    if args.fleet is None and (args.target == "ssh" or args.action in ("plan", "run")):
        args.fleet = Path(deploy_init.FLEET_FILE)
        if not args.fleet.exists():
            where = "on SSH hosts, " if args.target == "ssh" else ""
            write = (
                (
                    "give run --hosts, --known-hosts and --model to write it"
                    if args.action == "run"
                    else "write it with narwhal deploy init"
                )
                if args.target == "ssh"
                else "copy deploy/layouts/kubernetes/fleet.yaml there"
            )
            raise ValueError(
                f"--fleet: {where}{args.action} reads the fleet from {args.fleet}, which does "
                f"not exist; {write}, or name the fleet file"
            )
    if args.run is None:
        args.run = default_run(args)
    if args.action == "down" and args.concurrency is not None and args.target != "ssh":
        raise ValueError(
            "--concurrency applies on SSH hosts only: the controller stops a Kubernetes fleet"
        )
    if getattr(args, "alongside", False):
        raise ValueError("--alongside starts a fleet beside another; use it with --target local")
    if args.action in ("plan", "run"):
        check_trial(args)
        check_signature(args)
    if args.target != "kubernetes":
        for option in ("timeout", "delete", "namespace"):
            if getattr(args, option, None):
                raise ValueError(
                    f"--{option} follows a Kubernetes cluster's {fleet_resource.KIND}; use it "
                    "with --target kubernetes"
                )


def _followed_namespace(run: Path) -> str | None:
    """Return the namespace of the fleet a Kubernetes run directory follows, or None."""
    path = run / kubernetes_cli.FLEET_FILE
    try:
        found = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    namespace = found.get("namespace") if isinstance(found, dict) else None
    return namespace if isinstance(namespace, str) else None


def _environment(args: argparse.Namespace, environ: Mapping[str, str]) -> dict[str, str] | None:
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
        namespace = args.namespace or _followed_namespace(args.run)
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
    if args.action in FILE_ACTIONS and not (args.action == "tunnel" and args.fleet is None):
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


def _dispatch(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    if args.action == "run" and (code := first_run(args)) is not None:
        return code
    if args.action in STAGE_COMMANDS:
        try:
            _check_options(args)
        except ValueError as error:
            invalid(args.action, [str(error)])
            return 2
    if getattr(args, "target", None) == "local" and args.action in (*STAGE_COMMANDS, "init"):
        return local_command(args)
    found = _environment(args, environ)
    if found is None:
        return 2
    env = found
    if args.action in STAGE_COMMANDS:
        commands = CLUSTER_COMMANDS if args.target == "kubernetes" else STAGE_COMMANDS
        try:
            return commands[args.action](args, env)
        except (RunLocked, HelpersSurvived) as error:
            found = getattr(error, "stale_lock", None)
            if found is not None:
                print(f"narwhal: deploy {args.action}: {stale_notice(found)}", file=sys.stderr)
                results.set_data({"stale_lock": dict(found)})
            results.record_error("operation_failed", str(error), stage=args.action)
            results.set_status("error")
            print(f"narwhal: deploy {args.action}: {error}", file=sys.stderr)
            return 4
    if args.action in ("shell", "tunnel") and results.json_mode():
        raise ValueError(f"deploy {args.action} is interactive; run it without --format json")
    if args.action == "init":
        return init_command(args, env)
    if args.action == "discover":
        return discover_command(args, env)
    if args.action == "cache-groups":
        return cache_groups_command(args, env)
    if args.action in ("transfer-measure", "fabric") and args.run is None:
        args.run = default_run(args)
    if args.action == "shell" and args.run is None and args.fleet is not None:
        run = default_run(args)
        if (run / run_record.RECORD).is_file():
            args.run = run
    if args.action == "tunnel" and args.hosts is None and args.fleet is not None:
        run = args.run or default_run(args)
        if (run / run_record.RECORD).is_file():
            args.run = run
            _, hosts = ssh_commands.recorded(args, env)
            return tunnel_command(args, hosts, env)
    hosts = fleet_hosts(args, env)
    if args.action == "access":
        return access_command(hosts, env)
    actions = {
        "transfer-measure": transfer_measure_command,
        "fabric": fabric_command,
        "shell": shell_command,
        "tunnel": tunnel_command,
    }
    return actions[args.action](args, hosts, env)


def run(args: argparse.Namespace) -> int:
    """Run one `narwhal deploy` action and return its exit code."""
    results.set_operation("deploy " + args.action)
    context = f"deploy {args.action}"
    try:
        return _dispatch(args, os.environ)
    except (
        RemoteError,
        RemoteTimeout,
        kubernetes_target.ClusterError,
        kubernetes_cli.FleetConflict,
        fabric.FabricFailure,
        remote.StepFailed,
        supervision.SupervisionError,
    ) as exc:
        if results.json_mode():
            raise
        return failure("narwhal", context, exc, 1)
    except (ValueError, KeyError, TypeError, FileExistsError, FileNotFoundError) as exc:
        if results.json_mode():
            raise
        return failure("narwhal", context, exc, 2)
    except OSError as exc:
        if results.json_mode():
            raise
        return failure("narwhal", context, exc, 1)
