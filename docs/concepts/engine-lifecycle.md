---
description: Drain states, readmission checks, joins, leaves, membership generations and the engine restart policy.
---

# Engine lifecycle and membership

This page explains how the router takes an engine out of service, checks it before it returns, and adds or removes engines while the fleet serves. For the commands, see [Draining and readmitting engines](../operate/drain.md), [Restarting engines](../operate/restart-engines.md) and [Adding and removing engines](../operate/membership.md). For how the router ejects a failing engine, see [Engine health](engine-health.md).

The router keeps one lifecycle record for each engine that an operator or the router itself has taken out of service. The record holds the engine's state, its drain deadline, the start time of its process before the drain and the checks of its last validation. An engine with no record is `active`. The router serves the records at `GET /narwhal/lifecycle` and writes each change to the journal as an `engine_lifecycle` event. For the fields, see [Control routes](../reference/http-api/control.md) and [Router state files](../reference/files/router-state.md).

Every lifecycle and membership request needs a complete `engine_contract`, and only the router that controls the fleet accepts one. A standby or fenced router answers HTTP 503. See [Engine attestation](attestation.md) and [Router lease and failover](router-failover.md).

## Lifecycle states

| State | Meaning |
| --- | --- |
| `active` | The engine is in service. |
| `draining` | The scheduler places no new request on the engine, and its resident requests finish. |
| `drained` | No request is resident and the router has recorded the start time of the engine process. |
| `deadline_exceeded` | Requests were still resident when the drain deadline passed. |
| `validating` | The readmission checks are running. |
| `blocked` | A check failed, or the router could not read the engine's process identity. `error` holds the reason. |

A `deadline_exceeded` engine becomes `drained` once its last resident request ends.

## Drain

A drain request names one engine, or every engine with `wave: true`. The router excludes each named engine from new placements at once and reads the start time of its process from the attestation sidecar. When the router cannot read the start time, the engine is `blocked` and the request returns HTTP 503. The same request sent again retries the read.

The router refuses a drain with HTTP 409 in these cases:

- The request names an engine outside the membership.
- A drain of one engine names more or fewer than one engine, or a whole-wave drain does not name every engine.
- Another engine is already out of `active`.
- The engine is the last one eligible for placement. Only a whole-wave drain takes the last engine.
- A whole-wave drain sets `restart: false`.

`restart` is true by default and records that the engine process must be replaced before readmission. With `restart: false`, the same process may return.

The lifecycle document reports `ready_to_stop: true` for an engine once it is `drained` and no KV handoff to or from it is pending. In a whole wave, no engine is ready to stop until every engine is `drained`.

## Whole wave

A whole-wave drain holds the fleet. From the moment the wave starts until every engine is readmitted, the router places no request, the role controller stops, `/health` reports `maintenance`, and `/ready` gives the wave as its reason. The engines of a wave are validated and readmitted as one set; the router refuses a readmission of one of them.

## Readmission checks

A readmission request moves `drained` or `blocked` engines to `validating` and runs the checks. The router first revokes its trust in each engine under validation. For one engine, the checks also cover the live peers that take part in its test handoff. For a wave, they cover every engine.

1. **Health**: The engine answers `/health`.
2. **Attestation**: The sidecar's attestation matches the engine contract, and the router grants trust to the process that it names.
3. **Profile generation**: The attested launch matches the one that the engine's profiles were measured against.
4. **Model**: The engine lists the fleet's model, and its attested model identity agrees with the engines in service.
5. **Process identity**: With `restart: true`, the process started later than the one recorded at the drain. Otherwise the check fails with `engine process did not restart after drain`.
6. **Generation**: The engine completes a one-token request. A connector that runs the prefill and decode legs concurrently skips this check.
7. **Fabric**: A two-token completion passes from a prefill engine to a decode engine over the transfer fabric, for each pair that involves an engine under validation. A fleet of one engine skips this check.
8. **Final health**: The engine answers `/health` again, and no process identity or attestation changed during the validation.

When every check passes, the engines return to `active` and to placement, and the record keeps the new process start time in `new_process_start`. When a check fails, every engine of the request becomes `blocked`, `checks` lists what passed and `error` what failed. A peer whose process changed before or during the validation is ejected.

A router that takes over while a validation runs restores the engine as `blocked` with the error `readmission validation was interrupted by router replacement`.

## Automatic recovery

With an engine contract, the router runs the same checks, without the restart requirement, before an ejected engine returns. Once the engine's `/health` and its sidecar answer the recovery probe, the router validates it. An engine that fails stays `blocked`, and the router validates it again after 5, 10, 20, 40 and then every 60 seconds. When the only failures are fabric handoffs, the lifecycle document sets `relaunch: true` for the engine.

When no engine is eligible for placement, the router validates only once every engine answers, and readmits them as one wave.

During operation, the router also attests each engine in service on every liveness sweep. It ejects an engine whose process start time changed or whose attestation fails, and records a `process_excluded` event. `recovery.readmit_every` sets the interval of the recovery probe and `recovery.liveness_every` the interval of the sweep. With `liveness_every` at 0 and an engine contract, the router attests every 10 monitoring passes. See [Engine recovery](../reference/configuration/recovery.md).

## Restart policy

`recovery.engine_restart_policy` selects how engines may be replaced:

- **`individual`**: The default. One engine drains, restarts and is readmitted while the others serve, and engines can join and leave.
- **`whole_wave`**: Engines change only as one managed wave. The router refuses a drain of one engine, a join and a leave. When an engine is ejected or its process identity changes, the router blocks every engine with the event `restart_required` and holds the fleet until a whole-wave restart and readmission.

Under `individual`, a backend can define peer release rounds. After an engine leaves service, the router sends a probe completion from a live producer to each live consumer on the backend's schedule, and retries the consumers that a round missed. `GET /narwhal/state` reports the rounds in `peer_release`. When a round finds no live producer or consumer, the router logs that recovery needs a whole-wave restart.

## Membership and generations

The membership is the ordered set of engine entries that the router serves, with a generation number. The engines of the fleet file are generation 0. Each join and each leave installs a new membership with the generation raised by one, and an entry never changes in place. `GET /narwhal/engines` returns the generation, the entries and the engines that are leaving.

### Join

`POST /narwhal/engines` takes one engine entry. The router refuses it with HTTP 409 before any check when one of these is true:

- The `iid` or the URL already belongs to a member.
- The entry has no `attestation_url`, or it belongs to a shared-device group.
- The fleet's engines have fixed roles and the entry sets no `pin`.
- Any engine is out of `active`.

The router then reads the candidate's attestation against the engine contract, checks its profiles and calibration against the proposed engine set, and runs the readmission checks on it with a live peer in the opposite role. The candidate joins only when every check passes and neither the membership nor router control changed meanwhile. The router adopts the candidate's profiles with the new generation. A refused candidate leaves no state in the router.

### Leave

`DELETE /narwhal/engines/{iid}` drains the engine under the same rules as a drain of one engine and marks its record `leaving`. The router also refuses the request when the remaining engines would number fewer than `controller.min_prefill + controller.min_decode`. An engine that is already `drained`, `deadline_exceeded` or `blocked` on its own can leave without a new drain.

The route returns HTTP 202 while the engine drains. On a later monitoring pass, once the engine is `drained` with no resident request and no pending handoff, the router removes it, raises the generation and drops its lifecycle, health and trust state. A drain or readmission request for the engine cancels the leave.

The router counts joins and leaves by outcome and exports the generation and each engine's lifecycle state as metrics. See [Engine and runtime metrics](../reference/telemetry/engine-metrics.md).
