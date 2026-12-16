"""Launcher of TensorRT-LLM engines."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from types import ModuleType
from typing import ClassVar

from ...deployment.launch_engine.backend import CacheCapture, EngineLauncher, LiveProbe
from ...deployment.launch_engine.check import CheckContext, launcher_probe
from . import attestation, captures, dev, discovery, probe_reader
from . import plan as policy
from .runtime import API_KEY_ENV, LAUNCHER

SIDE_CHANNEL_HOST_ENV = "NARWHAL_TRTLLM_TRANSFER_HOST"
SIDE_CHANNEL_PORT_ENV = "NARWHAL_TRTLLM_TRANSFER_PORT"


class TrtllmLauncher(EngineLauncher, CacheCapture):
    """Launch plan, runtime check and attestation captures of a TensorRT-LLM engine."""

    runtime_script = LAUNCHER
    cache_hook = Path(__file__).with_name("cache_capture_hook.py")
    native_capture = True
    side_channel = "transfer"
    api_key_env = API_KEY_ENV
    image_packages = discovery.IMAGE_PACKAGES
    environment_prefixes = policy.ENV_PREFIXES
    managed_environment = frozenset(policy.MANAGED_ENV)
    launch_settings = policy.SETTINGS
    kv_cache_dtypes = policy.KV_CACHE_DTYPES
    check_summary = "Runtime identity, package pins and server configuration passed."
    prefix_cache_name = "KV block reuse"
    launch_varying_flags = attestation.LAUNCH_VARYING_FLAGS
    probe_reader: ClassVar[ModuleType] = probe_reader
    attestation: ClassVar[ModuleType] = attestation
    dev: ClassVar[ModuleType] = dev
    live_probe = LiveProbe(None, completion=True)

    def validate_runtime(self, runtime: dict) -> None:
        """Validate the runtime settings of a launch."""
        policy.validate_runtime(runtime)

    def discovered_runtime(
        self, observed: dict, setting: Callable[[str, str], str], connector: str
    ) -> dict:
        """Runtime settings for the discovered image and model."""
        return discovery.runtime(observed, setting, connector)

    def sequence_limit(self, runtime: dict) -> int:
        """Maximum batch size in the runtime settings."""
        return discovery.sequence_limit(runtime)

    def engine_env(
        self, host: str, side_channel_port: int, api_key: str, bind_host: str | None = None
    ) -> dict[str, str]:
        """Environment that sets the transfer address and the API key of an engine."""
        return {
            SIDE_CHANNEL_HOST_ENV: host,
            SIDE_CHANNEL_PORT_ENV: str(side_channel_port),
            **({self.api_key_env: api_key} if api_key else {}),
        }

    def side_channel_address(self, env: Mapping[str, str]) -> tuple[str, int]:
        """Host and port of the KV transfer in an engine environment."""
        return env[SIDE_CHANNEL_HOST_ENV], int(env[SIDE_CHANNEL_PORT_ENV])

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
        """Serving arguments and transfer settings of an engine."""
        args = policy.serve_args(record, model=model, served_name=served_name, host=host, port=port)
        return args, policy.transfer(record["runtime"])

    def config_files(self, record: dict, directory: str) -> tuple[dict[str, str], list[str]]:
        """Engine configuration file of a launch and the argument that names it."""
        return policy.config_files(record, directory)

    def memory_fraction(self, args: list[str]) -> str | None:
        """GPU memory fraction in the serving arguments."""
        return policy.memory_fraction(args)

    def runtime_probe(self, context: CheckContext) -> list[str]:
        """Python arguments of the runtime check."""
        return launcher_probe(context)

    def capture_cache(self, run: Path, plan: dict) -> None:
        """Record the KV cache layout of the serving engine."""
        captures.capture_cache(run, plan)

    def transfer_package(self, plan: dict) -> str | None:
        """Name of the package that carries the KV transfer."""
        return "tensorrt_llm" if plan["expected_packages"].get("tensorrt_llm") else None
