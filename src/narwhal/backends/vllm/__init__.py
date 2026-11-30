from __future__ import annotations

from importlib import resources
from typing import TYPE_CHECKING

from ...runtime.fabric import FabricLifecycle
from ...runtime.role_switch import RouterRoleSwitch
from .. import EngineBackend
from .connector import NixlConnector
from .dialect import VllmDialect
from .identity import VllmIdentity
from .kv_events import VllmKvEvents
from .metrics import VllmMetrics

if TYPE_CHECKING:
    from ...deployment.launch_engine.backend import EngineLauncher


class VllmFabric(FabricLifecycle):
    # The first round follows the launcher's 60 s engine_ttl. The last round follows vLLM's
    # 3600 s default. A NIXL consumer keeps a producer's KV mapped until a consume request
    # finds that producer idle past its engine_ttl.
    release_after_s = (65.0, 125.0, 245.0, 485.0, 965.0, 1925.0, 3845.0)
    # vLLM sends lease heartbeats at most every 5 s.
    release_retry_s = 5.0
    # NIXL's ZeroMQ listener enables IPv6 dual-stack.
    fabric_dual_stack = True


def _launcher() -> EngineLauncher:
    from .launch import VllmLauncher

    return VllmLauncher()


def backend() -> EngineBackend:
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
        icon=resources.files(__name__).joinpath("icon.png").read_bytes(),
        tested_image=(
            "vllm/vllm-openai:v0.30.0"
            "@sha256:8a69ffad015f138d7170c4ddc429e230a3bc1c1719f67e14324749df200a4b90"
        ),
    )
