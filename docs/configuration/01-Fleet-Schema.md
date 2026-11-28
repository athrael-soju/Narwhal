---
description: Top-level keys, a minimal fleet definition and the engine compatibility contract for Narwhal fleet files.
---

# Fleet schema and engine contract

## Configuration model

### Top-level keys

A fleet file accepts the top-level keys `schema`, `schema_version`, `model`, `hardware`, `engines`, `engine_contract`, `slo`, `controller`, `serving`, `engine`, `recovery` and `profiles`. Keys that start with `_` are annotations at any level. Any other key is an error, at the top level and inside each section.

Use JSON-native types:

| Value               | JSON type         |
| ------------------- | ----------------- |
| Boolean             | `true` or `false` |
| Count               | Integer           |
| Duration or ratio   | Finite number     |
| Name, path, or mode | String            |

Loading reports the unknown keys and type errors of every section in one message:

```text
fleet.json: unknown controller.reactive key 'windows_s' (a typo falls back to the default silently); controller.monitor_interval_s must be a number; serving.max_connections must be an integer; engine.tokenize must be a boolean
```

Loading also rejects `NaN` and `Infinity`.

### Paths

A command that loads the fleet, such as `narwhal-serve`, resolves a relative `profiles.path` or `recovery.state_path` from its working directory.

### Environment loading

Set these variables in the process environment of the router or `make observe`. On a fleet that `narwhal deploy` runs, the router role files set them from the fleet file and its secrets file, as [Generated host-side files](04-Deployment-Inputs.md#generated-host-side-files) lists.

| Variable                            | Use                                                                                                                             | Default                          |
| ----------------------------------- | ------------------------------------------------------------------------------------------------------------------------------- | -------------------------------- |
| `NARWHAL_FLEET`                     | Fleet file for `create_app()` and CLI commands through `--fleet "$NARWHAL_FLEET"`                                               |                                  |
| `NARWHAL_ENGINE_KEY`                | Example Bearer credential variable, named in `engine.engine_api_key_env`                                                        |                                  |
| `NARWHAL_ROUTER_TOKEN`              | Router [control token](../HTTP-API.md#control-token) for `create_app()` and `narwhal-serve`, at least 32 random bytes. Both routers of a pair need the same token |                                  |
| `NARWHAL_ROUTER_URL`                | Router origin that `make observe` scrapes, or the origins of a router pair separated by a comma. On a `narwhal deploy` fleet, `spec.ssh.router.url` gives the one `http://HOST:PORT` the primary router binds, as [Router pair](04-Deployment-Inputs.md#router-pair) describes, and `narwhal deploy` runs the monitoring stack itself |                                  |
| `NARWHAL_TARGETS_URL`               | Load balancer origin that Prometheus reads the engine targets from, required for a router pair                                 | The router origin                |
| `NARWHAL_GRAFANA_BIND_ADDRESS`      | Grafana listener host, on port 3000                                                                                             | `127.0.0.1`                      |
| `NARWHAL_PROMETHEUS_LISTEN_ADDRESS` | Prometheus listener host and port                                                                                               | `127.0.0.1:9090`                 |
| `NARWHAL_CONTROL_CONSOLE_URL`       | Fleet control console address, opened by the dashboard's **Fleet control** link                                                 | `http://127.0.0.1:18020/console` |
| `NARWHAL_CONTROL_METRICS_URL`       | Fleet control service address for Prometheus to scrape. Needs `NARWHAL_CONTROL_TOKEN`. When unset, Prometheus skips the service |                                  |
| `NARWHAL_CONTROL_TOKEN`             | Fleet control bearer token                                                                                                      |                                  |
| `NARWHAL_TOOL_METRICS_URL`          | Tool metrics address for `make observe` to scrape, and the default `--metrics-url` of `narwhal-check` and `narwhal-profile`     |                                  |

An engine `url` or `attestation_url` expands from the environment when the entire JSON string is a single `${NAME}` reference:

```json
{
  "url": "${NARWHAL_NODE_1_URL}"
}
```

With `NAME` set, the field takes the value of `NAME`. With `NAME` unset or blank, loading fails with an error that names the URL field and the variable.

A partial reference, default syntax such as `${NAME:-x}`, and a resolved value that contains `${` are errors. `$NAME`, and `${...}` in any other field, stay literal text.

`FleetConfig.save()` writes the resolved URLs.

## Minimal fleet definition

A fleet needs six fields:

| Field            | Value             | Notes                                                                                       |
| ---------------- | ----------------- | ------------------------------------------------------------------------------------------- |
| `schema`         | `"narwhal.fleet"` | Identifies the fleet interface.                                                             |
| `schema_version` | `2`               | The configuration version.                                                                  |
| `model`          | string            | The exact model name the router exposes and every engine serves.                            |
| `engines`        | nonempty array    | The engine instances, generation 0 of the router's [membership](../concepts/01-Request-and-Topology.md#engine-membership). |
| `slo.ttft_s`     | positive seconds  | Time-to-first-token (TTFT) target for admission, placement, load projection, and control.   |
| `slo.tpot_s`     | positive seconds  | Time-per-output-token (TPOT) target for admission, placement, load projection, and control. |

Set both targets from measurements on the deployed engine shape.

`slo.router_overhead_s`, default `0`, is the time in seconds that the router adds to a request before its first token. Preflight's [`slo` gate](../cli/Check.md#the-slo-gate) checks that the first-token deadline, the slowest engine's prefill of the longest calibrated input and this overhead fit within `slo.ttft_s`.

Each engine entry takes these fields:

| Field             | Default    | Notes                                                                                              |
| ----------------- | ---------- | -------------------------------------------------------------------------------------------------- |
| `iid`             | required   | Scheduler identity, unique within `engines`.                                                       |
| `url`             | required   | The engine HTTP base URL.                                                                          |
| `attestation_url` | `""`       | Full attestation sidecar URL, required by `narwhal-check` when the fleet has an `engine_contract`. |
| `role`            | `"decode"` | The starting role: `"prefill"` or `"decode"`.                                                      |
| `pin`             | `false`    | When true, the engine serves only its configured role through role-controller moves and resume. Set it on an engine that must stay in one role, or on every engine for [static disaggregation](../concepts/01-Request-and-Topology.md#static-disaggregation). |
| `shared_device`   | `null`     | GPU allocation for an engine that shares one GPU with other engines.                               |

```json
{
  "iid": "n0",
  "url": "http://node0:8000",
  "attestation_url": "http://node0:8010/v1/attestation",
  "role": "prefill",
  "pin": false
}
```

### Shared-device allocation

A `shared_device` group places two to eight engines on one GPU.

| Field                                  | Requirement                                                                         |
| -------------------------------------- | ----------------------------------------------------------------------------------- |
| `shared_device.group`                  | Nonempty group name, identical for every engine on the GPU.                         |
| `shared_device.gpu_uuid`               | Nonempty GPU UUID, identical across the group.                                      |
| `shared_device.device_allowance`       | Group fraction of device memory, above 0 and at most 1, identical across the group. |
| `shared_device.gpu_memory_utilization` | This engine's fraction of device memory, above 0 and at most 1.                     |

The group's `gpu_memory_utilization` values sum to at most its `device_allowance`.

## Engine shape and compatibility contract

Every production fleet needs a complete `engine_contract`.

An `engine_contract` needs `engine_version` and `connector`. It is complete when every other [contract field](#contract-fields) that the fleet's `engine.backend` attests holds a nonempty string, a positive integer or a boolean. `image_digest` is optional. On vLLM, `enforce_handshake_compat` defaults to `true`, the only value it accepts. On SGLang, leave `connector_version`, `cross_layers_blocks`, `hybrid_kv_cache_manager`, `kv_role`, `transfer_mode` and `enforce_handshake_compat` unset. Loading fails when one of them is `true`, a nonempty string or a positive integer.

With an incomplete `engine_contract`, a lifecycle drain fails with `lifecycle drain requires a complete engine_contract`, and readmission fails with `readmission requires a complete engine_contract`.

### Hardware block

The optional `hardware` block needs all three fields when present.

| Field                              | Notes                                                                                                                           |
| ---------------------------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| `hardware.accelerator`             | Nonempty accelerator product name from [engine-host inspection](../deploy/03-Validate-Engines.md#inspecting-every-engine-host). |
| `hardware.accelerators_per_engine` | Accelerators per replica, an integer of 1 or more.                                                                              |
| `hardware.tensor_parallel`         | The TP size your launcher passes to the engine, an integer between 1 and `hardware.accelerators_per_engine`.                    |

### Contract fields

The attestation generator derives each field from the deployed engine. Fields that name only vLLM sources stay unset on SGLang. On TensorRT-LLM, `attention_backend`, `connector_version`, `cross_layers_blocks`, `hybrid_kv_cache_manager`, `kv_role`, `transfer_mode` and `enforce_handshake_compat` stay unset, and the other fields come from the sources below.

| Field                      | Default           | Requirement                                                                                                                                    |
| -------------------------- | ----------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| `engine_version`           | required          | The exact version each engine reports: `/version` on vLLM and TensorRT-LLM, `/server_info` on SGLang.                                                           |
| `image_digest`             | `""`              | The engine's local container image ID, `sha256:<64 hex>`. Empty for a native engine.                                                           |
| `transfer_version`         | `""`              | The pinned transfer package version: `nixl` or `nixl-rocm` on vLLM, the Mooncake package on SGLang, `tensorrt_llm` on TensorRT-LLM.                                            |
| `connector_version`        | `0`               | vLLM only. A positive `NIXL_CONNECTOR_VERSION`, read from the deployed connector's module.                                                     |
| `model_architecture`       | `""`              | The model implementation name: vLLM's resolved architecture, or the first `architectures` entry in the model's `config.json` on SGLang and TensorRT-LLM.        |
| `model_dtype`              | `""`              | The dtype the model runs in: the `--dtype` launch argument on vLLM, `dtype` from `/server_info` on SGLang, `dtype` in the launch's `engine.json` on TensorRT-LLM.                                     |
| `kv_heads`                 | `0`               | Positive KV head count for the whole model: `ModelConfig.get_total_num_kv_heads()` on vLLM, `num_key_value_heads` in `config.json` on SGLang and TensorRT-LLM.  |
| `head_size`                | `0`               | Positive head size: `ModelConfig.get_head_size()` on vLLM, `head_dim` in `config.json` on SGLang and TensorRT-LLM.                                              |
| `hidden_layers`            | `0`               | Positive layer count for the whole model: `ModelConfig.get_total_num_hidden_layers()` on vLLM, `num_hidden_layers` in `config.json` on SGLang and TensorRT-LLM. |
| `attention_backend`        | `""`              | The attention backend: from the startup log on vLLM, from `/server_info` on SGLang.                                                            |
| `kv_cache_dtype`           | `""`              | The KV-cache dtype: the `--kv-cache-dtype` launch argument on vLLM, from `/server_info` on SGLang, the `--kv_cache_dtype` launch argument on TensorRT-LLM.                                             |
| `cross_layers_blocks`      | `null`            | vLLM only. Cache-block grouping, the `KVCacheLayout.is_block_outermost` value from the pinned layout API.                                      |
| `hybrid_kv_cache_manager`  | `null`            | vLLM only. Whether vLLM's hybrid KV-cache manager is part of the layout.                                                                       |
| `connector`                | `"NixlConnector"` | Nonempty engine-side connector name. On SGLang, the default and the attested value are `engine.connector`. On TensorRT-LLM, they are the transceiver backend, `UCX` or `NIXL`.                                     |
| `kv_role`                  | `""`              | vLLM only. The engine-side KV role, such as `kv_both`.                                                                                         |
| `transfer_mode`            | `""`              | vLLM only. `pull` for `NixlConnector` and `NixlPullConnector`, `push` for `NixlPushConnector`.                                                 |
| `speculative_config`       | `""`              | The `--speculative-config` launch value on vLLM, or SGLang's `speculative_algorithm`, or `speculative_config` in TensorRT-LLM's `engine.json`, or `disabled`.                                           |
| `enforce_handshake_compat` | `true`            | vLLM only. `true`, as the effective value from the pinned NIXL worker extra-config lookup. `null` on SGLang.                                   |

On SGLang and TensorRT-LLM, `head_size` falls back to `hidden_size` divided by `num_attention_heads`, and `kv_heads` falls back to `num_attention_heads`. Both read the model's `text_config` when it has one.

[Capturing the attestation](../deploy/05-Attest.md#capturing-the-attestation) reads every contract value from the deployed engine. On vLLM, the model dimensions come from the live engine, `connector_version` and the `enforce_handshake_compat` default from the installed connector, `cross_layers_blocks` from the live cache layout, and `transfer_mode` from the connector class the factory resolved and the startup log confirms.

### Attestation

The [attestation capture](../deploy/05-Attest.md) writes `engine-attestation.json` into an attempt directory under the engine's launch directory, and `published-attestation.json` names the attempt the sidecar serves.

To fill in the fleet contract, start the sidecars and run [`finalize-fleet`](../deploy/05-Attest.md#finalizing-the-fleet-contract) in the router shell.

Each [attestation document](https://github.com/athrael-soju/Narwhal/blob/main/config/engine-attestation.example.json) declares this identity:

```json
{
  "schema": "narwhal.attestation",
  "schema_version": 1
}
```

`narwhal-attest` needs at least one nonempty source entry for every populated contract field.

For each contracted engine:

1. Run one sidecar beside the engine.
2. Set the engine's `attestation_url` to the sidecar's address.

At startup, the sidecar reads two identity values:

- the engine version, from `/version` on vLLM and TensorRT-LLM or `/server_info` on SGLang
- the engine process start time, from the `process_start_time_seconds` metric on vLLM, or on SGLang and TensorRT-LLM from the host start time of the process that `--engine-container` or `--engine-pid` names

An SGLang or TensorRT-LLM sidecar also serves the process start time at `/v1/process`.

When the engine version at startup differs from `engine_version` in the attestation document, the sidecar exits with an error. When either identity value is unreadable or differs from its startup value, every sidecar route except `/v1/process` returns HTTP 503.

Each sidecar response carries:

- the contract
- its sources
An attestation document with launch evidence adds two fields to each sidecar response:

- `launch`, the launch evidence
- `launch_digest`, a digest over the contract and the launch evidence

An engine restarted from an identical launch keeps its `launch_digest`. Each change to the engine's launch record, including `runtime.environment`, gives the engine a new `launch_digest`. Changing the code of Narwhal's engine launcher also gives a new `launch_digest`, and so does changing Narwhal's cache capture hook on vLLM and TensorRT-LLM. Edits to their comments, docstrings or formatting keep the `launch_digest`. Preparing a launch from changed model files gives it a new `model_tree_sha256` and `launch_digest`.

The process generation is the identity that saved profiles and first-token calibrations bind to:

| Fleet and sidecar | Process generation |
| --- | --- |
| `engine_contract` set, sidecar reports launch evidence | `launch_digest` |
| `engine_contract` set, sidecar reports an attestation digest only | `attestation_digest` |
| `engine_contract` unset | Engine version and process start time |

A restarted engine keeps its first-token calibration only when its sidecar reports launch evidence and its launch is unchanged.

Treat an HTTP 503 as a changed engine process:

1. Check the engine's HTTP endpoints.
2. Restart the sidecar through its process manager.

An attested-field or process-start-time mismatch fails `narwhal-check` and skips its produce and consume KV-transfer probes.
