---
description: How the router admits, queues, refuses and retries completion requests.
type: concept
---

# Admission and retries

The router runs these checks, in this order, before it sends a request to an engine:

| Check | Response | Journal `terminal` and `reason` | Troubleshooting |
| --- | --- | --- | --- |
| In-flight limit at ingress | HTTP 429 `server_overloaded_error` | `rejected`, `inflight_limit` | [In-flight limit](../troubleshooting/requests.md#http-429-with-router-in-flight-limit-reached) |
| Router saturation | HTTP 429 `server_overloaded_error` | `rejected`, `saturated` | [Saturation](../troubleshooting/requests.md#http-429-with-router-saturated) |
| Router readiness | HTTP 503 | `rejected`, `not_ready` | [Router not ready](../troubleshooting/requests.md#http-503-with-router-is-not-ready) |
| Admission seat | HTTP 429 `server_overloaded_error` or HTTP 504 `queue_expired` | `rejected`, `inflight_limit` or `expired`, `queue_timeout` | [In-flight limit](../troubleshooting/requests.md#http-429-with-router-in-flight-limit-reached), [HTTP 504](../troubleshooting/requests.md#http-504) |
| Predictive admission | HTTP 429 `server_overloaded_error` | `refused`, the cause | [Projected TTFT](../troubleshooting/requests.md#http-429-with-a-projected-ttft) |
| Request deadline | HTTP 504 `request_expired` | `expired`, `deadline` | [HTTP 504](../troubleshooting/requests.md#http-504) |

The settings are in [Serving](../reference/configuration/serving.md) and the error bodies in [Completion routes](../reference/http-api/completions.md).

## Limits and queueing

The router works on at most `--max-concurrent` requests at a time, or `serving.max_connections` if the flag isn't set. By default anything over that gets a 429. Set `serving.queue_capacity` to let that many more requests wait, first come, first served.

An admitted request may have to wait again for a [prefill seat](placement.md#seats). `serving.queue_timeout_s` covers both waits together, and a request that runs out of it gets a 504 with `queue_expired`.

The router also turns new requests away when it can't keep up itself: when its event loop lag, or the median time to size a request over the last 2 s (given at least 8 samples), reaches a quarter of `slo.ttft_s`. Both numbers are under `admission` in the state, as `loop_lag_s` and `sizing_delay_s`, next to `saturation_threshold_s`.

## Predictive admission

With `serving.admission: predictive`, the router refuses requests it expects to miss the SLO. It checks while a request is queued and again just before prefill. `open` turns this off and leaves only the limits above.

### TTFT check

The router estimates TTFT as the time since the request arrived, plus the [prefill price](placement.md#prefill-price), plus the average handoff delay of the decode engines (end of prefill to first decoded token). If that comes to more than `slo.ttft_s * (1 + serving.admission_margin)`, the request is refused.

The first handoff to an engine that just joined or just switched to decode can take several seconds, so it isn't counted in the average. Neither are handoffs that overlap it.

The journal gives the cause as `prompt` if the prompt's own prefill is over budget on every prefill engine, and `queue` if it isn't. `aggregate_unpriced` means there are no prefill engines and every engine is decoding, a case the profiles don't cover.

### Decode checks

The router then works out when running streams will finish and when requests still in prefill will need a decode slot, and refuses the request if:

- it would wait so long for a slot that it misses the TTFT budget (`slot_wait`)
- the streams running alongside it would need more KV than the decode engines have (`kv_capacity`)
- it would push every decode engine over `slo.tpot_s`, though an idle one could take it (`tpot`)

Slot waits are padded by the p99 of how late first tokens came after such waits over the last 60 s, up to half of `slo.ttft_s`. There is no padding until there are 16 samples. A `slot_wait` refusal can also make the role controller [move an engine to decode](role-control.md#decode-slot-wait).

All of this needs a decode request limit in every decode engine's profile. If one is missing, the decode checks are skipped.

### Refusal response

Refusals are 429s with the type `server_overloaded_error`. `retry-after` is 1, except for `queue`, where it is how far over budget the request was, ignoring the time it had already waited (rounded up, at least 1). `prompt` refusals don't set it, since the same prompt would be refused again. The numbers behind the decision are in `admission_price` in the journal.

## Request deadline

A request has `serving.request_timeout_s` from arrival, including queueing and retries. If it has produced nothing by then, it gets a 504 with `request_expired`.

## Retries

When an engine fails a request, the router can start over on other engines, up to `serving.max_attempts` attempts in total. It only does this for failures that look temporary: network and protocol errors, timeouts, expired KV handoffs, and 408, 429, 500, 502, 503 or 504 from the engine. A timeout in the router's own connection pool doesn't count. Once any output has gone to the client, there is no retry.

The backoff before attempt `n + 1` is random, between 0 and `min(serving.retry_cap_s, serving.retry_base_s * 2 ^ (n - 1))`. If it would run past the deadline, the request fails instead. Retries skip the TTFT check but not the decode checks.

### Retry budget

Retries draw on a pool of `serving.retry_budget` credits shared by all requests, one credit each. Every request that gets as far as producing output puts `serving.retry_replenish` back. When the pool is empty, failures go straight to the client.

`attempt_failures` in the journal lists each failed attempt. Its `retry_reason` is `allowed`, or why there was no retry: `not_dispatched`, `output_started`, `attempt_limit`, `non_transient`, `original_deadline` or `shared_budget`.

## Where to look

Current seats, queue length, refusals and retry credits are in [`GET /narwhal/state`](../reference/http-api/state.md), under `admission`, `serving` and `outcome_reasons`. The same over time is in the [traffic metrics](../reference/telemetry/traffic-metrics.md). If you're chasing a 429 or 503, start with [Requests and latency](../troubleshooting/requests.md).
