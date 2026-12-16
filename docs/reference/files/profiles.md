---
description: Fields of profiles.json, its .samples.json sidecar, first-token-calibration.json and profiling-limits.json.
type: reference
---

# Profile and calibration files

Four files store the measurements of a fleet: the fitted profiles that the router loads, the raw samples kept for refitting, the first-token calibration and the profiling limits.

| File | Contents | Written by | Read by |
| --- | --- | --- | --- |
| [`profiles.json`](#profilesjson) | Fitted cost model of each engine | `narwhal-profile` | The router, `narwhal-check`, `narwhal-profile` |
| [`profiles.samples.json`](#profilessamplesjson) | Raw samples used to fit each row | `narwhal-profile` | `narwhal-profile --refit-samples`, `--merge` and `--copy-from`, and `narwhal-check` |
| [`first-token-calibration.json`](#first-token-calibrationjson) | First-token times of every directed engine pair | `narwhal-check --calibrate-first-token`, the `calibrate` stage | The router, `narwhal-check` |
| [`profiling-limits.json`](#profiling-limitsjson) | Sequence limit of each engine | The `roles` stage on SSH hosts, the `discover` stage on Kubernetes | `narwhal-profile --limits` |

The router never reads `profiles.samples.json`. Keep it with `profiles.json`: `--refit-samples` fits new prefill coefficients from its samples without a new sweep, and `--merge` and `--copy-from` refuse a store row that has no matching `profile` in it.

For how the router uses them, see [Profiles and cost models](../../concepts/profiles.md).

## `profiles.json`

| | |
| --- | --- |
| Schema | `narwhal.profiles`, version 1 |
| Path | `profiles.path` of the [router fleet file](../configuration/router-fleet-file.md), or `narwhal-profile --out` |
| Written by | `narwhal-profile`, once for each profile that it adds. See [Profiling engines](../../measure/profiling.md). The `profile` stage of a local fleet whose engines start directly writes nominal rows. |
| Read by | The router, `narwhal-check` and `narwhal-profile` |

| Field | Type | Meaning |
| --- | --- | --- |
| `schema`, `schema_version` | string, integer | Contract of the file. |
| `meta` | object | Build that wrote the file: `package`, `version`, `git` and `source`, as in the metadata row of the [request journal](journal.md). |
| `profiles` | list | One row for each engine. An engine that shares a device has one row for each role mix and target role. |

A reader rejects any other top-level field, a non-finite number, an unknown row field and two rows with the same identity.

### Profile row

`iid`, `ttft_a`, `ttft_b`, `ttft_c`, `tpot_slope` and `tpot_intercept` are required. Every other field is optional and is `null` when unset, unless the table says otherwise. Integer fields are at least 1, and every other number is zero or greater. Each `min` field is at most its `max` field.

| Field | Type | Meaning |
| --- | --- | --- |
| `iid` | string | Engine ID. |
| `generation_digest` | string or null | `sha256:` digest that binds the profile to the engine process generation that was measured. |
| `nominal` | boolean | Written only when `true`: the row contains predefined values, not measured ones. A nominal row has no `generation_digest`. |
| `ttft_a`, `ttft_b`, `ttft_c` | float | Coefficients of the cold prefill time, each zero or greater. |
| `ttft_block_tokens` | integer | Block size in tokens of the split step. Set together with `ttft_split`. |
| `ttft_split` | float | Seconds added to the prefill time of a prompt that ends inside a block. |
| `ttft_queue_b`, `ttft_queue_c` | float | Per-token (`ttft_queue_b`) and per-prompt (`ttft_queue_c`) queue overhead added by each prompt after the first, beyond its non-constant prefill time. Non-negative, set together, and written only when measured. |
| `prefill_min_tokens`, `prefill_max_tokens` | integer | Shortest and longest prompt measured. |
| `tpot_slope` | float | Seconds per output token for each KV token in the decode batch. A value of zero needs `decode_max_requests` and `decode_max_kv_tokens`. |
| `tpot_request_slope` | float | Seconds per output token for each request in the decode batch. `0.0` when unset. |
| `tpot_intercept` | float | Seconds per output token of an empty batch. |
| `decode_min_requests` | integer | Smallest decode concurrency measured. Required. |
| `decode_max_requests` | integer | Concurrency of the measured decode point with the most KV tokens. It can be below the largest concurrency measured, when that concurrency fit in the KV cache only with shorter inputs. Required. |
| `decode_min_kv_tokens`, `decode_max_kv_tokens` | integer | Smallest and largest KV token batch measured. Required. |
| `decode_min_output_tokens`, `decode_max_output_tokens` | integer | Shortest and longest output measured. |
| `decode_fit_mape`, `decode_cv_mape` | float | Mean absolute percentage error of the decode fit, and its cross-validated value. Required. |
| `kv_capacity_tokens` | integer | KV capacity of the engine in tokens. At least `decode_max_kv_tokens`. |
| `cached_ttft_a`, `cached_ttft_b`, `cached_ttft_c`, `cached_ttft_d` | float | Coefficients of the prefill time with a cached prefix. |
| `cached_cv_mape` | float | Cross-validated error of the cached fit. |
| `cached_min_prefix_tokens`, `cached_max_prefix_tokens` | integer | Shortest and longest cached prefix measured. |
| `cached_min_suffix_tokens`, `cached_max_suffix_tokens` | integer | Shortest and longest uncached suffix measured. |
| `decode_prefill_slowdown` | float | Slowdown of decode while the engine also prefills. Written only when measured, together with `decode_prefill_max_share`. |
| `decode_prefill_max_share` | float | Largest prefill share measured for that slowdown, above 0 and below 1. |
| `colocated_group` | string | Shared-device group of the engine. |
| `colocated_target_role` | string | Role of the engine in this row: `prefill` or `decode`. |
| `colocated_prefill_engines`, `colocated_decode_engines` | integer | Role mix of the group in this row. The two add up to at least 2. |
| `colocated_prefill_rps`, `colocated_decode_rps` | float | Request rates of the neighbour load during the measurement. |

The nine `cached_*` fields are set together. The six `colocated_*` fields are set together.

The row produces these predictions, with `x` the prompt length in tokens raised to at least `prefill_min_tokens`, `p` the cached prefix and `s` the uncached suffix. A negative prediction counts as zero:

```text
prefill_time(x)       = ttft_a * x^2 + ttft_b * x + ttft_c + split_step(x)
cached_prefill(p, s)  = cached_ttft_a * (2 * p * s + s^2) + cached_ttft_b * s + cached_ttft_d * p + cached_ttft_c + split_step(s)
token_interval        = tpot_slope * batch_tokens + tpot_request_slope * batch_requests + tpot_intercept
```

The cached prediction applies only inside the measured prefix and suffix ranges.

## `profiles.samples.json`

The sample sidecar has the measurements behind the store: the raw prefill and decode samples of each engine and the row that was fitted from them. Its path is the store path with its suffix replaced by `.samples.json`. It has no `schema` field. `narwhal-profile` refuses to merge or copy a store row that has no matching `profile` in the sidecar.

A live sweep, `--refit-samples` and `--copy-from` write `method_version` 3:

| Field | Type | Meaning |
| --- | --- | --- |
| `method_version` | integer | `3`, the version of the measurement method. Deployments measure again when it changes. |
| `meta` | object | Build that wrote the file. Written by a live sweep. |
| `model` | string | Served model name. Written by a live sweep. |
| `sweep` | object | Sweep that was asked for: `prefill_lens`, `decode_concurrency`, `decode_tokens`, `prefill_repeats`, `decode_input_lens`, `decode_repeats`, `cached_prefix_lens`, `cached_suffix_lens`, `cached_repeats`, and `warmup_requests` when above zero. Written by a live sweep. |
| `observation_timeout_s` | float or null | Observation timeout of the sweep. Written by a live sweep. |
| `prefill_refit_source` | string | Sidecar whose prefill samples `--refit-samples` refitted. Written by a refit, which keeps the other fields of that sidecar. |
| `engines` | object | Evidence of each engine, by engine ID. |

Each entry of `engines` has these fields:

| Field | Type | Meaning |
| --- | --- | --- |
| `max_model_len` | integer | Context limit of the engine. |
| `sweep` | object | Sweep after it was bounded by the context limit and the sequence limit. |
| `max_num_seqs`, `limits_path` | integer, string | Sequence limit that `narwhal-profile` applied, and the path of the profiling limits file. Written when a limits file was used. |
| `generation_evidence` | object | Process generation document of the measured engine. |
| `peer` | string | Peer engine of a paired measurement. |
| `prefill` | list | Prefill samples, each a pair of prompt length and seconds. |
| `prefill_fit_points`, `prefill_fit_mape`, `prefill_block_tokens` | list, float, integer or null | Points, error and block size of the cold prefill fit. |
| `decode`, `decode_intervals` | list | Decode samples and the token intervals behind them. |
| `decode_skipped` | list | Decode points that were skipped. Written when any were. |
| `prefix_cache_hit_tokens` | integer or null | Prompt tokens served from the prefix cache during the cold sweep. Null when the engine exports no hit counter. |
| `prefill_share` | object | `samples` with `slowdown` and `max_share`, or with the `reason` the share was left unfitted. |
| `prefill_queue` | object | Burst `samples` (`[count, mean_length, seconds]`), fitted `queue_b`/`queue_c` (or `reason` if unfitted), KV-fitting `lengths`, and reported `kv_capacity_tokens` (null if unknown). The `prefill` timing in `seconds` includes burst measurements. |
| `cached_prefill` | object | `samples` with the cached fit, or with the `reason` the engine kept a cold fit. |
| `colocated_load` | object | Neighbour load of a shared-device measurement. |
| `kept_prefill` | boolean | True when the prefill and cached prefill samples come from the rejected measurement before this one. |
| `rejected_measurements` | list of strings | Rejection message of each earlier measurement of the engine in this run. Written when a decode fit was rejected. |
| `seconds` | object | Elapsed seconds for each phase that ran: `warmup`, `prefill`, `decode`, `cached_prefill`, `fits`, `prefill_share` and `role_switch`; `engine` is the whole per-engine measurement. Phase values are per engine and do not add across concurrently measured engines. The `engine` value includes orchestration and role switching. |
| `profile` | object | The profile row that the sweep produced. |
| `error` | string | Error of a failed sweep, in place of `profile`. |
| `copied_from` | object | Written by `--copy-from`: source `iid`, the source store path `profiles`, its `profiles_sha256` and `kv_capacity_tokens`. |

`--merge` writes the same `method_version`. The file then has `sources`, one entry for each merged store: `profiles` and `samples`, each a path relative to the output directory, with `profiles_sha256` and `samples_sha256`. A reader follows each source sidecar and rejects one whose digest changed.

## `first-token-calibration.json`

| | |
| --- | --- |
| Schema | `narwhal.first-token-calibration`, version 1 |
| Path | `engine.first_token_calibration_path` of the router fleet file |
| Written by | `narwhal-check --calibrate-first-token`, and the `calibrate` stage. See [Running preflight and calibration](../../measure/preflight.md). |
| Read by | `narwhal-check` and the router |

| Field | Type | Meaning |
| --- | --- | --- |
| `captured_at_unix` | float | Time of the capture. |
| `duration_s` | float | Duration of the run. |
| `seconds` | object | Seconds of the run spent switching engine roles (`role_switch`), sizing and prefilling the prompts (`prefill`) and decoding the first tokens (`decode`). Empty when no group was measured. |
| `calibration_base` | string or null | Earlier calibration whose groups this run reused. |
| `status` | string | `complete` or `incomplete`. |
| `model` | string | Served model name. |
| `contract_fingerprint` | string or null | Fingerprint of the engine contract that the top-level document calibrates. |
| `engine_urls` | object | URL of each engine, by engine ID. |
| `generations` | object | Process generation digest of each engine at the start. |
| `process_starts` | object | Process start time of each engine. |
| `changed_generations` | list of strings | Engines whose process changed during the run. |
| `generation_errors` | list of strings | Engines whose generation could not be read at the end. |
| `input_tokens` | list of integers | Target prompt lengths. |
| `samples_per_group` | integer | Attempts for each group. |
| `observation_timeout_s` | float or null | Observation timeout of the run. |
| `configured_deadline_s` | float | `engine.first_token_timeout_s` at the time of the run. |
| `candidate_deadline_s` | float or null | Largest candidate deadline of the groups. |
| `groups` | list | One summary for each producer, consumer and prompt length. |
| `unmeasured_groups` | list | Groups that were not measured, each a list of producer, consumer and prompt length. |
| `attempts` | list | Every attempt. |
| `builds` | object | Optional. Calibration document of another engine build, by the contract fingerprint of that build. Each document has the top-level fields, and its `contract_fingerprint` equals its key. |

Each entry of `groups` has `producer`, `consumer`, `target_input_tokens`, `actual_input_tokens_min`, `actual_input_tokens_max`, `completed`, `failed` and `captured_at_unix`. A group with a completed attempt also has `p99_seconds`, `maximum_seconds` and `candidate_deadline_s`:

```text
candidate_deadline_s = max(maximum_seconds, 1.2 * p99_seconds) + 0.5
```

Each entry of `attempts` has `producer`, `consumer`, `target_input_tokens`, `requested_output_tokens`, `attempt`, `round` and `status`. An attempt that reached the engines also has `actual_input_tokens`, `prefill_seconds` and `first_token_seconds`. `status` is `completed`, `request_expired`, `observation_expired`, `failed_sizing`, `failed_prefill` or `failed_transfer`. A failed attempt also has `error`.

`status` is `complete` when `samples_per_group` is at least 10, no group is unmeasured, every attempt of every group completed, no engine process changed, every generation was read, and the candidate deadline is below `serving.request_timeout_s`.

A reader accepts the file when it is `complete`, its model, contract fingerprint and engine URLs match the fleet, it covers every directed pair at every prompt length, its group values match its attempts, and `engine.first_token_timeout_s` is above `candidate_deadline_s`. The router and `narwhal-check` also require the process generation of each running engine to equal its entry in `generations`.

The router reads the calibration document of each engine build from the top level when its `contract_fingerprint` is the fingerprint of that build, and otherwise from the entry of `builds` under that fingerprint, so a promoted build keeps its calibration. While the router accepts a next build, it checks the engines of each build against the document of that build. Each document covers the pairs within its build, and the router takes the larger candidate deadline of the two. The router labels an engine of the next build `uncalibrated` in the `first_token_calibration` field of `GET /narwhal/state` while the file lacks the document of that build or that document lacks the engine. Before a pair join, a promotion, or the join or readmission of an engine of the next build, the router runs the reader checks on the document of the next build for every engine of that build, and refuses the request when a check fails. See [Engine builds](../../concepts/engine-lifecycle.md#engine-builds).

## `profiling-limits.json`

| | |
| --- | --- |
| Schema | `narwhal.profiling-limits`, version 1 |
| Path | `~/Narwhal-deploy/<run_id>/runs/deployment/profiling-limits.json` on each router host of an SSH fleet, and `package/profiling-limits.json` in the attempt directory of the Kubernetes `discover` stage. See [Run directory](run-directory.md). |
| Written by | The `roles` stage on SSH hosts and the `discover` stage on Kubernetes |
| Read by | `narwhal-profile --limits` |

| Field | Type | Meaning |
| --- | --- | --- |
| `schema` | string | `narwhal.profiling-limits`. |
| `schema_version` | integer | `1`. |
| `engines` | object | Sequence limit of each engine, a positive integer, by engine ID. The limit comes from the launch settings of the engine. |

The file must name every engine of the fleet and no other. `narwhal-profile` bounds the decode concurrency of each engine's sweep by its limit, or for SGLang and TensorRT-LLM by the lower of that limit and the engine's attested sequence limit. See [Sequence limit](../../concepts/attestation.md#sequence-limit).
