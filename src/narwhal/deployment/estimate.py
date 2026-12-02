"""The first-token estimate that plan prints, from the model's config.json."""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .. import command_results as results
from . import (
    feasibility,
)

# Kubernetes stages share the SSH stages' names; `install` exists only on Kubernetes.


ESTIMATE_FIELDS = {
    "NARWHAL_TTFT_S": "spec.slo.ttftS",
    "NARWHAL_CALIBRATION_INPUT_TOKENS": "spec.calibration.inputTokens",
}


def estimate_field(name: str) -> str:
    """Return the fleet field of a variable the first-token estimate names."""
    return ESTIMATE_FIELDS.get(name, name)


@dataclasses.dataclass
class Estimated:
    """The first-token estimate's result data, notes, and exit code when it failed."""

    data: dict[str, Any] | None
    notes: list[str]
    code: int | None = None


def config_path(argument: str) -> Path:
    """Return the file `--model` names: a directory's config.json, or the file itself."""
    path = Path(argument)
    return path if path.suffix == ".json" else path / "config.json"


def workstation_config(argument: str) -> dict[str, Any]:
    """Return the model configuration `--model` names on this workstation."""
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
    """Estimate the first-token budget from the model's configuration and the variables `env`.

    Report a budget that cannot fit as a failed gate and a close budget as a warning.
    """
    if config is None:
        return Estimated(None, [missing])
    try:
        shape = feasibility.ModelShape.of(dict(config))
    except feasibility.MissingField as error:
        return Estimated(None, [f"no first-token budget estimate: {source} has no {error.field}"])
    found = feasibility.estimate(shape, feasibility.settings(env), name)
    basis_notes = [basis] if basis else []
    if found.verdict == "exceeds":
        results.record_error("gate_failed", found.message, stage="plan", context=found.data())
        results.set_status("failed_gate")
        results.set_data({"run": str(args.run.resolve()), "estimate": found.data()})
        print(f"narwhal: deploy {action}: {found.message}", file=sys.stderr)
        for note in basis_notes:
            print(f"Note: {note}")
        return Estimated(found.data(), basis_notes, 1)
    if found.verdict == "close":
        print(f"narwhal: deploy {action}: warning: {found.message}", file=sys.stderr)
        return Estimated(found.data(), [f"warning: {found.message}", *basis_notes])
    return Estimated(found.data(), [found.message, *basis_notes])


UNDERIVED = (
    "it counts one GPU for each engine whose GPUs the fleet does not name, so it can lean high"
)


def priced(env: Mapping[str, str], source: str) -> str:
    """Return the note that names the topology the estimate prices from `env`, and its source."""
    found = feasibility.settings(env)
    gpus = f"{found.gpus} {'GPU' if found.gpus == 1 else 'GPUs'}"
    return (
        f"the estimate prices the topology {source}: {gpus} on the engine with the fewest, "
        f"and KV over {found.transport}"
    )
