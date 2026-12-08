---
description: Causes and recovery steps for an engine that is ejected, held, on probation or refused readmission.
type: troubleshooting
---

# Engines

Find the state of the engine first. An engine out of placement and an engine that stays in placement but decodes slowly have different evidence and different recoveries. For the mechanism behind each state, see [Engine health](../concepts/engine-health.md) and [Engine lifecycle and membership](../concepts/engine-lifecycle.md).

## Finding the state of an engine

`narwhal fleet status` prints one line for each engine in the form `<engine>: <role>, <state>, in placement` or `out of placement`, followed by any of the flags `ejected`, `draining`, `quarantined` and `leaving`. Under `Differs from the fleet file:` it prints each engine that is not in service as `<engine>: <difference>: <error>`. The command exits with status 3 while any engine differs.

Read the same state from these sources:

| Source | Shows |
| --- | --- |
| `ejected`, `quarantined` and `probation` of [`/narwhal/state`](../reference/http-api/state.md) | The engines in each state |
| `breaker.ejections` of `/narwhal/state`, or `narwhal_engine_ejections_total` | The count of ejections of each engine by `cause` |
| `breaker.failures` of `/narwhal/state`, or `narwhal_engine_breaker_streak` | The consecutive failures of each engine by class |
| `engines.<engine>.state`, `error` and `checks` of [`/narwhal/lifecycle`](../reference/http-api/control.md) | The lifecycle state, the failed checks and the passed checks |
| Events `engine_ejected`, `engine_hold_started`, `engine_hold_ended`, `engine_probe` and `engine_readmitted` of the [request journal](../reference/files/journal.md) | The time and cause of each change |

For the metrics, see [Engine and runtime metrics](../reference/telemetry/engine-metrics.md).

Then follow the section for the state.

The engine is out of placement and receives no new request:

| State | Evidence | Recovery | Section |
| --- | --- | --- | --- |
| `out of placement, ejected` | The `cause` label of `narwhal_engine_ejections_total` | Under the `individual` policy, the router readmits the engine automatically once the cause is repaired. | [An engine is ejected](#an-engine-is-ejected) |
| `blocked` under `Differs from the fleet file:` | `engines.<engine>.error` of `/narwhal/lifecycle` | Repair the failed check, then wait for the next validation or run `narwhal fleet readmit`. | [An ejected engine does not return](#an-ejected-engine-does-not-return) |
| `out of placement, quarantined` | `holds` and `breaker.probes` of `/narwhal/state` | The hold ends when the router's probe passes or the timed hold expires. | [An engine is quarantined](#an-engine-is-quarantined) |

The engine is in placement and slow:

| State | Evidence | Recovery | Section |
| --- | --- | --- | --- |
| Listed under `probation` of `/narwhal/state` | `health.<engine>` of `/narwhal/state` and the `health: probation` line of the router log | The engine leaves probation once its decode token interval returns to its band. | [An engine is on probation](#an-engine-is-on-probation) |

For a `narwhal fleet readmit` that the router refuses, see [A readmission request is refused](#a-readmission-request-is-refused).

## An engine is ejected

`narwhal fleet status` shows the engine as `out of placement, ejected`, and `narwhal_ejected{iid="<engine>"}` is 1. The other engines receive its work. The `cause` label of `narwhal_engine_ejections_total` gives the reason:

| `cause` | The router ejected the engine because |
| --- | --- |
| `connection` | `recovery.eject_after` consecutive requests could not connect to it. |
| `liveness` | Its `/health` did not respond on `recovery.liveness_misses` consecutive liveness sweeps. |
| `health_probe` | Requests to it timed out or were refused as overloaded `recovery.eject_after` consecutive times, and its `/health` then did not respond. |
| `inference_probe` | Its requests failed `recovery.eject_after` consecutive times, and the router's own probe request through it failed too. |
| `drift` | Its decode token interval stayed above its profile while it was on probation. See [An engine is on probation](#an-engine-is-on-probation). |
| `process_identity` | Its attested process changed, or the router could not read its attestation or found that it does not match the engine contract. |
| `profile_generation` | Its stored profile does not match the engine that now runs. |
| `role_switch` | It did not complete a role change that the role controller ordered. The router waits up to 45 s for an SGLang engine that holds KV memory for aborted requests. |

For the settings, see [Engine recovery](../reference/configuration/recovery.md).

The router log records each ejection, for example `ejected <engine>: /health silent on <n> consecutive sweeps, no traffic needed` or `ejected <engine>: inference probe failed (<leg> leg failed <class>)`.

1. Read the cause from the metric or from the `engine_ejected` event of the journal.
2. For `connection`, `liveness` and `health_probe`, check that the engine process runs and that the router host can connect to its URL. Save the engine log before you restart the engine.
3. For `inference_probe` and `role_switch`, read the engine log for the failed request.
4. For `process_identity`, check whether the engine restarted outside `narwhal deploy`. An engine that restarted needs the steps of [Restarting engines](../operate/restart-engines.md).
5. For `profile_generation`, profile the engine again. See [Profiling engines](../measure/profiling.md).
6. Wait for the automatic readmission. Every `recovery.readmit_every` monitoring intervals, the router probes `/health` of each ejected engine and validates the engines that respond.
7. Confirm that `narwhal fleet status` shows the engine as `active, in placement`.

When `recovery.engine_restart_policy` is `whole_wave`, the router does not readmit one ejected engine. It blocks every engine with the error `an engine was excluded` until the whole wave restarts. See [Restarting engines](../operate/restart-engines.md).

## An ejected engine does not return

`narwhal fleet status` lists the engine under `Differs from the fleet file:` as `<engine>: blocked: <error>`. The router log has `held <engine> out: recovery validation failed: <error>; trying again in <n>s`. The router validates the engine again after 5, 10, 20 and 40 s, and then every 60 s.

The error lists every check that failed, separated by semicolons:

| Error | Cause |
| --- | --- |
| `health did not answer 200` | The engine's `/health` did not return HTTP 200. |
| `attestation_url is not configured` | The engine entry of the router fleet file has no `attestation_url`. |
| `attestation unreadable: <error class>` | The attestation sidecar did not return a JSON document. |
| `process identity unreadable: <error class>` | The router could not read the process identity that the sidecar attests. |
| `attestation: <failures>` | The attestation does not match the `engine_contract` of the router fleet file. |
| `<engine> has no loaded profile; reprofile before admission` | The profile store has no profile for the engine. |
| `engine is not attested for its current process` | The router has no attestation of the process the engine now runs. |
| `model list unreadable: <error class>` | The engine's `/v1/models` did not respond. |
| `serves <names>, expected <model>` | The engine serves another model name than the fleet's. |
| `model identity: <disagreement>` | The engine loaded another model than the engines in service. |
| `role switch failed: <error>` | The engine did not take the role that the router asked for. |
| `engine process did not restart after drain` | The engine was drained for a restart and still runs the old process. |
| `generation failed: <error class>` | A one-token completion sent to the engine failed. |
| `fabric validation requires an eligible peer` or `fabric validation requires a peer in the opposite role` | No engine in service can run a KV handoff with this engine. |
| `fabric <source>-><target>: <error class>: <error>` | A KV handoff between this engine and a peer failed. |
| `final health failed after fabric validation` | The engine stopped answering `/health` during validation. |
| `identity changed or unavailable during validation: <error class>` | The engine process or its attestation changed during validation. |
| `readmission requires a complete engine_contract` | The router fleet file has no complete `engine_contract`. |

`checks` of `/narwhal/lifecycle` lists the checks that the engine passed before the failure.

1. Read `engines.<engine>.error` of `/narwhal/lifecycle`, or the line that `narwhal fleet status` prints.
2. Repair the cause in the table. For the attestation checks, see [Engine attestation](../concepts/attestation.md).
3. When `narwhal fleet status` prints `<engine> needs a relaunch: its peers' KV transfers to its process fail, as after a long freeze.`, every failure was a fabric failure and the engine needs a new process. On SSH hosts, stop the engine's container on its host, then run `narwhal deploy run --run <run>`. On Kubernetes, delete the engine pod.
4. Wait for the next automatic validation, or request it with `narwhal fleet readmit <engine>`.
5. Confirm that `narwhal fleet status` shows the engine as `active, in placement`.

## A readmission request is refused

`narwhal fleet readmit <engine>` prints `readmit <engine> at <router>: refused: <reason>`.

| Reason | Cause and action |
| --- | --- |
| `<engine> is <state>, expected drained or blocked` | The router readmits on request only an engine whose lifecycle state is `drained` or `blocked`. For `draining`, wait for the drain or use `narwhal fleet drain --wait`. For `active`, the engine has no drain to end; an ejected engine in this state returns by the automatic readmission. |
| `<engine> has no recorded pre-restart process identity` | The drain could not record the process that the restart replaces. Read the engine's `error` in `/narwhal/lifecycle`, repair the attestation sidecar and drain the engine again. |
| `readmission must name exactly one engine` | The request named several engines outside a whole wave. `narwhal fleet readmit` sends one request for each engine. |
| `an active whole wave must be validated and readmitted as one engine set` | A whole-wave restart is in progress on the router. Name every engine of the wave in one `narwhal fleet readmit` command. |
| `whole-wave readmission must name the active wave's complete engine set` | The request listed a different set of engines than the wave. |
| `readmission validation failed; <error>; passed checks: <checks>` | The engine failed a check. See [An ejected engine does not return](#an-ejected-engine-does-not-return). |
| `router <url> no longer controls the fleet (<reason>); the request was sent to no other router, so run the command again` | The router lost the lease during the request. Run the command again. See [Routers and failover](routers.md). |
| `<reason>; the fleet's engines are <engines>` | The command named an engine that is not a member. Use one of the listed engine IDs. |

When the command lists only some engines of a whole wave in progress, it sends nothing and reports `the router holds a whole-wave restart whose members <engines> this readmission does not name`.

For the drain and readmission procedure, see [Draining and readmitting engines](../operate/drain.md).

## An engine is quarantined

`narwhal fleet status` shows the engine as `out of placement, quarantined`, and `narwhal_engine_quarantined{iid="<engine>"}` is 1. `holds` of `/narwhal/state` lists the engine under one of two kinds, which `narwhal_engine_held` reports in its `kind` label:

- **`inference`**: Requests through the engine failed `recovery.eject_after` consecutive times with an engine error, a failed KV handoff or a broken stream. The router keeps the engine on hold until its own probe request through the engine passes. A failed probe ejects the engine with the cause `inference_probe`.
- **`timed`**: A request leg on the engine failed, and the router puts the engine on hold for `recovery.failure_quarantine_s` seconds. `remaining_s` is the time left. The default of 0 disables this hold.

The router does not put an engine on hold when it alone serves its role. The router log then has `<engine> stays live during inference verification: it alone serves its role`.

1. Read `breaker.verifying` and `breaker.probes` of `/narwhal/state`, or `narwhal_engine_probes_total`, for the outcome of each probe: `passed`, `failed`, `inconclusive`, `unavailable`, `producer_failed` or `consumer_failed`.
2. For `inconclusive` with the reason `no_producer` or `no_consumer` in the `engine_probe` journal event, bring an engine of the opposite role into service. The probe needs a live peer.
3. For `producer_failed` or `consumer_failed`, the peer's leg of the probe failed. Check the peer engine as well.
4. Read the engine log for the failed requests.
5. Confirm that the hold ended: `narwhal_engine_hold_ends_total` counts the end with the cause `verification` for a passed probe, `expired` for a timed hold and `ejected` for an ejection.

The router repeats an inference probe that did not pass every `recovery.readmit_every` monitoring intervals.

## An engine is on probation

`probation` of `/narwhal/state` lists the engine, and `narwhal_probation_instances{iid="<engine>"}` is 1. The engine stays in placement. The scheduler adds a penalty to its placement prices, so it receives less work.

The router log has `health: probation <engine> - drift <score>x over its own <band>x band, <n> windows`. The score is the observed decode token interval divided by the interval that the engine's profile predicts. An engine enters probation after `recovery.health.probation_windows` consecutive windows above its band. It leaves probation after `recovery.health.recovery_windows` consecutive windows within the band, and the log has `health: <engine> recovered`. In the prefill role, it leaves probation when its last decode stream ends, and the log has `health: <engine> left probation in the prefill role`. After `recovery.health.evict_windows` consecutive windows above the band, the router ejects the engine with the cause `drift`.

1. Compare the engine with its peers. When most engines drift together, the router reaches no verdict against one of them, and the cause is the load or the profile of the whole fleet.
2. Check the engine host for another workload on the same GPU.
3. Check `health.<engine>` of `/narwhal/state`. A rising `undersampled` count and a constant `scored` count mean that the windows have too few decode samples for a verdict, so the engine can neither recover nor be ejected until it decodes more.
4. When the engine or its host changed since it was profiled, profile it again. See [Profiling engines](../measure/profiling.md).

The router log has `health: <engine> drifts past the band but alone serves its role; probation stands, eviction refused` when the engine is the only one in its role. The router ejects such an engine only once another engine serves that role.
