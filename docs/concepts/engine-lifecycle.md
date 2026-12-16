---
description: Drain states, readmission checks, joins, leaves, membership generations, engine builds and the engine restart policy.
type: concept
---

# Engine lifecycle and membership

Draining prevents new requests from being placed on an engine without removing it from the fleet. Readmission makes the engine available for placement again. Adding or removing an engine changes the fleet membership and increments the membership generation. For the commands, see [Draining and readmitting engines](../operate/drain.md), [Restarting engines](../operate/restart-engines.md) and [Adding and removing engines](../operate/membership.md). For how the router ejects a failing engine, see [Engine health](engine-health.md).

The router maintains a lifecycle record for each engine taken out of service by an operator or by the router itself. The record has the engine's state, its drain deadline, the start time of its process before the drain and the results of its last validation. An engine with no record is `active`. The router serves the records at `GET /narwhal/lifecycle` and writes each change to the journal as an `engine_lifecycle` event. For the fields, see [Control routes](../reference/http-api/control.md) and [Router state files](../reference/files/router-state.md).

Every lifecycle and membership request needs a complete `engine_contract`, and only the router that controls the fleet accepts one. A standby or fenced router returns HTTP 503. See [Engine attestation](attestation.md) and [Router lease and failover](router-failover.md).

## Lifecycle states

| State | Meaning |
| --- | --- |
| `active` | The engine is in service. |
| `draining` | The scheduler places no new request on the engine, and its resident requests finish. |
| `drained` | No resident requests remain, and the router has recorded the engine's process start time. |
| `deadline_exceeded` | Resident requests remained when the drain deadline expired. |
| `validating` | The readmission checks are running. |
| `blocked` | Validation failed, the router couldn't read the engine's process identity, a router takeover interrupted validation, fleet recovery is validating other engines, or `whole_wave` requires a restart. Check `error` for details. |

A `deadline_exceeded` engine becomes `drained` once its last resident request ends.

## Draining, restarting and readmitting an engine

An engine `n1` that an operator drains, restarts and readmits passes through these steps. Its membership entry and the generation stay the same throughout.

1. **Drain request.** `n1` becomes `draining`. The scheduler places no new request on it, and the router records the start time of its process.
2. **Requests finish.** When the last resident request ends, `n1` becomes `drained`. When `deadline_s` passes first, it is `deadline_exceeded` until that request ends.
3. **Restart.** Once the lifecycle document reports `ready_to_stop: true`, the operator replaces the engine process. With the default `restart: true`, readmission requires a process that started after the drain.
4. **Readmission request.** `n1` becomes `validating`. The router revokes its trust in the engine and runs the [readmission checks](#readmission-checks).
5. **Result.** If all checks pass, `n1` returns to the `active` state and becomes eligible for placement. Otherwise, it enters the `blocked` state and `error` identifies the failed check. It stays out of placement until a later readmission passes.

The sections below give the rules of each step, then the case of a [whole-wave drain](#whole-wave-drain), which drains every engine at once.

## Drain

A drain request specifies one engine, or every engine with `wave: true`. The router excludes each named engine from new placements at once and reads the start time of its process. A vLLM engine reports the start time itself. For a llama.cpp, SGLang or TensorRT-LLM engine, the router reads it from the attestation sidecar. When the router cannot read the start time, the engine is `blocked` and the request returns HTTP 503. The same request sent again retries the read. If the read fails because the router ran out of file descriptors or memory, the router reports that in the error message.

The router refuses a drain with HTTP 409 in these cases:

- The request specifies an engine outside the membership.
- A drain of one engine lists more or fewer than one engine, or a whole-wave drain does not list every engine.
- `deadline_s` is not a positive number.
- Any engine, the named one included, is already out of `active`. Two requests pass: a repeat that retries a failed read of the process start time, and a whole-wave drain when no wave is active and no engine is eligible for placement.
- The engine is the last one eligible for placement. Only a whole-wave drain can remove the last eligible engine from placement.
- A whole-wave drain sets `restart: false`.

`restart` is true by default and records that the engine process must be replaced before readmission. With `restart: false`, the same process may return.

The lifecycle document reports `ready_to_stop: true` for an engine once it is `drained` and no KV handoff from it is pending. In a whole-wave drain, no engine is ready to stop until every engine is `drained`.

## Readmission checks

When you request readmission, the router moves `drained` or `blocked` engines to `validating`, revokes its trust in them, and runs the validation checks. For a single engine, the checks also cover the live peers that take part in its test handoff. For a wave, they cover every engine in the wave.

1. **Health**: The engine responds on `/health`.
2. **Attestation**: The sidecar's attestation matches the engine contract, and the router grants trust to the attested process.
3. **Role**: The router restores the role of the engine. A failure is recorded as `role switch failed`.
4. **Profile generation**: The attested launch matches the one that the engine's profiles were measured against.
5. **Model**: The engine lists the fleet's model, and its attested model identity agrees with the engines in service. In a wave, the router compares the engines under validation with each other.
6. **Process identity**: With `restart: true`, the process must have started later than the one recorded at the drain. If it did not, the check fails with `engine process did not restart after drain`. With `restart: false`, the router records the start time and the check passes.
7. **Generation**: The engine completes a one-token request. A connector that runs the prefill and decode legs concurrently skips this check.
8. **Fabric**: A two-token completion passes from one engine to another over the transfer fabric, for each pair in the list below.
9. **Final health**: The engine responds on `/health` again, and no process identity or attestation changed during the validation.

The router chooses the pairs of the fabric check from the role model of the backend:

- **Router-assigned roles, one engine**: The engine hands off to the first live peer that can decode, and the first live peer that can prefill hands off to the engine. A `pin` decides what an engine can do, and its current role does not.
- **Engine-held roles, one engine**: The router pairs the engine with a live peer in the opposite role and runs a test handoff from prefill to decode. Without a live peer in the opposite role, validation fails with `fabric validation requires a peer in the opposite role`. After a prefill engine changes roles, an SGLang decode peer must refresh its KV transfer state before validation can pass; until then, validation fails with `<peer> must refresh its transfer state for <engine>`. The router refreshes the peer automatically once its running requests finish. If you triggered readmission manually, run it again afterward.
- **Wave**: Every engine that can prefill hands off at least once, and every engine that can decode receives at least once. With engine-held roles, only the pairs from a prefill engine to a decode engine run.

A fleet of one engine with router-assigned roles skips the fabric check.

When every check passes, the engines return to `active` and to placement, and the record keeps the new process start time in `new_process_start`. When a check fails, every engine of the request becomes `blocked`, `checks` lists what passed and `error` what failed. A peer whose process changed before or during the validation is ejected.

A router that takes over while a validation runs restores the engine as `blocked` with the error `readmission validation was interrupted by router replacement`.

## Whole-wave drain

A whole-wave drain blocks the fleet. From the moment the wave starts until every engine is readmitted, the router places no request, `/health` reports `maintenance`, and `/ready` reports the wave as its reason. The router also skips its monitoring passes, so the role controller, the recovery probe, the liveness sweep, the peer release rounds and the completion of a leave all stop. The engines of a wave are validated and readmitted as one set; the router refuses a readmission of one of them.

## Automatic recovery

With an engine contract, the router runs the same checks, without the restart requirement, before an ejected engine returns. Once the engine's `/health` and its sidecar respond to the recovery probe, the router validates it. An engine that fails stays `blocked`, and the router validates it again after 5, 10, 20, 40 and then every 60 seconds. When the only failures are fabric handoffs, the lifecycle document sets `relaunch: true` for the engine.

During operation, the router also attests each engine in service on every liveness sweep. It ejects an engine whose process start time changed, whose attestation fails, whose attested launch differs from its profiles, or whose role cannot be restored after a process change, and records a `process_excluded` event. `recovery.readmit_every` sets the interval of the recovery probe and `recovery.liveness_every` the interval of the sweep. With `liveness_every` at 0 and an engine contract, the router attests every 10 monitoring passes. See [Engine recovery](../reference/configuration/recovery.md).

If every engine is ejected, the router tries to recover all responding engines together first. When that fails, it validates prefill-decode pairs one at a time. The first working group returns to service, and remaining engines rejoin one by one. In an SGLang fleet missing all engines in one role, the router switches an unpinned engine into that role.

The router waits 5 seconds between attempts, backing off to 10, 20, 40, and 60 seconds after each full round. While waiting, `/health` reports `degraded`.

## Restart policy

`recovery.engine_restart_policy` selects how engines may be replaced:

- **`individual`**: The default. One engine drains, restarts and is readmitted while the others serve, and engines can join and leave.
- **`whole_wave`**: Engines change only as one managed wave. The router refuses a drain of one engine, a join and a leave. When an engine is ejected or its process identity changes, the router blocks every engine with the event `restart_required` and blocks the fleet until a whole-wave restart and readmission.

Under `individual`, a backend can define peer release rounds. After an engine leaves service, the router sends a probe completion from a live producer to each live consumer on the backend's schedule, and retries the consumers that a round missed. `GET /narwhal/state` reports the rounds in `peer_release`. When a round finds no live producer or consumer, the router logs that recovery needs a whole-wave restart.

## Membership and generations

The membership is the ordered set of engine entries that the router serves, with a generation number. The engines of the fleet file are generation 0. Each join and each leave installs a new membership with the generation raised by one, and an entry never changes in place. `GET /narwhal/engines` returns the generation, the entries and the engines that are leaving.

### Join

`POST /narwhal/engines` accepts one engine entry. The router refuses it with HTTP 409 before any check when one of these is true:

- The restart policy is `whole_wave`, or the engine contract is missing or incomplete.
- The `iid`, the URL or the `attestation_url` already belongs to a member.
- The entry has no `attestation_url`, or it belongs to a shared-device group.
- Any engine is out of `active`.

The router then reads the candidate's attestation against the engine contract, checks its profiles and calibration against the proposed engine set, and runs the [readmission checks](#readmission-checks) on it as for one engine. The candidate joins only when every check passes and neither the membership nor router control changed meanwhile. The router adopts the candidate's profiles with the new generation. A refused candidate leaves no state in the router.

### Leave

`DELETE /narwhal/engines/{iid}` drains the engine and marks its record `leaving`. The route returns HTTP 404 for an engine outside the membership. The router refuses the request with HTTP 409 in these cases:

- `deadline_s` is not a positive number.
- The restart policy is `whole_wave`, or the engine contract is missing or incomplete.
- The engine belongs to a shared-device group.
- Any engine is already out of `active`. An engine that is already `drained`, `deadline_exceeded` or `blocked` on its own can leave without a new drain.
- The engine is the last one eligible for placement.
- The remaining engines would number fewer than `controller.min_prefill + controller.min_decode`.

The route returns HTTP 202 while the engine drains. When the router cannot read the start time of the engine process, the engine is `blocked` and the route returns HTTP 503. The router removes the engine once it is `drained` with no resident request and no pending handoff. It then raises the generation and drops the engine's lifecycle, health and trust state. The removal happens inside the request for an engine that is already drained and idle, and the route returns HTTP 200. Otherwise it happens on a later monitoring pass.

These events cancel a leave:

- A readmission request for the engine while it is `drained` or `blocked`. The router refuses a readmission of a `draining` or `deadline_exceeded` engine, and the leave continues.
- A whole-wave drain that the router accepts.
- The `restart_required` hold of the `whole_wave` policy.
- An automatic recovery validation of the engine.

The router counts joins and leaves by outcome and exports the generation and each engine's lifecycle state as metrics. See [Engine and runtime metrics](../reference/telemetry/engine-metrics.md).

## Engine builds

An engine build is the engine contract that an engine attests. The router starts with one build, the current build, which is the `engine_contract` of the fleet file. To replace engines while the router serves requests, an operator accepts a next build with `PUT /narwhal/engine-builds` and binds it to the IDs of the engines that may run it. The next build may differ from the current build in any contract field except the model and cache-geometry fields, so the engines of both builds serve one model with one KV block layout. The router refuses a next build under the `whole_wave` policy, while it accepts another next build, and when it runs as a router of a pair: with a lease (`--lease-path`, `--kubernetes-lease` or `--lease-url`) or a standby peer (`--standby-of`).

While the router accepts two builds:

- A bound engine passes attestation with either contract, and the router records the build that its latest attestation matched. When a readmission fails, the router keeps the build that it recorded before. An unbound engine must attest the current build. `GET /narwhal/state` reports the build of each member in `membership.builds`.
- The router pairs prefill and decode engines within one build. It sends a decode leg only to a decode engine of its prefill engine's build and counts only that build's seats in decode admission. The router also pairs engines of one build in the inference probe of a suspect engine, in the probes of a peer release round, and in KV transfer state refreshes.
- The router places requests on the engines of a build only once that build has a live engine in each role, and keeps a lone engine of the next build out of placement.
- When every decode engine of a prefill engine's build is out of service, the router fails the decode leg at once and retries the request from prefill on a build with a live decode engine. On a retry, the router skips each build whose decode engines all failed for that request.
- Roles hold. The router refuses every role change, including those of the role controller, the decode floor and the opening split. In automatic recovery, the router readmits engines in the roles they hold and checks pairs of one build.
- The router checks the profile and calibration evidence of each build against the engines of that build. The calibration file holds the document of the next build in `builds`, under the contract fingerprint of that build. When you set `engine.first_token_calibration_path`, the router refuses a pair join, a promotion, and the join or readmission of an engine of the next build unless that document covers every engine of the next build, including the engines that the request adds. The router checks the coverage after it attests the engines of a readmission, so an engine that restarted on the next build needs coverage too. See [Profile and calibration files](../reference/files/profiles.md).

The first engines of the next build join as a pair. For a `POST /narwhal/engine-builds/pair` request with the entry of a bound prefill engine in `prefill` and of a bound decode engine in `decode`, the router attests both against the next build and checks their profiles and calibration. The router then runs a test handoff from the prefill engine to the decode engine and adds both engines in one generation, or neither. A later engine of the next build joins alone, and the router runs its fabric check with peers of its own build.

The router runs the fabric check of a member with a live peer of its build, so it cannot readmit a member while every other engine of its build is out of service. In a whole-wave readmission, the router pairs the engines of each build after it attests them, and fails an engine that lacks a peer of its build in the wave. When every engine of the next build is out of service, remove each with `DELETE /narwhal/engines/{iid}`, and join a prefill and a decode engine again with `POST /narwhal/engine-builds/pair`.

On `POST /narwhal/engine-builds/promote`, the router makes the next build current if every member runs it, and from then on attests every engine against the promoted contract. On `DELETE /narwhal/engine-builds`, the router withdraws the next build if every member runs the current build. The router writes a `build_accepted`, `build_promoted` or `build_withdrawn` lifecycle event for each change, and saves the builds in the state handoff for a resumed router. A router that starts without the handoff attests engines against the fleet file, so after a promotion, set `engine_contract` in the fleet file to the promoted contract.
