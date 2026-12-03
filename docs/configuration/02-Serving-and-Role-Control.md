---
description: Narwhal fleet settings for request admission, placement, deadlines and prefill and decode role control.
---

# Serving and role control

## Request admission and bounded serving

### Global admission

| Field                        | Default        | Meaning                                                                                              | Values                                                 |
| ---------------------------- | -------------- | ---------------------------------------------------------------------------------------------------- | ------------------------------------------------------ |
| `serving.admission`          | `"predictive"` | Admission mode.                                                                                      | `predictive` or `open`                                 |
| `serving.admission_margin`   | `0.0`          | Fraction of the TTFT target added to the admission budget.                                           | Zero or greater                                        |
| `serving.max_connections`    | `768`          | Router in-flight limit, and the data connections the router opens to each engine.                    | At least 1                                             |
| `engine.control_connections` | `0`            | Size of the control connection pool that all engines share, reserved for health and recovery probes. | `0` for `max(4, 2 × engine count)`, or a positive size |

In `predictive` mode, the router returns HTTP 429 when a request fails the time to first token (TTFT) check or the decode admission check. `open` mode disables predictive refusals.

[Admission and refusal semantics](../http-api/02-Admission-and-Responses.md#admission-and-refusal-semantics) lists the error and `Retry-After` value for each predictive refusal.

With `engine.control_connections` at `0`, the router sizes the control pool from the fleet file's engine count at startup. Joins and removals leave the pool size unchanged. A health probe that waits out the pool is [inconclusive](#connection-pool-and-health-timeouts). For a fleet that will grow through joins, set `engine.control_connections` to `max(4, 2 × engine count)` for the largest engine count you plan, and restart the router.

Before raising `serving.max_connections`, measure the in-flight load the fleet sustains while healthy. [Choosing admission, queue and retry settings](../operate/07-Admission-Queue-and-Retry-Settings.md#in-flight-limit-and-decode-gaps) gives the measurement procedure.

#### In-flight limit

The in-flight limit is [`narwhal-serve --max-concurrent`](06-Fabric-and-Operations.md#cli-precedence) when set, otherwise `serving.max_connections`. At most that many requests hold an admission seat at once. With `serving.queue_capacity` above 0, up to that many more requests wait for a seat.

The router counts a completion request against the limit from its arrival, before it reads the body, until its response ends. When the requests it counts reach the in-flight limit plus `serving.queue_capacity`, the router answers each new request with HTTP 429, error type `server_overloaded_error` and message `router in-flight limit reached`. The router counts the request as an [unsized offer](../http-api/06-SLO-and-Demand.md#unsized-offers) with rejection reason `inflight_limit`.

`/metrics` reports the admission seats in use as `narwhal_admission_inflight`, the limit as `narwhal_admission_inflight_limit`, and the counted requests as `narwhal_http_retained` against `narwhal_http_retained_limit`.

#### Router saturation

The router also answers HTTP 429 with rejection reason `saturated` when either signal reaches a quarter of `slo.ttft_s`:

- event-loop lag, the lateness of a 50 ms wake-up probe
- the median time to count tokens and hash prefixes for at least 8 requests sized in the last 2 seconds

`/metrics` reports the signals as `narwhal_router_loop_lag_seconds` and `narwhal_request_sizing_delay_seconds`, and their threshold as `narwhal_saturation_threshold_seconds`.

#### Decode admission check

The decode admission check projects when each request holds a slot in the decode pool.

The check admits the request outright when the fleet has zero live decode engines, or when any live decode engine's profile or profiled `decode_max_requests` is unset.

Each request holds one slot. The pool's slot count is the sum of each live decode engine's [decode seats](#engine-seats).

An engine seats its decode legs in placement order, up to its attested sequence limit. A leg placed past the limit waits inside the engine for a seat, and on SGLang its request's prefill starts when the leg is seated.

| Request                                          | Reaches decode                                        | Holds a slot                                                                                                                   |
| ------------------------------------------------ | ----------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| Request seated in decode                         | Now, or on SGLang at its predicted prefill completion | From now until its projected last token                                                                                        |
| Request waiting for a decode slot or a seat      | Now                                                   | From the earliest free slot until its projected last token, which on SGLang includes its predicted prefill time from that slot |
| Other request in prefill, or the checked request | At its predicted prefill completion                   | From the earliest free slot after it reaches decode until its projected last token                                             |

| Term           | Meaning                                                                               |
| -------------- | ------------------------------------------------------------------------------------- |
| Slot wait      | Time from the checked request's predicted prefill completion to the start of its slot. On SGLang, the request's own prefill runs after its slot starts, so the slot wait runs from when that prefill can start |
| Slot-wait headroom | The 99th percentile of the first token's delay past its projected arrival time, over the latest 2,048 requests admitted with a slot wait in the last 60 seconds. It is zero with fewer than 16 such requests, and at most half of `slo.ttft_s` |
| Projected TTFT | Time since arrival plus the prefill placement price, including queueing               |
| Request KV     | Key-value (KV) tokens for the prompt plus delivered and remaining output              |
| Output cap     | `max_completion_tokens`, or `max_tokens` when `max_completion_tokens` is unset        |
| Bucket         | The request's prompt length and output cap, each rounded up to a power of two         |

The check expects this much output from each request:

| Request                                                       | Expected output                                                                          |
| ------------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| Capped, with three or more finished requests in its bucket    | Output cap times the bucket's median delivered fraction                                  |
| Capped, with fewer than three finished requests in its bucket | Output cap                                                                               |
| Uncapped                                                      | Median delivered output for its prompt bucket, or the fleet-wide median delivered output |

Remaining output depends on how much output the request has delivered:

| Delivered output               | Remaining output                                                      |
| ------------------------------ | --------------------------------------------------------------------- |
| Below the expected output      | Expected output minus delivered output                                |
| At or past the expected output | Output cap minus delivered output, or unknown for an uncapped request |

When a request's remaining output is unknown:

- the checked request holds its slot for the instant the slot starts
- every other request holds its slot indefinitely

The check projects generation at these token intervals:

| Request                    | Token interval                     |
| -------------------------- | ---------------------------------- |
| Request resident in decode | Its decode engine's interval       |
| Every other request        | Fleet mean of the engine intervals |

An engine's interval is its profiled token interval times the [decode correction](#load-definitions).

The check admits the request when all three of these pass:

| Check     | Passes when                                                                                                                                                                                                                                  |
| --------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Slot wait | The slot wait is zero, or the projected TTFT plus the slot wait and the slot-wait headroom fits the [TTFT budget](../http-api/02-Admission-and-Responses.md#admission-and-refusal-semantics)                                                                            |
| KV tokens | Peak request KV during the checked request's hold fits the sum of the live decode engines' [decode KV token bounds](../telemetry/02-Profiles.md#decode-capacity-derived-from-the-profile), or the request is alone in decode during its hold |
| TPOT      | At the start of the request's slot, a live decode engine meets `slo.tpot_s` with the request and the residents whose projected last token falls after that start, up to the engine's other seats, or the request misses `slo.tpot_s` on every idle decode engine                               |

#### Retry pricing

In `predictive` mode, an attempt after the first skips the TTFT check and runs the decode admission check, where the slot-wait check uses the retry's predicted prefill completion in place of its projected TTFT. A retry that fails the decode admission check receives HTTP 429 with that check's cause. Its journal attempt entry carries `retry_reason` `not_dispatched`.

### Waiting, engine seats, and retries

| Field                        |  Default   | Meaning                                                                                                                | Values                                             |
| ---------------------------- | :--------: | ---------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------- |
| `serving.queue_capacity`     |    `0`     | Maximum requests waiting for admission.                                                                                | `0` rejects immediately at saturation              |
| `serving.queue_timeout_s`    |   `0.0`    | Most time one request waits for an admission seat and prefill seats combined, capped by the original request deadline. | Positive when `serving.queue_capacity` is positive |
| `serving.max_attempts`       |    `2`     | Maximum complete prefill and decode attempts per original request.                                                     | 1 to 3                                             |
| `serving.retry_base_s`       |   `0.1`    | Initial exponential-backoff ceiling.                                                                                   | Positive                                           |
| `serving.retry_cap_s`        |   `1.0`    | Maximum backoff ceiling.                                                                                               | At least `serving.retry_base_s`                    |
| `serving.retry_budget`       |    `10`    | Starting and maximum size of the retry-credit pool, with each retry spending one credit when it dispatches.            | Zero or greater                                    |
| `serving.retry_replenish`    |   `0.1`    | Credits added after each successful original request.                                                                  | 0 to 1                                             |
| `serving.max_request_bytes`  | `4194304`  | Maximum HTTP request-body size.                                                                                        | At least 1                                         |
| `serving.max_response_bytes` | `16777216` | Maximum bytes retained for each non-streaming attempt, and for the metadata a stream buffers before its first output.  | At least 1                                         |

#### Queue waits

With `serving.queue_capacity` above `0`, a request can wait at three stages. Each wait has its own bound:

| Wait           | The request waits while                                                                | The wait ends at                                                                                                      | Response when the bound ends the wait    |
| -------------- | -------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------- | ---------------------------------------- |
| Admission seat | Requests hold every seat under the [in-flight limit](#in-flight-limit)                 | `serving.queue_timeout_s`                                                                                             | HTTP `504`, error type `queue_expired`   |
| Prefill seat   | Every engine that can take the prefill leg has its [prefill seats](#engine-seats) full | `serving.queue_timeout_s` minus the time the request already spent waiting for an admission seat and for earlier prefill seats | HTTP `504`, error type `expired`         |
| Decode seat    | Every engine that can take the decode leg has its decode seats full                    | The producer's [KV handoff bound](#kv-handoff-bound)                                                                  | HTTP `504`, error type `handoff_expired` |

The original request deadline also ends each wait, with HTTP `504` and error type `request_expired`. Under event-loop lag, reported as `narwhal_router_loop_lag_seconds`, a wait can run past its bound by about the lag, and a seat that frees in that time still serves the request. The journal records the bound that ended a wait as the [expiry reason](../telemetry/01-Journal.md#outcome-reasons): `queue_timeout`, `handoff` or `deadline`. A decode-seat wait that ends at the handoff bound with attempts left retries the request.

A request with no queue budget left still takes a free prefill seat, but it does not wait for one.

Waiting requests keep their arrival order. When a seat frees, the release gives it to the waiting requests in that order. The release stops at the first waiting request that cannot take a free seat.

In `predictive` mode, the router prices an original request's first attempt while it waits for an admission seat or a prefill seat. The price is the projected TTFT on the cheapest live prefill engine: that engine's placement price plus the time since arrival. A request whose price exceeds the budget leaves the queue with the HTTP 429 of the TTFT check. Each price also runs the [decode admission check](#decode-admission-check) on that engine, and a request that fails it leaves the queue with a `slot_wait` refusal.

The admission-seat price uses the local length estimate, from `engine.chars_per_token` or the array length of a token-ID prompt, and ignores [prefix-cache pricing](#prefix-cache-pricing). It can refuse a mostly cached prompt.

Retries, decode-seat waits and `open` mode wait unpriced until a bound in the table above ends the wait. A decode-seat wait adds to the request's TTFT.

A hold ends waiting requests with the HTTP 503 of a router that is [not ready](../http-api/02-Admission-and-Responses.md#admission-and-refusal-semantics). The lease holder answers with error type `not_ready`, and a router that lost its lease answers with `standby`. Each answer carries the hold as `reason` and `Retry-After: 1`, and the journal records reason `not_ready`.

| Hold begins                                                                | Requests that end with the 503                                                                           | Requests that continue                                      |
| -------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------- |
| [Whole-wave hold](../operate/03-Restart-Engines.md#restart-an-engine-wave) | Requests waiting for an admission, prefill or decode seat, and prefilled requests before decode dispatch | Requests with a dispatched decode leg                       |
| Degraded engine monitoring                                                 | Requests waiting for an admission or prefill seat                                                        | Prefilled requests, which wait for a decode seat and decode |
| Lost or failed router lease                                                | Requests waiting for an admission or prefill seat                                                        | Prefilled requests, which wait for a decode seat and decode |

A request in its prefill leg when a whole-wave hold begins receives the 503 when its prefill completes. The router also returns the 503 to a request that reaches prefill placement during a whole-wave hold. The same applies while the router is standby, fenced or in degraded engine monitoring.

#### Engine seats

The router derives each engine's prefill and decode seats from engine evidence:

| Seats   | Value                                                                                                                  |
| ------- | ---------------------------------------------------------------------------------------------------------------------- |
| Decode  | The lower of the engine's attested sequence limit and its profiled `decode_max_requests`.                              |
| Prefill | The number of back-to-back profiled prefills at the mean input length that complete within `slo.ttft_s`, at least `1`. |

The attested sequence limit is the engine's `runtime.max_sequences`, read from the launch arguments in its verified [attestation](05-Engine-Launch.md): `--max-num-seqs` on vLLM, `--max-running-requests` on SGLang, or `--max_batch_size` on TensorRT-LLM. The router reads it when it verifies the engine's identity at startup, takeover, and readmission. Without `runtime.max_sequences`, a vLLM engine takes its decode seats from the profile alone, an SGLang engine has a limit of 256, and a TensorRT-LLM engine has a limit of 64.

The mean input length covers requests the router sized within the last `controller.reactive.window_s`. An engine has no prefill seat limit until a request is sized. An engine outside the profile store has no prefill seat limit, and its decode seats come from the attested sequence limit alone.

With `serving.queue_capacity` above `0`, a request waits for an engine with a free seat in its phase. With the queue off, the router places a prefill leg without checking seats, and an engine queues prefill legs above its seats.

With the queue off, the router places a decode leg on an engine with a free decode seat. When every decode engine is full, the router places the leg on the engine whose seat the profiles project to free first.

`/narwhal/state` reports each engine's seats under [`seats`](../http-api/05-Live-State.md#admission-and-serving-state), and `/metrics` exports them as `narwhal_engine_seats`.

#### KV handoff bound

After prefill, a vLLM producer engine holds the request's KV blocks for its NIXL lease, `kv_lease_duration`. The lease starts when prefill completes.

The router reads each producer's lease from the `--kv-transfer-config` launch argument in the engine's verified [attestation](01-Fleet-Schema.md#attestation). It derives the producer's handoff bound:

```text
handoff bound = kv_lease_duration - kv_lease_duration // 6
```

At the launcher's default lease of 30 seconds, the bound is 25 seconds. [`runtime.kv_lease_s`](05-Engine-Launch.md#runtime-launch-records-and-image-verification) sets the lease.

The router counts handoff age from the moment it receives the producer's prefill response. When the age reaches the bound before decode dispatch, the attempt ends with a [handoff expiry](../http-api/03-Backend-and-Failures.md#kv-handoff-expiry).

When an engine's attestation records no `kv_lease_duration`, the router applies no handoff bound to that producer, and the original request deadline bounds its handoffs. `/narwhal/state` reports `null` for that engine's [`handoff`](../http-api/05-Live-State.md) fields.

A TensorRT-LLM producer's lease is `kv_transfer_timeout_ms` in the `engine.json` of its attested launch, rounded down to whole seconds. The router derives the handoff bound as `lease - lease // 6`. At the launcher's default lease of 60 seconds, the bound is 50 seconds.

Until the prefill leg responds, the router caps an SGLang decode leg's wait at 30 seconds, the prefill engine's bootstrap timeout. A failed prefill leg ends the decode leg at once.

When `serving.max_attempts` is greater than 1, the router retries an attempt that fails before visible output with any of these:

- a transient transport error
- an HTTP 408, 429, 500, 502, 503 or 504 response
- an expired KV handoff

Any of these ends the request:

- a permanent error
- starvation of the local data connection pool
- cancellation
- any failure after visible output

A retry avoids each engine whose leg failed earlier in the same request. When no engine remains for a role, the request ends with HTTP 503. [Retries](../http-api/03-Backend-and-Failures.md#retries) gives the placement rules, the retry credit and the exact-count failures that move between engines.

The original request deadline covers tokenization, queue wait, retry backoff, engine work, and client writes.

[Choosing admission, queue and retry settings](../operate/07-Admission-Queue-and-Retry-Settings.md) gives the client outcome of each value and when to change it. Measure again after any change to queueing, engine launch limits, profiles, KV handoff expiry, retries or byte limits.

### Streaming failure semantics

A streaming response holds its HTTP status and headers until the first output frame, so a failure before that frame returns an HTTP error status. [Engine failure handling](../http-api/03-Backend-and-Failures.md#engine-failure-handling) gives the client response for each prefill and decode failure.

When the request deadline expires:

| Deadline expires                | Result                                                                 |
| ------------------------------- | ---------------------------------------------------------------------- |
| Before the first output frame   | The client receives HTTP 504                                           |
| After the first output frame    | The client receives a terminal stream error event with `code: expired` |
| While client writes are blocked | The router drops the connection immediately                            |

A client must treat an error event, or a stream that ends before the success terminator, as a failed response.


## Placement

Placement selects the lowest-cost engine that passes the role, availability, exclusion, and projected service-level objective (SLO) filters. Ties go to the lowest instance ID.

When every candidate violates its projected SLO, placement selects the lowest-cost candidate as an unserved placement.

A decode leg avoids its producer, the engine that ran its prefill. Placement puts the decode leg on the producer only when no other engine in the decode pool can take it. The rule applies when a role change moves a producer into the decode pool, including while its requests wait for a decode seat.

A live role change:

- applies to new placements immediately
- leaves resident requests on their current engine and reservation until completion or cancellation
- keeps lifecycle drains, quarantine, ejections, and restart holds in place

### Prefix-cache pricing

For a request sized from exact token IDs, the router records the leading prompt blocks each engine has cached, from that engine's [residency view](../http-api/05-Live-State.md#residency).

When an engine holds a cached prefix, the router prices prefill on that engine with its [warm prefill fit](../measure/01-Profile.md#warm-prefill-with-a-cached-prefix).

These decisions use the warm price:

- which engines meet the TTFT budget, and their placement order
- predictive admission
- resident work
- pool load
- offered demand
- role-split scoring

Offered demand takes warm prices from the engines that run prefill:

| Offered demand in  | Warm prices from                       |
| ------------------ | -------------------------------------- |
| Demand estimate    | Live prefill-role engines              |
| Role-split scoring | Each candidate split's prefill engines |

The router prices a request on the cold curve of its full input when any of these holds:

- the router used its local length estimate
- the request carries multimodal content
- the request sets `truncate_prompt_tokens`, `documents`, or `reasoning_effort`
- the fleet config leaves `engine_contract` unset
- the fleet's `engine_contract` enables speculative decoding
- the engine's residency is unknown
- the engine's current view drops the prefix before placement
- the engine's profile holds only a cold fit
- the case lies outside the warm fit's measured domain

The request journal records each placement priced with cache evidence in [`cache_placement`](../telemetry/01-Journal.md#cache-placement).

### Prefill legs on decode engines

`serving.prefill_on_decode` defaults to `false`. When it is `true`, placement can send a prefill leg to a decode-role engine that stays inside its measured time-per-output-token (TPOT) envelope.

Set it to `true` only when `engine.backend` is `"vllm"`, `"trtllm"` or `"llamacpp"`. Loading refuses `true` on SGLang. Then profile the fleet with the setting on, so that each engine's profile carries the [prefill-share fit](../telemetry/02-Profiles.md#prefill-share-on-decode-engines).

#### When placement borrows an engine

Prefill legs go to prefill-role engines and to borrowed decode-role engines. When placement has neither, it places the leg as it does with the setting off.

Placement borrows a decode-role engine for a leg only when all of these hold:

- The engine is live, unpinned and not held for a role switch.
- Another live decode engine can take the request's decode leg.
- The engine's profile carries the prefill-share fit (`decode_prefill_slowdown` and `decode_prefill_max_share`) and `decode_max_kv_tokens`.
- The leg keeps the engine inside its envelope.
- No prefill-role engine meets the TTFT budget and the borrowed engine does, or no prefill-role engine is a candidate.

Among borrowed engines that meet the budget, the one with the fewest resident decode tokens ranks first. Queued admission prices a waiting request at the same engine. The request's decode leg avoids its producer, and the request journal records the producer's role in [`prefill_role`](../telemetry/01-Journal.md#terminal-request-records).

#### The envelope check

The leg stalls each resident decode stream on the engine for its profiled prefill time plus the engine's resident prefill work. For each resident stream, the router projects its TPOT over its whole output from these terms:

| Term | Value |
| --- | --- |
| `left` | The stream's remaining output tokens, as the [decode admission check](#decode-admission-check) computes them |
| `d` | The profile's token interval at the engine's resident decode requests and tokens, times its [decode correction](#load-definitions) |
| Projected TPOT | `(seconds since the stream's prefill completed + left * d + decode_prefill_slowdown * stall) / (delivered tokens + left - 1)` |

The engine stays inside its envelope when all of these hold:

1. The engine's resident decode and prefill tokens plus the leg's prompt tokens stay within the profile's `decode_max_kv_tokens`.
2. Every resident stream has a known remaining output.
3. Every resident stream with output left projects a TPOT at or below `slo.tpot_s`.
4. The share `u = stall / (stall + m)` is at or below `decode_prefill_max_share`, where `m` is the mean `left * d` over the resident streams. With no resident streams, this check passes.

In the projection, `left * d + decode_prefill_slowdown * stall` is `left` tokens at the profile's slowed interval `d * (1 + decode_prefill_slowdown * u / (1 - u))` for a stall beside `left * d` seconds of decode.

#### Effect on load

Decode load leaves out the stall the envelope priced for a borrowed leg, and the prefill pool's load counts the leg's prefill work, as [Load definitions](#load-definitions) describes.


## Request deadlines and engine HTTP behaviour

| Field                                 | Default | Meaning                                                                                     | Values                                        |
| ------------------------------------- | ------- | ------------------------------------------------------------------------------------------- | --------------------------------------------- |
| `serving.request_timeout_s`           | `600.0` | End-to-end completion deadline from HTTP ingress through response delivery.                 | Positive                                      |
| `serving.prefill_timeout_s`           | `120.0` | Elapsed-time deadline for the prefill leg.                                                  | Positive, at most `serving.request_timeout_s` |
| `engine.first_token_timeout_s`        | `2.5`   | Deadline to the first decode token.                                                         | Positive, at most `serving.request_timeout_s` |
| `engine.first_token_calibration_path` | `""`    | Path to a completed first-token calibration artifact under `runs/`.                         |                                               |
| `engine.decode_read_timeout_s`        | `10.0`  | Maximum silent interval between decode chunks after the first token.                        | `0` disables the gap limit                    |
| `engine.tokenize`                     | `true`  | Requests exact token counts for text and chat input from the dialect tokenization endpoint. |                                               |
| `engine.tokenize_timeout_s`           | `2.0`   | Elapsed-time deadline for an exact token count.                                             | Positive                                      |
| `engine.chars_per_token`              | `3.8`   | Characters per token for the fallback estimate.                                             | Positive                                      |
| `engine.connect_timeout_s`            | `10.0`  | TCP connect deadline for engine requests.                                                   | Positive                                      |
| `engine.pool_timeout_s`               | `5.0`   | Maximum wait for a connection from the data or control connection pool.                     | Positive                                      |
| `engine.health_timeout_s`             | `5.0`   | HTTP I/O timeout for preflight, breaker, readmission, and residency requests, except SGLang role switches. | Positive                                      |

### Request and prefill deadlines

Set `serving.request_timeout_s` from the longest output the service supports and the client's own deadline. Set `serving.prefill_timeout_s` from the measured prefill time of the longest admitted inputs under the supported load. `narwhal-profile --observation-timeout-s` sets the HTTP timeout of profiling probes.

A prefill, tokenization, or health call ends at the first of its phase, connection, or pool timeouts to expire.

### First-token deadline and calibration

The `engine.first_token_timeout_s` window runs from before the decode HTTP stream opens to the first generated token. On SGLang, whose prefill and decode legs run at once, it runs from the prefill leg's response instead, so time in the prefill engine's queue does not count against it, as on vLLM and TensorRT-LLM. `calibrate` times the same window.

The budget for each inference probe leg, prefill and decode, is the larger of `engine.first_token_timeout_s` and `engine.health_timeout_s`.

Configure the first-token deadline:

1. Run [first-token deadline calibration](../deploy/06-Profile-and-Preflight.md#calibrating-the-first-token-deadline).
2. Set `engine.first_token_timeout_s` above the candidate it prints.
3. Set `engine.first_token_calibration_path` to its artifact.

The calibration artifact binds each engine to the same process generation as its [saved profiles](../telemetry/02-Profiles.md#validating-the-engine-cost-model).

Preflight and router startup respond to these conditions:

| Condition                                             | Artifact     | Preflight and router startup |
| ----------------------------------------------------- | ------------ | ---------------------------- |
| `engine.first_token_calibration_path` is empty        |              | Log a warning                |
| An engine relaunched with the same process generation |              | Label the engine `reused`    |
| An engine's process generation changed                | Stale        | Fail                         |
| An engine relaunched during calibration               | Insufficient | Fail                         |

### Decode stream gaps

Set `engine.decode_read_timeout_s` from measured inter-chunk gaps and the service's failure budget. [Decode timeouts](../http-api/03-Backend-and-Failures.md#decode-timeouts) gives the client outcome of a positive limit and of `0`.

Disable the gap limit:

```json
{
  "engine": {
    "decode_read_timeout_s": 0
  }
}
```

### Token counting

The router counts a request's input tokens this way:

| Input                                                                                    | Token count                                                     |
| ---------------------------------------------------------------------------------------- | --------------------------------------------------------------- |
| Completion prompt that is a nonempty, flat list of nonnegative integer token IDs         | Local array length                                              |
| Text or chat input, with `engine.tokenize` set to `true` and a dialect exact-count route | Exact count from that route, within `engine.tokenize_timeout_s` |
| Other text or chat input                                                                 | Estimate from `engine.chars_per_token`                          |

When the exact-count call fails, the client receives the engine error before placement.

Measure `engine.chars_per_token` for the served tokenizer and for every dialect that uses the estimate.

### Connection, pool, and health timeouts

Set `engine.connect_timeout_s` from the connection setup latency you measure under the intended load, `engine.pool_timeout_s` from pool waits, and `engine.health_timeout_s` from health and identity request latency.

These timeouts decide a probe's outcome:

| Probe                     | Condition                                                                              | Outcome      |
| ------------------------- | -------------------------------------------------------------------------------------- | ------------ |
| Health or inference probe | Waits longer than `engine.pool_timeout_s` for a control connection                     | Inconclusive |
| Health probe              | Times out within 1.5 times `engine.health_timeout_s` of getting its control connection | Failed       |
| Health probe              | Times out later than that                                                              | Inconclusive |

An inconclusive probe has this effect for each caller:

| Caller                         | Inconclusive probe                      |
| ------------------------------ | --------------------------------------- |
| Breaker verification           | Engine keeps its current health verdict |
| Liveness probe                 | Engine keeps its current health verdict |
| Preflight reach                | Failed `/health` check                  |
| Readmission probe              | Engine stays ejected                    |
| Readmission or join validation | Failed `/health` check                  |


## Role control

| Field                                       | Default | Meaning                                                                                              | Values                               |
| ------------------------------------------- | ------- | ---------------------------------------------------------------------------------------------------- | ------------------------------------ |
| `controller.advisory`                       | `false` | Holds current roles and records proposed role splits with reasons.                                   |                                      |
| `controller.monitor_interval_s`             | `1.0`   | Delay between engine monitoring passes and between residency refreshes.                              | Positive                             |
| `controller.monitor_failure_limit`          | `5`     | Consecutive engine monitoring passes with a stage failure before degraded state stops new admission. | At least 1                           |
| `controller.min_prefill`                    | `1`     | Minimum live prefill engines that role-controller moves preserve.                                    | At least 1                           |
| `controller.min_decode`                     | `1`     | Minimum live decode engines that role-controller moves preserve.                                     | At least 1                           |
| `controller.thresholds.expand`              | `1.0`   | SLO-relative pool load that starts reactive expansion.                                               | Positive                             |
| `controller.thresholds.shrink`              | `0.5`   | Maximum projected source load for ordinary consolidation.                                            | Zero or greater, lower than `expand` |
| `controller.thresholds.cooldown_s`          | `10.0`  | Minimum time between prefill-to-decode moves.                                                        | Zero or greater                      |
| `controller.thresholds.sustained_intervals` | `3`     | Confirmations required for moves that need them.                                                     | At least 1                           |
| `controller.thresholds.dwell_s`             | `0.0`   | Minimum time an engine stays in a new role.                                                          | Zero or greater                      |
| `controller.thresholds.panic_ratio`         | `0.0`   | Multiple of `expand` for the prefill-to-decode cooldown bypass.                                      | `0` for off, or at least 1           |
| `controller.thresholds.flip_resident_guard` | `0`     | Maximum resident decode streams allowed on a decode-to-prefill donor.                                | `0` disables the guard               |
| `controller.flip_history`                   | `1000`  | Maximum role-change records the router retains and exposes in `/narwhal/state`.                      | At least 1                           |

### Load definitions

Prefill load is:

```text
predicted prefill work / TTFT target
```

Decode load is:

```text
max(0, observed token interval - corrected idle floor) / remaining TPOT budget
```

| Term                                          | Meaning                                                                                                                                                       |
| --------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Observed token interval                       | The engine's average time between tokens. If no tokens completed during the monitoring interval, it uses the time since the last token on an active stream. Each gap, closed or open, has `decode_prefill_slowdown` times its overlap with the priced spans of the engine's [borrowed prefill legs](#prefill-legs-on-decode-engines) subtracted, down to `0`. A leg's priced span starts when the leg is placed or when the last span of a leg still in prefill on the engine ends, and lasts the leg's profiled prefill time. When a leg leaves prefill, its span ends, and the queued spans after it start again from that moment, or from the end of the earlier spans of legs still in prefill. |
| Corrected idle floor                          | The profile's [zero-contention decode interval](../telemetry/02-Profiles.md#profile-fields) times the decode correction                                       |
| Remaining time per output token (TPOT) budget | TPOT target minus the corrected idle floor                                                                                                                    |
| Predicted prefill work                        | The profiled prefill time of the engine's resident requests. A request whose decode leg [waits inside an engine for a seat](#decode-admission-check) adds none. |
| Decode correction                             | The engine's ratio of live to profiled decode latency, bounded by `controller.reactive.decode_correction_min` and `controller.reactive.decode_correction_max`. The profile prices the legs that have produced a decode token. It updates only from monitoring intervals in which the engine ran no prefill. |

When the corrected idle floor reaches the TPOT target, decode load is the raw interval-to-target ratio.

A load of `1.0` means the phase has reached its target.

A pool's load is the mean load of the live engines that hold its role or resident work of its phase. A decode-role engine whose resident prefill legs are all borrowed adds its prefill load to the prefill pool's total but does not count as a prefill engine, unless no other engine is in the prefill pool.

Controller decision details call load "pressure", as in the `mixed_pressure` eligibility rule and the `source_pressure_safe` flag.

### Role floors

In a fleet of two or more engines, `controller.min_prefill` plus `controller.min_decode` is at most the engine count, and the router refuses a [removal](../http-api/08-Engine-Membership.md#delete-narwhalenginesiid) that would leave fewer engines. A one-engine fleet has both floors at `1`. Every role change keeps at least `controller.min_prefill` prefill engines and `controller.min_decode` decode engines. When pins, drains, quarantine, or health ejections leave too few movable engines for a floor, Narwhal reports a floor breach.

Engine monitoring repairs a shortfall one engine per pass:

- When live decode engines drop below `controller.min_decode`, engine monitoring moves an eligible prefill engine to decode while prefill stays at or above `controller.min_prefill`.
- When live prefill engines drop below `controller.min_prefill`, it moves an eligible decode engine to prefill while decode stays at or above `controller.min_decode`.

Floor recoveries skip some move timers:

| Recovery      | Cooldown | Per-engine dwell |
| ------------- | -------- | ---------------- |
| Decode floor  | Skipped  | Applied          |
| Prefill floor | Skipped  | Skipped          |

A joined engine's dwell starts when it joins, so decode floor recovery waits `controller.thresholds.dwell_s` before it moves that engine.

Both floor recoveries:

- honor pins, availability, floor limits, and advisory mode
- add each applied move to the role-change records that `controller.flip_history` caps

### Resident work during role changes

A decode-to-prefill move requires:

- the new split and resident decode batches inside the profile's decode domain, counting each engine's seated decode legs
- KV capacity for the resident work

### Advisory rollout

With `controller.advisory` set to `true`, the role controller keeps the live split and records each move it would have made. Run the router in this mode on representative live traffic before you allow role changes in production.

```json
{
  "controller": {
    "advisory": true
  }
}
```

The request journal records each proposal as a `controller_decision` event with its prefill and decode counts, caller, reason, and result `advisory`. `/narwhal/state` reports the latest decision, and Prometheus exposes it as `narwhal_controller_last_decision` and `narwhal_controller_proposed_engines`, with `narwhal_controller_decisions_total` counting decisions by caller and result.

### Adjacent-split decisions

An adjacent split differs from the current split by one engine moved between prefill and decode.

The worst projected SLO ratio of a split is the largest of its projected TTFT, TPOT, and decode queueing ratios.

| Move              | Projected source load                                         |
| ----------------- | ------------------------------------------------------------- |
| Prefill-to-decode | The candidate's projected TTFT ratio                          |
| Decode-to-prefill | The larger of the candidate's TPOT and decode queueing ratios |

The decode queueing ratio projects the slots of the [decode admission check](#decode-admission-check) onto the split's decode engines:

```text
max over requests waiting for a decode slot or a seat and requests in prefill before their decode leg is placed:
  slot wait / (slo.ttft_s - time since arrival - time until the request reaches decode)
```

The split's slot count is its decode engine count times the live mean slot count per decode engine.

A request at or past its TTFT deadline when it reaches decode contributes zero.

The ratio is at least the measured [handoff delay](../telemetry/01-Journal.md#admission-price) times the current decode engine count, divided by the split's decode engine count and by `slo.ttft_s`.

Adjacent-split decisions use these spans:

| Span              | Length                                                                                                                   | Default |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------ | :-----: |
| Window            | `controller.reactive.window_s`                                                                                           |  120 s  |
| Settled run       | `controller.reactive.evidence_span_s`                                                                                    |  60 s   |
| Confirmation span | `controller.reactive.step_s` times max(`controller.reactive.confirmations`, `controller.thresholds.sustained_intervals`) |  15 s   |
| Reversal lookback | `controller.reactive.window_s` plus `controller.reactive.evidence_span_s`                                                |  180 s  |

Each scored decision records in `eligibility_rule` the first of these rules that matches:

1. `projected_ttft_recovery`
2. `early_decode_recovery`
3. `mixed_pressure`
4. `settled_departure`
5. `steady_demand`
6. `source_shrink`

Ordinary consolidation, the `source_shrink` rule, requires both:

- projected source load at or below `controller.thresholds.shrink`
- reduction in the worst projected SLO ratio of at least `controller.reactive.movement_margin`

If prefill demand spikes, engines can move from decode to prefill under `source_shrink` even if decode load is higher than usual (up to `controller.thresholds.expand`). This requires:

- projected prefill load exceeds `controller.thresholds.expand` during the window or confirmation span
- no departure toward prefill is open
- no first-token timeouts have occurred within the [arrival-evidence window](#evidence-gating-for-decode-to-prefill-consolidation)

Triggering this move cancels any pending moves to decode.

The `mixed_pressure` rule moves one engine when all of these hold:

- projected source load is above `controller.thresholds.shrink` on window demand, or, for a move to decode, above `controller.thresholds.shrink` and at or below `controller.thresholds.expand` on confirmation-span demand
- for a move to prefill, the [prefill recovery ratio](../http-api/06-SLO-and-Demand.md#prefill-recovery-ratio) is at or above `controller.thresholds.expand`
- for a move to decode, the current split's projected decode load on window or confirmation-span demand is at or above `controller.thresholds.expand` and no departure is open
- every engine has a profile
- the move improves the worst projected SLO ratio by more than zero and by at least `controller.reactive.movement_margin`

The settled run is the time the current split has held without a better adjacent split. It restarts when any of these happens:

- the role controller attempts a move
- an evaluation stops before scoring splits
- for `controller.reactive.step_s`, an adjacent split improves the worst projected SLO ratio by at least `controller.reactive.movement_margin` on window or confirmation-span demand

A departure reverses when all of these hold as it opens:

- the role controller applied at least one [adjacent-split move](../http-api/05-Live-State.md#role-change-history) within the preceding reversal lookback
- each of those moves went opposite the departure's direction
- the latest of those moves is at least `controller.reactive.evidence_span_s` old

Departures need these settled runs:

| Departure | Settled-run length                                                | Default |
| --------- | ----------------------------------------------------------------- | :-----: |
| Reversing | `controller.reactive.evidence_span_s` minus the confirmation span |  45 s   |
| Other     | `controller.reactive.evidence_span_s`                             |  60 s   |

The role controller opens a departure when all of these hold:

- the current settled run is at least the departure's settled-run length
- confirmation-span demand for either phase differs from window demand by more than `controller.reactive.demand_rise_tolerance` times the larger estimate
- on confirmation-span demand, an adjacent split improves the worst projected SLO ratio by at least `controller.reactive.movement_margin`

The `settled_departure` rule moves one engine toward that split when both hold on confirmation-span demand:

- projected source load at or below `controller.thresholds.shrink`
- reduction in the worst projected SLO ratio of at least `controller.reactive.movement_margin`

After its first move, a departure leads until either of these has held for `controller.reactive.step_s`:

- on confirmation-span demand, the best adjacent split lies opposite the departure's direction and improves the worst projected SLO ratio by at least `controller.reactive.movement_margin`
- confirmation-span demand for each phase is within `controller.reactive.demand_rise_tolerance` times the larger estimate of window demand

The departure's later moves use this demand and rule:

| Departure | Later move                                                                               | Demand                   | Rule                |
| --------- | ---------------------------------------------------------------------------------------- | ------------------------ | ------------------- |
| Reversing | From the first move until the lead ends                                                  | Confirmation-span demand | `source_shrink`     |
| Other     | From `controller.reactive.evidence_span_s` after the departure opens until the lead ends | Confirmation-span demand | `source_shrink`     |
| Any       | Every other later move                                                                   | Window demand            | First matching rule |

When `mixed_pressure` applies to the departure's split on window demand, that split keeps window demand and the `mixed_pressure` rule.

A departure closes at the first of these:

- `controller.reactive.window_s` passes after the departure opens
- before the first move, the best adjacent split on confirmation-span demand lies in the other direction
- before the first move, the best adjacent split on confirmation-span demand improves the worst projected SLO ratio by less than `controller.reactive.movement_margin`
- after the first move, the role controller applies a window-demand move in the departure's direction
- the role controller applies a prefill surge move

After its first move, a departure blocks moves in the opposite direction until it closes, except for prefill surge moves.

Demand is steady when both hold:

- for the last `controller.reactive.evidence_span_s`, confirmation-span demand and window demand for each phase differ by at most `controller.reactive.demand_rise_tolerance` times the larger estimate
- the arrival-evidence window is closed

The `steady_demand` rule moves one engine under steady demand when both hold:

- projected source load above `controller.thresholds.shrink` and at or below `controller.thresholds.expand`
- reduction in the worst projected SLO ratio of at least `controller.reactive.movement_margin`

Projected-TTFT recovery evaluations leave the settled run, `steady_demand_s`, and an open departure unchanged.

With `controller.reactive.decode_recovery` set to `true`, a request that admission refuses for its decode slot wait schedules an early decode recovery evaluation ahead of the next regular one. A refusal schedules an evaluation only while `controller.thresholds.cooldown_s` has elapsed since the last move to decode or the cooldown bypass is armed, and not while every live unpinned prefill engine changed role within the last `controller.thresholds.dwell_s`. Refusals share one evaluation, and early decode recovery evaluations start at least `controller.reactive.step_s` apart. A regular evaluation and a pending projected-TTFT recovery evaluation run first, and the early decode recovery evaluation runs at the next wake. When the evaluation starts, the role controller checks the cooldown and dwell conditions again and confirms that the latest slot-wait refusal came within the last `controller.reactive.step_s`. If either check fails, the controller drops the evaluation.

The early decode recovery evaluation scores only the split with one more decode engine, on window demand. It moves the engine with one confirmation when all of these hold:

- every engine has a profile
- the larger of the candidate's TPOT and decode queueing ratios is below the current split's
- the candidate's projected TTFT ratio is at or below `controller.thresholds.shrink`, or it is above `controller.thresholds.shrink`, no departure is open, and the move lowers the worst projected SLO ratio by more than zero
- decode profiles cover the candidate's work
- the role floors hold, and no departure toward prefill holds the reverse move
- no engine moved to prefill within the last confirmation span

Pins, `controller.thresholds.cooldown_s`, and `controller.thresholds.dwell_s` apply to the move.

For one confirmation span after an early decode recovery move, a `source_shrink` move to prefill holds, unless it is the move for a prefill demand spike described for `source_shrink` above. Moves to prefill under other rules, including projected-TTFT recovery, proceed.

An early decode recovery evaluation leaves `steady_demand_s`, an open departure and the confirmation sequence of another proposed split as they are. A held evaluation also leaves the settled run, the confirmation sequence and an approved move to decode as they are.

A standby router or a lifecycle hold pauses role control and restarts the settled run and `steady_demand_s`.

One confirmation is enough in three cases:

- the move comes from a projected-TTFT recovery or early decode recovery evaluation
- the eligibility rule is `settled_departure`
- all of these hold:
  - [demand](../http-api/06-SLO-and-Demand.md#demand-completeness) is complete
  - the eligibility rule is `source_shrink`
  - the projected source load is at or below `controller.thresholds.shrink`
  - the destination phase's current SLO ratio meets or exceeds `controller.thresholds.expand`, on window or confirmation-span demand for a move to decode

Every other move needs this many confirmations:

```text
max(
  controller.reactive.confirmations,
  controller.thresholds.sustained_intervals
)
```

Any of these resets the confirmation sequence:

- a change in the proposed split
- a change in demand completeness
- a failed eligibility check

A change in the eligibility rule keeps the count. The move then needs the confirmations of its latest rule.

Prefill-to-decode moves require:

- projected prefill load at or below `controller.thresholds.shrink`, or at or below `controller.thresholds.expand` under `steady_demand`, on both window demand and confirmation-span demand
- an elapsed `controller.thresholds.cooldown_s`, or an armed cooldown bypass

The cooldown bypass arms after `controller.thresholds.sustained_intervals` consecutive passes with both:

- decode load at or above `controller.thresholds.panic_ratio` times `controller.thresholds.expand`
- prefill load at or below `controller.thresholds.shrink`

### Evidence gating for decode-to-prefill consolidation

Decode-to-prefill consolidation waits for the arrival-evidence window to close. The window closes when either of these holds:

- `controller.reactive.evidence_span_s` has elapsed with at least `controller.reactive.evidence_min_arrivals` samples
- `controller.reactive.evidence_max_span_s` has elapsed under sparse traffic

With enough samples in the short horizon of `controller.reactive.evidence_span_s`, consolidation pauses when:

```text
short_horizon_demand > long_horizon_demand * (1 + controller.reactive.demand_rise_tolerance)
```

A first-token timeout, a move to decode, or a decode floor repair resets the arrival-evidence window.

If projected prefill load exceeds `controller.thresholds.shrink`, moving an engine from decode to prefill bypasses the short-horizon pause and ignores arrival-evidence resets caused by prefill-to-decode moves. It is still blocked if the window was reset by a first-token timeout. When bypassed, `evidence_blocked_gate` reports which check was skipped.

The `source_shrink` and `settled_departure` rules move engines toward decode while the window is open.

The `steady_demand` rule requires a closed arrival-evidence window for moves in either direction.

Live state and metrics expose the short and long demand estimates, the arrival-evidence window state, and the gate blocking movement.

### Reactive-controller parameters

| Field                                               | Default | Meaning                                                                                                                                                                                                                                                                                                                 | Values                                                   |
| --------------------------------------------------- | :-----: | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------- |
| `controller.reactive.window_s`                      | `120.0` | Demand-estimation window, the maximum time a departure stays open, and part of the reversal lookback.                                                                                                                                                                                                                   | Positive                                                 |
| `controller.reactive.confirmations`                 |   `2`   | Required consecutive identical adjacent proposals for moves that need confirmation, and a factor of the confirmation span.                                                                                                                                                                                              | At least 1                                               |
| `controller.reactive.utilization`                   |  `0.8`  | Fraction of each engine treated as usable capacity.                                                                                                                                                                                                                                                                     | Greater than 0, at most 1                                |
| `controller.reactive.min_arrivals`                  |  `10`   | Minimum arrival count required for a decision.                                                                                                                                                                                                                                                                          | At least 1                                               |
| `controller.reactive.demand_floor`                  |  `0.5`  | Minimum accepted demand signal.                                                                                                                                                                                                                                                                                         | Positive                                                 |
| `controller.reactive.movement_margin`               | `0.05`  | Required reduction in worst projected SLO ratio before movement.                                                                                                                                                                                                                                                        | `[0, 1)`                                                 |
| `controller.reactive.step_s`                        |  `5.0`  | Minimum interval between scheduled adjacent-split evaluations and the unit of the confirmation span.                                                                                                                                                                                                                    | Positive                                                 |
| `controller.reactive.evidence_span_s`               | `60.0`  | Minimum recent-arrival span for decode-to-prefill consolidation, steady-demand duration, settled-run length, part of the reversal lookback, the minimum age of the latest move a reversing departure reverses, and the departure age from which other leading departures price later moves on confirmation-span demand. | Positive, at most `evidence_max_span_s`                  |
| `controller.reactive.evidence_max_span_s`           | `120.0` | Maximum evidence duration under sparse traffic.                                                                                                                                                                                                                                                                         | Positive, at least `evidence_span_s`, at most `window_s` |
| `controller.reactive.evidence_min_arrivals`         |  `10`   | Minimum samples within the evidence span before decode-to-prefill consolidation.                                                                                                                                                                                                                                        | At least 1                                               |
| `controller.reactive.demand_rise_tolerance`         | `0.25`  | Maximum accepted short-horizon rise over long-horizon decode demand, and the fraction of the larger estimate within which two demand spans match.                                                                                                                                                                       | Zero or greater                                          |
| `controller.reactive.decode_correction_min`         |  `0.5`  | Lower bound on the live-to-profile decode correction.                                                                                                                                                                                                                                                                   | Positive                                                 |
| `controller.reactive.decode_correction_max`         |  `2.0`  | Upper bound on the live-to-profile decode correction.                                                                                                                                                                                                                                                                   | At least `decode_correction_min`                         |
| `controller.reactive.decode_correction_alpha`       |  `0.2`  | Fraction of each qualifying observation window applied to the correction.                                                                                                                                                                                                                                               | `(0, 1]`                                                 |
| `controller.reactive.decode_correction_min_samples` |   `8`   | Required decode gaps before a window updates the correction.                                                                                                                                                                                                                                                            | At least 1                                               |
| `controller.reactive.decode_recovery`               | `false` | Schedules an early decode recovery evaluation on decode slot-wait refusals, as [adjacent-split decisions](#adjacent-split-decisions) describe.                                                                                                                                                                          |                                                          |
