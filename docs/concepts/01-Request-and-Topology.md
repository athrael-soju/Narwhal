---
description: Engine contract, request execution, and fleet topology for Narwhal disaggregated serving.
---

# Request flow and fleet topology

## Engine contract

Every engine in a fleet meets the same contract:

- Speaks the configured inference-engine dialect.
- Produces and consumes compatible key-value (KV) cache.
- Sends KV to every peer eligible to receive it.
- Has measured prefill and decode performance profiles.
- Passes preflight validation before taking traffic.
- Passes readmission checks after a hold, drain, failure, or maintenance event, and before it joins a running fleet.

The fleet's `engine_contract` lists the [compatibility fields](../configuration/01-Fleet-Schema.md#engine-shape-and-compatibility-contract) that every engine must match.

### KV transfer for vLLM engines

A vLLM engine with the effective `kv_both` role transfers KV across the configured ring or mesh. Two steps come first. [Attestation capture](../deploy/05-Attest.md#capturing-the-attestation) reads the engine's inputs from the live process. Then [`narwhal-check`](../cli/Check.md) validates the attested process. The attestation sidecar binds the process to its image, NIXL connector and runtime features.

### KV transfer for SGLang engines

An SGLang engine transfers KV through the Mooncake connector, as its [runtime fields](../configuration/05-Engine-Launch.md#sglang-runtime-fields) set. It starts as prefill and changes roles at runtime. Both legs of a request carry the producer's bootstrap host and port from its attestation. The router gives the decode leg up to 30 seconds to return its first token.

## Engine membership

The router serves the engines in its membership snapshot, and each snapshot has a generation. Generation 0 holds the fleet file's `engines`. Each [join or removal](../operate/08-Joining-and-Removing-Engines.md) replaces the snapshot with the next generation. A joined engine starts in the `role` its join request sets, `decode` by default. A removed engine leaves after it drains. A resumed restart and a standby takeover adopt the snapshot from the [state handoff](../http-api/07-Handoff-and-Lifecycle.md#membership-in-the-handoff). A router started with resume off begins again at generation 0. `--resume` or `recovery.resume` turns resume on.

## Request execution

A completion request passes through these stages:

1. The request takes a seat under the [router in-flight limit](../configuration/02-Serving-and-Role-Control.md#in-flight-limit).
2. The router prices each eligible prefill engine from its profile over the prompt and its resident prefill requests, with [prefix-cache pricing](../configuration/02-Serving-and-Role-Control.md#prefix-cache-pricing) for cached prefixes.
3. With the default `serving.admission` of `predictive`, the router rejects a request in two cases. One is a request that fails the projected time to first token (TTFT) check on the cheapest available prefill path. The other is a request that fails the [decode admission check](../configuration/02-Serving-and-Role-Control.md#decode-admission-check).
4. On vLLM, the chosen prefill engine holds the prompt KV as the producer and returns a typed KV handoff. On SGLang, the router also places the decode leg and sends both legs together.
5. The router places the decode leg on a decode engine that serves it within the time per output token (TPOT) target. Among those engines it picks the one with the fewest resident prefill tokens. Ties go to the engine whose decode capacity has the smallest share in use with the leg. Decode capacity is the number of KV tokens an engine can serve within the TPOT target. The router estimates it from the engine's profile and corrects it with live decode timing. The chosen engine consumes the handoff and runs decode.
6. Tokens stream to the client.
7. The request journal records admission, placement, retries, transfers, timing, and the final outcome.

When every seat is taken, `serving.queue_capacity` sets the outcome. With a positive capacity and space in the queue, the request waits in a [bounded FIFO queue](../configuration/02-Serving-and-Role-Control.md#queue-waits) within `serving.queue_timeout_s` and its original deadline. A full queue, or the default capacity of `0`, gives a retryable refusal.

A [retry](../configuration/02-Serving-and-Role-Control.md#waiting-engine-seats-and-retries) reruns prefill and decode with a fresh KV handoff.

## Fleet topology

A fleet's topology sets how its engines divide prefill and decode work.

### Aggregated serving

Every engine does both prefill and decode, with local KV. Long prefills share a scheduler with decode batches.

![Four identical replicas, each serving prefill and decode.](../assets/architectures/aggregated.svg)

### Static disaggregation

A fixed prefill pool and a fixed decode pool serve requests. An operator changes pool membership by hand. To configure it, set each engine's `role` and set [`pin`](../configuration/01-Fleet-Schema.md#minimal-fleet-definition) to `true` on every engine.

![Two fixed prefill engines and two fixed decode engines.](../assets/architectures/static.svg)

### Adaptive cold-swap

Engines change pools by draining and relaunching. Capacity arrives after restart, weight load, and validation.

![One engine draining and restarting in the decode pool.](../assets/architectures/coldswap.svg)

A cold-swap move runs these steps:

1. Drain the engine.
2. Relaunch it in the new role.
3. Reload its weights.
4. Register its transfer peers.
5. Pass health validation.

Use cold-swap for traffic shifts longer than this sequence.

### Adaptive hot-swap

Dual-capability engines form logical prefill and decode pools. Hot-swap changes an eligible engine's scheduler role in place, while its weights stay loaded.

![One engine changing role while its weights remain resident.](../assets/architectures/hotswap.svg)

[Role-change guards](02-Role-Control.md#guards-on-role-changes) limit role changes:

- a cooldown
- a minimum dwell time
- confirmation rules
- minimum role floors
- a check on resident work
- exclusion of unhealthy engines
- exclusion of engines in a lifecycle event
