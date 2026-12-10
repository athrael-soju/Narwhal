"""The vLLM engine backend."""

from __future__ import annotations

from importlib import resources
from typing import TYPE_CHECKING

from ...engines.fabric import FabricLifecycle
from ...engines.role_switch import RouterRoleSwitch
from .. import EngineBackend
from .connector import NixlConnector
from .dialect import VllmDialect
from .identity import VllmIdentity
from .kv_events import VllmKvEvents
from .metrics import VllmMetrics

if TYPE_CHECKING:
    from ...deployment.launch_engine.backend import EngineLauncher


class VllmFabric(FabricLifecycle):
    """Peer release schedule and dual-stack bind of the NIXL fabric."""

    release_after_s = (65.0, 125.0, 245.0, 485.0, 965.0, 1925.0, 3845.0)
    release_retry_s = 5.0
    fabric_dual_stack = True


def _launcher() -> EngineLauncher:
    from .launch import VllmLauncher

    return VllmLauncher()


def backend() -> EngineBackend:
    """Build the vLLM backend."""
    return EngineBackend(
        name="vllm",
        label="vLLM",
        dialect=VllmDialect(),
        connectors={"nixl": NixlConnector()},
        default_connector="nixl",
        identity=VllmIdentity(),
        kv_events=VllmKvEvents(),
        metrics=VllmMetrics(),
        fabric=VllmFabric(),
        launcher=_launcher,
        role_switch=RouterRoleSwitch(),
        media_domains=True,
        icon=resources.files(__name__).joinpath("icon.png").read_bytes(),
        tested_image=(
            "vllm/vllm-openai:v0.34.0"
            "@sha256:20fdb089454afbb324efa4110a2c025ff7b27cc1a086e07aa580b18df8ad1ce1"
        ),
    )
