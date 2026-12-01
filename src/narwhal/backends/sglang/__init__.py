from __future__ import annotations

from importlib import resources
from typing import TYPE_CHECKING

from ...runtime.fabric import FabricLifecycle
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
    # A consumer holds a producer's KV only for one rendezvous, so no peer needs a release.
    release_after_s = ()
    release_retry_s = 0.0


def _launcher() -> EngineLauncher:
    from .launch import SglangLauncher

    return SglangLauncher()


def backend() -> EngineBackend:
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
        tested_image=(
            "lmsysorg/sglang:v0.5.23"
            "@sha256:f832b5c39559c9caa900b22ad37c76fcce66470676855c42052102c537812f1f"
        ),
        # The memory that a prefill-launched engine reserves for its CUDA graphs when it switches
        # to decode. It is a starting value: an operator raises it for a larger model.
        launch_defaults=(("NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB", "2"),),
    )
