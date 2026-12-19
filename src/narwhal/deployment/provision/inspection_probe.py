"""Shared source of the inspection probes run on engine hosts."""

from __future__ import annotations

import inspect

from ..launch_engine.accelerators import (
    driver_identity,
    gpu_inventory,
    nvidia_gpus,
    nvlink_matrix_peers,
)
from ..launch_engine.plan import (
    SECRET_WORDS,
    checkpoint_dtype,
    conv_state_layers,
    image_environment,
    model_context_length,
    model_facts,
)

SHARED = (
    f"SECRET_WORDS = {SECRET_WORDS!r}\n\n\n"
    + "".join(
        inspect.getsource(function)
        for function in (
            conv_state_layers,
            model_context_length,
            checkpoint_dtype,
            model_facts,
            image_environment,
            nvidia_gpus,
            nvlink_matrix_peers,
            gpu_inventory,
            driver_identity,
        )
    )
    + """
import json, subprocess, sys
from pathlib import Path


def command(args):
    result = subprocess.run(args, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError("Inspection failed: " + args[0])
    return result.stdout


inputs = json.load(sys.stdin)
"""
)
