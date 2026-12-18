---
description: Deploy and configure a Narwhal fleet with TensorRT-LLM, UCX or NIXL KV handoff, guided decoding, and single-leg requests.
type: guide
---

# TensorRT-LLM

TensorRT-LLM runs with router-assigned role changes, supports both `ucx` (default) and `nixl` sequential KV connectors, captures its KV cache layout directly via `cache-capture`, and provides `xgrammar` guided decoding.

For tested image digests and capability flags, see [Engine backends](../reference/backends.md). For every launch field and allowed option, see [TensorRT-LLM launch settings](../reference/configuration/engine-launch.md#tensorrt-llm).

## Deploy a TensorRT-LLM fleet

### On SSH hosts

Pass `--backend trtllm` to `narwhal deploy init`:

```bash
narwhal deploy init \
  --backend trtllm \
  --hosts deploy@host-a,deploy@host-b \
  --known-hosts ssh.known_hosts \
  --model /srv/models/served-model
```

By default, SSH TensorRT-LLM fleets use the `ucx` connector and run without an engine API key unless you pass `--engine-key`. See [Deploying to SSH hosts](../deploy/ssh.md).

### On Kubernetes

Set `NARWHAL_ENGINE_BACKEND` to `trtllm` under `spec.engines.launch`. Add `NARWHAL_ENGINE_CONNECTOR` only if you want `nixl` instead of the default `ucx` connector:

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
        value: trtllm
      - name: NARWHAL_ENGINE_CONNECTOR
        value: ucx
      - name: NARWHAL_CONTEXT_LENGTH
        value: "8192"
```

When `spec.engines.image` is omitted, the controller picks the release manifest's tested TensorRT-LLM image. See [Deploying to Kubernetes](../deploy/kubernetes.md).

### On a local NVIDIA workstation

Use the `small-cuda-trtllm-v1.json` dev template (2 TensorRT-LLM engines serving `Qwen3.5-0.8B`) when your local environment has the pinned `tensorrt_llm` package:

```bash
narwhal deploy init --target local --template small-cuda-trtllm-v1.json
narwhal deploy run --target local
```

See [Local target and dev templates](../reference/configuration/local.md#installed-templates).

## Connectors, cache settings, and memory

- **Connector choice**: Set `NARWHAL_ENGINE_CONNECTOR` to `ucx` (default) or `nixl`. Both run sequentially: prefill executes a context-only call and returns handoff parameters plus prompt token IDs that the decode engine uses for generation.
- **KV cache lease**: `kv_lease_s` defaults to 60 seconds and configures `kv_transfer_timeout_ms` in the engine configuration file. The router enforces a handoff bound of five-sixths of that lease. See [Handoff bound](../concepts/kv-handoff.md#handoff-bound).
- **8-bit KV cache**: Set `NARWHAL_KV_CACHE_DTYPE` to `auto` or `fp8`.
- **Context and batch limits**: `context_length` (`--max_seq_len`) is required. `max_sequences` (`--max_batch_size`) defaults to 64, and the launcher passes `--max_num_tokens 8192` unless `NARWHAL_ENGINE_ARGS` sets `--max_num_tokens`.
- **Block sizes**: `block_size` (`kv_cache_config.tokens_per_block`) accepts `8`, `16`, `32`, `64`, or `128`.
- **Memory fraction and reserve**: Control KV cache memory with `--free_gpu_memory_fraction` in `NARWHAL_ENGINE_ARGS`. With `shared_device` or `bound_kv_cache`, `memory_reserve_mib` defaults to 8,192 MiB.
- **No KV cache events**: TensorRT-LLM does not publish a KV cache event stream, so `NARWHAL_KV_EVENTS` must remain unset or `false`. Prefix-residency routing is therefore inactive on TensorRT-LLM fleets.

## Guided decoding with xgrammar

Narwhal enables `xgrammar` (`guided_decoding: true`) by default so structured output requests (`response_format`) work out of the box.

If a checkpoint lacks a tokenizer file or uses a tokenizer that `xgrammar` does not support, the engine fails during startup. Disable guided decoding for those models:

```yaml
spec:
  engines:
    launch:
      - name: NARWHAL_GUIDED_DECODING
        value: "false"
```

When disabled, TensorRT-LLM starts normally and ignores `response_format` fields in client requests.

## Serving behavior and request limits

- **One-token requests**: Because TensorRT-LLM's disaggregated decode leg produces at least two tokens, Narwhal routes any request with `max_completion_tokens: 1` (or `max_tokens: 1`) directly to a prefill engine as a single streamed call without KV handoff (`single_leg: true` in the journal). See [Sequential connectors](../concepts/kv-handoff.md#sequential-connectors).
- **Empty stream chunks**: TensorRT-LLM emits a chunk on every decoding step, including steps whose text is empty while holding multi-byte characters or buffered tokens. Narwhal counts each chunk toward token progress and first-token detection.
- **Tool choice limit**: Chat requests where `tool_choice` names a specific function return HTTP 400.
- **Model format and media**: TensorRT-LLM requires a checkpoint directory (single-file models are rejected) and has no tested media types.
- **Reserved fields**: The router reserves `disaggregated_params` and `prompt_token_ids` and rejects client bodies that include them.

For all completion body checks, see [Completion routes](../reference/http-api/completions.md).
