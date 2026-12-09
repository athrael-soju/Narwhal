---
description: The lease, health and metrics routes of narwhal-witness, with the signed headers, request fields, response fields and status codes.
type: reference
---

# Witness routes

`narwhal-witness` serves six routes: `GET /lease`, `POST /lease/acquire`, `POST /lease/renew`, `POST /lease/release`, `GET /health` and `GET /metrics`. The routers of a pair call the four lease routes to elect the primary. For how the routers use the lease, see [Router lease and failover](../../concepts/router-failover.md). For the options of the command, see [`narwhal-witness`](../cli/narwhal-witness.md).

The witness listens on `127.0.0.1` and port `8470` unless `--host` and `--port` say otherwise. It serves plain HTTP/1.1 and closes a connection that stays idle for 5 seconds. Every response to a `GET` or `POST` request carries `Cache-Control: no-store`. A `GET` or `POST` request for any other path returns HTTP 404 with `{"error": "no such route"}`. The witness returns HTTP 501 for any other method.

## Request signature

The four lease routes accept only requests that are signed with the router control token. The witness reads the token from `NARWHAL_ROUTER_TOKEN` when it starts, and both routers must use the same value. `/health` and `/metrics` need no signature.

A signed request carries three headers:

| Header | Value |
| --- | --- |
| `X-Narwhal-Witness-Time` | Unix time of the request in seconds, with exactly six decimal places. |
| `X-Narwhal-Witness-Nonce` | 32 lower-case hexadecimal digits, new for each request. |
| `X-Narwhal-Witness-Signature` | `sha256=` followed by the hexadecimal HMAC-SHA256 of the request under the control token. |

The signed message is these six values joined by newline characters:

```text
narwhal.witness-request
<method>
<path>
<SHA-256 of the body, hexadecimal>
<X-Narwhal-Witness-Time>
<X-Narwhal-Witness-Nonce>
```

The path is the request path without a query string. A `GET` request signs the SHA-256 of an empty body.

The witness refuses a request with HTTP 401 and an `error` field in each of these cases:

| Case | `error` |
| --- | --- |
| A header is missing or malformed | `sign the request with the router control token` |
| The signature differs from the one the witness computes | `the request's signature does not match the router control token` |
| The request time is more than 30 seconds from the clock of the witness | The offset in seconds, and `synchronize the hosts' clocks` |
| A `POST` request was signed before the witness started | `the request was signed before the witness started: a possible replay` |
| The nonce was used before | `the request repeats a nonce: a replay` |
| The witness has 65,536 nonces that have not expired | `the witness holds too many recent nonces` |

The refusal of a request signed before the witness started also carries `started_at`, the Unix time at which the witness started. The router signs the request again with a time no earlier than `started_at` and sends it once more. It stops retrying when `started_at` is more than 30 seconds ahead of its own clock.

The witness keeps each nonce for 30 seconds after the time of its request.

## Response signature

Every response of a lease route carries `X-Narwhal-Witness-Signature`, including a refusal with HTTP 401. The value is `sha256=` followed by the hexadecimal HMAC-SHA256, under the control token, of these four values joined by newline characters. The first value is the literal `narwhal.witness-answer`:

```text
narwhal.witness-answer
<status code>
<SHA-256 of the response body, hexadecimal>
<X-Narwhal-Witness-Nonce of the request>
```

A router rejects a response whose signature does not match its request.

## Lease fields

The lease routes return these fields with HTTP 200 and HTTP 409. An HTTP 409 response adds `error`, the reason for the refusal.

| Field | Type | Meaning |
| --- | --- | --- |
| `epoch` | integer | Epoch of the lease, its fencing token. `0` before the first grant. |
| `holder` | string | Holder name of the latest grant. Empty before the first grant. |
| `router` | string | Router ID in the holder name: the text before its last colon, or the whole name when it has no colon. |
| `ttl_s` | number | Time to live (TTL) of the lease in seconds. |
| `remaining_s` | number | Seconds until the lease expires. Zero or negative for an expired or released lease, and `0.0` before the first grant. |
| `hold_s` | number | Seconds remaining before the witness can grant leases after starting without its state file. |

If the witness starts without its state file, it waits `--max-ttl` seconds before granting any lease. During that hold period, `POST /lease/acquire` returns HTTP 409 with `the witness started without its state`.

## Status codes

Each lease route below lists its own outcomes: HTTP 200 with the lease fields, HTTP 409 with the lease fields and `error`, and HTTP 400 or HTTP 503 with only `error`. Every lease route also refuses a request in these cases, before it runs the operation:

| Case | Status | Response |
| --- | :---: | --- |
| The request failed authentication | 401 | `error`, as in [Request signature](#request-signature). |
| The `Content-Length` is not a number from 0 to 4096 | 413 | `{"error": "body too long"}`. The response carries no signature, and the witness closes the connection. |
| The body of a `POST` request is not a JSON object | 400 | `{"error": "send a JSON object"}` |

## `GET /lease`

Returns the current lease. The request is signed and has no body.

| Outcome | Status | Response |
| --- | :---: | --- |
| Read | 200 | The lease fields |

```json
{
  "epoch": 1,
  "hold_s": 0.0,
  "holder": "router-a:8000:1",
  "remaining_s": 10.0,
  "router": "router-a:8000",
  "ttl_s": 10.0
}
```

## `POST /lease/acquire`

Grants the lease to a holder when the lease is free, released or expired, or when that holder already holds it.

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `holder` | string | Yes | Holder name, from 1 to 256 characters. |
| `ttl_s` | number | Yes | TTL in seconds, above zero and at most `--max-ttl`. |
| `after_epoch` | integer | No | Highest epoch that the caller has seen, zero or greater. The default is `0`. |

```json
{
  "after_epoch": 0,
  "holder": "router-a:8000:1",
  "ttl_s": 10
}
```

The epoch of a new grant is one above the larger of the stored epoch and `after_epoch`. A holder whose lease is unexpired keeps its epoch, and the lease expires `ttl_s` seconds after the request. The witness writes the grant to its state file before it responds, except when the holder of an unexpired lease acquires it again with the same `ttl_s`.

| Outcome | Status | `error` |
| --- | :---: | --- |
| Granted | 200 | |
| Another holder's lease is unexpired | 409 | `another router holds the lease` |
| The witness started without its state file and still holds | 409 | `the witness started without its state` |
| `holder` is invalid | 400 | `holder must be a nonempty string of at most 256 characters` |
| `ttl_s` is not a number | 400 | `ttl_s must be a number` |
| `ttl_s` is out of range | 400 | `ttl_s must be positive and at most the witness's <max ttl>s` |
| `after_epoch` is invalid | 400 | `after_epoch must be a nonnegative integer` |
| The witness could not write its state file | 503 | `cannot write witness state <path>: <reason>` |

The refusal of a second holder has this body:

```json
{
  "epoch": 1,
  "error": "another router holds the lease",
  "hold_s": 0.0,
  "holder": "router-a:8000:1",
  "remaining_s": 8.0,
  "router": "router-a:8000",
  "ttl_s": 10.0
}
```

## `POST /lease/renew`

Extends the unexpired lease of its holder to `ttl_s` seconds after the request. The epoch stays the same. The witness does not write a renewal to its state file.

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `holder` | string | Yes | Holder name of the grant. |
| `epoch` | integer | Yes | Epoch of the grant, 1 or greater. |
| `ttl_s` | number | Yes | TTL that the lease was acquired with. |

```json
{
  "epoch": 1,
  "holder": "router-a:8000:1",
  "ttl_s": 10
}
```

| Outcome | Status | `error` |
| --- | :---: | --- |
| Renewed | 200 | |
| The lease expired, was released, or has another holder or epoch | 409 | `the lease is not this holder's epoch` |
| `ttl_s` differs from the TTL of the grant | 409 | `renew with the ttl the lease was acquired with` |
| `epoch` is invalid | 400 | `epoch must be a positive integer` |
| `holder` or `ttl_s` is invalid | 400 | The same text as for `POST /lease/acquire` |

## `POST /lease/release`

Frees the lease of its holder, so that another router can acquire it at once. The witness writes the release to its state file before it responds.

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `holder` | string | Yes | Holder name of the grant. |
| `epoch` | integer | Yes | Epoch of the grant. |

```json
{
  "epoch": 1,
  "holder": "router-a:8000:1"
}
```

| Outcome | Status | `error` |
| --- | :---: | --- |
| Released | 200 | |
| The lease is already released, or has another holder or epoch | 409 | `the lease is not this holder's epoch` |
| `holder` or `epoch` is missing or has the wrong type | 400 | `give the holder and its epoch` |
| The witness could not write its state file | 503 | `cannot write witness state <path>: <reason>` |

The response to a release keeps the epoch and the holder, with `remaining_s` at `0.0`:

```json
{
  "epoch": 1,
  "hold_s": 0.0,
  "holder": "router-a:8000:1",
  "remaining_s": 0.0,
  "router": "router-a:8000",
  "ttl_s": 10.0
}
```

## `GET /health`

Returns HTTP 200 with `{"status": "ok"}` while the witness process serves. The route needs no signature.

## `GET /metrics`

Returns the witness metrics in Prometheus exposition format, with the content type `text/plain; version=0.0.4; charset=utf-8`. The route needs no signature. For each metric, see [Deployment and process metrics](../telemetry/process-metrics.md).
