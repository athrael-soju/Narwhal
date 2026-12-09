"""Runtime settings of a TensorRT-LLM launch, derived from the discovered image and model."""

from __future__ import annotations

from collections.abc import Callable

from ...deployment.launch_engine.plan import (
    discovered_launch_settings,
    discovered_record,
    discovered_settings,
)
from .plan import sequence_limit as plan_sequence_limit

IMAGE_PACKAGES = "tensorrt_llm|torch"


def runtime(observed: dict, setting: Callable[[str, str], str], connector: str) -> dict:
    """Runtime settings for the discovered image, model and launch settings."""
    dtype, context_length, args, environment, _ = discovered_settings(observed, setting, [])
    fields = discovered_launch_settings(setting)
    if fields.pop("kv_events", False):
        raise ValueError(
            "set the spec.engines.launch entry NARWHAL_KV_EVENTS to false: TensorRT-LLM publishes "
            "no cache-event stream"
        )
    if observed.get("requires_trust_remote_code") and "--trust_remote_code" not in args:
        args.append("--trust_remote_code")
    guided = setting("GUIDED_DECODING", "")
    if guided not in ("", "true", "false"):
        raise ValueError(
            "set the spec.engines.launch entry NARWHAL_GUIDED_DECODING to true or false"
        )
    if guided:
        fields["guided_decoding"] = guided == "true"
    record = discovered_record(
        "trtllm", connector, observed, dtype, context_length, fields, setting
    )
    return {**record, "environment": environment, "extra_args": args}


def sequence_limit(runtime: dict) -> int:
    """Maximum batch size in the runtime settings."""
    return plan_sequence_limit(runtime)
