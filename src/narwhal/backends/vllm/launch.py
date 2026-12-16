"""Launcher of vLLM engines."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from types import ModuleType
from typing import ClassVar

from ...deployment.launch_engine.backend import (
    CacheCapture,
    CacheMeasurement,
    CacheRegistration,
    EngineLauncher,
    LiveModelDimensions,
    LiveProbe,
    ModelFormats,
)
from ...deployment.launch_engine.check import CheckContext
from . import attestation, captures, dev, discovery, inspections, probe_reader
from . import check as runtime_check
from . import plan as policy
from .identity import parse_process_start
from .runtime import LAUNCHER


class VllmLauncher(
    EngineLauncher,
    CacheCapture,
    CacheMeasurement,
    CacheRegistration,
    LiveModelDimensions,
    ModelFormats,
):
    """Launch plan, runtime check and attestation captures of a vLLM engine."""

    runtime_script = LAUNCHER
    cache_hook = Path(__file__).with_name("cache_capture_hook.py")
    side_channel = "NIXL"
    api_key_env = "VLLM_API_KEY"
    image_packages = discovery.IMAGE_PACKAGES
    model_file_packages = discovery.GGUF_PLUGIN
    environment_prefixes = policy.ENV_PREFIXES
    managed_environment = frozenset(policy.MANAGED_ENV)
    launch_settings = policy.SETTINGS
    kv_cache_dtypes = policy.KV_CACHE_DTYPES
    check_summary = "Runtime identity, package pins, connector import and tokenizer passed."
    prefix_cache_name = "Prefix caching"
    launch_varying_flags = attestation.LAUNCH_VARYING_FLAGS
    fleet_settings = EngineLauncher.fleet_settings | discovery.FLEET_SETTINGS
    probe_reader: ClassVar[ModuleType] = probe_reader
    attestation: ClassVar[ModuleType] = attestation
    dev: ClassVar[ModuleType] = dev
    live_probe = LiveProbe(parse_process_start, completion=True)
    pod_inspections: ClassVar[ModuleType] = inspections

    def validate_runtime(self, runtime: dict) -> None:
        """Validate the runtime settings of a launch."""
        policy.validate_runtime(runtime)

    def discovered_runtime(
        self, observed: dict, setting: Callable[[str, str], str], connector: str
    ) -> dict:
        """Runtime settings for the discovered image and model."""
        return discovery.runtime(observed, setting)

    def sequence_limit(self, runtime: dict) -> int:
        """Maximum concurrent sequences in the runtime settings."""
        return discovery.sequence_limit(runtime)

    def engine_env(
        self, host: str, side_channel_port: int, api_key: str, bind_host: str | None = None
    ) -> dict[str, str]:
        """Environment that sets the NIXL side channel, media redirects and the engine API key."""
        return {
            "NIXL_HOST_IP": host,
            "VLLM_NIXL_SIDE_CHANNEL_HOST": host,
            "VLLM_NIXL_SIDE_CHANNEL_PORT": str(side_channel_port),
            "VLLM_MEDIA_CONNECTOR": "http",
            "VLLM_MEDIA_URL_ALLOW_REDIRECTS": "0",
            **({self.api_key_env: api_key} if api_key else {}),
        }

    def side_channel_address(self, env: Mapping[str, str]) -> tuple[str, int]:
        """Host and port of the NIXL side channel in an engine environment."""
        return env["VLLM_NIXL_SIDE_CHANNEL_HOST"], int(env["VLLM_NIXL_SIDE_CHANNEL_PORT"])

    def check_model(self, runtime: dict, model: str) -> None:
        """Check that the model is a directory or a GGUF file with its pinned plugin."""
        if not model.endswith(".gguf"):
            if not Path(model).is_dir():
                raise ValueError("vLLM launches take a model directory or a .gguf model file")
            return
        plugin = discovery.GGUF_PLUGIN
        if not runtime["expected_packages"].get(plugin):
            raise ValueError(f"GGUF launch requires a pinned {plugin} package")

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
        """Serving arguments and connector configuration of an engine."""
        return policy.serve_args(
            record,
            model=model,
            served_name=served_name,
            host=host,
            port=port,
            kv_events=kv_events,
            evict_peers=evict_peers,
        )

    def runtime_pins(self, runtime: dict) -> dict:
        """GGUF plugin digests pinned in the runtime settings."""
        return policy.runtime_pins(runtime)

    def memory_fraction(self, args: list[str]) -> str | None:
        """GPU memory fraction in the serving arguments."""
        return policy.memory_fraction(args)

    def runtime_probe(self, context: CheckContext) -> list[str]:
        """Python arguments of the runtime check."""
        return runtime_check.probe(context)

    def measure_cache(self, run: Path, plan: dict) -> None:
        """Record the KV cache layout from a sizing container."""
        captures.measure_cache(run, plan)

    def capture_cache(self, run: Path, plan: dict) -> None:
        """Record the KV cache layout of the serving container."""
        captures.capture_cache(run, plan)

    def model_dimensions(self, run: Path, plan: dict) -> None:
        """Record the model dimensions resolved by the engine image."""
        captures.model_dimensions(run, plan)

    def cache_layout(self, source: Path) -> str:
        """KV cache layout name in a layout record."""
        return captures.resolved_layout(source)

    def capture_model_dimensions(self, run: Path, out: Path) -> Path:
        """Record the model dimensions of the live engine and return the record path."""
        return attestation.capture_model_dimensions(run, out)

    def transfer_package(self, plan: dict) -> str | None:
        """Name of the NIXL package in a launch plan."""
        return attestation.nixl_package(plan)

    def check_dev_files(self, runtime: dict) -> None:
        """Check the installed GGUF plugin against the pinned digests."""
        dev.check_plugin(runtime)
