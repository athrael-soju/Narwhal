"""First-token budget estimate reported by the deploy commands."""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import stat
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ... import command_results as results
from ...profiling import calibration as first_token
from ..pipeline import run_record
from ..pipeline.deploy_graph import DEPLOY_GRAPH
from ..pipeline.graph import INPUT
from ..pipeline.runner.contract import Input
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
    inputs: Mapping[str, Input] | None = None,
) -> Estimated:
    """Estimate the first-token budget against the TTFT target and record a gate that fails."""
    if config is None:
        return Estimated(None, [missing])
    width = feasibility.kv_width(env)
    try:
        shape = feasibility.ModelShape.of(dict(config), width)
    except feasibility.MissingField as error:
        return Estimated(None, [f"no first-token budget estimate: {source} has no {error.field}"])
    settings = feasibility.settings(env)
    run = getattr(args, "run", None)
    if (
        settings.transport == "ucx_tcp"
        and settings.path == feasibility.ONE_HOST
        and isinstance(run, Path)
        and inputs is not None
    ):
        document = calibration(run, env, inputs)
        if document is not None:
            measured = feasibility.calibrated(shape, document, settings.lengths)
            settings = dataclasses.replace(settings, measured=measured)
    found = feasibility.estimate(shape, settings, name)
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


def calibration(
    run: Path, env: Mapping[str, str], inputs: Mapping[str, Input]
) -> dict[str, Any] | None:
    """First-token calibration that the runner would reuse for a run's engines, or None."""
    try:
        directory = run.resolve()
        secret = run_record.find_salt(directory)
        record = run_record.read(directory)
        entry = record["stages"].get("calibrate")
        if secret is None or record["target"] != "ssh" or not current(entry, secret, inputs):
            return None
        path = f"{entry['directory']}/host/first-token-calibration.json"
        checked = [
            (output["path"], unchanged(directory, secret, output)) for output in entry["outputs"]
        ]
        content = dict(checked).get(path)
        if content is None or any(found is None for _, found in checked):
            return None
        document = json.loads(content)
    except (OSError, ValueError, KeyError):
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


def unchanged(directory: Path, secret: bytes, output: Mapping[str, Any]) -> bytes | None:
    """Content of a recorded stage output that still matches its record, or None."""
    descriptor = os.open(directory / output["path"], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            return None
        with open(descriptor, "rb", closefd=False) as stream:
            content = stream.read()
    finally:
        os.close(descriptor)
    found = (
        len(content),
        f"{stat.S_IMODE(info.st_mode):04o}",
        run_record.keyed(secret, "sha256:" + hashlib.sha256(content).hexdigest()),
    )
    return content if found == (output["size"], output["mode"], output["hmac_sha256"]) else None


def current(entry: Any, secret: bytes, inputs: Mapping[str, Input]) -> bool:
    """Whether a calibrate entry passed and still matches the stage definition and run inputs."""
    if not isinstance(entry, dict) or entry.get("status") != run_record.PASSED:
        return False
    if entry.get("definition") != DEPLOY_GRAPH.definition("calibrate"):
        return False
    named = {fact.name for fact, _ in DEPLOY_GRAPH.reruns_of("calibrate") if fact.kind == INPUT}
    recorded = entry["input_digests"]
    return bool(named) and all(
        name in inputs
        and name in recorded
        and recorded[name] == run_record.keyed(secret, inputs[name].digest)
        for name in named
    )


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
        f"in the estimate, narwhal prices the topology {source}: {gpus} on the engine with the "
        f"fewest, and {kv}"
    )
