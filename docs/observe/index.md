---
description: What the live view, the monitoring stack and the dashboard each show, when to use which, and the page for each.
hide:
  - toc
---

# Observe

!!! note

    This section covers how to watch a fleet while it serves. To check the state of a fleet with a command, see [Checking fleet state](../operate/state.md). To collect logs and state for a report, see [Collecting diagnostics](../operate/diagnostics.md).

## Live view

`narwhal dev watch` for a local fleet and `narwhal fleet watch` for a fleet on SSH hosts draw the same terminal view. Each reads `/narwhal/state` and `/metrics` from the router that controls the fleet and redraws every second. The view shows the role, the router's requests and the health state of each engine, the time to first token and the time per output token over the last 30 seconds, the throughput, the role switches and the last decision of the role controller. It needs no Prometheus and keeps nothing after it exits. `narwhal fleet watch` does not reach the routers of a Kubernetes fleet.

## Monitoring stack

The monitoring stack is Prometheus and Grafana with the scrape configuration, the 17 alert rules and the dashboard that Narwhal ships. Every 5 seconds, Prometheus scrapes the routers, the engines that the router lists at `/narwhal/targets` and the attestation sidecars. It also scrapes the lease witness of a router pair and the measurement tools when their addresses are set. It sends firing alerts to an Alertmanager when one is set. The `monitoring` stage of `narwhal deploy run` starts the stack on SSH hosts, and the Helm chart runs it on Kubernetes. A local fleet and a fleet that you run by hand need `make observe`.

## Dashboard

The Narwhal Orchestrator dashboard in Grafana reads the history in Prometheus over a time range that you choose. Beyond the figures of the live view, it shows the share of requests within the SLO, the rate of each request outcome, the running requests, KV cache use and prefix cache hits that each engine reports, the role history of each engine, the alerts that fired, the deployment status and the lease of a router pair.

## Choose a view

- To watch role changes and load as they happen, from the workstation and without a monitoring stack, use the [live view](live-view.md).
- To look back over a time range, check the SLO, read the engines' own metrics and the alerts, or watch a Kubernetes fleet, use the [dashboard](dashboard.md).
- To reach Grafana, send alerts to an Alertmanager, or run the stack for a local fleet or a fleet that you run by hand, see [Setting up monitoring](monitoring.md).

<div class="grid cards" markdown>

-   [Setting up monitoring](monitoring.md)

    ---

    Run Prometheus and Grafana for a fleet on SSH hosts, on Kubernetes or beside a fleet that you run by hand.

-   [Reading the live view](live-view.md)

    ---

    Read each part of the terminal view that `narwhal fleet watch` and `narwhal dev watch` draw.

-   [Reading the dashboard](dashboard.md)

    ---

    Find the row and the panel of the Grafana dashboard that answers a question about the fleet.

-   [Request journal](../reference/files/journal.md)

    ---

    Look up the fields of the row that the router writes for each request.

-   [Traffic metrics](../reference/telemetry/traffic-metrics.md)

    ---

    Look up a metric that the router serves at `/metrics`.

-   [Alert rules](../reference/telemetry/alerts.md)

    ---

    Look up the expression and the meaning of a shipped alert.

</div>
