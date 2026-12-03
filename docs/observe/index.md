---
description: The live view, the monitoring stack, the Grafana dashboard and the request journal.
hide:
  - toc
---

# Observe

!!! note

    This section covers how to watch a fleet while it serves. To check the state of a fleet with a command, see [Checking fleet state](../operate/state.md). To collect logs and state for a report, see [Collecting diagnostics](../operate/diagnostics.md).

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
