"""Launch settings, runtime validation and serving arguments of SGLang."""

from __future__ import annotations

import math
import re

from ...deployment.launch_engine.plan import (
    check_environment,
    check_extra_args,
    check_media_support,
    check_versions_and_dtype,
    option,
)
from ...deployment.launch_engine.settings import LaunchSettings, Setting, check_settings, switch
from ...deployment.launch_engine.settings import serve_args as render

CONNECTORS = ("mooncake",)
ROLE_SWITCH_CONNECTORS = CONNECTORS
TRANSFER_PACKAGES = {"mooncake": "mooncake-transfer-engine"}
CUDA_BUILD_SUFFIX = r"-cu(?:da)?[0-9]+"
_CUDA_BUILD = re.compile(CUDA_BUILD_SUFFIX)
PAGE_SIZE = 1
ATTENTION_BACKEND = "triton"
MAX_RUNNING_REQUESTS = 256
KV_CACHE_DTYPES = ("auto", "fp8_e4m3")
BOOTSTRAP_TIMEOUT_S = 30
NCCL_PORT_FLAG = "--nccl-port"
VALUE_OPTIONS = {
    "--mem-fraction-static",
    "--chunked-prefill-size",
    "--max-total-tokens",
    "--max-prefill-tokens",
    "--reasoning-parser",
    "--tool-call-parser",
    "--load-format",
    "--disaggregation-ib-device",
    "--mamba-ssm-dtype",
    "--max-mamba-cache-size",
    "--mamba-radix-cache-strategy",
    "--decode-attention-backend",
    NCCL_PORT_FLAG,
}
FLAG_OPTIONS = {
    "--trust-remote-code",
    "--disable-decode-cuda-graph",
    "--disable-prefill-cuda-graph",
    "--enable-mixed-chunk",
    "--disable-overlap-schedule",
}
INTRA_HOST_ENV = {
    "MOONCAKE_PROTOCOL": "nvlink_intra",
    "SGLANG_MOONCAKE_CUSTOM_MEM_POOL": "INTRA_NODE_NVLINK",
    "MC_INTRANODE_NVLINK": "1",
}
MANAGED_ENV = {
    "CUDA_VISIBLE_DEVICES",
    "UCX_NET_DEVICES",
    "UCX_TLS",
    "UCX_SHM_DEVICES",
    "UCX_TCP_PORT_RANGE",
    "SGLANG_HOST_IP",
    "SGLANG_DISAGGREGATION_BOOTSTRAP_TIMEOUT",
    "NARWHAL_SGLANG_BOOTSTRAP_HOST",
    "NARWHAL_SGLANG_BOOTSTRAP_PORT",
    "NARWHAL_SGLANG_API_KEY",
}
ENV_PREFIXES = ("SGLANG_", "MOONCAKE_", "MC_", "UCX_", "NIXL_", "NCCL_", "PYTORCH_", "SAFETENSORS_")
SETTINGS = LaunchSettings(
    entrypoint=("-m", "launch_engine", "serve"),
    model_flag="--model-path",
    tensor_parallel_flag="--tp-size",
    kv_events_flag="--kv-events-config",
    remote_code_flag="--trust-remote-code",
    kv_events_fields={},
    settings={
        "block_size": Setting(flag="--page-size", fixed=PAGE_SIZE),
        "max_sequences": Setting(
            flag="--max-running-requests",
            default=MAX_RUNNING_REQUESTS,
            maximum=MAX_RUNNING_REQUESTS,
        ),
        "context_length": Setting(flag="--context-length"),
        "tokenizer": Setting(flag="--tokenizer-path"),
        "prefix_caching": Setting(off=("--disable-radix-cache",), default=True),
        "kv_events": Setting(default=True),
    },
)


def connector(runtime: dict) -> str:
    """Connector named in the runtime settings."""
    return runtime.get("connector", CONNECTORS[0])


def validate_runtime(runtime: dict) -> None:
    """Validate the runtime settings of an SGLang launch."""
    name = connector(runtime)
    if name not in CONNECTORS:
        raise ValueError(f"runtime.connector must be one of {', '.join(CONNECTORS)}")
    packages = runtime.get("expected_packages", {})
    if not packages.get("sglang") or transfer_package(name, packages) is None:
        raise ValueError(
            f"runtime.expected_packages requires pinned sglang and {TRANSFER_PACKAGES[name]} "
            "versions"
        )
    check_versions_and_dtype(runtime, KV_CACHE_DTYPES)
    check_media_support(runtime)
    if "role" in runtime:
        raise ValueError(f"runtime.role is set by the router for {name} engines")
    memory = runtime.get("decode_cuda_graph_memory_gb")
    if (
        not isinstance(memory, int | float)
        or isinstance(memory, bool)
        or not math.isfinite(memory)
        or memory <= 0
    ):
        raise ValueError(
            "runtime.decode_cuda_graph_memory_gb must be positive; a prefill-launched "
            "engine reserves it when it switches to decode"
        )
    check_settings(runtime, SETTINGS)
    args = runtime.get("extra_args", [])
    check_extra_args(args, VALUE_OPTIONS, FLAG_OPTIONS)
    repeated = sorted(
        {arg for arg in args if arg in VALUE_OPTIONS | FLAG_OPTIONS and args.count(arg) > 1}
    )
    if repeated:
        raise ValueError(f"runtime.extra_args repeats {', '.join(repeated)}")
    nccl = option(args, NCCL_PORT_FLAG)
    if nccl is not None and not (nccl.isdecimal() and 1 <= int(nccl) <= 65535):
        raise ValueError(f"runtime.extra_args sets {NCCL_PORT_FLAG} to {nccl}, not a TCP port")
    check_environment(runtime.get("environment", {}), MANAGED_ENV, ENV_PREFIXES)


def transfer_package(connector_name: str, packages: dict) -> str | None:
    """Name of the pinned transfer engine package of a connector."""
    base = TRANSFER_PACKAGES[connector_name]
    pinned = [
        name
        for name in packages
        if name == base or (name.startswith(base) and _CUDA_BUILD.fullmatch(name[len(base) :]))
    ]
    return pinned[0] if len(pinned) == 1 and packages[pinned[0]] else None


def serve_args(
    record: dict,
    *,
    model: str,
    served_name: str,
    host: str,
    port: int,
    kv_events: dict | None,
) -> tuple[list[str], dict]:
    """Serving arguments and transfer settings of an engine."""
    runtime = record["runtime"]
    name = connector(runtime)
    role = "prefill"
    transfer = {
        "transfer_backend": name,
        "launch_role": role,
        "role_switch": True,
        "decode_cuda_graph_memory_gb": float(runtime["decode_cuda_graph_memory_gb"]),
        "max_running_requests_set": "max_sequences" in runtime,
    }
    args = render(
        record,
        SETTINGS,
        (
            "common",
            "block_size",
            ("--attention-backend", ATTENTION_BACKEND),
            "max_sequences",
            (
                "--stream-interval",
                "1",
                "--enable-metrics",
                "--enable-cache-report",
                "--disaggregation-mode",
                role,
                "--disaggregation-transfer-backend",
                name,
                "--enable-pd-role-switch",
            ),
            ("--disaggregation-decode-enable-radix-cache",)
            if switch(runtime, SETTINGS, "prefix_caching")
            else (),
            "context_length",
            "tokenizer",
            "prefix_caching",
            "kv_events",
            "extra",
        ),
        model=model,
        served_name=served_name,
        host=host,
        port=port,
        kv_events=kv_events,
    )
    return args, transfer


def memory_fraction(args: list[str]) -> str | None:
    """GPU memory fraction in the serving arguments."""
    return option(args, "--mem-fraction-static")
