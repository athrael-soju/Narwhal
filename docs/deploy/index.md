---
description: The starting material, the narwhal deploy target and the procedure for each way to bring up a fleet.
type: guide
---

# Deploy

Choose a procedure by what you start from. `narwhal deploy` brings up the engines and the routers on one of three targets, which `--target` selects. Over engines that already run, you start the router manually. For the complete option reference, see [`narwhal deploy`](../reference/cli/deploy.md).

## Targets

| You start from | `--target` | The fleet runs | Procedure |
| --- | --- | --- | --- |
| GPU hosts that the workstation reaches over SSH | `ssh` (default) | On those hosts | [SSH host preparation](ssh-hosts.md), then [Deploying to SSH hosts](ssh.md) |
| A Kubernetes cluster with GPU nodes | `kubernetes` | In the cluster, under the controller that the Helm chart installs | [Helm chart installation](helm-chart.md), then [Deploying to Kubernetes](kubernetes.md) |
| One Linux, WSL2 or Apple silicon macOS machine | `local` | As processes on the workstation, from a dev template | [Running a local fleet](local.md) |
| Engines that your own automation already runs | None | On those engines, behind a router that you start manually with `narwhal-serve` | [Running a router with existing engines](manual.md) |

Each `narwhal deploy` procedure takes a fleet from nothing to serving and back down.

## Guides

The other guides cover a deployed fleet and its release:

<div class="grid cards" markdown>

-   [Rerunning a deployment](rerun.md)

    ---

    Change an input and run again, with the stages and measurements that the new run reuses.

-   [Qualifying the transfer fabric](fabric.md)

    ---

    Run `transfer-measure`, `cache-groups` and `fabric` alone and read their verdicts.

-   [Gateway API and Istio](../integrations/gateway.md)

    ---

    Expose a Kubernetes fleet with an `HTTPRoute` or a Gateway API Inference Extension pool.

-   [Verifying a release](release.md)

    ---

    Check the release manifest and its signature, or build the images yourself.

</div>
