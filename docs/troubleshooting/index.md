---
description: The symptoms that a fleet reports, the troubleshooting page for each, and the pages by the part of a fleet that fails.
type: troubleshooting
hide:
  - toc
---

# Troubleshooting

Use these pages when a fleet does not deploy or does not serve as expected. To save the logs, state and configuration of a fleet before a repair, see [Collecting diagnostics](../operate/diagnostics.md).

Find the first thing that you see, and follow its link. A deployment that stopped at a stage and a deployment that finished with a router that is not ready have different causes, so the table lists them apart.

| First thing that you see | Reported by |
| --- | --- |
| **The deployment stopped** | |
| [`narwhal: deploy run: <host>: <problem>` before the first stage](deploy.md#run-stops-before-the-first-stage) | `narwhal deploy run` on SSH hosts |
| [A stage ends `failed` or `timeout`](deploy.md#a-stage-stops-the-run) | `narwhal deploy run` and `narwhal deploy status` on SSH hosts |
| [`Stalled` is `True`, or the fleet has no status](kubernetes.md#read-the-fleets-conditions) | The conditions of the NarwhalFleet |
| [`<stage> failed:`](local.md) | `narwhal deploy run` with `--target local` |
| **The deployment finished, and the fleet does not serve** | |
| [HTTP 503 with `"status": "not_ready"` and a `reason`](routers.md#ready-returns-http-503) | `/ready` of a router |
| [`"status": "fenced"`](routers.md#the-router-is-fenced) | `/health` of a router |
| [`Ready` is `False` with the reason `EngineNodeNotReady`](kubernetes.md#an-engine-node-is-not-ready) | The conditions of the NarwhalFleet |
| [`Ready` is `False` with the reason `EnginesHeld`](kubernetes.md#the-routers-keep-engines-out-of-placement) | The conditions of the NarwhalFleet |
| [A live check is `changed`, `gone`, `restarted, not checked` or `unreadable`, and `status` exits with status 3](deploy.md#status-reports-a-degraded-fleet) | `narwhal deploy status` on SSH hosts |
| [`<run directory>: degraded`](local.md#status-reports-degraded) | `narwhal deploy status` with `--target local` |
| **A router** | |
| [`narwhal-serve` exits with `configure router from`, `load fleet` or `a startup check failed`](routers.md#router-startup-failures) | `narwhal-serve` on stderr |
| [`no router stands by to take over`](routers.md#the-active-router-has-no-standby) | `narwhal fleet status` |
| [Two routers report `narwhal_router_ready` 1, and `NarwhalMultipleRoutersReady` fires](routers.md#two-routers-are-ready) | The router metrics and alerts |
| **An engine** | |
| [An engine is `out of placement` with the flag `ejected`](engines.md#an-engine-is-ejected) | `narwhal fleet status` |
| [An engine is `out of placement` with the flag `quarantined`](engines.md#an-engine-is-quarantined) | `narwhal fleet status` |
| [An engine is listed under `Differs from the fleet file:` as `blocked`](engines.md#an-ejected-engine-does-not-return) | `narwhal fleet status` |
| [`readmit <engine> at <router>: refused: <reason>`](engines.md#a-readmission-request-is-refused) | `narwhal fleet readmit` |
| [An engine is listed under `probation`](engines.md#an-engine-is-on-probation) | `/narwhal/state` |
| **A completion request** | |
| [HTTP 429 with the error type `server_overloaded_error`](requests.md#http-429-with-a-projected-ttft) | A completion response |
| [HTTP 503 with the error type `not_ready` or `standby`](requests.md#http-503-with-router-is-not-ready) | A completion response |
| [HTTP 503 with the error type `backend_unavailable` or `no_schedulable_engines`](requests.md#http-503-with-no-engines-are-available-or-engine-capacity-is-unavailable) | A completion response |
| [HTTP 504](requests.md#http-504) | A completion response |
| [HTTP 502](requests.md#http-502) | A completion response |
| [`narwhal_slo_met_total` rises more slowly than `narwhal_served_total`](requests.md#requests-complete-outside-the-slo) | The router metrics |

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
