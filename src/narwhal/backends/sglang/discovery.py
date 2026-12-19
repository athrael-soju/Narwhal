"""Runtime settings of an SGLang launch, derived from the discovered image and model."""

from __future__ import annotations

import re
from collections.abc import Callable

from ...deployment.launch_engine.plan import (
    discovered_launch_settings,
    discovered_record,
    discovered_settings,
)
from ...deployment.launch_engine.settings import count
from .plan import (
    BACKEND_PAGE_SIZES,
    CUDA_BUILD_SUFFIX,
    MAX_RUNNING_REQUESTS,
    PAGE_SIZE,
    SETTINGS,
    TRANSFER_PACKAGES,
)

DECODE_ATTENTION_BACKEND = "flashinfer"
PREFILL_ATTENTION_BACKEND = "trtllm_mha"
FALLBACK_PREFILL_ATTENTION_BACKEND = "flashinfer"
OVERLAP_RELEASE = (0, 5, 23)
PAGED_RELEASE = (1, 0, 0)
RELEASE_PAGE_SIZE = 64
# SGLang picks trtllm_mha itself only on compute capability 10: B100, B200, GB200, B300, GB300.
BLACKWELL = re.compile(r"\bG?B[123]00\b")

IMAGE_PACKAGES = "sglang|torch|" + "|".join(
    f"{re.escape(name)}(?:{CUDA_BUILD_SUFFIX})?" for name in TRANSFER_PACKAGES.values()
)


def runtime(observed: dict, setting: Callable[[str, str], str], connector: str) -> dict:
    """Runtime settings for the discovered image, model and launch settings."""
    dtype, context_length, args, environment, _ = discovered_settings(observed, setting, [])
    fields = discovered_launch_settings(setting)
    if observed.get("requires_trust_remote_code") and "--trust-remote-code" not in args:
        args.append("--trust-remote-code")
    version = observed["packages"].get("sglang", "")
    current = at_least(version, OVERLAP_RELEASE)
    paged = at_least(version, PAGED_RELEASE)
    gpus = observed.get("gpus") or ()
    blackwell = bool(gpus) and all(BLACKWELL.search(str(gpu.get("name", ""))) for gpu in gpus)
    block = setting("BLOCK_SIZE", str(RELEASE_PAGE_SIZE) if paged and blackwell else "")
    page = int(block) if block else PAGE_SIZE
    if current and "--decode-attention-backend" not in args:
        args += ["--decode-attention-backend", DECODE_ATTENTION_BACKEND]
    if paged and "--prefill-attention-backend" not in args:
        backend = PREFILL_ATTENTION_BACKEND
        if not blackwell or page not in BACKEND_PAGE_SIZES[backend]:
            backend = FALLBACK_PREFILL_ATTENTION_BACKEND
        args += ["--prefill-attention-backend", backend]
    if (
        not current
        and observed.get("conv_state_layers")
        and fields.get("prefix_caching") is not False
        and "--mamba-radix-cache-strategy" not in args
    ):
        args += ["--mamba-radix-cache-strategy", "no_buffer"]
        if "--disable-overlap-schedule" not in args:
            args.append("--disable-overlap-schedule")
    record = discovered_record(
        "sglang", connector, observed, dtype, context_length, fields, setting
    )
    if block:
        record["block_size"] = page
    memory = setting("DECODE_CUDA_GRAPH_MEMORY_GB", "")
    if not memory:
        raise ValueError(
            "set the spec.engines.launch entry NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB for "
            f"{connector} engines"
        )
    record["decode_cuda_graph_memory_gb"] = float(memory)
    return {**record, "environment": environment, "extra_args": args}


def at_least(version: str, release: tuple[int, int, int]) -> bool:
    """Whether a version is at least a release, with the pre-releases of that release excluded."""
    match = re.fullmatch(r"v?(\d+)\.(\d+)(?:\.(\d+))?(.*)", version.split("+")[0].strip().lower())
    if match is None:
        return False
    major, minor, patch, rest = match.groups()
    numbers = (int(major), int(minor), int(patch or 0))
    early = re.match(r"[-_.]?(a|b|c|rc|alpha|beta|pre|preview|dev)", rest) is not None
    return numbers > release or (numbers == release and not early)


def sequence_limit(runtime: dict) -> int:
    """Maximum running requests in the runtime settings."""
    return count(runtime, SETTINGS, "max_sequences") or MAX_RUNNING_REQUESTS
