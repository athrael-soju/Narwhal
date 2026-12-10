"""Serve and check commands that run inside the TensorRT-LLM engine image."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

LAUNCHER = Path(__file__)
API_KEY_ENV = "NARWHAL_TRTLLM_API_KEY"
SETTINGS_TAG = "NARWHAL_IMAGE_RUNTIME="
SERVER = "trtllm-serve"
BLOCK_REUSE = "kv_cache_config.enable_block_reuse"
KV_POOL_BYTES = "kv_cache_config.max_gpu_total_bytes"
SHARED_GPU_FLAG = "--narwhal_shared_gpu_reserve_mib"
MIB = 1024**2
WEIGHT_INDEXES = ("model.safetensors.index.json", "pytorch_model.bin.index.json")
WEIGHT_PATTERNS = ("model*.safetensors", "*.safetensors", "pytorch_model*.bin")


def server_command(args: list[str]) -> list[str]:
    """Command line of the TensorRT-LLM server found on the path."""
    server = shutil.which(SERVER)
    if server is None:
        raise ValueError(f"{SERVER} is not on the engine's PATH")
    return [server, *args]


def weight_bytes(model: str) -> int:
    """Size of the weight files of a model."""
    path = Path(model)
    if path.is_file():
        return path.stat().st_size
    for name in WEIGHT_INDEXES:
        index = path / name
        if index.is_file():
            shards = set(json.loads(index.read_text())["weight_map"].values())
            return sum((path / shard).stat().st_size for shard in shards)
    for pattern in WEIGHT_PATTERNS:
        total = sum(shard.stat().st_size for shard in path.glob(pattern) if shard.is_file())
        if total:
            return total
    raise ValueError(f"no weight shards under {model}")


def gpu_total_bytes() -> int:
    """Total memory of the first GPU."""
    import torch  # type: ignore[import-not-found]

    return int(torch.cuda.get_device_properties(0).total_memory)


def shared_gpu_args(args: list[str], total: int | None = None) -> list[str]:
    """Serving arguments with the KV cache pool sized for a shared GPU."""
    if SHARED_GPU_FLAG not in args:
        return args
    reserve = option(args, SHARED_GPU_FLAG)
    share = option(args, "--free_gpu_memory_fraction")
    if reserve is None or share is None:
        raise ValueError("a shared GPU launch needs its reserve and --free_gpu_memory_fraction")
    index = args.index(SHARED_GPU_FLAG)
    args = [*args[:index], *args[index + 2 :]]
    ranks = int(option(args, "--tensor_parallel_size") or 1)
    total = gpu_total_bytes() if total is None else total
    pool = int(float(share) * total) - weight_bytes(args[1]) // ranks - int(reserve) * MIB
    if pool <= 0:
        raise ValueError(
            f"a {share} share of {total // MIB} MiB leaves no KV cache after the weights and "
            f"the {reserve} MiB reserve"
        )
    return [*args, "--set", f"{KV_POOL_BYTES}={pool}"]


def serve(args: list[str]) -> None:
    """Replace this process with the TensorRT-LLM server."""
    command = server_command(shared_gpu_args(args))
    os.execv(command[0], command)


def option(args: list[str], name: str) -> str | None:
    """Value of an argument that appears once."""
    positions = [i for i, arg in enumerate(args) if arg == name]
    if len(positions) != 1 or positions[0] + 1 >= len(args):
        return None
    return args[positions[0] + 1]


def settings(expected: dict[str, str], args: list[str]) -> dict:
    """Version and block reuse setting of the image, after checking its packages."""
    import importlib.metadata as metadata

    observed = {name: metadata.version(name) for name in expected}
    if any(
        (found if "+" in expected[name] else found.split("+", 1)[0]) != expected[name]
        for name, found in observed.items()
    ):
        raise ValueError(f"image package versions differ: {json.dumps(observed)}")
    server_command(args)
    path = option(args, "--config")
    if path is None:
        raise ValueError("the launch passes no --config file")
    config = json.loads(Path(path).read_text())
    reuse = (config.get("kv_cache_config") or {}).get("enable_block_reuse", True)
    for index, arg in enumerate(args[:-1]):
        if arg == "--set" and args[index + 1].startswith(BLOCK_REUSE + "="):
            reuse = args[index + 1].partition("=")[2] == "true"
    return {
        "tensorrt_llm_version": observed.get("tensorrt_llm") or metadata.version("tensorrt_llm"),
        "prefix_caching": reuse,
        "kv_events": None,
    }


def build_parser() -> argparse.ArgumentParser:
    """Argument parser of the TensorRT-LLM launcher commands."""
    parser = argparse.ArgumentParser(
        description="Run the TensorRT-LLM server or check the engine image. serve passes the "
        "arguments after it to the TensorRT-LLM server, without parsing them."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    description = (
        "Check the package versions of the engine image and print the TensorRT-LLM version and "
        "the block reuse setting, as JSON after NARWHAL_IMAGE_RUNTIME=."
    )
    check = sub.add_parser("_check", help=description, description=description)
    check.add_argument("expected", help="JSON object of the package versions the image must have")
    check.add_argument("arguments", help="JSON list of the server arguments of the launch")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the serve or the check command."""
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["serve"]:
        serve(argv[1:])
        return 0
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = settings(json.loads(args.expected), json.loads(args.arguments))
    except (ValueError, OSError, ImportError) as error:
        parser.exit(1, f"narwhal-engine: {args.command}: {error}\n")
    print(SETTINGS_TAG + json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
