---
description: The launch inputs of spec.engines.launch and every field of the narwhal.engine-launch document, with the rules of each engine backend.
type: reference
---

# Engine launch settings

The launch settings of an engine have two forms. The entries of `spec.engines.launch` in a [NarwhalFleet](narwhalfleet.md) are the operator's inputs. The `narwhal.engine-launch` document is the result: one launch entry for each engine, from which `narwhal-engine` builds the engine's command line and environment. For the other fields of `spec.engines`, see [Engines and model](engines.md). For what each backend supports, see [Engine backends](../backends.md).

Launch settings apply to the vLLM, SGLang and TensorRT-LLM launchers.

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

A name in the form `NARWHAL_<input>` applies to every engine. A name in the form `NARWHAL_NODE_<n>_<input>` applies to engine `<n>`, counted from 1, and takes precedence.

Discovery reads each input and writes it into the launch document. For example, discovery writes this input:

```yaml
spec:
  engines:
    launch:
      - name: NARWHAL_CONTEXT_LENGTH
        value: "8192"
```

into `runtime.context_length` of every engine as a number:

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
| `KV_CACHE_DTYPE` | `auto` | All | `auto`, `fp8` or `fp8_e4m3` on vLLM, `auto` or `fp8_e4m3` on SGLang, `auto` or `fp8` on TensorRT-LLM. Fleet-wide only. |
| `CONTEXT_LENGTH` | `max_position_embeddings` of the checkpoint, at most 16384 | All | Context length in tokens. |
| `MAX_SEQUENCES` | `64` for vLLM. Unset for SGLang and TensorRT-LLM | All | Value of `runtime.max_sequences`. |
| `BLOCK_SIZE` | `128` | vLLM | Value of `runtime.block_size`. |
| `PREFIX_CACHING` | Unset | All | `true` or `false`. Value of `runtime.prefix_caching`. |
| `KV_EVENTS` | Unset | vLLM, SGLang | `true` or `false`. Value of `runtime.kv_events`. TensorRT-LLM accepts only `false`. |
| `TOKENIZER` | Unset. `/model` for a GGUF model on vLLM | All | Value of `runtime.tokenizer`. |
| `LANGUAGE_MODEL_ONLY` | Unset | vLLM | `true` or `false`. For a multimodal GGUF model, discovery adds `--language-model-only` unless the value is `false`. Fleet-wide only. |
| `GUIDED_DECODING` | Unset | TensorRT-LLM | `true` or `false`. Value of `runtime.guided_decoding`. |
| `ENGINE_ARGS` | `["--gpu-memory-utilization", "0.9"]` for vLLM, plus `"--enforce-eager"` for GGUF models, `[]` for the others | All | JSON array that becomes `runtime.extra_args`. |
| `ENGINE_ENV` | `{}` | All | JSON object of variables that override the environment carried over from the engine image. |
| `DECODE_CUDA_GRAPH_MEMORY_GB` | None. Required. `narwhal deploy init` writes `2` for SGLang | SGLang | Value of `runtime.decode_cuda_graph_memory_gb`. |
| `GGUF_PLUGIN_PYTHON_SHA256`, `GGUF_PLUGIN_EXTENSION_SHA256` | None. Required for a GGUF model | vLLM | SHA-256 digests of the GGUF plugin, as 64 hexadecimal digits. |
| `TRANSFER_TRANSPORT` | `ucx_rdma` when the engines span machines that each have an active host channel adapter (HCA) port, `ucx_tcp` otherwise | All | KV transfer transport: `ucx_tcp` or `ucx_rdma`. |
| `TRANSFER_NET_DEVICES` | The fabric interface of the engine for `ucx_tcp`. The HCA and port that discovery finds for `ucx_rdma` | All | Value of `transfer.net_devices`. |
| `TRANSFER_DEVICES` | `[]`. The verbs device of the HCA for `ucx_rdma`, when discovery finds one | All | JSON array that becomes `transfer.devices`. |
| `MODEL_CONFIG_SHA256` | Unset | All | SHA-256 that `config.json` of the checkpoint must have. Discovery fails when the digest differs. |

The number of IDs in a `GPU_IDS` entry must equal `spec.engines.gpusPerEngine` when the fleet sets that field. The GPUs of one engine must be the same product, and the engines of a host must not share a GPU.

Discovery adds the flag that trusts remote code when the model or tokenizer configuration uses custom code. For a GGUF model on vLLM it adds `--load-format gguf` and `--hf-config-path /model`. From SGLang 0.5.23 it adds `--decode-attention-backend flashinfer`, and from SGLang 1.0.0 `--prefill-attention-backend flashinfer`. For a model with convolution or state-space layers, vLLM gets `VLLM_SSM_CONV_STATE_LAYOUT=DS` in `runtime.environment`. On SGLang before 0.5.23, the same model gets `--mamba-radix-cache-strategy no_buffer` and `--disable-overlap-schedule` unless prefix caching is off.

The fleet refuses an entry in these cases:

- Another field of the fleet sets the variable, such as `NARWHAL_ENGINE_IMAGE`, `NARWHAL_MODEL_DIR` or `NARWHAL_FABRIC_INTERFACE`. The error reports that field.
- The name contains a credential word such as `SECRET`, `PASSWORD`, `TOKEN` or `KEY`. The engine API key belongs in `spec.engines.apiKeySecret` or in the secrets file, and the control token in `spec.controlTokenSecret` or in the secrets file.

For the variable that each fleet field sets, see [Environment variables](environment.md).

## The `narwhal.engine-launch` document

On SSH hosts, the `discover` stage writes the document to `engine-launch.local.json` in the `--config` directory. The repository file `config/engine-launch.example.json` is a template for a document written by hand. For that path, see [Running a router with existing engines](../../deploy/manual.md).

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

`shared_device` has exactly these four fields. It needs `CUDA_VISIBLE_DEVICES`, one GPU and a tensor parallel size of 1. A Kubernetes engine cannot use it.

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
| `expected_packages` | Object of package names and version strings | Resolved package versions required in the engine image. Without a local label (such as `2.13.0`), a version matches the release with or without one (such as `2.13.0+cu130`). With a local label, it must match exactly. |
| `model_dtype` | `bfloat16` or `float16` | Model dtype. |
| `kv_cache_dtype` | See [`KV_CACHE_DTYPE`](#launch-inputs) | KV cache dtype. |
| `context_length` | Integer, at least 1 | Context length in tokens. |
| `max_sequences` | Integer, at least 1 | Limit of concurrent sequences. |
| `block_size` | Integer | Tokens in one KV cache block. |
| `prefix_caching` | `true` or `false` | Prefix caching of the engine. On when absent. |
| `kv_events` | `true` or `false` | Publication of cache events. `true` needs prefix caching. |
| `tokenizer` | Path | Tokenizer path. It must not start with `-`. |
| `environment` | Object of names and string values | Environment variables of the engine process. |
| `extra_args` | Array of strings | More engine arguments, from the allowed options of the backend. |

`narwhal deploy` refuses a document whose engines differ in `backend`, `model_dtype` or `kv_cache_dtype`.

`extra_args` must not contain a flag that another field in the launch document sets. A name in `environment` consists of upper-case letters, digits and underscores, and each value fits on one line. The name must start with one of the prefixes of the backend or be `LD_LIBRARY_PATH` or `PYTHONPATH`. It must not be a variable that the launcher owns or contain `PASSWORD`, `TOKEN`, `SECRET`, `API_KEY` or `SSH`.

The launcher owns these variables for every backend and refuses them in `environment`: `CUDA_VISIBLE_DEVICES`, `UCX_NET_DEVICES`, `UCX_TLS`, `UCX_SHM_DEVICES` and `UCX_TCP_PORT_RANGE`. The vLLM launcher also owns `ROCR_VISIBLE_DEVICES`.

#### vLLM

`expected_packages` needs `vllm` and one of `nixl` and `nixl-rocm`.

| Field | Default | Values | Launch flag |
| --- | --- | --- | --- |
| `block_size` | Required | At least 1 | `--block-size` |
| `context_length` | The engine's own | At least 1 | `--max-model-len` |
| `max_sequences` | The engine's own | At least 1 | `--max-num-seqs` |
| `tokenizer` | The engine's own | Path | `--tokenizer` |
| `prefix_caching` | On | `true` or `false` | `--enable-prefix-caching` or `--no-enable-prefix-caching` |
| `kv_events` | On | `true` or `false` | `--kv-events-config`, with `buffer_steps` set to `1000` when `true` |
| `media_domains` | Empty | Array of lowercase host names | `--allowed-media-domains` |
| `kv_lease_s` | `30` | Integer, at least 6 | `kv_lease_duration` of the NIXL connector |
| `gguf_plugin_python_sha256`, `gguf_plugin_extension_sha256` | Absent | 64 hexadecimal digits each, both or neither | Pins of the GGUF plugin |

| `extra_args` | Options |
| --- | --- |
| With a value | `--gpu-memory-utilization`, `--max-num-batched-tokens`, `--reasoning-parser`, `--tool-call-parser`, `--attention-backend`, `--hf-config-path`, `--load-format` |
| Flags | `--trust-remote-code`, `--enable-auto-tool-choice`, `--language-model-only`, `--enforce-eager`, `--async-scheduling`, `--no-disable-hybrid-kv-cache-manager`, `--disable-hybrid-kv-cache-manager`, `--no-enable-extensible-kv-cache` |

From 0.34.0, vLLM grows its KV cache after warm-up when the engine process can open an NVIDIA IMEX channel, and keeps a fixed cache under NIXL otherwise. `--no-enable-extensible-kv-cache` keeps it fixed on every host.

Environment prefixes: `VLLM_`, `UCX_`, `NIXL_`, `ROCM_`, `HIP_`, `HSA_`, `AITER_`, `PYTORCH_` and `SAFETENSORS_`. A name that contains `SKIP_COMPAT` is refused. The launcher also owns `NIXL_HOST_IP`, `VLLM_NIXL_SIDE_CHANNEL_HOST`, `VLLM_NIXL_SIDE_CHANNEL_PORT`, `VLLM_API_KEY`, `VLLM_MEDIA_CONNECTOR` and `VLLM_MEDIA_URL_ALLOW_REDIRECTS`.

Discovery sets `media_domains` from `spec.serving.mediaDomains`. In a document written by hand, use the same hosts as `serving.media_domains` in the router fleet file. The launcher sets `VLLM_MEDIA_URL_ALLOW_REDIRECTS=0`, so an allowed host cannot redirect an engine to another host, and `VLLM_MEDIA_CONNECTOR=http`, the connector that checks the list. See [Media URLs](../../concepts/security.md#media-urls).

A model file must be a `.gguf` file, and `expected_packages` must then include `vllm-gguf-plugin`.

#### SGLang

`connector` is `mooncake`. `expected_packages` needs `sglang` and `mooncake-transfer-engine`, whose name may end in a CUDA build suffix such as `-cuda13`. `runtime.role` is refused, because the router sets the role.

| Field | Default | Values | Launch flag |
| --- | --- | --- | --- |
| `decode_cuda_graph_memory_gb` | Required | Above 0 | Memory in GB that an engine reserves when it switches to decode |
| `block_size` | `1` | `1` | `--page-size` |
| `max_sequences` | `256` | From 1 to 256 | `--max-running-requests` |
| `context_length` | The engine's own | At least 1 | `--context-length` |
| `tokenizer` | The engine's own | Path | `--tokenizer-path` |
| `prefix_caching` | On | `true` or `false` | `--disable-radix-cache` when `false` |
| `kv_events` | On | `true` or `false` | `--kv-events-config` |

SGLang can cap running requests below `max_sequences`. See [Sequence limit](../../concepts/attestation.md#sequence-limit).

| `extra_args` | Options |
| --- | --- |
| With a value | `--mem-fraction-static`, `--chunked-prefill-size`, `--max-total-tokens`, `--max-prefill-tokens`, `--reasoning-parser`, `--tool-call-parser`, `--load-format`, `--disaggregation-ib-device`, `--mamba-ssm-dtype`, `--max-mamba-cache-size`, `--mamba-radix-cache-strategy`, `--decode-attention-backend`, `--prefill-attention-backend` |
| Flags | `--trust-remote-code`, `--disable-decode-cuda-graph`, `--disable-prefill-cuda-graph`, `--enable-mixed-chunk`, `--disable-overlap-schedule` |

Each option appears at most once. Environment prefixes: `SGLANG_`, `MOONCAKE_`, `MC_`, `UCX_`, `NIXL_`, `NCCL_`, `PYTORCH_` and `SAFETENSORS_`. The launcher also owns `SGLANG_HOST_IP`, `SGLANG_DISAGGREGATION_BOOTSTRAP_TIMEOUT`, `NARWHAL_SGLANG_BOOTSTRAP_HOST`, `NARWHAL_SGLANG_BOOTSTRAP_PORT` and `NARWHAL_SGLANG_API_KEY`.

Some SGLang tool parsers, such as `qwen3_coder`, `pythonic`, and `deepseekv3`, buffer output until an argument or the entire tool call is complete. For chat requests with `tools` (unless `tool_choice` is `none`), the router waits past `engine.decode_read_timeout_s`, up to `serving.request_timeout_s`. If the [liveness sweep](../../concepts/engine-health.md#liveness-sweep) ejects the engine, the router stops waiting at the next `engine.decode_read_timeout_s` interval. If the engine stops responding while draining, or if `recovery.liveness_every` or `engine.decode_read_timeout_s` is 0, the router waits until `serving.request_timeout_s`.

An SGLang engine takes a model directory. A model file is refused.

SGLang requires an admin key for requests that change an engine's role. Narwhal supplies the engine API key as both `--api-key` and `--admin-api-key`. On SSH hosts, set `engineKey` in the secrets file. On Kubernetes, the controller generates the key when `spec.engines.apiKeySecret` is unset.

#### TensorRT-LLM

`connector` is `ucx` or `nixl`, and the default is `ucx`. `expected_packages` needs `tensorrt_llm`.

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
| `guided_decoding` | `true` | `true` or `false` | `guided_decoding_backend` of the engine configuration file, set to `xgrammar` when `true` |
| `bound_kv_cache` | `false` | `true` or `false` | `true` needs `--free_gpu_memory_fraction` once in `extra_args`, above 0 and at most 1 |

| `extra_args` | Options |
| --- | --- |
| With a value | `--free_gpu_memory_fraction`, `--max_num_tokens`, `--reasoning_parser`, `--tool_parser`, `--chat_template` |
| Flags | `--trust_remote_code` |

The launcher passes `--max_num_tokens 8192` unless `extra_args` contains the option. Environment prefixes: `TRTLLM_`, `TLLM_`, `UCX_`, `NIXL_`, `NCCL_`, `PYTORCH_` and `SAFETENSORS_`. The launcher also owns `TRTLLM_UCX_INTERFACE`, `NARWHAL_TRTLLM_TRANSFER_HOST`, `NARWHAL_TRTLLM_TRANSFER_PORT` and `NARWHAL_TRTLLM_API_KEY`.

Structured output requires `guided_decoding`. If `xgrammar` doesn't support the model's tokenizer, or the model directory doesn't include one, the engine fails to start. Set `guided_decoding` to `false` for those models. The engine then ignores `response_format`.

A TensorRT-LLM engine takes a model directory. A model file is refused.

## Launch record of one engine

The launch record is output. `narwhal deploy` writes one for each engine from its entry in the document, and `narwhal-engine inspect-host` and `narwhal-engine prepare` read the record in `NARWHAL_ENGINE_LAUNCH_CONFIG`. The record has the fields of the launch entry and these additions:

| Field | Meaning |
| --- | --- |
| `schema`, `schema_version` | `narwhal.engine-launch` and `1`. |
| `role` | Engine role, `engine-<n>`. |
| `transfer.gpu_tls` | The resolved UCX GPU transport. |
| `transfer.net_devices` | The device names, with `${NARWHAL_FABRIC_INTERFACE}` replaced by its value. |
| `environment` | The variable in `gpu_visibility_env`, set to the `gpu_ids` joined by commas, and `UCX_NET_DEVICES`. |

On SSH hosts, CUDA engines of one host whose `gpu_tls` is `cuda` each see the GPUs of the others in `CUDA_VISIBLE_DEVICES`, after their own. An engine with `shared_device` is the exception.

When every engine of an SSH fleet runs on one host with `gpu_tls` `cuda`, without `shared_device`, and lists the GPUs of the others in `nvlink_peers`, SGLang engines also get `MOONCAKE_PROTOCOL=nvlink_intra`, `SGLANG_MOONCAKE_CUSTOM_MEM_POOL=INTRA_NODE_NVLINK` and `MC_INTRANODE_NVLINK=1` in `environment`. The engines get none of these variables when `runtime.environment` of an engine sets one of them.

For the other variables `narwhal-engine` reads, see [Environment variables](environment.md#engine-role-environment).
