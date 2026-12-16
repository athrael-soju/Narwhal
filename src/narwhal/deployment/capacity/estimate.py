"""First-token budget estimate reported by the deploy commands."""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ... import command_results as results
from ...profiling import calibration as first_token
from ..pipeline import run_record
from . import feasibility

ESTIMATE_FIELDS = {
    "NARWHAL_TTFT_S": "spec.slo.ttftS",
    "NARWHAL_CALIBRATION_INPUT_TOKENS": "spec.calibration.inputTokens",
}


def estimate_field(name: str) -> str:
    """NarwhalFleet field behind an estimate variable."""
    return ESTIMATE_FIELDS.get(name, name)


@dataclasses.dataclass
class Estimated:
    """Estimate data and notes of one command, with an exit code when the gate fails."""

    data: dict[str, Any] | None
    notes: list[str]
    code: int | None = None


def config_path(argument: str) -> Path:
    """Path of the config.json named by a --model argument."""
    path = Path(argument)
    return path if path.suffix == ".json" else path / "config.json"


def workstation_config(argument: str) -> dict[str, Any]:
    """Model configuration read from the workstation path named by --model."""
    path = config_path(argument)
    try:
        config = json.loads(path.read_text())
    except FileNotFoundError:
        raise ValueError(f"--model {argument}: no config.json there") from None
    except (OSError, ValueError) as error:
        raise ValueError(f"--model {argument}: {path} is not JSON: {error}") from None
    if not isinstance(config, dict):
        raise ValueError(f"--model {argument}: {path} holds no model configuration")
    return config


def estimate(
    args: argparse.Namespace,
    env: Mapping[str, str],
    config: Mapping[str, Any] | None,
    missing: str,
    name: Any = lambda n: n,
    basis: str = "",
    action: str = "plan",
    source: str = "the model's config.json",
) -> Estimated:
    """Estimate the first-token budget against the TTFT target and record a gate that fails."""
    if config is None:
        return Estimated(None, [missing])
    try:
        shape = feasibility.ModelShape.of(dict(config))
    except feasibility.MissingField as error:
        return Estimated(None, [f"no first-token budget estimate: {source} has no {error.field}"])
    settings = feasibility.settings(env)
    run = getattr(args, "run", None)
    if settings.path == feasibility.ONE_HOST and isinstance(run, Path):
        document = calibration(run, env)
        if document is not None:
            measured = feasibility.calibrated(shape, document, settings.lengths)
            settings = dataclasses.replace(settings, measured=measured)
    found = feasibility.estimate(shape, settings, name)
    basis_notes = [basis] if basis else []
    if shape.states_left_out:
        basis_notes.insert(
            0,
            f"the estimate does not read the layer layout that {source} names, so it counts "
            "every layer as full attention and leaves out any recurrent state, which can make it "
            "low",
        )
    elif shape.every_layer:
        basis_notes.insert(
            0,
            f"the estimate does not read the layer layout that {source} names, so it counts "
            "every layer as full attention and gives an upper bound",
        )
    if found.verdict == "exceeds":
        results.record_error("gate_failed", found.message, stage="plan", context=found.data())
        results.set_status("failed_gate")
        results.set_data(
            {"run": str(args.run.resolve()), "estimate": found.data(), "notes": basis_notes}
        )
        print(f"narwhal: deploy {action}: {found.message}", file=sys.stderr)
        for note in basis_notes:
            print(f"Note: {note}")
        return Estimated(found.data(), basis_notes, 1)
    if found.verdict == "close":
        print(f"narwhal: deploy {action}: warning: {found.message}", file=sys.stderr)
        return Estimated(found.data(), [f"warning: {found.message}", *basis_notes])
    return Estimated(found.data(), [found.message, *basis_notes])


def calibration(run: Path, env: Mapping[str, str]) -> dict[str, Any] | None:
    """Complete first-token calibration of a run's engines, or None if the run lacks one."""
    try:
        entry = run_record.read(run.resolve())["stages"].get("calibrate")
        if not isinstance(entry, dict) or entry.get("status") != run_record.PASSED:
            return None
        path = run.resolve() / entry["directory"] / "host" / "first-token-calibration.json"
        document = json.loads(path.read_text())
    except (OSError, ValueError, KeyError, TypeError, run_record.ContractVersionError):
        return None
    if not isinstance(document, dict) or not isinstance(document.get("engine_urls"), dict):
        return None
    engines = {f"n{number}" for number in feasibility.engines(env)}
    model = env.get("NARWHAL_ENGINE_MODEL_NAME")
    if (
        document.get("schema") != first_token.SCHEMA
        or document.get("schema_version") != 1
        or document.get("status") != "complete"
        or set(document["engine_urls"]) != engines
        or (model is not None and document.get("model") != model)
    ):
        return None
    return document


UNDERIVED = (
    "if you do not set engine GPU counts or spec.engines.gpusPerEngine, "
    "narwhal defaults to 1 GPU per engine and may overestimate TTFT"
)


def priced(env: Mapping[str, str], source: str) -> str:
    """Note that names the GPU count and transport priced by the estimate."""
    found = feasibility.settings(env)
    gpus = f"{found.gpus} {'GPU' if found.gpus == 1 else 'GPUs'}"
    one_host = found.transport == "ucx_tcp" and found.path == feasibility.ONE_HOST
    kv = "KV between the GPUs of one host" if one_host else f"KV over {found.transport}"
    return (
        f"the estimate prices the topology {source}: {gpus} on the engine with the fewest, and {kv}"
    )
