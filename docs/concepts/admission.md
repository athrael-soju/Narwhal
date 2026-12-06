---
description: Admission control, queueing, SLO-aware request rejection and retries in the Narwhal router.
type: concept
---

# Admission and retries

Admission control protects TTFT and TPOT when the fleet is overloaded. The router estimates the latency of each request before dispatch and rejects requests that would miss the SLO with HTTP 429. Rejected requests use no GPU time, and clients can retry them or send them to another fleet.

SLO-aware admission is enabled by default. Request queueing is disabled by default.

## Configure admission control

Set these fields under `spec.serving` in the fleet file:

| Field | Default | Description |
| --- | --- | --- |
| `admission` | `predictive` | `predictive` rejects requests that are expected to miss the SLO. `open` accepts requests regardless of expected latency. |
| `admissionMargin` | `0.0` | Fraction by which the estimated TTFT can exceed `slo.ttft_s`. |
| `maxConnections` | `768` | Maximum number of concurrent requests. |
| `queueCapacity` | `0` | Maximum number of requests waiting for admission. `0` disables the queue. |
| `queueTimeoutS` | `0.0` | Maximum queueing time in seconds. Required when the queue is enabled. |
| `requestTimeoutS` | `600.0` | Maximum total time for a request, including queueing and retries. |

The following example queues up to 64 requests for at most 2 seconds and accepts requests with an estimated TTFT up to 10% over the target:

```yaml
spec:
  serving:
    admission: predictive
    admissionMargin: "0.1"
    queueCapacity: 64
    queueTimeoutS: "2"
```

A larger queue absorbs longer bursts, but queueing time counts toward TTFT. In `predictive` mode, the router rejects a queued request as soon as its estimated TTFT exceeds the budget. Increase `admissionMargin` if the router rejects requests that the fleet could serve within your latency target.

For all fields and the equivalent router fleet file keys, see [Serving configuration](../reference/configuration/serving.md).

## Request flow

The router evaluates each request in the following order:

| Check | Response | Journal `terminal` and `reason` | Troubleshooting |
| --- | --- | --- | --- |
| In-flight limit at ingress | HTTP 429 `server_overloaded_error` | `rejected`, `inflight_limit` | [In-flight limit](../troubleshooting/requests.md#http-429-with-router-in-flight-limit-reached) |
| Router saturation | HTTP 429 `server_overloaded_error` | `rejected`, `saturated` | [Saturation](../troubleshooting/requests.md#http-429-with-router-saturated) |
| Router readiness | HTTP 503 | `rejected`, `not_ready` | [Router not ready](../troubleshooting/requests.md#http-503-with-router-is-not-ready) |
| Admission seat | HTTP 429 `server_overloaded_error` or HTTP 504 `queue_expired` | `rejected`, `inflight_limit` or `expired`, `queue_timeout` | [In-flight limit](../troubleshooting/requests.md#http-429-with-router-in-flight-limit-reached), [HTTP 504](../troubleshooting/requests.md#http-504) |
| Predictive admission | HTTP 429 `server_overloaded_error` | `refused`, the cause | [Projected TTFT](../troubleshooting/requests.md#http-429-with-a-projected-ttft) |
| Request deadline | HTTP 504 `request_expired` | `expired`, `deadline` | [HTTP 504](../troubleshooting/requests.md#http-504) |

The in-flight limit is the number of concurrent requests plus the queue capacity. `narwhal-serve --max-concurrent` can lower the number of concurrent requests for a single router.

The saturation check protects the router process. It rejects new requests when the event loop lag or the median request sizing time reaches 25% of `slo.ttft_s`. The router measures sizing time over the last 2 seconds and requires at least 8 samples.

Queued requests are admitted in first-in, first-out (FIFO) order. With queueing enabled, an admitted request can also wait for a [prefill engine with free capacity](placement.md#seats). `queueTimeoutS` limits the total time spent in both queues.

## SLO-aware admission

In `predictive` mode, the router checks TTFT first and decode capacity second. Both checks run while a request is queued and again before prefill starts.

### TTFT estimation

```text
estimated_ttft = elapsed_time + prefill_time + handoff_delay
ttft_budget    = slo.ttft_s * (1 + admission_margin)
```

- `elapsed_time`: Time since the request arrived, including queueing.
- `prefill_time`: Time for the selected engine to process its queued prompts and the new prompt, based on the engine's [profile](profiles.md). See [Prefill price](placement.md#prefill-price).
- `handoff_delay`: Average time from prefill completion to the first decoded token, measured across the decode engines.

The router rejects the request if `estimated_ttft` exceeds `ttft_budget`.

The handoff delay excludes warm-up. The first handoff to an engine that has just joined the fleet or switched to the decode role can take several seconds, so the router ignores that handoff and any that overlap it.

### Decode capacity

The router projects when active streams will finish and when requests in prefill will start decoding. It rejects the request if the decode engines cannot serve it within the SLO. The projection requires a decode request limit in the profile of every decode engine. Without it, the router skips this check.

When a request has to wait for a decode slot, the router adds a safety margin to the estimated wait. The margin is the p99 first-token delay beyond the estimate over the last 60 seconds, up to 50% of `slo.ttft_s`. It requires at least 16 samples.

### Rejection causes

| Cause | Description | `retry-after` |
| --- | --- | --- |
| `prompt` | The prompt is too long to prefill within the TTFT budget on any prefill engine. | Not set |
| `queue` | The prompt fits the TTFT budget, but the total estimated TTFT does not. | Seconds over budget, excluding elapsed time; at least 1 |
| `slot_wait` | The wait for a decode slot would exceed the TTFT budget. | 1 |
| `kv_capacity` | The decode engines do not have enough KV cache capacity. | 1 |
| `tpot` | The request would push every decode engine over `slo.tpot_s`. | 1 |
| `aggregate_unpriced` | No prefill engine is available and all other engines are decoding, so prefill time cannot be estimated. | 1 |

With `controller.reactive.decode_recovery` enabled, `slot_wait` rejections can trigger the role controller to [move a prefill engine to decode](role-control.md#decode-slot-wait).

## Retries

When an engine fails, the router retries the request on the remaining engines. The router retries a request only when all of the following conditions are met:

- The failure is transient: a network error, protocol error, timeout, expired KV handoff, or HTTP 408, 429, 500, 502, 503 or 504 from the engine. Timeouts in the router's connection pool are not retried.
- The failed attempt was dispatched to an engine, and no output has been sent to the client.
- The request has not reached `maxAttempts` (default `2`) or its deadline.
- The shared retry budget is not exhausted.

Retries use exponential backoff with full jitter. `retryBaseS` sets the initial upper bound (default 0.1 s), which doubles with each attempt up to `retryCapS` (default 1 s). Retried requests skip the TTFT check but not the decode capacity check.

### Retry budget

The retry budget prevents retries from overloading a degraded fleet. All requests share a budget of `retryBudget` retries (default `10`). Each retry consumes one credit, and each request that starts streaming or completes restores `retryReplenish` credits (default `0.1`). With the defaults, sustained retries are limited to about 10% of successful requests.

## Monitor admission control

| Metric | Description |
| --- | --- |
| `narwhal_refused_total` | Requests rejected by SLO-aware admission, by `cause`. |
| `narwhal_rejected_total` | Requests rejected by the in-flight limit, saturation or readiness checks, by `reason`. |
| `narwhal_expired_total` | Requests that exceeded the queue timeout or the request deadline, by `reason`. |
| `narwhal_queued` | Requests in the admission queue. |
| `narwhal_retry_attempts_total` | Retries after a failed attempt. |
| `narwhal_retry_denied_total` | Retries denied because the retry budget was exhausted. |

To investigate an individual request, find its row in the [request journal](../reference/files/journal.md). `admission_price` contains the components of the TTFT estimate, and `attempt_failures` lists each failed attempt with the reason it was or was not retried.

For recovery steps, see [Requests and latency](../troubleshooting/requests.md). For all metrics, see [Traffic metrics](../reference/telemetry/traffic-metrics.md).
