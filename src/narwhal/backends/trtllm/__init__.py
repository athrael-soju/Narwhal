from __future__ import annotations

from importlib import resources
from typing import TYPE_CHECKING

from ...runtime.fabric import FabricLifecycle
from ...runtime.role_switch import RouterRoleSwitch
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
        # A worker launched with the context settings serves both leg types, so the router
        # alone holds each engine's role.
        role_switch=RouterRoleSwitch(),
        icon=resources.files(__name__).joinpath("icon.png").read_bytes(),
        tested_image=(
            "nvcr.io/nvidia/tensorrt-llm/release:1.4.0rc3"
            "@sha256:aa9c10c5f547dc5924682c89c87fe2b7ce52503e259844f717b54ac8299347e0"
        ),
    )
