---
description: Prefill and decode prices, candidate engines, seats, prefill on decode engines and the fields that record each placement.
type: concept
---

# Placement

The scheduler places each request twice: once for its prefill leg and once for its decode leg. For each leg it prices every candidate engine and picks among the engines whose price meets the budget. For the settings, see [Serving](../reference/configuration/serving.md) and [SLO and role control](../reference/configuration/role-control.md).

A price is the estimated cost of the request on one engine, in the unit of the leg's budget. A prefill price is in seconds, against `slo.ttft_s`. A decode price is in tokens, against the decode headroom of the engine.

## Prefill price

The prefill price of a request on an engine is the predicted time until that engine finishes the prefill:

```text
prefill price = resident prefill seconds + prefill seconds of the request + probation penalty
```

The profile of the engine predicts the prefill time in seconds from the prompt length. When the engine caches a prefix of the prompt, the profile predicts the shorter time of a prefill that reuses the prefix. See [Prefix residency](prefix-residency.md) and [Profiles and cost models](profiles.md).

An engine prefills its queued prompts in shared batches. The constant in the prefill curve is a fixed cost that each batch pays once. It is `ttft_c`, or `cached_ttft_c` when the prompt reuses a cached prefix. To calculate the resident prefill seconds, the scheduler subtracts the constant from each resident prompt's predicted time, adds up the results and then adds the largest constant once. The new request counts at its full predicted time. The decode slot projection, role control and [prefill on decode engines](#prefill-on-decode-engines) use the same estimate.

A price meets the budget when it is at most `slo.ttft_s`. Among the engines that meet the budget, the scheduler picks the one with the fewest resident decode tokens, then the lowest price.

For example, take a prefill engine with a constant of 0.05 s and two resident prompts that the profile prices at 0.25 s and 0.2 s. Without the constant, the prompts take 0.2 s and 0.15 s, so the resident prefill seconds are 0.2 + 0.15 + 0.05 = 0.4 s. The profile prices the new prompt at 0.3 s. The engine is not on probation, so the price is 0.4 + 0.3 = 0.7 s. With `slo.ttft_s` at 2 s, the price meets the budget.

## Decode price

The decode price is the number of tokens by which an engine would exceed its decode headroom with the request:

```text
decode price = resident decode tokens + tokens of the request - headroom + probation penalty / slo.tpot_s
```

The headroom is the largest number of tokens the profile predicts the engine can carry while each stream stays within `slo.tpot_s`, at the number of streams the engine would then run. A price meets the budget when it is zero or less.

Among the engines that meet the budget, the scheduler picks the one with the fewest resident prefill tokens, then the one that would use the smallest share of its headroom.

A request counts its prompt tokens plus the output tokens it has produced, so the request being placed counts its prompt tokens, and each resident request grows as it decodes. For example, take a decode engine that carries 6,000 tokens, a headroom of 10,000 tokens with one more stream, and the same request with 1,200 tokens. The price is 6,000 + 1,200 - 10,000 = -2,800 tokens, which meets the budget, and the request would bring the engine to 72% of its headroom.

### Decode correction

The router compares the observed interval between output tokens on each engine with the interval that the profile predicts for the same load. It keeps a smoothed ratio of the two for each engine and divides `slo.tpot_s` by it when it computes the headroom. An engine that decodes slower than its profile therefore has less headroom.

`controller.reactive.decode_correction_min` and `controller.reactive.decode_correction_max` bound the ratio. `controller.reactive.decode_correction_alpha` sets how fast it follows new observations, and an interval needs `controller.reactive.decode_correction_min_samples` token gaps to count. An interval in which the engine also ran prefill does not count.

## Candidates

The candidates for a leg are the engines in that role that are available for placement. An engine is unavailable while it is ejected, draining, on hold, changing role or waiting for attestation. See [Engine health](engine-health.md).

The scheduler removes these engines from the candidates when others remain:

- An engine the role controller has reserved for a role change.
- For a decode leg, the engine that ran the prefill of the same request.
- With engine-held roles, a pair of engines whose handoff path is stale. See [KV handoff](kv-handoff.md).
- If a decode leg misses its first-token deadline, the scheduler excludes that engine while one of its legs is still waiting for a token. A token from any waiting leg clears the exclusion. When no leg is waiting, the scheduler sends one new leg to test the engine. After a takeover, the engine may still be decoding requests from the former primary. The new router cannot see those requests, and that hidden load can make its new legs miss their deadlines.

A new attempt of a request never uses an engine on which an earlier attempt of that request failed.

With router-assigned roles, when no available engine has a role, any available engine without a pin takes work for that role.

## Requests that fit no engine

When no candidate meets the budget, the scheduler still places the request on the cheapest one and adds 1 to `unserved` in the state. In `predictive` admission mode, the router checks the projected time to first token of the chosen prefill engine and refuses the request before the prefill starts. See [Admission and retries](admission.md).

## Seats

Each engine has a seat limit for each phase:

- **Prefill seats**: The number of prompts of mean length that the engine prefills within `slo.ttft_s`, at least 1. The mean covers the prompts of the last `controller.reactive.window_s`.
- **Decode seats**: The smaller of the sequence limit that the engine attests and the `decode_max_requests` of its profile.

An engine whose limit for a phase is unknown has no seat limit in that phase. The prefill limit is unknown before the window has a prompt.

With `serving.queue_capacity` above zero, a request waits in a queue for its phase until a candidate has a free seat. Each queue serves its requests in arrival order. With no queue, the scheduler places the prefill leg at once. It places the decode leg on an engine with a free seat, or on the engine that frees a seat first when every decode engine is full.

The `seats` object in the state reports the limits of each engine and the mean prompt length.

## Prefill on decode engines

`serving.prefill_on_decode` lets a decode engine run the prefill of a request. A decode engine can lend prefill to a request when all of these are true:

- The engine has no pin, and the role controller has not reserved it for a role change.
- Another decode engine is available.
- The engine's profile has the measured slowdown that prefill causes to its decode streams.
- The KV tokens on the engine, with the prompt, fit the limit in the profile.
- Every stream on the engine stays within `slo.tpot_s` with the slowdown.
- The prefill takes at most the profiled share of the time that the streams have left.

The scheduler uses the prefill engines when one of them meets the budget. It uses the lending decode engines when only they meet the budget. The journal row of the request records the role of the engine that ran the prefill in `prefill_role`.

## What the operator observes

- Each request's journal row has `prefill_iid`, `decode_iid` and `admission_price`. For a request with a cached prefix, `cache_placement` records the chosen engine, its cached tokens, the predicted and the cold prefill time, and the engine the scheduler would have chosen without the cache. See [Request journal](../reference/files/journal.md).
- `resident`, `load`, `seats` and `unserved` in `GET /narwhal/state` report the requests on each engine, the load of each role, the seat limits and the placements that met no budget. See [State route](../reference/http-api/state.md).
