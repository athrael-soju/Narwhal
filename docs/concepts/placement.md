---
description: Prefill and decode prices, candidate engines, seats, prefill on decode engines and the fields that record each placement.
type: concept
---

# Placement

The scheduler places a request once for each of its legs: the prefill leg and the decode leg. A request that the prefill engine serves alone has only the prefill leg. See [Sequential connectors](kv-handoff.md#sequential-connectors). For each leg, the scheduler prices every candidate engine and picks among the engines whose price meets the budget. For the settings, see [Serving](../reference/configuration/serving.md) and [SLO and role control](../reference/configuration/role-control.md).

A price is the estimated cost of the request on one engine, in the unit of the leg's budget. A prefill price is in seconds, against `slo.ttft_s`. A decode price is in tokens, against the decode headroom of the engine.

## Prefill price

The prefill price of a request on an engine is the predicted time until that engine finishes the prefill:

```text
prefill price = (resident prefill seconds + prefill seconds of the request) * prefill correction
                + probation penalty
```

The profile of the engine predicts the prefill time in seconds from the prompt length. When the engine caches a prefix of the prompt, the profile predicts the shorter time of a prefill that reuses the prefix. See [Prefix residency](prefix-residency.md) and [Profiles and cost models](profiles.md).

An engine prefills resident prompts in shared batches. To estimate their total prefill time, the scheduler subtracts each prompt's constant from its predicted time, sums the results and adds back the largest constant once. The constant is `cached_ttft_c` for a warm prefill and `ttft_c` otherwise. The scheduler then adds the full predicted time of the incoming request. The decode-slot projection, role control and [prefill on decode engines](#prefill-on-decode-engines) use the same estimate.

The profile predicts that a prompt below its shortest swept length, `prefill_min_tokens`, takes as long alone as a prompt of that length. The scheduler sums only the curve's length terms at the prompt's own length and treats the rest of its predicted time as its constant. With a sweep from 1,024 tokens, a 73-token prompt queued behind another short prompt adds the time of 73 tokens. Behind only longer prompts, its constant becomes the largest, and it adds the time of 1,024 tokens.

Suppose two resident prompts have predicted prefill times of 0.25 s and 0.20 s, each with a 0.05 s constant. Together they account for (0.25 - 0.05) + (0.20 - 0.05) + 0.05 = 0.40 s. The incoming prompt adds 0.30 s. With a [prefill correction](#prefill-correction) of 1.0 and no probation penalty, the total is 0.70 s.

### Queue time

When the profile includes `ttft_queue_b` and `ttft_queue_c`, each prompt after the first in the queue adds its queue time:

```text
queue time = ttft_queue_c + ttft_queue_b * uncached prompt tokens
```

The incoming request joins the queue on the same terms, and the scheduler uses the larger of the queue-adjusted price and the base price (which adds the full predicted time of the incoming request). `narwhal-profile` measures queue time with concurrent prompts because a queued batch can take longer than one shared constant predicts. See [Profiles and cost models](profiles.md#queue-time).

In the example, with a queue time of 0.05 s for each prompt, the queue of three prompts takes 0.20 + 0.15 + 0.25 + 0.05 + 2 * 0.05 = 0.75 s. That exceeds 0.70 s, so the price is 0.75 s. With a queue time of 0.01 s, the queue would take 0.67 s, so the price stays 0.70 s.

Prefill seats and the role controller's projection of waiting prompts apply the same queue time to every prompt after the first on an engine. The role controller's demand estimate adds queue time to every arriving prompt because it does not track which engine each prompt joins.

### Prefill correction

Profiling times each prefill with one request in flight and an idle decode engine. In serving, a prefill call can take longer. With SGLang, the call also waits for its decode engine to take the KV cache.

The router compares the time each counted prefill call takes with the profile's price for that prompt alone on its engine. A call counts when it belongs to the first attempt of its request and runs alone on its engine. No other prefill call or decode leg may run there from its start to its end. Prefill that a decode engine lends does not count.

For each engine, the router keeps a smoothed ratio of served time to priced time and multiplies the engine's prefill prices by it. The correction applies to these prices:

- The prefill price, including the resident prompts ahead of the request.
- The prompt's own prefill in a `prompt` refusal. See [Admission](admission.md#ttft-check).
- Prefill seats and the decode-slot projection.
- Prefill that a decode engine lends, and the decode wait behind it.
- The role controller's resident and queued prefill seconds, its projected TTFT and the observed prefill load. See [Role control](role-control.md).

The role controller's prefill work uses the median correction of the prefill engines.

The router updates the ratio at the end of a monitoring interval, set by `controller.monitor_interval_s`, once the engine has `controller.reactive.prefill_correction_min_samples` counted calls since the last update. Until then, the calls carry over to the next interval. The observed ratio is the total served time of those calls over their total price, so long prompts weigh the most. `controller.reactive.prefill_correction_alpha` sets the share of the gap to that ratio that each update closes.

`controller.reactive.prefill_correction_min` and `controller.reactive.prefill_correction_max` bound the observed ratio, at 1.0 and 2.0 by default. The floor keeps the router from pricing prefill below the profile, for example after a prefix hit that the router did not know about. The cap limits how far a run of slow calls can raise prices. Calls that queued behind other prompts on their engine do not count, and neither do calls whose decode leg waited for a sequence seat. The router's own queues therefore cannot raise the correction.

`admission_price.prefill_correction` in each journal row records the correction of the priced engine. See [Request journal](../reference/files/journal.md#admission-price).

### Projected first token

The scheduler compares a projected time to first token with `slo.ttft_s`:

```text
projected first token = time since arrival + max(prefill price, decode wait) + mean handoff delay
```

When the prefill engine serves a request alone, the projection is the time since arrival plus the prefill price.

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

When no candidate meets the budget, the scheduler still places the request, choosing the engine with the fewest resident tokens of the other phase, then the lowest price. If no engine meets the budget, the scheduler places the prefill leg on a prefill engine rather than a lending decode engine. It increments `unserved` in the state when no candidate's price meets `slo.ttft_s` (excluding wait time and handoff delay, so ordinary queueing does not raise `unserved`). In `predictive` admission mode, the router checks the projected time to first token of the chosen prefill engine and refuses the request before prefill starts. See [Admission and retries](admission.md).

## Seats

Each engine has a seat limit for each phase:

- **Prefill seats**: The number of prompts of mean length that the engine prefills within `slo.ttft_s`, at least 1. The mean covers the prompts of the last `controller.reactive.window_s`. When the profile has a [queue time](#queue-time), the scheduler also prices the seats as a queue and keeps the smaller count, so a measured queue time never adds seats.
- **Decode seats**: The smaller of the sequence limit that the engine attests and the `decode_max_requests` of its profile.

An engine whose limit for a phase is unknown has no seat limit in that phase. The prefill limit is unknown before the window has a prompt.

With `serving.queue_capacity` above zero, a request waits in a queue for its phase until a candidate has a free seat. Each queue serves requests in arrival order. Without a queue, the scheduler places the prefill leg immediately. It places the decode leg on a candidate with a free seat. If all candidates are full, it picks the one that frees a seat first.

The `seats` object in the state reports the limits of each engine and the mean prompt length.

## Prefill on decode engines

`serving.prefill_on_decode` lets a decode engine lend prefill capacity. The scheduler prices lent prefill cold because prefix cache evidence on an engine that only lends can be stale.

### Lending eligibility

A decode engine can lend prefill to a request only when all of these hold:

- The engine is unpinned, not reserved for a role change, not on probation, and not stalled on a missed first-token deadline.
- Another decode engine is available, and no decode legs are queued for decode seats.
- A decode slot will be free on another engine when the lent prefill finishes (so the lender does not hold the prompt's KV waiting for a decode slot).
- The engine's profile includes the measured decode slowdown caused by concurrent prefill.
- Total KV tokens on the engine stay within the profile's limit, counting the new prompt and any prompts already prefilled for decode legs that have not yet pulled their KV.
- Every active decode stream stays within `slo.tpot_s` under the slowdown, and the prefill takes at most the profiled share of the streams' remaining time.
- Total lent prefill (including the new prompt) plus mean handoff delay cannot exceed 80% of any waiting decode leg's remaining slack before its calibrated [first-token limit](kv-handoff.md#first-token-limit). The 80% cap leaves headroom because lent prefill is priced from an idle curve while running alongside decode batches.

For a request that the prefill engine serves alone, the scheduler drops the condition on a free decode slot.

### Lender selection and queueing

An eligible lending engine joins the candidate pool only when its projected first token beats every prefill engine by more than the delay the prefill adds to its decode legs plus 5% of `slo.ttft_s`. Active decode streams slow by `decode_prefill_slowdown` times the added prefill time, while legs awaiting a first token wait the full added prefill time. The 5% margin prevents prediction noise from shifting work onto decode engines. Once a lender joins, the scheduler picks the earliest projected first token as described in [Projected first token](#projected-first-token).

The scheduler compares lenders against all prefill engines, including those with full seats. When `serving.queue_capacity` is above zero and the chosen prefill engine's seats are full, the request queues for a seat there instead of moving to a decode engine. When queueing is disabled, prefill seats do not constrain placement.

Decode legs starting on a lending engine add the remaining resident lent prefill time to their first-token limit. See [KV handoff](kv-handoff.md#first-token-limit). Each request's journal row records the prefill engine's role in `prefill_role`.

## What the operator observes

- Each request's journal row has `prefill_iid`, `decode_iid` and `admission_price`. For a request with a cached prefix, `cache_placement` records the chosen engine, its cached tokens, the predicted and the cold prefill time with the engine's prefill correction, and the engine the scheduler would have chosen without the cache. See [Request journal](../reference/files/journal.md).
- `resident`, `load`, `seats` and `unserved` in `GET /narwhal/state` report the requests on each engine, the load of each role, the seat limits and the placements that met no budget. See [State route](../reference/http-api/state.md).
