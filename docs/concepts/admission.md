---
description: How the router limits, queues, rejects and retries requests when the fleet is overloaded or an engine fails.
type: concept
---

# Admission and retries

When requests arrive faster than the fleet can serve them, prompts pile up on the prefill engines and TTFT grows for every client. To prevent this, the router estimates the TTFT of each request before sending it to an engine and returns HTTP 429 if the estimate is over the target. It does the same if the decode engines won't have room for the request by the time its prefill is done.

You can turn this off by setting `spec.serving.admission` to `open` instead of the default, `predictive`, for example to find out how much load the fleet can take. The concurrency limit below applies either way.

## Concurrency limit and queue

A router handles up to `maxConnections` requests at a time, 768 by default, and rejects any beyond that. If your traffic comes in bursts, add a queue so that requests over the limit wait for a while instead of failing right away:

```yaml
spec:
  serving:
    maxConnections: 768
    queueCapacity: 64
    queueTimeoutS: "2"
```

Time in the queue counts towards TTFT, so in `predictive` mode there is little point in a queue that takes longer to drain than your TTFT target: the router rejects a waiting request as soon as its estimate goes over.

With a queue configured, a request can also wait for a [free seat on a prefill engine](placement.md#seats) after it is admitted. `queueTimeoutS` applies to the two waits combined.

The router can become the bottleneck too. If its event loop lags by more than a quarter of the TTFT target, or the median time to size a request does, it answers new requests with a `router saturated` error until it has caught up.

## How TTFT is estimated

The estimate for a request is the time since it arrived, plus the time the prefill engine needs to get through its queued prompts and this one, plus the average handoff delay, which is the time from the end of prefill to the first decoded token. The prefill time comes from the engine's profile (see [Prefill price](placement.md#prefill-price)), while the handoff delay is measured continuously on the decode engines.

The first handoff to an engine that has just joined the fleet or switched to decode is left out of the average, along with any handoffs that overlap it. With SGLang 1.0 that first handoff takes 7 to 9 seconds, and counting it made the router reject everything for the next interval.

A request is rejected if its estimate is higher than `slo.ttft_s * (1 + admission_margin)`. The margin is 0 by default. Since the estimate is only as good as the profiles, it can be too pessimistic; if requests are rejected with the cause `queue` while your measured TTFT is well under the target, try raising `spec.serving.admissionMargin`.

## Decode capacity

The router also works out when the streams that are currently running will finish and when the requests still in prefill will need a decode slot. From that it can tell whether the new request would have to wait for a slot, and whether it would fit in the KV cache and within the TPOT target once it got one.

First tokens can arrive later than predicted after such a wait, so the router pads it with the p99 of the recent error (the last 60 seconds, once it has 16 samples), up to half the TTFT target.

This only works if the profile of every decode engine has a decode request limit. If one doesn't, the decode checks are skipped.

## Rejections

Every rejection by these checks is an HTTP 429 of type `server_overloaded_error`. The cause is recorded in the request journal and in the `cause` label of `narwhal_refused_total`:

| Cause | Meaning |
| --- | --- |
| `prompt` | The prompt is so long that its prefill alone is over the TTFT budget on every prefill engine. |
| `queue` | The prompt itself is short enough, but the estimated TTFT is over the budget. |
| `slot_wait` | The request would wait too long for a decode slot. |
| `kv_capacity` | The decode engines would run out of KV cache. |
| `tpot` | Every decode engine would go over the TPOT target. |
| `aggregate_unpriced` | There are no prefill engines left and the others are all decoding. Profiles don't cover prefill on an engine that is busy decoding, so there is no estimate. |

Clients should back off for the number of seconds in the `retry-after` header. It is missing from `prompt` rejections, as sending the same prompt again won't help.

If you see a lot of `slot_wait` rejections, consider enabling `decodeRecovery`, which lets the role controller [move a prefill engine to decode](role-control.md#decode-slot-wait) in response.

## Retries

If an engine fails while working on a request, the router starts the request over on other engines, as long as nothing has been sent to the client yet. By default it tries once more; `maxAttempts` allows up to three attempts in total.

Only failures that might not happen again are retried: network and protocol errors, timeouts, expired KV handoffs, and 408, 429, 500, 502, 503 and 504 responses from the engine. A timeout while waiting for a connection from the router's own pool is not retried.

Before each retry the router waits a random time of up to `retryBaseS` (0.1 s), doubling with every attempt up to `retryCapS` (1 s). If that would take it past the request's deadline, `requestTimeoutS` after arrival, the request fails instead. Retries go through the decode checks again but not the TTFT check.

When a large part of the fleet is failing, retrying every request would only make things worse. Retries are therefore paid for out of a budget shared by all requests, which starts at `retryBudget` credits (10). Each retry costs one credit, and each request that produces output puts back `retryReplenish` (0.1), so over time about one retry is allowed for every ten successful requests. Once the budget is used up, failures are returned to the client.

## Order of the checks

A request goes through the checks in this order, and the first one it fails determines the response:

| Check | Response | Journal `terminal` and `reason` | Troubleshooting |
| --- | --- | --- | --- |
| In-flight limit at ingress | HTTP 429 `server_overloaded_error` | `rejected`, `inflight_limit` | [In-flight limit](../troubleshooting/requests.md#http-429-with-router-in-flight-limit-reached) |
| Router saturation | HTTP 429 `server_overloaded_error` | `rejected`, `saturated` | [Saturation](../troubleshooting/requests.md#http-429-with-router-saturated) |
| Router readiness | HTTP 503 | `rejected`, `not_ready` | [Router not ready](../troubleshooting/requests.md#http-503-with-router-is-not-ready) |
| Admission seat | HTTP 429 `server_overloaded_error` or HTTP 504 `queue_expired` | `rejected`, `inflight_limit` or `expired`, `queue_timeout` | [In-flight limit](../troubleshooting/requests.md#http-429-with-router-in-flight-limit-reached), [HTTP 504](../troubleshooting/requests.md#http-504) |
| Predictive admission | HTTP 429 `server_overloaded_error` | `refused`, the cause | [Projected TTFT](../troubleshooting/requests.md#http-429-with-a-projected-ttft) |
| Request deadline | HTTP 504 `request_expired` | `expired`, `deadline` | [HTTP 504](../troubleshooting/requests.md#http-504) |

The in-flight limit at ingress includes the queue, so it is `maxConnections` plus `queueCapacity`. You can lower the first of these for a single router with `narwhal-serve --max-concurrent`.

To see why a particular request was rejected or not retried, look it up in the [journal](../reference/files/journal.md): `admission_price` has the numbers behind the TTFT estimate, and `attempt_failures` lists the failed attempts. [Requests and latency](../troubleshooting/requests.md) covers what to do about each error. The settings on this page are fields of `spec.serving`, described in [Serving](../reference/configuration/serving.md).
