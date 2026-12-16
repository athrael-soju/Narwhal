---
description: Failure classes, ejection, liveness sweeps, health and inference verification, holds, decode drift, probation and readmission.
type: concept
---

# Engine health

The router classifies failures for each request leg and uses the failure class to determine whether the engine remains available for placement. The router detects a slow engine with a separate check, [decode drift](#decode-drift). For the settings, see [Engine recovery](../reference/configuration/recovery.md). For the steps to recover an engine, see [Engines](../troubleshooting/engines.md).

## States of an engine

The scheduler places requests only on available engines. An engine is unavailable in any of these states:

| State | Meaning | State field |
| --- | --- | --- |
| Ejected | The router removed the engine from placement until a readmission check passes. | `ejected` |
| On hold | The router keeps the engine out of placement for a set time or until an inference probe passes. | `holds`, `quarantined` |
| Draining | An operator or a restart drains the engine. | `draining` |
| Changing role | An engine-side role change or transfer refresh is in progress. | |
| Unattested | With `engine_contract`, the router couldn't connect to the engine or verify its process. The engine must attest again. | |

Engines on probation remain eligible for placement but have a higher placement price. For draining and readmission checks, see [Engine lifecycle and membership](engine-lifecycle.md). For attestation, see [Engine attestation](attestation.md).

When an engine becomes unavailable, existing requests continue running, but the scheduler stops assigning new requests to it.

## Failure classes

Each failed leg of a request counts against its engine in one failure class. The router tracks consecutive failures for each engine and failure class. Below `recovery.eject_after` consecutive failures, the engine keeps taking new placements, unless a [timed hold](#holds) is configured. At that number, the streak triggers the action of the class:

| Class | Failures | Action | New placements on the engine |
| --- | --- | --- | --- |
| `connection` | The leg could not connect: the connection was refused or timed out, or the host did not resolve or was unreachable. | Eject | Stop until a readmission check passes. |
| `timeout` | A leg timed out, or failed with an error of no other class, such as a read or protocol error. | [Health verification](#health-verification) | Continue when the engine responds on its health route. Stop when it does not, because the router ejects it. |
| `overload` | The engine returned 408 or 429, or a decode leg returned no first token in time. | [Health verification](#health-verification) | The same as `timeout`. |
| `inference_status` | The engine returned 401 or a 5xx status. | [Inference verification](#inference-verification) | Stop at once, on a hold, until the inference probe passes. A failed probe ejects the engine. |
| `kv_handoff` | The prefill response did not contain KV handoff parameters. | [Inference verification](#inference-verification) | The same as `inference_status`. |
| `stream` | The decode stream stopped producing data or ended without its expected terminator. | [Inference verification](#inference-verification) | The same as `inference_status`. |

In a fleet with `engine_contract`, one failed connection stops new placements on the engine until it attests again. A connection that times out only counts toward the streak.

!!! note "A first-token timeout does not eject the engine"

    A missed first-token limit (which includes KV transfer time) counts as `overload` and does not trigger a timed hold. As long as the engine passes health checks, the scheduler keeps placing traffic on it. The router also records the timeout as a risk event for the role controller. See [KV handoff](kv-handoff.md#first-token-limit) and [Role control](role-control.md#demand-evidence).

    A request that the prefill engine serves alone is the exception. When its first token misses `serving.prefill_timeout_s`, the router counts a `timeout` failure in place of the `overload` failure and the risk event, and that failure can trigger a timed hold.

Three failure classes leave engine health streaks unchanged:

- **Router connection-pool timeouts** (`local_pool`).
- **Router local-resource errors** (file descriptor or memory exhaustion): the router preserves the engine's trust and retries the check later, keeping any unattested engine out of placement until attestation passes.
- **Client 4xx responses** other than 401, 408, and 429.

Each success resets the corresponding failure streaks. A prefill leg clears `connection`, `inference_status` and `kv_handoff`. A decode leg, or a call that the prefill engine serves alone, clears `connection`, `inference_status` and `stream`. A health response clears `connection`, `timeout`, `overload` and the liveness misses.

## Verification

### Health verification

The router calls the health route of the engine once. When the engine responds, the router clears the streaks. When it does not, the router ejects the engine with the cause `health_probe`.

### Inference verification

When inference verification triggers, the router pauses new traffic to the engine and runs a one-token test request through a prefill-decode pair:

- **Router-assigned roles:** After a decode stream failure, the router tests the engine with that request's prefill engine, then with one other available prefill engine. If neither can complete the test, or after any other failure, the suspect runs both legs itself.
- **Engine-held roles:** The router tests a suspect decode engine with an available prefill engine. After a stream failure, it tries the failed request's prefill engine first. It tests a suspect prefill engine with the available decode engines.

If the engine is switching roles, the router waits until the role change finishes before running the probe.

- If both legs succeed, the router clears the failure streaks and returns the engine to placement.
- If the suspect engine fails, the router ejects it with cause `inference_probe`.
- If the peer engine fails, the router tries the next available peer.
- If an engine with an engine-held role has no available peer, or verification can't run, the engine stays on hold and the router retries every `controller.monitor_interval_s * recovery.readmit_every`.

The router writes an `engine_probe` event with the probe's outcome to the journal.

## Holds

A hold keeps an engine out of placement without an ejection. It has two kinds:

- **`inference`**: The hold of an inference suspect. It lasts until the inference probe passes.
- **`timed`**: A hold of `recovery.failure_quarantine_s` after a failed leg that points at the engine. The default of zero turns timed holds off.

A timed hold ends when its time passes or when the engine responds to a liveness sweep. A hold also ends when the engine is ejected or drained.

## Liveness sweep

The liveness sweep finds a dead engine without traffic. Every `controller.monitor_interval_s * recovery.liveness_every`, the router calls the health route of every engine that is neither ejected nor draining. An engine that fails `recovery.liveness_misses` consecutive sweeps is ejected with the cause `liveness`. A probe that could not get a connection from the router's own pool counts as neither a response nor a miss.

With `recovery.liveness_every` set to zero, the sweep ejects no engine for silence. A fleet with an engine contract still sweeps every 10 intervals to check the process identity of each engine. See [Engine attestation](attestation.md).

## Decode drift

An engine can serve every request and still decode slower than its profile. The drift tracker finds that engine.

In each monitoring pass, the tracker records one residual for each engine that is decoding:

```text
residual = observed token interval / token interval that the profile predicts for the resident load
```

An engine that runs prefill at the same time records no residual. Its window starts again, and its counts of windows over and within the band return to zero.

Every `recovery.health.window_s`, the tracker closes the window of each engine. A window with fewer than `recovery.health.min_samples` residuals has no score. The score of a window is the mean residual.

Each engine has a baseline, which is a moving average of its scores while it is healthy. A window is over the band when its score exceeds this limit:

```text
limit = recovery.health.drift_band * max(baseline, 1.0)
```

A slowdown that affects the whole fleet is no reason to remove one engine. When at least three engines have a score and half or more of the other engines are also over their band, the window does not count against the engine. The window counts again when the score of the engine exceeds `recovery.health.relative_band` times the median score of the others. A `relative_band` of zero turns this exception for fleet-wide slowdowns off.

Consecutive windows over the drift limit trigger probation and ejection:

- After `recovery.health.probation_windows` windows over the limit, the engine enters probation. The scheduler adds `recovery.health.probation_penalty_s` to the engine's placement price so other engines receive traffic first.
- After `recovery.health.evict_windows` windows over the limit, the router ejects the engine with cause `drift`.
- An engine exits probation after `recovery.health.recovery_windows` consecutive windows within the limit, or as soon as its last decode stream finishes after switching to prefill.

`probation` in the state lists the engines on probation. `health` reports the scored and undersampled windows of each engine.

## The last engine of a role

The router does not put an engine on hold, eject it after a failed probe or eject it for drift when no other available engine can serve its role. It logs that the engine stays in service. When an ejection or a drain leaves a held engine as the only one for its role, the router ends that hold with the cause `uncovered`.

This protection doesn't cover connection failures, liveness, process identity, profile generation or failed role changes. The router ejects the engine in those cases even if it is the last one in its role. It also stops placing requests on the last engine if that engine is unattested.

Requests already running on an ejected engine finish or time out. Because SGLang engines must be idle before switching roles, the router cancels requests waiting for their first token on an ejected engine if they block an urgent role change, and retries them under the normal [retry rules](admission.md#retries).

## Readmission

Every `controller.monitor_interval_s * recovery.readmit_every`, the router probes the health route of each ejected engine.

- In a fleet without an engine contract, a health response readmits the engine. An inference suspect must also pass the inference probe.
- In a fleet with an engine contract, a health response and a response from the attestation sidecar start the readmission validation. See [Engine lifecycle and membership](engine-lifecycle.md).

With `recovery.engine_restart_policy` set to `whole_wave`, an ejection blocks the whole fleet until every engine restarts. See [Restarting engines](../operate/restart-engines.md).

## What the operator observes

- `ejected`, `holds`, `probation` and `health` in `GET /narwhal/state` report the engines in each state. `breaker` reports the failure streaks, the running verifications and the counts of ejections, holds, probes and readmissions by cause. See [State route](../reference/http-api/state.md).
- The journal receives the events `engine_ejected`, `engine_hold_started`, `engine_hold_ended`, `engine_readmitted` and `engine_probe`. See [Request journal](../reference/files/journal.md).
- For the metrics, see [Engine and runtime metrics](../reference/telemetry/engine-metrics.md).
- To read these states from the command line, see [Checking fleet state](../operate/state.md).
