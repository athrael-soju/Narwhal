"""Runtime settings of a vLLM launch, derived from the discovered image and model."""

from __future__ import annotations

import re
from collections.abc import Callable

from ...deployment.launch_engine.plan import (
    DEFAULT_KV_CACHE_DTYPE,
    MODEL_MOUNT,
    discovered_launch_settings,
    discovered_settings,
)
from .plan import GGUF_PLUGIN_PINS

IMAGE_PACKAGES = r"vllm|torch|nixl|nixl-rocm"
GGUF_PLUGIN = "vllm-gguf-plugin"
DEFAULT_ARGS = ["--gpu-memory-utilization", "0.9"]
GGUF_ARGS = (("--load-format", "gguf"), ("--hf-config-path", MODEL_MOUNT))
EAGER = "--enforce-eager"
LANGUAGE_MODEL_ONLY = "--language-model-only"
FLEET_SETTINGS = frozenset({"LANGUAGE_MODEL_ONLY"})


def runtime(observed: dict, setting: Callable[[str, str], str]) -> dict:
    """Runtime settings for the discovered image, model and launch settings."""
    dtype, context_length, args, environment, overrides = discovered_settings(
        observed, setting, DEFAULT_ARGS
    )
    if observed.get("requires_trust_remote_code") and "--trust-remote-code" not in args:
        args.append("--trust-remote-code")
    if observed.get("conv_state_layers"):
        if (
            "VLLM_SSM_CONV_STATE_LAYOUT" in overrides
            and overrides["VLLM_SSM_CONV_STATE_LAYOUT"] != "DS"
        ):
            raise ValueError("convolutional SSM transfer requires VLLM_SSM_CONV_STATE_LAYOUT=DS")
        environment["VLLM_SSM_CONV_STATE_LAYOUT"] = "DS"
    launch = discovered_launch_settings(setting)
    text_only = setting("LANGUAGE_MODEL_ONLY", "")
    if text_only not in ("", "true", "false"):
        raise ValueError(
            "set the spec.engines.launch entry NARWHAL_LANGUAGE_MODEL_ONLY to true or false"
        )
    if observed.get("model_file"):
        if not observed["model_file"].endswith(".gguf"):
            raise ValueError("set NARWHAL_MODEL_PATH to a .gguf file")
        if not observed["packages"].get(GGUF_PLUGIN):
            raise ValueError(f"a GGUF model requires {GGUF_PLUGIN} in the engine image")
        for flag, value in GGUF_ARGS:
            if flag not in args:
                args.extend((flag, value))
        # CUDA graph capture can crash the GGUF plugin on mixture-of-experts models.
        if not setting("ENGINE_ARGS", "") and EAGER not in args:
            args.append(EAGER)
        if observed.get("multimodal") and text_only != "false" and LANGUAGE_MODEL_ONLY not in args:
            args.append(LANGUAGE_MODEL_ONLY)
        launch.setdefault("tokenizer", MODEL_MOUNT)
        for name in GGUF_PLUGIN_PINS:
            pinned = setting(name.upper(), "")
            if not re.fullmatch(r"[0-9a-f]{64}", pinned):
                raise ValueError(
                    "set the spec.engines.launch entry NARWHAL_GGUF_PLUGIN_PYTHON_SHA256 and the "
                    "spec.engines.launch entry NARWHAL_GGUF_PLUGIN_EXTENSION_SHA256 to the SHA-256 "
                    "digests of the qualified GGUF plugin"
                )
            launch[name] = pinned
    return {
        "expected_packages": observed["packages"],
        "model_dtype": dtype,
        "kv_cache_dtype": setting("KV_CACHE_DTYPE", DEFAULT_KV_CACHE_DTYPE),
        "block_size": int(setting("BLOCK_SIZE", "128")),
        "context_length": context_length,
        "max_sequences": int(setting("MAX_SEQUENCES", "64")),
        **launch,
        "environment": environment,
        "extra_args": args,
    }


def sequence_limit(runtime: dict) -> int:
    """Maximum concurrent sequences in the runtime settings."""
    if "max_sequences" not in runtime:
        raise ValueError("runtime.max_sequences is required")
    return int(runtime["max_sequences"])
