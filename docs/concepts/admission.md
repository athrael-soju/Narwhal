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
| Predictive admission | HTTP 429 `server_overloaded_error` or HTTP 400 `invalid_request_error` | `refused`, the cause | [Projected TTFT](../troubleshooting/requests.md#http-429-with-a-projected-ttft) |
| Request deadline | HTTP 504 `request_expired` | `expired`, `deadline` | [HTTP 504](../troubleshooting/requests.md#http-504) |

## Waiting and retrying

Before dispatch, a request may wait for an admission seat and then a prefill seat. `serving.queue_capacity` enables these queues, and both waits share `serving.queue_timeout_s`.

After an engine attempt fails, the router checks the [retry conditions](#retries) and shared [retry budget](#retry-budget). It spends a credit when it dispatches the next attempt. The client may resubmit a request the router refused before dispatch.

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
- The request waits longer than `serving.queue_timeout_s`. The router returns HTTP 504 with `queue_expired`. That same time limit also applies while waiting for a prefill seat, except the error type is `expired` instead of `queue_expired`.
- The request reaches its deadline.
- In `predictive` mode, the request fails an admission check while it waits. The router refuses the request.

## Predictive admission

`serving.admission` selects the mode. In `predictive` mode, the router refuses requests projected to miss the SLO. `open` disables that predictive refusal; queue and capacity limits still apply. The router checks a request while it waits for an admission seat or a prefill seat, and again after the scheduler chooses a prefill engine, before prefill starts.

### TTFT check

The router projects the time to first token of the request on the chosen prefill engine:

```text
projected TTFT = time since arrival + max(prefill price, decode wait) + mean handoff delay of the decode engines
```

When the prefill engine serves a request alone, the router projects TTFT as the time since arrival plus the prefill price. See [Sequential connectors](kv-handoff.md#sequential-connectors).

Prefill price and decode wait use the same projection as [Placement](placement.md#projected-first-token). The router measures handoff delay from the end of prefill to the first decoded token, excluding three cases from the mean:

- Handoffs where the decode engine ran lent prefill for other requests. The decode wait already accounts for that prefill, and the engine can transfer KV while it runs.
- Handoffs on a leg with a projected slot wait whose first token arrives past the calibrated [first-token limit](kv-handoff.md#first-token-limit). The decode checks account for that slot wait separately.
- An engine's first handoff after joining the fleet or switching to decode, plus any overlapping handoffs, because that first transfer can take several seconds longer than steady-state handoffs.

The router refuses the request when the projection exceeds the budget:

```text
budget = slo.ttft_s * (1 + serving.admission_margin)
```

The router records one of three refusal causes:

- **`prompt`**: The prompt is too long for the TTFT budget on every live prefill engine, at each engine's [corrected prefill price](placement.md#prefill-correction).
- **`queue`**: The prompt fits, and the work ahead of it does not.
- **`aggregate_unpriced`**: No engine has the prefill role, and every candidate carries decode work. The profile has no prefill price for an engine in that state.

### Decode checks

The router then projects when each resident decode stream ends and when each request in prefill will need a decode slot. With SGLang, the scheduler skips decode engines with a [stale handoff path](kv-handoff.md#stale-handoff-paths) from the chosen prefill engine while one with a fresh path remains. The router leaves those engines out of the projection.

The router excludes requests that the prefill engine serves alone from this projection and skips decode checks for them. It also skips these checks if any decode engine in the projection lacks a request limit in its profile. Otherwise, the router can refuse a request for three causes:

- **`slot_wait`**: Every decode slot is taken when the prefill ends, and the wait for a slot moves the projected TTFT past the budget. The router adds a headroom to the wait. The headroom is the 99th percentile of how late first tokens arrived after such waits in the last 60 s, once 16 samples exist, and at most half of `slo.ttft_s`.
- **`kv_capacity`**: The KV tokens of the streams that would run at the same time as the request exceed the decode token limits of the engines.
- **`tpot`**: No decode engine would keep its streams within `slo.tpot_s` with the request when the request starts to decode, although an idle engine would.

A `slot_wait` refusal is also a signal for the role controller. See [Role control](role-control.md#decode-slot-wait).

On a sequential connector, when admission expects a request to wait for a decode slot, the router extends the decode leg's first-token limit to cover that wait up to the request's TTFT deadline. See [First token limit](kv-handoff.md#first-token-limit).

### Refusal response

For temporary refusals, the router returns HTTP 429 (`server_overloaded_error`). The error message of a `queue` or `prompt` refusal gives the projected time and the budget. Other messages say only that the engines are busy with decode work. To see which check failed, read `reason` in the journal row. For `queue` refusals, the router sets `retry-after` to the number of seconds over budget, rounded up to at least 1. For all other 429 refusals, the router sets `retry-after: 1`.

If a prompt is too long to fit within the TTFT budget on any engine in the fleet, the router returns HTTP 400 (`invalid_request_error`). Shorten the prompt or raise `slo.ttft_s`.

Each request's journal row records the terms of the projection in `admission_price`.

## Request deadline

Each request has `serving.request_timeout_s` from its arrival. Every wait and every engine call of the request ends at that deadline. A request that reaches it before any output gets HTTP 504 with `request_expired`.

## Retries

An attempt is one prefill leg and one decode leg, or one call when the prefill engine serves the request alone. When an attempt fails, the router runs another one when all of these are true:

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

On a retry, the router places each leg of the attempt again and skips engines involved in earlier failures:

- **Leg failure:** skip that engine for the same leg.
- **Unreachable engine or dropped connection:** skip that engine for both legs.
- **Decode failure after connecting, before any output:** also skip that attempt's prefill engine for prefill.

If no engine is left for a leg, the router returns HTTP 503 `backend_unavailable`.

In `predictive` mode, the router skips the TTFT check on a retry and runs only the decode checks. When the prefill engine serves the request alone, the router skips the decode checks on a retry as well. Any seat-wait extension on the retry still caps at the request's original TTFT deadline. If the retry starts its decode leg after that deadline, the router enforces only the calibrated limit.

### Retry budget

All requests draw from a shared retry pool capped at `serving.retry_budget`. Each dispatched retry spends one credit. When output starts streaming or a buffered response completes, the router replenishes the pool once for that request by `serving.retry_replenish` credits, up to the cap. If failures drain the pool, the next retryable request fails with `shared_budget`.

Each failed attempt adds an entry to `attempt_failures` in the journal row of its request. `retry_reason` in the entry is `allowed` or the condition that stopped the retry: `not_dispatched`, `output_started`, `attempt_limit`, `non_transient`, `original_deadline` or `shared_budget`.

## What the operator observes

- `admission` in `GET /narwhal/state` reports the seats in use, the limit, the queue length and the counts of rejected and refused requests. `serving` reports the attempts, the retry credits and the denied retries. `outcome_reasons` counts each reason. See [State route](../reference/http-api/state.md).
- For the metrics of refusals, outcomes and queue waits, see [Traffic metrics](../reference/telemetry/traffic-metrics.md).
- For the steps that follow a 429 or a 503, see [Requests and latency](../troubleshooting/requests.md). For a failure that ended without a retry, see [Failed attempts are not retried](../troubleshooting/requests.md#failed-attempts-are-not-retried).
