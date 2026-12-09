---
description: Fields of the engine attestation document, the directed KV evidence, cache-groups.json, the fabric budget and edge records and the KV transfer measurement.
type: reference
---

# Attestation and fabric evidence

The deployment stages record engine and network measurements in JSON evidence files. Pick the file by the question you have:

| Question | File | Section |
| --- | --- | --- |
| Which engine ran: its version, image, model and launch settings? | `engine-attestation.json` | [Attestation document](#attestation-document) |
| Which KV transfers succeeded, between which engines? | `preflight-evidence.json` | [Directed KV evidence](#directed-kv-evidence) |
| How large is one KV handoff of an engine? | `cache-layout.json`, or `transfer/transfer.json` for a backend whose handoffs are measured | [Cache layout](#cache-layout), [KV transfer measurement](#kv-transfer-measurement) |
| Which engines share a cache layout and one fabric budget? | `cache-groups.json` | [`cache-groups.json`](#cache-groupsjson) |
| What bitrate does a cache group need, and did each link reach it? | `budget/budget.json`, `edge-results.json` | [Fabric budget](#fabric-budget), [Fabric edge records](#fabric-edge-records) |

For where each file is in a run, see [Run directory](run-directory.md). For the mechanisms, see [Engine attestation](../../concepts/attestation.md) and [Fabric qualification](../../concepts/fabric-qualification.md).

Only the attestation document has a registered contract. The other files carry their own `schema` and `schema_version`, which their readers validate.

## Attestation document

| | |
| --- | --- |
| Schema | `narwhal.attestation`, version 2. The sidecar also loads version 1. |
| File | `engine-attestation.json` |
| Written by | The `attest-capture` stage, through `python -m narwhal.deployment.attestation_contract.cli capture` on the engine host |
| Read by | The attestation sidecar, which serves it. See [Attestation sidecar routes](../http-api/sidecar.md). |

The capture command generates the document from the launch plan `launch.json`, the runtime check `checked.json` and the files it captures from the running engine. It writes the document into a new attempt directory under the launch directory of the engine and validates it before it publishes the attempt.

| Field | Type | Meaning |
| --- | --- | --- |
| `schema`, `schema_version` | string, integer | Contract of the file. |
| `contract` | object | Engine contract: the values that every engine of a fleet must share. |
| `sources` | object | For each populated contract field, the absolute path of the file that the value came from, a space and the `sha256:` digest of that file. |
| `launch` | object | Launch record of the engine. Optional. |

A reader rejects any other top-level field, an unknown contract field, a `sources` key without a corresponding contract field and a populated contract field without a source.

The file and the sidecar's response share the schema. The response adds the running engine's identity, the digests and the `signature` that a router requires. See [Signed attestations](../../concepts/attestation.md#signed-attestations).

### Engine contract

The same fields form `engine_contract` in the [router fleet file](../configuration/router-fleet-file.md). The router compares the contract that each sidecar serves with the one in its fleet file.

| Field | Type | Meaning |
| --- | --- | --- |
| `engine_version` | string | Version that the engine reports over HTTP. Required. |
| `image_digest` | string | `sha256:` digest of the engine image. Empty for a native engine. |
| `transfer_version` | string | Pinned version of the KV transfer package in the image. |
| `connector_version` | integer | Version of the KV connector. |
| `model_architecture` | string | Model architecture. |
| `model_dtype` | string | Data type of the model weights. |
| `kv_heads` | integer | Number of KV heads. |
| `head_size` | integer | Size of one head. |
| `hidden_layers` | integer | Number of hidden layers. |
| `attention_backend` | string | Attention backend of the engine. |
| `kv_cache_dtype` | string | Data type of the KV cache. |
| `cross_layers_blocks` | boolean or null | Cache layout flag: whether blocks span layers. |
| `hybrid_kv_cache_manager` | boolean or null | Cache layout flag: whether the engine uses the hybrid KV cache manager. |
| `connector` | string | KV connector name. Required. |
| `kv_role` | string | KV role that the engine was launched with. |
| `transfer_mode` | string | Transfer mode that the connector resolved. |
| `speculative_config` | string | Speculative decoding setting. |
| `enforce_handshake_compat` | boolean or null | Whether the engine enforces the handshake compatibility hash. `false` is rejected. |

Integer fields are zero or greater, and `0`, an empty string and `null` mean unset. Each backend attests a subset of the fields. See [Engine backends](../backends.md).

The contract fingerprint that other files record is the first 16 hexadecimal digits of the SHA-256 of the contract in canonical JSON.

### Launch record

| Field | Type | Meaning |
| --- | --- | --- |
| `args` | list of strings | Launch arguments, without the values of the flags that differ between launches. |
| `image_id` | string | ID of the engine image. |
| `expected_packages` | object | Pinned package versions of the plan. |
| `model_config_sha256` | string | SHA-256 of the model configuration file. |
| `model_sha256` | string | SHA-256 of the model file, when the plan has one. |
| `model_tree_sha256` | string | SHA-256 of the checkpoint tree. |
| `model_revision` | string | Checkpoint revision. |
| `launch_sha256` | string | SHA-256 of the launch settings of the engine. |
| `launcher_code_sha256` | string | SHA-256 of the launcher code. |
| `config_files` | object | Configuration files of the plan, when it has any. |
| `cache_capture_code_sha256` | string | SHA-256 of the cache capture code, for a backend that captures the cache layout. |

A backend can add fields of its own to the record.

## Directed KV evidence

| | |
| --- | --- |
| Schema | `narwhal.directed-kv-evidence`, version 1 |
| Written by | `narwhal-check --evidence-out PATH` after a full-mesh preflight. The `preflight` stage writes `preflight-evidence.json`. |
| Read by | `narwhal-check --verify-evidence PATH` |

See [Running preflight and calibration](../../measure/preflight.md).

| Field | Type | Meaning |
| --- | --- | --- |
| `captured_at_unix` | float | Time of the write. |
| `fleet_sha256` | string | SHA-256 of the fleet file. |
| `profile_sha256` | string | SHA-256 of the profile store. |
| `model` | string | Served model name. |
| `contract_fingerprint` | string | Fingerprint of the engine contract. |
| `expected_pairs` | list | Every eligible directed pair, each a list of producer and consumer. |
| `repeats` | integer | Transfers of each pair, at least 1. |
| `pairs` | list | One record for each transfer. |
| `failed`, `skipped` | list of strings | Failed and skipped gates of the preflight. |
| `hca_unchecked` | list of strings | Engines with a same-host peer whose host channel adapter (HCA) does not expose counter files. Their same-host KV traffic was not checked. |
| `status` | string | `passed` when `failed` and `skipped` are empty, `failed` otherwise. |

Each record of `pairs` has these fields:

| Field | Type | Meaning |
| --- | --- | --- |
| `producer`, `consumer` | string | Engine IDs of the pair. |
| `producer_before`, `consumer_before`, `producer_after`, `consumer_after` | object | Process snapshot of each engine before and after the transfer. |
| `status` | string | `passed` or `failed`. |
| `connector` | string | KV connector of the handoff. |
| `transfer_metric` | string | Engine metric series that counted the transfer. |
| `descriptor_sha256` | string | SHA-256 of the handoff descriptor. |
| `prefill_seconds`, `decode_seconds`, `first_token_seconds` | float | Durations of the prefill leg, the decode leg and the wait for the first token. |
| `transfer_count_delta` | float | Increase of the consumer's transfer count, at least 1. |
| `transfer_seconds` | float | Increase of the consumer's transfer time, above zero. |
| `output_tokens` | integer | Tokens that the consumer produced. |
| `hca_transmitted_bytes` | integer | Bytes that left the producer's HCA port during a same-host transfer. |
| `failure_kind`, `error` | string | Kind and text of a failure: `deadline_exceeded`, `request_deadline_exceeded` or `transfer_failed`. A failure outside the transfer has only `error`. |

A passed record also has the handoff parameters the connector reports for diagnostics.

Each process snapshot has `iid`, `engine_version`, `process_start_time_seconds`, `attestation_digest`, `launch_digest` when the sidecar serves one, `contract_fingerprint`, `cache_layout_sources`, `connector_source`, `transfer_mode_source`, `transfer_count` and `transfer_seconds_sum`. Two snapshots describe the same process generation when `engine_version`, `process_start_time_seconds` and `attestation_digest` are equal.

`--verify-evidence` reports a problem when the fleet file, the profile store, the contract fingerprint or the eligible pairs changed, when a pair lacks `repeats` passing records, or when an engine's current snapshot is another generation than the saved one.

## Cache layout

`cache-layout.json` is the cache geometry that `narwhal-engine capture-cache` reads from a live engine, for a backend that captures the cache layout. The `cache-capture` stage copies it to the run directory.

| Field | Type | Meaning |
| --- | --- | --- |
| `schema_version` | integer | `1`. |
| `sizing` | string | `runtime_padded_page_upper_bound`. |
| `image` | string | Engine image of the launch plan. |
| `expected_packages` | object | Pinned package versions of the launch plan. |
| `revision` | string | Deployment revision of the launch plan. |
| `model_config_sha256` | string | SHA-256 of the model configuration. |
| `launch_config_sha256` | string | SHA-256 of the launch settings of the engine. |
| `plan_sha256` | string | SHA-256 of the launch plan. |
| `launcher_sha256` | string | SHA-256 of the launcher of the plan. |
| `cache_capture_sha256` | string | SHA-256 of the cache capture hook. Written by a capture from a serving engine. |
| `ranks` | list | One entry for each tensor-parallel rank: `rank`, `layers` and, when the engine reports one, `kv_cache_layout`. |
| `ranks[].layers` | list | One entry for each cache layer: `layer`, `block_tokens`, `page_bytes` and `extra_blocks`. |

## `cache-groups.json`

| | |
| --- | --- |
| Schema | `narwhal.cache-groups`, version 1 |
| Written by | The `cache-groups` stage and `narwhal deploy cache-groups` |
| Read by | The `fabric-budget`, `fabric-edge` and `attest-capture` stages |

Engines with equal static inputs and equal cache geometry form one cache group and share one fabric budget.

| Field | Type | Meaning |
| --- | --- | --- |
| `launch_config` | string | Path of the engine launch file that was read. |
| `launch_config_sha256` | string | SHA-256 of that file. |
| `package` | string | Directory of the role files. |
| `groups` | list | One entry for each group. |
| `engines` | object | One entry for each engine role. |

| Field of `groups[]` | Type | Meaning |
| --- | --- | --- |
| `id` | string | First 16 hexadecimal digits of the SHA-256 of the inputs and geometry. |
| `signature` | string | Signature of the static inputs. |
| `representative` | string | First role of the group. Stages with the cache group scope use it as the instance name. |
| `roles` | list of strings | Engine roles of the group. |
| `geometry` | object or null | Geometry that the roles share. |

| Field of `engines.<role>` | Type | Meaning |
| --- | --- | --- |
| `signature` | string | First 16 hexadecimal digits of the SHA-256 of `inputs`. |
| `inputs` | object | Static inputs: `image_id`, `model_config_sha256`, `accelerator`, `tensor_parallel_size`, `gpu_visibility_env`, `runtime` and `transport`. |
| `runtime_source`, `runtime_source_sha256` | string | Path and SHA-256 of the runtime observation of the engine. |
| `launch`, `launch_sha256` | string | Path and SHA-256 of the role's launch file. |
| `geometry_source`, `geometry_source_sha256` | string | Path and SHA-256 of the cache layout or the transfer record. Written when the engine has a geometry. |
| `geometry` | object or null | `kind` is `cache_layout` with the `ranks` of the layout, or `transfer_record` with `series`, `prompt_tokens` and `payload_bytes_per_handoff`. |
| `group` | string | ID of the engine's group. |

## KV transfer measurement

For a backend whose KV handoffs are measured, the `transfer-measure` stage runs the backend's measurement tool on the engine host and keeps three files in `transfer/`:

| File | Content |
| --- | --- |
| `before.prom`, `after.prom` | Engine metrics before and after the handoffs. |
| `transfer.json` | The `narwhal.kv-transfer-measurement` record, version 1. |

| Field of `transfer.json` | Type | Meaning |
| --- | --- | --- |
| `series` | string | Metric series that was measured. |
| `launch_config_sha256` | string | SHA-256 of the launch settings of the engine. |
| `prompt_tokens` | integer | Prompt length of the handoffs. |
| `payload_bytes_per_handoff` | integer | Measured payload of one handoff in bytes. |
| `handoffs` | integer | Handoffs measured. |
| `metrics_sha256` | object | SHA-256 of `before.prom` and of `after.prom`. |

`narwhal deploy transfer-measure` writes the same three files for each engine role and a summary, `transfer-measure.json`, with schema `narwhal.transfer-measurements`, version 1: `prompt_tokens` and, for each role under `engines`, `peer`, `transfer_sha256` and `payload_bytes_per_handoff`.

## Fabric budget

The `fabric-budget` stage writes `budget/budget.json` for each cache group, with copies of its inputs beside it: `model-config.json`, `engine-launch.json`, and `cache-layout.json` or the three transfer files.

| Field | Type | Meaning |
| --- | --- | --- |
| `payload_bytes_per_handoff` | integer | Payload of one handoff in bytes. |
| `peak_handoffs_per_s` | float | Declared handoff rate. |
| `burst_handoffs` | integer | Declared burst. |
| `transfer_budget_s` | float | Time allowed for a burst. |
| `headroom` | float | Headroom factor, at least 1. |
| `required_gbps` | float | Bitrate that one directed host edge needs. |
| `scope` | string | `one directed host edge; all TP ranks; declared workload`. |
| `prompt_tokens` | integer | Prompt length of the declared workload. |
| `layout` | string | `runtime_padded_page_upper_bound` for a budget from a cache layout, `measured_transfer` for one from a transfer record. |
| `tensor_parallel_size` | integer | Tensor-parallel size of the engine. |
| `model_config_sha256`, `launch_config_sha256` | string | SHA-256 of the two input files. |
| `cache_group` | list of strings | Roles of the group. |

A budget from a cache layout also has `runtime_layout_sha256`, `image`, `plan_sha256` and, when the layout has one, `kv_cache_layout`. A budget from a transfer record also has `measured_series`, `measured_handoffs`, `transfer_record_sha256` and `transfer_metrics_sha256`.

The declared workload comes from `spec.fabric`. See [Profiling, calibration and fabric](../configuration/measurement.md). The budget is:

```text
rate          = max(handoffs_per_s, burst / transfer_budget_s)
required_gbps = 8 * payload_bytes_per_handoff * rate * headroom / 1e9
```

With a cache layout, the payload is the sum over every rank and layer of:

```text
(ceil(prompt_tokens / block_tokens) + extra_blocks) * page_bytes
```

## Fabric edge records

The `fabric-edge` stage runs once for each directed pair of engine hosts, named `<source host>-to-<destination host>`. It writes `edge-results.json` and one directory `edge/<sample>/` for each sample, named `<source role>-to-<destination role>`.

| File in `edge/<sample>/` | Content |
| --- | --- |
| `source.json`, `destination.json` | Probe of each host: `host`, `tool_version`, `route` and, over remote direct memory access (RDMA), `gid`. |
| `link.json` | Link record. |
| `sample.json` | iperf3 report of a `ucx_tcp` sample. |
| `sample.txt` | perftest report of a `ucx_rdma` sample. |
| `<role>.evidence.json` | Verdict of a new sample against the budget of one source role. |
| `retained/` | Sample and evidence that an earlier attempt measured on the same link. |
| `<role>.comparison.json` | Verdict of a retained sample against the current budget of one source role. |

The stage reuses a retained sample when the link record is unchanged and every verdict on it passed. Otherwise it measures a new one.

`link.json` has exactly these fields:

| Field | Type | Meaning |
| --- | --- | --- |
| `source_host`, `destination_host` | string | Host IDs. They differ. |
| `source_address`, `destination_address` | string | Fabric addresses. |
| `source_interface`, `destination_interface` | string | Network interfaces. |
| `source_route`, `destination_route` | string | Route of each host to the other, as JSON text. |
| `transport` | string | `ucx_tcp` or `ucx_rdma`. |
| `tool_version` | string | Versions of the test tool on the two hosts, joined by ` / `. |
| `test_parameters` | object | Over TCP: `port`, `parallel`, `omit_s` and `duration_s`. Over RDMA: `port`, `source_device`, `source_port`, `source_gid_index`, `source_gid`, the same four `destination_` fields, `roce_mode`, `message_bytes` and `duration_s`. |

The link fingerprint is the SHA-256 of the link record in canonical JSON.

`<role>.evidence.json` has schema `narwhal.fabric-edge-evidence`, version 2. `<role>.comparison.json` has schema `narwhal.fabric-edge-comparison`, version 2.

| Field | Type | Meaning |
| --- | --- | --- |
| `source_role` | string | Engine role whose budget the verdict uses. |
| `link_sha256` | string | Link fingerprint. |
| `sample_sha256` | string | SHA-256 of the sample file. |
| `source_evidence_sha256` | string | Comparison only: SHA-256 of the retained evidence file. |
| `budget_sha256` | string | SHA-256 of `budget.json`. |
| `measured_gbps` | float | Measured bitrate. |
| `required_gbps` | float | Budget of the role. |
| `passed` | boolean | Whether `measured_gbps` is at least `required_gbps`. |

`edge-results.json` is a list with one entry for each sample:

| Field | Type | Meaning |
| --- | --- | --- |
| `edge`, `sample` | string | Names of the edge and the sample. |
| `source_roles`, `destination_roles` | list of strings | Engine roles behind each endpoint. |
| `transport` | string | Transport of the sample. |
| `reused` | boolean | Whether the verdict uses a retained sample. |
| `link_sha256` | string | Link fingerprint. |
| `measured_gbps` | float | Measured bitrate. |
| `roles` | object | `required_gbps` and `passed` for each source role. |

The [deployment status](run-record.md#deployment-status) reads its `fabric` rows from this file.

`narwhal deploy fabric` writes the same budget and edge files under `fabric-budget/<representative>/`, named after the representative role of each cache group, and `fabric-edge/<edge>/` of its output directory, and a summary `fabric.json` with schema `narwhal.fabric-qualification`, version 1: the digests of the workload and test inputs in `inputs`, the `roles` and `required_gbps` of each group in `budgets`, and the sample entries in `edges`. See [Qualifying the transfer fabric](../../deploy/fabric.md).
