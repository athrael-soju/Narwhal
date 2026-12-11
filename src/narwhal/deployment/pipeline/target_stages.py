"""Stage arguments, fleet files and outcomes shared by the deployment targets."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from narwhal.engines.attestation import AttestationDocument, launch_digest

from .. import model_fetch
from ..capacity import feasibility
from ..launch_engine.backend import cache_capture, engine_backend, launcher, transfer_measurement
from ..spec import router_settings
from ..spec.inputs import Settings, limits_slo, node_number
from .deploy_graph import CACHE_CAPTURE, MODEL_FETCH, TRANSFER_MEASUREMENT
from .runner.context import StageContext
from .runner.contract import Outcome

LIMITS_FILES = (
    "fleet.json",
    "first-token-calibration.json",
    "profiles.json",
    "profiles.samples.json",
)
PROFILE_SETTINGS = (
    ("profiles", "max_decode_fit_mape"),
    ("profiles", "max_decode_cv_mape"),
    ("controller", "reactive", "movement_margin"),
    ("serving", "prefill_on_decode"),
)


def capable(env: Mapping[str, str], capability: str) -> bool | None:
    """Whether the fleet has a capability, or None for an unknown capability."""
    backend = launcher(env.get("NARWHAL_ENGINE_BACKEND"))
    if capability == CACHE_CAPTURE:
        return cache_capture(backend) is not None
    if capability == TRANSFER_MEASUREMENT:
        return transfer_measurement(backend) is not None
    if capability == MODEL_FETCH:
        return model_fetch.enabled(env)
    return None


def profile_fleet(source: Path, work: str, env: Mapping[str, str]) -> dict[str, Any]:
    """Fleet file of the profile stage, with its fit limits, lending setting and work directory."""
    fleet = _json(source)
    settings = router_settings.read(env)
    margin = settings.get("controller", {}).get("reactive", {}).get("movement_margin")
    router_settings.merge(fleet, {"profiles": settings.get("profiles", {})})
    if margin is not None:
        router_settings.merge(fleet, {"controller": {"reactive": {"movement_margin": margin}}})
    if env.get(router_settings.PREFILL_ON_DECODE_ENV) == "true":
        router_settings.merge(fleet, {"serving": {"prefill_on_decode": True}})
    fleet["profiles"]["path"] = f"{work}/profiles.json"
    return fleet


def profile_args(values: Settings, fleet: str, limits: str, backend: str | None) -> list[str]:
    """Command line of `narwhal-profile` for the profile stage."""
    args = [
        "narwhal-profile",
        "--fleet",
        fleet,
        "--limits",
        limits,
        "--prefill-lens",
        values.prefill_lens,
        "--decode-input-lens",
        values.decode_input_lens,
        "--warmup-requests",
        str(values.warmup_requests),
    ]
    if values.decode_concurrency:
        args += ["--decode-concurrency", values.decode_concurrency]
    repeats = values.decode_repeats or engine_backend(backend).decode_repeats
    if repeats is not None:
        args += ["--decode-repeats", str(repeats)]
    if transfer_measurement(launcher(backend)) is not None:
        args.append("--no-router")
    return args


def calibrate_args(values: Settings, fleet: str, out: str, base: str | None = None) -> list[str]:
    """Command line of the first-token calibration for the calibrate stage."""
    return [
        "narwhal-check",
        "--fleet",
        fleet,
        "--calibrate-first-token",
        "--input-tokens",
        values.input_tokens,
        "--samples",
        str(values.samples),
        "--observation-timeout-s",
        f"{values.observation_timeout_s:g}",
        "--calibration-out",
        out,
        *(() if base is None else ("--calibration-base", base)),
    ]


def calibration_base(context: StageContext, values: Settings, fleet: Path) -> Path | None:
    """Latest earlier attempt whose incomplete calibration this attempt can extend."""
    earlier = sorted(
        (
            (int(found.name.removeprefix("attempt-")), found)
            for found in context.directory.parent.glob("attempt-*")
            if found.name.removeprefix("attempt-").isdecimal()
        ),
        reverse=True,
    )
    for number, directory in earlier:
        if number >= context.attempt:
            continue
        host = directory / "host"
        try:
            ran = (host / "fleet.json").read_bytes()
            artifact = json.loads((host / "first-token-calibration.json").read_text())
        except (OSError, ValueError):
            continue
        lengths = [int(length) for length in values.input_tokens.split(",")]
        if (
            ran == fleet.read_bytes()
            and isinstance(artifact, dict)
            and artifact.get("status") == "incomplete"
            and artifact.get("input_tokens") == lengths
            and artifact.get("samples_per_group") == values.samples
        ):
            return directory
        return None
    return None


def limits_fleet(
    context: StageContext,
    values: Settings,
    env: Mapping[str, str],
    work: str,
    state_path: str,
) -> tuple[dict[str, Any], float, feasibility.Targets]:
    """Fleet file with the calibrated first-token timeout, the candidate deadline and the SLO."""
    profiled = context.outputs("profile") / "host"
    calibrated = context.outputs("calibrate") / "host"
    artifact = _json(calibrated / "first-token-calibration.json")
    candidate = artifact.get("candidate_deadline_s")
    if not isinstance(candidate, (int, float)) or not math.isfinite(candidate):
        raise ValueError("the first-token calibration names no candidate deadline")
    fleet = _json(calibrated / "fleet.json")
    # The calibrate copy carries the settings of the profile stage, which a later profile run
    # may have changed without rerunning calibrate.
    for path in PROFILE_SETTINGS:
        _drop(fleet, path)
    engine = fleet.setdefault("engine", {})
    engine["first_token_timeout_s"] = round(candidate + values.margin_s, 6)
    targets = limits_slo(values, fleet, artifact, profiled / "profiles.json", context)
    engine["first_token_calibration_path"] = f"{work}/first-token-calibration.json"
    fleet["profiles"]["path"] = f"{work}/profiles.json"
    if problems := router_settings.problems(env, len(fleet["engines"])):
        raise ValueError("; ".join(problems))
    router_settings.merge(fleet, router_settings.read(env))
    fleet.setdefault("recovery", {})["state_path"] = state_path
    return fleet, candidate, targets


def attestation_outcome(path: Path, role: str) -> Outcome:
    """Stage outcome with the binding and engine contract of an attestation."""
    document = AttestationDocument.load(path)
    if document.launch is None:
        raise ValueError(f"{role}: the attestation holds no launch evidence")
    contract = document.contract.fields()
    return Outcome(
        {"binding": launch_digest(contract, document.launch), "engine_contract": contract}
    )


def restarted_engines(
    previous: Path, before: Mapping[str, Any], state: Mapping[str, Any]
) -> tuple[list[str], list[str]]:
    """Restarted engines as instance ids, and as labels with their last starts under the router."""
    restarted = sorted(
        role for role, engine in state["engines"].items() if before["engines"].get(role) != engine
    )
    iids = [f"n{node_number(role)}" for role in restarted]
    lifecycle = previous / "router" / "lifecycle.json"
    starts = _json(lifecycle).get("process_starts", {}) if lifecycle.is_file() else {}
    return iids, [f"{iid}={starts[iid]!r}" if iid in starts else iid for iid in iids]


def _drop(fleet: dict[str, Any], path: tuple[str, ...]) -> None:
    """Remove a nested key from a fleet file when it is present."""
    node: Any = fleet
    for part in path[:-1]:
        node = node.get(part) if isinstance(node, dict) else None
    if isinstance(node, dict):
        node.pop(path[-1], None)


def _json(path: Path) -> Any:
    return json.loads(path.read_text())
