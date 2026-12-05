---
description: The in-flight limit, saturation, the admission queue, predictive refusal, the request deadline and the retry budget.
type: concept
---

# Admission and retries

The router checks a request in a fixed order before any engine works on it. A check can end the request, or make it wait for a seat. Once the router has sent an attempt to the engines and the attempt fails, a separate decision allows or denies a retry. For the settings, see [Serving](../reference/configuration/serving.md). For the status codes and error bodies, see [Completion routes](../reference/http-api/completions.md).

## Order of the checks

A request passes these checks in order. Each one can end the request with the response in the table. The last column links to the steps for that response.

| Check | Response | Journal `terminal` and `reason` | Troubleshooting |
| --- | --- | --- | --- |
| In-flight limit at ingress | HTTP 429 `server_overloaded_error` | `rejected`, `inflight_limit` | [In-flight limit](../troubleshooting/requests.md#http-429-with-router-in-flight-limit-reached) |
| Router saturation | HTTP 429 `server_overloaded_error` | `rejected`, `saturated` | [Saturation](../troubleshooting/requests.md#http-429-with-router-saturated) |
| Router readiness | HTTP 503 | `rejected`, `not_ready` | [Router not ready](../troubleshooting/requests.md#http-503-with-router-is-not-ready) |
| Admission seat | HTTP 429 `server_overloaded_error` or HTTP 504 `queue_expired` | `rejected`, `inflight_limit` or `expired`, `queue_timeout` | [In-flight limit](../troubleshooting/requests.md#http-429-with-router-in-flight-limit-reached), [HTTP 504](../troubleshooting/requests.md#http-504) |
| Predictive admission | HTTP 429 `server_overloaded_error` | `refused`, the cause | [Projected TTFT](../troubleshooting/requests.md#http-429-with-a-projected-ttft) |
| Request deadline | HTTP 504 `request_expired` | `expired`, `deadline` | [HTTP 504](../troubleshooting/requests.md#http-504) |

## Waiting and retrying

Waiting and retrying are separate, and each has its own limit:

- **Waiting** happens before an attempt runs. When `serving.queue_capacity` is above zero, a request waits for an admission seat in the [admission queue](#admission-queue) and then for a prefill seat. The two waits share one budget of `serving.queue_timeout_s`. Waiting does not count as a failed attempt or consume a retry credit.
- **Retrying** happens after an attempt that the router sent to an engine has failed. The [retry conditions](#retries) and the shared [retry budget](#retry-budget) decide whether another attempt runs.

A rejection or a refusal from the checks above is final for the router. No attempt was dispatched, so the router does not retry, and the client decides whether to send the request again.

## In-flight limit

The router admits at most a fixed number of requests at once. The limit is the `--max-concurrent` option of `narwhal-serve`, and `serving.max_connections` when the option is absent. Each admitted request holds one admission seat until the request ends.

The ingress counts every completion request in the router, admitted or queued. It rejects a new request when that count has reached the limit plus `serving.queue_capacity`.

## Saturation

The router measures the lag of its event loop every 50 ms. It also keeps the median time that requests took to size over the last 2 s, once it has 8 samples. The router is saturated when either value reaches a quarter of `slo.ttft_s`. A saturated router rejects new requests at ingress.

`admission.loop_lag_s`, `admission.sizing_delay_s` and `admission.saturation_threshold_s` in the state report the two values and the threshold.

## Admission queue

A request that finds no free admission seat waits in the admission queue when `serving.queue_capacity` is above zero. With a capacity of zero, the router rejects it at once.

The queue grants seats in arrival order. A request leaves the queue without a seat in these cases:

- The queue already has `serving.queue_capacity` requests when the request arrives. The router rejects the request.
- The request has waited `serving.queue_timeout_s`. The router returns HTTP 504 with `queue_expired`. The same budget covers the wait for a prefill seat.
- The request reaches its deadline.
- In `predictive` mode, the router refuses a request that fails the admission check when the scheduler selects a prefill engine.

## Predictive admission

`serving.admission` selects the mode. In `predictive` mode, the router refuses a request that it projects to miss the SLO. In `open` mode, the router makes no such refusal. The checks run when the scheduler picks the prefill engine, before the prefill starts.

### TTFT check

The router projects the time to first token of the request on the chosen prefill engine:

```text
projected TTFT = prefill price + time since arrival + mean handoff delay of the decode engines
```

The prefill price is the one from [Placement](placement.md). The handoff delay is the observed time from the end of prefill to the first decoded token. The router refuses the request when the projection exceeds the budget:

```text
budget = slo.ttft_s * (1 + serving.admission_margin)
```

The refusal records one of three causes:

- **`prompt`**: The prefill of this prompt alone exceeds the budget on every prefill engine. No wait changes that.
- **`queue`**: The prompt fits, and the work ahead of it does not.
- **`aggregate_unpriced`**: No engine has the prefill role, and every candidate carries decode work. The profile has no prefill price for an engine in that state.

### Decode checks

The router then projects the decode slots of the fleet: when each resident stream ends, and when each request in prefill will need a slot. The projection needs a decode request limit in the profile of every decode engine. Without one, the router skips these checks. The checks can refuse a request with three causes:

- **`slot_wait`**: Every decode slot is taken when the prefill ends, and the wait for a slot moves the projected TTFT past the budget. The router adds a headroom to the wait. The headroom is the 99th percentile of how late first tokens arrived after such waits in the last 60 s, once 16 samples exist, and at most half of `slo.ttft_s`.
- **`kv_capacity`**: The KV tokens of the streams that would run at the same time as the request exceed the decode token limits of the engines.
- **`tpot`**: No decode engine would keep its streams within `slo.tpot_s` with the request when the request starts to decode, although an idle engine would.

A `slot_wait` refusal is also a signal for the role controller. See [Role control](role-control.md#decode-slot-wait).

### Refusal response

A refusal returns HTTP 429 with the type `server_overloaded_error` and a message that states the price and the budget. A `queue` refusal sets `retry-after` to the seconds by which the placement price exceeds the budget, rounded up and at least 1. A `prompt` refusal sets no `retry-after`. The other causes set `retry-after: 1`.

Each request's journal row records the terms of the projection in `admission_price`.

## Request deadline

Each request has `serving.request_timeout_s` from its arrival. Every wait and every engine call of the request ends at that deadline. A request that reaches it before any output gets HTTP 504 with `request_expired`.

## Retries

An attempt is one prefill leg and one decode leg. When an attempt fails, the router runs another one when all of these are true:

- The router dispatched the attempt to an engine.
- No output of the request has reached the client. A streaming request cannot retry after its first relayed event.
- The request has made fewer than `serving.max_attempts` attempts.
- The failure is transient: a network error, a timeout, a protocol error, an engine status of 408, 429, 500, 502, 503 or 504, or an expired KV handoff. A timeout of the router's own connection pool is not transient.
- The backoff ends before the request deadline.
- The retry budget has a credit.

The backoff before attempt `n + 1` is a random time between zero and this bound:

```text
bound = min(serving.retry_cap_s, serving.retry_base_s * 2 ^ (n - 1))
```

The new attempt places both legs again and excludes the engines that failed. In `predictive` mode, a retry skips the TTFT check and keeps the decode checks.

### Retry budget

All requests share one pool of `serving.retry_budget` credits. Each retry spends one credit. The router replenishes the pool once per request by `serving.retry_replenish` credits, when streaming output begins or when a buffered response completes. The pool caps the available credits at `serving.retry_budget`. When many requests fail at once, the pool empties and the remaining failures end without a retry, which keeps retries from multiplying the load on a failing fleet.

Each failed attempt adds an entry to `attempt_failures` in the journal row of its request. `retry_reason` in the entry is `allowed` or the condition that stopped the retry: `not_dispatched`, `output_started`, `attempt_limit`, `non_transient`, `original_deadline` or `shared_budget`.

## What the operator observes

- `admission` in `GET /narwhal/state` reports the seats in use, the limit, the queue length and the counts of rejected and refused requests. `serving` reports the attempts, the retry credits and the denied retries. `outcome_reasons` counts each reason. See [State route](../reference/http-api/state.md).
- For the metrics of refusals, outcomes and queue waits, see [Traffic metrics](../reference/telemetry/traffic-metrics.md).
- For the steps that follow a 429 or a 503, see [Requests and latency](../troubleshooting/requests.md). For a failure that ended without a retry, see [Failed attempts are not retried](../troubleshooting/requests.md#failed-attempts-are-not-retried).
