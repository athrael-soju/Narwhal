---
description: The troubleshooting pages, by the part of a fleet that reports the failure.
hide:
  - toc
---

# Troubleshooting

!!! note

    This section covers a fleet that does not deploy or does not serve as expected. To save the logs, state and configuration of a fleet before a repair, see [Collecting diagnostics](../operate/diagnostics.md).

<div class="grid cards" markdown>

-   [Deployment stages](deploy.md)

    ---

    A stage of `narwhal deploy run` fails on SSH hosts.

-   [Kubernetes fleets](kubernetes.md)

    ---

    A NarwhalFleet does not reach the `Ready` condition.

-   [Local fleets](local.md)

    ---

    A fleet on one machine does not download, start or verify.

-   [Engines](engines.md)

    ---

    The router ejects an engine, quarantines it, puts it on probation or refuses its readmission.

-   [Routers and failover](routers.md)

    ---

    A router does not start, is not ready, is fenced or does not take over, or two routers are ready.

-   [Requests and latency](requests.md)

    ---

    Completion requests return HTTP 429, 502, 503 or 504, or complete outside the SLO.

</div>
