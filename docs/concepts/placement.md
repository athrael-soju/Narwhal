---
description: How the scheduler selects prefill and decode engines, with the cost formulas, capacity limits and placement metrics.
type: concept
---

# Placement

The scheduler selects a prefill engine and a decode engine for each request. It estimates the cost of the request on every available engine from the engine's [profile](profiles.md) and current load, and prefers engines that can serve the request within the SLO.

Cost-based placement is always enabled. Running prefill on decode engines is disabled by default.

## Configure placement

Set these fields in the fleet file:

| Field | Default | Description |
| --- | --- | --- |
| `spec.slo.ttftS` | Derived | TTFT target, which is the budget for prefill cost. See [Derived SLO targets](profiles.md#derived-slo-targets). |
| `spec.slo.tpotS` | Derived | TPOT target, which determines decode capacity. |
| `spec.serving.prefillOnDecode` | `false` | Allows decode engines to run prefill when the prefill engines cannot meet the TTFT target. |
| `spec.serving.queueCapacity` | `0` | Enables queueing when all engines are full. See [Admission and retries](admission.md#configure-admission-control). |
| `spec.recovery.health.probationPenaltyS` | `1.5` | Cost in seconds added to an engine on [probation](engine-health.md). |

## Prefill price

The prefill cost is the estimated time until the engine finishes prefilling the new request:

```text
prefill_cost = queued_prefill_time + request_prefill_time + probation_penalty
```

- `queued_prefill_time`: Estimated time to prefill the prompts already assigned to the engine.
- `request_prefill_time`: Estimated time to prefill the new prompt. If the engine has a cached prefix of the prompt, the estimate covers a warm prefill. See [Prefix residency](prefix-residency.md).

An engine meets the TTFT budget if `prefill_cost` is at most `slo.ttft_s`. Among the engines that meet it, the scheduler selects the one with the fewest active decode tokens, then the one with the lowest cost.

### Queued prefill time

Engines prefill queued prompts in shared batches, so the constant term of the prefill curve applies once, not once per prompt:

```text
queued_prefill_time = sum(prefill_time - constant) + max(constant)
```

The constant is `ttft_c`, or `cached_ttft_c` for a warm prefill. For example, an engine has two queued prompts with estimated prefill times of 0.25 s and 0.2 s and a constant of 0.05 s. The queued prefill time is 0.2 + 0.15 + 0.05 = 0.4 s. A new prompt with an estimated prefill time of 0.3 s costs 0.7 s on that engine.

Admission control, role control and [prefill on decode engines](#prefill-on-decode-engines) use the same estimate.

## Decode price

The decode cost is the number of tokens by which the request would exceed the decode capacity of the engine:

```text
decode_cost = active_tokens + request_tokens - token_capacity + probation_penalty / slo.tpot_s
```

- `active_tokens`: Prompt and generated tokens of the requests already assigned to the engine for decode.
- `request_tokens`: Prompt tokens of the new request.
- `token_capacity`: Maximum number of KV tokens the engine can decode within `slo.tpot_s` with one more request in the batch.

An engine has capacity if `decode_cost` is zero or less. Among the engines with capacity, the scheduler selects the one with the fewest queued prefill tokens, then the one with the lowest capacity utilization after placement.

For example, an engine with 6,000 active tokens and a capacity of 10,000 tokens receives a request with 1,200 tokens. The cost is 6,000 + 1,200 - 10,000 = -2,800, so the engine has capacity. Its utilization after placement is 72%.

### Decode correction

The router adjusts decode capacity to match observed performance. It tracks the ratio of the observed token interval to the profiled interval for each engine and divides `slo.tpot_s` by that ratio when it computes `token_capacity`. An engine that decodes more slowly than its profile receives less work.

These fields under `spec.controller.reactive` control the correction:

| Field | Default | Description |
| --- | --- | --- |
| `decodeCorrectionMin` | `0.5` | Minimum ratio. |
| `decodeCorrectionMax` | `2.0` | Maximum ratio. |
| `decodeCorrectionAlpha` | `0.2` | Smoothing factor. Higher values follow new measurements faster. |
| `decodeCorrectionMinSamples` | `8` | Minimum number of token intervals per measurement. |

Intervals in which the engine also runs prefill are excluded.

## Candidates

The scheduler considers engines that have the required role and are available. Engines that are ejected, draining, on hold, changing roles or waiting for attestation are unavailable. See [Engine health](engine-health.md).

When other engines are available, the scheduler also avoids:

- Engines reserved for a role change.
- For decode, the engine that ran prefill for the same request.
- With engine-held roles, engine pairs with a stale handoff path. See [KV handoff](kv-handoff.md).
- For decode, engines that missed a first-token deadline and still have a request waiting for its first token.

A retry never uses an engine on which the same request has already failed. With router-assigned roles, if no engine is available for a role, any available engine without a pinned role can serve it.

If no engine meets the budget, the scheduler still selects an engine and increments `narwhal_unserved_total`. In `predictive` mode, admission control can then reject the request. See [SLO-aware admission](admission.md#slo-aware-admission).

## Seats

A seat is a concurrency slot on an engine. Each engine has separate limits for prefill and decode:

| Phase | Limit |
| --- | --- |
| Prefill | Number of prompts of average length that the engine can prefill within `slo.ttft_s`, at least 1. The average covers the last `controller.reactive.window_s` seconds (default 120). |
| Decode | The lower of the engine's attested sequence limit and `decode_max_requests` in its profile. |

A phase has no limit while these values are unknown. For example, prefill is unlimited until the router has received a prompt within the averaging window.

With `queueCapacity` above `0`, requests wait in FIFO order for a free seat in each phase. Without a queue, prefill starts immediately. Decode uses an engine with a free seat or, if all engines are full, the first engine to free one.

## Prefill on decode engines

With `serving.prefillOnDecode` enabled, decode engines can run prefill when no prefill engine meets the TTFT budget. This option requires a connector whose engines can serve both phases. A decode engine is eligible when all of the following conditions are met:

- Its role is not pinned, and it is not reserved for a role change.
- Another decode engine is available.
- Its profile includes the measured effect of prefill on decode.
- Its active tokens and the prompt fit within `decode_max_kv_tokens`.
- All active streams stay within `slo.tpot_s` during the prefill.
- The prefill takes no more than the profiled share of the remaining decode time.

`prefill_role` in the request journal shows the role of the engine that ran prefill.

## Monitor placement

| Metric | Description |
| --- | --- |
| `narwhal_unserved_total` | Placements for which no engine met the budget. |
| `narwhal_pool_load` | Load of each role relative to its SLO target. |
| `narwhal_resident_requests` | Requests assigned to each engine, by phase. |
| `narwhal_engine_seats` | Seat limit of each engine, by phase. `0` means no limit. |

[`GET /narwhal/state`](../reference/http-api/state.md) reports the same data in `unserved`, `load`, `resident` and `seats`.

The [request journal](../reference/files/journal.md) records the selected engines in `prefill_iid` and `decode_iid`. For requests with a cached prefix, `cache_placement` also records the number of cached tokens, the warm and cold prefill estimates, and the engine that would have been selected without the cache.
