---
description: Failure classes, ejection, liveness sweeps, health and inference verification, holds, decode drift, probation and readmission.
---

# Engine health

When a leg of a request fails, the router puts the failure in a class, and the class decides whether the engine keeps taking new requests. A slow engine goes through a separate check, [decode drift](#decode-drift). For the settings, see [Engine recovery](../reference/configuration/recovery.md). For the steps to recover an engine, see [Engines](../troubleshooting/engines.md).

## States of an engine

The scheduler places requests only on available engines. An engine is unavailable in any of these states:

| State | Meaning | State field |
| --- | --- | --- |
| Ejected | The router removed the engine from placement until a readmission check passes. | `ejected` |
| On hold | The router keeps the engine out of placement for a set time or until an inference probe passes. | `holds`, `quarantined` |
| Draining | An operator or a restart drains the engine. | `draining` |
| Changing role | An engine-side role change or transfer refresh is in progress. | |
| Unattested | The engine must attest again. | |

An engine on probation stays available at a higher placement price. For draining and readmission checks, see [Engine lifecycle and membership](engine-lifecycle.md). For attestation, see [Engine attestation](attestation.md).

The requests on an engine keep running when the engine becomes unavailable. Only new placements stop.

## Failure classes

Each failed leg of a request counts against its engine in one failure class. The router keeps a streak for each engine and class. Below `recovery.eject_after` failures in a row, the engine keeps taking new placements, unless a [timed hold](#holds) is configured. At that number, the streak triggers the action of the class:

| Class | Failures | Action | New placements on the engine |
| --- | --- | --- | --- |
| `connection` | The leg could not connect: the connection was refused or timed out, or the host did not resolve or was unreachable. | Eject | Stop until a readmission check passes. |
| `timeout` | A leg timed out, or failed with an error of no other class, such as a read or protocol error. | [Health verification](#health-verification) | Continue when the engine responds on its health route. Stop when it does not, because the router ejects it. |
| `overload` | The engine returned 408 or 429, or a decode leg returned no first token in time. | [Health verification](#health-verification) | The same as `timeout`. |
| `inference_status` | The engine returned 401 or a 5xx status. | [Inference verification](#inference-verification) | Stop at once, on a hold, until the inference probe passes. A failed probe ejects the engine. |
| `kv_handoff` | A prefill response held no handoff parameters. | [Inference verification](#inference-verification) | The same as `inference_status`. |
| `stream` | A decode stream went silent or ended without its terminator. | [Inference verification](#inference-verification) | The same as `inference_status`. |

!!! note "A first-token timeout does not eject the engine"

    A decode leg that returns no first token within `engine.first_token_timeout_s` counts as `overload`, and it starts no timed hold. A decode engine that keeps answering its health route therefore stays in placement while requests fail on it with first-token timeouts. The limit includes the time of the KV transfer. See [KV handoff](kv-handoff.md#first-token-limit). The router also records each such timeout as a risk for the role controller. See [Role control](role-control.md#demand-evidence).

A timeout of the router's own connection pool counts against no engine. An engine status in the 4xx range other than 401, 408 and 429 is a client error and counts against no engine.

Each success clears the streaks that it disproves. A prefill leg clears `connection`, `inference_status` and `kv_handoff`. A decode leg clears `connection`, `inference_status` and `stream`. A health response clears `connection`, `timeout`, `overload` and the liveness misses.

## Verification

### Health verification

The router calls the health route of the engine once. When the engine responds, the router clears the streaks. When it does not, the router ejects the engine with the cause `health_probe`.

### Inference verification

The router marks the engine as an inference suspect and puts it on a hold with no end time. It then sends a one-token probe through a prefill engine and a decode engine. For a suspect decode engine, the probe uses the prefill engine of the failed request first, then another available prefill engine. For a suspect prefill engine, the probe uses the available decode engines.

- When both legs pass, the router clears the streaks and ends the hold.
- When a leg of the suspect fails, the router ejects the engine with the cause `inference_probe`.
- When the leg of the peer engine fails, the router tries the next peer.
- When no peer is available or the probe cannot run, the hold stays. The router tries again every `controller.monitor_interval_s * recovery.readmit_every`.

Each probe writes an `engine_probe` event with its outcome to the journal.

## Holds

A hold keeps an engine out of placement without an ejection. It has two kinds:

- **`inference`**: The hold of an inference suspect. It lasts until the inference probe passes.
- **`timed`**: A hold of `recovery.failure_quarantine_s` after a failed leg that points at the engine. The default of zero turns timed holds off.

A timed hold ends when its time passes or when the engine responds to a liveness sweep. A hold also ends when the engine is ejected or drained.

## Liveness sweep

The liveness sweep finds a dead engine without traffic. Every `controller.monitor_interval_s * recovery.liveness_every`, the router calls the health route of every engine that is neither ejected nor draining. An engine that fails `recovery.liveness_misses` sweeps in a row is ejected with the cause `liveness`. A probe that could not get a connection from the router's own pool counts as neither a response nor a miss.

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

The tracker counts the windows over the band in a row:

- After `recovery.health.probation_windows`, the engine goes on probation. The scheduler adds `recovery.health.probation_penalty_s` to every placement price on the engine, so other engines take new work first.
- At `recovery.health.evict_windows`, the router ejects the engine with the cause `drift`.
- After `recovery.health.recovery_windows` windows within the band in a row, the engine leaves probation.

`probation` in the state lists the engines on probation. `health` reports the scored and undersampled windows of each engine.

## The last engine of a role

The router does not put an engine on hold, eject it after a failed probe or eject it for drift when no other available engine can serve its role. It logs that the engine stays in service. When an ejection or a drain leaves a held engine as the only one for its role, the router ends that hold with the cause `uncovered`.

Ejection for connection failures and for liveness has no such exception.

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
