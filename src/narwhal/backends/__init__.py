from __future__ import annotations

import functools
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from importlib.metadata import EntryPoint, entry_points
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..deployment.direct_start import DirectStart
    from ..deployment.launch_engine.backend import EngineLauncher
    from ..engines.attestation import EngineIdentityReader
    from ..engines.connector import KvHandoff
    from ..engines.dialect import EngineDialect
    from ..engines.kv_events import KvEventDecoder
    from ..engines.metrics import EngineMetrics
    from ..runtime.fabric import FabricLifecycle
    from ..runtime.role_switch import RoleSwitcher

GROUP = "narwhal.backends"
DEFAULT_BACKEND = "vllm"
# Retired names of the KV side-channel port variable, without the NARWHAL_ prefix.
RETIRED_SIDE_CHANNEL_PORTS = ("NIXL_SIDE_CHANNEL_PORT", "SGLANG_BOOTSTRAP_PORT")


@dataclass(frozen=True)
class EngineBackend:
    name: str
    # The engine's name in operator output, such as "vLLM".
    label: str
    dialect: EngineDialect
    connectors: Mapping[str, KvHandoff]
    default_connector: str
    identity: EngineIdentityReader
    kv_events: KvEventDecoder
    metrics: EngineMetrics
    fabric: FabricLifecycle
    # None for a backend whose engines the launch tools do not start.
    launcher: Callable[[], EngineLauncher] | None = field(repr=False)
    role_switch: RoleSwitcher = field(repr=False)
    # A small PNG of the engine's logo for operator views.
    icon: bytes = field(default=b"", repr=False)
    # Starts the backend's engines as plain processes for a local development fleet.
    direct: Callable[[], DirectStart] | None = field(default=None, repr=False)
    # Tokens the engine's live context falls below the context it is launched with.
    context_shortfall: int = 0
    # The engine image that the backend's release qualification ran, as a tag and a registry
    # digest. A release pins it in its manifest. It is "" for a backend that a release does not pin.
    tested_image: str = ""
    # Launch entries that the backend's discovery requires and no host provides. Each entry is a
    # (name, value) pair that `narwhal deploy init` writes as a documented starting value.
    launch_defaults: tuple[tuple[str, str], ...] = ()

    def role_switcher(self, connector: str) -> RoleSwitcher:
        from ..runtime.role_switch import FixedRoles

        switcher = self.role_switch
        if switcher.connectors is not None and connector not in switcher.connectors:
            return FixedRoles()
        return switcher

    def engine_launcher(self) -> EngineLauncher:
        if self.launcher is None:
            raise ValueError(f"backend {self.name!r} has no engine launcher")
        return self.launcher()

    def direct_start(self) -> DirectStart:
        if self.direct is None:
            raise ValueError(f"backend {self.name!r} has no direct engine start")
        return self.direct()

    def connector(self, name: str) -> KvHandoff:
        try:
            return self.connectors[name]
        except KeyError:
            raise ValueError(
                f"backend {self.name!r} has no connector {name!r}: "
                f"known ones are {', '.join(sorted(self.connectors))}"
            ) from None


@functools.cache
def _entry_points() -> dict[str, EntryPoint]:
    return {point.name: point for point in entry_points(group=GROUP)}


def names() -> list[str]:
    return sorted(_entry_points())


@functools.cache
def load(name: str) -> EngineBackend:
    point = _entry_points().get(name)
    if point is None:
        known = ", ".join(names()) or "none; reinstall the package to register them"
        raise ValueError(f"unknown engine backend {name!r}: known ones are {known}")
    backend = point.load()()
    if not isinstance(backend, EngineBackend) or backend.name != name:
        raise ValueError(f"entry point {name!r} does not build the {name!r} EngineBackend")
    return backend
