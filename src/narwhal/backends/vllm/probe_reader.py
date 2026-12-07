"""Reader of the output of the vLLM runtime check."""

from __future__ import annotations

import json

VERSION_LABEL = "API"
UCX_PEER_RELEASE = (1, 22)


def ipc_cache_off(ipc_cache: str | None) -> bool:
    """Whether the UCX CUDA IPC cache setting turns the cache off."""
    return ipc_cache is not None and (ipc_cache.lower() in ("n", "no") or ipc_cache == "0")


def releases_peers(ucx_version: str | None, evicts: bool, cache_off: bool) -> bool:
    """Whether the UCX version and cache setting release the GPU memory of a stopped peer."""
    try:
        version = tuple(int(part) for part in (ucx_version or "").split(".")[:2])
    except ValueError:
        return False
    # NIXL 1.5.2 bundles a UCX that reports 1.23.0 but predates the fix that frees a cached
    # mapping on eviction, so only the cache off proves that eviction frees it.
    return cache_off and version >= UCX_PEER_RELEASE and evicts


def tagged(output: str, prefix: str) -> list:
    """JSON records on the output lines with a prefix."""
    return [
        json.loads(line[len(prefix) :]) for line in output.splitlines() if line.startswith(prefix)
    ]


def probe_result(plan: dict, environment: dict[str, str], output: str) -> dict:
    """Version, cache settings and peer release notes from the output of the runtime check."""
    records = tagged(output, "NARWHAL_IMAGE_RUNTIME=")
    if len(records) != 1:
        raise ValueError("runtime check requires one runtime version record")
    if output.splitlines().count("NARWHAL_TOKENIZER_READY=1") != 1:
        raise ValueError("runtime check requires one tokenizer confirmation")
    if plan.get("runtime_pins") and tagged(output, "NARWHAL_GGUF_PLUGIN=") != [
        plan["runtime_pins"]
    ]:
        raise ValueError("GGUF plugin files differ from the pinned digests")
    ucx = records[0].get("ucx_version")
    if ucx is not None and not isinstance(ucx, str):
        raise ValueError("runtime check returned an invalid UCX version")
    settings = tagged(output, "NARWHAL_CACHE_SETTINGS=")
    if len(settings) != 1:
        raise ValueError("runtime check requires one resolved cache setting")
    ipc_cache = environment.get("UCX_CUDA_IPC_CACHE")
    evicts = "engine_ttl" in plan["connector"]["kv_connector_extra_config"]
    ipc_peers = plan.get("cuda_ipc_peers", evicts)
    cache_off = ipc_cache_off(ipc_cache)
    peer_release = not ipc_peers or releases_peers(ucx, evicts, cache_off)
    notes = []
    if ipc_peers and peer_release:
        notes.append(
            "UCX_CUDA_IPC_CACHE is off: peers release a stopped engine's GPU memory, "
            "transfers from a restarted or idle-evicted producer map its KV memory per transfer, "
            "and transfers and decoding slow as the engine serves until it restarts."
        )
    if not peer_release:
        notes.append(
            f"UCX {ucx or 'version unknown'} with UCX_CUDA_IPC_CACHE={ipc_cache or 'y'} keeps "
            "a stopped CUDA IPC peer's GPU memory mapped; recover a crashed engine with a "
            f"whole-wave restart{'' if cache_off else ', or set UCX_CUDA_IPC_CACHE=n'}."
        )
    return {
        "version": records[0].get("vllm_api_version"),
        "prefix_caching": settings[0].get("prefix_caching"),
        "kv_events": settings[0].get("kv_events"),
        "fields": {"ucx_version": ucx, "peer_release": peer_release},
        "notes": notes,
    }
