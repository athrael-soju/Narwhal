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
    process_start: Callable[[str], float] | None
    completion: bool


class EngineLauncher(ABC):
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
    fleet_settings: ClassVar[frozenset[str]] = frozenset()
    intra_host_environment: ClassVar[Mapping[str, str]] = {}
    attestation: ClassVar[ModuleType]
    dev: ClassVar[ModuleType]

    @abstractmethod
    def validate_runtime(self, runtime: dict) -> None: ...

    @abstractmethod
    def discovered_runtime(
        self, observed: dict, setting: Callable[[str, str], str], connector: str
    ) -> dict: ...

    @abstractmethod
    def sequence_limit(self, runtime: dict) -> int: ...

    @abstractmethod
    def engine_env(
        self, host: str, side_channel_port: int, api_key: str, bind_host: str | None = None
    ) -> dict[str, str]: ...

    @abstractmethod
    def side_channel_address(self, env: Mapping[str, str]) -> tuple[str, int]: ...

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
    ) -> tuple[list[str], dict]: ...

    def config_files(self, record: dict, directory: str) -> tuple[dict[str, str], list[str]]:
        return {}, []

    def runtime_pins(self, runtime: dict) -> dict:
        return {}

    @abstractmethod
    def memory_fraction(self, args: list[str]) -> str | None: ...

    @abstractmethod
    def runtime_probe(self, context: CheckContext) -> list[str]: ...

    def attestation_captures(self, context: CaptureContext) -> list[Capture]:
        return cast("list[Capture]", self.attestation.attestation_captures(context))

    @abstractmethod
    def transfer_package(self, plan: dict) -> str | None: ...

    def attestation_evidence(self, context: AttestationContext) -> AttestationEvidence:
        return cast("AttestationEvidence", self.attestation.attestation_evidence(context))

    def dev_runtime(self, template: dict, model_dir: Path, memory_fraction: float) -> dict:
        return cast(dict, self.dev.runtime(template, model_dir, memory_fraction))

    def check_dev_imports(self, runtime: dict) -> None:
        self.dev.check_imports()

    def check_dev_files(self, runtime: dict) -> None:
        return None


class CacheCapture(ABC):
    cache_hook: ClassVar[Path]
    native_capture: ClassVar[bool] = False

    @abstractmethod
    def capture_cache(self, run: Path, plan: dict) -> None: ...


class TransferMeasurement(ABC):
    transfer_tool: ClassVar[Path]


class CacheMeasurement(ABC):
    @abstractmethod
    def measure_cache(self, run: Path, plan: dict) -> None: ...


class CacheRegistration(ABC):
    @abstractmethod
    def cache_layout(self, source: Path) -> str: ...


class LiveModelDimensions(ABC):
    @abstractmethod
    def model_dimensions(self, run: Path, plan: dict) -> None: ...

    @abstractmethod
    def capture_model_dimensions(self, run: Path, out: Path) -> Path: ...


class ModelFormats(ABC):
    model_file_packages: ClassVar[str | None] = None

    @abstractmethod
    def check_model(self, runtime: dict, model: str) -> None: ...


def cache_capture(engine: EngineLauncher) -> CacheCapture | None:
    return engine if isinstance(engine, CacheCapture) else None


def transfer_measurement(engine: EngineLauncher) -> TransferMeasurement | None:
    return engine if isinstance(engine, TransferMeasurement) else None


def run_import_check(script: str, label: str, *, traceback_fails: bool = False) -> None:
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
    from ...backends import DEFAULT_BACKEND, load

    return load(name or DEFAULT_BACKEND)


def launcher(name: str | None = None) -> EngineLauncher:
    return engine_backend(name).engine_launcher()


def plan_launcher(plan: Mapping) -> EngineLauncher:
    return launcher(plan.get("engine"))
