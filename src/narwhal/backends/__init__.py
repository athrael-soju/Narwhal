from __future__ import annotations

import functools
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from importlib.metadata import EntryPoint, entry_points
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..deployment.launch_engine.backend import EngineLauncher
    from ..deployment.provision.direct_start import DirectStart
    from ..engines.attestation import EngineIdentityReader
    from ..engines.connector import KvHandoff
    from ..engines.dialect import EngineDialect
    from ..engines.fabric import FabricLifecycle
    from ..engines.kv_events import KvEventDecoder
    from ..engines.metrics import EngineMetrics
    from ..engines.role_switch import RoleSwitcher

GROUP = "narwhal.backends"
DEFAULT_BACKEND = "vllm"
RETIRED_SIDE_CHANNEL_PORTS = ("NIXL_SIDE_CHANNEL_PORT", "SGLANG_BOOTSTRAP_PORT")


@dataclass(frozen=True)
class EngineBackend:
    name: str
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
    icon: bytes = field(default=b"", repr=False)
    direct: Callable[[], DirectStart] | None = field(default=None, repr=False)
    context_shortfall: int = 0
    # Tag and registry digest of the qualified engine image; "" when a release does not pin it.
    tested_image: str = ""
    # (name, value) pairs that `narwhal deploy init` writes as documented starting values.
    launch_defaults: tuple[tuple[str, str], ...] = ()

    def role_switcher(self, connector: str) -> RoleSwitcher:
        from ..engines.role_switch import FixedRoles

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
