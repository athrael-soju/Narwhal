"""`narwhal deploy plan|run|status|down`: the deployment stage graph on SSH hosts.

`run` runs the stages from host access to a ready router pair. With `--trial` it also runs the
capacity trial. Each stage runs as the standalone command for its gate, with its outputs in the
stage's attempt directory under `--run`.

Host steps run from the release's `narwhal-host` image, which the `images` stage pulls and checks.
They run in the deployment directory that this stage fills, under `runs/deploy/<run ID>/` with the
same attempt path. Their evidence comes back to the attempt directory.

Docker's `on-failure` restart policy supervises the sidecars, routers and the witness, which run as
detached containers of that image. Engines run as the containers that `narwhal-engine start`
creates.
"""

from __future__ import annotations

import contextlib
import hashlib
import ipaddress
import json
import math
import posixpath
import re
import shlex
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, TypeVar, cast
from urllib.parse import urlsplit

from narwhal import provenance
from narwhal.engines.attestation import AttestationDocument, launch_digest

from ..observability.stack.make_targets import (
    FLEET_NAME,
    TARGETS_URL_ENV,
    alertmanager_origin,
    metrics_authority,
)
from ..observability.stack.start.services import (
    DEFAULT_GRAFANA_BIND_ADDRESS,
    DEFAULT_PROMETHEUS_LISTEN_ADDRESS,
    StartupError,
    grafana_bind_host,
    parse_prometheus_listener,
)
from ..profiling.calibration import MIN_SAMPLES_PER_GROUP
from ..runtime.lease import DEFAULT_SAFETY_MARGIN_S
from ..runtime.standby import MAX_HANDOFF_AGE_S
from ..runtime.witness import DEFAULT_MAX_TTL_S
from ..serving.control_token import (
    BASE64URL_CHARACTERS,
    GENERATE,
    HEX_DIGITS,
    ROUTER_TOKEN_ENV,
    token_problem,
)
from . import (
    balancer,
    cache_groups,
    deployment_status,
    discovery,
    fabric,
    feasibility,
    images,
    model_fetch,
    progress,
    release_manifest,
    remote,
    router_settings,
    stages,
    supervision,
    topology,
)
from . import trial as capacity
from .attestation_contract.capture import PUBLISHED
from .deploy_graph import (
    CACHE_CAPTURE,
    DEPLOY_GRAPH,
    EDGE,
    ENGINE,
    GROUP,
    HOST,
    MODEL_FETCH,
    ROUTER,
    ROUTER_PAIR,
    TRANSFER_MEASUREMENT,
)
from .hosts import (
    ROUTER_ROLES,
    SSH,
    Host,
    RemoteError,
    RemoteTimeout,
    load_hosts,
    parallel,
    stage_limit,
    write_private,
)
from .launch_engine.backend import cache_capture, engine_backend, launcher, transfer_measurement
from .launch_engine.evidence import CheckFailed
from .launch_engine.plan import API_KEY_ENV as ENGINE_KEY_ENV
from .launch_engine.start import USED_RECORDS
from .reconcile import reconcile
from .remote import Container, ImageShell
from .reuse import Read, host_fingerprint
from .role_env import ROUTER_OPTIONAL, read_environment
from .run_record import PASSED, key
from .runner import (
    Input,
    Outcome,
    Refreshed,
    Runner,
    Spent,
    StageContext,
    Unobserved,
    check_directory,
)

# `narwhal deploy run` ends at the monitoring stack, or with `--trial` at the capacity trial.
LAST_STAGE = "monitoring"
TRIAL_STAGE = "trial"
# The default number of instances of a concurrent stage, and of their live checks, that run at once.
# Each host command opens its own SSH connection. `hosts.STARTUPS` keeps the connections that are
# logging in under sshd's MaxStartups, whatever this value is.
CONCURRENCY = 8
# What `down` stops at once, and what each stop returns.
Item = TypeVar("Item")
Result = TypeVar("Result")
# Seconds before the trial prepares its workload that its series window also covers: three
# Prometheus scrape intervals.
SERIES_MARGIN_S = 15
# Seconds a started sidecar or router has to answer its health route, and a router its
# readiness route.
HEALTH_SECONDS = 60
# The witness's state file in the deployment directory on its host, outside any run, so a
# restarted witness or a later run keeps the lease and its epoch.
WITNESS_STATE = "witness/lease.json"
READY_SECONDS = 180
# The states `docker ps` reports for a container whose process runs or is about to again.
_RUNNING_STATES = frozenset({"running", "restarting", "paused"})
# Seconds a readmitted engine has to become active.
READMIT_SECONDS = 120
# Seconds between checks for the router that controls the fleet.
READY_POLL_SECONDS = 2
# The engine start keeps this much of its stage limit for the commands around the wait.
START_MARGIN_SECONDS = 60
# A router's stop keeps this much of the `router-start` limit for the Docker commands around it,
# such as the removal of the stopped container and the start of the next.
ROUTER_STOP_MARGIN_SECONDS = 15
# What a stage's live check says, once, when a container that the stage started is gone, as after
# `down`. The record's live fact and `plan` name each instance.
GONE = "a container it started is gone"
DOCS = "https://athrael-soju.github.io/Narwhal/"
_LIST = re.compile(r"[1-9][0-9]*(?:,[1-9][0-9]*)*")
_COMPLETION_PROMPT = "Return one sentence about narwhals."

# The variables each input fact digests. `discovery` digests every other NARWHAL_ variable of
# the environment, apart from the ones below that no stage reads as an input.
SLO = ("NARWHAL_TTFT_S", "NARWHAL_TPOT_S", "NARWHAL_ROUTER_OVERHEAD_S")
MARGIN = "NARWHAL_FIRST_TOKEN_MARGIN_S"
PROFILE = (
    "NARWHAL_PROFILE_PREFILL_LENS",
    "NARWHAL_PROFILE_DECODE_INPUT_LENS",
    "NARWHAL_PROFILE_DECODE_CONCURRENCY",
    "NARWHAL_PROFILE_WARMUP_REQUESTS",
)
CALIBRATION = (
    "NARWHAL_CALIBRATION_INPUT_TOKENS",
    "NARWHAL_CALIBRATION_SAMPLES",
    "NARWHAL_CALIBRATION_OBSERVATION_TIMEOUT_S",
)
# The release spec.release pins, whose manifest names every image the hosts run.
RELEASE = ("NARWHAL_RELEASE_VERSION", "NARWHAL_RELEASE_MANIFEST_SHA256")
ROUTER_INPUTS = (
    "NARWHAL_ROUTER_URL",
    "NARWHAL_STANDBY_ROUTER_URL",
    "NARWHAL_LOAD_BALANCER_URL",
    "NARWHAL_WITNESS_URL",
    "NARWHAL_HAPROXY_IMAGE",
)
MONITORING = (
    "NARWHAL_FLEET_NAME",
    "NARWHAL_ALERTMANAGER_URL",
    "NARWHAL_GRAFANA_BIND_ADDRESS",
    "NARWHAL_PROMETHEUS_LISTEN_ADDRESS",
)
MONITORING_DEFAULTS = {
    "NARWHAL_GRAFANA_BIND_ADDRESS": DEFAULT_GRAFANA_BIND_ADDRESS,
    "NARWHAL_PROMETHEUS_LISTEN_ADDRESS": DEFAULT_PROMETHEUS_LISTEN_ADDRESS,
}
# The settings `roles` copies into each router's role file besides discovery's inputs. A shell
# or a monitoring stack started by hand on the host reads them there, so a change to one
# reruns `roles`, whatever else it reruns.
ROLE_SETTINGS = tuple(f"NARWHAL_{field}" for field in ROUTER_OPTIONAL)
# Written by `run` for each stage, or about how the workstation reaches hosts, not inputs.
_NOT_INPUTS = re.compile(
    r"NARWHAL_(HOSTS|FLEET|LAUNCH_CONFIG|SSH_KNOWN_HOSTS|SSH_JUMP|SSH_HOST_NAMES"
    r"|STAGE_.*_TIMEOUT_SECONDS"
    r"|STAGE_TIMEOUT_SECONDS|STAGE_CLEANUP_GRACE_SECONDS|STAGE_KILL_GRACE_SECONDS"
    r"|NODE_[1-9][0-9]*_SSH(_PASSWORD)?|(STANDBY_)?ROUTER_SSH(_PASSWORD)?"
    r"|LOAD_BALANCER_SSH(_PASSWORD)?|WITNESS_SSH(_PASSWORD)?|TRIAL_.*|MODEL_SOURCE_(CACHE|TOKEN_ENV))"
)
_FABRIC_TEST = re.compile(r"NARWHAL_(FABRIC_TEST_PORT|(NODE_[1-9][0-9]*_)?RDMA_.*)")
# The command that runs `model_host` on an engine host; its request arrives on standard input.
_MODEL_HOST = "python3 -c " + shlex.quote(model_fetch.HOST_SCRIPT)


def _or_fail(command: str, message: str) -> str:
    """Run `command`, a shell utility of a host step, and fail through the step's `fail`.

    A step exits 1 only when its Narwhal command rejects a gate, as the command result contract
    requires. Utilities such as `cp` and `install` also exit 1 for an operational error. Each one
    therefore fails with the step's exit status 4 and `message`.
    """
    return f"{{ {command} || fail {shlex.quote(message)}; }}"


def _pause(seconds: float) -> None:
    """Wait before a router start. The tests replace it."""
    time.sleep(seconds)


class InputError(ValueError):
    """Deployment inputs are missing or malformed. `problems` names each one."""

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems = tuple(problems)
        super().__init__("; ".join(problems))


def _number(env: Mapping[str, str], name: str, problems: list[str], *, minimum: float) -> float:
    value = env.get(name, "")
    try:
        number = float(value)
    except ValueError:
        number = math.nan
    if not math.isfinite(number) or number < minimum:
        problems.append(f"set {name} to a finite number of at least {minimum:g}")
    return number


def _positive(env: Mapping[str, str], name: str, problems: list[str]) -> float:
    value = _number(env, name, problems, minimum=0)
    if value == 0:
        problems.append(f"set {name} to a positive number")
    return value


def _lengths(env: Mapping[str, str], name: str, problems: list[str], *, required: bool) -> str:
    value = env.get(name, "")
    if (value or required) and not _LIST.fullmatch(value):
        problems.append(f"set {name} to comma-separated positive integers")
    return value


def _integer(env: Mapping[str, str], name: str, problems: list[str], minimum: int) -> int:
    value = env.get(name, "")
    if not re.fullmatch(r"[0-9]+", value) or int(value) < minimum:
        problems.append(f"set {name} to an integer of at least {minimum}")
        return minimum
    return int(value)


@dataclass(frozen=True)
class Settings:
    """The values the profiling, calibration, fleet-limits and router stages use."""

    # None for both when the fleet sets neither, and fleet-limits derives them.
    ttft_s: float | None
    tpot_s: float | None
    router_overhead_s: float
    margin_s: float
    prefill_lens: str
    decode_input_lens: str
    decode_concurrency: str
    warmup_requests: int
    input_tokens: str
    samples: int
    observation_timeout_s: float
    router_url: str


def settings(env: Mapping[str, str]) -> Settings:
    """Read the deployment's settings, naming every missing or malformed variable."""
    problems: list[str] = []
    ttft = _positive(env, "NARWHAL_TTFT_S", problems) if env.get("NARWHAL_TTFT_S") else None
    tpot = _positive(env, "NARWHAL_TPOT_S", problems) if env.get("NARWHAL_TPOT_S") else None
    if (ttft is None) != (tpot is None):
        problems.append("set both NARWHAL_TTFT_S and NARWHAL_TPOT_S, or neither")
    overhead = _number(env, "NARWHAL_ROUTER_OVERHEAD_S", problems, minimum=0)
    margin = _positive(env, MARGIN, problems)
    prefill = _lengths(env, PROFILE[0], problems, required=True)
    decode = _lengths(env, PROFILE[1], problems, required=True)
    concurrency = _lengths(env, PROFILE[2], problems, required=False)
    warmup = _integer(env, PROFILE[3], problems, 0)
    tokens = _lengths(env, CALIBRATION[0], problems, required=True)
    samples = _integer(env, CALIBRATION[1], problems, MIN_SAMPLES_PER_GROUP)
    observation = _positive(env, CALIBRATION[2], problems)
    url = env.get("NARWHAL_ROUTER_URL", "")
    address = urlsplit(url)
    try:
        port = address.port
    except ValueError:
        port = None
    if address.scheme != "http" or not address.hostname or port is None or address.path.strip("/"):
        problems.append("set NARWHAL_ROUTER_URL to the router's http://HOST:PORT")
    if problems:
        raise InputError(problems)
    return Settings(
        ttft,
        tpot,
        overhead,
        margin,
        prefill,
        decode,
        concurrency,
        warmup,
        tokens,
        samples,
        observation,
        url.rstrip("/"),
    )


def limits_slo(
    values: Settings,
    fleet: dict[str, Any],
    calibration: Mapping[str, Any],
    profiles: Path,
    context: StageContext,
) -> feasibility.Targets:
    """Set the routers' `fleet` SLO targets after the first-token deadline is set.

    The fleet gives the targets, or preflight's figures derive them. The attempt keeps them in
    `SLO_EVIDENCE`.
    """
    targets = feasibility.slo_targets(
        fleet,
        ttft_s=values.ttft_s,
        tpot_s=values.tpot_s,
        router_overhead_s=values.router_overhead_s,
        calibration=calibration,
        profiles=profiles,
    )
    fleet["slo"] = targets.fleet()
    _private(context.directory / feasibility.SLO_EVIDENCE, targets.evidence())
    return targets


class Unpassed(ValueError):
    """The run record holds no passed attempt of a stage that a step reads."""


class Uninspected(ValueError):
    """`plan` cannot inspect the engine hosts as `discover` will, and says why."""


def planned_topology(
    env: Mapping[str, str], ssh: SSH, manifest: release_manifest.Manifest
) -> topology.Derived:
    """Return the topology that `discover` would derive, from which `plan` prices the estimate.

    Each engine host is inspected as `discover` inspects it, in the release's host image with the
    host's GPUs passed through. `plan` pulls no image, so this raises `Uninspected` for an engine
    host that does not hold the host image yet, ValueError for whatever `discover` would refuse, and
    `RemoteError` for a host where the inspection fails.
    """
    hosts = discovery.derive_hosts(env)
    engine_hosts = [host for host in hosts if any(r.startswith("engine-") for r in host.roles)]
    wanted = {release_manifest.HOST: manifest.images[release_manifest.HOST]}
    script = images.pull_script(wanted, pull=False)

    def held(host: Host) -> str:
        output = ssh.run(host, "access", "read the release's host image", script)
        platform, found = images.found_images(output)
        if release_manifest.HOST not in found:
            raise Uninspected(
                f"{host.id} does not hold the release's host image yet, which init and the "
                "images stage pull"
            )
        images.check(host, platform, found, wanted)
        return found[release_manifest.HOST]

    ids = {host.id: found for host, found in parallel(ssh, held, engine_hosts, 6)}
    shell = ImageShell(ssh, lambda host: Container(ids[host.id], images.DEPLOY_ROOT, gpus="auto"))
    return discovery.derive_topology(env, hosts, cast(SSH, shell))


def refused_images(
    env: Mapping[str, str], hosts: Sequence[Host], manifest: release_manifest.Manifest | None
) -> dict[str, str]:
    """Return, by host ID, what the `images` stage refuses of the release's images."""
    found: dict[str, str] = {}
    if manifest is None:
        return found
    for host in hosts:
        try:
            images.wanted(host, env, manifest)
        except ValueError as error:
            found[host.id] = str(error)
    return found


def pulled_engine_images(
    env: Mapping[str, str], hosts: Sequence[Host], manifest: release_manifest.Manifest | None
) -> dict[str, tuple[str, ...] | None]:
    """Return the engine images the `images` stage pulls on each host, by host ID.

    Each is the release's tested engine image where the fleet names it, and a host may lack it until
    then. The value is None for a host where nothing tells which image, as without the release
    manifest.
    """
    found: dict[str, tuple[str, ...] | None] = {}
    for host in hosts:
        found[host.id] = None
        if manifest is None:
            continue
        try:
            wanted = images.wanted(host, env, manifest)
        except (ValueError, OSError):
            continue
        tested = any(name.startswith("engine-") for name in wanted)
        found[host.id] = (env.get("NARWHAL_ENGINE_IMAGE", ""),) if tested else ()
    return found


# The requests the primary router serves at once, and in each round, while router-start
# measures the time it adds before the first token. The median round is judged, after the
# unmeasured warm-up completions.
OVERHEAD_CONCURRENCY = 8
OVERHEAD_REQUESTS = 64
OVERHEAD_ROUNDS = 5
OVERHEAD_WARMUP = 16
_LOOPBACK = re.compile(r"localhost|127\.[0-9.]+|::1|\[::1\]")
_PORT_RANGE = re.compile(r"([0-9]{1,5})-([0-9]{1,5})")
# What `docker run -v` or a shell would misread in a directory a step binds.
_UNBOUND = re.compile(r"[:,\x00-\x1f\x7f]").search
_IMAGE = re.compile(r"(?:sha256:|[^\s]+@sha256:)[0-9a-f]{64}")


@dataclass(frozen=True)
class Pair:
    """The router pair's standby, load balancer, HAProxy image and lease witness."""

    standby_url: str
    balancer_url: str
    balancer_bind: str
    haproxy_image: str
    witness_url: str


def _origin(env: Mapping[str, str], name: str, what: str, problems: list[str]) -> str:
    """`name`'s `host:port`, or "" after naming the problem."""
    address = urlsplit(env.get(name, ""))
    try:
        port = address.port
    except ValueError:
        port = None
    if address.scheme != "http" or not address.hostname or port is None or address.path.strip("/"):
        problems.append(f"set {name} to {what}'s http://HOST:PORT")
        return ""
    return address.netloc


def _wildcard(host: str) -> bool:
    """Return whether `host` is the wildcard address, which names no host to reach."""
    try:
        return ipaddress.ip_address(host).is_unspecified
    except ValueError:
        return False


def paired(env: Mapping[str, str]) -> bool:
    """Return whether the fleet runs a router pair.

    A pair is a standby router on another host, a witness that grants the lease and a load balancer.
    Without `NARWHAL_STANDBY_ROUTER_SSH` the fleet runs one router, with no router failover.
    """
    return bool(env.get("NARWHAL_STANDBY_ROUTER_SSH"))


SINGLE_ROUTER = (
    "spec.ssh.standby is unset, so the fleet runs one router with no standby, lease or load "
    "balancer: it has no router failover"
)


def pair(env: Mapping[str, str]) -> Pair:
    """Read the router pair's settings, naming every missing or malformed variable."""
    problems: list[str] = []
    # `settings` names a malformed NARWHAL_ROUTER_URL.
    primary = _origin(env, "NARWHAL_ROUTER_URL", "the primary router", [])
    standby = _origin(env, "NARWHAL_STANDBY_ROUTER_URL", "the standby router", problems)
    for name, origin in (("NARWHAL_ROUTER_URL", primary), ("NARWHAL_STANDBY_ROUTER_URL", standby)):
        host = urlsplit(env.get(name, "")).hostname or ""
        if origin and _LOOPBACK.fullmatch(host):
            problems.append(
                f"set {name} to an address the other router and the load balancer reach, "
                "not a loopback address"
            )
        elif origin and _wildcard(host):
            problems.append(
                f"set {name} to an address the other router and the load balancer reach, "
                f"such as http://192.0.2.10:8000, not the wildcard address {host}, which names "
                "no host"
            )
    if primary and primary == standby:
        problems.append("set NARWHAL_STANDBY_ROUTER_URL to another origin than the primary's")
    bind = _origin(env, "NARWHAL_LOAD_BALANCER_URL", "the load balancer", problems)
    witness = ""
    # The fleet spec derives the witness's inputs from spec.ssh.lease, so these problems name
    # its fields.
    if _origin(env, "NARWHAL_WITNESS_URL", "the lease witness", []):
        witness = env["NARWHAL_WITNESS_URL"].rstrip("/")
        if _LOOPBACK.fullmatch(urlsplit(witness).hostname or ""):
            problems.append(
                f"spec.ssh.lease: the witness would listen at {witness}, a loopback address; "
                "give its host an address both router hosts reach"
            )
        elif _wildcard(urlsplit(witness).hostname or ""):
            problems.append(
                f"spec.ssh.lease: the routers would reach the witness at {witness}, a wildcard "
                "address that names no host; give its host an address both router hosts reach"
            )
    else:
        problems.append(
            "spec.ssh.lease: name no address for the witness to listen at; give "
            "spec.ssh.lease.witnessHost a destination with a host name or address both router "
            "hosts reach"
        )
    image = env.get("NARWHAL_HAPROXY_IMAGE", "")
    if not _IMAGE.fullmatch(image):
        problems.append("pin NARWHAL_HAPROXY_IMAGE to an image ID or registry digest")
    if problems:
        raise InputError(problems)
    return Pair(
        env["NARWHAL_STANDBY_ROUTER_URL"].rstrip("/"),
        env["NARWHAL_LOAD_BALANCER_URL"].rstrip("/"),
        bind,
        image,
        witness,
    )


_ROLE_NAMES = {
    "router": "primary router",
    "standby-router": "standby router",
    "load-balancer": "load balancer",
    "witness": "witness",
}


def survival(env: Mapping[str, str]) -> str:
    """Return which host's loss the router layout survives, and how long a first start waits.

    The wait is for the lease. The inputs describe the layout, and `plan` uses the result. The fleet
    serves while the load balancer's host, a router host and the lease's host remain.
    """
    if not paired(env):
        return SINGLE_ROUTER
    hosts = discovery.derive_hosts(env)
    owner = {role: host.id for host in hosts for role in host.roles}
    roles = {
        host.id: [_ROLE_NAMES[role] for role in host.roles if role in _ROLE_NAMES] for host in hosts
    }
    layout = list(dict.fromkeys(owner[role] for role in _ROLE_NAMES if role in owner))
    needed = {owner["load-balancer"], owner["witness"]}
    routers = {owner["router"], owner["standby-router"]}
    survives = [host for host in layout if host not in needed and routers - {host}]
    stops = [host for host in layout if host not in survives]

    def named(ids: list[str]) -> str:
        return " or ".join(f"{host} ({', '.join(roles[host])})" for host in ids) or "no host"

    text = (
        "The router pair elects its primary through narwhal-witness. It keeps serving through the "
        f"loss of {named(survives)}, and stops when {named(stops)} is lost"
    )
    # The witness follows the load balancer unless the spec names its host.
    moved = [
        field
        for field, role, named_by in (
            ("spec.ssh.loadBalancer.host", "load-balancer", ""),
            ("spec.ssh.lease.witnessHost", "witness", "NARWHAL_WITNESS_SSH"),
        )
        if owner.get(role) in routers and (not named_by or env.get(named_by))
    ]
    if moved:
        text += f". Put {' and '.join(moved)} on a third host to survive the loss of either "
        text += "router host"
    text += (
        f". A witness that starts without its state file grants no lease for "
        f"{DEFAULT_MAX_TTL_S:g}s, so a first start of the pair serves up to "
        f"{DEFAULT_MAX_TTL_S:g}s after witness-start"
    )
    return text


def _values(env: Mapping[str, str], names: Sequence[str]) -> dict[str, str]:
    return {name: env[name] for name in names if name in env}


def _router_stop_problems(env: Mapping[str, str]) -> list[str]:
    """Return why a router's stop could outlast the `router-start` time limit it runs under.

    `down` and a router restart wait for the router's stop timeout within that limit, and keep
    ROUTER_STOP_MARGIN_SECONDS of it for the commands around the stop.
    """
    try:
        serving = router_settings.read(env).get("serving") or {}
        stop = supervision.stop_timeout(router_settings.drain_seconds({"serving": serving}))
        limit = stage_limit(env, "router-start")
    except ValueError:
        # The router settings' own check and the stage limit's report these.
        return []
    if stop + ROUTER_STOP_MARGIN_SECONDS <= limit:
        return []
    return [
        f"spec.serving.gracefulTimeoutS gives each router a stop timeout of {stop}s, its graceful "
        f"timeout plus {supervision.STOP_GRACE_SECONDS}s, and down and a router restart wait for "
        f"it within the {limit:g}s router-start time limit, which must leave "
        f"{ROUTER_STOP_MARGIN_SECONDS}s besides. Lower spec.serving.gracefulTimeoutS, or set "
        f"spec.timeouts.stages.router-start to at least {stop + ROUTER_STOP_MARGIN_SECONDS}"
    ]


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def inputs(env: Mapping[str, str], trial: capacity.Snapshot | None = None) -> dict[str, Input]:
    """Return the digest of every input fact of the deployment graph, after checking each input.

    `trial` is the snapshot of the `--trial` definition that the trial stage runs. Without it the
    trial input is empty and the trial stage does not run. Raises `InputError` naming every missing
    or malformed input, before any host is touched.
    """
    problems: list[str] = []
    if trial is not None:
        try:
            capacity.load(trial)
        except ValueError as error:
            problems.append(str(error))
    for reader in (settings, pair) if paired(env) else (settings,):
        try:
            reader(env)
        except InputError as error:
            problems.extend(error.problems)
    hosts: list[Host] = []
    try:
        hosts = discovery.derive_hosts(env)
    except ValueError as error:
        problems.append(str(error))
    # The routers require the control token; its keyed digest is part of `discovery`.
    if problem := token_problem(env.get(ROUTER_TOKEN_ENV, "")):
        problems.append(problem)
    elif env[ROUTER_TOKEN_ENV] == env.get(ENGINE_KEY_ENV):
        problems.append(
            f"{ROUTER_TOKEN_ENV} equals the engine API key in {ENGINE_KEY_ENV}; the engines hold "
            "that key, so generate a separate control token"
        )
    # The engine key is optional. The run record keeps a keyed digest of it beside the key's
    # salt, so a key short enough to guess could be found from a copy of the run directory.
    if env.get(ENGINE_KEY_ENV) and token_problem(env[ENGINE_KEY_ENV], ENGINE_KEY_ENV):
        problems.append(
            f"{ENGINE_KEY_ENV} must hold at least 32 random bytes: {HEX_DIGITS} hex digits or "
            f"{BASE64URL_CHARACTERS} base64url characters, as narwhal deploy init --engine-key "
            f"generates; generate one with {GENERATE}"
        )
    known = Path(env.get("NARWHAL_SSH_KNOWN_HOSTS", ""))
    if not env.get("NARWHAL_SSH_KNOWN_HOSTS") or not known.is_file():
        problems.append("set NARWHAL_SSH_KNOWN_HOSTS to the known-hosts file with every host key")
    try:
        fabric.inputs(env)
    except ValueError as error:
        problems.append(str(error))
    for host in hosts:
        for role in host.roles:
            if not role.startswith("engine-"):
                continue
            node = int(role.split("-")[1])
            try:
                discovery.expected_tree(env, node)
            except ValueError as error:
                problems.append(str(error))
            image = discovery.value(env, node, "ENGINE_IMAGE")
            if not _IMAGE.fullmatch(image):
                problems.append(
                    f"{role}: pin NARWHAL_ENGINE_IMAGE to an image ID or registry digest"
                )
            problems.extend(
                f"{role}: set NARWHAL_{field} or NARWHAL_NODE_{node}_{field}"
                for field in ("MODEL_DIR", "RUN_DIR")
                if not discovery.value(env, node, field)
            )
            # Each step in the host image binds these directories at their own path.
            for field in ("MODEL_DIR", "RUN_DIR"):
                path = discovery.value(env, node, field)
                if path and (not path.startswith("/") or not path.strip("/") or _UNBOUND(path)):
                    own = f"NARWHAL_NODE_{node}_{field}"
                    problems.append(
                        f"{role}: {own if own in env else f'NARWHAL_{field}'} {path!r} must be "
                        "an absolute path below /, without ':', ',' or a control character"
                    )
            # `discover` writes these into the fleet and the launch records as they are.
            for field, form in (
                ("URL", "http://HOST:PORT, with no path"),
                ("ATTESTATION_URL", "http://HOST:PORT/v1/attestation"),
            ):
                given = env.get(f"NARWHAL_NODE_{node}_{field}", "")
                try:
                    if given:
                        discovery.service_url(env, node, field)
                except ValueError:
                    problems.append(
                        f"{role}: NARWHAL_NODE_{node}_{field} {given!r} must be {form}, "
                        "such as http://192.0.2.10:8001"
                        + ("/v1/attestation" if field == "ATTESTATION_URL" else "")
                    )
            address = env.get(f"NARWHAL_NODE_{node}_IP", "")
            if address and not _is_ip(address):
                problems.append(
                    f"{role}: NARWHAL_NODE_{node}_IP {address!r} must be an IP address of the "
                    "engine's fabric interface, such as 192.0.2.10 or 2001:db8::10, without "
                    "brackets or a port"
                )
            span = discovery.value(env, node, "UCX_TCP_PORT_RANGE")
            bounds = _PORT_RANGE.fullmatch(span)
            if span and (bounds is None or not 1 <= int(bounds[1]) <= int(bounds[2]) <= 65535):
                own = f"NARWHAL_NODE_{node}_UCX_TCP_PORT_RANGE"
                problems.append(
                    f"{role}: {own if own in env else 'NARWHAL_UCX_TCP_PORT_RANGE'} {span!r} "
                    "must be a port range LOW-HIGH, with LOW no greater than HIGH and both "
                    "from 1 to 65535"
                )
            if trial is not None and discovery.value(env, node, "PREFIX_CACHING") != "false":
                problems.append(
                    f"{role}: the capacity trial needs prefix caching off; set "
                    f"NARWHAL_PREFIX_CACHING or NARWHAL_NODE_{node}_PREFIX_CACHING to false"
                )
    try:
        engine_backend(env.get("NARWHAL_ENGINE_BACKEND"))
    except ValueError as error:
        problems.append(f"NARWHAL_ENGINE_BACKEND: {error}")
    if not env.get("NARWHAL_ENGINE_MODEL_NAME"):
        problems.append("set NARWHAL_ENGINE_MODEL_NAME to the served model name")
    model = None
    try:
        model = model_inputs(env, hosts)
    except ValueError as error:
        problems.append(str(error))
    if not FLEET_NAME.fullmatch(env.get("NARWHAL_FLEET_NAME", "")):
        problems.append(
            "set NARWHAL_FLEET_NAME to the fleet's name, lowercase letters, digits, '.', '_' or "
            "'-', which labels every series"
        )
    if env.get("NARWHAL_ALERTMANAGER_URL"):
        try:
            alertmanager_origin(env["NARWHAL_ALERTMANAGER_URL"])
        except ValueError as error:
            problems.append(str(error))
    # The monitoring stage starts the stack with these listeners, at the end of the run.
    if "NARWHAL_GRAFANA_BIND_ADDRESS" in env:
        try:
            grafana_bind_host(env["NARWHAL_GRAFANA_BIND_ADDRESS"])
        except StartupError as error:
            problems.append(str(error))
    if "NARWHAL_PROMETHEUS_LISTEN_ADDRESS" in env:
        try:
            parse_prometheus_listener(env["NARWHAL_PROMETHEUS_LISTEN_ADDRESS"])
        except StartupError as error:
            problems.append(f"NARWHAL_PROMETHEUS_LISTEN_ADDRESS: {error}")
    # The origin a monitoring stack started by hand reads the engine targets from.
    if env.get(TARGETS_URL_ENV):
        try:
            metrics_authority(env[TARGETS_URL_ENV])
        except ValueError as error:
            problems.append(f"{TARGETS_URL_ENV}: {error}")
    problems.extend(router_settings.problems(env))
    problems.extend(_router_stop_problems(env))
    if problems:
        raise InputError(list(dict.fromkeys(problems)))
    access = {
        "passwords": sorted(h.password_env for h in hosts if h.password_env),
        "jump": env.get("NARWHAL_SSH_JUMP", ""),
        "known_hosts_sha256": hashlib.sha256(known.read_bytes()).hexdigest(),
    }
    # A role that moves between hosts changes the role files each host holds. The engine hosts
    # decide what discovery inspects and where each engine stage runs. The hosts of the routers,
    # the load balancer and the witness decide only the stages that start or check those.
    destinations = _placed(env, hosts, engines=True)
    router_hosts = _placed(env, hosts, engines=False)
    discovered = {
        name: value
        for name, value in env.items()
        if name.startswith("NARWHAL_") and claimed_by(name) is None
    }
    source = "environment"
    return {
        "access": Input.value(access, "NARWHAL_SSH_KNOWN_HOSTS and the password variables"),
        "destinations": Input.value(destinations, DESTINATIONS),
        "router_hosts": Input.value(router_hosts, DESTINATIONS),
        "discovery": Input.value(discovered, source),
        "model": Input.value(model, source if model else "no NARWHAL_MODEL_SOURCE"),
        "release": Input.value(_values(env, RELEASE), "spec.release"),
        # The router settings fleet-limits writes beside the targets. A fleet that sets none adds
        # nothing, so its digest is the one the targets alone give.
        "slo": Input.value(_values(env, (*SLO, router_settings.ENV)), source),
        "deadline_margin": Input.value(_values(env, (MARGIN,)), source),
        "profiling": Input.value(_values(env, PROFILE), source),
        "calibration": Input.value(_values(env, CALIBRATION), source),
        "fabric_workload": Input.value(
            _values(env, [name for _, name, _ in fabric.WORKLOAD]), source
        ),
        "fabric_test": Input.value(
            {name: value for name, value in env.items() if _FABRIC_TEST.fullmatch(name)}, source
        ),
        "router": Input.value(_values(env, ROUTER_INPUTS), source),
        "monitoring": Input.value(_values(env, MONITORING), source),
        "role_settings": Input.value(_values(env, ROLE_SETTINGS), source),
        "trial": (
            Input("sha256:" + trial.digest, str(trial.path))
            if trial
            else Input.value(None, "no --trial")
        ),
    }


DESTINATIONS = "the SSH destination variables"


def _placed(env: Mapping[str, str], hosts: Sequence[Host], *, engines: bool) -> dict[str, Any]:
    """Return the SSH destination and the engine roles, or the other roles, of each host."""
    found: dict[str, Any] = {}
    for host in hosts:
        roles = [role for role in host.roles if role.startswith("engine-") == engines]
        if roles:
            found[host.id] = {"ssh": env[host.ssh_env], "roles": roles}
    return found


def earlier_runs(directory: Path, env: Mapping[str, str]) -> list[str]:
    """Return a note for each other run directory beside `directory` that deployed these hosts.

    It applies while `directory` holds no run yet, as after the fleet's name changed and with it
    the default run directory. A run deployed these hosts when its record's `destinations` input
    is this fleet's, keyed under that run's salt. Its containers may hold the fleet's ports.
    """
    from . import run_record

    if (directory / run_record.RECORD).exists() or not directory.parent.is_dir():
        return []
    try:
        digest = Input.value(
            _placed(env, discovery.derive_hosts(env), engines=True), DESTINATIONS
        ).digest
    except (KeyError, ValueError):
        return []
    notes = []
    for other in sorted(directory.parent.iterdir()):
        try:
            check_directory(other)
            secret = run_record.find_salt(other)
            record = run_record.read(other) if secret is not None else None
        except (OSError, ValueError):
            continue
        if secret is None or record is None or record["target"] != "ssh" or other == directory:
            continue
        if record["inputs"].get("destinations", {}).get("digest") != run_record.keyed(
            secret, digest
        ):
            continue
        notes.append(
            f"{other} holds run {record['run_id']} on these engine hosts. {directory} holds no "
            "run yet, as after a change of spec.ssh.monitoring.fleetName. The containers of that "
            f"run can hold the fleet's ports. Give --run {other} to continue that run, or stop it "
            f"first with narwhal deploy down --run {other}"
        )
    return notes


def _claimed() -> dict[str, tuple[str, ...]]:
    """Return each variable an input fact other than `discovery` digests, with those facts in order.

    The order is the fact whose stages read the variable, then `role_settings`.
    """
    facts: list[tuple[str, Sequence[str]]] = [
        ("slo", (*SLO, router_settings.ENV)),
        ("deadline_margin", (MARGIN,)),
        ("profiling", PROFILE),
        ("calibration", CALIBRATION),
        ("release", RELEASE),
        ("router", ROUTER_INPUTS),
        ("monitoring", MONITORING),
        ("model", model_fetch.INPUTS),
        ("fabric_workload", [name for _, name, _ in fabric.WORKLOAD]),
        ("role_settings", ROLE_SETTINGS),
    ]
    claimed: dict[str, tuple[str, ...]] = {}
    for fact, names in facts:
        for name in names:
            claimed[name] = (*claimed.get(name, ()), fact)
    return claimed


_CLAIMED = _claimed()


def digested_by(name: str) -> tuple[str, ...]:
    """Return the input facts that digest the variable `name`.

    They are the facts that name it, else `discovery` for any other NARWHAL_ variable, and none for
    a variable no stage reads as an input, such as an SSH destination.
    """
    if name in _CLAIMED:
        return _CLAIMED[name]
    if _FABRIC_TEST.fullmatch(name):
        return ("fabric_test",)
    if not name.startswith("NARWHAL_") or _NOT_INPUTS.fullmatch(name):
        return ()
    return ("discovery",)


def claimed_by(name: str) -> str | None:
    """Return what reads the NARWHAL_ variable `name`, other than the `discovery` input.

    The `discovery` input digests the launch policy. The result is the first input fact that names
    the variable, or "no input" for a variable that no stage reads as one, such as an SSH
    destination. It is None for a discovery input.
    """
    if name in _CLAIMED:
        return _CLAIMED[name][0]
    if _FABRIC_TEST.fullmatch(name):
        return "fabric_test"
    if _NOT_INPUTS.fullmatch(name):
        return "no input"
    return None


def model_inputs(env: Mapping[str, str], hosts: Sequence[Host]) -> dict[str, Any] | None:
    """Return what the `model` input digests, or None when no source turns the stage on.

    It digests the source variables, the token's variable name but never the token, and each
    engine's tree digest and model directory, which `inputs` has checked. Raises `ValueError` for a
    source that the stage cannot fetch.
    """
    found = model_fetch.source(env)
    if found is None:
        return None
    engines = {}
    for host in hosts:
        for role in host.roles:
            if role.startswith("engine-"):
                engines[role] = {
                    "tree": discovery.value(env, _node(role), "MODEL_TREE_SHA256"),
                    "dir": discovery.value(env, _node(role), "MODEL_DIR"),
                }
    problems = []
    if len({engine["tree"] for engine in engines.values()}) > 1:
        problems.append(
            "the model stage stages one tree on every engine host; set one "
            "NARWHAL_MODEL_TREE_SHA256 for every engine"
        )
    if problems:
        raise ValueError("; ".join(problems))
    return {**_values(env, model_fetch.INPUTS), "engines": engines}


def host_fingerprints(read: Read) -> dict[str, Any]:
    """Each engine host's fingerprint, from the discovery records a run's `discover` wrote."""
    manifest = json.loads(read("discover", "discovery/manifest.json"))
    return {
        key("host_fingerprint", role): host_fingerprint(
            json.loads(read("discover", f"discovery/{role}.json"))
        )
        for role in manifest["roles"]
    }


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _json(path: Path) -> Any:
    return json.loads(path.read_text())


def _private(path: Path, document: Any) -> None:
    write_private(path, (json.dumps(document, indent=2) + "\n").encode())


def _node(role: str) -> int:
    return int(role.split("-")[1])


def recovery_url(page: str) -> str:
    """Return the published page of a gate section that `docs/` names as `page.md#anchor`."""
    path, _, anchor = page.partition("#")
    return DOCS + path.removesuffix(".md") + "/" + (f"#{anchor}" if anchor else "")


class Deployment:
    """The actions, live checks and topology of one SSH deployment in one run directory."""

    def __init__(
        self,
        directory: Path,
        env: Mapping[str, str],
        *,
        dry: bool = False,
        trial: capacity.Snapshot | None = None,
        release: release_manifest.Manifest | None = None,
        concurrency: int = CONCURRENCY,
    ) -> None:
        self.directory = directory
        self.env = dict(env)
        # How many instances of a concurrent stage, and of their live checks, run at once.
        self.concurrency = concurrency
        # The release manifest that spec.release pins. The images stage pulls and checks its images.
        # Only `run` reads it, because the other subcommands start no stage.
        self.release = release
        # The snapshot of the `--trial` definition the trial stage runs.
        self.trial_snapshot = trial
        # A dry deployment's probes change nothing on a host: `plan`, and `status` while
        # another runner holds the run.
        self.dry = dry
        self._fabric: tuple[tuple[str, str], fabric.Fabric] | None = None
        self.announce: Callable[[str], None] = lambda line: print(line, flush=True)
        # What the run reports as it goes: each attempt's lines through `announce`, unless
        # the command shows the run another way.
        self.reporter: progress.Reporter = progress.Reporter(lambda line: self.announce(line))
        # The stages whose line already said that a container is gone, so each says it once.
        self._gone: set[str] = set()
        self._gone_lock = threading.Lock()

    # The runner and its inputs.

    def runner(self) -> Runner:
        actions = {
            "access": self.access,
            "model": self.model,
            "discover": self.discover,
            "images": self.images,
            "roles": self.roles,
            "engine-inspect": self.engine_inspect,
            "engine-prepare": self.engine_prepare,
            "engine-check": self.engine_check,
            "engine-start": self.engine_start,
            "engine-probe": self.engine_probe,
            "cache-capture": self.cache_capture,
            "transfer-measure": self.transfer_measure,
            "cache-groups": self.cache_groups,
            "fabric-budget": self.fabric_budget,
            "fabric-edge": self.fabric_edge,
            "fleet-inventory": self.fleet_inventory,
            "attest-capture": self.attest_capture,
            "sidecar-start": self.sidecar_start,
            "sidecar-verify": self.sidecar_verify,
            "finalize-fleet": self.finalize_fleet,
            "profile": self.profile,
            "calibrate": self.calibrate,
            "fleet-limits": self.fleet_limits,
            "preflight": self.preflight,
            "witness-start": self.witness_start,
            "router-start": self.router_start,
            "load-balancer": self.load_balancer,
            "monitoring": self.monitoring,
            "trial": self.trial,
        }
        return Runner(
            DEPLOY_GRAPH,
            self.directory,
            target="ssh",
            revision=provenance.source_digest(),
            actions=actions,
            topology=Topology(self),
            probes={
                fact: self._readable(probe)
                for fact, probe in {
                    "staged_model": self.model_staged,
                    "host_images": self._hosted(self.host_images_now),
                    "launch": self._hosted(self.launch_usable, role=True),
                    "engine_identity": self._hosted(self.engine_running, role=True),
                    "link": self.link_now,
                    "sidecar_identity": self._hosted(self.sidecar_running, role=True),
                    "router_identity": self._hosted(self.router_running),
                    "witness_identity": self._hosted(self.witness_running),
                    "load_balancer_identity": self._hosted(self.balancer_running),
                    "monitoring_identity": self._hosted(self.monitoring_running),
                }.items()
            },
            fingerprint=host_fingerprints,
            concurrency=self.concurrency,
            observer=self.reporter,
        )

    def _readable(self, probe: Callable[[str, Any], Any]) -> Callable[[str, Any], Any]:
        """Return `probe`, which a dry pass leaves unobserved while a stage it reads has not passed.

        A rerun that stopped at `discover` or `roles` leaves the record without the files the live
        checks read. `plan` would run that stage first, so it keeps the recorded value and says it
        did not observe it.
        """

        def probed(instance: str, recorded: Any) -> Any:
            try:
                return probe(instance, recorded)
            except Unpassed:
                if not self.dry:
                    raise
                return Unobserved(recorded)

        return probed

    def _hosted(
        self, probe: Callable[[str, Any], Any], *, role: bool = False
    ) -> Callable[[str, Any], Any]:
        """Return `probe` for a fact recorded on a host.

        The fact is gone when the inventory has no host of that ID. With `role`, for a fact whose
        instance is an engine role, it is also gone when that role moved to another host. A host's
        own facts take its ID as their instance, and a host may be named like a role, so the
        spelling of the instance decides nothing.
        """

        def probed(instance: str, recorded: Any) -> Any:
            hosts = {host.id: host for host in self.hosts()}
            host = hosts.get(str(recorded["host"]))
            if host is None or (role and instance not in host.roles):
                return None
            return probe(instance, recorded)

        return probed

    # Hosts, recorded outputs and the environment of later stages.

    def hosts(self) -> list[Host]:
        return discovery.derive_hosts(self.env)

    def host(self, identifier: str) -> Host:
        return next(host for host in self.hosts() if host.id == identifier)

    def owner(self, role: str) -> Host:
        return next(host for host in self.hosts() if role in host.roles)

    def engines(self) -> list[str]:
        roles = [role for host in self.hosts() for role in host.roles if role.startswith("engine-")]
        return sorted(roles, key=_node)

    def primary(self) -> str:
        """Return the primary router's host."""
        return self.owner("router").id

    def router_role(self, identifier: str) -> str:
        """Return a router host's role: `router` for the primary, else `standby-router`."""
        return "router" if "router" in self.host(identifier).roles else "standby-router"

    def router_url(self, identifier: str) -> str:
        """Return the origin the router on a router host serves."""
        if self.router_role(identifier) == "router":
            return settings(self.env).router_url
        return pair(self.env).standby_url

    def recorded(self, stage: str, instance: str = "") -> Path:
        """Return the attempt directory of a stage's last passed attempt, from the run record."""
        from . import run_record

        entry = run_record.read(self.directory)["stages"].get(key(stage, instance))
        if entry is None or entry["status"] != PASSED:
            raise Unpassed(f"{key(stage, instance)} has not passed in {self.directory}")
        return self.directory / entry["directory"]

    def stage_env(self, discovered: Path) -> dict[str, str]:
        """Return the environment with discovery's configuration and derived variables."""
        config = discovered / "config"
        env = {
            **self.env,
            "NARWHAL_HOSTS": str(config / "hosts.local.json"),
            "NARWHAL_FLEET": str(config / "fleet.json"),
            "NARWHAL_LAUNCH_CONFIG": str(config / "engine-launch.local.json"),
        }
        return topology.overlay(env, read_environment(config / "deployment.env"))

    def layout(
        self, discovered: Path, rolled: Path, run_id: str
    ) -> tuple[dict[str, str], str, Path]:
        """Return the stage environment and the deployment and role files directories of every host.

        The result comes from the passed `discover` and `roles` attempts.
        """
        return self.stage_env(discovered), images.remote_dir(run_id), rolled / images.ROLES

    def package_of(self, context: StageContext) -> tuple[dict[str, str], str, Path]:
        """Return `layout` for a stage after `roles`.

        Every host's `roles` attempt writes every host's role files from the same inputs, so the
        first host's stand for all.
        """
        first = Topology(self).instances(HOST)[0]
        return self.layout(
            context.outputs("discover"), context.outputs("roles", first), context.run_id
        )

    def recorded_package(self) -> tuple[dict[str, str], str, Path]:
        first = Topology(self).instances(HOST)[0]
        return self.layout(self.recorded("discover"), self.recorded("roles", first), self.run_id())

    def _host_image(self, imaged: Path, host: Host) -> str:
        found = _json(imaged / images.EVIDENCE)
        return str(found["images"][release_manifest.HOST])

    def container(
        self,
        imaged: Path,
        remote_dir: str,
        host: Host,
        *,
        gpus: str | None = None,
        rdma: bool = False,
        pid_host: bool = False,
        writable: Sequence[str] = (),
        passed: Sequence[str] = (),
        staging: bool = False,
    ) -> Container:
        """Return how `host` runs a step in the host image its `images` attempt `imaged` found.

        The container holds the model and run directory of each of its engines at their paths, and
        the KV event root on an engine host. With `staging`, each model directory's parent is
        writable instead of the directory read-only, so the `model` stage can rename a staged tree
        into place.
        """
        paths: list[str] = []
        extra = list(writable)
        engines = [role for role in host.roles if role.startswith("engine-")]
        for role in engines:
            for field in ("MODEL_DIR", "RUN_DIR"):
                path = discovery.value(self.env, _node(role), field)
                if staging and field == "MODEL_DIR" and path:
                    parent = posixpath.dirname(path.rstrip("/")) or "/"
                    if parent not in extra:
                        extra.append(parent)
                elif path and path not in paths:
                    paths.append(path)
        return remote.Container(
            self._host_image(imaged, host),
            remote_dir,
            tuple(paths),
            tuple(extra),
            events=bool(engines),
            gpus=gpus,
            rdma=rdma,
            pid_host=pid_host,
            passed=tuple(passed),
        )

    def container_of(self, context: StageContext, host: Host, **options: Any) -> Container:
        """`container` for a stage after `images`."""
        imaged = context.outputs("images", host.id)
        return self.container(imaged, images.remote_dir(context.run_id), host, **options)

    def live_container(self, host: Host, **options: Any) -> Container:
        """`container` for a live check, from the recorded `images` attempt."""
        imaged = self.recorded("images", host.id)
        return self.container(imaged, images.remote_dir(self.run_id()), host, **options)

    def image_ssh(
        self, context: StageContext, env: Mapping[str, str] | None = None, **options: Any
    ) -> ImageShell:
        """Return an SSH runner of this stage whose scripts run in each host's host image."""
        return remote.ImageShell(
            self.ssh(context, env), lambda host: self.container_of(context, host, **options)
        )

    def live_image_ssh(self, **options: Any) -> ImageShell:
        return remote.ImageShell(self.live_ssh(), lambda host: self.live_container(host, **options))

    def fabric_plan(
        self, env: Mapping[str, str], remote_dir: str, roles: Path, groups: Path
    ) -> fabric.Fabric:
        cache = (str(roles), _digest(groups))
        if self._fabric is None or self._fabric[0] != cache:
            hosts = load_hosts(Path(env["NARWHAL_HOSTS"]), env)
            found = fabric.load(hosts, {"remote_dir": remote_dir}, roles, env, groups)
            self._fabric = (cache, found)
        return self._fabric[1]

    def recorded_fabric(self) -> fabric.Fabric:
        env, remote_dir, roles = self.recorded_package()
        groups = self.recorded("cache-groups") / cache_groups.EVIDENCE
        return self.fabric_plan(env, remote_dir, roles, groups)

    @staticmethod
    def remote(context: StageContext) -> str:
        """Return the attempt directory's counterpart in a host's deployment directory."""
        relative = context.directory.relative_to(context.run_directory)
        return f"runs/deploy/{context.run_id}/{relative}"

    def ssh(self, context: StageContext, env: Mapping[str, str] | None = None) -> SSH:
        return SSH(env or self.env, context.directory / "logs")

    def live_ssh(self, instance: str = "") -> SSH:
        """Return SSH for live checks, logging beside the stage directories it reads.

        The checks of one stage instance log under its own directory, since several instances'
        checks may run at once.
        """
        return SSH(self.env, self.directory / "live" / instance)

    def run_id(self) -> str:
        from . import run_record

        return str(run_record.read(self.directory)["run_id"])

    def role_env(self, package: Path, role: str) -> dict[str, str]:
        return read_environment(package / self.owner(role).id / f".env.{role}")

    def launch(self, context: StageContext, role: str) -> str:
        return str(context.product("launch", role)["directory"])

    def step(
        self,
        context: StageContext,
        host: Host,
        role: str | None,
        operation: str,
        command: str,
        *,
        returns: Mapping[str, str] | None = None,
        workdir: bool = True,
        on_failure: str = "",
        env: Mapping[str, str] | None = None,
        gpus: str | None = None,
        pid_host: bool = False,
    ) -> str:
        """Run one host step of this stage in the host image, in a fresh host directory."""
        remote_dir = images.remote_dir(context.run_id)
        return remote.run(
            self.ssh(context, env),
            remote.Step(
                host,
                context.stage,
                operation,
                remote_dir,
                role,
                command,
                self.remote(context) if workdir else None,
                returns,
                on_failure,
                self.container_of(context, host, gpus=gpus, pid_host=pid_host),
            ),
            context.directory,
        )

    # Stages up to the pulled images.

    def access(self, context: StageContext) -> None:
        host = self.host(context.instance)
        name = SSH(self.env, context.directory / "logs").run(
            host, "access", "management access", "hostname"
        )
        write_private(context.directory / "hostname.txt", (name + "\n").encode())

    def model_targets(self) -> list[tuple[Host, str]]:
        """Each engine host and model directory the `model` stage stages, once each."""
        targets: dict[tuple[str, str], Host] = {}
        for role in self.engines():
            host = self.owner(role)
            targets.setdefault((host.id, discovery.value(self.env, _node(role), "MODEL_DIR")), host)
        return [(host, directory) for (_, directory), host in targets.items()]

    def model(self, context: StageContext) -> Outcome:
        """Fetch the checkpoint once, on this workstation, and stage it on every engine host.

        The tree reaches each host as a tar stream on the SSH session's standard input, which
        `model_host` unpacks beside the model directory and renames into place once its digest
        matches. A `host:` source is copied on each host instead. The token never leaves this
        process: the host steps get the files, not the credential.
        """
        found = model_fetch.source(self.env)
        assert found is not None
        expected = discovery.expected_tree(self.env, _node(self.engines()[0]))
        tree: Path | None = None
        manifest: dict[str, Any] = {}
        if found.kind != model_fetch.HOST:
            token = self.env.get(found.token_env) if found.token_env else None
            cache = Path(self.env.get(model_fetch.CACHE_ENV) or model_fetch.DEFAULT_CACHE)
            tree, manifest = model_fetch.fetch(
                found, token, cache.resolve(), expected, announce=self.announce
            )
        login = self.ssh(context)
        sources = [found.location] if found.kind == model_fetch.HOST else []
        ssh = remote.ImageShell(
            login,
            lambda host: self.container_of(context, host, staging=True, writable=sources),
        )
        for host, directory in self.model_targets():
            # The parent must exist before the container binds it, or a staged tree would land
            # in the container and vanish with it.
            parent = posixpath.dirname(directory.rstrip("/")) or "/"
            login.run(
                host,
                context.stage,
                "create the model directory's parent",
                f"mkdir -p -- {shlex.quote(parent)}",
            )

        def stage(target: tuple[Host, str]) -> str:
            host, directory = target
            checked = json.loads(
                ssh.run(
                    host,
                    context.stage,
                    "check the staged checkpoint",
                    _MODEL_HOST,
                    feed=_sends(model_fetch.request("check", directory, expected)),
                )
            )
            if checked["status_sha256"] is not None:
                self.announce(f"model: {host.id} holds the checkpoint at {directory}")
                return str(checked["status_sha256"])
            if found.kind == model_fetch.HOST:
                head = model_fetch.request("copy", directory, expected, source=found.location)
                operation = "copy the checkpoint on the host"
            else:
                head = model_fetch.request("receive", directory, expected)
                operation = "stage the checkpoint"

            def feed(output: Any) -> None:
                output.write(head)
                if tree is not None:
                    model_fetch.send_tree(tree, manifest, output)

            staged = json.loads(ssh.run(host, context.stage, operation, _MODEL_HOST, feed=feed))
            self.announce(f"model: {host.id} {staged['action']} the checkpoint at {directory}")
            return str(staged["status_sha256"])

        hosts: dict[str, dict[str, str]] = {}
        for (host, directory), status in parallel(ssh, stage, self.model_targets(), 4):
            hosts.setdefault(host.id, {})[directory] = status
        staged = {"tree_sha256": expected, "hosts": hosts}
        _private(context.directory / "staged.json", staged)
        return Outcome({"staged_model": staged})

    def discover(self, context: StageContext) -> Outcome:
        config = context.directory / "config"
        config.mkdir(mode=0o700)
        env = {
            **self.env,
            "NARWHAL_HOSTS": str(config / "hosts.local.json"),
            "NARWHAL_FLEET": str(config / "fleet.json"),
            "NARWHAL_LAUNCH_CONFIG": str(config / "engine-launch.local.json"),
        }
        out = (context.directory / "discovery").resolve()
        discovery.discover(
            env,
            out,
            lambda login: remote.ImageShell(
                login, lambda host: self.container_of(context, host, gpus="auto")
            ),
        )
        return Outcome({"topology": topology.product(_json(out / "topology.json"))})

    def images(self, context: StageContext) -> Outcome:
        """Pull and check the release images this host runs.

        Every later host step runs in its host image, discovery's inspections included.
        """
        if self.release is None:
            raise ValueError(
                "the images stage needs the release manifest spec.release pins; run with "
                "--release-manifest FILE for a pre-release or air-gapped deploy"
            )
        host = self.host(context.instance)
        ssh = self.ssh(context)
        wanted = images.wanted(host, self.env, self.release)
        output = ssh.run(host, context.stage, "pull the release images", images.pull_script(wanted))
        platform, found = images.found_images(output)
        images.check(host, platform, found, wanted)
        pulled = {name: found[name] for name in sorted(wanted)}
        _private(
            context.directory / images.EVIDENCE,
            {
                "host": host.id,
                "release": self.release.version,
                "platform": platform,
                "references": {name: wanted[name].reference for name in sorted(wanted)},
                "images": pulled,
            },
        )
        self.announce(
            f"images: {host.id} holds {', '.join(pulled)} of release {self.release.version}"
        )
        return Outcome({"host_images": {"host": host.id, "images": pulled}})

    def roles(self, context: StageContext) -> None:
        """Write every host's role files from discovery's configuration, then copy this host's.

        The files are copied into its deployment directory.
        """
        env = self.stage_env(context.outputs("discover"))
        hosts = load_hosts(Path(env["NARWHAL_HOSTS"]), env)
        host = next(h for h in hosts if h.id == context.instance)
        roles = context.directory / images.ROLES
        images.write_roles(hosts, env, roles, env[RELEASE[1]])
        images.copy(
            self.ssh(context, env),
            host,
            roles / host.id,
            images.remote_dir(context.run_id),
            images.helper_names(env),
        )

    # Engine stages.

    def engine_inspect(self, context: StageContext) -> None:
        role = context.instance
        work = self.remote(context)
        self._release_role(context, role)
        self.step(
            context,
            self.owner(role),
            role,
            "inspect the engine host",
            f"narwhal-engine inspect-host --out {shlex.quote(work + '/inspection')}",
            returns={"inspection/": f"{work}/inspection"},
            gpus=self._accelerators(context, role),
        )

    def _accelerators(self, context: StageContext, role: str) -> str:
        """Return the accelerators `role`'s inspection sees.

        The value is `rocm` for an engine that selects GPUs through ROCR_VISIBLE_DEVICES, else
        `cuda`.
        """
        _, _, roles = self.package_of(context)
        launch = _json(roles / self.owner(role).id / f"engine-launch.{role}.json")
        return "rocm" if launch.get("gpu_visibility_env") == "ROCR_VISIBLE_DEVICES" else "cuda"

    def _release_role(self, context: StageContext, role: str) -> None:
        """Stop this run's sidecar and engine of `role`, which hold the ports inspection checks.

        A rerun of `engine-inspect` reruns the engine's start too, which would replace both.
        Each is stopped only while its recorded identity still matches.
        """
        from . import run_record

        stages = run_record.read(self.directory)["stages"]
        ssh = self.ssh(context)
        # Each process stops on the host its record names, which an engine moved to another
        # host has left, while the inventory still holds that host.
        known = {host.id: host for host in self.hosts()}

        def recorded_host(process: Mapping[str, Any]) -> Host:
            return known.get(str(process.get("host")), self.owner(role))

        for process in (stages.get(key("sidecar-start", role)) or {}).get("processes", []):
            host = recorded_host(process)
            units = self.supervisor(ssh, host, context.stage, context.run_id)
            with contextlib.suppress(supervision.IdentityMismatch):
                if units.stop(supervision.identity_from_record(process)):  # type: ignore[arg-type]
                    self.announce(f"{role}: stopped this run's sidecar for the inspection")
        for process in (stages.get(key("engine-start", role)) or {}).get("processes", []):
            host = recorded_host(process)
            if self._remove_container(ssh, host, context.stage, process, role) is not None:
                self.announce(f"{role}: removed this run's engine container for the inspection")

    def engine_prepare(self, context: StageContext) -> Outcome:
        role = context.instance
        launch = f"{self.remote(context)}/launch"
        self.step(
            context,
            self.owner(role),
            role,
            "prepare the launch plan",
            f"narwhal-engine prepare --out {shlex.quote(launch)}",
            returns={"launch.json": f"{launch}/launch.json"},
        )
        return Outcome(
            {
                "launch": {
                    "host": self.owner(role).id,
                    "directory": launch,
                    "plan_sha256": _digest(context.directory / "launch.json"),
                }
            }
        )

    def engine_check(self, context: StageContext) -> None:
        role = context.instance
        launch = self.launch(context, role)
        self.step(
            context,
            self.owner(role),
            role,
            "check the image and plan",
            f"narwhal-engine check --run {shlex.quote(launch)}",
            returns={
                "checked.json": f"{launch}/checked.json",
                "image-check.log": f"{launch}/image-check.log",
            },
        )

    def engine_start(self, context: StageContext) -> Outcome:
        role = context.instance
        host = self.owner(role)
        launch = shlex.quote(self.launch(context, role))
        env, _, _ = self.package_of(context)
        ready = int(stage_limit(env, "engine-start")) - START_MARGIN_SECONDS
        if ready < 1:
            raise ValueError(
                f"the engine-start stage limit leaves no time for readiness; raise it above "
                f"{START_MARGIN_SECONDS} seconds"
            )
        self._spent_launch(context, host, launch)
        self._stop_previous_engine(context, host)
        work = self.remote(context)
        command = (
            f"narwhal-engine start --run {launch} --ready-seconds {ready} --replace-unrecorded"
        )
        # The kept output has the engine's credentials redacted on the host.
        cleanup = (
            f"if test -e {launch}/container.id; then cid=$(cat {launch}/container.id); "
            f"narwhal-engine logs --run {launch} > {shlex.quote(work)}/engine.log 2>&1 || true; "
            f'docker rm --force "$cid" > /dev/null 2>&1 || true; fi'
        )
        self.step(
            context,
            host,
            role,
            "start the engine and wait for its health endpoint",
            command,
            returns={
                "container.id": f"{self.launch(context, role)}/container.id",
                "container-start.json": f"{self.launch(context, role)}/container-start.json",
                "engine.log": f"{work}/engine.log",
            },
            on_failure=cleanup,
        )
        record = _json(context.directory / "container-start.json")
        identity = {
            "host": host.id,
            "container_id": record["container_id"],
            "started_at": record["started_at"],
        }
        return Outcome({"engine_identity": identity}, ({"name": role, **identity},))

    def _spent_launch(self, context: StageContext, host: Host, launch: str) -> None:
        """Refuse a launch directory that already started a recorded engine, before stopping any.

        A launch directory starts one recorded engine, so `engine-prepare` writes a fresh directory
        first. A start that this run never recorded, because it was interrupted, spends nothing:
        `narwhal-engine start --replace-unrecorded` removes its container and starts again from the
        same checked plan. The directory counts as spent only when a later stage holds evidence of
        that container.
        """
        names = " ".join(USED_RECORDS)
        output = self.ssh(context).run(
            host,
            context.stage,
            "read the launch directory's container",
            f"cd {shlex.quote(images.remote_dir(context.run_id))} && "
            f'printf "container %s\\n" "$(cat {launch}/container.id 2> /dev/null)" && '
            f"for name in {names}; do test -e {launch}/$name && echo used $name; done; true",
        )
        lines = output.splitlines()
        cid = lines[0].removeprefix("container").strip() if lines else ""
        used = [line.split(" ", 1)[1] for line in lines[1:] if line.startswith("used ")]
        previous = (context.previous or {}).get("products", {}).get("engine_identity") or {}
        if cid and previous.get("container_id") == cid:
            raise Spent("launch", context.instance, f"it already started container {cid}")
        if not used:
            return
        if cid:
            self.ssh(context).run(
                host,
                context.stage,
                "remove the container an unrecorded start left",
                f"docker rm --force {shlex.quote(cid)} > /dev/null 2>&1 || true",
            )
        raise Spent("launch", context.instance, f"it holds {used[0]} from an earlier engine")

    def _stop_previous_engine(self, context: StageContext, host: Host) -> None:
        """Remove the engine container that an earlier attempt of this stage started.

        The container goes whatever its state. Docker may have restarted it in place with the same
        ID and a new start, and the container would hold the engine's port and GPUs.
        """
        previous = (context.previous or {}).get("products", {}).get("engine_identity")
        if not previous:
            return
        state = self._remove_container(
            self.ssh(context), host, context.stage, previous, "earlier engine"
        )
        if state is not None:
            self.announce(
                f"{context.instance}: removed the engine container of the earlier start ({state})"
            )

    @staticmethod
    def _remove_container(
        ssh: SSH, host: Host, stage: str, identity: Mapping[str, Any], name: str
    ) -> str | None:
        """Remove this run's recorded container while it exists.

        Return the state it was in, `running` or `stopped`, or None when it is gone. The container
        ID is the run's own, so a container that started again under it goes too.
        """
        cid = shlex.quote(identity["container_id"])
        output = ssh.run(
            host,
            stage,
            f"remove the {name} container",
            f"state=$(docker inspect --format '{{{{.State.Running}}}}' {cid} 2> /dev/null) || "
            f"{{ echo gone; exit 0; }}; docker rm --force {cid} > /dev/null && "
            f'{{ test "$state" = true && echo running || echo stopped; }}',
        )
        return None if output.strip() in ("", "gone") else output.strip()

    @staticmethod
    def _container_state(ssh: SSH, host: Host, stage: str, identity: Mapping[str, Any]) -> Any:
        """Return the recorded container identity while that container runs from the same start."""
        output = ssh.run(
            host,
            stage,
            "read the engine container",
            "docker inspect --format '{{.State.Running}} {{.State.StartedAt}}' "
            f"{shlex.quote(identity['container_id'])} 2> /dev/null || echo 'gone'",
        )
        return identity if output == f"true {identity['started_at']}" else None

    def engine_probe(self, context: StageContext) -> None:
        role = context.instance
        launch = shlex.quote(self.launch(context, role))
        work = self.remote(context)
        self.step(
            context,
            self.owner(role),
            role,
            "probe the live engine",
            f"narwhal-engine probe --run {launch} --out {shlex.quote(work + '/probe')}",
            returns={"probe/": f"{work}/probe"},
        )

    def cache_capture(self, context: StageContext) -> Outcome:
        role = context.instance
        launch = self.launch(context, role)
        self.step(
            context,
            self.owner(role),
            role,
            "capture the live cache layout",
            f"narwhal-engine capture-cache --run {shlex.quote(launch)}",
            returns={"cache-layout.json": f"{launch}/cache-layout.json"},
            workdir=False,
        )
        layout = context.directory / "cache-layout.json"
        return Outcome({"cache_geometry": cache_groups.geometry_digest(layout)})

    def transfer_measure(self, context: StageContext) -> Outcome:
        env, remote_dir, package = self.package_of(context)
        hosts = load_hosts(Path(env["NARWHAL_HOSTS"]), env)
        location = {"remote_dir": remote_dir}
        engines, peers, prompt = fabric.measure_handoffs(hosts, location, package, env)
        role = context.instance
        digest = fabric.measure_transfer(
            engines[role],
            engines[peers[role]],
            cast(SSH, self.image_ssh(context, env)),
            remote_dir,
            prompt,
            context.directory / "transfer",
        )
        return Outcome({"handoff_geometry": digest})

    def cache_groups(self, context: StageContext) -> None:
        env, _, package = self.package_of(context)
        backend = launcher(env.get("NARWHAL_ENGINE_BACKEND"))
        layouts, transfers = {}, {}
        for role in self.engines():
            if cache_capture(backend) is not None:
                layouts[role] = context.outputs("cache-capture", role) / "cache-layout.json"
            if transfer_measurement(backend) is not None:
                transfers[role] = (
                    context.outputs("transfer-measure", role) / "transfer" / "transfer.json"
                )
        cache_groups.derive(
            Path(env["NARWHAL_LAUNCH_CONFIG"]), layouts, transfers, package, context.directory
        )

    def _fabric_of(self, context: StageContext) -> tuple[fabric.Fabric, dict[str, str]]:
        env, remote_dir, package = self.package_of(context)
        groups = context.outputs("cache-groups") / cache_groups.EVIDENCE
        return self.fabric_plan(env, remote_dir, package, groups), env

    def fabric_budget(self, context: StageContext) -> None:
        plan, env = self._fabric_of(context)
        group = next(group for group in plan.groups if group.name == context.instance)
        shell = self.image_ssh(context, env)
        fabric.group_budget(plan, cast(SSH, shell), group, context.directory / "budget")

    def fabric_edge(self, context: StageContext) -> Outcome:
        plan, env = self._fabric_of(context)
        edge = next(edge for edge in plan.edges() if edge.name == context.instance)
        budgets = {
            role: context.outputs("fabric-budget", plan.group(role).name) / "budget" / "budget.json"
            for role in plan.engines
        }
        retained = None
        if context.previous is not None:
            earlier = self.directory / context.previous["directory"] / "edge"
            retained = earlier if earlier.is_dir() else None
        # The samples run their tools in the host image, with the hosts' verbs devices.
        shell = self.image_ssh(context, env, rdma=True)
        results = fabric.qualify_edge(
            plan, cast(SSH, shell), edge, budgets, context.directory / "edge", retained
        )
        # The routers export each edge's measured bandwidth against its budget from these.
        _private(context.directory / deployment_status.EDGE_RESULTS, results)
        return Outcome({"link": {result["sample"]: result["link_sha256"] for result in results}})

    # Attestation.

    def fleet_inventory(self, context: StageContext) -> None:
        """Check that the router's fleet names every engine and resolves each of its URLs."""
        env, remote_dir, package = self.package_of(context)
        host = self.host(context.instance)
        fleet_path = package / host.id / "fleet.local.json"
        fleet = _json(fleet_path)
        router = read_environment(package / host.id / f".env.{self.router_role(host.id)}")
        problems = []
        engines = {f"n{_node(role)}" for role in self.engines()}
        listed = {engine["iid"] for engine in fleet["engines"]}
        if listed != engines:
            problems.append(
                f"the fleet lists engines {sorted(listed)}, and the launch records "
                f"{sorted(engines)}"
            )
        for engine in fleet["engines"]:
            for field in ("url", "attestation_url"):
                reference = re.fullmatch(r"\$\{([^}]+)\}", engine.get(field, ""))
                if reference and not router.get(reference[1]):
                    problems.append(
                        f"{engine['iid']} {field} {reference[1]} is unset in .env.router"
                    )
        installed = (
            SSH(env, context.directory / "logs")
            .run(
                host,
                context.stage,
                "read the installed fleet",
                f"cd {shlex.quote(remote_dir)} && sha256sum runs/deployment/fleet.json",
            )
            .split()[0]
        )
        if installed != _digest(fleet_path):
            problems.append(
                "runs/deployment/fleet.json on the router host differs from the one the images "
                "stage copied; restore it, or run images again"
            )
        if problems:
            raise ValueError("; ".join(problems))
        _private(
            context.directory / "inventory.json",
            {
                "engines": sorted(listed),
                "model": fleet["model"],
                "roles": {engine["iid"]: engine.get("role") for engine in fleet["engines"]},
                "fleet_sha256": installed,
            },
        )

    def attest_capture(self, context: StageContext) -> Outcome:
        role = context.instance
        launch = self.launch(context, role)
        quoted = shlex.quote(launch)
        argument = ""
        if (layout := self._representative_layout(context, role)) is not None:
            argument = f" --representative-layout {shlex.quote(layout)}"
        cli = "python -m narwhal.deployment.attestation_contract.cli"
        # A capture published before this run recorded it stands for this launch directory.
        command = f"{{ test -e {quoted}/{PUBLISHED} || {cli} capture --run {quoted}{argument}; }}"
        published = f'"$(python -c {shlex.quote(_PUBLISHED_ATTEMPT)} {quoted})"'
        self.step(
            context,
            self.owner(role),
            role,
            "capture the attestation",
            command,
            returns={PUBLISHED: f"{launch}/{PUBLISHED}"},
            workdir=False,
        )
        self.step(
            context,
            self.owner(role),
            role,
            "read the published attestation",
            _or_fail(
                f"cp -R {published} {shlex.quote(self.remote(context))}/attestation",
                f"cannot copy the published attestation of {launch}",
            ),
            returns={"attestation/": f"{self.remote(context)}/attestation"},
        )
        document = AttestationDocument.load(
            context.directory / "attestation" / "engine-attestation.json"
        )
        if document.launch is None:
            raise ValueError(f"{role}: the attestation holds no launch evidence")
        contract = document.contract.fields()
        return Outcome(
            {"binding": launch_digest(contract, document.launch), "engine_contract": contract}
        )

    def _representative_layout(self, context: StageContext, role: str) -> str | None:
        groups = _json(context.outputs("cache-groups") / cache_groups.EVIDENCE)["groups"]
        group = next(group for group in groups if role in group["roles"])
        representative = group["representative"]
        if representative == role:
            return None
        try:
            source = context.outputs("cache-capture", representative) / "cache-layout.json"
        except KeyError:
            return None
        names = {rank.get("kv_cache_layout") for rank in _json(source)["ranks"]}
        names.discard(None)
        if len(names) != 1:
            return None
        return str(names.pop())

    def supervisor(self, ssh: SSH, host: Host, stage: str, run_id: str) -> supervision.Containers:
        return supervision.Containers(run_id, remote.SSHRunner(ssh, host, stage))

    @staticmethod
    def home(ssh: SSH, host: Host, stage: str) -> str:
        return ssh.run(host, stage, "home directory", "cd && pwd")

    def _supervise(
        self,
        context: StageContext,
        host: Host,
        name: str,
        argv: Sequence[str],
        environment: Mapping[str, str],
        checks: Sequence[tuple[str, int]],
        stop_timeout_s: int = supervision.STOP_GRACE_SECONDS,
    ) -> supervision.DockerContainer:
        """Start `name` as a supervised container in place of the earlier attempt's.

        The call waits for the new container's routes. Every host command the start needs runs
        first. The earlier container stops in the same command that starts the new one, so a running
        process is down only while it stops and its replacement starts. For the witness, that time
        is well inside a lease holder's deadline. `stop_timeout_s` is the container's stop timeout.
        """
        env, remote_dir, _ = self.package_of(context)
        ssh = self.ssh(context, env)
        units = self.supervisor(ssh, host, context.stage, context.run_id)
        home = self.home(ssh, host, context.stage)
        root = f"{home}/{remote_dir}"
        work = f"{root}/{self.remote(context)}"
        ssh.run(
            host, context.stage, "create the attempt directory", f"mkdir -p {shlex.quote(work)}"
        )
        # The container reads its environment from a private file that the start removes once
        # `docker run` has read it.
        container = self.container_of(context, host)
        environment_file = f"{work}/{name}.env"
        command = remote.supervised_argv(
            container,
            units.name(name),
            context.run_id,
            tuple(part.replace("{root}", root) for part in argv),
            home,
            environment_file,
            stop_timeout_s,
        )
        spec = supervision.ProcessSpec(
            name,
            command,
            Path(root),
            Path(f"{work}/{name}.log"),
            dict(environment),
            stop_timeout_s,
        )
        # The container name carries the run ID, so the container this replaces is this run's:
        # the earlier attempt's, or one it started before it recorded it.
        started = units.start(spec, environment_file=environment_file)
        try:
            shell = self.image_ssh(context, env)
            for url, seconds in checks:
                self._wait(shell, host, context.stage, url, seconds, remote_dir)
        except BaseException as error:
            with contextlib.suppress(supervision.SupervisionError, OSError, ValueError):
                units.stop(started)
            error.add_note(f"{name} output on {host.id}: docker logs {units.name(name)}")
            raise
        return started

    def _stop_moved(self, context: StageContext, ssh: SSH, owner: Host) -> None:
        """Stop what an earlier attempt of this stage started on another host than `owner`.

        The fleet file moved the process there, so this attempt starts it on `owner` and its
        record names `owner` alone: nothing else would stop the one the earlier attempt left,
        which keeps its port and, for a witness, a second lease. A host the fleet no longer
        names is out of reach. The record holds no destination for it, so the stage says how to
        stop the process there by hand, as `plan` does.
        """
        hosts = {host.id: host for host in self.hosts()}
        for record in (context.previous or {}).get("processes", []):
            earlier = hosts.get(str(record.get("host", "")))
            if earlier is None:
                self.announce(f"{context.stage}: {stranded_note(record, context.run_id)}")
                continue
            if earlier.id == owner.id:
                continue
            self._stop_recorded(
                context, ssh, earlier, record, f"which the fleet moved to {owner.id}"
            )

    def _stop_recorded(
        self, context: StageContext, ssh: SSH, host: Host, record: Mapping[str, Any], why: str
    ) -> None:
        """Stop the process `record` names on `host`.

        A supervised container stops by its identity and its name, which carries the run ID.
        HAProxy stops by its recorded container.
        """
        name = str(record["name"])
        if "kind" in record:
            units = self.supervisor(ssh, host, context.stage, context.run_id)
            stopped = False
            with contextlib.suppress(supervision.IdentityMismatch):
                stopped = units.stop(supervision.identity_from_record(record))  # type: ignore[arg-type]
            stopped = units.discard(name) or stopped
        else:
            stopped = self._remove_container(ssh, host, context.stage, record, name) is not None
        if stopped:
            self.announce(f"{context.stage}: stopped the {name} on {host.id}, {why}")

    def _stop_former_routers(self, context: StageContext, ssh: SSH) -> None:
        """Stop the router an earlier pass started on a host that is no longer a router host.

        A router's instance is its host, so a router role that moved, or a router the fleet
        dropped, leaves the earlier instance's router running, still a member of the pair's lease.
        No stage runs for that instance again, so the primary's start stops it first and drops the
        instance's stages from the record. A fleet that drops the pair also drops its load balancer
        and witness, which stop the same way. A process on a host the fleet file no longer names is
        out of reach, so its record stays for `plan` and `down` to name.
        """
        from . import run_record

        routers = {
            host.id for host in self.hosts() if any(role in ROUTER_ROLES for role in host.roles)
        }
        paired_now = paired(self.env)
        left: dict[str, list[tuple[str, str]]] = {}
        processes: dict[str, list[Mapping[str, Any]]] = {}
        for entry in run_record.read(self.directory)["stages"].values():
            if entry["scope"] == ROUTER and entry["instance"] not in routers:
                group = f"router {entry['instance']}"
            elif entry["stage"] in ("load-balancer", "witness-start") and not paired_now:
                group = entry["stage"]
            else:
                continue
            left.setdefault(group, []).append((entry["stage"], entry["instance"]))
            if entry["stage"] in (context.stage, "load-balancer", "witness-start"):
                processes.setdefault(group, []).extend(entry.get("processes", []))
        hosts = {host.id: host for host in self.hosts()}
        # The load balancer first, so it sends nothing to a router that stops.
        for group in sorted(left, key=lambda name: name != "load-balancer"):
            reached = True
            for record in processes.get(group, []):
                host = hosts.get(str(record.get("host", "")))
                if host is None:
                    reached = False
                    continue
                why = (
                    "which is no longer a router host"
                    if group.startswith("router")
                    else "which the fleet no longer runs"
                )
                self._stop_recorded(context, ssh, host, record, why)
            if reached:
                for stage, instance in left[group]:
                    context.forget(stage, instance)

    @staticmethod
    def _stop_earlier(context: StageContext, units: supervision.Containers, name: str) -> bool:
        """Stop the container `name` that an earlier attempt of this stage started.

        Return whether one ran.
        """
        stopped = False
        for record in (context.previous or {}).get("processes", []):
            if record.get("name") == name:
                with contextlib.suppress(supervision.IdentityMismatch):
                    stopped |= units.stop(supervision.identity_from_record(record))  # type: ignore[arg-type]
        # The container name carries the run ID, so a container of this name that no record
        # names is one an earlier attempt of this run started before it recorded it.
        return units.discard(name) or stopped

    @staticmethod
    def _holds(lease: Mapping[str, Any], host: Host) -> bool:
        """Whether the lease names this host's router, whose router ID is the host ID."""
        return str(lease.get("holder") or "").split(":", 1)[0] == host.id

    @staticmethod
    def _wait(
        shell: ImageShell, host: Host, stage: str, url: str, seconds: int, remote_dir: str
    ) -> None:
        """Wait on `host` for `url` to answer HTTP 200."""
        shell.run(host, stage, f"wait for {url}", _host_http(remote_dir, "wait", url, str(seconds)))

    def sidecar_start(self, context: StageContext) -> Outcome:
        role = context.instance
        host = self.owner(role)
        _, _, package = self.package_of(context)
        environment = self.role_env(package, role)
        url = environment.get(f"NARWHAL_NODE_{_node(role)}_ATTESTATION_URL", "")
        if not url:
            raise ValueError(f"{role}: its role environment names no attestation URL")
        launch = self.launch(context, role)
        started = self._supervise(
            context,
            host,
            f"sidecar-{_node(role)}",
            (
                "python",
                "-m",
                "narwhal.deployment.attestation_contract.cli",
                "serve",
                "--run",
                "{root}/" + launch,
            ),
            environment,
            [(url, HEALTH_SECONDS)],
        )
        identity = {"host": host.id, **started.record()}
        return Outcome(
            {"sidecar_identity": identity}, ({"name": f"sidecar-{_node(role)}", **identity},)
        )

    def sidecar_verify(self, context: StageContext) -> None:
        role = context.instance
        launch = shlex.quote(self.launch(context, role))
        work = shlex.quote(self.remote(context))
        cli = "python -m narwhal.deployment.attestation_contract.cli"
        self.step(
            context,
            self.owner(role),
            role,
            "verify the sidecar against the live engine",
            f"{{ {cli} verify --run {launch} && "
            + _or_fail(
                f'cp -R "$(ls -dt {launch}/attestation-check-* | head -n 1)" {work}/check',
                "cannot copy the sidecar's verification evidence",
            )
            + "; }",
            returns={"check/": f"{self.remote(context)}/check"},
        )

    # Router stages.

    def _router_step(
        self,
        context: StageContext,
        operation: str,
        command: str,
        upload: Mapping[str, Path] | None = None,
        host_id: str | None = None,
    ) -> None:
        env, remote_dir, _ = self.package_of(context)
        host = self.host(host_id or context.instance)
        work = self.remote(context)
        ssh = self.ssh(context, env)
        ssh.run(
            host,
            context.stage,
            "create the attempt directory",
            f"cd {shlex.quote(remote_dir)} && mkdir -p {shlex.quote(work)}",
        )
        for name, source in (upload or {}).items():
            remote.upload(ssh, host, context.stage, source, f"{remote_dir}/{work}/{name}")
        self.step(
            context,
            host,
            self.router_role(host.id),
            operation,
            command,
            returns={"host/": work},
            workdir=False,
            env=env,
        )

    def finalize_fleet(self, context: StageContext) -> None:
        work = shlex.quote(self.remote(context))
        self._router_step(
            context,
            "finalize the fleet contract",
            "{ "
            + _or_fail(
                f"install -m 600 runs/deployment/fleet.json {work}/fleet.json",
                "cannot copy runs/deployment/fleet.json into the attempt directory",
            )
            + " && python -m narwhal.deployment.attestation_contract.cli finalize-fleet "
            f"--fleet {work}/fleet.json; }}",
        )

    def profile(self, context: StageContext) -> None:
        values = settings(self.env)
        # Profiling and calibration run once, from the primary router's host.
        fleet = _json(context.outputs("finalize-fleet", self.primary()) / "host" / "fleet.json")
        work = self.remote(context)
        fleet["profiles"]["path"] = f"{work}/profiles.json"
        draft = context.directory / "fleet.json"
        _private(draft, fleet)
        args = [
            "narwhal-profile",
            "--fleet",
            f"{work}/fleet.json",
            "--limits",
            "runs/deployment/profiling-limits.json",
            "--prefill-lens",
            values.prefill_lens,
            "--decode-input-lens",
            values.decode_input_lens,
            "--warmup-requests",
            str(values.warmup_requests),
        ]
        if values.decode_concurrency:
            args += ["--decode-concurrency", values.decode_concurrency]
        env, _, _ = self.package_of(context)
        if transfer_measurement(launcher(env.get("NARWHAL_ENGINE_BACKEND"))) is not None:
            # The sweep switches each engine's peer; no router serves the engines yet.
            args.append("--no-router")
        self._router_step(
            context,
            "profile the idle engines",
            shlex.join(args),
            {"fleet.json": draft},
            self.primary(),
        )

    def calibrate(self, context: StageContext) -> None:
        values = settings(self.env)
        source = context.outputs("profile") / "host" / "fleet.json"
        work = self.remote(context)
        self._router_step(
            context,
            "calibrate the first-token deadline",
            shlex.join(
                [
                    "narwhal-check",
                    "--fleet",
                    f"{work}/fleet.json",
                    "--calibrate-first-token",
                    "--input-tokens",
                    values.input_tokens,
                    "--samples",
                    str(values.samples),
                    "--observation-timeout-s",
                    f"{values.observation_timeout_s:g}",
                    "--calibration-out",
                    f"{work}/first-token-calibration.json",
                ]
            ),
            {"fleet.json": source},
            self.primary(),
        )

    def fleet_limits(self, context: StageContext) -> None:
        """Write the SLO targets, deadline and calibration into every router's fleet file.

        A fleet that sets no SLO targets gets them from preflight's own figures, as
        `feasibility.slo_targets` derives them, with the figures kept in `SLO_EVIDENCE`.
        """
        values = settings(self.env)
        env, remote_dir, _ = self.package_of(context)
        routers = Topology(self).instances(ROUTER)
        profiled = context.outputs("profile") / "host"
        calibrated = context.outputs("calibrate") / "host"
        artifact = _json(calibrated / "first-token-calibration.json")
        candidate = artifact.get("candidate_deadline_s")
        if not isinstance(candidate, (int, float)) or not math.isfinite(candidate):
            raise ValueError("the first-token calibration names no candidate deadline")
        work = self.remote(context)
        fleet = _json(calibrated / "fleet.json")
        engine = fleet.setdefault("engine", {})
        engine["first_token_timeout_s"] = round(candidate + values.margin_s, 6)
        targets = limits_slo(values, fleet, artifact, profiled / "profiles.json", context)
        engine["first_token_calibration_path"] = f"{work}/first-token-calibration.json"
        fleet["profiles"]["path"] = f"{work}/profiles.json"
        router_settings.merge(fleet, router_settings.read(self.env))
        fleet.setdefault("recovery", {})["state_path"] = f"{work}/router-state.json"
        _private(context.directory / "fleet.json", fleet)
        copies = {
            "first-token-calibration.json": calibrated / "first-token-calibration.json",
            "profiles.json": profiled / "profiles.json",
            "profiles.samples.json": profiled / "profiles.samples.json",
        }
        for name, source in copies.items():
            write_private(context.directory / name, source.read_bytes())
        ssh = self.ssh(context, env)
        for router in routers:
            host = self.host(router)
            for name in ("fleet.json", *copies):
                remote.upload(
                    ssh,
                    host,
                    context.stage,
                    context.directory / name,
                    f"{remote_dir}/{work}/{name}",
                )
        self.announce(
            f"fleet-limits: first-token deadline {engine['first_token_timeout_s']}s from the "
            f"calibrated candidate {candidate}s; {targets.text()}"
        )

    def _limits(self, context: StageContext) -> str:
        """Return the host path of the fleet file that fleet-limits wrote."""
        relative = context.outputs("fleet-limits").relative_to(context.run_directory)
        return f"runs/deploy/{context.run_id}/{relative}/fleet.json"

    def preflight(self, context: StageContext) -> None:
        work = self.remote(context)
        self._router_step(
            context,
            "run preflight",
            shlex.join(
                [
                    "narwhal-check",
                    "--fleet",
                    self._limits(context),
                    "--evidence-out",
                    f"{work}/preflight-evidence.json",
                ]
            ),
        )

    def witness_start(self, context: StageContext) -> Outcome:
        """Start `narwhal-witness` on its host as a supervised container.

        Then check that both router hosts read the lease through it with the control token.
        """
        routers = pair(self.env)
        host = self.owner("witness")
        env, remote_dir, package = self.package_of(context)
        ssh = self.image_ssh(context, env)
        self._stop_moved(context, self.ssh(context, env), host)
        address = urlsplit(routers.witness_url)
        argv = [
            "narwhal-witness",
            "--state",
            "{root}/" + WITNESS_STATE,
            "--host",
            str(address.hostname),
            "--port",
            str(address.port),
        ]
        started = self._supervise(
            context,
            host,
            "witness",
            argv,
            self.role_env(package, "witness"),
            [(routers.witness_url + "/health", HEALTH_SECONDS)],
        )
        evidence: dict[str, Any] = {"witness_url": routers.witness_url, "reads": {}}
        for role in ROUTER_ROLES:
            reader = self.owner(role)
            script = _host_http(remote_dir, "witness", routers.witness_url, role=role)
            try:
                read = ssh.run(reader, context.stage, "read the witness lease", script)
            except RemoteError as error:
                _private(context.directory / "witness.json", evidence)
                raise CheckFailed(
                    f"{reader.id} cannot read the lease at {routers.witness_url}: {error}; let "
                    f"both router hosts reach the witness port on {host.id}, as in "
                    + recovery_url("deploy/07-Serve-and-Measure.md#starting-the-lease-witness")
                ) from error
            evidence["reads"][reader.id] = json.loads(read)
        _private(context.directory / "witness.json", evidence)
        state = evidence["reads"][self.primary()]
        self.announce(
            f"witness-start: {host.id}'s witness answers both router hosts; the lease is at "
            f"epoch {state['epoch']}"
            + (
                f", and the witness, started without its state file, grants no lease for another "
                f"{state['hold_s']:.0f}s of its {DEFAULT_MAX_TTL_S:g}s hold"
                if state["hold_s"] > 0
                else ""
            )
        )
        identity = {"host": host.id, **started.record()}
        return Outcome({"witness_identity": identity}, ({"name": "witness", **identity},))

    def router_start(self, context: StageContext) -> Outcome:
        """Start this host's router of the pair, the primary first, then its standby.

        The primary starts with `--first-start-primary` when no router has held the lease, or when
        the lease expired too long ago for a standby to take it over. Otherwise it starts as the
        standby of its peer. Before the primary starts, the stage waits out a lease that expired so
        recently that a standby may take it over, and never removes a lease. A standby with other
        lease options than the primary's stops before the primary starts, and starts again after it.
        """
        values = settings(self.env)
        host = self.host(context.instance)
        primary = self.router_role(host.id) == "router"
        url = self.router_url(host.id)
        env, remote_dir, package = self.package_of(context)
        ssh = self.ssh(context, env)
        units = self.supervisor(ssh, host, context.stage, context.run_id)
        if primary:
            self._stop_former_routers(context, ssh)
        if not paired(self.env):
            return self._single_router(context, host, units, values, url)
        routers = pair(self.env)
        peer = self.router_url(self.owner("standby-router" if primary else "router").id)
        lease_options = ["--lease-url", routers.witness_url]
        fleet = context.outputs("fleet-limits") / "fleet.json"
        engines = {role: context.product("engine_identity", role) for role in self.engines()}
        # What the router's command line takes from the router pair settings.
        unit_settings = {"url": url, "standby_of": peer, "lease": lease_options}
        state = {"fleet_sha256": _digest(fleet), "engines": engines, "settings": unit_settings}
        if primary:
            self._stop_other_lease_standby(context, ssh, lease_options)
        previous = context.previous
        if previous is not None and previous["status"] == PASSED:
            kept = self._readmit(context, host, units, previous, state, url, peer)
            if kept is not None:
                self._measure(context, host, env, remote_dir, (url, peer), values)
                return kept
        lease = self._lease_state(context, ssh, host, remote_dir, routers)
        # The live holder may be this host's router from an earlier attempt, such as one that
        # claimed the lease and then failed its overhead check. Its replacement would shadow it and
        # take its place, so no router would hold the lease. Stop it first. Its lease then ages out
        # below, as any stopped primary's does, unless the standby takes it over.
        stopped_own = False
        own = primary and lease["live"] and self._holds(lease, host)
        if own and self._stop_earlier(context, units, "router"):
            self.announce(
                f"router-start: {host.id}'s router of the earlier attempt holds the lease; "
                "stopped it so its lease can age out"
            )
            stopped_own = True
            lease = self._lease_state(context, ssh, host, remote_dir, routers)
        if primary and (hold := float(lease.get("hold_s") or 0)) > 0:
            # A witness that started without its state grants no lease at first, so a primary that
            # starts then starts as the standby. `hold` is what remains of its hold.
            self.announce(
                f"router-start: the witness, started without its state file, grants no lease "
                f"for another {hold:.0f}s of its {DEFAULT_MAX_TTL_S:g}s hold; {host.id}'s router "
                "starts then"
            )
            _pause(hold)
            lease = self._lease_state(context, ssh, host, remote_dir, routers)
        for _ in range(3):
            if not primary or lease.get("holder") is None:
                break
            if lease["live"] and not (stopped_own and self._holds(lease, host)):
                break
            # A standby may take over a lease that expired this recently, so the primary would start
            # as its standby. Once no standby can, the primary claims the lease. A lease that this
            # host's stopped router holds counts from its expiry.
            expired = lease["now"] - lease["expires_at"]
            wait = MAX_HANDOFF_AGE_S + DEFAULT_SAFETY_MARGIN_S - expired
            if wait <= 0:
                break
            self.announce(
                f"router-start: the lease expired {expired:.0f}s ago and a standby may still "
                f"take it over; {host.id}'s router starts in {wait:.0f}s"
            )
            _pause(wait)
            lease = self._lease_state(context, ssh, host, remote_dir, routers)
        address = urlsplit(url)
        argv = [
            "narwhal-serve",
            "--fleet",
            "{root}/" + self._limits(context),
            "--host",
            str(address.hostname),
            "--port",
            str(address.port),
            "--journal",
            "{root}/" + self.remote(context) + "/journal.jsonl",
            *lease_options,
            "--router-id",
            host.id,
            "--standby-of",
            peer,
            "--deployment-status",
            "{root}/" + deployment_status.HOST_PATH,
        ]
        if primary:
            argv.append("--first-start-primary")
        started = self._supervise(
            context,
            host,
            "router",
            argv,
            self.role_env(package, self.router_role(host.id)),
            [(url + "/health", HEALTH_SECONDS)],
            self._router_stop_timeout(fleet),
        )
        journal = self.remote(context) + "/journal.jsonl"
        _private(
            context.directory / "router.json",
            {**state, "url": url, "lease": lease, "journal": journal},
        )
        self._measure(context, host, env, remote_dir, (url, peer), values)
        identity = {"host": host.id, **started.record()}
        return Outcome({"router_identity": identity}, ({"name": "router", **identity},))

    def _stop_other_lease_standby(
        self, context: StageContext, ssh: SSH, lease_options: Sequence[str]
    ) -> None:
        """Stop the standby router when it runs with other lease options than `lease_options`.

        Such a standby watches a lease the new primary never holds. While the primary restarts,
        the old lease ages out, and the standby would take it over and serve beside the new
        primary until its own instance restarts it. A standby whose record keeps no lease
        options counts as one on other options. Its instance starts it again on the run's.
        """
        standby = self.owner("standby-router")
        record = context.sibling(standby.id)
        if record is None or not record.get("directory"):
            return
        earlier = self.directory / record["directory"] / "router.json"
        settings_before = _json(earlier).get("settings") if earlier.is_file() else None
        if isinstance(settings_before, dict) and settings_before.get("lease") == list(
            lease_options
        ):
            return
        units = self.supervisor(ssh, standby, context.stage, context.run_id)
        stopped = False
        for process in record.get("processes", []):
            if process.get("name") == "router":
                with contextlib.suppress(supervision.IdentityMismatch):
                    stopped |= units.stop(supervision.identity_from_record(process))  # type: ignore[arg-type]
        # The container name carries the run ID, so a container of the name is this run's
        # standby.
        if units.discard("router") or stopped:
            self.announce(
                f"router-start: {standby.id}'s standby router runs on other lease options; "
                "stopped it so it cannot take over the old lease while the primary starts"
            )

    @staticmethod
    def _router_stop_timeout(fleet: Path) -> int:
        """Return the router container's stop timeout.

        It is the drain its fleet file allows the requests in flight, plus the stop grace, so Docker
        never kills a router that is still finishing a stream.
        """
        return supervision.stop_timeout(router_settings.drain_seconds(_json(fleet)))

    def _single_router(
        self,
        context: StageContext,
        host: Host,
        units: supervision.Containers,
        values: Settings,
        url: str,
    ) -> Outcome:
        """Start a fleet's only router, with no lease and no standby, and measure it."""
        env, remote_dir, package = self.package_of(context)
        fleet = context.outputs("fleet-limits") / "fleet.json"
        engines = {role: context.product("engine_identity", role) for role in self.engines()}
        state = {"fleet_sha256": _digest(fleet), "engines": engines, "settings": {"url": url}}
        previous = context.previous
        if previous is not None and previous["status"] == PASSED:
            kept = self._readmit(context, host, units, previous, state, url)
            if kept is not None:
                self._measure(context, host, env, remote_dir, (url,), values)
                return kept
        address = urlsplit(url)
        argv = [
            "narwhal-serve",
            "--fleet",
            "{root}/" + self._limits(context),
            "--host",
            str(address.hostname),
            "--port",
            str(address.port),
            "--journal",
            "{root}/" + self.remote(context) + "/journal.jsonl",
            "--router-id",
            host.id,
            "--deployment-status",
            "{root}/" + deployment_status.HOST_PATH,
        ]
        started = self._supervise(
            context,
            host,
            "router",
            argv,
            self.role_env(package, "router"),
            [(url + "/health", HEALTH_SECONDS)],
            self._router_stop_timeout(fleet),
        )
        journal = self.remote(context) + "/journal.jsonl"
        _private(
            context.directory / "router.json",
            {**state, "url": url, "lease": None, "journal": journal},
        )
        self._measure(context, host, env, remote_dir, (url,), values)
        identity = {"host": host.id, **started.record()}
        return Outcome({"router_identity": identity}, ({"name": "router", **identity},))

    def _lease_state(
        self, context: StageContext, ssh: SSH, host: Host, remote_dir: str, routers: Pair
    ) -> dict[str, Any]:
        """Return the lease's holder and expiry as this host reads them, recorded before a start."""
        script = _host_http(
            remote_dir, "witness", routers.witness_url, role=self.router_role(host.id)
        )
        shell = remote.ImageShell(ssh, lambda host: self.container_of(context, host))
        state = json.loads(shell.run(host, context.stage, "read the pair's lease", script))
        live = state.get("holder") is not None and state["expires_at"] > state["now"]
        holder = state.get("holder") or "no router"
        self.announce(
            f"router-start: the lease is {'held by ' + holder if live else 'free'}; "
            f"{host.id}'s router starts and {'shadows it' if live else 'may claim it'}"
        )
        return {**state, "live": live}

    def _measure(
        self,
        context: StageContext,
        host: Host,
        env: Mapping[str, str],
        remote_dir: str,
        urls: Sequence[str],
        values: Settings,
    ) -> None:
        """Wait for a router of the pair to control the fleet, then check and measure it."""
        ssh = self.image_ssh(context, env)
        deadline = time.monotonic() + READY_SECONDS
        controlling = None
        while controlling is None:
            for candidate in urls:
                answered = ssh.run(
                    host,
                    context.stage,
                    "ask which router controls the fleet",
                    _host_http(remote_dir, "status", candidate + "/narwhal/targets"),
                )
                if answered == "200":
                    controlling = candidate
                    break
            else:
                if time.monotonic() >= deadline:
                    raise CheckFailed(
                        f"no router of the pair controlled the fleet within {READY_SECONDS}s; "
                        "read each router's /ready reason"
                    )
                time.sleep(READY_POLL_SECONDS)
        self._router_responses(context, host, env, remote_dir, controlling, True)
        self._overhead(context, host, env, remote_dir, controlling, values)

    def _overhead(
        self,
        context: StageContext,
        host: Host,
        env: Mapping[str, str],
        remote_dir: str,
        url: str,
        values: Settings,
    ) -> None:
        """Measure the router overhead under load and fail when its median round exceeds the limit.

        The limit is NARWHAL_ROUTER_OVERHEAD_S.
        """
        fleet = _json(context.outputs("fleet-limits") / "fleet.json")
        body = json.dumps({"model": fleet["model"], "prompt": _COMPLETION_PROMPT, "max_tokens": 32})
        script = _host_http(
            remote_dir,
            "overhead",
            url,
            "--completion",
            body,
            "--requests",
            str(OVERHEAD_REQUESTS),
            "--concurrency",
            str(OVERHEAD_CONCURRENCY),
            "--limit",
            f"{values.router_overhead_s:g}",
            "--rounds",
            str(OVERHEAD_ROUNDS),
            "--warmup",
            str(OVERHEAD_WARMUP),
        )
        # A failure names the measured overhead. The log holds the measurement.
        ssh = self.image_ssh(context, env)
        output = ssh.run(host, context.stage, "measure the router overhead", script)
        remote.write(context.directory, remote.files(output))
        measured = _json(context.directory / "overhead.json")
        if measured.get("problem"):
            raise CheckFailed(f"{measured['problem']}; the terms are in overhead.json")
        rounds = ", ".join(f"{r['overhead_seconds']:.4f}s" for r in measured["rounds"])
        self.announce(
            f"router-start: median router overhead {measured['overhead_seconds']:.4f}s over "
            f"{len(measured['rounds'])} rounds of {OVERHEAD_REQUESTS} requests ({rounds}), "
            f"within {values.router_overhead_s:g}s"
        )

    def _readmit(
        self,
        context: StageContext,
        host: Host,
        units: supervision.Containers,
        previous: Mapping[str, Any],
        state: Mapping[str, Any],
        url: str,
        peer: str | None = None,
    ) -> Outcome | None:
        """Readmit restarted engines to a router that runs on an unchanged fleet.

        Return None when the router must start again: it stopped, the fleet changed, or its
        container runs with other router pair settings than the run's, such as another port, lease
        or witness. A record that holds no pair settings counts as other settings. The engines are
        readmitted to the router of the pair that controls the fleet, `url` or `peer`, because the
        other router's check needs them serving.
        """
        earlier = self.directory / previous["directory"] / "router.json"
        recorded = previous["products"].get("router_identity")
        if not earlier.is_file() or recorded is None:
            return None
        before = _json(earlier)
        if before["fleet_sha256"] != state["fleet_sha256"]:
            return None
        if before.get("settings") != state["settings"]:
            self.announce(
                f"router-start: {host.id}'s router runs with other router pair settings; it "
                "starts again with the run's"
            )
            return None
        identity = supervision.identity_from_record(recorded)
        observation = units.check(identity)  # type: ignore[arg-type]
        if observation.state != "running":
            return None
        restarted = sorted(
            role
            for role, engine in state["engines"].items()
            if before["engines"].get(role) != engine
        )
        env, remote_dir, _ = self.package_of(context)
        ssh = self.image_ssh(context, env)
        controlling = None
        for candidate in (url, peer) if peer else (url,):
            controls = ssh.run(
                host,
                context.stage,
                "ask whether the router controls the fleet",
                _host_http(remote_dir, "status", candidate + "/narwhal/targets"),
            )
            if controls == "200":
                controlling = candidate
                break
        if controlling is not None:
            iids = [f"n{_node(role)}" for role in restarted]
            # The process start the router accepted for each engine before it restarted, from the
            # earlier attempt's lifecycle. The router serves the restart once it differs.
            lifecycle = self.directory / previous["directory"] / "router" / "lifecycle.json"
            starts = _json(lifecycle).get("process_starts", {}) if lifecycle.is_file() else {}
            engines = [f"{iid}={starts[iid]!r}" if iid in starts else iid for iid in iids]
            through = "" if controlling == url else f" through {urlsplit(controlling).netloc}"
            self.announce(f"router-start: readmitting {', '.join(iids) or 'no engines'}{through}")
            output = ssh.run(
                host,
                context.stage,
                "readmit restarted engines",
                _host_http(
                    remote_dir,
                    "readmit",
                    controlling,
                    str(READMIT_SECONDS),
                    *engines,
                    role=self.router_role(host.id),
                ),
            )
            remote.write(context.directory, remote.files(output))
        else:
            self.announce("router-start: no router of the pair controls the fleet; readmits none")
        _private(context.directory / "router.json", {**before, **state})
        current = observation.identity
        assert current is not None
        kept = {"host": host.id, **current.record()}
        return Outcome({"router_identity": kept}, ({"name": "router", **kept},))

    def _router_responses(
        self,
        context: StageContext,
        host: Host,
        env: Mapping[str, str],
        remote_dir: str,
        url: str,
        completion: bool,
        *,
        serving: bool = False,
    ) -> None:
        """Retain the router's health, readiness, state and metrics, and one completion.

        With `serving`, `url` is the load balancer, which forwards only the serving routes.
        """
        fleet = _json(context.outputs("fleet-limits") / "fleet.json")
        body = json.dumps({"model": fleet["model"], "prompt": _COMPLETION_PROMPT, "max_tokens": 32})
        args = ["responses", url] + (["--completion", body] if completion else [])
        args += ["--serving"] if serving else []
        script = _host_http(remote_dir, *args)
        output = self.image_ssh(context, env).run(host, context.stage, "check the router", script)
        remote.write(context.directory / "router", remote.files(output))

    def load_balancer(self, context: StageContext) -> Outcome:
        """Start HAProxy from `deploy/ha/haproxy.cfg` in front of the pair, and wait for it."""
        routers = pair(self.env)
        host = self.owner("load-balancer")
        env, remote_dir, _ = self.package_of(context)
        ssh = self.ssh(context, env)
        self._stop_moved(context, ssh, host)
        config = balancer.render(
            balancer.shipped(),
            routers.balancer_bind,
            (
                urlsplit(self.router_url(self.primary())).netloc,
                urlsplit(routers.standby_url).netloc,
            ),
        )
        write_private(context.directory / "haproxy.cfg", config.encode())
        work = self.remote(context)
        root = remote_dir
        ssh.run(
            host,
            context.stage,
            "create the attempt directory",
            f"cd {shlex.quote(root)} && mkdir -p {shlex.quote(work)}",
        )
        source = context.directory / "haproxy.cfg"
        remote.upload(ssh, host, context.stage, source, f"{root}/{work}/haproxy.cfg")
        name = f"narwhal-{context.run_id}-load-balancer"
        # The HAProxy the images stage checked against the release manifest, by its ID.
        image = shlex.quote(images.recorded(context.outputs("images", host.id), "haproxy"))
        mount = f'"$PWD"/{shlex.quote(work)}/haproxy.cfg:{balancer.CONTAINER_CONFIG}:ro'
        options = f'--pull never --user "$(id -u):$(id -g)" --network host -v {mount}'
        # The container's name carries the run ID, so a container of that name is this run's
        # earlier load balancer, which the new one replaces. The run label lets `down` find a
        # container whose start the run never recorded.
        label = f"--label {supervision.RUN_LABEL}={context.run_id}"
        output = self.step(
            context,
            host,
            "load-balancer",
            "start HAProxy",
            _or_fail(
                f"docker run --rm {options} {image} haproxy -c -f {balancer.CONTAINER_CONFIG}",
                "HAProxy refused its rendered configuration, or Docker could not run it",
            )
            + f" && {{ docker rm --force {name} > /dev/null 2>&1 || true; }} && "
            + _or_fail(
                f"docker run --detach --name {name} {label} --restart on-failure {options} "
                f"{image} > /dev/null",
                "Docker could not start the HAProxy container",
            )
            + " && "
            + _or_fail(
                f"docker inspect --format '{{{{.Id}}}} {{{{.State.StartedAt}}}}' {name}",
                "Docker could not read the HAProxy container",
            ),
            workdir=False,
            on_failure=f"docker logs --tail 200 {name} > {shlex.quote(work)}/haproxy.log 2>&1 || "
            "true",
        )
        container, started = output.splitlines()[-1].split()
        identity = {"host": host.id, "container_id": container, "started_at": started}
        try:
            ready = routers.balancer_url + "/ready"
            self._wait(
                self.image_ssh(context, env), host, context.stage, ready, READY_SECONDS, root
            )
        except RemoteError:
            ssh.run(host, context.stage, "remove HAProxy", f"docker rm --force {name} > /dev/null")
            raise
        self._router_responses(context, host, env, root, routers.balancer_url, True, serving=True)
        return Outcome(
            {"load_balancer_identity": identity}, ({"name": "load-balancer", **identity},)
        )

    def monitoring(self, context: StageContext) -> Outcome:
        """Start Prometheus and Grafana on the primary router's host, from the host image."""
        from ..observability.stack.start.stack import PROJECT_LABEL, project_name

        values = settings(self.env)
        host = self.host(self.primary())
        args = [
            "python",
            "-m",
            "narwhal.observability.stack.start.cli",
            "--router-url",
            values.router_url,
        ]
        # The only router serves its own engine targets, so it takes no targets origin.
        if paired(self.env):
            routers = pair(self.env)
            args += ["--router-url", routers.standby_url, "--targets-url", routers.balancer_url]
            if routers.witness_url:
                args += ["--witness-url", routers.witness_url]
        _, _, package = self.package_of(context)
        for role in self.engines():
            sidecar = self.role_env(package, role).get(
                f"NARWHAL_NODE_{_node(role)}_ATTESTATION_URL"
            )
            if sidecar:
                address = urlsplit(sidecar)
                args += ["--sidecar-url", f"{address.scheme}://{address.netloc}"]
        # Every setting goes on the command line, its default when the fleet sets none, so the
        # stack takes the run's inputs and not what the router role file the step sources holds.
        listeners = " ".join(
            f"{name}={shlex.quote(self.env.get(name) or MONITORING_DEFAULTS.get(name, ''))}"
            for name in MONITORING
        )
        # The targets origin is `make observe`'s setting. A pair passes its load balancer above,
        # and the only router serves its own targets, so the role file's value is cleared.
        listeners += " NARWHAL_TARGETS_URL="
        env, _, _ = self.package_of(context)
        output = self.step(
            context,
            host,
            "router",
            "start the monitoring stack",
            f"env {listeners} " + shlex.join(args),
            workdir=False,
            # The listener checks name the process that holds a port, which needs the host's
            # process IDs.
            pid_host=True,
        )
        for line in output.splitlines():
            self.announce(f"monitoring: {line}")
        containers = self.ssh(context, env).run(
            host,
            context.stage,
            "read the monitoring containers",
            "docker ps --filter "
            + shlex.quote(f"label={PROJECT_LABEL}={project_name(self.env['NARWHAL_FLEET_NAME'])}")
            + " --format '{{.ID}} {{.Label \"com.docker.compose.service\"}}'",
        )
        services = {}
        for line in containers.splitlines():
            if line.strip():
                container, service = line.split()
                services[service] = container
        identity = {"host": host.id, "containers": dict(sorted(services.items()))}
        return Outcome({"monitoring_identity": identity}, ())

    # The capacity trial.

    def trial(self, context: StageContext) -> None:
        """Run the capacity trial through the router pair, from the workstation.

        Before any load, the stage refuses an engine whose `checked.json` shows prefix caching on,
        and a workload outside an engine's profiled domain. It offers each rate in order from a
        drained router through SSH forwards, and reconciles the rate's offers with the router
        journals and counters. It checks the Prometheus series, then runs the post-load KV ring from
        the primary router's host.
        """
        if self.trial_snapshot is None:
            raise ValueError("the trial stage runs only with --trial")
        # The run's trial input is the digest of these bytes, read when the run checked its
        # inputs, so the stage runs the trial that its rerun rule describes.
        definition = capacity.load(self.trial_snapshot)
        write_private(context.directory / "trial.json", self.trial_snapshot.data)
        result: dict[str, Any] = {"passed": False, "rates": [], "series": [], "ring": None}
        try:
            self._trial(context, definition, result)
        except Exception as error:
            result["failure"] = str(error)
            raise
        finally:
            _private(context.directory / "trial-result.json", result)

    def _trial(self, context: StageContext, definition: capacity.Definition, result: dict) -> None:
        checked = {
            role: _json(context.outputs("engine-check", role) / "checked.json")
            for role in self.engines()
        }
        _private(
            context.directory / "prefix-caching.json",
            {role: record.get("prefix_caching") for role, record in checked.items()},
        )
        if found := capacity.caching_problems(checked):
            raise CheckFailed("; ".join(found))
        limits = context.outputs("fleet-limits")
        fleet = _json(limits / "fleet.json")
        store = _json(limits / "profiles.json")
        rows = store.get("profiles", []) if isinstance(store, dict) else []
        if found := capacity.domain_problems(definition, rows):
            raise CheckFailed(
                "the trial workload is outside the profiled domain: "
                + "; ".join(found)
                + "; profile a range that covers it, or change the trial"
            )
        # Each host's forwards, by name: the routers by their names, then the load balancer
        # and Prometheus.
        forwards: dict[str, dict[str, tuple[str, int]]] = {}
        routers = Topology(self).instances(ROUTER)
        for router in routers:
            origin = urlsplit(self.router_url(router))
            forwards.setdefault(router, {})[router] = (
                _reachable(origin.hostname),
                int(origin.port or 80),
            )
        if paired(self.env):
            balancer = urlsplit(pair(self.env).balancer_url)
            forwards.setdefault(self.owner("load-balancer").id, {})["load-balancer"] = (
                _reachable(balancer.hostname),
                int(balancer.port or 80),
            )
        listener = parse_prometheus_listener(
            self.env.get("NARWHAL_PROMETHEUS_LISTEN_ADDRESS", DEFAULT_PROMETHEUS_LISTEN_ADDRESS)
        )
        forwards.setdefault(self.primary(), {})["prometheus"] = (
            _reachable(listener.host),
            listener.port,
        )
        ssh = self.ssh(context)
        with contextlib.ExitStack() as stack:
            held = [
                stack.enter_context(ssh.forward(self.host(host_id), context.stage, ports))
                for host_id, ports in forwards.items()
            ]
            sockets = {name: path for item in held for name, path in item.sockets.items()}

            def alive() -> None:
                """Fail the stage once any forward's `ssh` has exited."""
                for item in held:
                    item.check()

            client = sockets["load-balancer" if paired(self.env) else self.primary()]
            # The series window must not start before Prometheus, which `monitoring` may just
            # have started again, has scraped every target once.
            scraping = capacity.prometheus_started(sockets["prometheus"]) + capacity.FIRST_SCRAPES_S
            if (wait := scraping - time.time()) > 0:
                self.announce(f"trial: waiting {wait:.0f}s for Prometheus's first scrapes")
                _pause(wait)
            self.announce("trial: offering load through SSH forwards from the workstation")
            started = time.time()
            self._offer(
                context,
                definition,
                fleet,
                client,
                {router: sockets[router] for router in routers},
                result,
                alive,
            )
            restarted = capacity.prometheus_started(sockets["prometheus"])
            if restarted + capacity.FIRST_SCRAPES_S != scraping:
                raise CheckFailed(
                    "Prometheus started again during the trial, so its series cannot cover the "
                    "trial; run the trial again"
                )
            window = max(1, math.ceil(time.time() - max(started - SERIES_MARGIN_S, scraping)))
            iids = [str(engine["iid"]) for engine in fleet["engines"]]
            with capacity.prometheus_at(sockets["prometheus"]) as query:
                series, found = capacity.check_series(
                    query, self.env["NARWHAL_FLEET_NAME"], window, iids
                )
            alive()
            _private(context.directory / "series.json", series)
            result["series"] = [{key: row[key] for key in ("series", "passed")} for row in series]
            if found:
                raise CheckFailed("; ".join(found) + "; the queries and samples are in series.json")
        work = shlex.quote(self.remote(context))
        self._router_step(
            context,
            "run the post-load KV ring",
            f"narwhal-check --fleet {shlex.quote(self._limits(context))} --ring --format json "
            f"> {work}/ring.json",
            host_id=self.primary(),
        )
        result.update(ring="passed", passed=True)
        self.announce("trial: every rate, the reconciliation, the series and the KV ring passed")

    def _offer(
        self,
        context: StageContext,
        definition: capacity.Definition,
        fleet: Mapping[str, Any],
        client: Path,
        routers: Mapping[str, Path],
        result: dict,
        alive: Callable[[], None],
    ) -> None:
        """Prepare the workload, then offer each rate and reconcile it.

        Stop at the first rate that misses its thresholds, sees the fleet's control move, or does
        not reconcile. `client` is the socket the load client offers through, and `routers` holds
        each router's socket. `alive` raises when a forward's `ssh` has exited. It runs around each
        phase, so a lost forward fails the stage instead of leaving a rate's evidence incomplete.
        """
        limit = stage_limit(self.env, context.stage)
        workload = context.directory / "workload"
        common = [
            "--base",
            capacity.LOCAL_ORIGIN,
            "--unix-socket",
            str(client),
            "--timeout",
            f"{definition.timeout_s:g}",
        ]
        prepared = _load_client(
            [
                *_LOAD_CLIENT,
                "prepare",
                *common,
                "--input-tokens",
                str(definition.input_tokens),
                "--output-tokens",
                str(definition.output_tokens),
                "--seed",
                str(definition.seed),
                "--out",
                str(workload),
            ],
            context.directory / "workload.log",
            limit,
        )
        alive()
        if prepared:
            raise RuntimeError(
                f"the load client exited {prepared} preparing the workload; inspect "
                f"{context.directory / 'workload.log'}"
            )

        def sample() -> tuple[list[dict[str, Any]], dict[str, Any] | None, str]:
            """Sample every router, and read which router controls the fleet."""
            taken = [capacity.sample_router(path, router) for router, path in routers.items()]
            return taken, *capacity.control(taken)

        for rate in definition.rates_rps:
            name = capacity.rate_name(rate)
            out = context.directory / name
            log = context.directory / f"{name}.log"
            samples, before, unknown_before = sample()
            # The load balancer forwards only the serving routes, so the client reads the drain
            # state from the router that controls the fleet, through that router's forward.
            state: list[str] = []
            if client not in routers.values():
                if before is None:
                    _private(context.directory / f"{name}-samples-before.json", samples)
                    raise CheckFailed(
                        f"{name}: the fleet's control is not one router throughout: "
                        f"{unknown_before} before the rate; a failover invalidates the rate. The "
                        f"router samples are in {context.directory / f'{name}-samples-before.json'}"
                    )
                state = ["--state-socket", str(routers[str(before["router"])])]
            code = _load_client(
                [
                    *_LOAD_CLIENT,
                    "run",
                    *common,
                    *state,
                    "--workload",
                    str(workload / "workload.json"),
                    "--expected-model",
                    str(fleet["model"]),
                    "--rate",
                    f"{rate:g}",
                    "--requests",
                    str(definition.requests),
                    "--ttft",
                    f"{definition.ttft_s:g}",
                    "--tpot",
                    f"{definition.tpot_s:g}",
                    "--attainment",
                    f"{definition.attainment:g}",
                    "--max-inflight",
                    str(definition.max_inflight),
                    "--max-lag",
                    f"{definition.max_lag_s:g}",
                    "--out",
                    str(out),
                ],
                log,
                limit,
            )
            alive()
            after_samples, after, unknown_after = sample()
            samples += after_samples
            alive()
            if code not in (0, 2):
                raise RuntimeError(f"{name}: the load client exited {code}; inspect {log}")
            summary = _json(out / "summary.json")
            row = {
                "rate_rps": rate,
                **{key: summary[key] for key in _SUMMARY},
                "passed": code == 0,
            }
            row["control"] = {"before": before, "after": after}
            result["rates"].append(row)
            joined = self._reconcile(context, name, out, samples)
            row["reconciled"] = not joined["diagnostics"]
            moved = (
                capacity.control_problem(before, after)
                if before is not None and after is not None
                else ""
            )
            if unknown := unknown_before or unknown_after or moved:
                when = (
                    "before the rate"
                    if unknown_before
                    else "after the rate"
                    if unknown_after
                    else "during the rate"
                )
                raise CheckFailed(
                    f"{name}: the fleet's control is not one router throughout: {unknown} "
                    f"{when}; a failover invalidates the rate. The router samples are in "
                    f"{out / 'samples.json'}"
                )
            self.announce(
                f"trial: {name}: {summary['within_candidate_limits']} of "
                f"{summary['offered']} offers within the limits"
            )
            if code:
                cause = (
                    "the client missed its schedule"
                    if not summary["client_schedule_valid"]
                    else f"attainment {summary['attainment']:g} is below {definition.attainment:g}"
                )
                raise CheckFailed(f"{name}: {cause}; the offers are in {out}")
            if joined["diagnostics"]:
                kinds = sorted({item["kind"] for item in joined["diagnostics"]})
                raise CheckFailed(
                    f"{name}: the offers do not reconcile with the routers ({', '.join(kinds)})"
                    f"; all router traffic must be trial traffic. See {out / 'reconcile.json'}"
                )

    def _reconcile(
        self, context: StageContext, name: str, out: Path, samples: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Join one rate's offers to the routers' journals and counter samples."""
        run_id = str(_json(out / "manifest.json")["run_id"])
        journal = self._journal(context, run_id)
        _private(out / "journal-rows.json", journal)
        _private(out / "samples.json", samples)
        rows = [
            json.loads(line) for line in (out / "requests.jsonl").read_text().splitlines() if line
        ]
        rows.append({**_json(out / "warmup.json"), "benchmark_warmup": True})
        # The routers are sampled before and after the rate, so the gap between the samples is the
        # rate's length, which is the sample interval.
        span = max(samples[-1]["monotonic"] - samples[0]["monotonic"], 1.0)
        joined = reconcile(name, rows, journal, samples, span)
        _private(out / "reconcile.json", joined)
        return joined

    def _journal(self, context: StageContext, run_id: str) -> list[dict[str, Any]]:
        """Return the journal rows of every router whose client request ID carries `run_id`."""
        env, remote_dir, _ = self.package_of(context)
        ssh = self.ssh(context, env)
        rows = []
        for router in Topology(self).instances(ROUTER):
            started = _json(context.outputs("router-start", router) / "router.json")
            journal = started.get("journal")
            if not isinstance(journal, str):
                raise ValueError(
                    f"router-start[{router}] recorded no journal path; start its router again"
                )
            output = ssh.run(
                self.host(router),
                context.stage,
                "read the router journal",
                f"cd {shlex.quote(remote_dir)} && "
                f"{{ grep -F -- {shlex.quote(run_id)} {shlex.quote(journal)} || test $? -eq 1; }}",
            )
            rows += [json.loads(line) for line in output.splitlines() if line.strip()]
        return rows

    # Live checks: each returns the recorded value while it still holds, `Refreshed` for a
    # supervised process that restarted and passed its check again, and None once gone.

    def model_staged(self, instance: str, recorded: Any) -> Any:
        """Return whether the staged checkpoint holds.

        It holds while each host's model directory keeps the file status it had when staged, which a
        read of each file's status shows without hashing one. The read runs in the host image, as
        the `model` stage does, so a host needs no Python of its own. Each model directory's parent
        is bound, as for staging, so a directory that is gone reads as gone.
        """
        ssh = self.live_image_ssh(staging=True)
        hosts = {host.id: host for host in self.hosts()}
        for host_id, directories in recorded["hosts"].items():
            if host_id not in hosts:
                return None
            for directory, status in directories.items():
                found = json.loads(
                    ssh.run(
                        hosts[host_id],
                        "model",
                        "read the staged checkpoint's file status",
                        _MODEL_HOST,
                        feed=_sends(
                            model_fetch.request("status", directory, recorded["tree_sha256"])
                        ),
                    )
                )
                if found["status_sha256"] != status:
                    return None
        return recorded

    def host_images_now(self, instance: str, recorded: Any) -> Any:
        """Return whether a host's release images hold while the host has each recorded image ID."""
        ids = " ".join(shlex.quote(image) for image in recorded["images"].values())
        output = self.live_ssh(instance).run(
            self.host(recorded["host"]),
            "images",
            "read the release images",
            f"for id in {ids}; do docker image inspect --format '{{{{.Id}}}}' \"$id\" "
            "2> /dev/null || echo missing; done",
        )
        found = output.split()
        return recorded if found == list(recorded["images"].values()) else None

    def launch_usable(self, instance: str, recorded: Any) -> Any:
        """Return whether a launch directory holds.

        It holds until the recorded engine it started stops or starts again. A start that the run
        never recorded leaves it usable: `engine-start` takes that start back and starts the engine
        again from the same checked plan.
        """
        from . import run_record

        launch = shlex.quote(recorded["directory"])
        _, remote_dir, _ = self.recorded_package()
        script = f"""cd {shlex.quote(remote_dir)}
test -f {launch}/launch.json || {{ echo missing; exit 0; }}
sha256sum {launch}/launch.json | cut -d' ' -f1
test -e {launch}/container.id || {{ echo unstarted; exit 0; }}
cid=$(cat {launch}/container.id)
echo "container $cid"
docker inspect --format '{{{{.State.Running}}}} {{{{.State.StartedAt}}}}' "$cid" 2> /dev/null ||
  echo gone
cat {launch}/container-start.json 2> /dev/null || echo '{{}}'
"""
        output = (
            self.live_ssh(instance)
            .run(
                self.host(recorded["host"]),
                "engine-prepare",
                f"check the {instance} launch",
                script,
            )
            .splitlines()
        )
        if not output or output[0] == "missing" or output[0] != recorded["plan_sha256"]:
            return None
        if output[1:2] == ["unstarted"]:
            return recorded
        cid = output[1].removeprefix("container").strip() if len(output) > 1 else ""
        entry = run_record.read(self.directory)["stages"].get(key("engine-start", instance))
        engine = ((entry or {}).get("products") or {}).get("engine_identity") or {}
        if cid != engine.get("container_id"):
            return recorded
        try:
            start = json.loads("\n".join(output[3:]))
        except ValueError:
            return None
        return recorded if output[2:3] == [f"true {start.get('started_at')}"] else None

    def engine_running(self, instance: str, recorded: Any) -> Any:
        return self._container_state(
            self.live_ssh(instance), self.host(recorded["host"]), "engine-start", recorded
        )

    def link_now(self, instance: str, recorded: Any) -> Any:
        plan = self.recorded_fabric()
        edge = next(edge for edge in plan.edges() if edge.name == instance)
        return {
            observation.sample.name: observation.fingerprint
            for observation in fabric.observe(plan, cast(SSH, self.live_image_ssh(rdma=True)), edge)
        }

    def _confirmed(
        self,
        recorded: Mapping[str, Any],
        stage: str,
        verify: Callable[[SSH, Host], None],
        instance: str = "",
    ) -> Any:
        host = self.host(str(recorded["host"]))
        ssh = self.live_ssh(instance)
        units = self.supervisor(ssh, host, stage, self.run_id())
        identity = supervision.identity_from_record(recorded)
        if self.dry:
            # The check writes evidence on the host, so a dry pass only reads the container.
            observation = units.check(identity)  # type: ignore[arg-type]
            if observation.state == "running":
                return dict(recorded)
            if observation.state == "restarted" and observation.identity is not None:
                return Refreshed({"host": host.id, **observation.identity.record()}, checked=False)
            return None
        try:
            current = units.confirm(identity, lambda _: verify(ssh, host))  # type: ignore[arg-type]
        except supervision.NotRestarted as error:
            # Nothing restarted. A container that is gone, as `down` leaves it, is said once
            # for its stage; any other state names the container, such as one that exited.
            if not error.gone:
                self.announce(f"{stage}: {error}")
                return None
            with self._gone_lock:
                first = stage not in self._gone
                self._gone.add(stage)
            if first:
                self.announce(f"{stage}: {GONE}")
            return None
        except (supervision.SupervisionError, RemoteError, RemoteTimeout, OSError) as error:
            # A restart that fails its check is not this stage's process.
            name = recorded.get("container", "container")
            self.announce(f"{stage}: the restarted {name} failed: {error}")
            return None
        if current == identity:
            return dict(recorded)
        return Refreshed({"host": host.id, **current.record()})

    def sidecar_running(self, instance: str, recorded: Any) -> Any:
        """Return the sidecar's container, after `verify` passes again for one Docker restarted."""
        _, remote_dir, _ = self.recorded_package()
        entry = self._recorded_entry("engine-prepare", instance)
        launch = shlex.quote(entry["products"]["launch"]["directory"])

        def verify(ssh: SSH, host: Host) -> None:
            shell = remote.ImageShell(ssh, self.live_container)
            shell.run(
                host,
                "sidecar-verify",
                f"verify the restarted {instance} sidecar",
                remote.prelude(remote_dir, instance)
                + f"python -m narwhal.deployment.attestation_contract.cli verify --run {launch}",
            )

        return self._confirmed(recorded, "sidecar-start", verify, instance)

    def router_running(self, instance: str, recorded: Any) -> Any:
        """Return the router's container, after `/health` answers again for one Docker restarted."""
        url = self.router_url(instance)
        _, remote_dir, _ = self.recorded_package()
        return self._confirmed(
            recorded,
            "router-start",
            lambda ssh, host: self._wait(
                remote.ImageShell(ssh, self.live_container),
                host,
                "router-start",
                url + "/health",
                HEALTH_SECONDS,
                remote_dir,
            ),
        )

    def witness_running(self, instance: str, recorded: Any) -> Any:
        """Return the witness's container once `/health` answers again after a Docker restart."""
        url = pair(self.env).witness_url
        _, remote_dir, _ = self.recorded_package()
        return self._confirmed(
            recorded,
            "witness-start",
            lambda ssh, host: self._wait(
                remote.ImageShell(ssh, self.live_container),
                host,
                "witness-start",
                url + "/health",
                HEALTH_SECONDS,
                remote_dir,
            ),
        )

    def balancer_running(self, instance: str, recorded: Any) -> Any:
        """Return the HAProxy container, while it runs from the recorded start."""
        return self._container_state(
            self.live_ssh(), self.host(recorded["host"]), "load-balancer", recorded
        )

    def monitoring_running(self, instance: str, recorded: Any) -> Any:
        """Return the monitoring stack's containers, while each recorded one still runs."""
        containers = " ".join(shlex.quote(cid) for cid in recorded["containers"].values())
        output = self.live_ssh().run(
            self.host(recorded["host"]),
            "monitoring",
            "read the monitoring containers",
            f"docker inspect --format '{{{{.State.Running}}}}' {containers} 2> /dev/null || true",
        )
        running = output.split()
        if len(running) != len(recorded["containers"]) or set(running) != {"true"}:
            return None
        return recorded

    def _recorded_entry(self, stage: str, instance: str) -> dict[str, Any]:
        from . import run_record

        entry: dict[str, Any] = run_record.read(self.directory)["stages"][key(stage, instance)]
        return entry

    # The deployment status the routers export.

    def publish_status(self) -> list[str]:
        """Write the run's status beside its record and upload it to every router host.

        This is best effort. It returns a warning for each host that the upload missed, and that
        host keeps the status of the run before. A run uploads nothing until its roles stage, which
        creates the deployment directory, has passed on every host.
        """
        from . import run_record

        try:
            record = run_record.read(self.directory)
        except (OSError, ValueError):
            return []
        local = self.directory / deployment_status.LOCAL_NAME
        try:
            previous = _json(local) if local.is_file() else None
            # A run with `--trial` passes only once the trial does.
            last = TRIAL_STAGE if record.get("until") == TRIAL_STAGE else LAST_STAGE
            status = deployment_status.build(
                record,
                self.directory,
                DEPLOY_GRAPH.order(),
                last,
                self.env.get("NARWHAL_FLEET_NAME", ""),
                "ssh",
                previous,
            )
        except (OSError, ValueError, LookupError, TypeError) as error:
            return [f"the deployment status could not be built: {error}"]
        staged = local.with_name(local.name + ".tmp")
        staged.unlink(missing_ok=True)
        _private(staged, status)
        staged.replace(local)
        try:
            remote_dir = images.remote_dir(record["run_id"])
            rolled = all(
                record["stages"].get(key("roles", host.id), {}).get("status") == PASSED
                for host in self.hosts()
            )
        except (OSError, ValueError, KeyError):
            return []
        if not rolled:
            return []
        warnings = []
        ssh = self.live_ssh()
        for router in Topology(self).instances(ROUTER):
            host = self.host(router)
            try:
                remote.replace(
                    ssh,
                    host,
                    "deployment-status",
                    local,
                    f"{remote_dir}/{deployment_status.HOST_PATH}",
                )
            except (RemoteError, RemoteTimeout, OSError, ValueError) as error:
                warnings.append(f"{host.id}: the deployment status was not uploaded: {error}")
        return warnings

    # `down`: stop what the run started.

    def down(self) -> list[dict[str, Any]]:
        """Stop the monitoring stack, the load balancer, the routers, the sidecars and the engines.

        Only what this run started stops, newest first, and only while its recorded identity still
        matches. A start can leave a container that no record names, when it was interrupted before
        the run recorded it or replaced a recorded container. `down` then searches each host for the
        containers that carry this run's ID and removes them too. Each kind stops in its turn, in
        the order above, and the processes of one kind stop at once, up to `concurrency`.
        """
        from . import run_record

        check_directory(self.directory)
        with run_record.locked(self.directory):
            record = run_record.read(self.directory)
            if record["target"] != "ssh":
                raise ValueError(f"{self.directory} holds a {record['target']} run")
            entries = list(record["stages"].values())
            ssh = self.live_ssh()

            def processes(stage: str) -> list[dict[str, Any]]:
                return [
                    p for entry in entries if entry["stage"] == stage for p in entry["processes"]
                ]

            monitored = [
                entry["products"]["monitoring_identity"]
                for entry in entries
                if entry["stage"] == "monitoring" and entry["products"].get("monitoring_identity")
            ]
            stopped = _at_once(
                ssh, partial(self._down_monitoring, ssh), monitored, self.concurrency
            )
            stopped += _at_once(
                ssh, partial(self._down_balancer, ssh), processes("load-balancer"), self.concurrency
            )
            for stage in ("router-start", "witness-start", "sidecar-start"):
                stop = partial(self._down_supervised, ssh, stage, record["run_id"])
                stopped += _at_once(ssh, stop, processes(stage), self.concurrency)
            self._down_unrecorded(ssh, record, stopped)
            engines: dict[str, dict[str, Any]] = {}
            for found in _at_once(
                ssh, partial(self._down_engine, ssh), processes("engine-start"), self.concurrency
            ):
                engines[found["name"]] = found
            prepared = any(entry["stage"] == "engine-prepare" for entry in entries)
            remote_dir = images.remote_dir(record["run_id"])
            roles = self.engines() if prepared else []

            def launched(role: str) -> list[tuple[bool, str]]:
                return self._remove_launched(ssh, self.owner(role), remote_dir, record, role)

            for role, left in zip(
                roles, _at_once(ssh, launched, roles, self.concurrency), strict=True
            ):
                if left:
                    process = engines.setdefault(
                        role, {"name": role, "host": self.owner(role).id, "stopped": False}
                    )
                    # The role's host holds what the recorded one, since renamed, was not
                    # found under.
                    if process.pop("host_left", False):
                        process["host"] = self.owner(role).id
                    exited = [cid for running, cid in left if not running]
                    unrecorded = [cid for running, cid in left if running]
                    if exited:
                        process["removed_exited"] = exited
                    if unrecorded:
                        process["removed_unrecorded"] = unrecorded
                        process["stopped"] = True
            stopped += engines.values()
        return stopped

    def _down_monitoring(self, ssh: SSH, monitored: Mapping[str, Any]) -> dict[str, Any]:
        """Remove each recorded monitoring container that still exists, running or not.

        One that exited or is restarting then leaves none of the others running. The stack's
        volumes, and with them its metrics, stay for the next start.
        """
        names = {cid: name for name, cid in monitored["containers"].items()}
        containers = " ".join(map(shlex.quote, names))
        removed: list[list[str]] = []
        process = self._process("monitoring", monitored["host"])
        for host in self._homes(monitored["host"]):
            output = ssh.run(
                host,
                "down",
                "remove the monitoring containers",
                f"for cid in {containers}; do state=$(docker inspect --format "
                "'{{.State.Running}}' \"$cid\" 2> /dev/null) || continue; "
                'docker rm --force "$cid" > /dev/null && echo "$state $cid"; done; true',
            )
            removed = [line.split() for line in output.splitlines() if line.strip()]
            if removed:
                process = {"name": "monitoring", "host": host.id, "stopped": False}
                break
        process["stopped"] = any(state == "true" for state, _ in removed)
        if removed:
            process["removed"] = sorted(names[cid] for _, cid in removed if cid in names)
        self.reporter.stopped("monitoring", process["host"])
        return process

    def _down_balancer(self, ssh: SSH, process: Mapping[str, Any]) -> dict[str, Any]:
        """Remove the recorded HAProxy container by its ID, whatever its state.

        Docker's restart policy and a `docker restart` keep the ID and move the start time, and an
        exited container still holds the run's name.
        """
        found = self._process(process["name"], process["host"])
        for host in self._homes(process["host"]):
            state = self._remove_container(ssh, host, "down", process, "HAProxy")
            if state is not None:
                found = {"name": process["name"], "host": host.id, "stopped": state == "running"}
                break
        self.reporter.stopped(found["name"], found["host"])
        return found

    def _down_supervised(
        self, ssh: SSH, stage: str, run_id: str, process: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Stop a recorded router, witness or sidecar while its identity still matches."""
        identity = supervision.identity_from_record(process)
        found = self._process(process["name"], process["host"])
        for host in self._homes(process["host"]):
            units = self.supervisor(ssh, host, stage, run_id)
            try:
                ran = units.stop(identity)  # type: ignore[arg-type]
            except supervision.IdentityMismatch:
                # A later start of this run replaced the recorded container and was not
                # recorded. The search for unrecorded containers finds what it left.
                ran = False
            if ran:
                found = {"name": process["name"], "host": host.id, "stopped": True}
                break
        self.reporter.stopped(found["name"], found["host"])
        return found

    def _down_engine(self, ssh: SSH, process: Mapping[str, Any]) -> dict[str, Any]:
        """Remove a recorded engine container, running or not."""
        found = self._process(process["name"], process["host"])
        for host in self._homes(process["host"]):
            state = self._remove_container(ssh, host, "down", process, process["name"])
            if state is not None:
                found = {"name": process["name"], "host": host.id, "stopped": state == "running"}
                break
        self.reporter.stopped(found["name"], found["host"])
        return found

    def _homes(self, identifier: str) -> list[Host]:
        """Return the hosts that a process recorded on the host `identifier` may run on.

        They are that host, or every host of the fleet when the fleet file does not name it. A host
        renamed in the fleet file is among them. A container ID or a run's container name matches
        nothing on the other hosts.
        """
        hosts = self.hosts()
        named = [host for host in hosts if host.id == identifier]
        return named or hosts

    def _process(self, name: str, identifier: str) -> dict[str, Any]:
        """Return a recorded process that `down` found nowhere.

        If the fleet file does not name the process's host, the message says so, because the process
        may run on a host that `down` cannot reach.
        """
        process: dict[str, Any] = {"name": name, "host": identifier, "stopped": False}
        if all(host.id != identifier for host in self.hosts()):
            process["host_left"] = True
        return process

    def unrecorded(
        self, ssh: SSH, host: Host, run_id: str, *, stack: bool
    ) -> list[tuple[str, str, bool, str]]:
        """Return the containers on `host` that carry this run's ID.

        Each is described by its kind (`run` or `stack`), its name, whether it runs, and its ID. A
        `run` container is one the run supervises: a router, the witness, a sidecar or HAProxy. Its
        name is `narwhal-<run ID>-<name>` and its run label holds the run ID, so no other run's
        container and none started by hand can match. A `stack` container belongs to a monitoring
        stack that Compose started from this run's deployment directory. Its name is its service.
        """
        from ..observability.stack.artifacts import STATE
        from ..observability.stack.start.stack import WORKING_DIR_LABEL

        script = (
            f"docker ps --all --no-trunc --filter label={supervision.RUN_LABEL}={run_id} "
            "--format 'run {{.Names}} {{.State}} {{.ID}}' || exit 1\n"
        )
        if stack:
            script += (
                f"docker ps --all --no-trunc --filter label={WORKING_DIR_LABEL} --format "
                '\'stack {{.Label "com.docker.compose.service"}} {{.State}} {{.ID}} '
                f'{{{{.Label "{WORKING_DIR_LABEL}"}}}}\' || exit 1\n'
            )
        output = ssh.run(host, "down", "list the run's containers", script)
        prefix = f"narwhal-{run_id}-"
        state_directory = f"/{images.remote_dir(run_id)}/{STATE.as_posix()}"
        found = []
        for line in output.splitlines():
            fields = line.split(maxsplit=4)
            if len(fields) < 4:
                continue
            kind, name, state, cid = fields[:4]
            if kind == "run":
                name = name.removeprefix(prefix) if name.startswith(prefix) else ""
                if not supervision.NAME.fullmatch(name):
                    continue
            elif (
                kind != "stack"
                or len(fields) < 5
                or not fields[4].rstrip("/").endswith(state_directory)
            ):
                continue
            found.append((kind, name, state in _RUNNING_STATES, cid))
        return found

    @staticmethod
    def _stage_of(name: str) -> str:
        """Return the stage that starts the supervised container `name`.

        Its stop takes that stage's time limit.
        """
        if name.startswith("sidecar-"):
            return "sidecar-start"
        return {"router": "router-start", "witness": "witness-start"}.get(name, "load-balancer")

    def _down_unrecorded(
        self, ssh: SSH, record: Mapping[str, Any], stopped: list[dict[str, Any]]
    ) -> None:
        """Remove each container of this run that the steps before left, and add it to `stopped`.

        It goes to its process's entry, or to one of its own. The hosts are searched at once, up to
        `concurrency`. The monitoring stack is searched for only when the run reached its
        `monitoring` stage: a stack started by hand on a run that never did is not this run's to
        stop.
        """
        run_id = record["run_id"]
        watched = any(entry["stage"] == "monitoring" for entry in record["stages"].values())

        def search(host: Host) -> list[tuple[str, str, bool, str]]:
            left = self.unrecorded(ssh, host, run_id, stack=watched)
            # Each goes as its recorded container would: within its own stage's time limit,
            # through its stop timeout, and only once its run label is read again.
            removed = [
                found
                for found in left
                if found[0] == "run"
                and self.supervisor(ssh, host, self._stage_of(found[1]), run_id).discard(found[1])
            ]
            stack = [found for found in left if found[0] == "stack"]
            if stack:
                ssh.run(
                    host,
                    "down",
                    "remove the unrecorded monitoring containers",
                    "docker rm --force "
                    + " ".join(shlex.quote(cid) for _, _, _, cid in stack)
                    + " > /dev/null",
                )
            return [*removed, *stack]

        hosts = self.hosts()
        for host, gone in zip(hosts, _at_once(ssh, search, hosts, self.concurrency), strict=True):
            for kind, name, ran, cid in gone:
                name = "monitoring" if kind == "stack" else name
                # Its process's entry on this host, or the entry of a process recorded on a host
                # that the fleet file does not name, which this host then is.
                named = [p for p in stopped if p["name"] == name]
                process = next(
                    (p for p in named if p["host"] == host.id),
                    next((p for p in named if p.get("host_left")), None),
                )
                if process is None:
                    process = {"name": name, "host": host.id, "stopped": False}
                    stopped.append(process)
                if process.pop("host_left", False):
                    process["host"] = host.id
                process.setdefault("removed_unrecorded" if ran else "removed_exited", []).append(
                    cid
                )
                process["stopped"] = process["stopped"] or ran

    @staticmethod
    def _remove_launched(
        ssh: SSH,
        host: Host,
        remote_dir: str,
        record: Mapping[str, Any],
        role: str,
        *,
        remove: bool = True,
    ) -> list[tuple[bool, str]]:
        """Remove every container that a launch directory of this run's `role` started.

        Running or not, each is removed, and the result says whether each ran, with its ID.
        `narwhal-engine start` writes the directory's ownership label to `docker-owner.json` before
        `docker create`, and `container.id` before `docker start`, so a start interrupted at any
        point leaves its container findable by the label. The recorded engine is removed before
        this, so a container that still runs here is one such unrecorded start. Without `remove`,
        each is listed and left as it is.
        """
        launches = images.launches(record["run_id"], role)
        removal = 'docker rm --force "$cid" > /dev/null && ' if remove else ""
        output = ssh.run(
            host,
            "down",
            f"{'remove' if remove else 'list'} the run's {role} containers",
            f"cd {shlex.quote(remote_dir)} && for launch in {shlex.quote(launches)}/attempt-*/"
            'launch; do test -d "$launch" || continue; '
            'ids=$(cat "$launch/container.id" 2> /dev/null); '
            'owner=$(sed -n \'s/^{"label": "\\([0-9a-f]\\{32\\}\\)"}$/\\1/p\' '
            '"$launch/docker-owner.json" 2> /dev/null); '
            'test -z "$owner" || ids="$ids $(docker ps -aq --no-trunc --filter '
            '"label=io.narwhal.launch=$owner" 2> /dev/null)"; '
            'for cid in $ids; do case "$cid" in *[!0-9a-f]*) continue;; esac; '
            "state=$(docker inspect --format '{{.State.Running}}' \"$cid\" 2> /dev/null) || "
            f'continue; {removal}echo "$state $cid"; done; '
            "done; true",
        )
        found = [
            (state == "true", cid)
            for state, cid in (line.split() for line in output.splitlines() if line.strip())
        ]
        return list(dict.fromkeys(found))

    def strays(self) -> list[dict[str, Any]]:
        """Return each container of this run on the fleet's hosts that the run record names nowhere.

        These are what `down` removes besides the recorded processes, found the same way: a
        container named for the run that carries its label, a monitoring container that Compose
        started from the run's deployment directory once the run reached `monitoring`, and an
        engine container of one of the run's launch directories. Each is the host, the name the
        operator knows the process by, the container, and whether it runs. Nothing changes.
        """
        from . import run_record

        record = run_record.read(self.directory)
        run_id = record["run_id"]
        entries = list(record["stages"].values())
        known = {str(p.get("container_id", "")) for e in entries for p in e.get("processes", [])}
        for entry in entries:
            stack = entry.get("products", {}).get("monitoring_identity")
            if isinstance(stack, dict):
                known.update(map(str, stack.get("containers", {}).values()))
        known.discard("")
        watched = any(entry["stage"] == "monitoring" for entry in entries)
        prepared = any(entry["stage"] == "engine-prepare" for entry in entries)
        remote_dir = images.remote_dir(run_id)
        ssh = self.live_ssh()

        def recorded(cid: str) -> bool:
            return any(cid.startswith(found) or found.startswith(cid) for found in known)

        def search(host: Host) -> list[dict[str, Any]]:
            found: list[dict[str, Any]] = []
            for kind, name, ran, cid in self.unrecorded(ssh, host, run_id, stack=watched):
                container = f"narwhal-{run_id}-{name}" if kind == "run" else cid[:12]
                label = name if kind == "run" else f"monitoring {name}"
                found.append({"name": label, "container": container, "running": ran, "id": cid})
            for role in host.roles if prepared else ():
                if role.startswith("engine-"):
                    found += [
                        {"name": role, "container": cid[:12], "running": ran, "id": cid}
                        for ran, cid in self._remove_launched(
                            ssh, host, remote_dir, record, role, remove=False
                        )
                    ]
            return [
                {"host": host.id, **{k: v for k, v in item.items() if k != "id"}}
                for item in found
                if not recorded(str(item["id"]))
            ]

        hosts = self.hosts()
        return [item for found in _at_once(ssh, search, hosts, self.concurrency) for item in found]


# The lease code the lease check runs in the host image.
# The load client, from the installed wheel on the workstation.
_LOAD_CLIENT = (sys.executable, "-m", "narwhal.deployment.load_trial")
# The fields of a rate's `summary.json` that the trial result keeps.
_SUMMARY = (
    "offered",
    "within_candidate_limits",
    "attainment",
    "required_attainment",
    "client_schedule_valid",
    "ttft_s",
    "tpot_s",
)


def _at_once(
    ssh: SSH, function: Callable[[Item], Result], items: Sequence[Item], limit: int
) -> list[Result]:
    """Return `function` of each item, made in up to `limit` threads, in item order.

    Once a call fails, no other call starts and the calls under way finish. The first failure in
    item order is then raised. An interruption stops the host commands under way through `ssh`.
    """
    failed = threading.Event()

    def call(item: Item) -> tuple[bool, Any]:
        if failed.is_set():
            return False, None
        try:
            return True, function(item)
        except Exception as error:  # raised below, in item order, once every call has ended
            failed.set()
            return False, error

    made = [found for _, found in parallel(ssh, call, items, limit)]
    for done, value in made:
        if not done and value is not None:
            raise value
    return [value for _, value in made]


def _container_of(process: Mapping[str, Any], run_id: str) -> str:
    """Return the name or ID by which `docker` reaches a recorded process's container."""
    if process.get("container"):
        return str(process["container"])
    if process.get("name") == "load-balancer":
        return f"narwhal-{run_id}-load-balancer"
    return str(process.get("container_id", ""))[:12]


def stranded_note(process: Mapping[str, Any], run_id: str) -> str:
    """Return what to run to stop a recorded process on a host the fleet file no longer names."""
    name = str(process["name"]).replace("-", " ")
    container = shlex.quote(_container_of(process, run_id))
    return (
        f"the {name} that the run started on {process['host']} may still run there, and the fleet "
        f"file no longer names that host; run `docker stop {container} && docker rm {container}` "
        "on it to stop the process"
    )


def stranded(directory: Path, env: Mapping[str, str]) -> list[str]:
    """Return a note for each process the run record names on a host the fleet does not name.

    The record keeps each process's host by its ID alone, with no SSH destination, so no step can
    reach that host. Before the first run, or for a record `plan` refuses, it returns nothing.
    """
    from . import run_record

    try:
        record = run_record.read(directory)
        named = {host.id for host in discovery.derive_hosts(env)}
    except (OSError, ValueError):
        return []
    notes = [
        stranded_note(process, record["run_id"])
        for entry in record["stages"].values()
        for process in entry.get("processes", [])
        if str(process.get("host", "")) not in named
    ]
    return list(dict.fromkeys(notes))


def recorded_roles(directory: Path) -> Path:
    """Return the role files of every host that a passed `roles` attempt of the run wrote."""
    from . import run_record

    for entry in run_record.read(directory)["stages"].values():
        if entry["stage"] == "roles" and entry["status"] == PASSED:
            return directory / entry["directory"] / images.ROLES
    raise ValueError(f"{directory}: no roles stage passed there; run narwhal deploy run first")


def _sends(data: bytes) -> Callable[[Any], None]:
    """Return a `feed` that writes `data` to a host command's standard input."""

    def feed(output: Any) -> None:
        output.write(data)

    return feed


def _load_client(argv: Sequence[str], log: Path, limit: float) -> int:
    """Run the load client in its attempt directory and return its exit code.

    It runs under the stage's limit. The tests replace it.
    """
    return stages.run(list(argv), stage="trial", log=log, cwd=log.parent, timeout=limit).returncode


def _reachable(address: str | None) -> str:
    """Return the address a host reaches a listener on: loopback for one bound to every address."""
    if address in (None, "", "0.0.0.0"):
        return "127.0.0.1"
    return "::1" if address == "::" else str(address)


def _host_http(remote_dir: str, *args: str, role: str | None = None) -> str:
    """Return a script that runs one `host_http` command in the host image, through an `ImageShell`.

    With `role`, the command runs in that role's environment, so a readmission holds the router's
    control token from the role file rather than from its command line.
    """
    environment = f"set +x && . ./runs/deployment/.env.{role} && " if role else ""
    return f"cd {shlex.quote(remote_dir)} && {environment}" + shlex.join(
        ["python", "-m", "narwhal.deployment.host_http", *args]
    )


_PUBLISHED_ATTEMPT = (
    "import sys; from pathlib import Path; "
    "from narwhal.deployment.attestation_contract.capture import published_attempt; "
    "print(published_attempt(Path(sys.argv[1])))"
)


class Topology:
    """The deployment's instances, read from the inputs and from the outputs of passed stages."""

    def __init__(self, deployment: Deployment) -> None:
        self.deployment = deployment

    def instances(self, scope: str) -> Sequence[str]:
        hosts = self.deployment.hosts()
        if scope == HOST:
            # The engine 1 host pulls first, and a failure there stops the other hosts' pulls.
            return [host.id for host in sorted(hosts, key=lambda h: "engine-1" not in h.roles)]
        if scope == ENGINE:
            return self.deployment.engines()
        if scope == ROUTER:
            return [host.id for role in ROUTER_ROLES for host in hosts if role in host.roles]
        if scope == GROUP:
            path = self.deployment.recorded("cache-groups") / cache_groups.EVIDENCE
            return [group["representative"] for group in _json(path)["groups"]]
        if scope == EDGE:
            return [edge.name for edge in self.deployment.recorded_fabric().edges()]
        raise ValueError(f"the deployment topology has no scope {scope}")

    def known(self, scope: str) -> bool:
        """Whether the fleet file decides the scope's instances and their capabilities.

        The cache groups and the fabric edges come from the outputs of earlier stages.
        """
        return scope not in (GROUP, EDGE)

    def capable(self, capability: str, instance: str) -> bool:
        backend = launcher(self.deployment.env.get("NARWHAL_ENGINE_BACKEND"))
        if capability == CACHE_CAPTURE:
            return cache_capture(backend) is not None
        if capability == TRANSFER_MEASUREMENT:
            return transfer_measurement(backend) is not None
        if capability == ROUTER_PAIR:
            return paired(self.deployment.env)
        if capability == MODEL_FETCH:
            return model_fetch.enabled(self.deployment.env)
        raise ValueError(f"the deployment topology has no capability {capability}")

    def related(self, relation: str, instance: str) -> Sequence[str]:
        path = self.deployment.recorded("cache-groups") / cache_groups.EVIDENCE
        group = next(g for g in _json(path)["groups"] if instance in g["roles"])
        if relation == "group":
            return [group["representative"]]
        if relation == "group_edges":
            hosts = {self.deployment.owner(role).id for role in group["roles"]}
            return [
                edge.name
                for edge in self.deployment.recorded_fabric().edges()
                if edge.source.id in hosts
            ]
        raise ValueError(f"the deployment topology has no relation {relation}")
