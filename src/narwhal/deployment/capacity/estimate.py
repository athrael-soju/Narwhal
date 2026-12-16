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
from . import feasibility

QUANTIZATION_FILE = "hf_quant_config.json"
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
    return with_quantization(config, quantization_beside(path))


def quantization_beside(path: Path) -> str:
    """Text of the hf_quant_config.json beside a config.json, or an empty string."""
    try:
        return path.with_name(QUANTIZATION_FILE).read_text(errors="replace")
    except OSError:
        return ""


def with_quantization(config: dict[str, Any], text: str) -> dict[str, Any]:
    """Model configuration with the quantization block of an hf_quant_config.json text merged in."""
    try:
        block = json.loads(text)["quantization"]
    except (ValueError, TypeError, KeyError):
        return config
    own = config.get("quantization_config") or {}
    if not isinstance(block, dict) or not isinstance(own, dict):
        return config
    # TensorRT-LLM prefers this file to the quantization_config of config.json, and vLLM and
    # SGLang read it only when config.json lacks one, so either file can declare the KV cache.
    merged = block | {key: value for key, value in own.items() if value is not None}
    return {**config, "quantization_config": merged}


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
    width = feasibility.kv_width(env)
    try:
        shape = feasibility.ModelShape.of(dict(config), width)
    except feasibility.MissingField as error:
        return Estimated(None, [f"no first-token budget estimate: {source} has no {error.field}"])
    found = feasibility.estimate(shape, feasibility.settings(env), name)
    basis_notes = [basis] if basis else []
    if feasibility.kv_cache_dtype(env) == "auto" and feasibility.declares_eight_bit_kv(config):
        basis_notes.insert(
            0,
            f"narwhal prices KV at the {width}-byte model width while the spec.engines.launch "
            "entry NARWHAL_KV_CACHE_DTYPE is auto, and may overestimate TTFT for the "
            "checkpoint's 8-bit KV cache. To launch and price an 8-bit cache, set "
            "NARWHAL_KV_CACHE_DTYPE to an 8-bit type that the engine backend accepts",
        )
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


UNDERIVED = (
    "if you do not set engine GPU counts or spec.engines.gpusPerEngine, "
    "narwhal defaults to 1 GPU per engine and may overestimate TTFT"
)


def priced(env: Mapping[str, str], source: str) -> str:
    """Note that names the GPU count and transport priced by the estimate."""
    found = feasibility.settings(env)
    gpus = f"{found.gpus} {'GPU' if found.gpus == 1 else 'GPUs'}"
    return (
        f"the estimate prices the topology {source}: {gpus} on the engine with the fewest, "
        f"and KV over {found.transport}"
    )
