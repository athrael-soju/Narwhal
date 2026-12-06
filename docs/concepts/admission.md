---
description: How the router admits, queues, refuses and retries completion requests.
type: concept
---

# Admission and retries

The router decides whether to accept a completion request before it sends any work to an engine. It can accept the request, queue it until capacity frees up, or reject it so the client can back off. If an engine fails after that, the router can retry the request on other engines.

[Serving](../reference/configuration/serving.md) lists the settings, and [Completion routes](../reference/http-api/completions.md) lists the status codes and error bodies.

## Order of the checks

Every request goes through these checks from top to bottom. The first one that fails ends the request.

| Check | Response | Journal `terminal` and `reason` | Troubleshooting |
| --- | --- | --- | --- |
| In-flight limit at ingress | HTTP 429 `server_overloaded_error` | `rejected`, `inflight_limit` | [In-flight limit](../troubleshooting/requests.md#http-429-with-router-in-flight-limit-reached) |
| Router saturation | HTTP 429 `server_overloaded_error` | `rejected`, `saturated` | [Saturation](../troubleshooting/requests.md#http-429-with-router-saturated) |
| Router readiness | HTTP 503 | `rejected`, `not_ready` | [Router not ready](../troubleshooting/requests.md#http-503-with-router-is-not-ready) |
| Admission seat | HTTP 429 `server_overloaded_error` or HTTP 504 `queue_expired` | `rejected`, `inflight_limit` or `expired`, `queue_timeout` | [In-flight limit](../troubleshooting/requests.md#http-429-with-router-in-flight-limit-reached), [HTTP 504](../troubleshooting/requests.md#http-504) |
| Predictive admission | HTTP 429 `server_overloaded_error` | `refused`, the cause | [Projected TTFT](../troubleshooting/requests.md#http-429-with-a-projected-ttft) |
| Request deadline | HTTP 504 `request_expired` | `expired`, `deadline` | [HTTP 504](../troubleshooting/requests.md#http-504) |

## In-flight limit

`narwhal-serve --max-concurrent` caps how many requests the router works on at once. Without the option, the cap is `serving.max_connections`. Each accepted request takes one admission seat and keeps it until it ends.

`serving.queue_capacity` adds room for requests to wait for a seat. Once the seats and the queue are both full, the router rejects new requests with HTTP 429 as they arrive.

## Saturation

A router that is short of CPU delays every request it handles, so it stops accepting new ones. It watches two values:

- The lag of its event loop, measured every 50 ms.
- The median time it took to size a request over the last 2 s, once there are 8 samples.

The router is saturated when either value reaches a quarter of `slo.ttft_s`. The state route reports both values and the threshold as `admission.loop_lag_s`, `admission.sizing_delay_s` and `admission.saturation_threshold_s`.

## Admission queue

Set `serving.queue_capacity` above zero to let requests wait instead of being rejected when all seats are taken. Seats go to waiting requests in arrival order. A request that gets an admission seat may then wait again, for a [prefill seat](placement.md#seats).

A waiting request is dropped when:

- It has waited `serving.queue_timeout_s` in total across both queues. The client gets HTTP 504 `queue_expired`.
- It reaches its [deadline](#request-deadline).
- [Predictive admission](#predictive-admission) finds that it would miss its SLO. The client gets HTTP 429.

## Predictive admission

With `serving.admission` set to `predictive`, the router refuses a request that it expects to miss the SLO, rather than spending GPU time on it. With `open`, it skips this prediction, and only the limits above apply.

The router runs these checks while a request waits in a queue, and once more when the scheduler has picked a prefill engine, before prefill starts.

### TTFT check

The router predicts the time to first token by adding up the time the request has already spent and the time it still needs:

```text
projected TTFT = time since arrival + prefill price + handoff delay
```

- **Time since arrival** includes any time spent in a queue.
- **Prefill price** is how long the chosen engine needs to finish the prompts ahead of this one and then this one. See [Prefill price](placement.md#prefill-price).
- **Handoff delay** is the recent average time between the end of prefill and the first decoded token, across the decode engines.

An engine's first handoff after it joins the fleet or switches to decode can take several seconds. The router leaves that handoff, and any that overlap it, out of the average. Otherwise one slow start would make it refuse healthy traffic.

The request is refused if its projected TTFT is over budget:

```text
budget = slo.ttft_s * (1 + serving.admission_margin)
```

The journal records why:

| Cause | Meaning |
| --- | --- |
| `prompt` | The prompt is too long. Its prefill alone is over budget on every prefill engine, so waiting would not help. |
| `queue` | The prompt alone is within budget. The work ahead of it, the time it has already waited and the handoff delay push it over. |
| `aggregate_unpriced` | No engine has the prefill role and all of them are busy decoding. Profiles cannot predict prefill time on a busy decode engine. |

### Decode checks

A request that passes the TTFT check also needs room to decode. The router predicts when the running streams will finish and when the requests now in prefill will need a decode slot, then looks for a place for the new request. It refuses the request for one of these causes:

| Cause | Meaning |
| --- | --- |
| `slot_wait` | All decode slots will be taken when prefill ends, and waiting for one would push TTFT over budget. |
| `kv_capacity` | The streams that would run alongside the request need more KV tokens than the decode engines can hold. |
| `tpot` | Adding the request would push every decode engine past `slo.tpot_s`, although an idle engine could serve it. |

The router adds headroom to a predicted slot wait, because first tokens can arrive later than predicted. The headroom is the 99th percentile of how late first tokens arrived after such waits in the last 60 s. It applies once there are 16 samples and is capped at half of `slo.ttft_s`.

A `slot_wait` refusal also tells the role controller that the fleet may need more decode engines. See [Decode slot wait](role-control.md#decode-slot-wait).

These checks need a decode request limit in the profile of every decode engine. If one is missing, the router skips them.

### Refusal response

The client gets HTTP 429 with the type `server_overloaded_error`. The `retry-after` header depends on the cause:

- **`prompt`**: No header, because the same request would be refused again.
- **`queue`**: The number of seconds by which the request is over budget, not counting the time it has already waited. The value is rounded up and is at least 1.
- **Any other cause**: 1 second.

`admission_price` in the request's journal row shows each term of the projection.

## Request deadline

A request has `serving.request_timeout_s` from the moment it arrives, including queueing and retries. If the time runs out before any output, the client gets HTTP 504 `request_expired`.

## Retries

If prefill or decode fails on an engine, the router can run the request again on different engines. It retries only if:

- The failed attempt had reached an engine.
- The client has received no output yet. A streaming request cannot be retried after its first event.
- The request has made fewer than `serving.max_attempts` attempts.
- The failure looks temporary: a network error, a timeout, a protocol error, an expired KV handoff, or status 408, 429, 500, 502, 503 or 504 from the engine. A timeout in the router's own connection pool does not count.
- There is time left before the deadline, after the backoff.
- The [retry budget](#retry-budget) has a credit left.

The router waits a random time before attempt `n + 1`, up to this limit:

```text
limit = min(serving.retry_cap_s, serving.retry_base_s * 2 ^ (n - 1))
```

In `predictive` mode, a retry goes through the decode checks again but skips the TTFT check.

### Retry budget

The retry budget stops a failing fleet from being flooded with retries. All requests share one pool of up to `serving.retry_budget` credits, and each retry spends one. A request adds `serving.retry_replenish` credits back once, when its output starts streaming or its buffered response completes. When the pool is empty, failed requests are not retried.

The journal row of a request lists each failed attempt in `attempt_failures`. Its `retry_reason` is `allowed`, or the reason there was no retry: `not_dispatched`, `output_started`, `attempt_limit`, `non_transient`, `original_deadline` or `shared_budget`.

## What the operator observes

- [`GET /narwhal/state`](../reference/http-api/state.md): `admission` shows the seats in use, the limit, the queue length and the rejected and refused requests. `serving` shows attempts, retry credits and denied retries, and `outcome_reasons` counts each reason.
- [Traffic metrics](../reference/telemetry/traffic-metrics.md): refusals, outcomes and queue waits over time.
- [Requests and latency](../troubleshooting/requests.md): what to do about a 429 or 503, and why [failed attempts are not retried](../troubleshooting/requests.md#failed-attempts-are-not-retried).
