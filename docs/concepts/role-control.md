---
description: The opening split, demand estimates, split scores, the rules that admit a role change, role floors and the urgent recovery evaluations.
type: concept
---

# Role control

The role controller shifts engines between prefill and decode to match live demand.

Settings appear as router fleet keys such as `controller.reactive.step_s`. For their defaults and NarwhalFleet fields, see [SLO and role control](../reference/configuration/role-control.md).

## Roles and splits

Narwhal splits its engines between two roles. Prefill engines process incoming prompts, and decode engines generate the output tokens. A split is the number of engines in each role. The role controller moves one engine at a time, keeps at least one engine in each role, and at each evaluation compares the current split with its adjacent splits, those one engine away.

An evaluation ends in one of three ways:

- It moves one engine to an adjacent split with a better [score](#split-score).
- It keeps the current split, because the demand is too low to act on, every adjacent split fails the [rules that admit a move](#rules-that-admit-a-move), or a proposed move lacks [confirmations](#confirmations). The controller records `held` with the reason.
- It admits a move that a [guard](#guards-on-the-move) blocks, such as the cooldown, the dwell time or a pin. The controller records `blocked`.

The backend decides how a role changes:

- **Router-assigned roles**: The router records the new role without a request to the engine. vLLM, TensorRT-LLM and llama.cpp engines work this way.
- **Engine-held roles**: The router asks the engine to change role. SGLang engines work this way.

An engine with `pin` set in the fleet file keeps its role.

## Opening split

A router that starts or takes over without a [state handoff](../reference/files/router-state.md#state-handoff) moves decode engines to prefill once, toward an opening split:

- `controller.opening_prefill`, when above 0, is the prefill count.
- Otherwise the router prices 256-token outputs at the shortest, geometric mean, and longest prompts inside every profile's range (or 1,024 tokens without measured ranges). Using the profiles and TPOT target, it opens at the split with the highest worst-case throughput share against each prompt's best split.

The router counts unavailable engines in the split, stays within `min_prefill` and `min_decode`, and waits for verified engines and any restart wave. The router takes engines first from the URL host with the fewest prefill engines, or in fleet-file order on Kubernetes, where every engine URL has its own host. The role controller later adjusts a split left short by unavailable engines or a [guard](#guards-on-the-move). In advisory mode, the router records only the first move.

The router keeps the fleet file's roles when:

- The fleet file has at least as many prefill engines as the opening split.
- Engines share a device, or every available decode engine is pinned.
- `opening_prefill` is `0` and an engine lacks a profile, measured ranges don't overlap, a reference request falls outside a profile, or the engines can't meet the TPOT target.

## Evaluation timing

The monitoring loop calls the controller every `controller.monitor_interval_s`. Regular evaluations run on the first monitoring pass of each `controller.reactive.step_s` step. An [urgent evaluation](#urgent-recovery) can run between them.

## Demand

The controller keeps a history of `controller.reactive.window_s` seconds. Each arriving request adds its prompt length and its requested output length. Each completed request adds its real output length to a history that covers four windows.

From this history the controller estimates the work of each phase as a number of engines:

- **Prefill work**: The predicted prefill seconds of the arrivals in the window, divided by the window length, times the prefill engines' median [prefill correction](placement.md#prefill-correction). A cached prefix lowers the prediction for a prompt.
- **Decode work**: The expected decode requests per second in the window, divided by the per-engine [request rate](profiles.md#decode-plane) within `slo.tpot_s` for those prompts, output lengths and [handoff delay](admission.md#ttft-check). The estimate is never below the fleet's mean resident decode load during the window.

The expected output length of a request is its requested length, scaled by the share that completed requests of similar prompt and output length delivered. The controller applies a share once it has three completions for that size. For a request with no output limit, it uses the median output of completed requests with a similar prompt length.

When the window also has arrivals the router could not size, the controller scales both estimates by the ratio of all arrivals to sized arrivals.

The demand is complete when at least one engine has a profile, the window has a sized arrival or no unsized one, and every arrival has an expected output that the decode profiles can price. With incomplete demand, the controller acts only on observed load. It needs a profile for every available engine, and a move needs an observed load of at least `controller.thresholds.expand` in the role that gains the engine. While requests wait for prefill, the observed prefill load is at least the resident and queued prefill seconds divided by `prefill_engines * slo.ttft_s`.

The controller records `held` in these cases, checked in this order:

- A role has engines but none of them is available for placement. The reason is `fleet health is changing`.
- The window has fewer than `controller.reactive.min_arrivals` arrivals.
- With complete demand, prefill work and decode work together are below `controller.reactive.demand_floor` engines.
- With incomplete demand, neither role has an observed load of at least `controller.thresholds.expand`, or an available engine has no profile.

## Split score

The score of a split is the worst of three ratios. A ratio of 1.0 means the phase uses its whole target.

- **TTFT ratio**: The prefill work divided by the prefill capacity of the split.
- **TPOT ratio**: The decode work divided by the decode capacity of the split.
- **Decode wait ratio**: The projected wait for a decode slot divided by the time that the waiting request has left before `slo.ttft_s`.

The score uses these formulas:

```text
ttft_ratio = prefill_work / (prefill_engines * controller.reactive.utilization)
tpot_ratio = decode_work / (decode_engines * controller.reactive.utilization)
objective  = max(ttft_ratio, tpot_ratio, decode_wait_ratio)
```

The work already on the engines sets a lower bound on each ratio. The TTFT ratio is at least the [corrected](placement.md#prefill-correction) resident and queued prefill seconds divided by `prefill_engines * slo.ttft_s`. The TPOT ratio is at least the ratio that the decode profile predicts for the resident tokens on each decode engine. Both are also at least the observed load of the role, scaled to the engine count of the split. Only decode engines count toward the observed decode load.

When the decode profiles do not cover the work that a split would put on each decode engine, the TPOT ratio of that split is infinite.

For example, ignoring the lower bounds and the decode wait ratio, take four engines at 2:2, `controller.reactive.utilization` at 0.8, 0.3 engines of prefill work and 2.0 of decode work:

| Split (prefill:decode) | TTFT ratio | TPOT ratio | Objective |
| --- | --- | --- | --- |
| 2:2, current | 0.3 / (2 * 0.8) = 0.19 | 2.0 / (2 * 0.8) = 1.25 | 1.25 |
| 1:3 | 0.3 / (1 * 0.8) = 0.38 | 2.0 / (3 * 0.8) = 0.83 | 0.83 |
| 3:1 | 0.3 / (3 * 0.8) = 0.13 | 2.0 / (1 * 0.8) = 2.50 | 2.50 |

At 2:2, decode uses more than its target. The controller proposes 1:3, which lowers the objective by 0.42, subject to the [rules that admit a move](#rules-that-admit-a-move).

## Rules that admit a move

A regular evaluation admits a move to an adjacent split that passes all these checks:

- The split keeps `controller.min_prefill` and `controller.min_decode` among available engines.
- The decode profiles cover the work of the split.
- For a move to prefill, the tokens on each remaining decode engine fit the KV capacity in the profiles.
- The objective improves by at least `controller.reactive.movement_margin`.
- The losing role stays within its pressure limit.
- For a move to prefill, the [demand evidence](#demand-evidence) allows it.

The controller records in `eligibility_rule` the first rule whose condition is met:

| Rule | Condition |
| --- | --- |
| `projected_ttft_recovery` | An urgent evaluation responds to a request projected to miss `slo.ttft_s`. |
| `early_decode_recovery` | An urgent evaluation responds to a request refused for decode slot wait. |
| `mixed_pressure` | For a move to prefill, the observed prefill load is at or above `controller.thresholds.expand` and the decode ratio after the move is above `controller.thresholds.shrink`. For a move to decode outside a leading departure, the decode ratio is at or above `expand` and the TTFT ratio after the move is above `shrink`. |
| `settled_departure` | The move is the first move of a [departure](#recent-demand). Later moves of the same departure record `source_shrink`. |
| `steady_demand` | Demand evidence is closed, and recent demand has matched window demand for `controller.reactive.evidence_span_s`. The losing role's projected ratio is above `shrink` and at most `expand`. |
| `source_shrink` | No other rule applies. |

The losing role's pressure limit is a projected ratio of at most `shrink`, or `expand` for later departure moves. The controller lifts that limit:

- During a surge.
- For `steady_demand` or `mixed_pressure` moves.
- For a later departure move in either direction that qualifies as `mixed_pressure` on recent demand.

Every `mixed_pressure` move needs profiles for all available engines and a positive objective improvement.

A prefill surge occurs when the TTFT ratio exceeds `controller.thresholds.expand` on recent demand (or window demand outside a departure). When a decode leg misses its calibrated first-token limit, the controller blocks prefill surges under the `risk` gate. During a departure, two recent arrivals suffice if the window TTFT ratio exceeds `shrink`. A decode surge occurs when window or recent decode ratio exceeds `expand`. In either surge, the controller can expand the pressured role while the losing role stays at or below `expand`. For `settled_departure`, this applies after one confirmation period, unless the move leaves decode above `expand`.

### Recent demand

Recent demand covers one confirmation period:

```text
confirmation period = controller.reactive.step_s * max(controller.reactive.confirmations, controller.thresholds.sustained_intervals)
```

Two demand estimates match when they differ by at most `controller.reactive.demand_rise_tolerance` of the larger one.

A split is settled while every adjacent split improves the objective by less than the movement margin. When the split has been settled for `controller.reactive.evidence_span_s`, and recent demand stops matching the window demand and favors an adjacent split by the margin, the controller starts a departure in that direction. A departure that reverses every reactive move of the last `window_s + evidence_span_s` needs one confirmation period less of settled time.

While a departure leads, the controller:

- Scores the first move on recent demand, and later moves once one confirmation period passes (or at once if the departure reverses recent reactive moves).
- Blocks the reverse move after the first move, with a reason such as `departure toward decode holds the reverse move`. The controller still allows moves to prefill in a prefill surge or [projected TTFT](#projected-ttft) evaluation.

A departure ends `controller.reactive.window_s` after it starts, or earlier if recent demand stops favoring its direction before the first move. After the first move, the departure keeps leading even with fewer than `controller.reactive.min_arrivals` recent arrivals. It stops leading once recent demand favors the reverse direction or matches window demand for `controller.reactive.step_s`.

### Confirmations

A move needs the same proposal in several consecutive evaluations:

```text
confirmations = max(controller.reactive.confirmations, controller.thresholds.sustained_intervals)
```

Until then, the decision is `held` with the reason `waiting for sustained demand`. One evaluation is enough in these cases:

- The rule is `projected_ttft_recovery` or `early_decode_recovery`, or `settled_departure` with the losing role at most `shrink` or decode above `expand` after the move.
- The rule is `source_shrink` with complete demand, the losing role is at most `controller.thresholds.shrink`, and the gaining role is at or above `controller.thresholds.expand`.
- The move is a later departure move at least one confirmation period plus `controller.reactive.step_s` into the departure. On recent demand alone, the controller must score the split past the target at least `controller.reactive.movement_margin` lower, with the losing role there at most `expand`.

## Demand evidence

A move to prefill removes decode capacity that rising decode demand would need back, so the controller requires evidence first.

Evidence counts arrivals since the latest restart event, up to `controller.reactive.evidence_max_span_s`. Either a decode leg missing its calibrated [first-token limit](kv-handoff.md#first-token-limit) or an engine moving to decode restarts collection. The evidence is closed when one of these is true:

- The arrivals span at least `controller.reactive.evidence_span_s` and number at least `controller.reactive.evidence_min_arrivals`.
- The arrivals span `evidence_max_span_s`.
- The latest restart event is at least `evidence_max_span_s` old.

`blocked_gate` in the `demand_evidence` state identifies the gate that blocks a move to prefill:

- **`evidence`**: The evidence is still collecting, and no restart event has occurred.
- **`risk`**: The evidence is collecting again after a restart event.
- **`trend`**: The evidence is closed, the last `controller.reactive.evidence_span_s` has at least `evidence_min_arrivals` arrivals, and the decode work over that span exceeds the window estimate by more than the fraction `controller.reactive.demand_rise_tolerance`.
- **`none`**: The evidence allows the move.

For a move to prefill scored on window demand, the controller uses the larger of the two decode estimates. In a regular evaluation, when window or recent TTFT ratio exceeds `controller.thresholds.shrink`, demand gates do not block a move to prefill, except when a decode leg missing its calibrated first-token limit triggered the `risk` gate.

## Guards on the move

Once a move is admitted, the controller picks the engine that changes role. It prefers an engine that already carries work of the other phase, then the engine with the least resident work. These guards can still block the move, with the result `blocked`:

| Guard | Effect |
| --- | --- |
| `controller.thresholds.cooldown_s` | Blocks a move to decode for this time after the previous move to decode and after the router starts. |
| `controller.thresholds.panic_ratio` | When above zero, lets a move to decode skip the cooldown. Decode load must be at least `panic_ratio * expand` and prefill load at most `shrink` for `sustained_intervals` consecutive controller calls. |
| `controller.thresholds.dwell_s` | Keeps an engine in its role for this time after its last change or its join. |
| `controller.thresholds.flip_resident_guard` | When above zero, blocks a move to prefill when the chosen decode engine has more requests than this. |
| Role minimums | Keep `controller.min_prefill` and `controller.min_decode` available engines, and never take the last available engine of a role. |
| Pins | Exclude every pinned engine. |

With `controller.advisory` set, the controller records each move it would make with the result `advisory` and changes no role.

## Applying a role change

With router-assigned roles, the change takes effect immediately. New requests use the updated split, in-flight requests finish on the engine, and the router records drain duration in `drained_s`.

With engine-held roles, the engine must be idle before switching. If every engine in the source role is busy, the controller holds the least busy one out of new placements for three times `controller.reactive.step_s` (renewing while work remains) and records `blocked`. Once idle, the router sends the role change and keeps the engine out of placement until it confirms:

- **Engine refuses or times out:** The router ejects the engine with cause `role_switch`.
- **Router runs out of file descriptors or memory:** The router keeps the engine in the fleet, holds it out of placement under `holds.role_switch` in [router state](../reference/http-api/state.md#holds), and retries after 1, 2, 4, and 8 seconds, then every 15 seconds until confirmed. While a retry is pending, the controller defers other role changes. Retries stop if the engine drains, leaves the fleet, is ejected for another cause, receives a new role, or the router loses its lease.

## Role floors

`controller.min_prefill` and `controller.min_decode` set the minimum number of engines in each role. Idle engines switching into a role, including engines held under `holds.role_switch`, count toward that role's minimum, though an ejection can still drop a role below its floor.

- When the available decode engines fall below `min_decode`, the monitoring pass moves one prefill engine to decode and runs no evaluation in that pass. This move skips the cooldown and never takes prefill below `min_prefill`.
- When the available prefill engines fall below `min_prefill`, the controller moves the unpinned decode engine with the fewest requests to prefill at the start of its next call, and ends that call. This move skips the cooldown and the dwell time and never takes decode below `min_decode`.

The `below_floor` and `decode_floor` state objects report each floor. The router writes `below_floor` to the journal when the prefill pool falls below its minimum, and `below_floor_recovered`, with the duration, when it returns.

## Urgent recovery

In both urgent evaluations, the controller records `held` when an available engine lacks a profile.

### Projected TTFT

When a request arrives, the controller projects its time to first token. The projection assigns each waiting request, oldest first, to the prefill engine that would finish it earliest, after the corrected prefill work already on the engines. When the projection exceeds `slo.ttft_s`, the controller schedules an evaluation ahead of the next regular one.

In the urgent evaluation, the controller projects the worst waiting request again and continues only while that projection exceeds `slo.ttft_s`. It considers moving one decode engine to prefill. Inside or outside a [departure](#recent-demand), the controller admits the move after one evaluation when all of these are true:

- The projected TTFT is lower with the extra prefill engine, whichever decode engine moves.
- The decode ratio after the move is at most `controller.thresholds.shrink`, or the objective improves.
- The split keeps the role floors, the decode profiles cover its work and the tokens on each remaining decode engine fit the KV capacity.
- The [demand evidence](#demand-evidence) has no blocking gate.

After such a move, the controller projects again and schedules another urgent evaluation when the breach remains.

### Decode slot wait

`controller.reactive.decode_recovery` turns on a second urgent evaluation. When [admission](admission.md) refuses a request with the cause `slot_wait`, the controller evaluates a move of one prefill engine to decode between monitoring passes. The controller ignores the refusal while the cooldown or the dwell time blocks a move to decode, and it skips the evaluation when the latest refusal is older than `controller.reactive.step_s`.

The evaluation admits the move when all of these are true:

- The worse of the TPOT ratio and the decode wait ratio is lower after the move.
- The TTFT ratio after the move is at most `controller.thresholds.shrink`, or, outside a leading departure, the objective improves.
- The split keeps the role floors and the decode profiles cover its work.
- No engine moved to prefill within the last confirmation period.

The controller runs at most one such evaluation every `controller.reactive.step_s`. For one confirmation period after the move, it blocks a `source_shrink` move back to prefill unless a prefill surge allows it.

## What the operator observes

- `control.last_decision` in `GET /narwhal/state` has the latest decision: the proposed split, `result`, `reason`, `eligibility_rule` and the ratios behind it. `result` is `applied`, `held`, `blocked` or `advisory`. See [State route](../reference/http-api/state.md).
- `flips` lists the role changes with the engine, the new role and the work that the engine carried. `flips_refused` lists the latest blocked moves with the reason.
- The journal receives a `controller_decision` event for every decision. See [Request journal](../reference/files/journal.md).
- For the metrics of decisions, role changes and demand evidence, see [Role control metrics](../reference/telemetry/control-metrics.md).
