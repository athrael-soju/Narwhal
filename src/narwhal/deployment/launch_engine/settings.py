"""Mapping of runtime settings to the launch flags of an engine."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

COUNTS = ("context_length", "max_sequences", "block_size")
SWITCHES = ("prefix_caching", "kv_events")
NAMES = (*COUNTS, *SWITCHES, "tokenizer")
KV_SIDE_CHANNEL_PORT_ENV = "NARWHAL_KV_SIDE_CHANNEL_PORT"
NCCL_PORT_ENV = "NARWHAL_NCCL_PORT"


@dataclass(frozen=True)
class Setting:
    """Launch flag, default and bounds of one runtime setting."""

    flag: str | None = None
    on: tuple[str, ...] = ()
    off: tuple[str, ...] = ()
    default: int | bool | None = None
    fixed: int | None = None
    minimum: int | None = 1
    maximum: int | None = None
    required: bool = False


@dataclass(frozen=True)
class LaunchSettings:
    """Launch flags of an engine for its model, parallelism, cache events and settings."""

    entrypoint: tuple[str, ...]
    model_flag: str
    tensor_parallel_flag: str
    kv_events_flag: str
    remote_code_flag: str
    kv_events_fields: Mapping[str, object]
    settings: Mapping[str, Setting] = field(default_factory=dict)


def mapped_flags(mapping: LaunchSettings) -> dict[str, str]:
    """Runtime setting behind each launch flag of an engine."""
    flags = {mapping.kv_events_flag: "kv_events"}
    for name, setting in mapping.settings.items():
        for flag in (setting.flag, *setting.on[:1], *setting.off[:1]):
            if flag:
                flags[flag] = name
    return flags


def check_settings(runtime: dict, mapping: LaunchSettings) -> None:
    """Reject runtime settings that are out of bounds or repeated in extra_args."""
    extra = runtime.get("extra_args", [])
    flags = mapped_flags(mapping)
    for arg in extra:
        if arg in flags:
            raise ValueError(f"runtime.extra_args sets {arg}, which runtime.{flags[arg]} sets")
    for name, setting in mapping.settings.items():
        if name not in runtime:
            if setting.required:
                raise ValueError(f"runtime.{name} is required")
            continue
        value = runtime[name]
        if name in SWITCHES:
            if type(value) is not bool:
                raise ValueError(f"runtime.{name} must be true or false")
        elif name == "tokenizer":
            if (
                not isinstance(value, str)
                or not value.strip()
                or "\n" in value
                or value.startswith("-")
            ):
                raise ValueError("runtime.tokenizer must name the tokenizer path")
        elif (
            type(value) is not int
            or (setting.minimum is not None and value < setting.minimum)
            or (setting.maximum is not None and value > setting.maximum)
        ):
            bounds = f"at least {setting.minimum}" if setting.minimum is not None else "an integer"
            if setting.maximum is not None:
                bounds = f"from {setting.minimum} to {setting.maximum}"
            raise ValueError(f"runtime.{name} must be {bounds}")
        if setting.fixed is not None and value != setting.fixed:
            raise ValueError(f"runtime.{name} must be {setting.fixed}")
    if runtime.get("kv_events") is True and not switch(runtime, mapping, "prefix_caching"):
        raise ValueError("runtime.kv_events requires prefix caching")


def switch(runtime: dict, mapping: LaunchSettings, name: str) -> bool:
    """Whether a switch setting is on, from the runtime record or the engine default."""
    if name in runtime:
        return bool(runtime[name])
    return mapping.settings[name].default is not False


def count(runtime: dict, mapping: LaunchSettings, name: str) -> int | None:
    """Value of a count setting, from the runtime record or the engine default."""
    setting = mapping.settings[name]
    if name in runtime:
        return int(runtime[name])
    if setting.fixed is not None:
        return setting.fixed
    return setting.default if isinstance(setting.default, int) else None


def _always(setting: Setting) -> bool:
    return setting.flag is not None and (
        setting.fixed is not None or isinstance(setting.default, int)
    )


def setting_args(runtime: dict, mapping: LaunchSettings, name: str) -> list[str]:
    """Launch arguments of one runtime setting."""
    setting = mapping.settings[name]
    if name in SWITCHES:
        if name not in runtime:
            return []
        return list(setting.on if runtime[name] else setting.off)
    if name in runtime:
        return [str(setting.flag), str(runtime[name])]
    if _always(setting):
        return [str(setting.flag), str(count(runtime, mapping, name))]
    return []


def kv_event_args(runtime: dict, mapping: LaunchSettings, kv_events: dict | None) -> list[str]:
    """Launch arguments that configure or turn off cache-event publication."""
    if kv_events is not None:
        config = {
            **mapping.kv_events_fields,
            "publisher": "zmq",
            "endpoint": kv_events["endpoint"],
            "replay_endpoint": kv_events["replay_endpoint"],
        }
        return [mapping.kv_events_flag, json.dumps(config)]
    if runtime.get("kv_events") is False and switch(runtime, mapping, "prefix_caching"):
        return setting_args(runtime, mapping, "kv_events")
    return []


def serve_args(
    record: dict,
    mapping: LaunchSettings,
    layout: Sequence[str | Sequence[str]],
    *,
    model: str,
    served_name: str,
    host: str,
    port: int,
    kv_events: dict | None,
) -> list[str]:
    """Engine command line built from a launch record in the argument layout of the engine."""
    runtime = record["runtime"]
    slots = {
        "common": [
            *mapping.entrypoint,
            mapping.model_flag,
            model,
            "--served-model-name",
            served_name,
            "--host",
            host,
            "--port",
            str(port),
            mapping.tensor_parallel_flag,
            str(record["tensor_parallel_size"]),
            "--dtype",
            runtime["model_dtype"],
            "--kv-cache-dtype",
            runtime["kv_cache_dtype"],
        ],
        "kv_events": kv_event_args(runtime, mapping, kv_events),
        "extra": list(runtime.get("extra_args", [])),
        **{
            name: setting_args(runtime, mapping, name)
            for name in mapping.settings
            if name != "kv_events"
        },
    }
    args: list[str] = []
    for item in layout:
        args.extend(slots[item] if isinstance(item, str) else item)
    return args
