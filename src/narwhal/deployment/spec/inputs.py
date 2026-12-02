"""The deployment inputs every target reads: input variables, settings and SLO limits."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from narwhal.files import write_private

from ...observability.stack.start.services import (
    DEFAULT_GRAFANA_BIND_ADDRESS,
    DEFAULT_PROMETHEUS_LISTEN_ADDRESS,
)
from ...profiling.calibration import MIN_SAMPLES_PER_GROUP
from .. import model_fetch
from ..capacity import feasibility
from ..capacity.fabric_budget import WORKLOAD
from ..pipeline.runner.context import StageContext
from . import router_settings
from .role_env import ROUTER_OPTIONAL

DOCS = "https://athrael-soju.github.io/Narwhal/"
_LIST = re.compile(r"[1-9][0-9]*(?:,[1-9][0-9]*)*")

# `discovery` digests every other NARWHAL_ variable, apart from those that no stage reads.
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
# A change to one of these reruns `roles`, whatever else it reruns.
ROLE_SETTINGS = tuple(f"NARWHAL_{field}" for field in ROUTER_OPTIONAL)
_NOT_INPUTS = re.compile(
    r"NARWHAL_(HOSTS|FLEET|LAUNCH_CONFIG|SSH_KNOWN_HOSTS|SSH_JUMP|SSH_HOST_NAMES"
    r"|STAGE_.*_TIMEOUT_SECONDS"
    r"|STAGE_TIMEOUT_SECONDS|STAGE_CLEANUP_GRACE_SECONDS|STAGE_KILL_GRACE_SECONDS"
    r"|NODE_[1-9][0-9]*_SSH(_PASSWORD)?|(STANDBY_)?ROUTER_SSH(_PASSWORD)?"
    r"|LOAD_BALANCER_SSH(_PASSWORD)?|WITNESS_SSH(_PASSWORD)?|TRIAL_.*|MODEL_SOURCE_(CACHE|TOKEN_ENV))"
)
FABRIC_TEST = re.compile(r"NARWHAL_(FABRIC_TEST_PORT|(NODE_[1-9][0-9]*_)?RDMA_.*)")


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
    """Set the routers' `fleet` SLO targets after the first-token deadline is set."""
    targets = feasibility.slo_targets(
        fleet,
        ttft_s=values.ttft_s,
        tpot_s=values.tpot_s,
        router_overhead_s=values.router_overhead_s,
        calibration=calibration,
        profiles=profiles,
    )
    fleet["slo"] = targets.fleet()
    write_private(
        context.directory / feasibility.SLO_EVIDENCE,
        (json.dumps(targets.evidence(), indent=2) + "\n").encode(),
    )
    return targets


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
        ("fabric_workload", [name for _, name, _ in WORKLOAD]),
        ("role_settings", ROLE_SETTINGS),
    ]
    claimed: dict[str, tuple[str, ...]] = {}
    for fact, names in facts:
        for name in names:
            claimed[name] = (*claimed.get(name, ()), fact)
    return claimed


_CLAIMED = _claimed()


def digested_by(name: str) -> tuple[str, ...]:
    """Return the input facts that digest the variable `name`."""
    if name in _CLAIMED:
        return _CLAIMED[name]
    if FABRIC_TEST.fullmatch(name):
        return ("fabric_test",)
    if not name.startswith("NARWHAL_") or _NOT_INPUTS.fullmatch(name):
        return ()
    return ("discovery",)


def claimed_by(name: str) -> str | None:
    """Return what reads the NARWHAL_ variable `name`, other than the `discovery` input.

    It is None for a discovery input.
    """
    if name in _CLAIMED:
        return _CLAIMED[name][0]
    if FABRIC_TEST.fullmatch(name):
        return "fabric_test"
    if _NOT_INPUTS.fullmatch(name):
        return "no input"
    return None


def node_number(role: str) -> int:
    """Return the node number `<n>` of an `engine-<n>` or `router-<n>` role."""
    return int(role.split("-")[1])


def recovery_url(page: str) -> str:
    """Return the published page of a gate section that `docs/` names as `page.md#anchor`."""
    path, _, anchor = page.partition("#")
    return DOCS + path.removesuffix(".md") + "/" + (f"#{anchor}" if anchor else "")
