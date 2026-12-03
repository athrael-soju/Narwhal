---
description: The symptoms that a fleet reports, the troubleshooting page for each, and the pages by the part of a fleet that fails.
hide:
  - toc
---

# Troubleshooting

!!! note

    This section covers a fleet that does not deploy or does not serve as expected. To save the logs, state and configuration of a fleet before a repair, see [Collecting diagnostics](../operate/diagnostics.md).

Find what you see in the first column, then follow the page that covers it:

| Symptom | Reported by | Page |
| --- | --- | --- |
| `narwhal: deploy run: <host>: <problem>` before the first stage | `narwhal deploy run` on SSH hosts | [Deployment stages](deploy.md#run-stops-before-the-first-stage) |
| A stage ends `failed` or `timeout` | `narwhal deploy run` and `narwhal deploy status` on SSH hosts | [Deployment stages](deploy.md#a-stage-stops-the-run) |
| A live check is `changed`, `gone`, `restarted, not checked` or `unreadable`, and `status` exits with status 3 | `narwhal deploy status` on SSH hosts | [Deployment stages](deploy.md#status-reports-a-degraded-fleet) |
| `Stalled` is `True`, or `Ready` is `False` with the reason `EngineNodeNotReady` or `EnginesHeld` | The conditions of the NarwhalFleet | [Kubernetes fleets](kubernetes.md) |
| `<stage> failed:` or `<run directory>: degraded` | `narwhal deploy run` and `status` with `--target local` | [Local fleets](local.md) |
| An engine is `out of placement` with the flag `ejected` or `quarantined` | `narwhal fleet status` | [Engines](engines.md#an-engine-is-ejected) |
| An engine is listed under `Differs from the fleet file:` as `blocked` | `narwhal fleet status` | [Engines](engines.md#an-ejected-engine-does-not-return) |
| `readmit <engine> at <router>: refused: <reason>` | `narwhal fleet readmit` | [Engines](engines.md#a-readmission-request-is-refused) |
| An engine is listed under `probation` | `/narwhal/state` | [Engines](engines.md#an-engine-is-on-probation) |
| `narwhal-serve` exits with `configure router from`, `load fleet` or `a startup check failed` | `narwhal-serve` on stderr | [Routers and failover](routers.md#narwhal-serve-exits-before-it-serves) |
| HTTP 503 with `"status": "not_ready"` and a `reason` | `/ready` of a router | [Routers and failover](routers.md#ready-answers-http-503) |
| `"status": "fenced"` | `/health` of a router | [Routers and failover](routers.md#the-router-is-fenced) |
| `no router stands by to take over` | `narwhal fleet status` | [Routers and failover](routers.md#the-active-router-has-no-standby) |
| Two routers report `narwhal_router_ready` 1, and `NarwhalMultipleRoutersReady` fires | The router metrics and alerts | [Routers and failover](routers.md#two-routers-are-ready) |
| HTTP 429 with the error type `server_overloaded_error` | A completion response | [Requests and latency](requests.md#http-429-with-a-projected-ttft) |
| HTTP 503 with the error type `not_ready`, `standby`, `backend_unavailable` or `no_schedulable_engines` | A completion response | [Requests and latency](requests.md#http-503-with-router-is-not-ready) |
| HTTP 504 | A completion response | [Requests and latency](requests.md#http-504) |
| HTTP 502 | A completion response | [Requests and latency](requests.md#http-502) |
| `narwhal_slo_met_total` rises more slowly than `narwhal_served_total` | The router metrics | [Requests and latency](requests.md#requests-complete-outside-the-slo) |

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

    Completion requests return HTTP 400, 404, 413, 429, 502, 503 or 504, or complete outside the SLO.

</div>
