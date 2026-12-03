---
description: Demand estimates, split scores, the rules that admit a role change, role floors and the urgent recovery evaluations.
---

# Role control

This page explains how the role controller estimates demand, scores engine splits and moves engines between prefill and decode. For the settings and their defaults, see [SLO and role control](../reference/configuration/role-control.md).

Setting names on this page use the spelling of the router fleet file, such as `controller.reactive.step_s`. The reference gives the NarwhalFleet spelling of each.

## Roles and splits

Narwhal splits its engines between two roles. Prefill engines process incoming prompts, and decode engines generate the output tokens. A split is the number of engines in each role. The role controller moves one engine at a time, so each evaluation compares the current split with the two splits that differ from it by one engine.

The backend decides how a role changes:

- **Router-assigned roles**: The router records the new role and sends the engine nothing. vLLM, TensorRT-LLM and llama.cpp engines work this way.
- **Engine-held roles**: The router asks the engine to change role, and the engine must be idle. SGLang engines work this way.

An engine with `pin` set in the fleet file keeps its role.

## Evaluation timing

The monitoring loop calls the controller every `controller.monitor_interval_s`. The controller runs at most one regular evaluation every `controller.reactive.step_s`. An urgent evaluation can run between regular ones. See [Urgent recovery](#urgent-recovery).

## Demand

The controller keeps a history of `controller.reactive.window_s` seconds. Each arriving request adds its prompt length and its requested output length. Each completed request adds its real output length to a history that covers four windows.

From this history the controller estimates the work of each phase in engines:

- **Prefill work**: The predicted prefill seconds of the arrivals in the window, divided by the length of the window. A cached prefix lowers the prediction for a prompt.
- **Decode work**: The arrivals in the window divided by the request rate that one engine decodes within `slo.tpot_s` for that prompt and output length. The estimate is never below the mean decode load that was resident on the fleet during the window.

The expected output length of a request is its requested length, scaled by the share that completed requests of similar prompt and output length delivered. The controller applies a share once it has three completions for that size. For a request with no output limit, it uses the median output of completed requests with a similar prompt length.

The demand is complete when every engine has a profile, every arrival in the window was sized, and every arrival has an expected output that the decode profiles can price. With incomplete demand, the controller acts only on observed load: a move needs an observed load of at least `controller.thresholds.expand` in the role that gains the engine.

The controller records a decision with the result `held` and makes no move in these cases:

- The window holds fewer than `controller.reactive.min_arrivals` arrivals.
- Prefill work and decode work together are below `controller.reactive.demand_floor` engines.
- A role has engines but none of them is available for placement.

## Split score

The score of a split is the worst of three ratios. A ratio of 1.0 means that the phase uses its whole target.

- **TTFT ratio**: The prefill work divided by the prefill capacity of the split.
- **TPOT ratio**: The decode work divided by the decode capacity of the split.
- **Decode wait ratio**: The projected wait for a decode slot divided by the time that the waiting request has left before `slo.ttft_s`.

The score uses these formulas:

```text
ttft_ratio = prefill_work / (prefill_engines * controller.reactive.utilization)
tpot_ratio = decode_work / (decode_engines * controller.reactive.utilization)
objective  = max(ttft_ratio, tpot_ratio, decode_wait_ratio)
```

The work that is already on the engines sets a lower bound on each ratio. The TTFT ratio is at least the resident and queued prefill seconds divided by `prefill_engines * slo.ttft_s`. The TPOT ratio is at least the ratio that the decode profile predicts for the resident tokens on each decode engine. Both are also at least the observed load of the role, scaled to the engine count of the split.

When the decode profiles do not cover the work that a split would put on each decode engine, the TPOT ratio of that split is infinite.

## Rules that admit a move

A regular evaluation admits a move to an adjacent split when the move passes every one of these checks:

- The split keeps `controller.min_prefill` and `controller.min_decode`.
- The decode profiles cover the work of the split.
- For a move to prefill, the tokens on each remaining decode engine fit the KV capacity in the profiles.
- The objective improves by at least `controller.reactive.movement_margin`.
- The role that gives up the engine stays within its pressure limit.
- For a move to prefill, the [demand evidence](#demand-evidence) allows it.

The pressure limit of the role that gives up the engine depends on the rule that applies. Each decision records the rule in `eligibility_rule`:

| Rule | Condition |
| --- | --- |
| `source_shrink` | The projected ratio of the role that gives up the engine is at most `controller.thresholds.shrink`. |
| `mixed_pressure` | The role that gains the engine is at or above `controller.thresholds.expand`, and the other role would be above `controller.thresholds.shrink`. The move needs a lower objective and a profile for every engine. |
| `steady_demand` | The projected ratio of the role that gives up the engine is between `shrink` and `expand`, the demand evidence is closed, and recent demand has matched the window demand for `controller.reactive.evidence_span_s`. |
| `settled_departure` | The split was settled for `controller.reactive.evidence_span_s`, and recent demand then shifted toward the adjacent split. |
| `projected_ttft_recovery` | An urgent evaluation answers a request that is projected to miss `slo.ttft_s`. |
| `early_decode_recovery` | An urgent evaluation answers a request that was refused for decode slot wait. |

A prefill surge is a TTFT ratio above `controller.thresholds.expand` while no departure toward prefill is in progress. During a surge, a move to prefill is allowed when the decode ratio after the move is at most `expand`. The decision records `source_shrink`.

### Recent demand

Beside the window, the controller prices demand over a shorter confirmation period:

```text
confirmation period = controller.reactive.step_s * max(controller.reactive.confirmations, controller.thresholds.sustained_intervals)
```

Two demand estimates match when they differ by at most `controller.reactive.demand_rise_tolerance` of the larger one.

A split is settled while no adjacent split improves the objective by the movement margin. When recent demand stops matching the window demand and favours an adjacent split by the margin, the controller starts a departure in that direction. It scores the move on recent demand, which reacts faster than the window. After the first move of a departure, the controller holds the reverse move until the departure ends, with a reason such as `departure toward decode holds the reverse move`. A prefill surge overrides the hold. A departure ends at the latest `controller.reactive.window_s` after it started.

### Confirmations

A move needs the same proposal in several evaluations in a row:

```text
confirmations = max(controller.reactive.confirmations, controller.thresholds.sustained_intervals)
```

Until then, the decision is `held` with the reason `waiting for sustained demand`. One evaluation is enough in these cases:

- The rule is `projected_ttft_recovery`, `early_decode_recovery` or `settled_departure`.
- The rule is `source_shrink` with complete demand, and the role that gains the engine is at or above `controller.thresholds.expand`.

## Demand evidence

A move from decode to prefill removes decode capacity, which a rise in decode demand would need back. The controller therefore requires evidence before it makes one.

The evidence is closed when the arrivals span at least `controller.reactive.evidence_span_s` and number at least `controller.reactive.evidence_min_arrivals`, or when the span reaches `controller.reactive.evidence_max_span_s`. Two events restart the collection: a decode leg that produced no first token in time, and a move of an engine to decode.

`blocked_gate` in the `demand_evidence` state names the gate that blocks a move to prefill:

- **`evidence`**: The evidence is still collecting.
- **`risk`**: The evidence is collecting again after one of the two events.
- **`trend`**: The decode work over the last `controller.reactive.evidence_span_s` exceeds the window estimate by more than `controller.reactive.demand_rise_tolerance`.
- **`none`**: The evidence allows the move.

The controller scores a move to prefill with the larger of the two decode estimates. While the TTFT ratio is above `controller.thresholds.shrink`, the gates do not block a move to prefill. The exception is the `risk` gate after a decode leg that produced no first token in time.

## Guards on the move

Once a move is admitted, the controller picks the engine that gives up its role. It prefers an engine that already carries work of the other phase, then the engine with the least resident work. These guards can still block the move, with the result `blocked`:

| Guard | Effect |
| --- | --- |
| `controller.thresholds.cooldown_s` | Blocks a move to decode for this time after the previous move to decode. |
| `controller.thresholds.panic_ratio` | When above zero, lets a move to decode skip the cooldown. Decode load must be at least `panic_ratio * expand` and prefill load at most `shrink` for `sustained_intervals` controller calls in a row. |
| `controller.thresholds.dwell_s` | Keeps an engine in its role for this time after its last change or its join. |
| `controller.thresholds.flip_resident_guard` | When above zero, blocks a move to prefill when the chosen decode engine holds more requests than this. |
| Role minimums | Keep `controller.min_prefill` and `controller.min_decode` available engines, and never take the last available engine of a role. |
| Pins | Exclude every pinned engine. |

With `controller.advisory` set, the controller records each move that it would make with the result `advisory` and changes no role.

## Applying a role change

With router-assigned roles, the change takes effect at once. New requests follow the new split, and the requests on the engine finish there. The router records how long that work took to finish in `drained_s` of the role change.

With engine-held roles, the engine must be idle. When no engine of the source role is idle, the controller holds the least busy one out of new placements and records `blocked`. The hold lasts three times `controller.reactive.step_s`, and the controller can renew it while the engine still has work. Once the engine is idle, the router sends the role change and keeps the engine out of placement until the engine confirms. When the engine refuses or does not answer, the router ejects it with the cause `role_switch`.

## Role floors

`controller.min_prefill` and `controller.min_decode` set the fewest engines that each role keeps. Each is at least 1. The floors count engines that are available for placement, so an ejection can break a floor.

- When the available prefill engines fall below `min_prefill`, the controller moves the decode engine with the least resident work to prefill. This move skips the cooldown and the dwell time and never takes decode below `min_decode`.
- When the available decode engines fall below `min_decode`, the controller moves one prefill engine to decode before the regular evaluation. This move skips the cooldown.

The `below_floor` and `decode_floor` state objects report each floor. The journal receives a `below_floor` event when the prefill pool falls below its minimum and a `below_floor_recovered` event with the duration when it returns.

## Urgent recovery

### Projected TTFT

When a request arrives, the controller projects its time to first token. The projection assigns each waiting request, oldest first, to the prefill engine that would finish it earliest, on top of the prefill work that the engines already hold. When the projection exceeds `slo.ttft_s`, the controller schedules an evaluation ahead of the next regular one.

The urgent evaluation considers only a move of one decode engine to prefill. It admits the move after one evaluation when both of these are true:

- The projected TTFT is lower with the extra prefill engine.
- The decode ratio after the move is at most `controller.thresholds.shrink`, or both roles are under pressure and the objective improves.

After such a move, the controller projects again and schedules another urgent evaluation when the breach remains.

### Decode slot wait

`controller.reactive.decode_recovery` turns on a second urgent evaluation. When admission refuses a request with the cause `slot_wait`, the controller evaluates a move of one prefill engine to decode without waiting for the next regular evaluation. See [Admission and retries](admission.md).

The evaluation admits the move when all of these are true:

- The worse of the TPOT ratio and the decode wait ratio is lower after the move.
- The TTFT ratio after the move is at most `controller.thresholds.shrink`, or both roles are under pressure and the objective improves.
- No engine moved to prefill within the last confirmation period.

The controller runs at most one such evaluation every `controller.reactive.step_s`. For one confirmation period after the move, it holds a `source_shrink` move back to prefill.

## What the operator observes

- `control.last_decision` in `GET /narwhal/state` holds the latest decision: the proposed split, `result`, `reason`, `eligibility_rule` and the ratios behind it. `result` is `applied`, `held`, `blocked` or `advisory`. See [State route](../reference/http-api/state.md).
- `flips` lists the role changes with the engine, the new role and the work that the engine carried. `flips_refused` lists the latest blocked moves with the reason.
- The journal receives a `controller_decision` event for every decision. See [Request journal](../reference/files/journal.md).
- For the metrics of decisions, role changes and demand evidence, see [Role control metrics](../reference/telemetry/control-metrics.md).
