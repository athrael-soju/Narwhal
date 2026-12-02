"""What every target's profile, calibrate, fleet-limits, attest-capture and router-start compute."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from narwhal.engines.attestation import AttestationDocument, launch_digest

from . import feasibility, router_settings
from .inputs import Settings, limits_slo, node_number
from .launch_engine.backend import launcher, transfer_measurement
from .runner import Outcome, StageContext


def profile_args(values: Settings, fleet: str, limits: str, backend: str | None) -> list[str]:
    """Return the `narwhal-profile` command line for the fleet file and profiling limits."""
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
    if transfer_measurement(launcher(backend)) is not None:
        args.append("--no-router")
    return args


def calibrate_args(values: Settings, fleet: str, out: str) -> list[str]:
    """Return the `narwhal-check` command line that calibrates the first-token deadline."""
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
    ]


def limits_fleet(
    context: StageContext,
    values: Settings,
    env: Mapping[str, str],
    work: str,
    state_path: str,
) -> tuple[dict[str, Any], float, feasibility.Targets]:
    """Return the routers' fleet file with the SLO targets, deadline and calibration set.

    Also return the calibrated candidate deadline and the SLO targets. `work` is the directory
    the routers read the profiles and calibration from, and `state_path` their state file.
    """
    profiled = context.outputs("profile") / "host"
    calibrated = context.outputs("calibrate") / "host"
    artifact = _json(calibrated / "first-token-calibration.json")
    candidate = artifact.get("candidate_deadline_s")
    if not isinstance(candidate, (int, float)) or not math.isfinite(candidate):
        raise ValueError("the first-token calibration names no candidate deadline")
    fleet = _json(calibrated / "fleet.json")
    engine = fleet.setdefault("engine", {})
    engine["first_token_timeout_s"] = round(candidate + values.margin_s, 6)
    targets = limits_slo(values, fleet, artifact, profiled / "profiles.json", context)
    engine["first_token_calibration_path"] = f"{work}/first-token-calibration.json"
    fleet["profiles"]["path"] = f"{work}/profiles.json"
    router_settings.merge(fleet, router_settings.read(env))
    fleet.setdefault("recovery", {})["state_path"] = state_path
    return fleet, candidate, targets


def attestation_outcome(directory: Path, role: str) -> Outcome:
    """Return the launch binding and contract of the attestation an attempt retrieved."""
    document = AttestationDocument.load(directory / "attestation" / "engine-attestation.json")
    if document.launch is None:
        raise ValueError(f"{role}: the attestation holds no launch evidence")
    contract = document.contract.fields()
    return Outcome(
        {"binding": launch_digest(contract, document.launch), "engine_contract": contract}
    )


def restarted_engines(
    previous: Path, before: Mapping[str, Any], state: Mapping[str, Any]
) -> tuple[list[str], list[str]]:
    """Return the IDs of the engines restarted since the router's last start, and readmit args.

    A readmit argument is `IID=START` with the process start the router last recorded, or the
    bare ID. `previous` is the earlier router-start attempt's directory.
    """
    restarted = sorted(
        role for role, engine in state["engines"].items() if before["engines"].get(role) != engine
    )
    iids = [f"n{node_number(role)}" for role in restarted]
    lifecycle = previous / "router" / "lifecycle.json"
    starts = _json(lifecycle).get("process_starts", {}) if lifecycle.is_file() else {}
    return iids, [f"{iid}={starts[iid]!r}" if iid in starts else iid for iid in iids]


def _json(path: Path) -> Any:
    return json.loads(path.read_text())
