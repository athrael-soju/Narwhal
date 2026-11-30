---
description: Define the TTFT and TPOT measurement contract and build a validated idle-fleet latency profile.
---

# Measurement contract and profiling

## Defining the measurement contract

Record time to first token (TTFT) and time per output token (TPOT) separately for each source:

| Source | TTFT | TPOT |
| --- | --- | --- |
| Router journal | Router arrival to prefill completion | Prefill completion to the final decode token, divided by `output_len - 1` |
| Deployment client | HTTP request start to the first identified output token | First identified output token to the last identified output token, divided by `output_len - 1` |

Router TTFT covers token counting, placement wait, prefill queueing, and prefill execution. For a completed request, `first_byte_s - ttft_s` covers KV transfer and decode queueing before the first visible token.

For every scheduled request, the deployment client must retain:

- scheduled start
- actual start
- response status
- requested output length
- completed output length
- TTFT
- TPOT
- terminal error information

The service-level objective (SLO) denominator counts every scored request, including refused, failed, and cancelled requests. Output length counts every identified token ID, including empty-text and reasoning-only tokens. TPOT requires at least two identified tokens.

Record the [journal contract](../telemetry/01-Journal.md#diagnosing-a-request-from-the-journal) stream-accounting rule with each result set.

## Reusing or creating an idle-fleet latency profile

A measurement run can reuse `profiles.json` and `profiles.samples.json` from [profiling idle engines](../deploy/06-Profile-and-Preflight.md#profiling-idle-engines) while each engine's process generation stays the same.

Before you select deployment SLOs, [re-profile each engine whose process generation changed](../deploy/06-Profile-and-Preflight.md#reusing-or-repeating-profiles):

1. Retain a passing preflight for the fleet configuration under test.
2. Reserve the production engine shape.
3. Warm the model.
4. Sweep the expected traffic shape:

    ```bash
    narwhal-profile \
      --fleet config/fleet.production.json \
      --prefill-lens <comma-separated-input-lengths> \
      --decode-input-lens <comma-separated-input-lengths> \
      --decode-concurrency <comma-separated-stream-counts> \
      --only <iid> --out <fresh-profile-path>
    ```

5. [Merge the new store into the current one](../deploy/06-Profile-and-Preflight.md#reusing-or-repeating-profiles).

### Prefill sweep

- Select at least three prefill lengths that span the production range, including its longest inputs.
- The effective sweep keeps the prefill lengths whose input plus one output token stays below the engine's context limit. On vLLM, the profiler reads the limit as `max_model_len` from `/tokenize`. On SGLang, it reads `/server_info` and takes the lower of `context_length` and `max_req_input_len`. On TensorRT-LLM, it reads `--max_seq_len` from the engine's attested launch.
- Compare each engine's effective sweep in `profiles.samples.json` with the serving plan.
- The router prices a prompt longer than the longest swept length with the [fit extended past the sweep](../telemetry/02-Profiles.md#prefill-price-derived-from-the-profile).

The prefill fit is `a*n*n + b*n + c + ttft_split*s`:

| Term | Value |
| --- | --- |
| `n` | Prompt token count |
| `s` | 1 for a prompt that ends inside a cache block past the first, otherwise 0 |

The cache block size comes from `vllm:cache_config_info` on vLLM, `sglang:page_size` on SGLang, and `trtllm_kv_cache_tokens_per_block` on TensorRT-LLM.

The profiler sets `ttft_split` when all of these hold:

- The sweep has at least six lengths.
- At least two lengths end within the first block or on a block boundary.
- At least two lengths end between later block boundaries.
- The fit with the split term has under half the mean error of the plain fit.

Otherwise `ttft_split` is `null`.

### Decode sweep

A decode cell is one combination of decode input length and concurrency.

- Use at least two decode input lengths and two concurrency values.
- For production calibration, use at least three concurrency values, including one stream and the intended operating range.
- The effective sweep keeps the decode input lengths whose input plus `--decode-tokens` output tokens, 64 by default, stays below the engine's context limit. When fewer than two decode input lengths remain, choose shorter inputs.
- With `--limits`, each engine drops the concurrency values above its sequence limit and adds the limit as its top value.
- When the engine reports its [KV capacity](#kv-capacity-source), the profiler skips each concurrency value whose streams exceed that capacity at a decode input length. It then measures the largest cohort whose streams fill at most 80% of the capacity, if that cohort is larger than every value that fits.
    - A stream counts its input plus its requested output. An SGLang decode engine holds 512 KV tokens free for each running request. When that figure is larger than the requested output, the stream counts it instead.
    - When the engine reports its cache block size, each stream rounds up to whole blocks. A vLLM engine's capacity leaves out the null block that vLLM keeps.
    - The profiler skips an input length where fewer than two cohorts fit. It fails the engine's profile when fewer than two measured input lengths remain.
- A lagged cohort's retry keeps its longer streams within the same KV capacity.
- The largest cohort that fills at most 80% of the KV capacity may still complete too few intervals after its retries. The profiler then drops that cell and records it in `decode_skipped` with its `reason`. If at least two other cells remain at that input length, the profiler keeps them. If not, it drops the input length and records its measured cells in `decode_skipped` with their `reason`.
- `decode_max_requests` is the cohort of the measured cell that held the most KV tokens. The profile's request and KV bounds therefore meet at a measured cell.
- Use a broader sweep for long-context deployments.
- When a cold sweep fails on a rise in the prefix-cache hit counter, rerun the sweep with the engine reserved for profiling.

### Warm prefill with a cached prefix

The warm sweep measures prefill for a prompt whose prefix is in the engine's prefix cache.

A warm case is one `--cached-prefix-lens` and `--cached-suffix-lens` pair whose prefix, suffix, and one output token fit the live `max_model_len`.

Each case runs three times with three requests per run:

| Request | Cache salt | Prompt | Recorded |
| --- | --- | --- | --- |
| Primer | Fresh | Prefix plus up to eight padding words, ending inside a block past the prefix's last full block | |
| Warm | The primer's | Prefix and suffix | Latency, cached tokens from the hit counter, uncached tokens |
| Cold control | Fresh | Prefix and suffix | Latency |

The warm fit is `c + b*S + d*P + a*(2*P*S + S*S) + ttft_split*s` over the median of each case's runs:

| Term | Value |
| --- | --- |
| `P` | Cached prefix tokens |
| `S` | Uncached suffix tokens |
| `s` | 1 for a suffix that ends inside a cache block past its first, otherwise 0 |
| `d*P` | Reading the cached prefix |
| `a*2*P*S` | Attention from the suffix to the prefix |

The profiler reports four errors:

| Error | `cached_prefill` field |
| --- | --- |
| Held-out (leave-one-case-out) error of the warm fit | `cv_mape` |
| Suffix priced on the cold curve | `suffix_on_cold_curve_mape` |
| Full prompt priced on the cold curve | `full_prompt_cold_mape` |
| Cold curve against the measured cold controls | `cold_control_curve_mape` |

The warm sweep runs on an engine when all of these hold:

- The engine exports its prefix-cache hit counter: `vllm:prefix_cache_hits_total` on vLLM, `sglang:cached_tokens_total` summed across its cache sources on SGLang, or `trtllm_prompt_cached_tokens_total` on TensorRT-LLM. SGLang creates `sglang:cached_tokens_total` at the engine's first cache hit. Before then, the profiler counts zero hits on an SGLang engine that exports `sglang:num_running_reqs`.
- At least two prefix lengths, two suffix lengths, and five cases fit within `max_model_len`.

An engine keeps cold pricing when any of these hold:

- The engine fails a warm sweep condition.
- After eight padding words, a primer still ends at or before the end of its prefix's last full block. With blocks longer than one token, a primer that ends on a block boundary also counts.
- The prefix-cache hit counter becomes unreadable during the warm sweep.
- A warm case reuses zero cached tokens.
- The measured warm cases cover fewer than two prefix lengths, two suffix lengths, or five cases.
- The held-out error exceeds 20%.

The profiler records the reason in `cached_prefill.reason`.

If the warm sweep fails with `a cold control reused a cached prefix; reserve the engine`:

1. Reserve the engine.
2. Rerun the profile.

Roll out the warm fit:

1. Record a held-out error threshold in the private execution record.
2. Profile one engine with `--only <iid> --out <fresh-profile-path>`.
3. Compare its held-out error with the recorded threshold.
4. When the held-out error is at or below the recorded threshold, profile every engine with `--overwrite` against the private fleet file.

## Retaining profile samples and fits

Keep `profiles.json` and `profiles.samples.json` from `narwhal-profile` with the deployment record.

`profiles.samples.json` contains:

- software identity
- sweep configuration
- every prefill repeat
- the per-length medians used for the TTFT fit
- decode cell medians, each pass's mean token interval and `pass_level`, and the raw token intervals of the pass the cell's gap comes from
- `max_num_seqs` and `limits_path`: the engine's sequence limit from `--limits` and the absolute path of that file, present only with `--limits`
- `decode_skipped`: present only when the sweep skipped a cell. It lists the cells skipped because their streams exceed the engine's KV capacity or leave fewer than two cohorts at their input length. It also lists the cells dropped after measurement. Each cell has a `reason` unless its streams exceed the KV capacity.
- fitted profiles
- `prefill_block_tokens`: the cache block size the engine exports, otherwise `null`
- `cached_prefill`: warm prefill evidence per engine
    - warm samples and cold controls with their prefix and suffix tokens
    - fit points
    - `cv_mape`, `suffix_on_cold_curve_mape`, `full_prompt_cold_mape`, and `cold_control_curve_mape`
    - `reason` for an engine that keeps cold pricing
- `prefill_share`: with `serving.prefill_on_decode`, one entry for each run of the [prefill-share step](../telemetry/02-Profiles.md#prefill-share-on-decode-engines). Each entry holds:
    - the offered share
    - the prefill requests sent and completed in the window
    - the stall and the window
    - the tokens delivered in the window
    - the multi-token chunks and resident token intervals
    - the fitted `slowdown` and `max_share`, or the `reason` the step failed
- `prefix_cache_hit_tokens`: prefix-cache hits per engine cold sweep
    - `null` when the prefix-cache hit counter is absent from engine metrics or decreases
- the attestation response or process identity per fit

If the TTFT fit fails, the sample sidecar keeps the raw prefill measurements and the fit error. If a later engine fails, the sidecar keeps the data from the engines that completed.

### KV capacity source

The KV capacity source is the physical KV constraint when the engine reports its KV capacity, and the TPOT-derived limit otherwise. vLLM reports it as `kv_cache_size_tokens` in `vllm:cache_config_info`, SGLang as `sglang:max_total_num_tokens`, and TensorRT-LLM as `trtllm_kv_cache_max_blocks` times `trtllm_kv_cache_tokens_per_block`. When the engine exports several values, the profiler takes the smallest.

## Validating the profile before using it

### Prefill fit

Measured prefill latency covers the HTTP round trip plus one generated token.

The profiler fits the TTFT curve to the per-length medians and rejects it when its mean error exceeds 20% or its worst-point error exceeds 50%.

### Refitting saved profile samples

When the sample sidecar holds saved samples, profiles, and process-generation evidence for every engine, refit with `--refit-samples`. Otherwise, run a fresh sweep against the current engine processes.

Refit from the saved sample sidecar:

```bash
narwhal-profile \
  --fleet runs/deployment/fleet.json \
  --refit-samples runs/profiles.samples.json \
  --out runs/profiles-refit.json
```

The refit writes a new pair with refitted cold and warm prefill curves and copies the decode coefficients. When the refit changes an engine's cold prefill coefficients, its profile leaves out the prefill-share fit, that the profiler measured with the saved coefficients. Profile the engine again to measure it.

An engine whose saved warm evidence records a `reason` keeps cold pricing with that reason.

Activate the refitted pair:

1. Set `profiles.path` in the private fleet file to `runs/profiles-refit.json`.
2. Run full preflight against that fleet file and the same engines.
3. Retain both profile pairs in the deployment record.

### Decode fit

Near scheduler saturation, compare the profiler's client-side active-request count and resident KV memory with the engine's request and inter-token metrics.

The decode sweep makes `--decode-repeats` passes over every cell, three by default. An engine's token interval can step by 5 to 10% and hold there for seconds, even with no other engine busy. Cohorts of one cell that run back to back share the step.

Each pass gets a level. The level is the median, over the pass's cells, of each cell's interval in that pass divided by the cell's median. A cell's value is the median of its passes, each divided by its pass's level, times the median level. The profiler prints the levels as `decode  pass levels`.

On four engines with two GPUs each, 13 profile runs with back-to-back cohorts gave 51 fits. Their median `decode_fit_mape` was 0.018, their 90th percentile 0.041 and their maximum 0.056. Three runs failed the 0.05 limit.

Eleven runs in passes gave 44 fits. Their median was 0.013, their 90th percentile 0.020 and their maximum 0.032, with pass levels from 0.96 to 1.09. The prefill sweep also runs in passes over every length. Over the same runs, its median `prefill_fit_mape` fell from 0.025 to 0.008.

The leave-one-cell-out error measures interpolation between cells within one run. Repeated sweeps measure run-to-run stability and tail behavior.

Fill gaps between cells with intermediate cells that match the production workload.

Set the decode error limits from measurements that cover the expected decode domain:

| Setting | Caps | Default |
| --- | --- | :---: |
| `profiles.max_decode_fit_mape` | In-sample fit error | `0.05` |
| `profiles.max_decode_cv_mape` | Leave-one-cell-out cross-validation error | `0.13` |

Fleet validation requires `profiles.max_decode_fit_mape` at or below `controller.reactive.movement_margin`.

The `narwhal-check` `profile` gate requires two measured points on each decode axis and both decode errors within their limits.

Reactive control needs the current profile schema and a decode sweep that passed the `profile` gate.
