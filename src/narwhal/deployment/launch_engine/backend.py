"""Launcher interface implemented by each engine backend."""

from __future__ import annotations

import subprocess
import sys
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, ClassVar, cast

if TYPE_CHECKING:
    from ...backends import EngineBackend
    from ..attestation_contract.capture import Capture, CaptureContext
    from ..attestation_contract.document import AttestationContext, AttestationEvidence
    from .check import CheckContext
    from .settings import LaunchSettings


@dataclass(frozen=True)
class LiveProbe:
    """Live checks of an engine beyond its health, version and served model."""

    process_start: Callable[[str], float] | None
    completion: bool


class EngineLauncher(ABC):
    """Launch, check and attestation behavior of one engine backend."""

    runtime_script: ClassVar[Path]
    side_channel: ClassVar[str]
    api_key_env: ClassVar[str]
    image_packages: ClassVar[str]
    environment_prefixes: ClassVar[tuple[str, ...]]
    managed_environment: ClassVar[frozenset[str]]
    launch_settings: ClassVar[LaunchSettings]
    check_summary: ClassVar[str]
    prefix_cache_name: ClassVar[str]
    probe_reader: ClassVar[ModuleType]
    pod_inspections: ClassVar[ModuleType | None] = None
    launch_varying_flags: ClassVar[frozenset[str]]
    live_probe: ClassVar[LiveProbe]
    fleet_settings: ClassVar[frozenset[str]] = frozenset({"KV_CACHE_DTYPE"})
    kv_cache_dtypes: ClassVar[tuple[str, ...]]
    intra_host_environment: ClassVar[Mapping[str, str]] = {}
    # Engine flag that sets the port the engine binds to set up NCCL, or None for an engine
    # without one. The launch plan and the port checks include the NCCL port only with a flag.
    nccl_port_flag: ClassVar[str | None] = None
    attestation: ClassVar[ModuleType]
    dev: ClassVar[ModuleType]

    @abstractmethod
    def validate_runtime(self, runtime: dict) -> None:
        """Reject a runtime record that the engine cannot launch."""
        ...

    @abstractmethod
    def discovered_runtime(
        self, observed: dict, setting: Callable[[str, str], str], connector: str
    ) -> dict:
        """Runtime record built from the values observed on an engine host."""
        ...

    @abstractmethod
    def sequence_limit(self, runtime: dict) -> int:
        """Concurrent sequence limit of a runtime record."""
        ...

    @abstractmethod
    def engine_env(
        self, host: str, side_channel_port: int, api_key: str, bind_host: str | None = None
    ) -> dict[str, str]:
        """Environment variables that give the engine its side channel and API key."""
        ...

    @abstractmethod
    def side_channel_address(self, env: Mapping[str, str]) -> tuple[str, int]:
        """Host and port of the side channel in an engine environment."""
        ...

    @abstractmethod
    def serve(
        self,
        record: dict,
        *,
        model: str,
        served_name: str,
        host: str,
        port: int,
        kv_events: dict | None,
        evict_peers: bool,
    ) -> tuple[list[str], dict]:
        """Engine arguments and connector record of one launch."""
        ...

    def config_files(self, record: dict, directory: str) -> tuple[dict[str, str], list[str]]:
        """Configuration files of the engine and the arguments that name them."""
        return {}, []

    def runtime_pins(self, runtime: dict) -> dict:
        """Runtime values pinned in the launch plan."""
        return {}

    @abstractmethod
    def memory_fraction(self, args: list[str]) -> str | None:
        """GPU memory fraction in the engine arguments, when one is set."""
        ...

    @abstractmethod
    def runtime_probe(self, context: CheckContext) -> list[str]:
        """Arguments of the runtime check run by the Python of the engine."""
        ...

    def attestation_captures(self, context: CaptureContext) -> list[Capture]:
        """Captures taken from the live engine for its attestation."""
        return cast("list[Capture]", self.attestation.attestation_captures(context))

    @abstractmethod
    def transfer_package(self, plan: dict) -> str | None:
        """Name of the package that transfers KV, when the plan pins one."""
        ...

    def attestation_evidence(self, context: AttestationContext) -> AttestationEvidence:
        """Evidence of the engine for its attestation document."""
        return cast("AttestationEvidence", self.attestation.attestation_evidence(context))

    def dev_runtime(self, template: dict, model_dir: Path, memory_fraction: float) -> dict:
        """Runtime record of an engine in a development fleet."""
        return cast(dict, self.dev.runtime(template, model_dir, memory_fraction))

    def check_dev_imports(self, runtime: dict) -> None:
        """Check that the engine packages import on the development machine."""
        self.dev.check_imports()

    def check_dev_files(self, runtime: dict) -> None:
        """Check the files that an engine of a development fleet needs."""
        return None


class CacheCapture(ABC):
    """Engine backend that captures the cache layout of a serving engine."""

    cache_hook: ClassVar[Path]
    native_capture: ClassVar[bool] = False

    @abstractmethod
    def capture_cache(self, run: Path, plan: dict) -> None:
        """Capture cache-layout.json from the serving engine of a checked plan."""
        ...


class TransferMeasurement(ABC):
    """Engine backend that ships a tool to measure KV transfer."""

    transfer_tool: ClassVar[Path]


class CacheMeasurement(ABC):
    """Engine backend that sizes its cache in a temporary container."""

    @abstractmethod
    def measure_cache(self, run: Path, plan: dict) -> None:
        """Size the cache in a temporary container and write cache-layout.json."""
        ...


class CacheRegistration(ABC):
    """Engine backend that resolves a cache layout from a capture file."""

    @abstractmethod
    def cache_layout(self, source: Path) -> str:
        """Resolved cache layout of a capture file."""
        ...


class LiveModelDimensions(ABC):
    """Engine backend that reads the model dimensions through a checked plan."""

    @abstractmethod
    def model_dimensions(self, run: Path, plan: dict) -> None:
        """Inspect the model dimensions of a checked plan and write model-dimensions.json."""
        ...

    @abstractmethod
    def capture_model_dimensions(self, run: Path, out: Path) -> Path:
        """Path of the model dimensions record captured for a launch directory."""
        ...


class ModelFormats(ABC):
    """Engine backend that loads model files as well as model directories."""

    model_file_packages: ClassVar[str | None] = None

    @abstractmethod
    def check_model(self, runtime: dict, model: str) -> None:
        """Reject a model path that the engine cannot load."""
        ...


def cache_capture(engine: EngineLauncher) -> CacheCapture | None:
    """Cache capture interface of an engine, when it has one."""
    return engine if isinstance(engine, CacheCapture) else None


def transfer_measurement(engine: EngineLauncher) -> TransferMeasurement | None:
    """Transfer measurement interface of an engine, when it has one."""
    return engine if isinstance(engine, TransferMeasurement) else None


def run_import_check(script: str, label: str, *, traceback_fails: bool = False) -> None:
    """Run an import script in a fresh interpreter and raise when it fails."""
    try:
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        detail = exc.stderr[-800:] if isinstance(exc, subprocess.CalledProcessError) else str(exc)
        raise ValueError(f"native {label} import failed: {detail}") from exc
    if traceback_fails and result.stderr and "Traceback" in result.stderr:
        raise ValueError(f"native {label} import reported: {result.stderr[-800:]}")


def engine_backend(name: str | None = None) -> EngineBackend:
    """Engine backend with the given name, or the default backend."""
    from ...backends import DEFAULT_BACKEND, load

    return load(name or DEFAULT_BACKEND)


def launcher(name: str | None = None) -> EngineLauncher:
    """Launcher of the named engine backend."""
    return engine_backend(name).engine_launcher()


def plan_launcher(plan: Mapping) -> EngineLauncher:
    """Launcher of the engine backend named in a launch plan."""
    return launcher(plan.get("engine"))
