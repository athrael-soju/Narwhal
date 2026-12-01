---
description: Reference for the OpenAI-compatible completion routes and the health, metrics and control endpoints of a Narwhal router.
---

# Narwhal HTTP API reference

| To | Call |
| --- | --- |
| Send a completion request | [`POST /v1/completions`, `POST /v1/chat/completions`](http-api/01-Requests.md) |
| See the model that the fleet file configures | [`GET /v1/models`](http-api/04-Inspection.md#get-v1models) |
| Confirm the router is alive | [`GET /health`](http-api/04-Inspection.md#get-health) |
| Check readiness for client traffic | [`GET /ready`](http-api/04-Inspection.md#get-ready) |
| Scrape metrics | [`GET /metrics`](http-api/04-Inspection.md#get-metrics) |
| Discover engine scrape targets | [`GET /narwhal/targets`](http-api/04-Inspection.md#get-narwhaltargets) |
| Look inside the scheduler, controller, admission, and breaker | [`GET /narwhal/state`](http-api/05-Live-State.md#get-narwhalstate) |
| Hand state over to a standby router | [`GET /narwhal/handoff`](http-api/07-Handoff-and-Lifecycle.md#get-narwhalhandoff) |
| Check whether engines are draining or awaiting readmission | [`GET /narwhal/lifecycle`](http-api/07-Handoff-and-Lifecycle.md#get-narwhallifecycle) |
| Drain or readmit engines | [`POST /narwhal/lifecycle/drain`](http-api/07-Handoff-and-Lifecycle.md#post-narwhallifecycledrain), [`POST /narwhal/lifecycle/readmit`](http-api/07-Handoff-and-Lifecycle.md#post-narwhallifecyclereadmit) |
| List, join, or remove engines | [`GET /narwhal/engines`](http-api/08-Engine-Membership.md#get-narwhalengines), [`POST /narwhal/engines`](http-api/08-Engine-Membership.md#post-narwhalengines), [`DELETE /narwhal/engines/{iid}`](http-api/08-Engine-Membership.md#delete-narwhalenginesiid) |
| Browse the OpenAPI schema | `GET /openapi.json`, `GET /docs` |

A completion's refusals and status codes are in [Admission and responses](http-api/02-Admission-and-Responses.md), and its engine legs, timeouts and retries in [Backend execution and failures](http-api/03-Backend-and-Failures.md). [SLO attainment and demand accounting](http-api/06-SLO-and-Demand.md) covers the SLO and demand fields of `/narwhal/state`.

The `/metrics` response includes `narwhal_contract_info{contract="metrics",version="4"} 1`.

!!! warning
    Keep `/narwhal/state`, `/narwhal/targets`, `/narwhal/handoff`, `/narwhal/lifecycle`, `/narwhal/engines`, and the lifecycle action routes on your trusted control network.

    Of the serving endpoints in front of a router pair, the HAProxy load balancer answers `GET /narwhal/targets` and the chart's Gateway `HTTPRoute` answers it with HTTP `404`. On SSH hosts, the monitoring stack that `narwhal deploy` starts reads the engine targets through that HAProxy. On Kubernetes, the chart's Prometheus reads them through the Service `haproxy`. Any client that reaches HAProxy can read the engines' addresses.

## Control token

The routes that change membership, trust or lifecycle need the router's control token in an `Authorization: Bearer <token>` header:

- `POST /narwhal/engines` and `DELETE /narwhal/engines/{iid}`
- `POST /narwhal/lifecycle/drain` and `POST /narwhal/lifecycle/readmit`

A request without the token, or with another one, gets HTTP `401` with `WWW-Authenticate: Bearer`. The router answers before it checks whether it controls the fleet or reads the body. Every control route answers with the same body. The body names the token's setting and holds nothing of the request or the token:

```json
{
  "error": {
    "message": "this control route needs the router control token: send it as 'Authorization: Bearer <token>', the value of NARWHAL_ROUTER_TOKEN on the router",
    "type": "unauthenticated",
    "code": "router_token_required"
  }
}
```

The router compares the token in constant time. Every request outside the completion routes, other than a `GET`, `HEAD` or `OPTIONS`, is a control request and needs the token. An unknown control path without the token also gets `401`. With the token, a control request's body may hold at most 64 KiB. A longer body gets HTTP `413` when the router reads past that limit. Reads, completions, `/health`, `/ready` and `/metrics` need no token.

The router reads the token from `NARWHAL_ROUTER_TOKEN`. It refuses to start without a token of at least 32 random bytes: 64 hex digits or 43 base64url characters. It also refuses a token equal to the engine API key, which every engine holds. Generate one with:

```bash
python -c 'import secrets; print(secrets.token_hex(32))'
```

Both routers of a pair, and a fleet of one router, take the same token. On SSH hosts, `routerToken` in the [secrets file](configuration/04-Deployment-Inputs.md#the-secrets-file) gives it to the routers, and a [`NarwhalFleet`](deploy/Kubernetes.md) gives it to the routers from the Secret `spec.controlTokenSecret` names. [`narwhal fleet`](cli/Fleet.md) reads it from the secrets file on SSH hosts, and on Kubernetes its router-check Job reads it from that Secret.
