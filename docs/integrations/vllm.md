---
description: Deploy and configure a Narwhal fleet with vLLM, NIXL KV handoff, image inputs, GGUF models, and CUDA or ROCm GPUs.
type: guide
---

# vLLM

vLLM is Narwhal's default engine backend. It uses the `nixl` KV connector, publishes KV cache events for prefix-residency routing, supports image inputs, loads both checkpoint directories and GGUF files, and runs on NVIDIA CUDA and AMD ROCm GPUs.

For tested image digests and capability flags, see [Engine backends](../reference/backends.md). For every launch field and allowed option, see [vLLM launch settings](../reference/configuration/engine-launch.md#vllm).

## Deploy a vLLM fleet

### On SSH hosts

`narwhal deploy init` selects `vllm` and `nixl` by default:

```bash
narwhal deploy init \
  --hosts deploy@host-a,deploy@host-b \
  --known-hosts ssh.known_hosts \
  --model /srv/models/served-model
```

Pass `--backend vllm` explicitly if you want the command to document the backend choice. By default, SSH vLLM fleets run without an engine API key unless you pass `--engine-key`. See [Deploying to SSH hosts](../deploy/ssh.md).

### On Kubernetes

A minimal `NarwhalFleet` uses `vllm` and the release manifest's tested vLLM image automatically when `spec.engines.image` is omitted. Add launch overrides under `spec.engines.launch`:

```yaml
spec:
  engines:
    model:
      name: served-model
    modelVolume:
      persistentVolumeClaim:
        claimName: models
    launch:
      - name: NARWHAL_KV_CACHE_DTYPE
        value: fp8
      - name: NARWHAL_ENGINE_ARGS
        value: '["--gpu-memory-utilization", "0.9", "--enable-auto-tool-choice", "--tool-call-parser", "hermes"]'
```

See [Deploying to Kubernetes](../deploy/kubernetes.md).

### On a local NVIDIA workstation

Two installed dev templates launch vLLM engines locally through `narwhal-engine`:

- `small-cuda-v1.json`: 2 vLLM engines serving `Qwen3.5-0.8B-GGUF-Q4_K_M`
- `reference-v1.json`: 4 vLLM engines serving `Qwen3.5-0.8B-GGUF-Q4_K_M`

```bash
narwhal deploy init --target local --template small-cuda-v1.json
narwhal deploy run --target local
```

Both templates require the pinned `vllm` and `nixl` Python packages in the local environment. See [Local target and dev templates](../reference/configuration/local.md#installed-templates).

## Configure KV transfer and memory

vLLM pairs with the sequential `nixl` connector over either `ucx_tcp` or `ucx_rdma`. Roles are assigned by the router, so role switches take effect immediately without draining or restarting the engine.

- **KV cache lease**: `kv_lease_s` defaults to 30 seconds and sets NIXL's `kv_lease_duration`. The router dispatches the decode leg within five-sixths of that lease. See [Handoff bound](../concepts/kv-handoff.md#handoff-bound).
- **8-bit KV cache**: Set `NARWHAL_KV_CACHE_DTYPE` to `auto`, `fp8`, or `fp8_e4m3`.
- **Memory utilization**: Discovery defaults `NARWHAL_ENGINE_ARGS` to `["--gpu-memory-utilization", "0.9"]`.
- **Extensible KV cache**: On hosts where vLLM can open an NVIDIA Internode Memory Exchange (IMEX) channel, vLLM 0.34.0 and newer expand KV cache capacity after warm-up. Add `"--no-enable-extensible-kv-cache"` to `NARWHAL_ENGINE_ARGS` to keep the cache size fixed across all hosts.
- **Hybrid and state-space models**: For checkpoints with convolution or state-space layers, discovery injects `VLLM_SSM_CONV_STATE_LAYOUT=DS`. You can also pass `--no-disable-hybrid-kv-cache-manager` or `--disable-hybrid-kv-cache-manager` in `NARWHAL_ENGINE_ARGS`.

For UCX transport tuning and RDMA setup, see [KV transfer and fabrics](kv-transfer.md).

## Serve image inputs

vLLM is the only backend tested with image media in `/v1/chat/completions` (`image_url`, `input_image`, and `image_pil`).

To allow engines to fetch remote image URLs rather than only `data:` URLs, list allowed hosts in `spec.serving.mediaDomains` (or `serving.media_domains` in a router fleet file):

```yaml
spec:
  serving:
    mediaDomains:
      - media.example.com
```

Narwhal passes `--allowed-media-domains` to vLLM, sets `VLLM_MEDIA_CONNECTOR=http`, and sets `VLLM_MEDIA_URL_ALLOW_REDIRECTS=0` so allowed hosts cannot redirect engines to unlisted origins. Audio, video, and embedding content parts return HTTP 400. See [OpenAI-compatible clients](clients.md#send-images-on-vllm).

## Load GGUF model files

vLLM is the only backend that loads single-file `.gguf` checkpoints alongside a tokenizer directory.

1. Set `spec.engines.model.file` to the relative `.gguf` path and `spec.engines.model.fileSha256` to its SHA-256 digest.
2. Include `vllm-gguf-plugin` in the engine image and pin its hashes in `spec.engines.launch` with `NARWHAL_GGUF_PLUGIN_PYTHON_SHA256` and `NARWHAL_GGUF_PLUGIN_EXTENSION_SHA256`.
3. For a multimodal GGUF checkpoint where you want vision disabled, discovery adds `--language-model-only` unless `NARWHAL_LANGUAGE_MODEL_ONLY` is `"false"`. Place the checkpoint's projector file (`mmproj-*.gguf`) in the same directory as the `.gguf` file. The GGUF plugin loads it from there even when vision is disabled.

Discovery automatically supplies `--load-format gguf`, `--hf-config-path /model`, `--tokenizer /model`, and `"--enforce-eager"`.

## Run on AMD ROCm GPUs

vLLM supports AMD ROCm hosts when the engine image provides `vllm` and `nixl-rocm`.

- On SSH hosts, Docker exposes `/dev/kfd` and `/dev/dri` to the engine container. Ensure the image user belongs to the host's `render` or `video` group ID unless the device nodes are world-accessible. See [Configure GPU access for containers](../deploy/ssh-hosts.md#configure-gpu-access-for-containers).
- The launcher sets `ROCR_VISIBLE_DEVICES` and uses `rocm` GPU transport over `ucx_tcp` (or `rocm_copy` over `ucx_rdma` and on Kubernetes).
- Custom environment variables may use `ROCM_`, `HIP_`, `HSA_`, and `AITER_` prefixes in addition to `VLLM_`, `UCX_`, and `NIXL_`.

## Request limits and reserved fields

- Setting `include_reasoning` to `false` on `/v1/chat/completions` returns HTTP 400.
- The router reserves `vllm_xargs.kv_cache_report_mode`, `vllm_xargs.kv_transfer_params`, and `vllm_xargs.ec_transfer_params` for handoff coordination and rejects requests that set them.

For all completion body checks, see [Completion routes](../reference/http-api/completions.md).
