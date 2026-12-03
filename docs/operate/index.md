---
description: Day-two tasks on a serving fleet and the guide for each.
hide:
  - toc
---

# Operate

!!! note

    This section covers a fleet that already serves on SSH hosts or on Kubernetes. To bring a fleet up, see [Deploy](../deploy/index.md). To find the cause of a failure, see [Troubleshooting](../troubleshooting/index.md).

Most of these tasks use `narwhal fleet`, which sends each request to the router that holds the lease. For its options, see [`narwhal fleet`](../reference/cli/fleet.md).

<div class="grid cards" markdown>

-   [Checking fleet state](state.md)

    ---

    Read the routers, the lease, the membership and the deployment stages of a fleet.

-   [Draining and readmitting engines](drain.md)

    ---

    Take an engine out of placement and return it after its readmission checks pass.

-   [Restarting engines](restart-engines.md)

    ---

    Restart one engine, or every engine as one wave, under each restart policy.

-   [Adding and removing engines](membership.md)

    ---

    Change the engine membership of a running router and return it to the fleet file.

-   [Recovering a router](routers.md)

    ---

    Follow a takeover by the standby, restart a router and recover a fenced router.

-   [Upgrading a fleet](upgrade.md)

    ---

    Move a fleet to a new release, and upgrade the Helm chart and its CRD.

-   [Collecting diagnostics](diagnostics.md)

    ---

    Save router snapshots and run files in a redacted bundle, and reach a host of the fleet.

</div>
