"""The SGLang engine backend."""

from __future__ import annotations

from importlib import resources
from typing import TYPE_CHECKING

from ...engines.fabric import FabricLifecycle
from .. import EngineBackend
from .connector import MooncakeConnector
from .dialect import SglangDialect
from .identity import SglangIdentity
from .kv_events import SglangKvEvents
from .metrics import SglangMetrics
from .role_switch import SglangRoleSwitch

if TYPE_CHECKING:
    from ...deployment.launch_engine.backend import EngineLauncher


class SglangFabric(FabricLifecycle):
    """Fabric of SGLang engines, which needs no peer release."""

    release_after_s = ()
    release_retry_s = 0.0


def _launcher() -> EngineLauncher:
    from .launch import SglangLauncher

    return SglangLauncher()


def backend() -> EngineBackend:
    """Build the SGLang backend."""
    return EngineBackend(
        name="sglang",
        label="SGLang",
        dialect=SglangDialect(),
        connectors={"mooncake": MooncakeConnector()},
        default_connector="mooncake",
        identity=SglangIdentity(),
        kv_events=SglangKvEvents(),
        metrics=SglangMetrics(),
        fabric=SglangFabric(),
        launcher=_launcher,
        role_switch=SglangRoleSwitch(),
        icon=resources.files(__name__).joinpath("icon.png").read_bytes(),
        context_shortfall=6,
        api_key_reason=(
            "SGLang requires its admin API key on role-switch requests, and Narwhal launches "
            "each engine with the engine API key as the admin key"
        ),
        decode_repeats=1,
        tested_image=(
            "lmsysorg/sglang:v1.0.0"
            "@sha256:02dea624d027bf1ecd8bbab4638b7c8481f8bb90a882c5b187e609c6b7110c97"
        ),
        launch_defaults=(("NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB", "2"),),
    )
