"""The `narwhal deploy` commands for SSH hosts, Kubernetes clusters and this workstation.

They discover, reach and run a fleet on SSH hosts from the release's images, apply and follow a
Kubernetes cluster's `NarwhalFleet`, or run a fleet on this workstation.
"""

from __future__ import annotations

import argparse
import dataclasses
import ipaddress
import json
import os
import re
import shlex
import sys
import uuid
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from functools import partial
from importlib import metadata
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

from .. import command_results as results
from ..cli_errors import failure
from ..dev import target as local_target
from . import (
    cache_groups,
    deploy_init,
    deployment_status,
    discovery,
    fabric,
    feasibility,
    fleet_resource,
    fleet_spec,
    kubernetes_cli,
    kubernetes_target,
    listen_ports,
    model_fetch,
    progress,
    release_manifest,
    remote,
    run_record,
    stages,
    supervision,
    topology,
)
from . import deploy as stage_run
from . import trial as capacity
from .deploy_graph import DEPLOY_GRAPH
from .hosts import SSH, Host, RemoteError, RemoteTimeout, SignalStop, load_hosts
from .kubernetes_graph import KUBERNETES_GRAPH
from .launch_engine.evidence import CheckFailed
from .launch_engine.plan import launch_dtype, unloadable_dtype
from .role_env import read_environment
from .runner import (
    HelpersSurvived,
    RunCancelled,
    RunLocked,
    StageFailed,
    check_directory,
    stale_notice,
)

# The stages `narwhal deploy run --until` accepts, including the capacity trial. A Kubernetes stage
# has the name of the SSH stage it matches. `install`, which applies the engines' objects, is the
# one stage that exists only on Kubernetes.
RUN_STAGES = DEPLOY_GRAPH.order()[: DEPLOY_GRAPH.order().index(stage_run.TRIAL_STAGE) + 1] + tuple(
    stage for stage in KUBERNETES_GRAPH.order() if stage not in DEPLOY_GRAPH.stages
)
# The targets whose stage graph `plan`, `run`, `status` and `down` run in this process. Only the SSH
# target qualifies. On Kubernetes the fleet controller runs the graph, and the subcommands drive the
# NarwhalFleet through `kubernetes_cli`. test_kubernetes_target adds the Kubernetes target, to run
# the controller's stage actions through these commands.
TARGETS: dict[str, Any] = {"ssh": stage_run}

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
# The subcommands that read the fleet file.
FILE_ACTIONS = tuple(name for name in DESCRIPTIONS if name not in ("init", "cache-groups"))
# The subcommands run alone after discover, which read the variables it derived.
# The stage commands. With --target local they also run a fleet on this workstation, from the fleet
# file that init writes into the run directory.
STAGE_ACTIONS = ("plan", "run", "status", "down")
LOCAL_RUN = local_target.DEFAULT_RUN
# The run directories of the fleets on SSH hosts and Kubernetes, by `spec.ssh.monitoring.fleetName`
# or `metadata.namespace`.
RUNS = Path(".narwhal/runs")
LOCAL_FLEET = local_target.FLEET_FILE
# The stage commands that attach on Kubernetes to the fleet the cluster holds. Helm, kubectl or a
# GitOps tool may have applied that fleet, so these commands need no fleet file there.
ATTACH_ACTIONS = ("status", "down")
DERIVED_ACTIONS = ("transfer-measure", "fabric", "shell", "tunnel")


def _own(managers: list[str]) -> str:
    """Return the field managers as the subject of "own": "helm (Update) owns", "a and b own"."""
    return f"{', '.join(managers)} {'owns' if len(managers) == 1 else 'own'}"


def forward_ports(value: str) -> tuple[int, int]:
    """Parse LOCAL_PORT:REMOTE_PORT into a port pair."""
    if not re.fullmatch(r"[0-9]{1,5}:[0-9]{1,5}", value):
        raise argparse.ArgumentTypeError("Use LOCAL_PORT:REMOTE_PORT")
    local, remote = map(int, value.split(":"))
    if not all(1 <= port <= 65535 for port in (local, remote)):
        raise argparse.ArgumentTypeError("Ports must be between 1 and 65535")
    return local, remote


def _seconds(value: str) -> float:
    """Parse a positive number of seconds."""
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Use a number of seconds") from None
    if not 0 < seconds < 10**7:
        raise argparse.ArgumentTypeError("Use a positive number of seconds")
    return seconds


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
                    type=_seconds,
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


# The options of `init` that `run` takes to write the fleet file of a first run.
FIRST_RUN = (
    "hosts",
    "known_hosts",
    "jump",
    "model",
    "engine_key",
    "backend",
    "transport",
    "name",
    "router_pair",
    "model_token_env",
    "gpus_per_engine",
    "interface",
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
        "take its address on their host. Each host must hold one address on it (default: the "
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


def _init(args: argparse.Namespace, env: dict[str, str]) -> int:
    local = [
        option
        for option in ("run", "template", "engine_count", "port_base", "accelerator")
        if getattr(args, option) is not None
    ]
    if local:
        _invalid(
            [f"--{option.replace('_', '-')} applies to --target local only" for option in local]
        )
        return 2
    console = progress.terminal(results.json_mode())
    written = _write_fleet(args, args.out or Path(deploy_init.FLEET_FILE), console)
    if written is None:
        return 2
    results.set_data(written.data())
    print("Then:")
    for step in written.next_steps:
        print(f"  {step}")
    return 0


def _write_fleet(
    args: argparse.Namespace, out: Path, console: Any = None
) -> deploy_init.Written | None:
    """Write the SSH fleet file `out` and its secrets file from the options `init` and `run` share.

    Print what was written. Return None after naming each missing option. In a terminal, `console`
    shows the steps as they run and the fleet as a short summary. Elsewhere every value prints with
    its source.
    """
    refused = []
    if not args.hosts:
        refused.append("--hosts: name each engine host's SSH destination")
    if not args.known_hosts:
        refused.append("--known-hosts: name the known-hosts file that holds each host's key")
    if not args.model:
        refused.append(
            "--model: name the checkpoint directory every engine host holds, or the hf:// or "
            "s3:// source to fetch"
        )
    if args.skip_signature_check and args.release_manifest is None:
        refused.append(_NEEDS_FILE)
    if refused:
        _invalid(refused)
        return None
    if args.skip_signature_check:
        print(f"Note: {_unsigned(args)}")
    with progress.working(console, "Reading the hosts") as step:
        written = deploy_init.ssh_init(
            out,
            args.hosts,
            args.model,
            known_hosts=args.known_hosts,
            jump=args.jump,
            engine_key=args.engine_key,
            backend=args.backend or "",
            transport=args.transport,
            release=args.release,
            release_file=args.release_manifest,
            model_token_env=args.model_token_env,
            name=args.name,
            router_pair=args.router_pair,
            gpus_per_engine=args.gpus_per_engine,
            interface=args.interface,
            signed=not args.skip_signature_check,
            step=step,
        )
    results.add_artifact("fleet", written.out)
    results.add_artifact("secrets", written.secrets)
    if console is not None:
        notes = [note for note in written.notes if note not in written.covered]
        progress.print_written(console, str(written.out), written.facts, notes, written.warnings)
        return written
    for note in written.notes:
        print(note)
    print(f"Wrote {written.out}:")
    for value in written.values:
        print(f"  {value.name}: {json.dumps(value.value)}, from {value.source}")
    print(f"Wrote the secrets {', '.join(written.secret_names)} to {written.secrets}, at mode 0600")
    for warning in written.warnings:
        print(f"narwhal: deploy {args.action}: warning: {warning}", file=sys.stderr)
    return written


def _first_run(args: argparse.Namespace) -> int | None:
    """Write the fleet file of a `run` that names its hosts and has none, as `init` does.

    One command then deploys a fleet. Return None when the run can continue, else the exit code.
    """
    given = [option for option in FIRST_RUN if getattr(args, option, None)]
    if not given:
        return None
    names = ", ".join("--" + option.replace("_", "-") for option in given)
    if args.target != "ssh":
        _invalid([f"{names}: these write the fleet file of SSH hosts; use them with --target ssh"])
        return 2
    out = args.fleet or Path(deploy_init.FLEET_FILE)
    if out.exists():
        _invalid(
            [
                f"{names}: {out} exists, and run deploys it as written; leave these options "
                "out, or move the file aside to write a new one"
            ]
        )
        return 2
    written = _write_fleet(args, out, progress.terminal(results.json_mode()))
    if written is None:
        return 2
    args.fleet = out
    args.fleet_written = written.data()
    return None


def _hosts(args: argparse.Namespace, env: dict[str, str]) -> list[Host]:
    return load_hosts(args.hosts or Path(env["NARWHAL_HOSTS"]), env)


def _role_host(hosts: list[Host], role: str) -> Host:
    host = next((h for h in hosts if role in h.roles), None)
    if host is None:
        raise ValueError(f"Select a role from the inventory, not {role}")
    return host


def _ssh(env: dict[str, str], logs: Path) -> SSH:
    ssh = SSH(env, logs)
    print(f"Private command logs: {logs}", flush=True)
    return ssh


def _access_logs() -> Path:
    return Path("runs") / f"access-{uuid.uuid4().hex}"


def _discover(args: argparse.Namespace, env: dict[str, str]) -> int:
    fleet = Path(env["NARWHAL_FLEET"])
    results.add_artifact("deployment_env", fleet.with_name("deployment.env"))
    derived = discovery.discover(env, args.out)
    results.set_data({"out": str(args.out), "deployment_env": str(derived)})
    print(
        f"Generated private configuration in {fleet.parent}; the subcommands read {derived} from "
        "there"
    )
    return 0


def _cache_groups(args: argparse.Namespace, env: dict[str, str]) -> int:
    launch_config = Path(env["NARWHAL_LAUNCH_CONFIG"])
    evidence: dict[str, dict[str, Path]] = {}
    for option, pairs in (
        ("--cache-layout", args.cache_layout),
        ("--transfer-record", args.transfer_record),
    ):
        roles = [role for role, _ in pairs]
        if len(set(roles)) != len(roles):
            raise ValueError(f"Give one {option} for each role")
        evidence[option] = dict(pairs)
    results.add_artifact("cache_groups", args.out / cache_groups.EVIDENCE)
    document = cache_groups.derive(
        launch_config,
        evidence["--cache-layout"],
        evidence["--transfer-record"],
        stage_run.recorded_roles(args.run.resolve()),
        args.out,
    )
    groups = [
        {key: group[key] for key in ("id", "representative", "roles")}
        for group in document["groups"]
    ]
    results.set_data({"out": str(args.out), "groups": groups})
    for group in groups:
        members = ",".join(group["roles"])
        print(f"{group['id']}: representative={group['representative']}; roles={members}")
    return 0


def _access(hosts: list[Host], env: dict[str, str]) -> int:
    logs = _access_logs()
    ssh = _ssh(env, logs)
    for host in hosts:
        ssh.run(host, "access", "management access", "hostname")
        print(f"{host.id}: {', '.join(host.roles)}; host key matched, SSH login verified")
    results.set_data(
        {"logs": str(logs), "hosts": [{"id": h.id, "roles": list(h.roles)} for h in hosts]}
    )
    return 0


def _recorded(args: argparse.Namespace, env: dict[str, str]) -> tuple[Any, list[Host]]:
    """Return the deployment of the run directory `--run` names and its hosts, from its record."""
    deployment = stage_run.Deployment(args.run.resolve(), env)
    stage_env, _, _ = deployment.recorded_package()
    return deployment, load_hosts(Path(stage_env["NARWHAL_HOSTS"]), stage_env)


def _transfer_measure(args: argparse.Namespace, hosts: list[Host], env: dict[str, str]) -> int:
    deployment, hosts = _recorded(args, env)
    stage_env, remote_dir, roles = deployment.recorded_package()
    location = {"remote_dir": remote_dir}
    engines, peers, prompt_tokens = fabric.measure_handoffs(hosts, location, roles, stage_env)
    args.out.mkdir(mode=0o700, parents=True)
    results.add_artifact("transfer-measure", args.out / "transfer-measure.json")
    shell = remote.ImageShell(_ssh(stage_env, args.out / "logs"), deployment.live_container)
    summary = fabric.measure(engines, peers, prompt_tokens, remote_dir, cast(SSH, shell), args.out)
    results.set_data({"out": str(args.out), **summary})
    print(f"Measured the handoffs of {len(peers)} engines; records in {args.out}")
    return 0


def _fabric(args: argparse.Namespace, hosts: list[Host], env: dict[str, str]) -> int:
    deployment, hosts = _recorded(args, env)
    stage_env, remote_dir, roles = deployment.recorded_package()
    if args.retained is not None and not (args.retained / "fabric.json").is_file():
        raise ValueError(f"--retained {args.retained} holds no fabric.json; name an earlier --out")
    plan = fabric.load(hosts, {"remote_dir": remote_dir}, roles, stage_env, args.groups)
    args.out.mkdir(mode=0o700, parents=True)
    results.add_artifact("fabric", args.out / "fabric.json")
    shell = remote.ImageShell(
        _ssh(stage_env, args.out / "logs"),
        lambda host: deployment.live_container(host, rdma=True),
    )
    try:
        summary = fabric.qualify(plan, cast(SSH, shell), args.out, args.retained)
    except fabric.BelowBudget as exc:
        results.set_data({"out": str(args.out)})
        results.set_status("failed_gate")
        results.record_error("gate_failed", str(exc), stage=exc.stage, context=exc.context)
        if not results.json_mode():
            print(f"narwhal: deploy fabric: {exc}", file=sys.stderr)
        return 1
    results.set_data({"out": str(args.out), **summary})
    print(f"Qualified {len(summary['edges'])} directed samples; evidence in {args.out}")
    return 0


def _shell(args: argparse.Namespace, hosts: list[Host], env: dict[str, str]) -> int:
    if args.run:
        deployment, hosts = _recorded(args, env)
        host = _role_host(hosts, args.role)
        script = remote.shell_script(deployment.live_container(host), args.role)
        _ssh(env, args.run / "logs").shell(host, script)
    else:
        host = _role_host(hosts, args.role)
        _ssh(env, _access_logs()).shell(host, "exec bash -l")
    return 0


def _tunnel(args: argparse.Namespace, hosts: list[Host], env: dict[str, str]) -> int:
    host = _role_host(hosts, args.role)
    if len({local for local, _ in args.forward}) != len(args.forward):
        raise ValueError("Select a distinct local port for each forward")
    address = str(args.remote_address)
    if args.remote_address.version == 6:
        address = f"[{address}]"
    forwards = [f"127.0.0.1:{local}:{address}:{remote}" for local, remote in args.forward]
    ssh = _ssh(env, _access_logs())
    print(
        "Keep this terminal open; Ctrl-C closes its forwards. SSH errors appear here.", flush=True
    )
    try:
        ssh.tunnel(host, forwards)
    except SignalStop as stop:
        return 128 + stop.signum
    except KeyboardInterrupt:
        return 130
    return 0


def _check_trial(args: argparse.Namespace) -> None:
    """Refuse a trial on Kubernetes, and a run to the trial stage without a trial."""
    if args.trial is not None and args.target != "ssh":
        raise ValueError("--trial runs the capacity trial on SSH hosts only")
    if args.until == stage_run.TRIAL_STAGE and args.trial is None:
        raise ValueError("--until trial needs --trial with the trial's workload file")
    if args.concurrency is not None and args.target != "ssh":
        raise ValueError(
            "--concurrency applies on SSH hosts only; the other targets run one stage "
            "instance at a time"
        )


_NEEDS_FILE = (
    "--skip-signature-check needs --release-manifest FILE: only a manifest built locally has no "
    "release signature, and the GitHub release's manifest has one"
)


def _check_signature(args: argparse.Namespace) -> None:
    """Refuse `--skip-signature-check` off SSH hosts or without `--release-manifest`."""
    if not args.skip_signature_check:
        return
    if args.target != "ssh":
        raise ValueError(
            "--skip-signature-check applies on SSH hosts only: plan and run check no release "
            "manifest signature on the other targets"
        )
    if args.release_manifest is None:
        raise ValueError(_NEEDS_FILE)


def _deployment(args: argparse.Namespace, env: dict[str, str], *, dry: bool = False) -> Any:
    """Return the target's deployment of the run directory. On SSH hosts it carries `--trial`."""
    directory = args.run.resolve()
    if args.target == "ssh":
        trial = getattr(args, "trial_snapshot", None)
        release = getattr(args, "release_loaded", None)
        concurrency = getattr(args, "concurrency", None) or stage_run.CONCURRENCY
        return stage_run.Deployment(
            directory, env, dry=dry, trial=trial, release=release, concurrency=concurrency
        )
    return TARGETS[args.target].Deployment(directory, env, dry=dry)


def _inputs(args: argparse.Namespace, env: dict[str, str]) -> dict[str, Any] | None:
    """Return the run's inputs, or None after reporting every missing or malformed one."""
    try:
        if args.target == "ssh":
            # The trial's bytes are read once: the trial input is their digest, and the trial
            # stage runs from them.
            try:
                args.trial_snapshot = capacity.snapshot(args.trial) if args.trial else None
            except ValueError as error:
                raise stage_run.InputError([str(error)]) from None
            inputs: dict[str, Any] = stage_run.inputs(env, args.trial_snapshot)
        else:
            inputs = TARGETS[args.target].inputs(env)
        return inputs
    except stage_run.InputError as error:
        terms = fleet_spec.terms if args.target == "ssh" else fleet_resource.fleet_terms
        _invalid([terms(problem) for problem in error.problems])
        return None


def _invalid(problems: Sequence[str]) -> None:
    """Report each problem of the inputs as invalid input."""
    for problem in problems:
        results.record_error("invalid_input", problem, stage="inputs")
        print(f"narwhal: deploy: {problem}", file=sys.stderr)
    results.set_status("invalid_input")


def _reuse(check: Any) -> tuple[dict[str, Any], str]:
    """Return a stage's comparison with the earlier run, as a result row field and a plan line."""
    row = {
        "run_id": check.run_id,
        "reused": check.reusable,
        "mismatches": list(check.mismatches),
        "pending": list(check.pending),
    }
    if check.reusable:
        return row, f"reuses run {check.run_id}'s evidence"
    if check.mismatches:
        return row, f"reuse of run {check.run_id} blocked: {', '.join(check.mismatches)}"
    return row, f"reuses run {check.run_id}'s evidence if {', '.join(check.pending)} match"


def _decisions(decisions: Any, console: Any = None) -> list[dict[str, Any]]:
    """Return the result rows of what `plan` decided.

    Each prints as one line. On the `console` of a terminal they print as one table grouped by gate.
    """
    rows = []
    shown = []
    for decision in decisions:
        row = {"stage": decision.key, "runs": decision.ran, "reasons": list(decision.reasons)}
        if decision.unobserved:
            row["unobserved"] = list(decision.unobserved)
        rows.append(row)
        compared = ""
        if decision.reuse is not None:
            row["reuse"], compared = _reuse(decision.reuse)
            if decision.reuse.reusable:
                line = f"{decision.key}: {compared}; {'; '.join(decision.reasons)}"
            else:
                line = f"{decision.key}: runs; {'; '.join(decision.reasons)}; {compared}"
        elif decision.ran:
            line = f"{decision.key}: runs; {'; '.join(decision.reasons)}"
        elif decision.unobserved:
            facts = ", ".join(decision.unobserved)
            line = f"{decision.key}: skipped unless run finds a change; {facts} not observed"
        else:
            line = f"{decision.key}: skipped; its recorded result holds"
        shown.append({**row, "line": compared})
        if console is None:
            print(line)
    if console is not None:
        progress.print_plan(console, list(DEPLOY_GRAPH.stages.values()), shown)
    return rows


# The fleet field of each variable the first-token estimate names, on Kubernetes.
_ESTIMATE_FIELDS = {
    "NARWHAL_TTFT_S": "spec.slo.ttftS",
    "NARWHAL_CALIBRATION_INPUT_TOKENS": "spec.calibration.inputTokens",
}


def _estimate_field(name: str) -> str:
    """Return the fleet field of a variable the first-token estimate names."""
    return _ESTIMATE_FIELDS.get(name, name)


@dataclasses.dataclass
class _Estimated:
    """The first-token estimate's result data, notes, and exit code when it failed."""

    data: dict[str, Any] | None
    notes: list[str]
    code: int | None = None


def _config_path(argument: str) -> Path:
    """Return the file `--model` names: a directory's config.json, or the file itself."""
    path = Path(argument)
    return path if path.suffix == ".json" else path / "config.json"


def _workstation_config(argument: str) -> dict[str, Any]:
    """Return the model configuration `--model` names on this workstation."""
    config_path = _config_path(argument)
    try:
        config = json.loads(config_path.read_text())
    except FileNotFoundError:
        raise ValueError(f"--model {argument}: no config.json there") from None
    except (OSError, ValueError) as error:
        raise ValueError(f"--model {argument}: {config_path} is not JSON: {error}") from None
    if not isinstance(config, dict):
        raise ValueError(f"--model {argument}: {config_path} holds no model configuration")
    return config


def _fetched_config(env: Mapping[str, str]) -> tuple[dict[str, Any] | None, str]:
    """Return the config.json of the checkpoint tree the fleet's model source fetched here.

    It is the tree the `model` stage stages, which `init` or an earlier run fetched into the
    workstation cache. The path of the file comes with it. Return None when the fleet fetches
    nothing, or nothing was fetched yet.
    """
    try:
        found = model_fetch.source(env)
    except ValueError:
        return None, ""
    if found is None:
        return None, ""
    engines = feasibility.engines(env)
    expected = discovery.value(env, engines[0] if engines else 1, "MODEL_TREE_SHA256")
    cache = Path(env.get(model_fetch.CACHE_ENV) or model_fetch.DEFAULT_CACHE).resolve()
    pinned = expected if re.fullmatch(r"[0-9a-f]{64}", expected) else None
    tree = model_fetch.cached(found, cache, pinned)
    if tree is None:
        return None, ""
    try:
        config = json.loads((tree / "config.json").read_text())
    except (OSError, ValueError):
        return None, ""
    return (config, str(tree / "config.json")) if isinstance(config, dict) else (None, "")


def _host_config_path(env: Mapping[str, str], hosts: Sequence[Host]) -> tuple[Host | None, str]:
    """Return engine 1's host and the path of the model's config.json there.

    The host is None when the fleet names no model directory or engine host.
    """
    directory = discovery.value(env, 1, "MODEL_DIR")
    host = next((h for h in hosts if any(r.startswith("engine-") for r in h.roles)), None)
    if not directory or host is None:
        return None, ""
    return host, f"{directory.rstrip('/')}/config.json"


def _host_config(env: Mapping[str, str], hosts: Sequence[Host]) -> tuple[dict | None, str]:
    """Return the model configuration engine 1's host holds in its model directory, read over SSH.

    Return None and why not when it cannot be read.
    """
    host, path = _host_config_path(env, hosts)
    if host is None:
        return None, "no first-token budget estimate: the fleet names no engine host's model"
    try:
        text = SSH(env, _access_logs()).run(
            host, "access", "read the model's config.json", f"cat -- {shlex.quote(path)}"
        )
        config = json.loads(text)
    except (RemoteError, ValueError):
        return None, (
            f"no first-token budget estimate: {host.id} holds no {path} yet, which the model "
            "stage stages; give --model with a copy of config.json to estimate now"
        )
    if not isinstance(config, dict):
        return None, f"no first-token budget estimate: {path} on {host.id} holds no model"
    return config, ""


def _estimate(
    args: argparse.Namespace,
    env: Mapping[str, str],
    config: Mapping[str, Any] | None,
    missing: str,
    name: Any = lambda n: n,
    basis: str = "",
    action: str = "plan",
    source: str = "the model's config.json",
) -> _Estimated:
    """Estimate the first-token budget from the model's configuration and the variables `env`.

    `env` holds the checked variables. Report a budget that cannot fit as a failed gate and a close
    budget as a warning. Without a configuration, `missing` says why. `basis`, when given, names the
    topology that the estimate prices, and `source` the file the configuration comes from.
    """
    if config is None:
        return _Estimated(None, [missing])
    try:
        shape = feasibility.ModelShape.of(dict(config))
    except feasibility.MissingField as error:
        return _Estimated(None, [f"no first-token budget estimate: {source} has no {error.field}"])
    found = feasibility.estimate(shape, feasibility.settings(env), name)
    basis_notes = [basis] if basis else []
    if found.verdict == "exceeds":
        results.record_error("gate_failed", found.message, stage="plan", context=found.data())
        results.set_status("failed_gate")
        results.set_data({"run": str(args.run.resolve()), "estimate": found.data()})
        print(f"narwhal: deploy {action}: {found.message}", file=sys.stderr)
        for note in basis_notes:
            print(f"Note: {note}")
        return _Estimated(found.data(), basis_notes, 1)
    if found.verdict == "close":
        print(f"narwhal: deploy {action}: warning: {found.message}", file=sys.stderr)
        return _Estimated(found.data(), [f"warning: {found.message}", *basis_notes])
    return _Estimated(found.data(), [found.message, *basis_notes])


def _dtype_refusal(env: Mapping[str, str], config: Mapping[str, Any] | None) -> str:
    """Return the refusal `discover` would make of the model's dtype, or nothing.

    Each engine takes its own launch entry, else the fleet's, as in `discover`. Without the model's
    configuration, `discover` decides.
    """
    found = None if config is None else unloadable_dtype(config)
    if found is None:
        return ""
    for number in feasibility.engines(env) or [0]:
        try:
            launch_dtype(found, partial(discovery.value, env, number))
        except ValueError as error:
            return (
                f"discover would refuse the model's dtype {found}, which the engines do not "
                f"load: {error}"
            )
    return ""


# What an estimate without the derived topology assumes.
_UNDERIVED = (
    "it counts one GPU for each engine whose GPUs the fleet does not name, so it can lean high"
)


def _priced(env: Mapping[str, str], source: str) -> str:
    """Return the note that names the topology the estimate prices from `env`, and its source."""
    found = feasibility.settings(env)
    gpus = f"{found.gpus} {'GPU' if found.gpus == 1 else 'GPUs'}"
    return (
        f"the estimate prices the topology {source}: {gpus} on the engine with the fewest, "
        f"and KV over {found.transport}"
    )


@dataclasses.dataclass
class _Inspected:
    """What `plan` learned by inspecting the engine hosts as `discover` will.

    `derived` is the topology. It is None when `plan` made no inspection, with the reason in
    `unchecked`. It is also None when `discover` would refuse, with the reason in `hosts` by host ID
    where one host fails, else in `fleet`.
    """

    derived: topology.Derived | None = None
    unchecked: str = ""
    hosts: dict[str, str] = dataclasses.field(default_factory=dict)
    fleet: str = ""

    @property
    def why(self) -> str:
        """Why there is no topology."""
        return self.unchecked or self.fleet or "; ".join(self.hosts.values())


def _inspect(args: argparse.Namespace, env: Mapping[str, str], ssh: SSH) -> _Inspected:
    """Inspect each engine host in the release's host image, with its GPUs passed through.

    The inspection is the one `discover` will make. It reads the hosts and starts no GPU work.
    """
    manifest = getattr(args, "release_loaded", None)
    try:
        if manifest is None:
            raise stage_run.Uninspected(
                "plan read no release manifest, whose host image inspects the hosts"
            )
        return _Inspected(stage_run.planned_topology(env, ssh, manifest))
    except stage_run.Uninspected as error:
        return _Inspected(unchecked=str(error))
    except RemoteError as error:
        host = str(error.context["host"])
        detail = str(error).removeprefix(f"{host}: ")
        return _Inspected(
            hosts={
                host: "plan could not inspect this host in the release's host image, as "
                f"discover does: {detail}; when Docker cannot pass the host's GPUs to a "
                "container, install or configure the NVIDIA Container Toolkit"
            }
        )
    except ValueError as error:
        return _Inspected(fleet=f"discover would refuse this fleet: {error}")


def _derived_env(
    env: Mapping[str, str], inspected: _Inspected | None
) -> tuple[dict[str, str], str]:
    """Return the variables the estimate prices on SSH hosts, and which topology they come from.

    The topology that `discover` would derive from the engine hosts replaces the fleet's own.
    """
    if inspected is None or inspected.derived is None:
        why = inspected.why if inspected else "an engine host's Docker daemon gave no answer"
        return dict(env), (
            f"the estimate prices the fleet's own variables, not the topology discover derives: "
            f"{why}; {_UNDERIVED}"
        )
    priced = topology.overlay(env, inspected.derived.values)
    return priced, _priced(priced, "discover derives from the engine hosts")


def _tcp_engines(env: Mapping[str, str], hosts: Sequence[Host]) -> list[str]:
    """Return the engines whose KV goes over ucx_tcp, as the fleet or `discover` sets it.

    Where neither sets it, engines that share one host take ucx_tcp, and engines on several hosts
    take what their HCAs allow, which only the inspection tells.
    """
    engine_hosts = [host for host in hosts if any(r.startswith("engine-") for r in host.roles)]
    found = []
    for host in engine_hosts:
        for role in host.roles:
            if not role.startswith("engine-"):
                continue
            transport = discovery.value(env, int(role.split("-")[1]), "TRANSFER_TRANSPORT")
            if transport == topology.TCP or (not transport and len(engine_hosts) == 1):
                found.append(role)
    return found


@dataclasses.dataclass
class _Checked:
    """What `plan` checks before any stage: each host's problems and the first-token estimate.

    The estimate's `code` is the exit code when the budget cannot fit.
    """

    problems: dict[str, list[str]]
    estimated: _Estimated
    # What `discover` would refuse of the fleet as a whole.
    refused: list[str] = dataclasses.field(default_factory=list)
    # What the checks could not cover, such as the hosts' GPUs before the host image is there.
    unchecked: str = ""


def _host_checks(
    args: argparse.Namespace, env: dict[str, str], model: str | None, action: str
) -> _Checked:
    """Check each host's Docker daemon and ports, and estimate the first-token budget.

    `plan` does this and `run` repeats it before its first stage. `model` is the workstation copy of
    the model's configuration that `plan --model` names.
    """
    missing = "no first-token budget estimate: give --model with the model's config.json"
    estimated: _Estimated | None = None
    # On SSH hosts the estimate prices the GPUs and transport discover derives for a fleet that
    # leaves them out, which needs the hosts.
    derives = args.target == "ssh" and not feasibility.named(env)
    # Without --model, a fleet that fetches its checkpoint gives the tree that `init` or an
    # earlier run fetched to this workstation, once there is one.
    config: dict[str, Any] | None
    if model is not None:
        config, source = _workstation_config(model), str(_config_path(model))
    else:
        config, source = _fetched_config(env)
    if config is not None and not derives:
        # A copy on the workstation is judged before any host is reached.
        estimated = _estimate(
            args, env, config, missing, _estimate_field, action=action, source=source
        )
        if estimated.code is not None:
            return _Checked({}, estimated)
    problems: dict[str, list[str]] = {}
    # What `discover` would refuse of the fleet as a whole.
    refused: list[str] = []
    unchecked = ""
    # Each SSH host runs its supervised processes as Docker containers. Each port the fleet listens
    # on must be free or held by the run's own container. Each address a process binds must be one
    # the host holds. Each checkpoint directory and engine image that no stage provides must exist.
    # On a cluster, access checks the cluster when `run` starts. Without --model, engine 1's host
    # gives the model's configuration.
    priced, basis = dict(env), ""
    if args.target == "ssh":
        ssh = SSH(env, _access_logs())
        hosts = discovery.derive_hosts(env)
        ports = listen_ports.wanted(env, hosts)
        own = listen_ports.recorded_in(args.run.resolve())
        run_id, monitored = listen_ports.run_in(args.run.resolve())
        release = getattr(args, "release_loaded", None)
        pulled = stage_run.pulled_engine_images(env, hosts, release)
        for name, problem in stage_run.refused_images(env, hosts, release).items():
            problems[name] = [fleet_spec.terms(problem)]
        usable = True
        # The ports outgoing connections take on each host, which no UCX listener can count on.
        local: dict[str, frozenset[int]] = {}
        offsets: dict[str, tuple[float, float] | None] = {}
        for host in hosts:
            asks = listen_ports.asked(env, host, ports[host.id], pulled[host.id], run_id, monitored)
            checked = listen_ports.inspect_host(
                ssh, host, ports[host.id], own.get(host.id, {}), asks
            )
            local[host.id] = checked.local
            offsets[host.id] = checked.offset
            problems.setdefault(host.id, []).extend(
                fleet_spec.terms(problem) for problem in checked.problems
            )
            if not problems[host.id]:
                del problems[host.id]
            if not checked.docker and any(role.startswith("engine-") for role in host.roles):
                usable = False
        if config is None:
            config, missing = _host_config(env, hosts)
            first, path = _host_config_path(env, hosts)
            source = f"{path} on {first.id}" if first is not None else source
        # The inspection runs in a container on each engine host. A host whose Docker daemon `plan`
        # could not use already has its own problem above.
        inspected = _inspect(args, env, ssh) if usable else None
        if inspected is not None:
            for name, problem in inspected.hosts.items():
                problems.setdefault(name, []).append(problem)
            if inspected.fleet:
                refused.append(fleet_spec.terms(inspected.fleet))
        if stage_run.paired(env):
            for name, problem in listen_ports.clock_problems(hosts, offsets).items():
                problems.setdefault(name, []).append(problem)
        derived = inspected.derived if inspected is not None else None
        values = topology.overlay(env, derived.values) if derived is not None else env
        tcp = _tcp_engines(values, hosts)
        for host in hosts:
            found = listen_ports.ucx_problems(values, host, ports[host.id], local[host.id], tcp)
            if found:
                problems.setdefault(host.id, []).extend(map(fleet_spec.terms, found))
        if derives and config is not None:
            priced, basis = _derived_env(env, inspected)
        elif inspected is not None and inspected.unchecked:
            unchecked = (
                "plan did not check that Docker passes each engine host's GPUs to a "
                f"container, or the layout discover derives: {inspected.unchecked}"
            )
    if refusal := _dtype_refusal(env, config):
        refused.append(refusal)
    if estimated is None:
        estimated = _estimate(args, priced, config, missing, _estimate_field, basis, action, source)
    return _Checked(problems, estimated, refused, unchecked)


def _host_problems(
    problems: Mapping[str, Sequence[str]], action: str, refused: Sequence[str] = ()
) -> int:
    """Report each host's problems as a failed gate of `action`, and return its exit code.

    The problems include what `discover` would refuse of the fleet.
    """
    for name, found in problems.items():
        for problem in found:
            message = f"{name}: {problem}"
            results.record_error("gate_failed", message, stage=action)
            print(f"narwhal: deploy {action}: {message}", file=sys.stderr)
    for message in refused:
        results.record_error("gate_failed", message, stage=action)
        print(f"narwhal: deploy {action}: {message}", file=sys.stderr)
    results.set_status("failed_gate")
    return 1


def _plan(args: argparse.Namespace, env: dict[str, str]) -> int:
    _check_trial(args)
    inputs = _inputs(args, env)
    if inputs is None:
        return 2
    checked = _host_checks(args, env, args.model, "plan")
    problems, estimated = checked.problems, checked.estimated
    refused, unchecked = checked.refused, checked.unchecked
    if estimated.code is not None:
        return estimated.code
    directory = args.run.resolve()
    deployment = _deployment(args, env, dry=True)
    result = deployment.runner().plan(inputs, until=_until(args), reuse_from=_reuse_from(args))
    rows = _decisions(result.decisions, _console(args))
    notes = [*estimated.notes, *_topology_notes(args, env), *result.notes]
    if unchecked:
        notes.append(unchecked)
    for note in notes:
        print(f"Note: {note}")
    results.set_data(
        {
            "run": str(directory),
            "stages": rows,
            "hosts": problems,
            "notes": notes,
            "estimate": estimated.data,
        }
    )
    if problems or refused:
        return _host_problems(problems, "plan", refused)
    return 0


def _stage_failure(error: StageFailed) -> tuple[str, str, int]:
    """Return the command result of a failed stage. A rejected check is a failed gate.

    Host commands follow the command result contract: a host step that exits 1 was rejected by its
    gate. Any other failure stopped the stage before it could decide.
    """
    if error.record["status"] == run_record.TIMEOUT:
        return "error", "stage_timeout", 4
    cause = error.__cause__
    if isinstance(cause, (fabric.BelowBudget, CheckFailed)) or (
        isinstance(cause, remote.StepFailed) and cause.context["exit_status"] == 1
    ):
        return "failed_gate", "gate_failed", 1
    return "error", "operation_failed", 4


def _unsigned(args: argparse.Namespace) -> str:
    """Return the note `plan` and `run` print each time `--skip-signature-check` applies."""
    return (
        f"--skip-signature-check: the release manifest {args.release_manifest} deploys without "
        "a check of its signature, as a manifest built locally"
    )


def _topology_notes(args: argparse.Namespace, env: dict[str, str]) -> list[str]:
    """Return what the inventory leaves out that an operator should know before a run.

    That includes each process the run started on a host the fleet file no longer names.
    """
    if args.target == "ssh":
        exposed = [] if getattr(args, "fleet_written", None) else _exposure(env)
        directory = args.run.resolve()
        left = stage_run.stranded(directory, env)
        # The default run directory follows the fleet's name, so a renamed fleet starts afresh.
        if directory.parent == RUNS.resolve():
            left += stage_run.earlier_runs(directory, env)
        return [stage_run.survival(env), *exposed, *left]
    return []


def _exposure(env: Mapping[str, str]) -> list[str]:
    """Return a note when the router's address in the fleet file is public.

    A first run warns of it when it writes the file.
    """
    try:
        address = ipaddress.ip_address(urlsplit(env.get("NARWHAL_ROUTER_URL", "")).hostname or "")
    except ValueError:
        return []
    if not address.is_global:
        return []
    return [
        f"spec.ssh.router.url serves on {address}, a public address: unless a firewall closes "
        "it, anyone on the internet reaches the router, and the engines and sidecars that "
        "discover places on the same interface. Set it to an address of another interface to "
        "serve there"
    ]


def _reuse_from(args: argparse.Namespace) -> Path | None:
    """Return the earlier run directory `--reuse-from` names on SSH hosts."""
    return Path(args.reuse_from) if args.reuse_from else None


def _until(args: argparse.Namespace) -> str:
    """Return the last stage to plan or run.

    It is `--until`, else the trial with `--trial`, else the target's last stage.
    """
    if args.until:
        return str(args.until)
    if args.trial:
        return stage_run.TRIAL_STAGE
    if args.target == "kubernetes":
        return kubernetes_target.LAST_STAGE
    return str(TARGETS[args.target].LAST_STAGE)


def _trial_result(directory: Path) -> dict[str, Any] | None:
    """Return the trial result of the run's last trial attempt, when it wrote one."""
    entry = run_record.read(directory)["stages"].get(stage_run.TRIAL_STAGE)
    path = directory / entry["directory"] / "trial-result.json" if entry else None
    if path is None or not path.is_file():
        return None
    result: dict[str, Any] = json.loads(path.read_text())
    return result


def _publish(deployment: Any) -> None:
    """Give the routers the run's status.

    A missed upload is a warning, not a failure. A target without router hosts to copy the status to
    publishes nothing.
    """
    publish = getattr(deployment, "publish_status", None)
    for warning in publish() if publish else ():
        print(f"narwhal: deploy run: warning: {warning}", file=sys.stderr)


def _console(args: argparse.Namespace) -> Any:
    """Return the console that shows an SSH deployment's command in a terminal, or None.

    None means the plain lines belong: see `progress.terminal`.
    """
    return progress.terminal(results.json_mode()) if args.target == "ssh" else None


# The options of `run` that a run after the first one takes as the first did.
_RESUMED = (
    "release",
    "release_manifest",
    "skip_signature_check",
    "until",
    "trial",
    "concurrency",
    "reuse_from",
)


def _invocation(action: str, args: argparse.Namespace) -> str:
    """Return the command line that runs this command again.

    After a first run wrote the fleet file, it leaves out the options that wrote the file, which
    `run` refuses once the file exists.
    """
    if getattr(args, "fleet_written", None):
        kept = [
            f" --{name.replace('_', '-')}"
            + ("" if value is True else f" {shlex.quote(str(value))}")
            for name in _RESUMED
            if (value := getattr(args, name, None)) is not None and value is not False
        ]
        return f"narwhal deploy {action}{_scope(args)}" + "".join(kept)
    if sys.argv[1:2] == ["deploy"]:
        return shlex.join(["narwhal", *sys.argv[1:]])
    return f"narwhal deploy {action}"


def _scope(args: argparse.Namespace) -> str:
    """Return the options that point another command at this run, where not the defaults."""
    scope = ""
    if args.fleet is not None and Path(args.fleet) != Path(deploy_init.FLEET_FILE):
        scope += " --fleet " + shlex.quote(str(args.fleet))
    try:
        default = _default_run(args).resolve()
    except ValueError:
        default = None
    if args.run.resolve() != default:
        scope += " --run " + shlex.quote(str(args.run))
    return scope


_READY = re.compile(r"monitoring: (\w+) ready at (\S+)")


def _served(
    args: argparse.Namespace,
    env: Mapping[str, str],
    view: progress.View,
    directory: Path,
    ran: Sequence[str],
    held: int,
) -> None:
    """Print the summary of a run that reached its last stage.

    The summary holds where the fleet answers, its SLO targets, what ran, and the commands that come
    next.
    """
    name = env.get("NARWHAL_FLEET_NAME") or "The fleet"
    until = _until(args)
    last = until in (stage_run.LAST_STAGE, stage_run.TRIAL_STAGE)
    balancer = env.get("NARWHAL_LOAD_BALANCER_URL", "")
    facts = [
        ("Load balancer" if balancer else "Router", balancer or env.get("NARWHAL_ROUTER_URL", ""))
    ]
    facts += [(found[1][:1].upper() + found[1][1:], found[2]) for found in view.take(_READY)]
    targets = deployment_status.slo(run_record.read(directory), directory)
    if targets is not None:
        facts.append(
            ("SLO", f"ttft {targets['ttft_s']}s, tpot {targets['tpot_s']}s, {targets['origin']}")
        )
    took = progress.clock(view.now() - view.began)
    facts.append(("Ran", f"{progress.counted(len(ran), 'stage instance')} in {took}; {held} held"))
    facts.append(("Run", str(directory)))
    scope = _scope(args)
    commands = [
        f"narwhal deploy status{scope}  # what the run started, checked on the hosts",
        f"narwhal fleet status{scope}  # the engines and their roles, from the router",
    ]
    if last:
        # Only the fleet's hosts can reach its address. A tunnel brings it to this workstation.
        served = urlsplit(balancer or env.get("NARWHAL_ROUTER_URL", ""))
        role = " --role load-balancer" if balancer else ""
        if served.hostname and served.port:
            commands.append(
                f"narwhal deploy tunnel{scope}{role} --remote-address {served.hostname} "
                f"--forward 18000:{served.port}  # requests, at http://127.0.0.1:18000"
            )
        commands.append(
            f"narwhal deploy tunnel{scope} --forward 19090:9090 --forward 13000:3000"
            "  # Prometheus and Grafana"
        )
    title = f"{name} is serving" if last else f"{name} reached {until}"
    view.succeeded(title, [fact for fact in facts if fact[1]], commands)


def _heading(args: argparse.Namespace, env: Mapping[str, str]) -> progress.Heading:
    """Return what heads a run's live view, as the fleet file gives it.

    It holds the fleet, its release, its hosts and engines, the model and where the fleet will
    answer.
    """
    hosts = discovery.derive_hosts(dict(env))
    engines = sum(role.startswith("engine-") for host in hosts for role in host.roles)
    chips = [progress.counted(engines, "engine")]
    if len(hosts) > 1:
        chips.append(progress.counted(len(hosts), "host"))
    if transport := env.get("NARWHAL_TRANSFER_TRANSPORT"):
        chips.append(transport)
    model = env.get("NARWHAL_ENGINE_MODEL_NAME", "")
    context = env.get("NARWHAL_CONTEXT_LENGTH", "")
    release = getattr(getattr(args, "release_loaded", None), "version", "")
    return progress.Heading(
        fleet=env.get("NARWHAL_FLEET_NAME", ""),
        release=f"release {release}" if release else "",
        hosts=", ".join(host.id for host in hosts),
        chips=chips,
        lines=[
            " · ".join(part for part in (model, f"context {context}" if context else "") if part)
        ],
        address=env.get("NARWHAL_LOAD_BALANCER_URL") or env.get("NARWHAL_ROUTER_URL", ""),
    )


def _run(args: argparse.Namespace, env: dict[str, str]) -> int:
    _check_trial(args)
    inputs = _inputs(args, env)
    if inputs is None:
        return 2
    # What a first run wrote goes with every result of the run.
    wrote = getattr(args, "fleet_written", None)
    first = {"fleet_written": wrote} if wrote else {}
    directory = args.run.resolve()
    if args.target == "ssh":
        # The checks of `plan`. A run that skipped `plan` stops here instead of minutes in.
        shown = _console(args)
        with progress.working(shown, "Checking each host's Docker daemon and ports"):
            checked = _host_checks(args, env, None, "run")
        stops = bool(checked.estimated.code is not None or checked.problems or checked.refused)
        if shown is not None and not stops:
            names = [host.id for host in discovery.derive_hosts(env)]
            notes = [*checked.estimated.notes, *filter(None, [checked.unchecked])]
            progress.print_checked(shown, names, notes)
        if stops:
            results.set_data({"run": str(directory), "hosts": checked.problems, **first})
            if checked.estimated.code is not None:
                return checked.estimated.code
            return _host_problems(checked.problems, "run", checked.refused)
    directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    results.add_artifact("run_record", directory / "run.json")
    target = TARGETS[args.target]
    deployment = _deployment(args, env)
    view = None
    if (console := _console(args)) is not None:
        # In a terminal the run is one live table; the stages' lines become its findings.
        name = env.get("NARWHAL_FLEET_NAME", "")
        view = progress.View(
            console,
            title=f"narwhal deploy run{'  ' + name if name else ''}",
            concurrency=deployment.concurrency,
            hidden=(stage_run.GONE,),
            heading=_heading(args, env),
        )
        deployment.reporter = view
        deployment.announce = view.note
    runner = deployment.runner()
    for note in _topology_notes(args, env):
        print(f"Note: {note}")

    def stale(found: Mapping[str, Any] | None) -> dict[str, Any]:
        """Print a stale lock the run found, and return the result data that carries it."""
        if found is None:
            return {}
        print(f"narwhal: deploy run: {stale_notice(found)}", file=sys.stderr)
        return {"stale_lock": dict(found)}

    try:
        with view.shown() if view is not None else nullcontext():
            result = runner.run(inputs, until=_until(args), reuse_from=_reuse_from(args))
    except StageFailed as error:
        failure = error.record["failure"]
        recovery = target.recovery_url(failure["recovery"])
        status, code, exit_code = _stage_failure(error)
        failed: dict[str, Any] = {"run": str(directory), "failed_stage": error.key}
        if error.others:
            failed["also_failed"] = list(error.others)
        if error.key == stage_run.TRIAL_STAGE and (found := _trial_result(directory)):
            failed["trial"] = found
        results.set_data({**failed, **stale(error.stale_lock), **first})
        results.record_error(
            code,
            failure["message"],
            stage=error.key,
            context={**failure["context"], "recovery": recovery, "status": error.record["status"]},
        )
        results.set_status(status)
        evidence = directory / error.record["directory"]
        if view is not None:
            cause, _, log = failure["message"].partition("; inspect ")
            view.failed(
                progress.Failure(
                    error.key,
                    error.record["status"],
                    cause,
                    log or str(failure["context"].get("log", "")),
                    str(evidence),
                    recovery,
                    error.others,
                    _invocation("run", args),
                )
            )
        if view is None or not sys.stderr.isatty():
            # Standard error sent elsewhere keeps the failure, as it does outside a terminal.
            print(
                f"narwhal: deploy run: {error.key} {error.record['status']}: {failure['message']}",
                file=sys.stderr,
            )
            print(f"Recovery: {recovery}", file=sys.stderr)
            print(f"Evidence: {evidence}", file=sys.stderr)
            if error.others:
                print(f"Also failed: {', '.join(error.others)}", file=sys.stderr)
        _publish(deployment)
        return exit_code
    except RunCancelled as error:
        results.set_data(
            {
                "run": str(directory),
                "cancelled_stage": error.key,
                **stale(error.stale_lock),
                **first,
            }
        )
        results.record_error("stage_cancelled", str(error), stage=error.key)
        results.set_status("interrupted")
        if view is not None:
            view.interrupted(f"Interrupted: {error}", _invocation("run", args))
        if view is None or not sys.stderr.isatty():
            print(f"narwhal: deploy run: {error}", file=sys.stderr)
        # The routers show the cancelled stage. A second interrupt skips the upload.
        try:
            _publish(deployment)
        except KeyboardInterrupt:
            print(
                "narwhal: deploy run: warning: interrupted again; the deployment status was "
                "not uploaded",
                file=sys.stderr,
            )
        return 130
    _publish(deployment)
    ran = [decision.key for decision in result.decisions if decision.ran]
    data: dict[str, Any] = {"run": str(directory), "run_id": result.run_id, "ran": ran}
    for decision in result.decisions:
        if decision.reuse is not None:
            row, line = _reuse(decision.reuse)
            data.setdefault("reuse", {})[decision.key] = row
            if view is None:
                print(f"{decision.key}: {line}")
            else:
                view.note(f"{decision.key}: {line}")
    if _until(args) == stage_run.TRIAL_STAGE and (found := _trial_result(directory)):
        data["trial"] = found
    results.set_data({**data, **stale(result.stale_lock), **first})
    if view is None:
        print(f"Run {result.run_id} reached {_until(args)}; {len(ran)} stage instances ran.")
    else:
        _served(args, env, view, directory, ran, len(result.decisions) - len(ran))
    return 0


def _stage_rows(
    record: Mapping[str, Any], directory: Path, target: Any, quiet: bool = False
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Print each stage of the run record, unless `quiet`.

    Return every row and those of stopped stages.
    """
    rows = []
    stopped = []
    for name, entry in record["stages"].items():
        row = {
            "stage": name,
            "status": entry["status"],
            "attempt": entry["attempt"],
            "evidence": str(directory / entry["directory"]),
        }
        line = f"{name}: {entry['status']}, attempt {entry['attempt']}, {row['evidence']}"
        if reused := entry.get("reused"):
            row["reused_from"] = reused["run_id"]
            line = (
                f"{name}: {entry['status']}, reused from run {reused['run_id']} "
                f"({reused['run']}), attempt {entry['attempt']}, {row['evidence']}"
            )
        if entry["failure"]:
            row["failure"] = entry["failure"]["message"]
            row["recovery"] = target.recovery_url(entry["failure"]["recovery"])
            line += f"\n  {row['failure']}\n  Recovery: {row['recovery']}"
        if entry["status"] in (run_record.FAILED, run_record.TIMEOUT):
            stopped.append(row)
        if not quiet:
            print(line)
        rows.append(row)
    return rows, stopped


def _slo_row(record: Mapping[str, Any], directory: Path) -> dict[str, Any] | None:
    """Print the SLO targets the routers' fleet holds, and return them for the result data.

    The output says whether `spec.slo` set them or `fleet-limits` derived them.
    """
    targets = deployment_status.slo(record, directory)
    if targets is not None:
        print(f"slo: ttft {targets['ttft_s']}s, tpot {targets['tpot_s']}s, {targets['origin']}")
    return targets


def _live_rows(checks: Any, quiet: bool = False) -> list[dict[str, Any]]:
    for check in checks:
        if not quiet:
            print(f"{check.key}: {check.state}{': ' + check.detail if check.detail else ''}")
    return [vars(check) for check in checks]


def _stopped_stages(stopped: list[dict[str, Any]]) -> None:
    """Record each stage the run stopped at, which left the fleet incomplete."""
    for row in stopped:
        results.record_error(
            "failed_gate",
            ": ".join(filter(None, (f"{row['stage']} {row['status']}", row.get("failure")))),
            stage=row["stage"],
            context={"recovery": row["recovery"]} if "recovery" in row else None,
        )
    results.set_status("failed_gate")


def _degraded(checks: Any, *, unobserved: bool = False) -> bool:
    """Return whether a recorded process or route does not hold.

    With `unobserved`, a route that the workstation could not observe does not count.
    """
    fine = ("holds", "restarted and checked", *(("not observed",) if unobserved else ()))
    return any(check.state not in fine for check in checks)


def _status(args: argparse.Namespace, env: dict[str, str]) -> int:
    directory = args.run.resolve()
    locked = False
    target = TARGETS[args.target]
    console = _console(args)
    # In a terminal, what the live checks say follows the tables.
    said: list[str] = []
    deployment = target.Deployment(directory, env)
    checking = None
    if console is not None:
        deployment.announce = said.append
        checking = progress.Checking(console)
        if (directory / run_record.RECORD).exists():
            # The record is on the workstation, so its stages show at once. The checks of what runs
            # on the hosts follow as each one answers.
            first, _ = _stage_rows(run_record.read(directory), directory, target, quiet=True)
            progress.print_status(console, list(DEPLOY_GRAPH.stages.values()), first)

    def inspect(found: Any, refresh: bool) -> Any:
        if checking is None:
            return found.runner().inspect(refresh=refresh)
        with checking.shown():
            return found.runner().inspect(refresh=refresh, watcher=checking)

    try:
        record, checks = inspect(deployment, True)
    except RunLocked as error:
        # Another runner holds the run: read it, and check each process without its
        # functional check, recording nothing.
        locked = True
        print(f"{error}; reporting without recording restarts", file=sys.stderr)
        deployment = target.Deployment(directory, env, dry=True)
        if console is not None:
            deployment.announce = said.append
        record, checks = inspect(deployment, False)
    rows, stopped = _stage_rows(record, directory, target, quiet=console is not None)
    live = _live_rows(checks, quiet=console is not None)
    if checking is not None:
        checking.finish(live, ("holds", "restarted and checked"))
    slo = _slo_row(record, directory)
    left = _strays(deployment) if args.target == "ssh" else (None, [])
    if console is not None:
        for line in said:
            console.print(line, style="dim", soft_wrap=True, markup=False)
    for line in left[1]:
        if console is None:
            print(line)
        else:
            console.print(line, soft_wrap=True, markup=False)
    results.set_data(
        {
            "run": str(directory),
            "run_id": record["run_id"],
            "locked": locked,
            "stages": rows,
            "slo": slo,
            "live": live,
            **({"unrecorded": left[0]} if args.target == "ssh" else {}),
        }
    )
    # A run that stopped at a failed stage leaves the fleet incomplete, whatever else holds.
    if stopped:
        _stopped_stages(stopped)
        return 1
    if _degraded(checks):
        results.set_status("degraded")
        return 3
    return 0


def _strays(deployment: Any) -> tuple[list[dict[str, Any]] | None, list[str]]:
    """Return the run's containers that its record does not name, and a line for each.

    The result is None, with a warning line, when a host does not answer.
    """
    try:
        found = deployment.strays()
    except (RemoteError, RemoteTimeout, supervision.SupervisionError, OSError) as error:
        return None, [f"warning: the search for containers the run never recorded failed: {error}"]
    lines = [
        f"{item['container']} on {item['host']}, the {item['name']}: "
        f"{'running' if item['running'] else 'exited'}, from a start the run never recorded; "
        "the next narwhal deploy run or down removes it"
        for item in found
    ]
    return found, lines


def _down(args: argparse.Namespace, env: dict[str, str]) -> int:
    directory = args.run.resolve()
    # Only SSH hosts take --concurrency.
    options = (
        {"concurrency": args.concurrency or stage_run.CONCURRENCY} if args.target == "ssh" else {}
    )
    deployment = TARGETS[args.target].Deployment(directory, env, **options)
    if (console := _console(args)) is not None:
        # In a terminal: a status line while it stops them, then a line for each host.
        deployment.reporter = stopping = progress.Stopping(console)
        with stopping.shown():
            stopped = deployment.down()
        for line in progress.stopped_lines(stopped) or ["Nothing of this run was running"]:
            console.print(line, soft_wrap=True, markup=False)
        results.set_data({"run": str(directory), "processes": stopped})
        return 0
    stopped = deployment.down()
    for process in stopped:
        state = "stopped" if process["stopped"] else "not running"
        if process.get("host_left"):
            state = (
                f"not found on the fleet's hosts; the fleet file no longer names {process['host']}"
            )
        if removed := process.get("removed_unrecorded"):
            state += (
                f"; removed {len(removed)} running container{'s' * (len(removed) > 1)} "
                "of a start the run never recorded"
            )
        if removed := process.get("removed_exited"):
            state += f"; removed {len(removed)} exited container{'s' * (len(removed) > 1)}"
        print(f"{process['name']} on {process['host']}: {state}")
    results.set_data({"run": str(directory), "processes": stopped})
    return 0


# `init`, `plan`, `run`, `status` and `down` on this workstation: the dev runtime runs the
# stage graph of a dev template in this process, in a run directory that is its instance.


def _local(args: argparse.Namespace) -> int:
    """One stage command, or init, with --target local."""
    directory = (args.run or LOCAL_RUN).expanduser().absolute()
    try:
        if args.action == "init":
            return _local_init(args, directory)
        if args.action in ("plan", "run"):
            path = (args.fleet or directory / LOCAL_FLEET).expanduser().absolute()
            results.add_artifact("fleet", path)
            fleet = local_target.load(path)
            return (_local_plan if args.action == "plan" else _local_run)(args, fleet, directory)
        if args.action == "status":
            return _local_status(directory)
        return _local_down(args, directory)
    except stage_run.InputError as error:
        _invalid(error.problems)
        return 2
    except metadata.PackageNotFoundError as error:
        results.record_error("runtime_package_missing", str(error), stage="runtime-package")
        results.set_status("invalid_input")
        print(f"narwhal: deploy {args.action}: runtime package missing: {error}", file=sys.stderr)
        return 2


def _local_init(args: argparse.Namespace, directory: Path) -> int:
    refused = [
        f"--{option.replace('_', '-')} does not apply to --target local"
        for option in (
            "out",
            "hosts",
            "known_hosts",
            "jump",
            "gpus_per_engine",
            "engine_key",
            "backend",
            "transport",
            "release",
            "release_manifest",
            "skip_signature_check",
            "model_token_env",
            "router_pair",
            "interface",
        )
        if getattr(args, option)
    ]
    if refused:
        _invalid(refused)
        return 2
    fields: dict[str, Any] = {}
    for option, field in (
        ("engine_count", "engineCount"),
        ("port_base", "portBase"),
        ("accelerator", "accelerator"),
        ("model", "model"),
    ):
        if getattr(args, option) is not None:
            fields[field] = getattr(args, option)
    if "model" in fields:
        fields["model"] = str(Path(fields["model"]).expanduser().absolute())
    template = args.template
    if template is not None and "/" in template:
        # A template file named on the command line is the caller's, not the run directory's.
        template = str(Path(template).expanduser().absolute())
    results.add_artifact("fleet", directory / LOCAL_FLEET)
    written = local_target.init(directory, template_name=template, local=fields)
    results.set_data(written)
    verb = "Wrote" if written["status"] == "written" else "Kept"
    print(f"{verb} {written['fleet']}: template {written['template']}")
    for name in written["downloaded"]:
        print(f"  downloaded {name}")
    run = "" if directory == LOCAL_RUN.absolute() else f" --run {directory}"
    print(f"Then: narwhal deploy plan --target local{run}")
    return 0


def _local_plan(args: argparse.Namespace, fleet: Any, directory: Path) -> int:
    planned = local_target.plan(fleet, directory)
    notes: list[str] = []
    if planned.result is not None:
        rows = _decisions(planned.result.decisions)
        notes.extend(planned.result.notes)
    else:
        reason = (
            "no fleet is up, so run starts a new one"
            if planned.instance == "reused"
            else f"run writes the instance from {fleet.path} first"
        )
        rows = []
        for stage in planned.stages:
            rows.append({"stage": stage, "runs": True, "reasons": [reason]})
            print(f"{stage}: runs; {reason}")
    if planned.instance != "reused":
        notes.append(
            "run downloads the files the template pins that the run directory and the Hugging "
            "Face cache lack, then checks the host against the template"
        )
    for note in notes:
        print(f"Note: {note}")
    results.set_data(
        {
            "run": str(directory),
            "fleet": str(fleet.path),
            "instance": planned.instance,
            "stages": rows,
            "hosts": {},
            "notes": notes,
        }
    )
    if planned.problems:
        for problem in planned.problems:
            results.record_error("gate_failed", problem, stage="plan")
            print(f"narwhal: deploy plan: {problem}", file=sys.stderr)
        results.set_status("failed_gate")
        return 1
    return 0


def _local_run(args: argparse.Namespace, fleet: Any, directory: Path) -> int:
    try:
        result = local_target.run(fleet, directory, alongside=args.alongside)
    except KeyboardInterrupt:
        # The run record holds the cancelled stage, where the next run resumes.
        results.set_data({"run": str(directory)})
        results.record_error("interrupted", "interrupted", stage="run")
        results.set_status("interrupted")
        print(
            "narwhal: deploy run: interrupted; run narwhal deploy run --target local to resume, "
            "or narwhal deploy down --target local to stop the fleet",
            file=sys.stderr,
        )
        return 130
    except Exception as error:
        # The dev runtime names the graph stage a run failed at.
        stage = getattr(error, "run_stage", None)
        if not isinstance(stage, str):
            raise
        # The verify stage's routed checks are the run's gate; any other stage failed to act.
        gate = stage == "verify" and not isinstance(error, stages.StageTimeout)
        status, code = ("failed_gate", "gate_failed") if gate else ("error", "operation_failed")
        context = None
        if isinstance(error, stages.StageTimeout):
            # The helper that ran out of time, and the evidence its cleanup kept.
            code, context = "stage_timeout", {"helper": error.stage, **error.context}
        results.set_data({"run": str(directory), "failed_stage": stage})
        results.record_error(code, str(error) or type(error).__name__, stage=stage, context=context)
        results.set_status(status)
        print(f"narwhal: deploy run: {stage} failed: {error}", file=sys.stderr)
        print(
            "Recovery: repair the cause and run again; run resumes at that stage",
            file=sys.stderr,
        )
        return 1 if gate else 4
    results.add_artifact(
        "run_record", Path(result["run"]) / local_target.launch.RECORD / run_record.RECORD
    )
    results.set_data({**result, "fleet": str(fleet.path)})
    for name in result["downloaded"]:
        print(f"downloaded {name}")
    print(f"The fleet is ready at {result['router']}; run {result['run']}.")
    return 0


def _local_status(directory: Path) -> int:
    found = local_target.status(directory)
    record = found.pop("record")
    checks = found.pop("checks")
    print(f"{directory}: {found['status']}")
    for problem in found.get("problems", []):
        print(f"  {problem}")
    rows: list[dict[str, Any]] = []
    stopped: list[dict[str, Any]] = []
    if record is not None:
        rows, stopped = _stage_rows(
            record, Path(found["run"]) / local_target.launch.RECORD, stage_run
        )
    live = _live_rows(checks)
    results.set_data(
        {
            **found,
            "state": found["status"],
            # The run directory, and the directory of the fleet generation it runs.
            "run": str(directory),
            "generation": found.get("run"),
            "run_id": record["run_id"] if record else None,
            "stages": rows,
            "live": live,
        }
    )
    if stopped and found["status"] != "stopped":
        _stopped_stages(stopped)
        return 1
    if found["status"] == "degraded":
        results.set_status("degraded")
        return 3
    return 0


def _local_down(args: argparse.Namespace, directory: Path) -> int:
    try:
        found = local_target.down(directory, delete=args.delete)
    except ValueError as error:
        results.record_error("operation_failed", str(error), stage="down")
        results.set_status("error")
        results.set_data({"run": str(directory)})
        print(f"narwhal: deploy down: {error}", file=sys.stderr)
        return 4
    for name in found["stopped"]:
        print(f"{name}: stopped")
    print(f"{directory}: {found['status']}")
    results.set_data({**found, "run": str(directory)})
    return 0


# `plan`, `run`, `status` and `down` on a Kubernetes cluster: the fleet controller runs the
# stage graph, and the workstation applies the NarwhalFleet, follows it and copies evidence.


def _cluster_fleet(args: argparse.Namespace, env: dict[str, str]) -> Any:
    """Return the fleet the workstation's inputs describe, or None after reporting each problem."""
    try:
        built = kubernetes_cli.prepare(
            args.fleet_document,
            env,
            until=args.until,
            reuse_from=getattr(args, "reuse_from", None),
        )
    except stage_run.InputError as error:
        _invalid([fleet_resource.fleet_terms(problem) for problem in error.problems])
        return None
    if built.dropped:
        print(f"Note: the controller ignores {', '.join(built.dropped)}, which SSH hosts read")
    return built


def _refused(action: str, error: kubernetes_target.ClusterError) -> int | None:
    """Report an apply the API server refused as invalid. Leave any other error to `run`."""
    if error.code != 422:
        return None
    results.record_error("invalid_input", error.message, stage="apply")
    results.set_status("invalid_input")
    print(
        f"narwhal: deploy {action}: the API server refused the fleet: {error.message}",
        file=sys.stderr,
    )
    return 2


def _conflict(action: str, error: kubernetes_cli.FleetConflict, status: str, code: str) -> None:
    fields = [{"manager": manager, "field": path} for manager, path in error.fields]
    results.record_error(code, str(error), stage="apply", context={"fields": fields})
    results.set_status(status)
    print(f"narwhal: deploy {action}: {error}", file=sys.stderr)


def _fleet_line(fleet: Mapping[str, Any]) -> None:
    """Print the fleet's identity and its kstatus conditions."""
    found = kubernetes_cli.summary(fleet)
    states = ", ".join(f"{c['type']} {c['status']}" for c in found["conditions"])
    print(
        f"{fleet_resource.KIND} {found['name']} in {found['namespace']}: "
        f"{states or 'no status yet'}; stage {found['stage'] or 'none'}, engines "
        f"{found['engines'] or '0/0'}, {'serving' if found['serving'] else 'not serving'}"
    )
    stall = kubernetes_cli.conditions(fleet).get(fleet_resource.STALLED) or {}
    if stall.get("status") == "True":
        print(f"  Stalled: {stall.get('reason')}: {stall.get('message')}")


def _evidence(session: kubernetes_cli.Session, action: str) -> dict[str, Any]:
    """Copy the controller's evidence into the run directory. A failed copy is a warning."""
    try:
        return session.export().data()
    except (kubernetes_cli.ExportError, kubernetes_target.ClusterError, OSError) as error:
        print(f"narwhal: deploy {action}: warning: evidence not copied: {error}", file=sys.stderr)
        return {"error": str(error)}


def _recorded_env(directory: Path, env: Mapping[str, str]) -> tuple[dict[str, str], str]:
    """Return the variables the estimate prices on Kubernetes, and which topology they come from.

    They are the fleet's own, plus the topology that the run's last `discover` derived for each
    value the fleet leaves unset. The controller derives the topology from nodes that the
    workstation does not read, so before a `discover` passes the estimate has only the fleet's
    variables.
    """
    if feasibility.named(env):
        return dict(env), ""
    recorded = kubernetes_target.recorded_topology(directory) if directory.is_dir() else {}
    if not recorded:
        return dict(env), (
            "the estimate prices the fleet's own variables: the controller derives the "
            "engines' GPUs and transport from the nodes, which the workstation does not read, "
            f"and the run directory holds no passed discover yet; {_UNDERIVED}"
        )
    priced = {**recorded, **env}
    return priced, _priced(priced, "the run's last discover derived")


def _cluster_plan(args: argparse.Namespace, env: dict[str, str]) -> int:
    built = _cluster_fleet(args, env)
    if built is None:
        return 2
    directory = args.run.resolve()
    if directory.exists():
        # The run directory's owner and mode checks hold before plan reads or logs into it.
        check_directory(directory)
    # Before the cluster: the variables the controller would read from the fleet, with the
    # topology the run's last discover derived where the fleet leaves it out.
    fleet_env = kubernetes_cli.fleet_env(built.fleet, env, kubernetes_cli.permissive([built.fleet]))
    config = _workstation_config(args.model) if args.model is not None else None
    missing = "no first-token budget estimate: give --model with the model's config.json"
    priced, basis = _recorded_env(directory, fleet_env)
    source = str(_config_path(args.model)) if args.model is not None else ""
    estimated = _estimate(args, priced, config, missing, _estimate_field, basis, source=source)
    if estimated.code is not None:
        return estimated.code
    # Into a run directory, plan logs to a directory of its own there, as every command does.
    logs = None if directory.is_dir() else _access_logs() / kubernetes_cli.KUBECTL_LOGS
    session = kubernetes_cli.Session(directory, env, logs=logs)
    if directory.is_dir():
        session.check_target()
    live = session.live()
    if directory.is_dir():
        session.check_bound(live)
    managers = kubernetes_cli.spec_managers(live)
    notes: list[str] = []
    conflict: kubernetes_cli.FleetConflict | None = None
    fleet = built.fleet
    if managers:
        notes.append(
            f"{_own(managers)} the fleet's spec, so run follows the fleet without "
            "applying the workstation's inputs"
        )
        fleet = live
    else:
        try:
            session.apply(built.fleet, dry_run=True)
        except kubernetes_cli.FleetConflict as error:
            conflict = error
        except kubernetes_target.ClusterError as error:
            if (refused := _refused("plan", error)) is not None:
                return refused
            raise
    decisions, more = session.plan(fleet, live, until=_until(args))
    rows = _decisions(decisions)
    notes = [*estimated.notes, *notes, *more]
    for note in notes:
        print(f"Note: {note}")
    results.set_data(
        {
            "run": str(directory),
            "stages": rows,
            "hosts": {},
            "notes": notes,
            "fleet": kubernetes_cli.summary(live) if live else None,
            "managers": managers,
            "estimate": estimated.data,
        }
    )
    if conflict is not None:
        _conflict("plan", conflict, "error", "apply_conflict")
        return 4
    return 0


def _cluster_run(args: argparse.Namespace, env: dict[str, str]) -> int:
    built = _cluster_fleet(args, env)
    if built is None:
        return 2
    directory = args.run.resolve()
    directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.mkdir(mode=0o700, exist_ok=True)
    check_directory(directory)
    results.add_artifact("run_record", directory / run_record.RECORD)
    session = kubernetes_cli.Session(directory, env)
    session.check_target()
    timeout = args.timeout or kubernetes_cli.FOLLOW_SECONDS
    with kubernetes_cli.locked(directory):
        live = session.live()
        session.check_bound(live)
        managers = kubernetes_cli.spec_managers(live)
        stale = None
        if managers:
            print(
                f"Note: {_own(managers)} the fleet's spec; following the fleet without "
                "applying the workstation's inputs"
            )
        else:
            before = live
            try:
                live = session.apply(built.fleet)
            except kubernetes_cli.FleetConflict as error:
                _conflict("run", error, "error", "apply_conflict")
                return 4
            except kubernetes_target.ClusterError as error:
                if (refused := _refused("run", error)) is not None:
                    return refused
                raise
            unchanged = before is not None and (
                before["metadata"].get("generation") == live["metadata"].get("generation")
            )
            if unchanged:
                stale = session.retry(live)
        assert live is not None
        session.bind(live)
        uid = live["metadata"]["uid"]
        data: dict[str, Any] = {"run": str(directory), "applied": not managers}
        data["managers"] = managers
        try:
            followed = session.follow(uid=uid, stopped=False, timeout_s=timeout, stale_stall=stale)
        except KeyboardInterrupt:
            results.set_data({**data, "fleet": kubernetes_cli.summary(live)})
            results.record_error("interrupted", "stopped following the fleet", stage="follow")
            results.set_status("interrupted")
            print(
                "narwhal: deploy run: stopped following; the controller keeps running the fleet",
                file=sys.stderr,
            )
            return 130
        data["evidence"] = _evidence(session, "run")
    fleet = followed.fleet or live
    data["fleet"] = kubernetes_cli.summary(fleet)
    if (directory / run_record.RECORD).is_file():
        data["run_id"] = run_record.read(directory)["run_id"]
    return _followed(followed, data, directory, timeout)


def _reused(directory: Path) -> dict[str, str]:
    """Return the earlier run whose evidence each stage of the mirrored record copied, by stage."""
    if not (directory / run_record.RECORD).is_file():
        return {}
    stages = run_record.read(directory)["stages"]
    return {name: entry["reused"]["run_id"] for name, entry in stages.items() if entry["reused"]}


def _followed(
    followed: kubernetes_cli.Followed, data: dict[str, Any], directory: Path, timeout: float
) -> int:
    """Return the result of `run` once following the fleet ended."""
    fleet = data["fleet"]
    if followed.outcome == "ready":
        reused = _reused(directory)
        if reused:
            data["reused"] = reused
        for stage, run_id in reused.items():
            print(f"{stage}: reuses run {run_id}'s evidence")
        results.set_data(data)
        print(
            f"The fleet is ready: every stage up to {fleet['stage']} passed, engines "
            f"{fleet['engines']}."
        )
        return 0
    if followed.outcome == "stalled":
        stall = followed.stall or {}
        failed = kubernetes_cli.failure_of(directory)
        status, code, exit_code = kubernetes_cli.stall_result(stall, failed)
        if stall.get("reason") == kubernetes_cli.STAGE_FAILED and failed is not None:
            name, entry = failed
            failure = entry["failure"]
            recovery = kubernetes_target.recovery_url(failure["recovery"])
            data["failed_stage"] = name
            results.record_error(
                code,
                failure["message"],
                stage=name,
                context={**failure["context"], "recovery": recovery, "status": entry["status"]},
            )
            print(
                f"narwhal: deploy run: {name} {entry['status']}: {failure['message']}",
                file=sys.stderr,
            )
            print(f"Recovery: {recovery}", file=sys.stderr)
            print(f"Evidence: {directory / entry['directory']}", file=sys.stderr)
        else:
            message = f"the fleet is stalled: {stall.get('reason')}: {stall.get('message')}"
            data["failed_stage"] = fleet["stage"]
            results.record_error(code, message, stage=fleet["stage"] or "fleet")
            print(f"narwhal: deploy run: {message}", file=sys.stderr)
        results.set_data(data)
        results.set_status(status)
        return exit_code
    if followed.outcome == "gone":
        message = "the fleet was deleted, or made again, while the run followed it"
    else:
        message = (
            f"the fleet was neither ready nor stalled after {timeout:g} s; the controller keeps "
            "running it, and narwhal deploy status reports it"
        )
    results.set_data(data)
    code = "follow_timeout" if followed.outcome == "timeout" else "operation_failed"
    results.record_error(code, message, stage=fleet["stage"] or "fleet")
    results.set_status("error")
    print(f"narwhal: deploy run: {message}", file=sys.stderr)
    return 4


def _bound_session(args: argparse.Namespace, env: dict[str, str]) -> kubernetes_cli.Session:
    """Return the session of a run directory that follows a fleet, after owner and mode checks."""
    directory = args.run.resolve()
    if not directory.exists():
        raise ValueError(
            f"{directory} does not exist, so it follows no {fleet_resource.KIND}; name the run "
            "directory narwhal deploy run --target kubernetes made"
        )
    session = kubernetes_cli.Session(directory, env)
    check_directory(directory)
    if session.binding() is None:
        raise ValueError(
            f"{directory} follows no {fleet_resource.KIND}; run narwhal deploy run --target "
            "kubernetes first"
        )
    return session


def _condition_rows(
    fleet: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Print each stage the fleet's stage conditions report.

    Return every row and those of stopped stages.
    """
    found = kubernetes_cli.conditions(fleet)
    counts = (fleet.get("status") or {}).get("stages") or {}
    rows = []
    stopped = []
    for stage in fleet_resource.STAGES:
        condition = found.get(fleet_resource.stage_condition(stage))
        if condition is None:
            continue
        count = counts.get(stage) or {}
        row = {
            "stage": stage,
            "status": str(condition.get("reason") or "").lower(),
            "passed": count.get("passed", 0),
            "total": count.get("total", 0),
            "message": condition.get("message") or "",
        }
        line = f"{stage}: {row['status']} ({row['passed']}/{row['total']} passed)"
        if condition.get("reason") == "Reused":
            line += f"\n  {row['message']}"
        if row["status"] in (run_record.FAILED, run_record.TIMEOUT):
            row["failure"] = row["message"]
            page = KUBERNETES_GRAPH.stages[stage].page
            row["recovery"] = kubernetes_target.recovery_url(page)
            line += f"\n  {row['failure']}\n  Recovery: {row['recovery']}"
            stopped.append(row)
        print(line)
        rows.append(row)
    return rows, stopped


def _fleet_status(directory: Path, env: dict[str, str]) -> int:
    """Show the fleet's own status for `status` with no run directory.

    This is for a fleet that Helm, kubectl or a GitOps tool applied. It only reads the fleet. It
    writes nothing to the cluster or the run directory, copies no evidence and checks no pod.
    """
    namespace = env.get(kubernetes_target.NAMESPACE)
    logs = _access_logs() / kubernetes_cli.KUBECTL_LOGS
    live = kubernetes_cli.Session(directory, env, logs=logs).live()
    if live is None:
        raise ValueError(
            f"{directory} does not exist and {namespace} holds no {fleet_resource.KIND}; "
            "apply the fleet first, or name the run directory narwhal deploy run --target "
            "kubernetes made"
        )
    print(
        f"Note: {directory} does not exist, so status reports the fleet's own status and "
        f"copies no evidence; narwhal deploy run --target kubernetes --run {directory} follows "
        "the fleet and copies it"
    )
    _fleet_line(live)
    rows, stopped = _condition_rows(live)
    results.set_data(
        {
            "run": None,
            "run_id": None,
            "locked": False,
            "stages": rows,
            "live": [],
            "fleet": kubernetes_cli.summary(live),
            "evidence": None,
        }
    )
    stall = kubernetes_cli.conditions(live).get(fleet_resource.STALLED) or {}
    stalled = stall.get("status") == "True"
    # A refused input stops the controller before any pass. The record may hold the failed stage of
    # an earlier pass, so the live stall is the fleet's state.
    if stopped and not (stalled and kubernetes_cli.input_stall(stall)):
        _stopped_stages(stopped)
        return 1
    if stalled:
        status, code, exit_code = kubernetes_cli.stall_result(stall, None)
        results.record_error(
            code,
            f"the fleet is stalled: {stall.get('reason')}: {stall.get('message')}",
            stage="fleet",
        )
        results.set_status(status)
        return exit_code
    return 0


def _cluster_status(args: argparse.Namespace, env: dict[str, str]) -> int:
    if not args.run.resolve().exists():
        return _fleet_status(args.run.resolve(), env)
    session = _bound_session(args, env)
    directory = session.directory
    live = session.live()
    session.check_bound(live)
    assert live is not None
    locked = False
    evidence: dict[str, Any] = {}
    try:
        with kubernetes_cli.locked(directory):
            evidence = _evidence(session, "status")
    except RunLocked as error:
        locked = True
        print(f"{error}; reporting the run record as last copied", file=sys.stderr)
    _fleet_line(live)
    rows: list[dict[str, Any]] = []
    stopped: list[dict[str, Any]] = []
    checks: Any = ()
    run_id = None
    slo = None
    if (directory / run_record.RECORD).is_file():
        record, checks = session.deployment(live).runner().inspect(refresh=False)
        run_id = record["run_id"]
        rows, stopped = _stage_rows(record, directory, kubernetes_target)
        slo = _slo_row(record, directory)
    live_rows = _live_rows(checks)
    results.set_data(
        {
            "run": str(directory),
            "run_id": run_id,
            "locked": locked,
            "stages": rows,
            "slo": slo,
            "live": live_rows,
            "fleet": kubernetes_cli.summary(live),
            "evidence": evidence,
        }
    )
    stall = kubernetes_cli.conditions(live).get(fleet_resource.STALLED) or {}
    stalled = stall.get("status") == "True"
    # A refused input stops the controller before any pass. The record may hold the failed stage of
    # an earlier pass, so the live stall is the fleet's state.
    if stopped and not (stalled and kubernetes_cli.input_stall(stall)):
        _stopped_stages(stopped)
        return 1
    if stalled:
        # The same result `run` gives the stall: a refused input is invalid input.
        status, code, exit_code = kubernetes_cli.stall_result(
            stall, kubernetes_cli.failure_of(directory)
        )
        results.record_error(
            code,
            f"the fleet is stalled: {stall.get('reason')}: {stall.get('message')}",
            stage="fleet",
        )
        results.set_status(status)
        return exit_code
    # Observing a route takes a Job on each node. The controller observes it on every pass.
    if _degraded(checks, unobserved=True):
        results.set_status("degraded")
        return 3
    return 0


def _recorded_processes(session: kubernetes_cli.Session) -> list[dict[str, Any]]:
    """Return each process the mirrored record started.

    `ran` says whether its pod runs it until now. `down` sets `stopped` once the controller reports
    the fleet stopped.
    """
    directory = session.directory
    if not (directory / run_record.RECORD).is_file():
        return []
    found = []
    for entry in run_record.read(directory)["stages"].values():
        if entry["stage"] not in ("router-start", "sidecar-start", "engine-start"):
            continue
        if entry["status"] != run_record.PASSED:
            continue
        for process in entry["processes"]:
            pod = session.ws.get(kubernetes_target.POD, process.get("pod", process["name"]))
            recorded = process.get("pod_uid")
            ran = pod is not None and recorded in (None, pod["metadata"].get("uid"))
            found.append(
                {
                    "name": process["name"],
                    "host": process.get("host", "cluster"),
                    "ran": ran,
                    "stopped": False,
                }
            )
    return found


def _cluster_down(args: argparse.Namespace, env: dict[str, str]) -> int:
    session = _bound_session(args, env)
    directory = session.directory
    timeout = args.timeout or kubernetes_cli.STOP_SECONDS
    data: dict[str, Any] = {"run": str(directory), "stopped": False, "deleted": False}
    with kubernetes_cli.locked(directory):
        live = session.live()
        if live is None:
            print(
                f"{env.get(kubernetes_target.NAMESPACE)} holds no {fleet_resource.KIND}; "
                "nothing to stop"
            )
            results.set_data({**data, "fleet": None, "processes": []})
            return 0
        session.check_bound(live)
        managers = kubernetes_cli.spec_managers(live)
        if managers:
            raise ValueError(
                f"down changed nothing: {_own(managers)} the fleet's spec; set "
                "spec.stopped through them"
            )
        processes = _recorded_processes(session)
        uid = live["metadata"]["uid"]
        try:
            session.stop(live)
        except kubernetes_cli.FleetConflict as error:
            _conflict("down", error, "error", "apply_conflict")
            return 4
        followed = session.follow(uid=uid, stopped=True, timeout_s=timeout)
        data["stopped"] = followed.outcome == "stopped"
        if followed.outcome != "gone":
            data["evidence"] = _evidence(session, "down")
        # A fleet that has not stopped is never deleted: its evidence is not all copied yet.
        if args.delete and data["stopped"]:
            data["deleted"] = session.delete(uid)
    for process in processes:
        # Only the fleet's Stopped condition says its pods are gone.
        process["stopped"] = process["ran"] and data["stopped"]
        if not process["ran"]:
            state = "not running"
        elif process["stopped"]:
            state = "stopped"
        else:
            state = "not confirmed stopped"
        if removed := process.get("removed_exited"):
            state += f"; removed {len(removed)} exited container{'s' * (len(removed) > 1)}"
        print(f"{process['name']} on {process['host']}: {state}")
    data["fleet"] = kubernetes_cli.summary(followed.fleet or live)
    data["processes"] = processes
    results.set_data(data)
    if data["deleted"]:
        print(f"Deleted the {fleet_resource.KIND}; the garbage collector removes what it owned.")
    elif data["stopped"]:
        print("The fleet is stopped; its volumes stay. narwhal deploy run starts it again.")
    if not data["stopped"] and not data["deleted"]:
        message = (
            f"the controller did not report the fleet stopped within {timeout:g} s"
            + ("; down did not delete it" if args.delete else "")
            if followed.outcome == "timeout"
            else "the fleet was deleted while down waited for it to stop"
        )
        code = "follow_timeout" if followed.outcome == "timeout" else "operation_failed"
        results.record_error(code, message, stage="down")
        results.set_status("error")
        print(f"narwhal: deploy down: {message}", file=sys.stderr)
        return 4
    return 0


CLUSTER_COMMANDS: dict[str, Any] = {
    "plan": _cluster_plan,
    "run": _cluster_run,
    "status": _cluster_status,
    "down": _cluster_down,
}


# `plan`, `run`, `status` and `down` on SSH hosts: the stage graph runs in this process.
STAGE_COMMANDS: dict[str, Any] = {"plan": _plan, "run": _run, "status": _status, "down": _down}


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
        args.run = _default_run(args)
    if args.action == "down" and args.concurrency is not None and args.target != "ssh":
        raise ValueError(
            "--concurrency applies on SSH hosts only: the controller stops a Kubernetes fleet"
        )
    if getattr(args, "alongside", False):
        raise ValueError("--alongside starts a fleet beside another; use it with --target local")
    if args.action in ("plan", "run"):
        _check_trial(args)
        _check_signature(args)
    if args.target != "kubernetes":
        for option in ("timeout", "delete", "namespace"):
            if getattr(args, option, None):
                raise ValueError(
                    f"--{option} follows a Kubernetes cluster's {fleet_resource.KIND}; use it "
                    "with --target kubernetes"
                )


def _default_run(args: argparse.Namespace) -> Path:
    """Return `RUNS/<name>`, the run directory by default.

    On SSH hosts the name is the fleet's `spec.ssh.monitoring.fleetName`, on Kubernetes its
    namespace.
    """
    if args.fleet is None:
        raise ValueError("--run: name the run directory that holds the run record")
    try:
        document = fleet_spec.read_document(args.fleet)
    except FileNotFoundError:
        raise ValueError(
            f"--fleet {args.fleet}: no such file; write it with narwhal deploy init, or name "
            "the fleet file"
        ) from None
    except (OSError, ValueError):
        # The fleet's own check names what is wrong with it.
        return RUNS / deploy_init.FLEET_NAME
    if getattr(args, "target", "ssh") == "kubernetes":
        name = (document.get("metadata") or {}).get("namespace")
    else:
        spec = document.get("spec") or {}
        name = ((spec.get("ssh") or {}).get("monitoring") or {}).get("fleetName")
    if isinstance(name, str) and deploy_init.FLEET_LABEL.fullmatch(name):
        return RUNS / name
    return RUNS / deploy_init.FLEET_NAME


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

    Return None after reporting every problem of the file, or each deployment variable that the
    environment sets for `plan` or `run`.
    """
    env = fleet_spec.workstation(environ)
    if args.action in ("plan", "run") and (problems := fleet_spec.retired(environ)):
        _invalid(
            [
                "the environment sets deployment variables, which narwhal deploy no longer "
                "reads; unset them and set their fields in the fleet file",
                *problems,
            ]
        )
        return None
    target = getattr(args, "target", "ssh")
    if args.action in ATTACH_ACTIONS and args.fleet is None:
        if target != "kubernetes":
            _invalid([f"--fleet: on SSH hosts, {args.action} reads the hosts from the fleet file"])
            return None
        namespace = args.namespace or _followed_namespace(args.run)
        if not namespace:
            _invalid(
                [
                    f"--namespace: name the namespace whose fleet {args.action} follows, or "
                    "give --fleet, since the run directory follows no fleet yet"
                ]
            )
            return None
        env[kubernetes_target.NAMESPACE] = namespace
        return env
    if args.action == "tunnel" and args.fleet is None and Path(deploy_init.FLEET_FILE).is_file():
        # Without a fleet file, tunnel reads discover's files in --config instead.
        args.fleet = Path(deploy_init.FLEET_FILE)
    # Without a fleet file, tunnel reads only the inventory and SSH trust discover wrote in
    # --config.
    if args.action in FILE_ACTIONS and not (args.action == "tunnel" and args.fleet is None):
        if args.fleet is None:
            args.fleet = Path(deploy_init.FLEET_FILE)
            if not args.fleet.is_file():
                _invalid(
                    [
                        f"--fleet: {args.action} reads the fleet from {args.fleet}, which does "
                        "not exist; write it with narwhal deploy init, or name the fleet file"
                    ]
                )
                return None
        try:
            planned = args.action in ("plan", "run")
            skipped = bool(getattr(args, "skip_signature_check", False))
            # A first run checked the manifest in init, and the pin holds those bytes.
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
                print(f"Note: {_unsigned(args)}")
        except fleet_spec.EnvFileRefused as error:
            _invalid(error.problems)
            return None
        except (stage_run.InputError, ValueError) as error:
            problems = getattr(error, "problems", None) or [str(error)]
            _invalid([fleet_spec.terms(problem) for problem in problems])
            return None
    attached = args.action in ATTACH_ACTIONS and args.namespace
    if attached and args.namespace != env.get(kubernetes_target.NAMESPACE):
        _invalid(
            [
                f"--namespace {args.namespace} differs from the fleet file's "
                f"metadata.namespace; give one of them"
            ]
        )
        return None
    if args.action not in (*STAGE_COMMANDS, "init"):
        env.update(fleet_spec.generated(args.config))
        derived = args.config / "deployment.env"
        if args.action in DERIVED_ACTIONS and derived.is_file():
            env = topology.overlay(env, read_environment(derived))
    return env


def _dispatch(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    if args.action == "run" and (code := _first_run(args)) is not None:
        return code
    if args.action in STAGE_COMMANDS:
        try:
            _check_options(args)
        except ValueError as error:
            _invalid([str(error)])
            return 2
    if getattr(args, "target", None) == "local" and args.action in (*STAGE_COMMANDS, "init"):
        return _local(args)
    found = _environment(args, environ)
    if found is None:
        return 2
    env = found
    if args.action in STAGE_COMMANDS:
        commands = CLUSTER_COMMANDS if args.target == "kubernetes" else STAGE_COMMANDS
        try:
            return commands[args.action](args, env)
        except (RunLocked, HelpersSurvived) as error:
            # Another runner holds the run, or this run's helpers outlived it.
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
        return _init(args, env)
    if args.action == "discover":
        return _discover(args, env)
    if args.action == "cache-groups":
        return _cache_groups(args, env)
    if args.action in ("transfer-measure", "fabric") and args.run is None:
        args.run = _default_run(args)
    if args.action == "shell" and args.run is None and args.fleet is not None:
        # The fleet's run, where it has one, loads the role environment in the shell.
        run = _default_run(args)
        if (run / run_record.RECORD).is_file():
            args.run = run
    if args.action == "tunnel" and args.hosts is None and args.fleet is not None:
        # A run's record names each role's host, as its discover found them; without one,
        # the inventory in --config does.
        run = args.run or _default_run(args)
        if (run / run_record.RECORD).is_file():
            args.run = run
            _, hosts = _recorded(args, env)
            return _tunnel(args, hosts, env)
    hosts = _hosts(args, env)
    if args.action == "access":
        return _access(hosts, env)
    actions = {
        "transfer-measure": _transfer_measure,
        "fabric": _fabric,
        "shell": _shell,
        "tunnel": _tunnel,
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
