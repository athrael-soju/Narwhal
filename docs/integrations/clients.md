---
description: Connect OpenAI SDKs and HTTP clients to a Narwhal router, handle streaming errors and retries, send images on vLLM, and follow backend request rules.
type: guide
---

# OpenAI-compatible clients

Narwhal exposes OpenAI-compatible completion endpoints on the router, HAProxy, or a Kubernetes Gateway. Standard OpenAI client libraries work without custom plugins once you point their base URL at your fleet.

For every validation rule, status code, and error payload, see [Completion routes](../reference/http-api/completions.md).

## Endpoints and base URLs

Clients use these public routes (HAProxy and the Gateway `HTTPRoute` return HTTP 404 for `/narwhal/*` control routes):

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/v1/chat/completions` | Chat completion requests |
| `POST` | `/v1/completions` | Text completion requests |
| `GET` | `/v1/models` | Served model metadata |
| `GET` | `/health` | Router liveness check |
| `GET` | `/ready` | Router readiness check (HTTP 200 when serving, 503 otherwise) |

Point your client's base URL at `/v1` on the fleet's entry point:

- **Local fleet**: `http://127.0.0.1:18000/v1` (default port base)
- **SSH single router or tunnel**: `http://127.0.0.1:18000/v1` (via `narwhal deploy tunnel`) or the router host URL
- **SSH router pair**: HAProxy HTTP or TLS URL (`spec.ssh.loadBalancer.tls.url`)
- **Kubernetes**: Port-forwarded `svc/haproxy` or your [Gateway API](gateway.md) listener URL

!!! warning

    Narwhal routers, HAProxy, and the Gateway examples do not authenticate completion clients. Put an authenticating proxy in front of the fleet before exposing completion routes outside a private network. See [Security model](../concepts/security.md#client-requests).

## Connect with the OpenAI Python SDK

Set `base_url` to your router's `/v1` URL and set `model` to the fleet's served model name (`spec.engines.model.name`). Pass any non-empty string for `api_key` if you do not have an authenticating proxy in front of Narwhal:

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:18000/v1",
    api_key="unused",
)

response = client.chat.completions.create(
    model="served-model",
    messages=[{"role": "user", "content": "Explain KV cache disaggregation in two sentences."}],
    max_tokens=128,
)
print(response.choices[0].message.content)
```

Send an `x-request-id` header when you want to correlate client logs with Narwhal's request journal. The router forwards your header to the engines, records it as `client_rid`, and returns its own assigned ID in the response's `x-request-id` header.

## Use HTTP/1.1 through HAProxy

Narwhal's HAProxy listeners on both SSH router pairs and Kubernetes accept HTTP/1.0 and HTTP/1.1 only. Over TLS, HAProxy advertises only `http/1.1` via Application-Layer Protocol Negotiation (ALPN).

- Clients that offer both `h2` and `http/1.1` negotiate HTTP/1.1 automatically.
- Clients configured for HTTP/2-only fail ALPN negotiation or receive `HTTP/1.1 405 Method Not Allowed` if they send an HTTP/2 connection preface.
- If you need HTTP/2 client connections on Kubernetes, terminate them at a [Gateway API Gateway](gateway.md).

## Handle streaming errors and retries

### Mid-stream errors

When `stream: true` is set, the router starts the server-sent events (`text/event-stream`) response with HTTP 200 before the decode engine finishes generating. If the request times out or an engine fails mid-stream, the router appends a final `data:` event with an `error` object:

- `error.type`: `"prefill"` or `"decode"` (the leg that failed)
- `error.code`: `"expired"` (passed `serving.request_timeout_s`) or `"failed"` (engine or transfer failure)
- `error.message`: Diagnostic summary with engine addresses redacted as `<engine>`

Inspect streamed chunks for an `error` payload instead of relying only on the HTTP status code.

### Retrying transient responses

Honor the `Retry-After` response header on retryable statuses:

| Status | Typical cause | Client action |
| --- | --- | --- |
| `429` | Queue full, event-loop saturation, or predictive admission refusal | Back off for `Retry-After` seconds and retry |
| `503` | Router not ready, standby router reached during failover, or no engine available | Back off for `Retry-After` seconds and retry |
| `504` | Request timeout, queue timeout, expired KV handoff, or engine timeout | Retry if idempotent and within caller budget |
| `400`, `404`, `413` | Invalid body, wrong `model`, or payload over `serving.max_request_bytes` | Fix the request before retrying |

## Send images on vLLM

Only [vLLM](vllm.md) accepts image content parts (`image_url`, `input_image`, `image_pil`) in `/v1/chat/completions`. Other backends return HTTP 400 for any media part.

- **Inline `data:` URLs**: Count toward `serving.max_request_bytes` after base64 expansion. With the default 4 MiB body limit, inline images are limited to roughly 3 MiB minus the rest of the JSON body. Raise `serving.max_request_bytes` for larger images.
- **Pixel limit**: Inline `data:` images may contain at most 178,956,970 pixels.
- **Remote HTTP/HTTPS URLs**: Allowed only when their host is listed in `spec.serving.mediaDomains` (or `serving.media_domains`).
- **Disallowed fields**: Omit `uuid` on content parts, and omit `media_io_kwargs` and `mm_processor_kwargs`.

## Request limits across backends

Because Narwhal runs prefill with `max_tokens=1` separately from decode, a few OpenAI fields are restricted across all backends or on specific engines:

- **All backends**: `n` and `best_of` must be at most 1. Without streaming, omit `audio` and keep `modalities` unset or `["text"]`.
- **vLLM**: Rejects `include_reasoning: false` and `vllm_xargs.*` handoff fields.
- **SGLang**: Rejects `return_token_ids`, `return_prompt_token_ids`, `return_meta_info`, `rid`, and `bootstrap_*` fields.
- **TensorRT-LLM**: Rejects `tool_choice` naming a specific function, `disaggregated_params`, and `prompt_token_ids`. Serves `max_tokens: 1` or `max_completion_tokens: 1` in a single prefill leg.
- **llama.cpp**: Rejects `id_slot`, `cache_prompt`, and `n_predict`.

For the full table of reserved fields and media checks, see [Backend fields](../reference/http-api/completions.md#backend-fields) and [Engine backends](../reference/backends.md).
