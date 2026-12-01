---
description: Engine monitoring, failure handling, readmission and durable control-plane state in Narwhal.
---

# Failure, readmission, and state

The router learns that an engine is failing from the requests it sends and from a monitoring pass that runs every `controller.monitor_interval_s`. Failures build evidence against the engine. The evidence leads to a hold or an ejection. A probe or a validated readmission returns the engine to placement. The router also saves the state that a restarted or standby router needs to take over.

## Monitoring and readiness

A monitoring pass runs the stages below in order, except `residency`, which runs in its own loop. A stage that raises an exception counts as a failure. The router records it and continues with the rest of the pass.

| Stage              | Work                                                                                                                                                           |
| ------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `controller`       | Role-controller evaluation, on each pass and on urgent control wakes                                                                                           |
| `health`           | Decode performance-drift checks against each engine's profile, and drift ejections                                                                             |
| `drains`           | Closing the drain of each role change whose remaining work finished                                                                                        |
| `rollover`         | Closing the interval's telemetry windows and opening the next                                                                                                  |
| `readmission`      | Repeat inference probes, readmission of due ejected engines, and on vLLM [peer release](#peer-memory-release) rounds                                           |
| `transfer_refresh` | On SGLang with engine-side role switching, [transfer state refresh](#transfer-state-refresh) of decode engines                                                 |
| `liveness`         | [Liveness](#liveness) probes every `recovery.liveness_every` intervals                                                                                         |
| `residency`        | Prefix residency refresh from attestation sidecars, once per interval                                                                                          |
| `handoff`          | Writing the [state handoff](#durable-control-plane-state)                                                                                                      |
| `telemetry`        | Prefill floor-state refresh and the loop log line                                                                                                              |

Consecutive passes with a failed stage form the monitor-failure streak. When the streak reaches `controller.monitor_failure_limit`, the router degrades. It stops admitting requests and placing prefill legs, so new requests and requests waiting for prefill receive HTTP 503, while requests past prefill keep decoding. `/ready` returns HTTP 503 with the reason `monitoring degraded: <stage> <class>`, naming the stage and error class of the streak's first failure. Monitoring continues, and a warm standby counts each degraded readiness answer as a missed probe toward its takeover threshold.

The first pass in which every stage succeeds ends the streak and reopens admission. A router restart resets the monitor-failure counters.

[Engine monitoring and failure diagnosis](../telemetry/04-Failures.md#engine-monitoring-degradation) lists the metrics that count failed passes.

## Engine failure handling

### Connection pools

The router reaches engines through two kinds of connection pool:

| Pool | Scope | Carries | Bound | Client |
| --- | --- | --- | --- | --- |
| Data | One pool per engine | Token counting, prefill and decode | `serving.max_connections` open connections to each engine, and up to half that number kept alive | HTTP/1.1 on asyncio transports with the `httptools` response parser |
| Control | One pool shared by all engines | Health probes and inference probes | `engine.control_connections` open connections across all engines, and up to half that number kept alive | HTTPX |

A leg that times out waiting for a connection in the router's pool leaves the engine's failure streaks unchanged.

### Failure evidence

The router sorts each failed leg into a class and keeps a separate streak of consecutive failures per class for each engine. When a streak reaches `recovery.eject_after`, the router acts on the class:

| Failure | Class | Action |
| --- | --- | --- |
| Connect failure or connect timeout | `connection` | Eject the engine |
| Read timeout on a decode leg, including one before the response headers | `stream` | Run an inference probe under a placement hold |
| Any other transport timeout | `timeout` | Run a health probe |
| [Dropped connection](../telemetry/04-Failures.md#dropped-connections) after the router sent the request | `timeout` | Run a health probe |
| First-token deadline while the engine emits other output | `overload` | Run a health probe |
| First-token deadline from a silent engine, silence between tokens, or a stream that ends without `[DONE]` or before any token | `stream` | Run an inference probe under a placement hold |
| HTTP 408 or 429 | `overload` | Run a health probe |
| HTTP 401, which refuses the router's engine key, or another HTTP 5xx response | `inference_status` | Run an inference probe under a placement hold |
| vLLM prefill response without a readable KV handoff | `kv_handoff` | Run an inference probe under a placement hold |

A 4xx response other than 401, 408 or 429 counts as a successful answer and [clears failure evidence](#clearing-failure-evidence). The router forwards no client credential to an engine, so a 401 always refuses its own.

Coverage decides whether a failure can take an engine out of placement. An engine is covered when the other live engines can still place every role it places. The rules differ by engine type:

- On vLLM, a pinned engine places its own role. It is covered when another live engine holds that role or is unpinned.
- On vLLM, an unpinned engine places both roles. It is covered when prefill and decode each have another live engine that holds the role or is unpinned.
- On SGLang, only an engine that holds a role places it. A pinned engine is covered when another live engine holds its role. An unpinned engine is covered when other live engines hold both roles.

An uncovered engine has [last-engine protection](#last-engine-protection).

A recovery probe clears evidence and lifts holds once the loaded profiles match the engine's live process generation. Under this profile-match rule, the router ejects an engine whose generation differs from its profiles or cannot be read.

### Inference probes

An inference probe sends one request through a prefill leg and a decode leg to retest the path that failed. A passing probe that meets the profile-match rule clears the recorded inference failures and lifts the hold. When a leg fails on the held engine, the router ejects a covered engine and returns an uncovered engine to placement. An inconclusive probe keeps the hold. Engine monitoring probes again every `recovery.readmit_every` monitor intervals.

[Inference probe producers](../telemetry/04-Failures.md#inference-probe-producers) gives the producer order on vLLM and the peer pairing on SGLang.

### Liveness

Every `recovery.liveness_every` monitor intervals, the router probes `/health` on each engine except ejected and draining ones, and ejects an engine after `recovery.liveness_misses` consecutive misses. A probe that waits out the control pool leaves the miss count unchanged. A successful probe resets the miss count and clears the connection, timeout and overload streaks. On an engine in timed quarantine that meets the profile-match rule, it also ends the quarantine.

On a fleet with `engine_contract`, the same sweep checks the process identity, attestation and profile generation of each engine that answers. It ejects an engine whose process start changed or whose identity it cannot verify. `recovery.liveness_every: 0` stops the health probes that eject an engine. A fleet with an `engine_contract` still checks process identities every 10 monitor intervals, and ejects no engine for a silent `/health`.

A refused connection takes the engine out of placement at once. This holds for the sweep, for any other health probe, and for every request leg, inference probe and tokenizer call. Nothing listens, so the attested process may be gone. The router sends the engine key to that address only after the attestation verifies again. A new connection whose identity check finds another process start, or cannot read one, counts as a refused connection, and carries neither the key nor the request. A refused `/health` counts as one liveness miss, not an ejection. It does not skip `recovery.liveness_misses`, and it does not require a whole-wave restart. The next sweep's `/health` 200 runs the identity check. The check returns the engine to placement when the same process attests. It ejects the engine with cause `process_identity` when the process changed.

The router reads a vLLM engine's version from `/version` and its process start from `/metrics`. It reads an SGLang engine's version from `/server_info` and its process start from the attestation sidecar.

### Last-engine protection

Coverage keeps the last engine for a role serving. An uncovered engine stays in placement in three cases. It drifts past its profile. A failure would start a timed quarantine or an inference hold. A health or inference probe fails. When another engine's ejection or drain leaves a held engine uncovered, the hold ends and the engine returns to placement.

Five causes eject an engine whether or not it is covered. They are a connection-class streak, missed liveness probes, a changed or unverifiable process identity, a profile generation mismatch, and a failed SGLang role switch.

At zero serving capacity, `/ready` and new completion requests return HTTP 503.

### Failure quarantine

With `recovery.failure_quarantine_s` above `0`, a [covered](#failure-evidence) engine whose request leg fails leaves placement for a timed quarantine. [Hold kinds](../telemetry/04-Failures.md#hold-kinds) lists what starts and ends a timed quarantine and an inference hold.

### Clearing failure evidence

A successful answer resets the streaks of the classes it shows to be healthy:

| Successful response | Failure evidence cleared |
| --- | --- |
| 4xx response other than 401, 408 or 429 | Connection and inference-status |
| Health 200 | Connection, timeout, overload, and liveness |
| Prefill with an extracted KV handoff | Connection, inference-status, and KV-handoff |
| Decode stream reaching its terminal marker | Connection, inference-status, and stream |
| Passing inference probe or validated readmission | Connection, inference-status, KV-handoff, and stream |

A health 200 or a passing inference probe that meets the profile-match rule also lifts the engine's ejection and hold. An engine awaiting an inference probe keeps its hold until that probe passes.

### Peer memory release

Peer release applies to vLLM engines that share a host and exchange KV through CUDA IPC. Each engine maps the KV memory of its host peers, and a stopped engine's GPU memory stays allocated while a peer holds its mapping. SGLang engines need no release.

This applies with the CUDA IPC cache off and UCX 1.22 or later in the engine image. A consumer unmaps the memory of each producer that is idle for longer than `engine_ttl`. The consumer does this when it starts a handshake or sends a KV lease heartbeat. When `runtime.environment` turns `UCX_CUDA_IPC_CACHE` off with `n`, `no` or `0`, the engine launcher sets `engine_ttl` to 60 seconds for an engine with CUDA IPC peers. The router's release rounds trigger this check. Each round sends every live KV consumer a transfer probe from another live producer.

`UCX_CUDA_IPC_CACHE` in `runtime.environment` chooses how CUDA IPC engines behave:

- At `y`, the UCX default, a stopped peer's GPU memory stays mapped until a wave restart. Transfers from a restarted or idle-evicted producer go through the cached mapping.
- At `n`, `no` or `0`, with UCX 1.22 or later, release rounds free that memory. Each transfer from a restarted or idle-evicted producer then maps and unmaps the producer's KV memory. Transfers and decoding slow while the engines serve, until the engines restart.

`launch.peer_release` reports whether a vLLM engine releases a stopped peer's memory. The engine's attestation holds it, and so does the image check's [`checked.json`](../configuration/05-Engine-Launch.md#runtime-launch-records-and-image-verification). It is `true` for an engine with zero CUDA IPC peers, and for an engine with UCX 1.22 or later and the CUDA IPC cache off. It is `false` for every other CUDA IPC engine.

#### Release rounds

On a vLLM fleet under `recovery.engine_restart_policy` `individual`, the router runs release rounds for each engine out of placement. The rounds run 65, 125, 245, 485, 965, 1925 and 3845 seconds after a start point. The start point is the engine's ejection. When no schedule is running, it is the engine's removal from the fleet. It is also the engine's entry into lifecycle state `drained`, `deadline_exceeded`, `validating` or `blocked`. Each change between those states starts the schedule again.

A consumer's probe can fail on the producer leg, fail to connect to the consumer, wait out the control pool, or raise an error. The router then retries that consumer once, 5 seconds later, through the next producer. A consumer with zero other live producers gets a logged warning to recover with a whole-wave restart. It waits for the next round. `/narwhal/state` reports the rounds of each engine in the fleet in [`peer_release`](../http-api/05-Live-State.md#peer_release).

#### Startup wait

A vLLM engine started by `narwhal-engine` gives its peers time to release memory before vLLM measures the GPU. It checks free memory every 5 seconds, logging `waiting for KV peers to release it`, until free memory reaches the share that `--gpu-memory-utilization` requests or 180 seconds pass. That wait spans the first two release rounds after an ejection.

#### Whole-wave fallback

With `engine_contract` set and the `individual` restart policy, `narwhal-check` warns about each producer that shares a host with a KV consumer that cannot release a stopped producer's memory. A consumer cannot release when its `launch.peer_release` attestation is `false`, missing or unreadable. It also cannot release when the fleet has no other producer to send it a release probe. Recover a crashed engine in either layout with a [wave restart](../operate/03-Restart-Engines.md#restart-an-engine-wave).

### Transfer state refresh

On SGLang, a decode engine keeps the transfer endpoint it learned from each prefill engine until the decode engine switches roles. A prefill engine opens a new endpoint every time it enters prefill. After a producer re-enters prefill, a decode engine that took handoffs from its earlier prefill period holds a stale endpoint. Handoffs between the two time out after 30 seconds.

A decode engine becomes stale for a producer when it takes a handoff from an earlier prefill period of that producer. It starts out stale for every producer until the router first switches it. The router refreshes a stale decode engine by switching it to prefill and back:

- At startup, after checking engine identities, the router refreshes each idle stale decode engine.
- Each monitoring pass refreshes one idle stale decode engine. When a producer has no fresh decode engine, the pass holds the stale decode engine with the fewest decode requests out of new placements. It refreshes that engine when its requests finish.

Placement steers around stale pairs in the meantime. A decode leg goes to a decode engine that is stale for its producer only when every other decode engine is stale for it too. Prefill prefers producers that a fresh decode engine can take.

## Readmission and drains

How an ejected engine returns depends on the fleet's engine contract and restart policy. The router probes `/health` on each ejected engine every `recovery.readmit_every` monitor intervals.

With `engine_contract` set and `recovery.engine_restart_policy` `individual`, automatic recovery starts when an ejected engine's `/health` returns HTTP 200 and its attestation sidecar responds. It runs the [lifecycle readmission checks](../http-api/07-Handoff-and-Lifecycle.md#post-narwhallifecyclereadmit) in order. The checks need a complete `engine_contract`. On SGLang, the fabric check pairs the engine with the first live engine in the opposite role. It fails when there is none.

An engine that fails the checks stays blocked. While it stays blocked, the router runs its recovery again 5, 10, 20 and 40 seconds later, then every 60 seconds. A check can fail while the engine's node or fabric comes back, for example a fabric leg that sent no frames. The same check can pass on a later try. Each failure logs `held <engine> out: recovery validation failed: <reason>; trying again in <n>s`.

An operator's readmission or drain takes the engine out of this schedule. The other ejected engines keep recovering one at a time while at least one engine remains in placement. When zero engines remain in placement, recovery runs as one [whole wave](../operate/03-Restart-Engines.md#recover-loss-of-every-placement-peer), and a blocked member holds the wave. Under the `whole_wave` policy, any ejection holds the fleet for a managed wave restart.

With `engine_contract` unset, automatic recovery checks health, or reruns the inference probe for an inference suspect, and matches profiles to the live process identity.

Profile checks cover every loaded variant. With `engine_contract` set, profile digests must match the verified attestation's [process generation](../configuration/01-Fleet-Schema.md#attestation). A profile mismatch excludes the engine from recovery, readmission and takeover. The router reads `profiles.path` when it starts and when an engine joins.

An operator drain holds through healthy responses, resume and takeover until readmission clears it.

## Retries

An admitted request that fails transiently before it shows any output retries within its original deadline. It retries on engines whose legs have not failed for it, up to `serving.max_attempts` attempts. Each retry spends one credit from a router-wide pool of `serving.retry_budget` credits. Each successful original request adds `serving.retry_replenish` credits. Under the defaults, a request retries once from a pool of 10 credits. [Retries](../http-api/03-Backend-and-Failures.md#retries) gives the placement rules and the failures that retry.

## Durable control-plane state

Each monitoring pass writes a state handoff. The handoff records the membership snapshot, engine roles, ejections, lifecycle holds, inference-verification holds with their recorded producers, consolidation risk, counters, and the lease holder. The router replaces the handoff file atomically, so a failed write leaves the previous handoff in place. It writes each handoff in a worker thread, so a slow disk does not delay requests. An earlier handoff never replaces a later one.

`narwhal-serve --resume` applies a saved handoff when its schema and engine restart policy match the fleet. A saved [membership](../http-api/07-Handoff-and-Lifecycle.md#membership-in-the-handoff) at generation 1 or higher replaces the fleet file's engines. Without one, the router applies the handoff only if the handoff's engine list matches the fleet file's `engines`. With `engine_contract` configured, the handoff must also hold an accepted process identity for every engine it counts as available. Pinned engines take their configured roles, and saved ejections are probed for readmission at once. A saved inference suspect that another engine covers returns as an ejected engine due for a readmission probe. An engine that was validating for readmission when the router wrote the handoff resumes as `blocked`.

[Activating replacement profiles](../operate/03-Restart-Engines.md#activating-replacement-profiles) loads fresh measurements and keeps lifecycle holds and drain identities.

A warm standby router, started with `--standby-of`, shadows the primary's handoff and reports not ready until it claims the expired shared lease. A load balancer that checks `/ready` therefore routes to the serving router. The shipped HAProxy configuration keeps only the router that controls the fleet in rotation. It holds new requests while no router controls the fleet. [Configuring the client path](../operate/01-Start-Routers.md#configuring-the-client-path) describes this. [Standby takeover and lease fencing](../cli/Serve.md#standby-takeover-and-lease-fencing) gives the takeover conditions.
