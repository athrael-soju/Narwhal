"""Reader of the output of the TensorRT-LLM runtime check."""

from __future__ import annotations

import json

VERSION_LABEL = "TensorRT-LLM"
SETTINGS_TAG = "NARWHAL_IMAGE_RUNTIME="


def probe_result(plan: dict, environment: dict[str, str], output: str) -> dict:
    """Version and cache settings from the output of the runtime check."""
    records = [
        json.loads(line.removeprefix(SETTINGS_TAG))
        for line in output.splitlines()
        if line.startswith(SETTINGS_TAG)
    ]
    if len(records) != 1:
        raise ValueError("runtime check requires one runtime record")
    return {
        "version": records[0].get("tensorrt_llm_version"),
        "prefix_caching": records[0].get("prefix_caching"),
        "kv_events": records[0].get("kv_events"),
        "fields": {},
        "notes": [],
    }
