---
description: The three deployment targets of narwhal deploy and the guide for each deployment task.
---

# Deploy

This section covers deploying a fleet with `narwhal deploy` and running a router without it. For a first fleet in the fewest steps, see [Get started](../get-started/index.md). For every option, see [`narwhal deploy`](../reference/cli/deploy.md).

## Targets

`--target` selects where the fleet runs. Each target has one guide that takes a fleet from nothing to serving and back down.

| `--target` | The fleet runs | Guide |
| --- | --- | --- |
| `ssh` (default) | On hosts that the workstation reaches over SSH | [Deploying to SSH hosts](ssh.md) |
| `kubernetes` | In a cluster, under the controller that the Helm chart installs | [Deploying to Kubernetes](kubernetes.md) |
| `local` | As processes on the workstation, from a dev template | [Running a local fleet](local.md) |

## Guides

<div class="grid cards" markdown>

-   [Running a local fleet](local.md)

    ---

    Start a fleet on one machine, send load through it and remove it.

-   [SSH host preparation](ssh-hosts.md)

    ---

    Prepare each host before `narwhal deploy init`.

-   [Deploying to SSH hosts](ssh.md)

    ---

    Write the fleet file, deploy the fleet to SSH hosts, check it and stop it.

-   [Helm chart installation](helm-chart.md)

    ---

    Install the CRD and the controller in a cluster.

-   [Deploying to Kubernetes](kubernetes.md)

    ---

    Apply a NarwhalFleet and follow its controller until the fleet serves.

-   [Rerunning a deployment](rerun.md)

    ---

    Change an input and run again, with the stages and measurements that the new run reuses.

-   [Qualifying the transfer fabric](fabric.md)

    ---

    Run `transfer-measure`, `cache-groups` and `fabric` alone and read their verdicts.

-   [Serving through a gateway](gateway.md)

    ---

    Register the routers as a Gateway API Inference Extension pool.

-   [Verifying a release](release.md)

    ---

    Check the release manifest and its signature, or build the images yourself.

-   [Running a router over existing engines](manual.md)

    ---

    Bring up engines, sidecars, profiles and `narwhal-serve` by hand from a router fleet file.

</div>
