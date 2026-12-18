---
description: Deploy and configure a Narwhal fleet with SGLang, Mooncake KV handoff, admin API keys, CUDA graph reserves, and NVLink pooling.
type: guide
---

# SGLang

SGLang pairs with Narwhal's concurrent `mooncake` KV connector and publishes KV cache events for prefix-residency routing. Unlike vLLM and TensorRT-LLM, SGLang stores its own prefill or decode role, so the router switches an SGLang engine only while it is idle.

For tested image digests and capability flags, see [Engine backends](../reference/backends.md). For every launch field and allowed option, see [SGLang launch settings](../reference/configuration/engine-launch.md#sglang).

## Deploy an SGLang fleet

### On SSH hosts

Pass `--backend sglang` to `narwhal deploy init`:

```bash
narwhal deploy init \
  --backend sglang \
  --hosts deploy@host-a,deploy@host-b \
  --known-hosts ssh.known_hosts \
  --model /srv/models/served-model
```

`init` writes `NARWHAL_ENGINE_BACKEND=sglang` and `NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB=2` into `spec.engines.launch`, and always generates `engineKey` in the secrets file. See [Deploying to SSH hosts](../deploy/ssh.md).

### On Kubernetes

Set `NARWHAL_ENGINE_BACKEND` and `NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB` under `spec.engines.launch`:

```yaml
spec:
  engines:
    model:
      name: served-model
    modelVolume:
      persistentVolumeClaim:
        claimName: models
    launch:
      - name: NARWHAL_ENGINE_BACKEND
        value: sglang
      - name: NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB
        value: "2"
```

When `spec.engines.image` is omitted, the controller picks the release manifest's tested SGLang image. When `spec.engines.apiKeySecret` is omitted, the controller creates a Secret for the required engine API key. See [Deploying to Kubernetes](../deploy/kubernetes.md).

### On a local NVIDIA workstation

Use the `small-cuda-sglang-v1.json` dev template (2 SGLang engines serving `Qwen3.5-0.8B`) when your local environment has the pinned `sglang` and `mooncake-transfer-engine` packages:

```bash
narwhal deploy init --target local --template small-cuda-sglang-v1.json
narwhal deploy run --target local
```

See [Local target and dev templates](../reference/configuration/local.md#installed-templates).

## Required settings and role switching

- **Engine API key**: SGLang needs an admin key to switch roles over HTTP. Narwhal supplies the fleet's engine key as both `--api-key` and `--admin-api-key`. On SSH hosts, keep `engineKey` populated in the secrets file. On Kubernetes, let the controller generate `narwhal-engine-key` or provide `spec.engines.apiKeySecret`.
- **NCCL port**: The launcher passes each engine its own `--nccl-port`, where the engine's processes meet to set up NCCL. Engine `n` takes `5700 + n` on SSH hosts and Kubernetes, unless `spec.engines.ports.nccl` sets another, and the port 100 above its KV side-channel port on a local workstation. Without the flag, SGLang picks a free port at startup, and two engines that start together on one host can pick the same one. A `--nccl-port` in the engine arguments replaces the planned port and must differ from the engine's other ports.
- **Decode CUDA graph reserve**: `NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB` is required and must be greater than 0. It sets how many gigabytes an engine reserves for CUDA graphs when entering the decode role.
- **Idle-only role changes**: The role controller changes an SGLang engine's role only when zero requests are active on it.
- **Stale handoff paths**: Each time an SGLang engine enters prefill, it opens a fresh transfer endpoint. The router tracks prefill generations and uses its `transfer_refresh` pass to cycle idle decode engines whose cached peer endpoint is stale. See [Stale handoff paths](../concepts/kv-handoff.md#stale-handoff-paths).
- **Sequence cap**: SGLang can enforce a lower `max_running_requests` limit than `NARWHAL_MAX_SEQUENCES` (which accepts 1 to 256). The `attest-capture` stage records the live limit so the router and profiler honor it. See [Sequence limit](../concepts/attestation.md#sequence-limit).

## KV transfer, NVLink, and measurement

SGLang uses the concurrent `mooncake` connector: the router places prefill and decode first, launches prefill in the background, and sends decode immediately with the prefill bootstrap address and a generated room number.

- **Single-host NVLink pooling**: On a single-host SSH fleet over `ucx_tcp` with `cuda` GPU transport, no `shared_device`, and detected NVLink peers between engines, the launcher automatically enables intra-node NVLink transfer (`MOONCAKE_PROTOCOL=nvlink_intra`, `SGLANG_MOONCAKE_CUSTOM_MEM_POOL=INTRA_NODE_NVLINK`, `MC_INTRANODE_NVLINK=1`) unless `runtime.environment` overrides any of them.
- **8-bit KV cache**: Set `NARWHAL_KV_CACHE_DTYPE` to `auto` or `fp8_e4m3`.
- **Transfer measurement**: SGLang measures handoff payload sizes via `transfer-measure` instead of `cache-capture`. Each engine needs at least one peer with matching static launch settings. See [Qualifying the transfer fabric](../deploy/fabric.md).
- **Profiling and calibration defaults**: First-token calibration subtracts a context shortfall of 6 tokens, and `narwhal-profile` defaults to 1 decode repeat unless `spec.profiling.decodeRepeats` overrides it.
- **Automatic engine flags**: Discovery adds `--decode-attention-backend flashinfer` on SGLang 0.5.23 and later. On SGLang 1.0.0 and later it also adds `--prefill-attention-backend`, and on Blackwell GPUs it sets the page size to 64, as [Attention backends and page size](#attention-backends-and-page-size) describes. On SGLang before 0.5.23, for convolution or state-space models with prefix caching enabled, discovery adds `--mamba-radix-cache-strategy no_buffer` and `--disable-overlap-schedule`.

## Attention backends and page size

The launcher sets `--attention-backend triton`. SGLang uses Triton for prefill or decode attention when `--prefill-attention-backend` or `--decode-attention-backend` is unset. Discovery chooses the page size and the two backend options from the SGLang release and the engine's GPUs:

| SGLang release | Page size | Prefill attention | Decode attention |
| --- | --- | --- | --- |
| 1.0.0 and later, on Blackwell GPUs | 64 | `trtllm_mha` | `flashinfer` |
| 1.0.0 and later, on other GPUs | 1 | `flashinfer` | `flashinfer` |
| 0.5.23 and later, before 1.0.0 | 1 | Triton | `flashinfer` |
| Before 0.5.23 | 1 | Triton | Triton |

Discovery reads the GPU name that `nvidia-smi` reports. Blackwell GPUs here are the B100, B200, GB200, B300 and GB300, because SGLang runs `trtllm_mha` only on GPUs of compute capability 10. Other Blackwell cards, such as the RTX PRO 6000, get page size 1. Discovery counts a pre-release or development build as the release before it. `NARWHAL_BLOCK_SIZE` sets another page size, and `NARWHAL_ENGINE_ARGS` can set either backend option.

On one B200 GPU serving Qwen3.8-27B, SGLang 1.0.0 prefilled an uncached 30,000-token prompt in 2.574 s with Triton and 1.833 s with FlashInfer, both at page size 1. With `trtllm_mha` at page size 64 it took 1.460 s. All three backends produced the same greedy output.

With prefix caching on, SGLang refuses page size 64 for a hybrid model whose Mamba cache supports only the `no_buffer` strategy. For such a model, set `NARWHAL_BLOCK_SIZE` to `1`. Discovery then adds `--prefill-attention-backend flashinfer`, because `trtllm_mha` needs a page size of 16, 32, 64 or 128.

Validation refuses a backend option that SGLang would launch at another page size, such as `trtllm_mha` at page size 1. It also refuses a `--chunked-prefill-size` that isn't a multiple of the page size, and `--mamba-radix-cache-strategy no_buffer` above page size 1. A decode engine that connects to a prefill engine with a different page size fails with `Page size mismatch`.

Attestation fails when the live `page_size`, `prefill_attention_backend` or `decode_attention_backend` in `/server_info` differs from the launch arguments. When both backend options name the same backend, SGLang reports it as the engine's `attention_backend`, which attestation records in the engine contract.

## Tool parsers and request limits

- **Buffered tool parsers**: Some SGLang tool parsers, such as `qwen3_coder`, `pythonic`, and `deepseekv3`, buffer output until an argument or the entire tool call is complete. For chat requests with `tools` (unless `tool_choice` is `none`), the router waits past `engine.decode_read_timeout_s`, up to `serving.request_timeout_s`. If the [liveness sweep](../concepts/engine-health.md#liveness-sweep) ejects the engine, the router stops waiting at the next `engine.decode_read_timeout_s` interval. If the engine stops responding while draining, or if `recovery.liveness_every` or `engine.decode_read_timeout_s` is 0, the router waits until `serving.request_timeout_s`.
- **Model format**: SGLang requires a checkpoint directory and rejects single-file models.
- **Media types**: No media types are tested on SGLang. Chat messages containing image, audio, video, or embedding parts return HTTP 400.
- **Reserved and refused fields**: The router reserves `rid`, `bootstrap_host`, `bootstrap_port`, and `bootstrap_room`, and refuses `return_token_ids`, `return_prompt_token_ids`, and `return_meta_info` on `/v1/chat/completions`.

For all completion body checks, see [Completion routes](../reference/http-api/completions.md).
