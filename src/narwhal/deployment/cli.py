"""The `narwhal deploy` command, its actions and their options."""

from __future__ import annotations

import argparse
import ipaddress
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .. import command_results as results
from ..cli_support import documentation, failure, positive_seconds
from ..dev import target as local_target
from ..dev.deploy_commands import local_command
from . import remote
from .capacity import fabric
from .kubernetes import cli as kubernetes_cli
from .kubernetes.commands import CLUSTER_COMMANDS
from .kubernetes.graph import KUBERNETES_GRAPH
from .kubernetes.target import deployment as kubernetes_target
from .pipeline import action_env, run_record, supervision
from .pipeline.action_env import ATTACH_ACTIONS
from .pipeline.command_rows import RUNS, default_run, invalid
from .pipeline.commands import RemoteError, RemoteTimeout
from .pipeline.deploy_graph import DEPLOY_GRAPH, TRIAL_STAGE
from .pipeline.run_record import RunLocked
from .pipeline.runner.contract import HelpersSurvived
from .pipeline.runner.run import stale_notice
from .spec import deploy_init, release_manifest
from .spec.fleet_resource import identity as fleet_resource
from .ssh import commands as ssh_commands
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
)
from .ssh.target import deployment as stage_run

RUN_STAGES = DEPLOY_GRAPH.order()[: DEPLOY_GRAPH.order().index(TRIAL_STAGE) + 1] + tuple(
    stage for stage in KUBERNETES_GRAPH.order() if stage not in DEPLOY_GRAPH.stages
)

ROUTER_PAIR_HELP = (
    "add a standby router, HAProxy and the lease witness. HAProxy and the witness run on the first "
    "host in --hosts without GPUs, or on the third host in --hosts when every host has GPUs. The "
    "standby router runs on another host. Needs three or more hosts"
)

DESCRIPTIONS = {
    "init": "Write a NarwhalFleet file for SSH hosts or for this workstation. With --target "
    "ssh, pull the release's host image on each host and inspect the host from it. Read the "
    "model's config.json and checkpoint digest there. Fetch a hf:// or s3:// model once to "
    "learn its digest. Write a secrets file beside the fleet file with a generated router "
    "token, and with an engine key when --engine-key is set. With --target local, write a "
    "fleet file that names a dev template into the run directory, and download the engine "
    "build, model and tokenizer files that the template pins.",
    "plan": "Check the deployment inputs and print whether run would run or skip each stage, "
    "and why. On SSH hosts, also check the Docker daemon and the listening ports of each "
    "host.",
    "run": "Deploy the fleet of a fleet file by running each stage whose recorded result is not "
    "current. Stop at the first stage that fails. On SSH hosts with no fleet file, "
    "write one first from --hosts, --known-hosts and --model, as init does, and check "
    "each host as plan does. With --trial, also run the capacity trial. With --target "
    "kubernetes, apply the NarwhalFleet and follow its controller until the fleet is "
    "ready.",
    "status": "Print the state and evidence of each stage from the run record and check "
    "whether each process that the run started still runs.",
    "down": "Stop the monitoring stack, load balancer, routers, sidecars and engines that the "
    "run started. On SSH hosts, stop each one only while its recorded identity still "
    "matches, and print each as stopped or not running.",
    "discover": "Inspect the GPUs, the engine image and the checkpoint of every host of the "
    "fleet file and write the generated configuration. Log in to each host with its pinned "
    "host key. The configuration is the host inventory, the launch records, fleet.json and "
    "deployment.env.",
    "access": "Log in once to each host of the inventory with its pinned host key and record "
    "its hostname in a private log.",
    "transfer-measure": "Measure the KV handoffs of every engine whose backend sizes its "
    "fabric budget from them. Measure each handoff to the next idle engine with the same "
    "launch inputs.",
    "cache-groups": "Group the engine roles of the launch records into cache-equivalence "
    "groups and write cache-groups.json. The groups follow image, model, allocation, runtime "
    "and transport, and the captured cache layout or measured KV handoff of each engine.",
    "fabric": "Size the KV budget of each cache group and qualify every directed edge between "
    "engine hosts against it with iperf3 or ib_write_bw. With --retained, reuse each sample "
    "whose link record is unchanged.",
    "shell": "Open an interactive shell on the host of a role. When the run directory holds a "
    "run record, open the shell in the host image, in the deployment directory of the run, "
    "with the role environment loaded.",
    "tunnel": "Forward loopback ports of the workstation to the host of a role until interrupted.",
}
FILE_ACTIONS = tuple(name for name in DESCRIPTIONS if name not in ("init", "cache-groups"))
STAGE_ACTIONS = ("plan", "run", "status", "down")
RECORDED_ACTIONS = ("transfer-measure", "fabric", "cache-groups")
LOCAL_RUN = local_target.DEFAULT_RUN
LOCAL_FLEET = local_target.FLEET_FILE


def forward_ports(value: str) -> tuple[int, int]:
    """Local and remote ports parsed from LOCAL_PORT:REMOTE_PORT."""
    if not re.fullmatch(r"[0-9]{1,5}:[0-9]{1,5}", value):
        raise argparse.ArgumentTypeError("Use LOCAL_PORT:REMOTE_PORT")
    local, remote = map(int, value.split(":"))
    if not all(1 <= port <= 65535 for port in (local, remote)):
        raise argparse.ArgumentTypeError("Ports must be between 1 and 65535")
    return local, remote


def _concurrency(value: str) -> int:
    try:
        count = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Use a whole number of instances") from None
    if count < 1:
        raise argparse.ArgumentTypeError("Use at least 1")
    return count


def _gpus_per_engine(value: str) -> int:
    try:
        count = int(value)
    except ValueError:
        count = 0
    if count < 1:
        raise argparse.ArgumentTypeError(f"{value!r}: give a whole number of GPUs, 1 or more")
    return count


def role_file(value: str) -> tuple[str, Path]:
    """Engine role and path parsed from ROLE=PATH."""
    role, separator, path = value.partition("=")
    if not separator or not re.fullmatch(r"engine-[1-9][0-9]*", role) or not path:
        raise argparse.ArgumentTypeError("Use ROLE=PATH with an engine-<n> role")
    return role, Path(path)


def add_commands(commands: Any) -> None:
    """Add the `narwhal deploy` command and its actions to the parser."""
    deploy = commands.add_parser(
        "deploy",
        help="Deploy a fleet to SSH hosts, a Kubernetes cluster or this workstation",
        description="Deploy a fleet to SSH hosts, a Kubernetes cluster or this workstation, as "
        "--target selects. init writes the fleet file. plan checks the inputs and prints what "
        "run would do. run deploys the fleet and resumes at the stage that did not pass. status "
        "reports the run. down stops what the run started. On SSH hosts, discover inspects the "
        "hosts and writes the generated configuration. access checks every login. From a run "
        "directory whose roles stage passed, transfer-measure measures KV handoffs. "
        "cache-groups groups the engines that share a fabric budget. fabric qualifies every "
        "directed edge between engine hosts. shell opens a shell on the host of a role. tunnel "
        "forwards workstation ports to the host of a role.",
        epilog=documentation("reference/cli/deploy.md"),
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
            if name in ATTACH_ACTIONS:
                default = (
                    ". Applies on SSH hosts and with --target kubernetes (default: "
                    f"{deploy_init.FLEET_FILE} on SSH hosts, the fleet of --namespace with "
                    "--target kubernetes)"
                )
            elif name in STAGE_ACTIONS:
                default = (
                    f" (default: {deploy_init.FLEET_FILE}, or {LOCAL_FLEET} in the run "
                    "directory with --target local)"
                )
            elif name == "tunnel":
                default = f" (default: {deploy_init.FLEET_FILE} when it exists)"
            else:
                default = f" (default: {deploy_init.FLEET_FILE})"
            action.add_argument(
                "--fleet",
                type=Path,
                metavar="FILE",
                help=f"fleet file, a {fleet_resource.KIND} manifest in YAML" + default,
            )
        if name in ATTACH_ACTIONS:
            action.add_argument(
                "--namespace",
                metavar="NAME",
                help="namespace of the fleet to follow. Applies with --target kubernetes "
                "(default: the namespace that the run directory follows)",
            )
        if name not in ("plan", "run", "status", "down", *RECORDED_ACTIONS):
            action.add_argument(
                "--config",
                type=Path,
                default=Path("config"),
                metavar="DIR",
                help="directory of the files that discover generates: hosts.local.json, "
                "fleet.json, engine-launch.local.json and deployment.env (default: %(default)s)",
            )
        if name in ("plan", "run", "status", "down"):
            action.add_argument(
                "--run",
                type=Path,
                help="run directory for the run record. run creates it (default: "
                f"{RUNS}/NAME, where NAME is spec.ssh.monitoring.fleetName on SSH hosts or "
                f"metadata.namespace with --target kubernetes, and {LOCAL_RUN} with --target "
                "local)",
            )
            action.add_argument(
                "--target",
                choices=("ssh", "kubernetes", "local"),
                default="ssh",
                help="target of the fleet: ssh for SSH hosts, kubernetes for a Kubernetes "
                "cluster, local for this workstation with a dev template (default: %(default)s)",
            )
            if name == "run":
                action.add_argument(
                    "--alongside",
                    action="store_true",
                    help="start this fleet while another local fleet is up. Applies with "
                    "--target local",
                )
                _first_run_options(action)
            if name in ("run", "down"):
                waits, seconds = (
                    ("run follows the fleet until it is ready", kubernetes_cli.FOLLOW_SECONDS)
                    if name == "run"
                    else ("down waits for the fleet to stop", kubernetes_cli.STOP_SECONDS)
                )
                action.add_argument(
                    "--timeout",
                    type=positive_seconds,
                    metavar="SECONDS",
                    help=f"seconds that {waits}. Applies with --target kubernetes (default: "
                    f"{seconds})",
                )
            if name == "down":
                action.add_argument(
                    "--concurrency",
                    type=_concurrency,
                    metavar="N",
                    help="number of processes of one kind that down stops at once. Applies on "
                    f"SSH hosts (default: {stage_run.CONCURRENCY})",
                )
                action.add_argument(
                    "--delete",
                    action="store_true",
                    help="delete the NarwhalFleet after it stops with --target kubernetes, or "
                    "the run directory with its downloads and logs with --target local",
                )
            if name == "plan":
                action.add_argument(
                    "--model",
                    metavar="PATH",
                    help="model directory, or its config.json, on the workstation. plan "
                    "estimates from it whether the first-token budget fits slo.ttft_s "
                    "(default: on SSH hosts, the config.json of the fetched checkpoint or the "
                    "one on the first engine host)",
                )
            if name in ("plan", "run"):
                release = action.add_mutually_exclusive_group()
                release.add_argument(
                    "--release",
                    metavar="VERSION",
                    help="Narwhal release whose manifest to read from its GitHub release over "
                    "HTTPS. It must equal spec.release.version (default: spec.release.version)",
                )
                release.add_argument(
                    "--release-manifest",
                    type=Path,
                    metavar="FILE",
                    help=f"local copy of the release manifest, a {release_manifest.FILE_NAME}. "
                    "Its SHA-256 must equal spec.release.manifestSha256. On SSH hosts, cosign "
                    "checks its signature with the bundle FILE.sigstore.json beside it",
                )
                action.add_argument(
                    "--skip-signature-check",
                    action="store_true",
                    help="deploy the --release-manifest file without a check of its signature "
                    "and print a note. Applies on SSH hosts",
                )
                action.add_argument(
                    "--until",
                    choices=RUN_STAGES,
                    metavar="STAGE",
                    help=f"last stage to run (default: {stage_run.LAST_STAGE}, "
                    f"{TRIAL_STAGE} with --trial, or "
                    f"{kubernetes_target.LAST_STAGE} with --target kubernetes)",
                )
                action.add_argument(
                    "--trial",
                    type=Path,
                    metavar="TRIAL",
                    help="narwhal.capacity-trial trial file. The capacity trial of this file "
                    "runs against its thresholds after the monitoring stack. Applies on SSH "
                    "hosts",
                )
                action.add_argument(
                    "--concurrency",
                    type=_concurrency,
                    metavar="N",
                    help="number of instances of a concurrent stage, and of their live checks, "
                    f"that run at once. Applies on SSH hosts (default: {stage_run.CONCURRENCY})",
                )
                action.add_argument(
                    "--reuse-from",
                    metavar="RUN",
                    help="earlier run whose profiles and calibration to copy while every input "
                    "that they depend on matches: its run directory on SSH hosts, or the UID "
                    "of an earlier fleet from status.previousRuns with --target kubernetes. "
                    f"The UID sets spec.reuseFrom of the {fleet_resource.KIND}",
                )
            continue
        if name not in ("discover", *RECORDED_ACTIONS):
            action.add_argument(
                "--hosts",
                type=Path,
                help="host inventory file (default: hosts.local.json in --config)",
            )
        if name in ("discover", "transfer-measure", "fabric"):
            action.add_argument(
                "--out",
                type=Path,
                required=True,
                help="new private output directory. The command creates it",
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
                help="run directory where the roles stage wrote the launch records",
            )
            action.add_argument(
                "--cache-layout",
                type=role_file,
                action="append",
                default=[],
                metavar="ROLE=PATH",
                help="captured cache-layout.json of an engine role. Repeat for every engine "
                "that captures its cache layout",
            )
            action.add_argument(
                "--transfer-record",
                type=role_file,
                action="append",
                default=[],
                metavar="ROLE=PATH",
                help="measured transfer.json of an engine role. Repeat for every engine whose "
                "KV handoffs are measured",
            )
        if name in ("transfer-measure", "fabric"):
            action.add_argument(
                "--run",
                type=Path,
                help="run directory whose roles stage passed on every host (default: "
                f"{RUNS}/NAME, where NAME is spec.ssh.monitoring.fleetName)",
            )
        if name == "fabric":
            action.add_argument(
                "--groups",
                type=Path,
                required=True,
                help="cache-groups.json that cache-groups derived from the launch records of "
                "this run",
            )
            action.add_argument(
                "--retained",
                type=Path,
                help="earlier fabric output directory whose samples to reuse while their links "
                "are unchanged",
            )
        if name == "shell":
            action.add_argument(
                "--role",
                required=True,
                help="role whose host to open, such as router or engine-1",
            )
            action.add_argument(
                "--run",
                type=Path,
                help="run directory whose roles stage passed. The shell then opens in the host "
                "image with the role environment loaded (default: the run directory of the "
                f"fleet under {RUNS} when it has a run record)",
            )
        if name == "tunnel":
            action.add_argument(
                "--role",
                default="router",
                help="role whose host to forward to (default: %(default)s)",
            )
            action.add_argument(
                "--run",
                type=Path,
                help="run directory whose record has the host of the role. Applies without "
                f"--hosts (default: {RUNS}/NAME, where NAME is spec.ssh.monitoring.fleetName)",
            )
            action.add_argument(
                "--forward",
                type=forward_ports,
                action="append",
                required=True,
                metavar="LOCAL_PORT:REMOTE_PORT",
                help="workstation port on 127.0.0.1 and the host port that it forwards to. "
                "Repeat for each forward",
            )
            action.add_argument(
                "--remote-address",
                type=ipaddress.ip_address,
                default="127.0.0.1",
                help="address that the forwards connect to from the host (default: %(default)s)",
            )


def _first_run_options(action: argparse.ArgumentParser) -> None:
    first = action.add_argument_group(
        "a first run",
        f"On SSH hosts with no fleet file, run writes {deploy_init.FLEET_FILE} and its secrets "
        "file from these options, as init does, and then deploys the fleet. With a fleet file, "
        "run rejects these options.",
    )
    first.add_argument(
        "--hosts",
        action="append",
        default=[],
        metavar="HOST[,HOST...]",
        help="SSH destination of each engine host, such as deploy@host-a. Repeat the option or "
        "separate the hosts with commas",
    )
    first.add_argument(
        "--known-hosts",
        metavar="FILE",
        help="known-hosts file with the key of each host",
    )
    first.add_argument(
        "--jump", metavar="DESTINATION", help="jump host through which to reach the hosts"
    )
    first.add_argument(
        "--model",
        metavar="PATH",
        help="checkpoint directory at one absolute path on every engine host, or the "
        "hf://OWNER/NAME or s3://BUCKET/PREFIX source to fetch",
    )
    first.add_argument(
        "--engine-key",
        action="store_true",
        help="generate an engine API key in the secrets file",
    )
    first.add_argument(
        "--backend",
        metavar="NAME",
        help="engine backend (default: the backend of the launch policy)",
    )
    first.add_argument(
        "--transport",
        choices=(deploy_init.TCP, deploy_init.RDMA),
        help="transport of the KV handoff (default: discover derives it from the hosts)",
    )
    first.add_argument(
        "--name",
        help=f"name of the fleet and of its run directory (default: {deploy_init.FLEET_NAME})",
    )
    first.add_argument(
        "--router-pair",
        action="store_true",
        help=ROUTER_PAIR_HELP,
    )
    first.add_argument(
        "--model-token-env",
        metavar="NAME",
        help="environment variable on this workstation that contains the token of a private "
        "hf:// or s3:// source",
    )
    first.add_argument(
        "--gpus-per-engine",
        type=_gpus_per_engine,
        metavar="N",
        help="number of GPUs of each engine. Each host runs as many engines as its GPUs allow, "
        "and N must divide the GPU count of each host (default: discover derives two "
        "engines on one host, or one engine on each of several hosts)",
    )
    first.add_argument(
        "--interface",
        metavar="NAME",
        help="network interface that every host serves on. The routers, HAProxy, the engines and "
        "their sidecars use its address on their host. Each host must have one address on "
        "it (default: the interface of the default route)",
    )


def _init_options(action: argparse.ArgumentParser) -> None:
    action.add_argument(
        "--target",
        choices=("ssh", "local"),
        default="ssh",
        help="target of the fleet: ssh for SSH hosts, local for this workstation "
        "(default: %(default)s)",
    )
    action.add_argument(
        "--out",
        type=Path,
        help="NarwhalFleet file to write. init writes the secrets file beside it, with "
        "-secrets added to the file name, and refuses to overwrite either file. Applies with "
        f"--target ssh (default: {deploy_init.FLEET_FILE})",
    )
    release = action.add_mutually_exclusive_group()
    release.add_argument(
        "--release",
        metavar="VERSION",
        help="Narwhal release whose manifest to read from its GitHub release over HTTPS. It "
        "must equal the installed Narwhal version. Applies with --target ssh (default: the "
        "installed Narwhal version)",
    )
    release.add_argument(
        "--release-manifest",
        type=Path,
        metavar="FILE",
        help=f"local copy of the release manifest, a {release_manifest.FILE_NAME}. cosign "
        "checks its signature with the bundle FILE.sigstore.json beside it. Applies with "
        "--target ssh",
    )
    action.add_argument(
        "--skip-signature-check",
        action="store_true",
        help="write the fleet file from the --release-manifest file without a check of its "
        "signature and print a note. Applies with --target ssh",
    )
    action.add_argument(
        "--name",
        help="name of the fleet, written as spec.ssh.monitoring.fleetName. It is the fleet "
        "label of the metric series and the name of the run directory. Applies with --target "
        f"ssh (default: {deploy_init.FLEET_NAME})",
    )
    action.add_argument(
        "--router-pair",
        action="store_true",
        help=f"{ROUTER_PAIR_HELP}. Applies with --target ssh",
    )
    action.add_argument(
        "--model-token-env",
        metavar="NAME",
        help="environment variable on this workstation that contains the token of a private "
        "hf:// or s3:// source. init fetches with the token and writes it to the secrets "
        "file as modelToken. Applies with --target ssh",
    )
    action.add_argument(
        "--gpus-per-engine",
        type=_gpus_per_engine,
        metavar="N",
        help="number of GPUs of each engine. Each host runs as many engines as its GPUs allow, "
        "and N must divide the GPU count of each host. init lists each engine in "
        "spec.engines.nodes. Applies with --target ssh (default: discover derives two "
        "engines on one host, or one engine on each of several hosts)",
    )
    action.add_argument(
        "--interface",
        metavar="NAME",
        help="network interface that every host serves on, written as "
        "spec.engines.fabricInterface. The routers, HAProxy, the engines and their sidecars "
        "use its address on their host. Each host must have one address on it. Over "
        "ucx_tcp, init writes no fabricInterface for a bridge. Applies with --target ssh "
        "(default: the interface of the default route)",
    )
    action.add_argument(
        "--run",
        type=Path,
        help=f"run directory that receives {LOCAL_FLEET} and the downloads. Applies with "
        f"--target local (default: {LOCAL_RUN})",
    )
    action.add_argument(
        "--template",
        metavar="NAME",
        help="file name of an installed dev template, or the path of a template file. Applies "
        "with --target local (default: direct-ernie45-03b-v1.json)",
    )
    action.add_argument(
        "--engine-count",
        type=int,
        metavar="N",
        help="number of engines, from 2 to 8, written as spec.local.engineCount. Applies with "
        "--target local (default: the template's count)",
    )
    action.add_argument(
        "--port-base",
        type=int,
        metavar="PORT",
        help="TCP port of the router, written as spec.local.portBase. Applies with --target "
        "local (default: the template's port, 18000 in the installed templates)",
    )
    action.add_argument(
        "--accelerator",
        metavar="BUILD",
        help="engine build to download: auto, none for the CPU, or a build that the template "
        "pins. Applies with --target local and a template whose engines start directly "
        "(default: auto)",
    )
    action.add_argument(
        "--hosts",
        action="append",
        default=[],
        metavar="HOST[,HOST...]",
        help="SSH destination of each engine host, such as deploy@host-a. Repeat the option or "
        "separate the hosts with commas. Applies with --target ssh",
    )
    action.add_argument(
        "--known-hosts",
        metavar="FILE",
        help="known-hosts file with the key of each host, written as spec.ssh.knownHosts. "
        "Applies with --target ssh",
    )
    action.add_argument(
        "--jump",
        metavar="DESTINATION",
        help="jump host through which to reach the hosts, written as spec.ssh.jump. Applies "
        "with --target ssh",
    )
    action.add_argument(
        "--model",
        metavar="PATH",
        help="checkpoint directory at one absolute path on every engine host, or the "
        "hf://OWNER/NAME or s3://BUCKET/PREFIX source to fetch. With --target local, the GGUF "
        "file or checkpoint directory that matches the checksums of the template, written as "
        "spec.local.model",
    )
    action.add_argument(
        "--engine-key",
        action="store_true",
        help="generate an engine API key in the secrets file. Applies with --target ssh",
    )
    action.add_argument(
        "--backend",
        metavar="NAME",
        help="engine backend, written as the launch entry NARWHAL_ENGINE_BACKEND. Applies with "
        "--target ssh (default: the backend of the launch policy)",
    )
    action.add_argument(
        "--transport",
        choices=(deploy_init.TCP, deploy_init.RDMA),
        help="transport of the KV handoff, written as the launch entry "
        f"NARWHAL_TRANSFER_TRANSPORT. With {deploy_init.TCP}, init caps the context at "
        f"{deploy_init.TCP_CONTEXT} tokens unless every engine runs on one SSH host and init's "
        "probe shows NVLink connecting each engine's GPUs to every other engine's GPUs. Applies "
        "with --target ssh (default: none written, "
        f"and discover derives {deploy_init.RDMA} when the engines span machines that each "
        f"have a host channel adapter (HCA), and {deploy_init.TCP} otherwise)",
    )


def _check_options(args: argparse.Namespace) -> None:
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
    elif args.fleet is None and args.run is None and Path(deploy_init.FLEET_FILE).is_file():
        args.fleet = Path(deploy_init.FLEET_FILE)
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
    found = action_env.environment(args, environ)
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
    actions = {
        "transfer-measure": transfer_measure_command,
        "fabric": fabric_command,
        "shell": shell_command,
        "tunnel": tunnel_command,
    }
    if args.action in RECORDED_ACTIONS or (args.action == "shell" and args.run is not None):
        # These read the hosts from the run record, and the inventory of discover lies there.
        return actions[args.action](args, [], env)
    hosts = fleet_hosts(args, env)
    if args.action == "access":
        return access_command(hosts, env)
    return actions[args.action](args, hosts, env)


def run(args: argparse.Namespace) -> int:
    """Run a `narwhal deploy` action and return its exit code."""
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
