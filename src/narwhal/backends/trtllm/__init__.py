"""The TensorRT-LLM engine backend."""

from __future__ import annotations

from importlib import resources
from typing import TYPE_CHECKING

from ...engines.fabric import FabricLifecycle
from ...engines.role_switch import RouterRoleSwitch
from .. import EngineBackend
from .connector import TransceiverConnector
from .dialect import TrtllmDialect
from .identity import TrtllmIdentity
from .kv_events import NoKvEvents
from .metrics import TrtllmMetrics

if TYPE_CHECKING:
    from ...deployment.launch_engine.backend import EngineLauncher


def _launcher() -> EngineLauncher:
    from .launch import TrtllmLauncher

    return TrtllmLauncher()


def backend() -> EngineBackend:
    """Build the TensorRT-LLM backend."""
    return EngineBackend(
        name="trtllm",
        label="TensorRT-LLM",
        dialect=TrtllmDialect(),
        connectors={
            "ucx": TransceiverConnector("ucx", "UCX"),
            "nixl": TransceiverConnector("nixl", "NIXL"),
        },
        default_connector="ucx",
        identity=TrtllmIdentity(),
        kv_events=NoKvEvents(),
        metrics=TrtllmMetrics(),
        fabric=FabricLifecycle(),
        launcher=_launcher,
        role_switch=RouterRoleSwitch(),
        icon=resources.files(__name__).joinpath("icon.png").read_bytes(),
        tested_image=(
            "nvcr.io/nvidia/tensorrt-llm/release:1.4.0rc5"
            "@sha256:f3b53b04cc781ddfe5c6918a95c6a1e1c85c22cbdc99dadd8949f8b10dee8c61"
        ),
    )
