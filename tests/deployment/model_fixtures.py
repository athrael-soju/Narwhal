"""A model directory with a config and checkpoint, as deploy init reads one."""

from __future__ import annotations

import json
from pathlib import Path


def model_dir(root: Path, context: int = 32768, name: str = "served-model") -> Path:
    """Return a small dense model's configuration, 48 KiB of KV per token over every layer."""
    directory = root / name
    directory.mkdir()
    config = {
        "hidden_size": 2048,
        "num_hidden_layers": 24,
        "num_attention_heads": 16,
        "num_key_value_heads": 4,
        "intermediate_size": 5632,
        "vocab_size": 32000,
        "max_position_embeddings": context,
        "torch_dtype": "bfloat16",
    }
    (directory / "config.json").write_text(json.dumps(config))
    return directory
