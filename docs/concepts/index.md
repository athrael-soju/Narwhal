---
description: The mechanisms of the router, the engines and the deployment commands, with the page that explains each.
---

# Concepts

Follow one completion request through the router, then one engine through its time in a fleet. Each step names the page that explains its mechanism. For exact settings, routes, fields and metrics, see [Reference](../reference/index.md).

## One request and one engine

A completion request meets the mechanisms in this order:

| Step | Mechanism |
| --- | --- |
| The ingress counts the request against the in-flight limit and rejects it while the router is saturated. | Admission |
| The router records the prompt length and the requested output as demand, then gives the request an admission seat or queues it. | Role control, admission |
| The router tokenizes the prompt and counts the leading prefix blocks that each engine caches. | Prefix residency |
| The scheduler prices the prefill engines and picks one. In `predictive` mode, the router refuses a request that would miss its time to first token or find no decode slot. | Placement, admission |
| The prefill engine fills the KV cache, the scheduler picks a decode engine, and the decode engine takes the cache through the KV connector. | Placement, KV handoff |
| A failed leg counts against its engine, and the router can run a new attempt on other engines. | Engine health, admission |

An engine attests through its sidecar before the router places work on it, when the fleet has an engine contract. The role controller then moves it between prefill and decode while its model weights stay loaded. Failed legs, missed liveness sweeps and decode drift put the engine on hold, on probation or out of placement, and a readmission check returns it. A drain, a join or a leave changes the engines in service. One router at a time holds the lease and runs these mechanisms. The prices that they use come from the profiles that the deployment measures before the fleet serves.

## Serving

These pages cover the mechanisms that act on a request.

<div class="grid cards" markdown>

-   [Architecture](architecture.md)

    ---

    The processes of a fleet and the path of one request through the router.

-   [Role control](role-control.md)

    ---

    How the role controller scores engine splits and moves engines between prefill and decode.

-   [Placement](placement.md)

    ---

    How the scheduler prices the engines and picks one for prefill and one for decode.

-   [Prefix residency](prefix-residency.md)

    ---

    How the router learns which prompt prefixes each engine caches and uses them in placement.

-   [Admission and retries](admission.md)

    ---

    How the router limits requests in flight, refuses requests that would miss the SLO and retries failed attempts.

-   [KV handoff](kv-handoff.md)

    ---

    How a prefill engine passes the KV cache of a request to a decode engine with each connector.

-   [Engine health](engine-health.md)

    ---

    How the router ejects, holds, verifies and readmits engines that fail or slow down.

</div>

## Fleet and deployment

These pages cover the engines in service, the router pair and the checks that a deployment runs before a fleet serves.

<div class="grid cards" markdown>

-   [Engine lifecycle and membership](engine-lifecycle.md)

    ---

    How engines drain, pass readmission checks, join and leave a serving fleet.

-   [Router lease and failover](router-failover.md)

    ---

    How a lease keeps one router in control and how the standby takes over.

-   [Engine attestation](attestation.md)

    ---

    How the sidecar of each engine proves the engine's process, launch settings and contract.

-   [Profiles and cost models](profiles.md)

    ---

    How measured prefill and decode curves become the prices that the router uses.

-   [Fabric qualification](fabric-qualification.md)

    ---

    How a deployment checks that the KV transfer network carries the planned handoffs.

-   [Deployment stages and reuse](deployment-stages.md)

    ---

    How the stage graph orders a deployment and decides which stages run again.

-   [Kubernetes controller](kubernetes-controller.md)

    ---

    How the controller reconciles a NarwhalFleet resource into a serving fleet.

-   [Security model](security.md)

    ---

    How the control token, the engine key and the trusted endpoints protect a fleet.

</div>
