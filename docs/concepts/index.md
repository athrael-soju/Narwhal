---
description: The mechanisms of the router, the engines and the deployment commands, with the page that explains each.
---

# Concepts

This section explains how Narwhal decides: how the router serves a request, moves engines between roles and keeps a fleet available, and how the deployment commands qualify a fleet. For exact settings, routes, fields and metrics, see [Reference](../reference/index.md).

## Serving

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
