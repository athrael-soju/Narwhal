---
description: Engine endpoints, engine launch records and runtime image verification for a Narwhal fleet.
---

# Engine endpoints and launch records

## Engine endpoints generated from node environments

An engine URL is the base URL of the engine's HTTP server, such as `http://10.0.0.11:8000`. The attestation sidecar URL ends in `/v1/attestation`, such as `http://10.0.0.11:8010/v1/attestation`. The router must reach both.

Discovery builds both URLs from each engine's fabric interface, engine port and attestation port. It derives them, as [Engine topology](04-Deployment-Inputs.md#engine-topology) describes, unless the fleet file's `spec.engines.fabricInterface` and `spec.engines.ports`, or the engine's own entry of `spec.engines.nodes`, give them.

For each engine `<n>`, discovery writes `NARWHAL_NODE_<n>_IP` to `config/deployment.env` with the global address of the selected interface, leaving out loopback, link-local and multicast addresses. It writes `NARWHAL_NODE_<n>_URL` and `NARWHAL_NODE_<n>_ATTESTATION_URL` as HTTP URLs on that address, with brackets around an IPv6 host.

Set an override for one engine in the fleet file for each of these conditions:

| Condition                                              | Set                                                                                                   |
| ------------------------------------------------------ | ----------------------------------------------------------------------------------------------------- |
| The interface has multiple global addresses            | `address` in the engine's entry of `spec.ssh.engines`, a global address on the selected fabric interface |
| The engine service uses another reachable address      | `url` in that entry, `http://<host>:<port>`                                                            |
| The attestation service uses another reachable address | `attestationUrl` in that entry, `http://<host>:<port>/v1/attestation`                                  |
| A service port changes                                 | `ports.engine` or `ports.attestation` in the engine's entry of `spec.engines.nodes`                    |

The generated fleet references the derived variables:

```json
{
  "iid": "n1",
  "url": "${NARWHAL_NODE_1_URL}",
  "attestation_url": "${NARWHAL_NODE_1_ATTESTATION_URL}",
  "role": "prefill"
}
```

A fleet you write by hand can hold a single engine, with both [role floors](02-Serving-and-Role-Control.md#role-floors) at `1`.

Run the profiling, preflight and serving commands by hand in the [router-role shell](../deploy/02-Install.md#opening-a-role-shell), whose role environment sets `NARWHAL_FLEET`, and pass `--fleet "$NARWHAL_FLEET"`.

## Engine launch records

Discovery writes the launch records to `engine-launch.local.json` in its configuration directory. Under `narwhal deploy run`, that is `config/` of the `discover` attempt. When `discover` runs alone, it is the `--config` directory, `config` by default.

The file holds one launch record per `engine-<n>` role. Discovery builds each record from these sources:

- the detected GPUs and their device paths
- the image's package versions
- the model configuration
- the [launch policy](../deploy/01-Discover.md#confirming-the-launch-policy) in the fleet's `spec.engines.launch` entries

Discovery also writes `engine-launch.sources.json` beside the file. That file maps each role to its inspection file and policy source.

To change GPU allocation or runtime policy, change the `spec.engines.launch` entry and run `narwhal deploy run` again. A changed entry reruns `discover` and every stage after it. When you run `discover` alone, move the previous generated files aside, then rerun it with a new `--out` directory.

### Allocation and transport fields

Each launch record holds these allocation and transport fields:

| Field                  | Deployment meaning                                                                                                                                                                                 |
| ---------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `accelerator`          | Product name from host inspection, compared against the fleet's hardware fields.                                                                                                                   |
| `gpu_ids`              | Distinct GPU indices or UUIDs for the replica.                                                                                                                                                     |
| `tensor_parallel_size` | TP size for the replica, from 1 to the number of `gpu_ids`.                                                                                                                                        |
| `gpu_visibility_env`   | GPU visibility variable, `ROCR_VISIBLE_DEVICES` or `CUDA_VISIBLE_DEVICES`.                                                                                                                         |
| `accelerator_devices`  | Host device paths mapped into the container. On ROCm they include `/dev/kfd` and the DRI render device of each allocated GPU.                                                                      |
| `network_mode`         | `host`.                                                                                                                                                                                            |
| `transfer.transport`   | `ucx_tcp` or `ucx_rdma`.                                                                                                                                                                           |
| `transfer.net_devices` | Ethernet interface names for `ucx_tcp`, or `HCA:port` names for `ucx_rdma`. A Kubernetes plan takes one `HCA:port` and keeps only its port. The engine pod uses the HCA that the RDMA device plugin allocates to it. |
| `transfer.devices`     | Transport device paths mapped into the container, required for `ucx_rdma`.                                                                                                                         |
| `transfer.gpu_tls`     | UCX GPU transport. For `ucx_tcp`, `cuda`, the default, or `cuda_copy` on CUDA, and `rocm` on ROCm. For `ucx_rdma`, `cuda_copy` on CUDA and `rocm_copy` on ROCm. |
| `nvlink_peers`         | GPUs of the host, by index and UUID, that every GPU of the engine reaches over NVLink, from `nvidia-smi topo -p2p n` in discovery. Absent when discovery read no NVLink matrix. |
| `shared_device`        | Optional allocation that shares one GPU with other engines, with the fields of the fleet's [`shared_device`](01-Fleet-Schema.md#shared-device-allocation). It requires one CUDA GPU and TP size 1. |
| `sources`              | Allocation, device, transfer and runtime definitions that produced the record. Discovery names the inspection file by its output folder and file name, such as `discovery/engine-1.json` in a `discover` attempt. An unchanged fleet therefore gets the same record in every run. `engine-launch.sources.json` gives the full path. |

The `roles` stage adds the record's `environment`, which sets the visible GPUs and `UCX_NET_DEVICES`, and copies each engine's record into the host's deployment directory as `config/engine-launch.engine-<n>.json`.

Take a host with several engines whose `transfer.gpu_tls` is `cuda`. For each dedicated-GPU engine, `images` lists the engine's own `gpu_ids` first in `CUDA_VISIBLE_DEVICES`. The GPUs of the host's other such engines follow. The engine runs on its own `gpu_ids`. The extra GPUs let UCX move KV between colocated engines over CUDA IPC.

A `shared_device` engine sees only its own GPU, and the other engines' lists leave it out. An engine with `cuda_copy` sees only its own GPUs. Under the container backend, an engine runs in the host PID namespace when it has `cuda` and either sees another engine's GPUs or sets `shared_device`. UCX CUDA IPC reaches a peer only from the same PID namespace.

With `ucx_rdma`, the launcher sets `UCX_SHM_DEVICES=none` and the GPU transport is `cuda_copy` or `rocm_copy`, which leaves GPU IPC out of `UCX_TLS`. Engines on one host then send KV to each other over their HCAs.

On vLLM, an engine has CUDA IPC peers when `transfer.gpu_tls` is `cuda` and the engine shares a GPU or can see another engine's GPUs. [Peer memory release](../concepts/03-Failure-and-State.md#peer-memory-release) depends on `UCX_CUDA_IPC_CACHE` in `runtime.environment`.

After an error in a fleet file input or a remote prerequisite, fix it and prepare a new run.


## Runtime launch records and image verification

Each launch record holds a `runtime` object that [`narwhal-engine`](../cli/Engine.md) reads.

These `runtime` fields apply to every backend:

| Runtime field       | Value                                                                                                         |
| ------------------- | ------------------------------------------------------------------------------------------------------------- |
| `backend`           | `vllm`, the default, `sglang` or `trtllm`.                                                                    |
| `expected_packages` | Exact installed versions that `narwhal-engine check` verifies, including the engine and its transfer package. |
| `model_dtype`       | `bfloat16` or `float16`, passed as `--dtype`, or as `dtype` in the TensorRT-LLM configuration file.          |
| `kv_cache_dtype`    | `auto`, passed as `--kv-cache-dtype`, or as `--kv_cache_dtype` on TensorRT-LLM.                               |
| `environment`       | Image-local `LD_LIBRARY_PATH`, `PYTHONPATH`, and variables with one of the backend's prefixes.                |
| `extra_args`        | Engine options from the backend's allowlist.                                                                  |

Variable names in `environment` must be uppercase, and values must fit on one line. The launcher sets the model path, served model name, bind address, HTTP port, TP size and KV transfer settings. It also sets GPU visibility, advertised addresses and ports, `UCX_TLS`, `UCX_SHM_DEVICES` for `ucx_rdma`, `UCX_TCP_PORT_RANGE` and the engine credential. [Engine environment](../cli/Engine.md#engine-environment) lists the variables it writes.

When the model's `config.json` or `tokenizer_config.json` contains an `auto_map`, discovery adds `--trust-remote-code` to the engine arguments, or `--trust_remote_code` on TensorRT-LLM.

### Launch settings for every backend

These `runtime` fields apply to every backend, and the launcher passes each one with that backend's flag:

| Runtime field    | Value                                                  | vLLM                                                                                                | SGLang                                                    | TensorRT-LLM                                                                  |
| ---------------- | ------------------------------------------------------ | --------------------------------------------------------------------------------------------------- | --------------------------------------------------------- | ----------------------------------------------------------------------------- |
| `context_length` | Most tokens in one request, prompt and output together | `--max-model-len`                                                                                   | `--context-length`                                        | `--max_seq_len`, required                                                     |
| `max_sequences`  | Most requests the engine runs at once                  | `--max-num-seqs`                                                                                    | `--max-running-requests`, from 1 to 256, `256` when unset | `--max_batch_size`, `64` when unset                                           |
| `prefix_caching` | `true` or `false`                                      | `--enable-prefix-caching` or `--no-enable-prefix-caching`                                           | `--disable-radix-cache` when `false`                      | `--set kv_cache_config.enable_block_reuse=true` or `=false`                   |
| `kv_events`      | `true` or `false`. `true` requires prefix caching.     | `--kv-events-config` with `{"enable_kv_cache_events": false}` when `false` and prefix caching is on | No `--kv-events-config` when `false`                      | `false` or unset. The engine publishes no cache events.                       |
| `tokenizer`      | Tokenizer path                                         | `--tokenizer`                                                                                       | `--tokenizer-path`                                        | `--tokenizer`                                                                 |
| `block_size`     | Tokens per KV cache block                              | `--block-size`, required                                                                            | `--page-size`, fixed at `1`                               | `kv_cache_config.tokens_per_block` in the configuration file: 8, 16, 32, 64 or 128 |

If you leave a field unset and the table gives no default, the engine uses its own default. Prefix caching is on unless its field is `false`. Cache events are on unless `kv_events` is `false`, except on TensorRT-LLM.

`extra_args` rejects every flag in this table and `--kv-events-config`.

Set the share of GPU memory the engine uses in `extra_args`. Use `--gpu-memory-utilization` on vLLM or `--mem-fraction-static` on SGLang. With `shared_device`, set it once, to `shared_device.gpu_memory_utilization`.

On TensorRT-LLM, the KV cache gets `--free_gpu_memory_fraction` of the GPU memory left after the model loads, `0.9` by default. With `shared_device` or `runtime.bound_kv_cache`, the launcher also bounds a TensorRT-LLM engine's KV cache. The bound is `--free_gpu_memory_fraction` times the GPU's total memory, less the checkpoint's weight bytes divided by `tensor_parallel_size`, and less `runtime.memory_reserve_mib`.

### vLLM runtime fields

A vLLM record adds the optional `kv_lease_s`, the number of seconds a prefill engine keeps a request's KV blocks for the decode engine to fetch. It takes a whole number of at least 6 and defaults to `30`. The launcher passes it as `kv_lease_duration`, and the router sets the [KV handoff bound](02-Serving-and-Role-Control.md#kv-handoff-bound) from it.

`expected_packages` must pin `vllm` and either `nixl` or `nixl-rocm`, and for a GGUF model `vllm-gguf-plugin`. The optional `gguf_plugin_python_sha256` and `gguf_plugin_extension_sha256` pin the GGUF plugin's Python sources and CUDA extension. Set both or neither, each as a SHA-256 digest. `narwhal-engine check` fails when the plugin in the image or the native runtime differs from them. `environment` accepts the prefixes `VLLM_`, `UCX_`, `NIXL_`, `ROCM_`, `HIP_`, `HSA_`, `AITER_`, `PYTORCH_` and `SAFETENSORS_`. It rejects the launcher-managed variables `ROCR_VISIBLE_DEVICES`, `CUDA_VISIBLE_DEVICES`, `UCX_NET_DEVICES`, `UCX_TLS`, `UCX_SHM_DEVICES`, `UCX_TCP_PORT_RANGE`, `NIXL_HOST_IP`, `VLLM_NIXL_SIDE_CHANNEL_HOST`, `VLLM_NIXL_SIDE_CHANNEL_PORT` and `VLLM_API_KEY`, and names containing `PASSWORD`, `TOKEN`, `SECRET`, `API_KEY`, `SSH` or `SKIP_COMPAT`.

`extra_args` accepts these options, each with a value: `--gpu-memory-utilization`, `--max-num-batched-tokens`, `--reasoning-parser`, `--attention-backend`, `--hf-config-path` and `--load-format`. It accepts these flags: `--trust-remote-code`, `--language-model-only`, `--enforce-eager`, `--async-scheduling`, `--disable-hybrid-kv-cache-manager` and `--no-disable-hybrid-kv-cache-manager`. `narwhal deploy package` requires `runtime.max_sequences`.

The launcher configures `NixlConnector` with `kv_role` `kv_both`, the UCX backend, `kv_load_failure_policy` `fail`, `enforce_handshake_compat` `true` and `kv_lease_duration`.

When model metadata identifies convolutional state-space model (SSM) transfer state, discovery sets `VLLM_SSM_CONV_STATE_LAYOUT=DS`, and any other value of that variable in `NARWHAL_ENGINE_ENV` fails discovery.

### SGLang runtime fields

With `NARWHAL_ENGINE_BACKEND=sglang`, [discovery](../deploy/01-Discover.md#confirming-the-launch-policy) sets `runtime.backend` to `sglang` and writes these fields:

| Runtime field                 | Value                                                                                                                                       |
| ----------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------- |
| `connector`                   | `mooncake`, from `NARWHAL_ENGINE_CONNECTOR`.                                                                                                |
| `decode_cuda_graph_memory_gb` | Positive GB of CUDA graph memory that the engine reserves when it switches to decode, from `NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB`. Required. |

`expected_packages` must pin `sglang` and the connector's transfer package, `mooncake-transfer-engine`, or one CUDA build of it such as `mooncake-transfer-engine-cuda13`. `environment` accepts the prefixes `SGLANG_`, `MOONCAKE_`, `MC_`, `UCX_`, `NIXL_`, `NCCL_`, `PYTORCH_` and `SAFETENSORS_`. It rejects the launcher-managed variables `CUDA_VISIBLE_DEVICES`, `UCX_NET_DEVICES`, `UCX_TLS`, `UCX_SHM_DEVICES`, `UCX_TCP_PORT_RANGE`, `SGLANG_HOST_IP`, `SGLANG_DISAGGREGATION_BOOTSTRAP_TIMEOUT`, `NARWHAL_SGLANG_BOOTSTRAP_HOST`, `NARWHAL_SGLANG_BOOTSTRAP_PORT` and `NARWHAL_SGLANG_API_KEY`, and names containing `PASSWORD`, `TOKEN`, `SECRET`, `API_KEY` or `SSH`.

`extra_args` accepts these options, each with a value: `--mem-fraction-static`, `--chunked-prefill-size`, `--max-total-tokens`, `--max-prefill-tokens`, `--reasoning-parser`, `--load-format`, `--disaggregation-ib-device`, `--mamba-ssm-dtype`, `--max-mamba-cache-size`, `--mamba-radix-cache-strategy` and `--decode-attention-backend`. It accepts these flags: `--trust-remote-code`, `--disable-cuda-graph`, `--enable-mixed-chunk` and `--disable-overlap-schedule`. Each option and flag may appear once.

The launcher sets `--page-size 1`, `--attention-backend triton`, `--stream-interval 1`, `--enable-metrics`, `--enable-cache-report`, `--disaggregation-mode` with the launch role, and `--disaggregation-transfer-backend` with the connector. It passes `max_sequences` as `--max-running-requests`, or `256` when unset. It adds `--kv-events-config` while prefix caching and `kv_events` are on.

At engine start, the launcher passes `NARWHAL_KV_SIDE_CHANNEL_PORT` as `--disaggregation-bootstrap-port`. It passes the engine credential, if any, as `--api-key`.

The launch wrapper runs SGLang's server in its own process. It adds `--api-key` only to the server's in-memory arguments, so the key appears in no process's command line.

SGLang logs its arguments at startup. The wrapper replaces the key with `[REDACTED]` in everything the server's process logs or writes to stdout and stderr.

When every engine of the fleet runs on one host with `transfer.gpu_tls` `cuda`, none sets `shared_device` and each lists every other engine's GPUs in `nvlink_peers`, the `roles` stage adds `MOONCAKE_PROTOCOL=nvlink_intra`, `SGLANG_MOONCAKE_CUSTOM_MEM_POOL=INTRA_NODE_NVLINK` and `MC_INTRANODE_NVLINK=1` to each launch record's `environment`, and Mooncake moves KV between the engines over NVLink. Mooncake ignores `UCX_TLS`; without these variables it uses RDMA through the host's NICs. When any engine's `runtime.environment` sets one of the variables, no engine gets them, since engines on different Mooncake transports cannot reach each other. A fleet across several hosts, or one whose GPUs lack NVLink between them, keeps Mooncake's default.

Prefill and decode engines must use the same page size. A decode engine that connects to a prefill engine with a different page size fails with `Page size mismatch`.

Every engine launches as prefill with `--enable-pd-role-switch`. The router switches its role at runtime through `POST /pd_role_switch`. Every switch request, including those from profiling, preflight and `narwhal dev`, allows the engine at least 60 s to reply.

The launch wrapper keeps each engine's Mooncake memory registrations across role switches. Each engine process logs `narwhal: Mooncake registrations are kept across role switches`.

An engine that holds KV pages from an aborted transfer refuses a switch with `instance is not idle; deferred KV releases are pending` until it releases them.

While prefix caching is on, the launcher also adds `--disaggregation-decode-enable-radix-cache`. A switched decode engine then evicts finished requests to admit new ones.

On SGLang 0.5.23 and later, discovery adds `--decode-attention-backend flashinfer` to every SGLang engine unless the engine arguments set `--decode-attention-backend`.

On an SGLang release before 0.5.23, discovery adds `--mamba-radix-cache-strategy no_buffer` and `--disable-overlap-schedule` to every SGLang engine for a model with SSM state. It does not add them when the engine arguments already set `--mamba-radix-cache-strategy` or `NARWHAL_PREFIX_CACHING` is `false`.

With the overlap scheduler on, those releases use `extra_buffer` for a model that supports it. An engine switched to decode then exits under sustained load. On those releases, when your `NARWHAL_ENGINE_ARGS` sets `--mamba-radix-cache-strategy`, set it to `no_buffer` and add `--disable-overlap-schedule`.

`--disaggregation-ib-device` names the InfiniBand devices an engine uses for KV transfer. Without it, SGLang detects the devices itself. Engines whose `--disaggregation-ib-device` differs fall into different cache groups. [`transfer-measure`](../deploy/04-Qualify-Fabric.md#measuring-kv-handoffs) then finds no peer for them and fails with `no other engine matches it`. Leave the option unset, or give it the same value on every engine of a cache group.

`narwhal-engine prepare` rejects a native SGLang launch whose model path is a file.

### TensorRT-LLM runtime fields

With `NARWHAL_ENGINE_BACKEND=trtllm`, [discovery](../deploy/01-Discover.md#confirming-the-launch-policy) sets `runtime.backend` to `trtllm` and `runtime.connector` to `NARWHAL_ENGINE_CONNECTOR`: `ucx`, the default, or `nixl`. Discovery fails when `NARWHAL_KV_EVENTS` is `true`.

A TensorRT-LLM record adds three optional fields:

- `bound_kv_cache`, `false` by default, applies the bound of a shared GPU to an engine on a GPU of its own when `true`. It requires `--free_gpu_memory_fraction` once in `extra_args`, above 0 and at most 1. The Narwhal dev TensorRT-LLM runtime sets both.
- `memory_reserve_mib`, `8192` by default, is the memory in MiB that the bound leaves an engine for activations, CUDA graphs and transfer buffers. Raise it when `narwhal-engine start-shared` reports that observed shared GPU use exceeds the device allowance.
- `kv_lease_s` is the number of seconds a context engine keeps a request's KV cache for the generation engine to fetch. It takes a whole number of at least 6 and defaults to `60`. The launcher passes it as `kv_transfer_timeout_ms`, and the router sets the [KV handoff bound](02-Serving-and-Role-Control.md#kv-handoff-bound) from it.

`expected_packages` must pin `tensorrt_llm`, which also holds the cache transceiver. `environment` accepts the prefixes `TRTLLM_`, `TLLM_`, `UCX_`, `NIXL_`, `NCCL_`, `PYTORCH_` and `SAFETENSORS_`. It rejects the launcher-managed variables `CUDA_VISIBLE_DEVICES`, `UCX_NET_DEVICES`, `UCX_TLS`, `UCX_SHM_DEVICES`, `UCX_TCP_PORT_RANGE`, `TRTLLM_UCX_INTERFACE`, `NARWHAL_TRTLLM_TRANSFER_HOST`, `NARWHAL_TRTLLM_TRANSFER_PORT` and `NARWHAL_TRTLLM_API_KEY`, and names containing `PASSWORD`, `TOKEN`, `SECRET`, `API_KEY` or `SSH`. `extra_args` accepts the options `--free_gpu_memory_fraction`, `--max_num_tokens`, `--reasoning_parser`, `--tool_parser` and `--chat_template`, each with a value, and the flag `--trust_remote_code`.

The launcher starts `trtllm-serve serve` with `--backend pytorch` and `--num_serve_frontends 1`, and with `--max_num_tokens 8192` unless `extra_args` sets it. It writes `engine.json` into the launch's hook directory and passes it with `--config`. That file sets:

- the C++ cache transceiver, with the connector's backend and `kv_transfer_timeout_ms`
- chunked prefill, so the engine serves a prompt longer than `--max_num_tokens`
- the overlap scheduler off
- iteration statistics and `return_perf_metrics` on, so the engine serves Prometheus metrics at `/prometheus/metrics`
- CUDA graphs for every batch size up to `max_sequences`
- the version 1 KV cache manager (`use_kv_cache_manager_v2` off), which the C++ transceiver requires

Every engine serves both context and generation requests, so the router holds each engine's role itself.

`trtllm-serve` takes no API key and serves every caller that reaches its port. Keep the engine port on a private network.

### Runtime check

`narwhal-engine check` runs these checks before model startup:

- `--trust-remote-code` when the checkpoint or a separate tokenizer has custom code, read in the image or on the native host
- image identity, for the container backend
- the model path and model file hash, for the native backend
- exact distribution versions
- the cache-event endpoints that the serving arguments resolve to
- on vLLM, the KV connector configuration and import, the checkpoint tokenizer, and the resolution of the serving arguments into vLLM's engine configuration
- on vLLM with an SSM model, the convolutional-state layout of the pinned image
- on SGLang, parsing of the serving arguments by SGLang's server argument parser
- on TensorRT-LLM, the `trtllm-serve` executable, the `--config` file, and block reuse as the file and any `--set` override resolve it

The check fails when the resolved cache-event endpoints differ from `launch.json`. It writes `checked.json` with these values:

| Field               | Value                                                                                                         |
| ------------------- | ------------------------------------------------------------------------------------------------------------- |
| `plan_sha256`       | SHA-256 of `launch.json`                                                                                      |
| `engine_version`    | Value of `vllm.version.__version__` on vLLM, of `sglang.__version__` on SGLang, or the installed `tensorrt_llm` version on TensorRT-LLM |
| `prefix_caching`    | `true` when the resolved serving arguments keep prefix caching on                                             |
| `kv_events`         | The resolved event and replay endpoints, or `null` when cache-event publishing is off                         |
| `ucx_version`       | vLLM only: version of the `libucp` bundled with the NIXL package, otherwise of the system `libucp`, or `null` |
| `peer_release`      | vLLM only: `false` when this engine keeps a stopped CUDA IPC peer's GPU memory mapped                         |
| `image_id`          | Local image ID, for the container backend                                                                     |
| `planned_image`     | `NARWHAL_ENGINE_IMAGE` as the plan names it, for the Kubernetes backend. The check does not observe the image the pod ran |
| `backend`           | `native` or `kubernetes`, for those backends                                                                  |
| `python_executable` | The launch plan's Python interpreter, for the native backend                                                  |
| `expected_packages` | The launch plan's pinned package versions, for the native backend                                             |
| `pod_uid`           | The engine pod's UID, for the Kubernetes backend                                                              |
| `node`              | The node that ran the engine pod, for the Kubernetes backend                                                  |
| `transfer_device`   | The HCA the RDMA device plugin allocated, for the Kubernetes backend, as [`transfer_device`](#transfer-device) describes |

### Transfer device

`transfer_device` names the HCA that the engine pod sends KV through. The pod's runtime check reads it, and the engine starts only on the same HCA. The stages that measure an engine's KV path take the device to measure from it. The check records the device and does not measure it.

| Key               | Value                                                                       |
| ----------------- | --------------------------------------------------------------------------- |
| `verbs_device`    | The verbs device under `/dev/infiniband` in the pod, such as `uverbs0`      |
| `hca`             | The HCA name that `/sys/class/infiniband_verbs/<verbs_device>/ibdev` gives  |
| `port`            | The HCA port, the plan's `kubernetes.hca_port`                              |
| `ucx_net_devices` | `<hca>:<port>`, the `UCX_NET_DEVICES` value the engine runs with            |

When `peer_release` is `false`, the check prints a warning to recover a crashed engine with a whole-wave restart.

On vLLM, the [live HTTP process check](../deploy/03-Validate-Engines.md#proving-the-live-http-process) compares the engine's `/version` response with `engine_version`. For a native engine, `narwhal-engine start-shared` and `start-native` compare the version from `/version` on vLLM and TensorRT-LLM, or from `/server_info` on SGLang, with the checked version.

### Prefix caching and cache events

To turn prefix caching off, set `runtime.prefix_caching` to `false`. On vLLM, `checked.json` records whether prefix caching is on in vLLM's final engine configuration.

With prefix caching and `kv_events` on, the engine publishes KV cache events over two ZeroMQ IPC sockets in `/tmp/narwhal-<uid>/<plan name>/`. `events.sock` carries published event batches. `replay.sock` takes replay requests. Otherwise, the engine publishes no cache events.

In the path, `<uid>` is the effective user ID of the launching user and `<plan name>` is `narwhal-engine-<n>-<12 hex>`.

Each socket directory has these properties:

| Property        | Value                                                                                    |
| --------------- | ---------------------------------------------------------------------------------------- |
| Mode            | `0700`, for the launching user                                                           |
| Created by      | Preparation, the check, and each engine start                                            |
| Container mount | Plan directory at `/narwhal-kv-events`                                                   |
| Record          | `kv_events` in `launch.json`, with the host directory and the endpoints the engine binds |

Stopping a native engine removes its plan directory. For a container engine, remove the directory after removing the container.

Preparation, the check and engine start fail when either directory belongs to another user or grants group or other access.

To keep prefix caching on and turn event publishing off, set `runtime.kv_events` to `false`.

### Resetting prefix caches

An SGLang engine empties its cache on `POST /flush_cache`. A TensorRT-LLM engine has no cache reset route.

vLLM serves `POST /reset_prefix_cache` only on an engine started with `VLLM_SERVER_DEV_MODE=1`. The route empties the engine's prefix cache. To enable it:

1. Add the variable to `runtime.environment` in the engine's launch record:

    ```json
    "environment": {"VLLM_SERVER_DEV_MODE": "1"}
    ```

2. Prepare and start the engine from the updated launch record.
3. [Profile the engine](../measure/01-Profile.md#reusing-or-creating-an-idle-fleet-latency-profile) for its new [`launch_digest`](01-Fleet-Schema.md#attestation).
4. If the fleet configures a first-token calibration artifact, [recalibrate the first-token deadline](../deploy/06-Profile-and-Preflight.md#reusing-or-repeating-the-calibration).

While the router is idle, reset the engine's prefix cache, with `<engine-url>` replaced by the engine's URL:

```bash
curl -fsS -X POST '<engine-url>/reset_prefix_cache'
```
