---
description: The launch inputs of spec.engines.launch and every field of the narwhal.engine-launch document, with the rules of each engine backend.
type: reference
---

# Engine launch settings

Use `spec.engines.launch` in a [NarwhalFleet](narwhalfleet.md) to configure how Narwhal starts vLLM, SGLang and TensorRT-LLM engines. From these inputs, discovery generates a `narwhal.engine-launch` document with one entry for each engine. `narwhal-engine` builds the engine's command line and environment from that entry.

This page lists the inputs and the fields of the generated document. llama.cpp engines do not use launch settings. For the other fields of `spec.engines`, see [Engines and model](engines.md). For backend features, see [Engine backends](../backends.md).

## Launch inputs

Each entry of `spec.engines.launch` has a `name` and a `value`, and both are strings.

| Field | Values | Meaning |
| --- | --- | --- |
| `name` | `NARWHAL_` followed by upper-case letters, digits and underscores, at most 128 characters | Name of the launch input. |
| `value` | Printable text, at most 4096 characters | Value of the launch input. |

The list has at most 64 entries, and each name appears once.

```yaml
spec:
  engines:
    launch:
      - name: NARWHAL_ENGINE_BACKEND
        value: sglang
      - name: NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB
        value: "2"
      - name: NARWHAL_NODE_2_GPU_IDS
        value: "1"
```

`NARWHAL_<input>` applies to all engines. `NARWHAL_NODE_<n>_<input>` overrides it for engine `<n>`, starting from 1.

For example, the following input sets the context length of all engines:

```yaml
spec:
  engines:
    launch:
      - name: NARWHAL_CONTEXT_LENGTH
        value: "8192"
```

In the generated document, each engine's launch entry contains the value as a number:

```json
{
  "engines": {
    "engine-1": {
      "runtime": {
        "context_length": 8192
      }
    }
  }
}
```

| Input | Default | Backends | Meaning |
| --- | --- | --- | --- |
| `ENGINE_BACKEND` | `vllm` | All | Engine backend: `vllm`, `sglang` or `trtllm`. Fleet-wide only. |
| `ENGINE_CONNECTOR` | `nixl` for vLLM, `mooncake` for SGLang, `ucx` for TensorRT-LLM | All | KV connector of the backend. Fleet-wide only. |
| `GPU_IDS` | The share of its machine's GPUs that discovery assigns the engine | All | Comma-separated GPU indices or UUIDs of the engine. |
| `TENSOR_PARALLEL_SIZE` | The number of GPUs of the engine | All | Tensor parallel size. |
| `MODEL_DTYPE` | The dtype of the checkpoint, or `bfloat16` when the checkpoint sets none | All | Model dtype: `bfloat16` or `float16`. |
| `CONTEXT_LENGTH` | `max_position_embeddings` of the checkpoint, at most 16384 | All | Context length in tokens. |
| `MAX_SEQUENCES` | `8` for vLLM. Unset for SGLang and TensorRT-LLM | All | Value of `runtime.max_sequences`. |
| `BLOCK_SIZE` | `128` | vLLM | Value of `runtime.block_size`. |
| `PREFIX_CACHING` | Unset | All | `true` or `false`. Value of `runtime.prefix_caching`. |
| `KV_EVENTS` | Unset | vLLM, SGLang | `true` or `false`. Value of `runtime.kv_events`. TensorRT-LLM accepts only `false`. |
| `TOKENIZER` | Unset. `/model` for a GGUF model on vLLM | All | Value of `runtime.tokenizer`. |
| `LANGUAGE_MODEL_ONLY` | Unset | vLLM | `true` or `false`. For a multimodal GGUF model, discovery adds `--language-model-only` unless the value is `false`. Fleet-wide only. |
| `ENGINE_ARGS` | `["--gpu-memory-utilization", "0.9", "--enforce-eager"]` for vLLM, `[]` for the others | All | JSON array that becomes `runtime.extra_args`. |
| `ENGINE_ENV` | `{}` | All | JSON object of variables that override the environment carried over from the engine image. |
| `DECODE_CUDA_GRAPH_MEMORY_GB` | None. Required. `narwhal deploy init` writes `2` for SGLang | SGLang | Value of `runtime.decode_cuda_graph_memory_gb`. |
| `GGUF_PLUGIN_PYTHON_SHA256`, `GGUF_PLUGIN_EXTENSION_SHA256` | None. Required for a GGUF model | vLLM | SHA-256 digests of the GGUF plugin, as 64 hexadecimal digits. |
| `TRANSFER_TRANSPORT` | `ucx_rdma` when the engines span machines that each have an active HCA port, `ucx_tcp` otherwise | All | KV transfer transport: `ucx_tcp` or `ucx_rdma`. |
| `TRANSFER_NET_DEVICES` | The fabric interface of the engine for `ucx_tcp`. The HCA and port that discovery finds for `ucx_rdma` | All | Value of `transfer.net_devices`. |
| `TRANSFER_DEVICES` | `[]`. The verbs device of the HCA for `ucx_rdma`, when discovery finds one | All | JSON array that becomes `transfer.devices`. |
| `MODEL_CONFIG_SHA256` | Unset | All | SHA-256 that `config.json` of the checkpoint must have. Discovery fails when the digest differs. |

`GPU_IDS` has the following constraints:

- If `spec.engines.gpusPerEngine` is set, the number of IDs must match it.
- All GPUs of an engine must be the same product.
- Engines on the same host cannot share a GPU.

### Arguments added by discovery

Discovery adds the following arguments and environment variables automatically:

| Backend | Condition | Added |
| --- | --- | --- |
| All | The model or tokenizer configuration uses custom code | `--trust-remote-code`, or `--trust_remote_code` for TensorRT-LLM |
| vLLM | GGUF model | `--load-format gguf` and `--hf-config-path /model` |
| vLLM | Model with convolution or state-space layers | `VLLM_SSM_CONV_STATE_LAYOUT=DS` in `runtime.environment` |
| SGLang 0.5.23 and later | `ENGINE_ARGS` does not set `--decode-attention-backend` | `--decode-attention-backend flashinfer` |
| SGLang before 0.5.23 | Model with convolution or state-space layers, prefix caching enabled, and `--mamba-radix-cache-strategy` not set | `--mamba-radix-cache-strategy no_buffer` and `--disable-overlap-schedule` |

### Rejected inputs

Narwhal rejects a launch input in the following cases:

- Another fleet field sets the variable, such as `NARWHAL_ENGINE_IMAGE`, `NARWHAL_MODEL_DIR` or `NARWHAL_FABRIC_INTERFACE`. The error message names the field.
- The name contains a credential word, such as `SECRET`, `PASSWORD`, `TOKEN` or `KEY`. Set the engine key and the control token in the secrets file on SSH hosts, or in `spec.engines.apiKeySecret` and `spec.controlTokenSecret` on Kubernetes.

For the environment variable that each fleet field sets, see [Environment variables](environment.md).

## The `narwhal.engine-launch` document

On SSH hosts, the `discover` stage writes this document to `engine-launch.local.json` in the `--config` directory. To write one manually, start from `config/engine-launch.example.json` in the repository and see [Running a router with existing engines](../../deploy/manual.md).

| Field | Values | Meaning |
| --- | --- | --- |
| `schema` | `narwhal.engine-launch` | Schema name. |
| `schema_version` | `1` | Schema version. |
| `engines` | Object | One launch entry for each engine, keyed by the engine role `engine-<n>`. |

### Launch entry

| Field | Required | Values | Meaning |
| --- | --- | --- | --- |
| `accelerator` | Yes | Nonempty string | Product name of the GPUs of the engine. It must equal `hardware.accelerator` of the router fleet file. |
| `gpu_ids` | Yes | Distinct GPU indices or UUIDs, at least one | GPUs of the engine. |
| `tensor_parallel_size` | Yes | From 1 to the number of `gpu_ids` | Tensor parallel size. |
| `gpu_visibility_env` | Yes | `CUDA_VISIBLE_DEVICES` or `ROCR_VISIBLE_DEVICES` | Variable that selects the GPUs. It also selects the CUDA or the ROCm rules below. |
| `accelerator_devices` | Yes | Paths under `/dev` | Devices that the engine container opens. A ROCm engine needs `/dev/kfd` and at least one path under `/dev/dri`. |
| `network_mode` | Yes | `host` | Network mode of the engine container. |
| `transfer` | Yes | Object | KV transfer settings. See [Transfer](#transfer). |
| `sources` | Yes | Object | Where the values come from. `allocation`, `devices` and `transfer` are nonempty strings. |
| `runtime` | Yes | Object | Settings of the engine process. See [Runtime](#runtime). |
| `nvlink_peers` | No | GPU indices and UUIDs | GPUs that every GPU of the engine reaches over NVLink. Discovery writes it. |
| `shared_device` | No | Object | Budget of an engine that shares one GPU with other engines. See [Shared device](#shared-device). |

`hardware.accelerators_per_engine` of the router fleet file must equal the number of `gpu_ids`, and `hardware.tensor_parallel` must equal `tensor_parallel_size`.

### Transfer

| Field | Required | Values | Meaning |
| --- | --- | --- | --- |
| `transport` | Yes | `ucx_tcp` or `ucx_rdma` | KV transfer transport. A Kubernetes engine uses one of the same two. |
| `net_devices` | Yes | `${NARWHAL_FABRIC_INTERFACE}`, or literal UCX device names | Value of `UCX_NET_DEVICES`. `ucx_tcp` takes interface names, which contain no colon. `ucx_rdma` takes an HCA and its port, as `<HCA>:<port>`. |
| `devices` | Yes | Paths under `/dev` | Transport devices that the engine container opens. `ucx_rdma` needs at least one. |
| `gpu_tls` | No | See the table below | UCX GPU transport. The default is the first allowed value. |

| Transport | CUDA | ROCm |
| --- | --- | --- |
| `ucx_tcp` | `cuda` or `cuda_copy` | `rocm` |
| `ucx_rdma`, and every engine pod | `cuda_copy` | `rocm_copy` |

The launcher sets `UCX_TLS` to `tcp,sm,self,<gpu_tls>` for `ucx_tcp` and to `rc,sm,self,<gpu_tls>` for `ucx_rdma`.

### Shared device

`shared_device` lets several engines share one GPU. It requires `CUDA_VISIBLE_DEVICES`, a single GPU and a tensor parallel size of 1, and is not supported on Kubernetes. All four fields are required, and no others are accepted.

| Field | Values | Meaning |
| --- | --- | --- |
| `group` | Nonempty string | Name of the group of engines that share the GPU. |
| `gpu_uuid` | Nonempty string | UUID of the shared GPU. |
| `device_allowance` | Above 0, at most 1 | Share of the GPU memory that the group may use. |
| `gpu_memory_utilization` | Above 0, at most `device_allowance` | Share of the GPU memory of this engine. The memory option in `runtime.extra_args` must have the same value. |

The memory option is `--gpu-memory-utilization` for vLLM, `--mem-fraction-static` for SGLang and `--free_gpu_memory_fraction` for TensorRT-LLM.

### Runtime

These fields are common to the three backends:

| Field | Values | Meaning |
| --- | --- | --- |
| `backend` | `vllm`, `sglang` or `trtllm` | Engine backend. The default is `vllm`. |
| `connector` | See each backend | KV connector. |
| `expected_packages` | Object of package names and version strings | Package versions that the runtime check expects in the engine image. Each version is a resolved string. |
| `model_dtype` | `bfloat16` or `float16` | Model dtype. |
| `kv_cache_dtype` | `auto` | KV cache dtype. |
| `context_length` | Integer, at least 1 | Context length in tokens. |
| `max_sequences` | Integer, at least 1 | Limit of concurrent sequences. |
| `block_size` | Integer | Tokens in one KV cache block. |
| `prefix_caching` | `true` or `false` | Prefix caching of the engine. On when absent. |
| `kv_events` | `true` or `false` | Publication of cache events. `true` needs prefix caching. |
| `tokenizer` | Path | Tokenizer path. It must not start with `-`. |
| `environment` | Object of names and string values | Environment variables of the engine process. |
| `extra_args` | Array of strings | More engine arguments, from the allowed options of the backend. |

`extra_args` cannot contain a flag that is controlled by one of the fields above.

Variables in `environment` must meet the following requirements:

- The name contains only upper-case letters, digits and underscores, and the value is a single line.
- The name starts with a prefix that the backend allows, or is `LD_LIBRARY_PATH` or `PYTHONPATH`.
- The name does not contain `PASSWORD`, `TOKEN`, `SECRET`, `API_KEY` or `SSH`.
- The launcher does not set the variable itself.

The launcher sets `CUDA_VISIBLE_DEVICES`, `UCX_NET_DEVICES`, `UCX_TLS`, `UCX_SHM_DEVICES` and `UCX_TCP_PORT_RANGE` for all backends. The sections below list the allowed prefixes and the other variables that each launcher sets.

#### vLLM

`expected_packages` must include `vllm` and either `nixl` or `nixl-rocm`.

| Field | Default | Values | Launch flag |
| --- | --- | --- | --- |
| `block_size` | Required | At least 1 | `--block-size` |
| `context_length` | The engine's own | At least 1 | `--max-model-len` |
| `max_sequences` | The engine's own | At least 1 | `--max-num-seqs` |
| `tokenizer` | The engine's own | Path | `--tokenizer` |
| `prefix_caching` | On | `true` or `false` | `--enable-prefix-caching` or `--no-enable-prefix-caching` |
| `kv_events` | On | `true` or `false` | `--kv-events-config` |
| `kv_lease_s` | `30` | Integer, at least 6 | `kv_lease_duration` of the NIXL connector |
| `gguf_plugin_python_sha256`, `gguf_plugin_extension_sha256` | Absent | 64 hexadecimal digits each, both or neither | Pins of the GGUF plugin |

| `extra_args` | Options |
| --- | --- |
| With a value | `--gpu-memory-utilization`, `--max-num-batched-tokens`, `--reasoning-parser`, `--attention-backend`, `--hf-config-path`, `--load-format` |
| Flags | `--trust-remote-code`, `--language-model-only`, `--enforce-eager`, `--async-scheduling`, `--no-disable-hybrid-kv-cache-manager`, `--disable-hybrid-kv-cache-manager`, `--no-enable-extensible-kv-cache` |

vLLM 0.34.0 and later expands the KV cache after warm-up if the engine process can open an NVIDIA IMEX channel. Otherwise, the cache size is fixed when NIXL is used. To use a fixed size on all hosts, set `--no-enable-extensible-kv-cache`.

| Environment | Names |
| --- | --- |
| Allowed prefixes | `VLLM_`, `UCX_`, `NIXL_`, `ROCM_`, `HIP_`, `HSA_`, `AITER_`, `PYTORCH_`, `SAFETENSORS_` |
| Set by the launcher | `ROCR_VISIBLE_DEVICES`, `NIXL_HOST_IP`, `VLLM_NIXL_SIDE_CHANNEL_HOST`, `VLLM_NIXL_SIDE_CHANNEL_PORT`, `VLLM_API_KEY` |
| Rejected | Any name that contains `SKIP_COMPAT` |

vLLM engines accept a model directory or a `.gguf` model file. For a `.gguf` file, `expected_packages` must also include `vllm-gguf-plugin`.

#### SGLang

SGLang engines use the `mooncake` connector and require a model directory. Model files are not supported.

`expected_packages` must include `sglang` and `mooncake-transfer-engine`. The latter can have a CUDA build suffix, such as `-cuda13`. `runtime.role` is not accepted, because the router assigns engine roles.

SGLang requires an admin key for role switching. The launcher passes the engine key as both `--api-key` and `--admin-api-key`. On SSH hosts, set `engineKey` in the secrets file. On Kubernetes, the controller generates the key unless `spec.engines.apiKeySecret` is set.

| Field | Default | Values | Launch flag |
| --- | --- | --- | --- |
| `decode_cuda_graph_memory_gb` | Required | Above 0 | Memory in GB that an engine reserves when it switches to decode |
| `block_size` | `1` | `1` | `--page-size` |
| `max_sequences` | `256` | From 1 to 256 | `--max-running-requests` |
| `context_length` | The engine's own | At least 1 | `--context-length` |
| `tokenizer` | The engine's own | Path | `--tokenizer-path` |
| `prefix_caching` | On | `true` or `false` | `--disable-radix-cache` when `false` |
| `kv_events` | On | `true` or `false` | `--kv-events-config` |

| `extra_args` | Options |
| --- | --- |
| With a value | `--mem-fraction-static`, `--chunked-prefill-size`, `--max-total-tokens`, `--max-prefill-tokens`, `--reasoning-parser`, `--load-format`, `--disaggregation-ib-device`, `--mamba-ssm-dtype`, `--max-mamba-cache-size`, `--mamba-radix-cache-strategy`, `--decode-attention-backend` |
| Flags | `--trust-remote-code`, `--disable-decode-cuda-graph`, `--disable-prefill-cuda-graph`, `--enable-mixed-chunk`, `--disable-overlap-schedule` |

Each option can be specified only once.

| Environment | Names |
| --- | --- |
| Allowed prefixes | `SGLANG_`, `MOONCAKE_`, `MC_`, `UCX_`, `NIXL_`, `NCCL_`, `PYTORCH_`, `SAFETENSORS_` |
| Set by the launcher | `SGLANG_HOST_IP`, `SGLANG_DISAGGREGATION_BOOTSTRAP_TIMEOUT`, `NARWHAL_SGLANG_BOOTSTRAP_HOST`, `NARWHAL_SGLANG_BOOTSTRAP_PORT`, `NARWHAL_SGLANG_API_KEY` |

#### TensorRT-LLM

TensorRT-LLM engines use the `ucx` connector by default and also support `nixl`. They require a model directory. Model files are not supported. `expected_packages` must include `tensorrt_llm`.

| Field | Default | Values | Launch flag or setting |
| --- | --- | --- | --- |
| `context_length` | Required | At least 1 | `--max_seq_len` |
| `max_sequences` | `64` | At least 1 | `--max_batch_size` |
| `block_size` | The engine's own | `8`, `16`, `32`, `64` or `128` | `kv_cache_config.tokens_per_block` of the engine configuration file |
| `tokenizer` | The engine's own | Path | `--tokenizer` |
| `prefix_caching` | On | `true` or `false` | `--set kv_cache_config.enable_block_reuse=true` or `=false` |
| `kv_events` | Off | `false` | None. The server publishes no event stream |
| `kv_lease_s` | `60` | Integer, at least 6 | `kv_transfer_timeout_ms` of the engine configuration file |
| `memory_reserve_mib` | `8192` | Integer, at least 1 | Memory reserve in MiB of an engine with `shared_device` or `bound_kv_cache` |
| `bound_kv_cache` | `false` | `true` or `false` | `true` needs `--free_gpu_memory_fraction` once in `extra_args`, above 0 and at most 1 |

| `extra_args` | Options |
| --- | --- |
| With a value | `--free_gpu_memory_fraction`, `--max_num_tokens`, `--reasoning_parser`, `--tool_parser`, `--chat_template` |
| Flags | `--trust_remote_code` |

The default for `--max_num_tokens` is 8192.

| Environment | Names |
| --- | --- |
| Allowed prefixes | `TRTLLM_`, `TLLM_`, `UCX_`, `NIXL_`, `NCCL_`, `PYTORCH_`, `SAFETENSORS_` |
| Set by the launcher | `TRTLLM_UCX_INTERFACE`, `NARWHAL_TRTLLM_TRANSFER_HOST`, `NARWHAL_TRTLLM_TRANSFER_PORT`, `NARWHAL_TRTLLM_API_KEY` |

## Launch record of one engine

`narwhal deploy` generates a launch record for each engine from its entry in the document. `narwhal-engine inspect-host` and `narwhal-engine prepare` read the record from the path in `NARWHAL_ENGINE_LAUNCH_CONFIG`. The record contains the fields of the launch entry and the following fields:

| Field | Meaning |
| --- | --- |
| `schema`, `schema_version` | `narwhal.engine-launch` and `1`. |
| `role` | Engine role, `engine-<n>`. |
| `transfer.gpu_tls` | The resolved UCX GPU transport. |
| `transfer.net_devices` | The device names, with `${NARWHAL_FABRIC_INTERFACE}` replaced by its value. |
| `environment` | The variable in `gpu_visibility_env`, set to the `gpu_ids` joined by commas, and `UCX_NET_DEVICES`. |

On SSH hosts, if several CUDA engines on a host use `gpu_tls: cuda`, the `CUDA_VISIBLE_DEVICES` of each engine lists its own GPUs first, followed by those of the other engines. This does not apply to engines with `shared_device`.

### NVLink transfers with SGLang

In an SSH fleet, SGLang engines transfer KV cache over NVLink when all of the following conditions are met:

- All engines run on one host with `gpu_tls: cuda` and without `shared_device`.
- Each engine lists the GPUs of the other engines in `nvlink_peers`.
- No engine sets any of the variables below in `runtime.environment`.

Narwhal then adds these variables to `environment`:

- `MOONCAKE_PROTOCOL=nvlink_intra`
- `SGLANG_MOONCAKE_CUSTOM_MEM_POOL=INTRA_NODE_NVLINK`
- `MC_INTRANODE_NVLINK=1`

For the other variables that `narwhal-engine` reads, see [Environment variables](environment.md#engine-role-environment).
