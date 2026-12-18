---
description: Run Narwhal with llama.cpp using file-backed slot handoffs locally on CPU, Metal, or CUDA, on Kubernetes with directEngines, or behind a manual router.
type: guide
---

# llama.cpp

llama.cpp is Narwhal's lightweight backend for workstations, CI testing, and CPU or single-machine development. It uses the staged `slot-file` connector, which exchanges KV caches through files in a shared directory rather than a GPU network fabric.

For capability flags and connector details, see [Engine backends](../reference/backends.md). For how the router stages slot saves and restores, see [Staged connector](../concepts/kv-handoff.md#staged-connector).

## Run locally with `narwhal deploy --target local`

Local llama.cpp fleets download a verified engine build and GGUF model directly to your workstation and run on Linux (x86-64), WSL2, or Apple silicon macOS.

### Try the built-in demo

```bash
narwhal dev demo
```

This starts four llama.cpp engines serving `ERNIE-4.5-0.3B` on your CPU, Apple silicon Metal GPU, or NVIDIA CUDA 12 GPU, then shifts traffic so you can watch role switching live.

### Choose a template and accelerator

Two installed templates start llama.cpp servers directly:

| Template | Model | Engines | CPU memory per engine |
| --- | --- | :---: | --- |
| `direct-ernie45-03b-v1.json` (default) | `ERNIE-4.5-0.3B` | 4 | 450 MiB |
| `direct-qwen35-08b-v1.json` | `Qwen3.5-0.8B` | 4 | 700 MiB |

Select a template, engine count, and accelerator build (`auto`, `none`, `cuda12`, `cuda`, or `metal`) during `init`:

```bash
narwhal deploy init --target local \
  --template direct-qwen35-08b-v1.json \
  --engine-count 4 \
  --accelerator auto
narwhal deploy run --target local
```

To run a pre-installed binary of the pinned llama.cpp build instead of downloading one, set `spec.local.engineBinary` in the local fleet file. For full prerequisites, Linux system libraries (`libgomp1`, `libssl3`/`libssl3t64`), and multi-fleet options, see [Running a local fleet](../deploy/local.md).

## Run on Kubernetes with `directEngines`

Because llama.cpp has no `narwhal-engine` launcher, the `NarwhalFleet` controller does not launch llama.cpp pods directly. Instead, the Helm chart supports `directEngines`, which renders:

- A StatefulSet of llama.cpp engine pods started directly from their image command
- A headless Service for engine discovery
- A `ReadWriteMany` PersistentVolumeClaim mounted at `directEngines.sharedMount` so every pod shares the `slot-file` handoff directory

Generate the chart values with `narwhal.deployment.provision.direct_engine_set.direct_values` and install or upgrade the chart with those values. Direct engines run without launch plans or attestation sidecars. For every required `directEngines.*` field, see [Direct engines](../reference/configuration/helm-values.md#direct-engines).

## Run behind a manual router

You can point `narwhal-serve` at existing `llama-server` processes:

1. Start at least two `llama-server` instances serving the same GGUF model and configured to save and restore slots in the same shared directory.
2. Set `engine.backend` to `"llamacpp"` and `engine.connector` to `"slot-file"` in `fleet.json`.
3. Profile, check, and start the router following [Running a router with existing engines](../deploy/manual.md).

## Limitations compared with GPU server backends

- **No engine launcher**: `narwhal deploy` on SSH hosts and standard Kubernetes `NarwhalFleet` launches require a backend with an engine launcher (`vllm`, `sglang`, or `trtllm`).
- **No fabric qualification**: `cache-capture` and `transfer-measure` do not apply to `llamacpp`, so cross-host fabric qualification is unsupported.
- **No KV cache events**: Prefix-residency routing is inactive.
- **No media types**: Chat messages containing image, audio, video, or embedding parts return HTTP 400.
- **Reserved fields**: The router reserves `id_slot`, `cache_prompt`, and `n_predict` to manage slot claims and rejects client requests that set them.
