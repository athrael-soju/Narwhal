---
description: Day-two tasks on a running fleet, the command or route for each, what the fleet needs for it, and the guide for each.
type: guide
hide:
  - toc
---

# Operate

These guides are for a fleet that already serves on SSH hosts or on Kubernetes. To bring a fleet up, see [Deploy](../deploy/index.md). To find the cause of a failure, see [Troubleshooting](../troubleshooting/index.md).

## Commands and routes

`narwhal fleet` sends each request to the router that controls the fleet. Run the commands from the directory that contains the fleet file, or add `--fleet FILE`. On SSH hosts, it connects to each router in the fleet file through an SSH forward and reads the control token from the secrets file. On Kubernetes, the fleet controller runs the request in a Job. For the options, see [`narwhal fleet`](../reference/cli/fleet.md).

The three tasks with a route have no command. Send the request to the router that controls the fleet, with the control token as a bearer token.

Check state. These commands leave the fleet as it is:

| Task | Command | The fleet needs |
| --- | --- | --- |
| Read the routers, the lease and the engines | `narwhal fleet status` | A fleet file, or `--router` |
| Read the deployment stages and live checks | `narwhal deploy status` | The run directory of `narwhal deploy run` |

Take an engine out of placement and return it. The engine stays a member:

| Task | Command or route | The fleet needs |
| --- | --- | --- |
| Drain one engine, readmit it | `narwhal fleet drain`, `narwhal fleet readmit` | `individual` restart policy, a complete engine contract, no other engine out of service |
| Drain every engine as one wave | `POST /narwhal/lifecycle/drain` | A complete engine contract |
| Readmit a wave | `narwhal fleet readmit` with every engine of the wave | A drained or blocked wave whose engines run new processes |

Change the membership of the running router. The fleet file stays as it is:

| Task | Command or route | The fleet needs |
| --- | --- | --- |
| Add one engine | `POST /narwhal/engines` | `individual` restart policy, a complete engine contract, no engine out of service, a profile for the new engine |
| Remove one engine | `DELETE /narwhal/engines/<engine>` | `individual` restart policy, a complete engine contract, no other engine out of service |
| Return the fleet to its fleet file | `narwhal fleet reset` | The run directory of `narwhal deploy run` |

Restart, upgrade and collect:

| Task | Command | The fleet needs |
| --- | --- | --- |
| Restart engines, start a stopped router, upgrade | `narwhal deploy run` | The run directory of `narwhal deploy run` |
| Collect a diagnostic bundle | `narwhal diagnostics collect` | A router that the workstation reaches |

Under the `individual` restart policy, drain one engine and readmit it before draining another. The router rejects a drain while any other engine is out of service. See [Draining and readmitting engines](drain.md).

On Kubernetes, the workstation needs write access to the NarwhalFleet, as in [Helm chart installation](../deploy/helm-chart.md#grant-write-access-to-the-fleet). `narwhal fleet watch` and `drain --wait` work on SSH hosts only.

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

    Move a fleet to a new release, and upgrade the Helm chart and its custom resource definition (CRD).

-   [Collecting diagnostics](diagnostics.md)

    ---

    Save router snapshots and run files in a redacted bundle, and reach a host of the fleet.

</div>
