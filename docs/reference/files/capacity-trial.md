---
description: Fields of the narwhal.capacity-trial file and of the workload, request, summary and result files of a capacity trial.
type: reference
---

# Capacity trial files

A capacity trial sends a synthetic workload to a running fleet at fixed request rates and checks each rate against latency and attainment thresholds. Two programs write its files:

| Writer | Files |
| --- | --- |
| The load client, `python -m narwhal.deployment.load_trial`, which the `trial` stage runs once to prepare the workload and once for each rate, and which you can run on its own | `workload/` and the files inside each `rate-<rate>/` that [Files of `load_trial`](#files-of-load_trial) lists |
| The `trial` stage of `narwhal deploy run --trial`, on SSH hosts | `trial.json`, `trial-result.json`, `prefix-caching.json`, `series.json`, `host/ring.json`, the logs, and `journal-rows.json`, `samples.json` and `reconcile.json` in each `rate-<rate>/` |

Run on its own, the load client writes only its own files, to its `--out` directory. For the steps, see [Running a capacity trial](../../measure/capacity-trial.md).

## Trial file

| | |
| --- | --- |
| Schema | `narwhal.capacity-trial`, version 1 |
| Read by | `narwhal deploy run --trial FILE`, on SSH hosts |

The `trial` stage copies the file to `trial.json` in its attempt directory.

| Field | Required | Type | Default | Meaning |
| --- | --- | --- | :---: | --- |
| `schema` | yes | string | | `narwhal.capacity-trial`. |
| `schema_version` | yes | integer | | `1`. |
| `input_tokens` | yes | integer | | Number of input tokens of each request. Minimum 1. |
| `output_tokens` | yes | integer | | Number of output tokens of each request. Minimum 1. |
| `seed` | yes | integer | | Seed of the prompts, zero or greater. |
| `requests` | yes | integer | | Number of requests offered at each rate. Minimum 1. |
| `rates_rps` | yes | list of numbers | | Request rates in requests per second, positive and in increasing order. |
| `ttft_s` | yes | number | | Time to first token limit of a request, in seconds. |
| `tpot_s` | yes | number | | Time per output token limit of a request, in seconds. |
| `attainment` | yes | number | | Fraction of the offered requests that must meet both limits, above 0 and at most 1. |
| `max_inflight` | no | integer | `64` | Maximum number of concurrent in-flight requests. |
| `max_lag_s` | no | number | `0.05` | Maximum delay between the scheduled and the actual start of a request, in seconds. |
| `timeout_s` | no | number | `120.0` | Seconds allowed for each request and for each wait for the router to drain. |

The reader rejects an unknown field.

The stage rejects a trial before it sends any request in these cases:

- `checked.json` of an engine does not show `prefix_caching` as `false`.
- `input_tokens` or `output_tokens` is outside the profiled range of an engine, or the two together exceed its `decode_max_kv_tokens`. See [Profile and calibration files](profiles.md#profile-row).
- The profile store of the `fleet-limits` stage has no profiles.

## Example of one request rate

The values come from a trial that passed on a fleet of eight TensorRT-LLM engines with a router pair. Its trial file offers two rates:

```json
{
  "schema": "narwhal.capacity-trial",
  "schema_version": 1,
  "input_tokens": 1024,
  "output_tokens": 64,
  "seed": 1729,
  "requests": 200,
  "rates_rps": [2, 4],
  "ttft_s": 2.0,
  "tpot_s": 0.05,
  "attainment": 0.95
}
```

For the rate `2`, the stage:

1. Runs `load_trial run` with the rate and the limits of the trial file, and keeps its log in `rate-2.log`. Besides the options for the router, the timeout, the workload and the expected model, the command line has:

    ```text
    --rate 2 --requests 200 --ttft 2 --tpot 0.05 --attainment 0.95 --max-inflight 64 --max-lag 0.05 --out <attempt directory>/rate-2
    ```

2. Reads the client's `rate-2/summary.json`. It records 200 offered requests at 2 requests/s over a 100-second window, with a required attainment of 0.95. All 200 requests met the limits, so the measured attainment is 1.
3. Adds `journal-rows.json`, `samples.json` and `reconcile.json` to `rate-2/`.
4. Records the rate as a row of `rates` in `trial-result.json`: `rate_rps` 2, the summary fields, `passed`, `control` and `reconciled`.

The stage then runs the rate `4` in `rate-4/`, unless the rate `2` failed.

## Files of the `trial` stage

The stage writes these files to its attempt directory in the [run directory](run-directory.md):

| File | Content |
| --- | --- |
| `trial.json` | Copy of the trial file. |
| `trial-result.json` | Verdict of the trial. |
| `prefix-caching.json` | `prefix_caching` value of each engine role, from its `checked.json`. |
| `workload/` | Output of `load_trial prepare`: `manifest.json`, `workload.json` and `seed-response.json`. |
| `workload.log` | Log of `load_trial prepare`. |
| `rate-<rate>/` | Output of `load_trial run` at one rate, with the three reconciliation files. `<rate>` is the rate in `%g` form. |
| `rate-<rate>.log` | Log of `load_trial run` at that rate. |
| `rate-<rate>-samples-before.json` | Router samples, written only for a router pair when no single router controlled the fleet before the rate. |
| `series.json` | Prometheus query, samples and verdict of each required series. |
| `host/ring.json` | Result of `narwhal-check --ring --format json` on the primary router host after the load. |
| `host/output.json` | Result of `narwhal-check --check-output --format json` on the host of the router that controls the fleet. |

### `trial-result.json`

| Field | Type | Meaning |
| --- | --- | --- |
| `passed` | boolean | Whether every rate, the reconciliation, the series, the KV ring and the output check passed. |
| `rates` | list | One row for each rate that ran. |
| `series` | list | `series` and `passed` of each Prometheus series check, one row for each check. A series with several checks has several rows. |
| `ring` | string or null | `passed` after the KV ring check passed. |
| `output` | string or null | `passed` after the output check passed. |
| `failure` | string | Error that ended the trial. Written on failure. |

Each row of `rates` has `rate_rps`, the summary fields `offered`, `within_candidate_limits`, `attainment`, `required_attainment`, `client_schedule_valid`, `ttft_s` and `tpot_s`, and these:

| Field | Type | Meaning |
| --- | --- | --- |
| `passed` | boolean | Whether the load client exited with status 0. |
| `control.before`, `control.after` | object or null | Router that controlled the fleet before and after the rate: `router`, `epoch` and `holder`. |
| `reconciled` | boolean | Whether the client records agree with the router journals and counters. |

A rate fails when its attainment is below `attainment`, when the client missed its schedule, when control of the fleet moved or was not with exactly one router, or when the records do not reconcile. The stage stops at the first failed rate.

### Reconciliation files

The stage adds three files to each `rate-<rate>/` directory:

| File | Content |
| --- | --- |
| `journal-rows.json` | Rows of every router's [request journal](journal.md) with the run ID of the rate. |
| `samples.json` | State and metrics of each router, read before and after the rate. |
| `reconcile.json` | Comparison of the client records with the journal rows and the counter changes. |

`reconcile.json` has `point`, the client counts in `client`, the journal counts in `journal`, `counter_deltas_by_run`, `role_timeline` and `diagnostics`. Each entry of `diagnostics` has a `kind` and describes one disagreement. The rate reconciles when `diagnostics` is empty, which needs all router traffic during the rate to be trial traffic.

### `series.json`

Each entry has `series`, `meaning`, the PromQL `query`, the returned `samples`, `passed` and, on failure, `problem`. The stage requires these series over the window of the trial:

| `series` | Requirement |
| --- | --- |
| `engine` | Every engine's scrape target was up at every scrape. |
| `request` | The routers served requests. |
| `token` | The routers observed decode tokens, and the engines computed prompt tokens and generated output tokens. |
| `role` | The router that controls the fleet reported every engine in a pool at every scrape. |
| `pool-load` | The router that controls the fleet reported the prefill and decode pool loads at every scrape. |

## Files of `load_trial`

`prepare` and `run` each create the `--out` directory, which must not exist, and write every file with mode `0600`.

### `manifest.json`

Both commands write `manifest.json` first.

| Field | Type | Meaning |
| --- | --- | --- |
| `host` | string | Host name of the client. |
| `narwhal_version`, `revision`, `source_sha256` | string | Version, `git describe` output and source digest of the Narwhal build. `revision` is null outside a Narwhal checkout. |
| `helper_sha256` | string | SHA-256 of the `load_trial` module file. |
| `python`, `httpx` | string | Versions of Python and httpx. |
| `command` | list of strings | Command line. |
| `started_at` | float | Start time. |
| `run_id` | string | ID of this invocation, 32 hexadecimal digits. Each request carries it in `x-request-id`. |
| `settings` | object | Every option of the command with its value. |
| `workload_sha256` | string or null | SHA-256 of the `--workload` file. |

### `workload.json`

`prepare` asks the router for its one served model and requests a 32-token completion of a fixed seed prompt. On a `--backend` whose streams carry token IDs (`vllm`, `sglang`), it builds a token pool from the prompt token IDs of the reply, or from its output token IDs when the reply has no prompt token IDs. On `trtllm`, which streams none, the pool is token IDs 1000 to 1999, and the reply must report 32 completion tokens in its usage. The load client refuses `llamacpp`, whose stream chunks may carry more than one token. It writes the reply to `seed-response.json` and the workload to `workload.json`. `run` copies the workload to its own `--out`.

| Field | Type | Meaning |
| --- | --- | --- |
| `schema` | integer | `1`. |
| `kind` | string | `synthetic-token-length`, or `shared-prefix-token-ids` with `--prefix-tokens` and `--families`. |
| `model` | string | Served model name. |
| `input_tokens` | integer | Prompt tokens of each request. |
| `output_tokens` | integer | Output tokens of each request. |
| `seed` | integer | Seed of the prompts. |
| `token_pool` | list of integers | Token IDs that the prompts draw from. A shared-prefix workload needs at least 16 distinct IDs. |
| `token_pool_source` | string | `seed` for a pool from the seed reply, or `fixed` for token IDs 1000 to 1999. |
| `seed_prompt` | string | Prompt of the seed completion. |
| `recipe` | string | How each prompt is drawn from the pool. |
| `prefix_tokens` | integer | Shared-prefix workload only: tokens of the prefix, at least 1 and below `input_tokens`. |
| `families` | integer | Shared-prefix workload only: number of distinct prefixes. With `0`, every prompt has its own prefix. |

Each request is a streamed `/v1/completions` call whose prompt is a list of `input_tokens` token IDs, with `max_tokens` and `min_tokens` set to `output_tokens`, `ignore_eos` true, `add_special_tokens` false, usage in the stream and temperature 0. On a backend that streams token IDs, the request also sets `return_token_ids` true and `stream_interval` 1, and `run` counts the token IDs of each event. On `trtllm`, `run` counts each event that carries a choice as one output token. Either count must equal `completion_tokens` in the usage. A `synthetic-token-length` prompt draws each token with `random.Random(seed + sequence).choice(token_pool)`. A `shared-prefix-token-ids` prompt is a prefix of `prefix_tokens` tokens and a suffix, each drawn from the pool with the seeds in `recipe`.

### Files of `run`

`run` writes these files in this order:

| File | Content |
| --- | --- |
| `manifest.json` | As above. |
| `workload.json` | Copy of the workload. |
| `state-before.json` | `/narwhal/state` once the router is idle, before the warmup. |
| `warmup.json` | Request record of one warmup request. |
| `state-after-warmup.json` | `/narwhal/state` once the router is idle again. |
| `network-before.json` | `/proc/net/dev` of the client, under `proc_net_dev`. |
| `requests.jsonl` | One request record per line, in order of completion. |
| `state-after.json` | `/narwhal/state` once the router is idle after the load. |
| `network-after.json` | `/proc/net/dev` of the client after the load. |
| `summary.json` | Attainment, throughput and latency of the run. |

`run` stops with status 1 when the warmup fails or the router does not become idle within `--timeout`.

### Request record

| Field | Type | Meaning |
| --- | --- | --- |
| `sequence` | integer | Position of the request in the schedule, from 0. Absent in `warmup.json`. |
| `client_rid` | string | `<run_id>-<sequence>`, sent as `x-request-id`. The warmup uses `<run_id>-warmup`. |
| `scheduled_mono` | float | Scheduled start on the client's monotonic clock. |
| `scheduled_at`, `started_at` | float | Scheduled and actual start in wall-clock time. |
| `schedule_lag_s` | float | Seconds between the scheduled and the actual start. |
| `sent` | boolean | Whether the request was sent. |
| `status` | integer or null | HTTP status. |
| `outcome` | string | Outcome. See the next table. |
| `output_tokens` | integer | Output tokens received. |
| `token_events` | integer | Stream events that carried tokens. |
| `batched_token_events` | integer | Events that carried more than one token. Written when any did. |
| `input_tokens` | integer or null | Prompt tokens that the usage of the stream reports. |
| `ttft_s` | float or null | Seconds from the start of the request to the first token. |
| `tpot_s` | float or null | Seconds from the first to the last token, divided by `output_tokens - 1`. Null for fewer than two tokens. |
| `elapsed_s` | float | Duration of the request. |
| `error` | string | Error text of a failed request, at most 4096 characters. |
| `error_body` | string | First 4096 characters of an error response or a stream error. |
| `invalid_token_event` | object | `choice_keys`: the keys of each choice of a stream event that carried no token IDs. |

A `client_schedule_miss` record has only `sequence`, `client_rid`, `scheduled_mono`, `scheduled_at`, `schedule_lag_s`, `sent`, `outcome`, `status`, `output_tokens`, `ttft_s` and `tpot_s`.

| `outcome` | Meaning |
| --- | --- |
| `completed` | The stream ended with `[DONE]` and finish reason `length`, with exactly `output_tokens` tokens and a usage that matches the prompt and the output. |
| `http_error` | The router returned a status other than 200. |
| `timeout` | The request passed `--timeout`. |
| `transport_error` | The connection failed. |
| `invalid_stream` | The stream broke one of the rules of a completed request. `error` identifies the rule. |
| `client_schedule_miss` | The request was not sent: it was due more than `--max-lag` late, or `--max-inflight` requests were in flight. |

### `summary.json`

| Field | Type | Meaning |
| --- | --- | --- |
| `offered` | integer | Value of `--requests`. |
| `sent` | integer | Requests sent. |
| `terminal` | integer | Request records written. |
| `outcomes` | object | Count of each outcome. |
| `completed` | integer | Completed requests. |
| `within_candidate_limits` | integer | Completed requests with `ttft_s` at most `--ttft` and `tpot_s` at most `--tpot`. A one-token request needs only the TTFT limit. |
| `attainment` | float | `within_candidate_limits` divided by `offered`. |
| `required_attainment` | float | Value of `--attainment`. |
| `client_schedule_valid` | boolean | Whether every offered request was sent within `--max-lag`. |
| `candidate_pass` | boolean | Whether the schedule is valid and `attainment` is at least `required_attainment`. |
| `offered_rate_rps` | float | Value of `--rate`. |
| `offer_window_s` | float | `offered` divided by the rate. |
| `measurement_window_including_drain_s` | float | Seconds from the first offer to the end of the drain. |
| `completed_rps_including_drain` | float | Completed requests per second over that window. |
| `completed_output_tokens_per_s_including_drain` | float | Output tokens of completed requests per second over that window. |
| `qualified_rps_including_drain` | float | Requests within the limits per second over that window. |
| `ttft_s`, `tpot_s` | object | `p50`, `p95` and `p99` over the completed requests. |
| `max_schedule_lag_s` | float | Largest `schedule_lag_s`. |
| `client_cpu_s` | float | CPU seconds of the client process during the load. |
| `client_max_rss_kib` | integer | Peak resident memory of the client process. |

`run` exits with status 0 when `candidate_pass` is true and with status 2 when it is false. Both commands also exit with status 2 on an invalid option, before they create `--out`. They exit with status 1 on any other error and with status 130 on an interrupt.
