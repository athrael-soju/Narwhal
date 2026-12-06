---
description: Engine latency models, profile validation, first-token calibration, the first-token budget estimate and derived SLO targets.
type: concept
---

# Profiles and cost models

An engine profile is a latency model fitted to measurements of a running engine. The router uses profiles to estimate TTFT and TPOT for [placement](placement.md), [admission control](admission.md) and [role control](role-control.md).

`narwhal deploy` profiles every engine in the `profile` stage and measures KV handoff latency in the `calibrate` stage. If no SLO targets are set, it derives them from these measurements.

To run the measurements, see [Profiling engines](../measure/profiling.md) and [Running preflight and calibration](../measure/preflight.md).

## Configure profiling and calibration

Set these fields under `spec` in the fleet file:

| Field | Default | Description |
| --- | --- | --- |
| `profiling.prefillLens` | 8 lengths from 1024 to 12300 | Prompt lengths for the prefill sweep. |
| `profiling.decodeInputLens` | `[512, 4096, 8192]` | Input lengths for the decode sweep. |
| `profiling.decodeConcurrency` | Set by `narwhal-profile` | Concurrency levels for the decode sweep. |
| `profiling.decodeRepeats` | `1` on SGLang, `3` on other backends | Number of measurements for each decode point. |
| `profiles.maxDecodeFitMape` | `0.05` | Maximum error of the decode fit. |
| `profiles.maxDecodeCvMape` | `0.13` | Maximum cross-validation error of the decode fit. |
| `calibration.inputTokens` | `[256, 1024, 4096]` | Input lengths for first-token calibration. |
| `calibration.samples` | `10` | Samples for each engine pair and input length. Minimum `10`. |
| `firstTokenMarginS` | `"0.1"` | Seconds added to the calibrated first-token deadline. |

The sweep must cover the traffic you plan to serve. The router treats a decode batch outside the measured range as over capacity. For example, if `decode_max_requests` is 8, an engine has no capacity for a ninth concurrent request. To raise the limit, profile the engines again with a larger sweep.

For all fields, see [Profiling, calibration and fabric](../reference/configuration/measurement.md).

## Prefill curve

The prefill curve estimates prefill time from the prompt length. `narwhal-profile` fits it to the median cold prefill time at each length:

```text
prefill_time = ttft_a * tokens^2 + ttft_b * tokens + ttft_c
```

All coefficients are zero or greater. The fit fails if its mean error exceeds 20% or the error at any length exceeds 50%.

Some engines need extra time for prompts that end in a partial block. If the sweep detects this, the profile adds `ttft_split` seconds for prompts longer than one block that do not end on a `ttft_block_tokens` boundary. Detection requires at least six lengths, with at least two that end on a block boundary and two that do not. The term is kept only if it reduces the mean error by more than half.

### Warm prefill

A warm prefill reuses a cached prefix and computes only the remaining suffix:

```text
cached_prefill_time = cached_ttft_a * (2 * prefix * suffix + suffix^2)
                    + cached_ttft_b * suffix
                    + cached_ttft_d * prefix
                    + cached_ttft_c
```

`ttft_split` also applies when the suffix ends in a partial block. The profile includes this model when:

- The engine exports a prefix cache hit counter.
- The sweep has at least two prefix lengths, two suffix lengths and five cases that fit the engine context.
- The cross-validation error is at most 20%.

Without a warm prefill model, or outside its measured range, the router uses the cold prefill curve. See [Prefix residency](prefix-residency.md).

## Decode plane

The decode plane estimates the time between output tokens from the batch size:

```text
token_interval = tpot_slope * kv_tokens + tpot_request_slope * requests + tpot_intercept
```

The scheduler uses it to compute how many KV tokens an engine can decode within `slo.tpot_s`. See [Decode price](placement.md#decode-price).

With `serving.prefill_on_decode` enabled, the sweep also measures decode during concurrent prefill. `decode_prefill_slowdown` is the decode time added by each second of prefill, and `decode_prefill_max_share` is the largest share of prefill time measured.

Engines that share a GPU have a separate profile for each combination of roles in the group. The router selects the profile that matches the current roles.

## Validation

`narwhal-profile` and `narwhal-check` reject a profile if:

- `decode_fit_mape`, the mean absolute percentage error of the fit, exceeds `profiles.max_decode_fit_mape`.
- `decode_cv_mape`, the cross-validation error, exceeds `profiles.max_decode_cv_mape`.
- The decode sweep covers only one request count or one KV token count.

Errors are fractions, so `0.05` is 5%. `narwhal-profile` repeats the decode measurement up to twice if both errors are within twice their limits. See [Profile every engine](../measure/profiling.md#profile-every-engine).

## Generation

A profile is valid for one launch of an engine, identified by `generation_digest`:

| Fleet | Digest | After an engine restart |
| --- | --- | --- |
| With `engine_contract` | Launch digest from the engine's [attestation](attestation.md), or the attestation digest if there is no launch record | The profile stays valid if the launch digest is unchanged. |
| Without `engine_contract` | Engine version and process start time | The engine must be profiled again. |

The router checks the digest at startup and before it readmits an engine. If the profile is missing or belongs to another launch, the router does not start or does not readmit the engine. With `engine_contract`, the router also checks engines in service and ejects an engine that does not match. See [Engine lifecycle and membership](engine-lifecycle.md).

Local fleets whose engines start directly use nominal profiles, which are built from a few short requests and have no sweep or generation. Fleets with `engine_contract` reject nominal profiles.

## First-token calibration

After a KV handoff, the router waits up to `engine.first_token_timeout_s` for the first token from the decode engine. Calibration sets this deadline from measured handoffs. It sends requests between every directed pair of engines at each input length and computes a candidate deadline for each group:

```text
candidate_deadline_s = max(slowest_sample, 1.2 * p99) + 0.5
```

The `fleet-limits` stage takes the largest candidate, adds `spec.firstTokenMarginS` and writes the result to `engine.first_token_timeout_s`.

If `engine.first_token_calibration_path` is set, the router validates the calibration file at startup. It does not start if:

- The file does not cover every engine pair and input length.
- The model, engine contract or an engine address has changed.
- An engine has a different generation.
- `engine.first_token_timeout_s` is not greater than the candidate deadline.

Without a calibration file, the router starts and logs a warning.

The router reports an engine as `measured` if the calibrated process is still running, and as `reused` if the engine has restarted with the same launch settings. Reuse after a restart requires `engine_contract`.

## First-token budget estimate

Before it runs any stage, `narwhal deploy` estimates whether the model can meet the TTFT target. On SSH hosts, `narwhal deploy plan` and `narwhal deploy run` make the estimate. For Kubernetes, use `narwhal deploy plan --model`.

The command compares the estimate for the longest length in `spec.calibration.inputTokens` with `spec.slo.ttftS`:

| Verdict | Condition | Result |
| --- | --- | --- |
| `fits` | The estimate is within the target. | The command continues. |
| `close` | The estimate is up to 25% over the target. | The command prints a warning and continues. |
| `exceeds` | The estimate is more than 25% over the target. | The command fails and reports the longest input length that fits. |
| `derived` | `spec.slo.ttftS` is not set. | The command reports the expected target, about 1.25 times the estimate. |

If `config.json` is missing or incomplete, the command prints a note and skips the estimate.

In live deployments, the measured budget was up to 20% below the estimate. For a large model with a long prefill time, the estimate was more than 25% above the measured budget.

### Calculation

```text
first_token = fixed_delay + kv_bytes / transfer_rate
deadline    = 1.2 * first_token + 0.5 + spec.firstTokenMarginS
budget      = deadline + prefill_time + router_overhead
```

`prefill_time` assumes 100 TFLOPS per GPU on the engine with the fewest GPUs. The transfer rate depends on the transport:

| Transport | Fixed delay | Transfer rate |
| --- | :---: | --- |
| `ucx_rdma` | 0.05 s | 10 GB/s |
| `ucx_tcp` | 0.3 s | 1.6 GB/s |
| `ucx_tcp`, all engines on one SSH host | 0.05 s | 3 GB/s |

### Supported layer layouts

`kv_bytes` depends on the attention type of each layer:

| Layer type | KV size | Tokens attended during prefill |
| --- | --- | --- |
| Full attention | Grows with every token | All |
| Sliding window | Up to `sliding_window` tokens | Up to the window |
| Chunked attention | Up to `attention_chunk_size` tokens | Up to the chunk size |
| Compressed attention | One entry per compression ratio, plus up to `sliding_window` tokens | The window and the compressed entries |
| Linear attention and Mamba | Fixed state | None |

The estimate reads the layout from these `config.json` fields:

| Layout | Fields |
| --- | --- |
| Per-layer list | `layer_types`, `layers_block_type` or `hybrid_override_pattern` |
| Linear attention hybrid | `full_attention_interval` or `linear_attn_config` |
| Sliding window hybrid | `sliding_window` and `sliding_window_pattern` |
| Compressed attention | `compress_ratios` and `sliding_window` |

It also accounts for the following fields and models:

- `swa_num_key_value_heads` and `swa_head_dim` set the KV size of sliding-window layers.
- `index_head_dim` adds sparse attention index keys.
- The last `num_kv_shared_layers` layers store no KV.
- LongCat models have two attention blocks in each decoder layer.

A model without any of the layout fields is treated as full attention, unless other fields indicate windowed, chunked or recurrent layers.

### Unsupported layer layouts

A layout is unsupported if its fields are incomplete, do not match the number of layers or name an unknown layer type. The estimate then treats every layer as full attention, with the larger of the regular and sliding-window KV dimensions, and prints one of these notes:

- The estimate is an upper bound.
- The estimate can be too low, because the model might have recurrent layers whose state is not included.

## Derived SLO targets

Set both `spec.slo.ttftS` and `spec.slo.tpotS`, or neither. If neither is set, the `fleet-limits` stage derives them from the slowest engines:

```text
slo.ttft_s = 1.25 * (engine.first_token_timeout_s + prefill_time + slo.router_overhead_s)
slo.tpot_s = 1.25 * token_interval
```

- `prefill_time`: Longest estimated prefill time of any engine at the longest calibration length.
- `token_interval`: Longest estimated token interval of any engine at its smallest or largest measured decode batch.

The factor of 1.25 allows for the 20% error permitted in the prefill fit. `slo-targets.json` records the derived targets and the values used.

## Related documentation

- [Profile and calibration files](../reference/files/profiles.md): All profile and calibration fields.
- [SLO and role control](../reference/configuration/role-control.md): SLO configuration.
- [Router fleet file](../reference/configuration/router-fleet-file.md): Router configuration keys.
