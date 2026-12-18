"""Launcher of SGLang engines."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from types import ModuleType
from typing import ClassVar

from ...deployment.launch_engine.backend import (
    EngineLauncher,
    LiveProbe,
    TransferMeasurement,
)
from ...deployment.launch_engine.check import CheckContext, launcher_probe
from . import attestation, dev, discovery, probe_reader
from . import plan as policy
from .runtime import API_KEY_ENV, BOOTSTRAP_PORT_ENV, LAUNCHER

BOOTSTRAP_HOST_ENV = "NARWHAL_SGLANG_BOOTSTRAP_HOST"


class SglangLauncher(EngineLauncher, TransferMeasurement):
    """Launch plan, runtime check and attestation captures of an SGLang engine."""

    runtime_script = LAUNCHER
    transfer_tool = Path(__file__).with_name("transfer_measure.py")
    side_channel = "bootstrap"
    api_key_env = API_KEY_ENV
    image_packages = discovery.IMAGE_PACKAGES
    environment_prefixes = policy.ENV_PREFIXES
    managed_environment = frozenset(policy.MANAGED_ENV)
    launch_settings = policy.SETTINGS
    kv_cache_dtypes = policy.KV_CACHE_DTYPES
    check_summary = "Runtime identity, package pins and server arguments passed."
    prefix_cache_name = "The radix cache"
    launch_varying_flags = attestation.LAUNCH_VARYING_FLAGS
    intra_host_environment = policy.INTRA_HOST_ENV
    nccl_port_flag = policy.NCCL_PORT_FLAG
    probe_reader: ClassVar[ModuleType] = probe_reader
    attestation: ClassVar[ModuleType] = attestation
    dev: ClassVar[ModuleType] = dev
    live_probe = LiveProbe(None, completion=False)

    def validate_runtime(self, runtime: dict) -> None:
        """Validate the runtime settings of a launch."""
        policy.validate_runtime(runtime)

    def discovered_runtime(
        self, observed: dict, setting: Callable[[str, str], str], connector: str
    ) -> dict:
        """Runtime settings for the discovered image and model."""
        return discovery.runtime(observed, setting, connector)

    def sequence_limit(self, runtime: dict) -> int:
        """Maximum running requests in the runtime settings."""
        return discovery.sequence_limit(runtime)

    def engine_env(
        self, host: str, side_channel_port: int, api_key: str, bind_host: str | None = None
    ) -> dict[str, str]:
        """Environment that sets the bootstrap address and the API key of an engine."""
        bootstrap = host if bind_host in (None, "0.0.0.0", "::") else bind_host
        return {
            BOOTSTRAP_HOST_ENV: bootstrap,
            BOOTSTRAP_PORT_ENV: str(side_channel_port),
            "SGLANG_HOST_IP": host,
            "SGLANG_DISAGGREGATION_BOOTSTRAP_TIMEOUT": str(policy.BOOTSTRAP_TIMEOUT_S),
            **({self.api_key_env: api_key} if api_key else {}),
        }

    def side_channel_address(self, env: Mapping[str, str]) -> tuple[str, int]:
        """Host and port of the bootstrap server in an engine environment."""
        return env[BOOTSTRAP_HOST_ENV], int(env[BOOTSTRAP_PORT_ENV])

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
        return policy.serve_args(
            record, model=model, served_name=served_name, host=host, port=port, kv_events=kv_events
        )

    def memory_fraction(self, args: list[str]) -> str | None:
        """GPU memory fraction in the serving arguments."""
        return policy.memory_fraction(args)

    def runtime_probe(self, context: CheckContext) -> list[str]:
        """Python arguments of the runtime check."""
        return launcher_probe(context)

    def transfer_package(self, plan: dict) -> str | None:
        """Name of the transfer engine package pinned in a launch plan."""
        return policy.transfer_package(
            plan["connector"]["transfer_backend"], plan["expected_packages"]
        )
