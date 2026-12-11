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

An engine prefills resident prompts in shared batches. To estimate their total prefill time, the scheduler subtracts each prompt's constant from its predicted time, sums the results and adds back the largest constant once. The constant is `cached_ttft_c` for a warm prefill and `ttft_c` otherwise. The scheduler then adds the full predicted time of the incoming request. The decode-slot projection, role control and [prefill on decode engines](#prefill-on-decode-engines) use the same estimate.

Suppose two resident prompts have predicted prefill times of 0.25 s and 0.20 s, each with a 0.05 s constant. Together they account for (0.25 - 0.05) + (0.20 - 0.05) + 0.05 = 0.40 s. The incoming prompt adds 0.30 s. With no probation penalty, the total is 0.70 s.

### Queue time

When the profile has `ttft_queue_b` and `ttft_queue_c`, each prompt after the first in the queue also adds its queue time:

```text
queue time = ttft_queue_c + ttft_queue_b * uncached prompt tokens
```

The incoming request joins the queue on the same terms. The price is never below the price without the queue time, which adds the full predicted time of the request. `narwhal-profile` measures the queue time with concurrent prompts, because an engine can take longer for a queue than one shared constant predicts. See [Profiles and cost models](profiles.md#queue-time).

In the example, with a queue time of 0.05 s for each prompt, the queue of the three prompts takes 0.20 + 0.15 + 0.25 + 0.05 + 2 * 0.05 = 0.75 s. That is more than 0.70 s, so the price is 0.75 s. With a queue time of 0.01 s, the queue would take 0.67 s, and the price stays 0.70 s.

The prefill seats and the role controller's projection of waiting prompts use the same queue time, and neither counts it for the first prompt on an engine. The role controller's demand estimate adds the queue time to every arriving prompt, since it does not track which engine each prompt joins.

### Projected first token

The scheduler compares a projected time to first token with `slo.ttft_s`:

```text
projected first token = time since arrival + max(prefill price, decode wait) + mean handoff delay
```

The decode wait is the time until the decode engine with the least lent prefill finishes that prefill, leaving out the engine that would run the prefill. A decode leg waits behind the prefill that its engine runs for other requests. The wait is zero unless decode engines run prefill. The handoff delay leaves out that wait, so the projection counts it once. For the handoff delay, see [Admission](admission.md#ttft-check).

The projection meets the budget when it is at most `slo.ttft_s * (1 + serving.admission_margin)`, the budget of [admission](admission.md#ttft-check). Among the engines whose projection meets the budget, the scheduler picks the one with the fewest resident decode tokens, then the lowest price. When a lending decode engine is among the candidates, it picks the earliest projected first token instead.

## Decode price

The decode price is the number of tokens by which an engine would exceed its decode headroom with the request:

```text
decode price = resident decode tokens + tokens of the request - headroom + probation penalty / slo.tpot_s
```

The headroom is the largest number of tokens the profile predicts the engine can carry while each stream stays within `slo.tpot_s`, at the number of streams the engine would then run. A price meets the budget when it is zero or less.

Among the engines that meet the budget, the scheduler picks the one with the fewest resident prefill tokens, then the one that would use the smallest share of its headroom.

A request counts its prompt tokens plus the output tokens it has produced, so the request being placed counts its prompt tokens, and each resident request grows as it decodes. For example, take a request with a prompt of 1,200 tokens and a decode engine that carries 6,000 tokens and has a headroom of 10,000 tokens with one more stream. The price is 6,000 + 1,200 - 10,000 = -2,800 tokens, which meets the budget, and the request would bring the engine to 72% of its headroom.

### Decode correction

The router compares the observed interval between output tokens on each engine with the interval that the profile predicts for the same load. It keeps a smoothed ratio of the two for each engine and divides `slo.tpot_s` by it when it computes the headroom. An engine that decodes slower than its profile therefore has less headroom.

`controller.reactive.decode_correction_min` and `controller.reactive.decode_correction_max` bound the ratio. `controller.reactive.decode_correction_alpha` sets how fast it follows new observations, and an interval needs `controller.reactive.decode_correction_min_samples` token gaps to count. An interval in which the engine also ran prefill does not count.

## Candidates

The candidates for a leg are the engines in that role that are available for placement. An engine is unavailable while it is ejected, draining, on hold, changing role or waiting for attestation. See [Engine health](engine-health.md).

The scheduler removes these engines from the candidates when others remain:

- An engine the role controller has reserved for a role change.
- For a decode leg, the engine that ran the prefill of the same request.
- With engine-held roles, a pair of engines whose handoff path is stale. See [KV handoff](kv-handoff.md).
- For a decode leg, an engine that missed a first-token deadline and still has a leg waiting for its first token.

After a missed first-token deadline, the engine becomes a candidate again when any waiting leg gets its first token. When no leg is waiting, the scheduler sends one new leg to test the engine. After a takeover, an engine can miss these deadlines because it is still decoding requests from the former primary, which the new router cannot see.

A retry also excludes engines that failed in earlier attempts of the request. See [Retries](admission.md#retries).

With router-assigned roles, when no available engine has a role, any available engine without a pin takes work for that role.

## Requests that fit no engine

When no candidate meets the budget, the scheduler still places the request. It picks the engine with the fewest resident tokens of the other phase, then the lowest price. A prefill leg that meets the budget nowhere stays off the lending decode engines. The scheduler adds 1 to `unserved` in the state when no candidate's price meets `slo.ttft_s`. The time that the request waited and the handoff delay do not count toward `unserved`, so ordinary queueing does not raise it. In `predictive` admission mode, the router checks the projected time to first token of the chosen prefill engine and refuses the request before the prefill starts. See [Admission and retries](admission.md).

## Seats

Each engine has a seat limit for each phase:

- **Prefill seats**: The number of prompts of mean length that the engine prefills within `slo.ttft_s`, at least 1. The mean covers the prompts of the last `controller.reactive.window_s`. When the profile has a [queue time](#queue-time), the scheduler also prices the seats as a queue and keeps the smaller count, so a measured queue time never adds seats.
- **Decode seats**: The smaller of the sequence limit that the engine attests and the `decode_max_requests` of its profile.

An engine whose limit for a phase is unknown has no seat limit in that phase. The prefill limit is unknown before the window has a prompt.

With `serving.queue_capacity` above zero, a request waits in a queue for its phase until a candidate has a free seat. Each queue serves its requests in arrival order. With no queue, the scheduler places the prefill leg at once. It places the decode leg on an engine with a free seat, or on the engine that frees a seat first when every decode engine is full.

The `seats` object in the state reports the limits of each engine and the mean prompt length.

## Prefill on decode engines

`serving.prefill_on_decode` lets a decode engine run the prefill of a request. A decode engine can lend prefill to a request when all of these are true:

- The engine has no pin, and the role controller has not reserved it for a role change.
- The engine is not on probation and has not missed a first-token deadline with a leg still waiting for its first token.
- Another decode engine is available.
- No decode leg waits for a decode seat.
- The engine's profile has the measured slowdown that prefill causes to its decode streams.
- The KV tokens on the engine fit the limit in the profile. They include the prompt, and the prompts the engine already prefilled for decode legs that have not yet pulled their KV.
- Every stream on the engine stays within `slo.tpot_s` with the slowdown.
- The prefill takes at most the profiled share of the time that the streams have left.
- Each decode leg on the engine that awaits its first token still gets it within its first-token limit. The leg waits for the lent prefill, the new prompt included, plus the mean handoff delay, and that wait may fill at most 80% of the time the leg has left. The scheduler prices lent prefill from the curve of an idle engine, but a decode engine runs it in batches with its decode streams, so it can take longer.

The scheduler prices prefill on a lending engine as cold, because the cache evidence of an engine that only lends can be stale.

A lending engine joins the candidates when its projected first token comes earlier than that of every prefill engine by more than the delay that the prefill adds to its decode legs, plus 5% of `slo.ttft_s`. A stream that decodes slows by `decode_prefill_slowdown` times the prefill time that the request adds to the engine. A leg that awaits its first token waits all of that time. The 5% margin keeps prediction noise alone from moving a prompt onto a decode engine. A lending engine does not join when the request would wait for a decode slot once its prefill on that engine ends, since the engine would hold the prompt's KV until a slot frees. The scheduler then picks as described in [Projected first token](#projected-first-token).

The scheduler weighs lending against every prefill engine, including one whose prefill seats are full. With `serving.queue_capacity` above zero, a request that the scheduler gives to a prefill engine without a free seat waits in the queue for a seat, and does not move to a lending engine. With no queue, prefill seats do not limit placement.

A decode leg on an engine that lends gets the time of the lent prefill resident on that engine on top of its first-token limit. See [KV handoff](kv-handoff.md#first-token-limit).

The journal row of the request records the role of the engine that ran the prefill in `prefill_role`.

## What the operator observes

- Each request's journal row has `prefill_iid`, `decode_iid` and `admission_price`. For a request with a cached prefix, `cache_placement` records the chosen engine, its cached tokens, the predicted and the cold prefill time, and the engine the scheduler would have chosen without the cache. See [Request journal](../reference/files/journal.md).
- `resident`, `load`, `seats` and `unserved` in `GET /narwhal/state` report the requests on each engine, the load of each role, the seat limits and the placements that met no budget. See [State route](../reference/http-api/state.md).
