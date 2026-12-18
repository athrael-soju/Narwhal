---
description: Path of the router's request journal and every field of its metadata, request and event rows.
type: reference
---

# Request journal

The router appends one JSON object per line to its request journal. Each line is one of three row types, identified by one field:

| Row | Identifying field | Written |
| --- | --- | --- |
| [Metadata](#metadata-row) | `meta` | Once, each time the router opens the journal. |
| [Request](#request-row) | `terminal` | When a client request ends, whatever its outcome. |
| [Event](#event-rows) | `event` | For each fleet event, such as an ejection, a drain or a controller decision. |

For the schema versions that this build writes and reads, see [Command results and contract versions](command-results.md).

## Find a request by its ID

Every response to a completion request carries the request ID that the router assigned in the `x-request-id` header, except the HTTP 500 of an unhandled error, whose row has `"reason": "internal"`. The request row records it as `rid`. Search the journal of the router that responded:

```bash
grep -hF '"rid": "<request ID>"' journal.jsonl*
```

The row of a completed request has `"terminal": "completed"` and `"status": 200`. `prefill_iid` and `decode_iid` identify the engines that served it, and `ttft_s`, `tpot_s` and `duration_s` give its times. To search by an ID that the client chose, send it as `x-request-id` on the request and search for `"client_rid": "<client ID>"`.

## Path

`narwhal-serve --journal PATH` sets the file. Without the option, the router writes `journal.jsonl` beside the profiles file at `profiles.path` in the [router fleet file](../configuration/router-fleet-file.md).

| Target | Journal file |
| --- | --- |
| SSH hosts | `journal.jsonl` in the attempt directory of the `router-start` stage, under `~/Narwhal-deploy/<run_id>/` on each router host. The `journal` field of that stage's `router.json` records the path relative to `~/Narwhal-deploy/<run_id>/`. |
| Kubernetes | `/narwhal-router/journal.jsonl` and the rotated `/narwhal-router/journal.jsonl.1` in each router pod, on the `router-state` volume. |
| Local | `journal.jsonl` in the `run-<id>` directory of the [run directory](run-directory.md). |

The router creates the parent directory and opens the file for appending. It queues each row when its event occurs, and a background writer appends queued rows in order. Graceful shutdown drains the queue before closing the file. Abrupt termination can lose queued rows, and a file write error can prevent a row from reaching disk.

Once `journal.jsonl` grows to half of `serving.max_journal_bytes`, the router rotates it to `journal.jsonl.1` and opens a fresh `journal.jsonl`. Older rows stay in `journal.jsonl.1`. The default combined cap across both files is 256 MiB.

## Metadata row

The router writes one metadata row each time it opens the journal. The row has one key, `meta`.

| Field | Type | Meaning |
| --- | --- | --- |
| `meta.schema` | string | `narwhal.journal`. |
| `meta.schema_version` | integer | Version of the journal schema. This build writes `1`. |
| `meta.package` | string | `narwhal-inference`. |
| `meta.version` | string | Installed Narwhal version, or `unknown` without distribution metadata. |
| `meta.git` | string or null | Output of `git describe --always --dirty` when the package runs from a Narwhal checkout. |
| `meta.source` | string | `sha256:` digest of the Python source of the package. |

## Fields of every other row

| Field | Type | Meaning |
| --- | --- | --- |
| `schema` | string | `narwhal.journal`. |
| `schema_version` | integer | Version of the journal schema. |
| `run` | string | ID of this start of the router: the start time in whole seconds, a hyphen and eight hexadecimal digits. `/narwhal/state` reports the same value in `journal_run`. |

A row with a `terminal` field is a request row. A row with an `event` field is an event row.

## Request row

The router writes one request row when a client request ends, whatever its outcome. Times ending in `_s` are seconds. `arrived` and the `at` of an attempt failure are readings of the router's monotonic clock, so they compare only with other rows of the same `run`.

| Field | Type | Meaning |
| --- | --- | --- |
| `rid` | string | Request ID that the router assigned, a UUID. |
| `client_rid` | string or null | Value of the request's `x-request-id` header. |
| `arrived` | float | Arrival time. |
| `input_len` | integer | Prompt length in tokens, from the source in `input_len_source`. `0` when the request ended before the router estimated its prompt. |
| `input_sized` | boolean | Whether the router sized the prompt. |
| `input_len_source` | string | Where `input_len` comes from: `prompt` for a prompt of token IDs, `engine` for the count of an engine's tokenize route, or `estimate` for the router's estimate. |
| `input_estimate` | integer or null | Prompt length in tokens that the router estimated when the request arrived, from the characters of the text and the size of each image. Null when the request ended before the estimate. |
| `wanted_len` | integer | Output length that the request asked for, in tokens. |
| `output_len` | integer or null | Output tokens. The router counts token IDs when the engine streams them and uses the engine's reported count otherwise. |
| `ttft_s` | float or null | Time from arrival to the end of prefill. The router compares it with `slo.ttft_s`. |
| `tpot_s` | float or null | Time from the end of prefill to the last token, divided by `output_len - 1`. Null for fewer than two output tokens. |
| `first_byte_s` | float or null | Time from arrival to the first output token. |
| `decode_tpot_s` | float or null | Time from the first to the last output token, divided by `output_len - 1`. Null for fewer than two output tokens. |
| `queue_wait_s` | float | Time waited in all queues. |
| `queue_waits` | object | Time waited in each of the `admission`, `prefill` and `decode` queues. A stage the request never waited in is null. |
| `queued_past_limit_s` | float | Time that decode legs waited past their [first-token limit](../../concepts/kv-handoff.md#first-token-limit) because they were queued on a busy engine, summed across attempts. `0.0` when no leg waited past its limit. |
| `admission_price` | object or null | Latest TTFT price that admission computed. See [Admission price](#admission-price). |
| `duration_s` | float | Time from arrival to the end of the request. |
| `attempts` | integer | Dispatch attempts. |
| `decode_attempts` | integer | Decode attempts. |
| `attempt_failures` | list | One object for each failed attempt. See [Attempt failures](#attempt-failures). |
| `decode_tokens_observed` | integer or null | Decode tokens that the router observed. Null when the engine streams no token IDs or the output length is unknown. |
| `upstream_seconds` | object | Time spent in engine calls, under `prefill` and `decode`. |
| `prefill_iid` | string or null | Engine that served prefill in the last attempt. |
| `prefill_role` | string or null | Role of that engine when it served prefill. |
| `decode_iid` | string or null | Engine that served decode in the last attempt. |
| `crossed` | boolean | Whether decode ran on another engine than prefill. |
| `single_leg` | boolean | Whether the router serves the request on the prefill engine alone because the output limit is below the decode minimum. Once dispatched, `prefill_iid` and `decode_iid` both hold that engine's ID. See [Sequential connectors](../../concepts/kv-handoff.md#sequential-connectors). |
| `cached_tokens` | object | Prompt tokens that each engine held as a resident prefix, by engine ID. |
| `cache_placement` | object or null | Record of a cache-aware placement. See [Cache placement](#cache-placement). |
| `token_accounting` | string | Source of `output_len`: `token_ids`, `reported` or `unavailable`. |
| `error` | string or null | Error details. Engine errors include the phase, engine URL, and HTTP status. |
| `status` | integer or null | HTTP status. `200` once output started. Null for a request cancelled before output. |
| `error_type` | string or null | Error type sent to the client. Null on a completed request. |
| `error_code` | string or null | Error code sent to the client. |
| `reason` | string or null | Reason label that the outcome metrics carry. `unclassified` when an outcome that counts reasons gave none. |
| `terminal` | string | Outcome. See [Terminal outcomes](#terminal-outcomes). |

A request row also has these fields when they apply:

| Field | Type | Written when |
| --- | --- | --- |
| `refused`, `rejected` or `expired` | `true` | `terminal` has that value. |
| `cancelled` | `true` | `terminal` is `cancelled`. |
| `cancelled_phase` | string | `terminal` is `cancelled`. Phase of the request when the client left. |
| `refused_cause` | string | An admission check refused the request: `prompt`, `queue`, `aggregate_unpriced` or `decode`. |
| `readiness_reason` | string | The router was not ready. The value is the `reason` of the HTTP 503 response, which can differ from the `/ready` reason. For example, where `/ready` reports `shadowing`, the value is `standby: the primary router is serving` or `engine identity validation pending`. |
| `standby_refusal` | `true` | A router that retries refusals on its peer rejected the request before counting it as offered. |

### Terminal outcomes

| `terminal` | Meaning |
| --- | --- |
| `completed` | The request produced its output. |
| `failed` | The request failed after the router accepted it. |
| `refused` | An admission check refused the request with HTTP 429 or 400. |
| `rejected` | The router rejected the request because its in-flight limit was full, it was saturated, or it was not ready. |
| `expired` | The request passed its deadline. A cancellation at or after the deadline is recorded as `expired`. |
| `cancelled` | The client disconnected. |
| `invalid` | The request body was invalid or too large, or `model` was not the served model. |

For the status codes and error types of each outcome, see [Completion routes](../http-api/completions.md).

### Admission price

| Field | Type | Meaning |
| --- | --- | --- |
| `attempt` | integer | Attempt that the price belongs to. |
| `own_prefill_s` | float or null | Prefill time of this prompt alone on the cheapest engine, times `prefill_correction`. |
| `prefill_correction` | float | [Prefill correction](../../concepts/placement.md#prefill-correction) of that engine. `1.0` until it has served enough prefill calls alone. |
| `backlog_s` | float or null | Priced placement minus `own_prefill_s`. |
| `elapsed_s` | float | Time since arrival when the router priced the request. |
| `handoff_s` | float | KV handoff time that the scheduler adds. `0.0` when the prefill engine serves the request alone. |
| `decode_wait_s` | float | Projected decode-leg wait behind lent prefill on decode engines. `0.0` when `serving.prefill_on_decode` is `false` or the prefill engine serves the request alone. |
| `price_s` | float or null | `elapsed_s`, plus the larger of the placement price and `decode_wait_s`, plus `handoff_s`. Null when no engine has a price. |
| `slot_wait_s` | float | Projected wait for a decode slot. Written when the decode admission check ran. |
| `slot_headroom_s` | float | Headroom that the decode check added to `slot_wait_s`. `0.0` when `slot_wait_s` is zero. Written with `slot_wait_s`. |

### Attempt failures

| Field | Type | Meaning |
| --- | --- | --- |
| `at` | float | Time of the failure. |
| `attempt` | integer | Attempt number. |
| `phase` | string | Phase of the request when it failed. |
| `reason` | string | Failure reason label. |
| `prefill_iid`, `decode_iid` | string or null | Engines of the attempt. |
| `error_type` | string | Class name of the exception. |
| `error_message` | string | First 240 characters of the error, excluding raw engine error messages. |
| `status` | integer or null | HTTP status of the engine error. |
| `transient` | boolean | Whether the error is retryable. |
| `output_started` | boolean | Whether the client had received output. |
| `queued_past_limit_s` | float | Time that the attempt's decode leg waited past its first-token limit because it was queued. `0.0` when it did not. |
| `retry_scheduled` | boolean | Whether the router scheduled a retry. |
| `backoff_s` | float or null | Delay before the retry. |
| `retry_reason` | string | `allowed`, or why no retry followed: `not_dispatched`, `output_started`, `attempt_limit`, `non_transient`, `original_deadline` or `shared_budget`. |

For the retry rules, see [Admission and retries](../../concepts/admission.md).

### Cache placement

| Field | Type | Meaning |
| --- | --- | --- |
| `placed_iid` | string | Engine that the request was placed on. |
| `placed_cached_tokens` | integer | Prompt tokens resident on that engine. |
| `evidence_sequence` | integer or null | Sequence number of the residency evidence used. |
| `predicted_prefill_s` | float | Prefill time predicted with the resident prefix, times `prefill_correction`. |
| `cold_prefill_s` | float | Prefill time predicted without it, times `prefill_correction`. |
| `prefill_correction` | float | [Prefill correction](../../concepts/placement.md#prefill-correction) of the placed engine. |
| `cold_choice_iid` | string | Engine that the request would get without residency evidence. |

For how placement uses resident prefixes, see [Prefix residency](../../concepts/prefix-residency.md).

## Event rows

Each event row has `event`, the time `at` and the fields of its event. `at` is wall-clock time for `engine_lifecycle` events and a reading of the router's clock for the others.

| `event` | Fields | Written when |
| --- | --- | --- |
| `engine_lifecycle` | `action` and the fields in [Lifecycle actions](#lifecycle-actions) | A drain, restart, readmission, join or leave changes state. |
| `engine_ejected` | `iid`, `cause` | The router removes an engine from placement. |
| `engine_readmitted` | `iid`, `evidence` | An ejected engine returns to placement. |
| `engine_hold_started` | `iid`, `kind`, `duration_s` | A hold starts. `kind` is `timed`, or `inference` for a hold that lasts until inference verification. `duration_s` is null for an `inference` hold. |
| `engine_hold_ended` | `iid`, `kind`, `cause`, `held_s` | A hold ends. |
| `engine_probe` | `iid`, `kind`, `outcome` and the fields below | A verification probe of a suspect engine ends. `kind` is `verify_health` or `verify_inference`. |
| `below_floor` | `live_prefill`, `min_prefill`, `ejected`, `quarantined` | Live prefill engines fall below `min_prefill`. |
| `below_floor_recovered` | `duration_s`, `live_prefill`, `min_prefill` | Live prefill engines reach `min_prefill` again. |
| `decode_floor_restored` | `iid`, `live_decode`, `min_decode` | The router moves a prefill engine to decode to restore `min_decode`. |
| `controller_decision` | `prefill`, `decode`, `by`, `reason`, `result`, `applied` and the details of the decision | The role controller records a decision. `applied` is true when `result` is `applied`. |
| `monitoring_stage_failure` | `stage`, `class`, `consecutive` | A stage of the monitoring pass raises. `class` is the exception class. |
| `monitoring_degraded` | `stage`, `class`, `core_consecutive` | Consecutive failed monitoring passes reach the failure limit. |
| `monitoring_recovered` | | A monitoring pass succeeds after monitoring was degraded. |

A `verify_health` probe has the `outcome` `passed`, `failed` or `inconclusive`. A `verify_inference` probe has `passed`, `failed`, `inconclusive`, `unavailable`, `producer_failed` or `consumer_failed`, and adds these fields:

- **`producer`, `recorded_producer`**: The prefill engine of the probe and the one recorded for the suspect, when the suspect is probed as a decode engine.
- **`consumer`**: The decode engine of the probe, when the suspect is probed as a prefill engine.
- **`reason`**: `no_producer` or `no_consumer` when no live peer was available, or `switching` during a role change or KV transfer refresh.
- **`prefill_class`, `decode_class`, `producer_class`, `consumer_class`**: The failure class of each failed leg.

For ejections, holds and probes, see [Engine health](../../concepts/engine-health.md). For controller decisions, see [Role control](../../concepts/role-control.md).

### Lifecycle actions

| `action` | Fields |
| --- | --- |
| `drain_started` | `iid`, `wave_id` |
| `wave_started` | `engines`, `wave_id` |
| `drain_blocked` | `iid`, `error`, `wave_id` |
| `process_recorded` | `iid`, `process_start`, `wave_id` |
| `drain_complete` | `iid`, `wave_id` |
| `drain_deadline_exceeded` | `iid`, `resident`, `wave_id` |
| `wave_ready_to_stop` | `engines`, `wave_id` |
| `restart_required` | `wave_id`, `reason` |
| `recovery_validation_started` | `iid`, `wave_id` |
| `validation_started` | `iid`, `wave_id` |
| `validation_failed` | `iid`, `error`, `wave_id` |
| `readmitted` | `iid`, `process_start`, `wave_id` |
| `wave_readmitted` | `engines`, `wave_id` |
| `process_excluded` | `iid`, `reason`, `previous_process_start`, `observed_process_start` |
| `profile_recovery_blocked` | `iid`, `error` |
| `join_started` | `iid`, `generation` |
| `join_refused` | `iid`, `generation`, `error` |
| `joined` | `iid`, `generation`, `process_start`, `role` |
| `leave_started` | `iid`, `generation` |
| `left` | `iid`, `generation`, `process_start` |
| `build_accepted` | `fingerprint`, `engines` |
| `build_promoted` | `fingerprint` |
| `build_withdrawn` | `fingerprint` |

In the `build_*` actions, `fingerprint` is the contract fingerprint of the next build, and `engines` is the list of engines bound to it. See [Engine builds](../../concepts/engine-lifecycle.md#engine-builds).

The router keeps the last 200 lifecycle events in memory and serves them in the `events` field of the lifecycle document. See [Router state files](router-state.md#lifecycle-document).
