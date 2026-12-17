---
description: The processes of a Narwhal fleet, the parts of the router and the path of one request from arrival to its journal row.
type: concept
---

# Architecture

A client sends one request to the router. A prefill engine processes the prompt and a decode engine generates the reply. To bring up a fleet, see [Deploy](../deploy/index.md).

## Disaggregated serving with role changes

A large language model (LLM) request has two phases. Prefill processes the prompt and builds the key-value (KV) cache. Decode generates the output tokens from that cache. The two phases load an engine differently, so a fleet can serve them on the same engines or on separate ones.

An aggregated fleet runs both phases on every engine, where they compete for the same compute.

![Requests pass through a round-robin router to four identical engines, and each engine serves both prefill and decode.](../assets/architectures/aggregated.svg)

A disaggregated fleet runs each phase on its own engines, and the prefill engine hands each request's KV cache to a decode engine. With a fixed split, one pool can sit idle while the other is overloaded.

![A phase-aware router sends requests to two fixed prefill engines, which hand the KV cache to two fixed decode engines.](../assets/architectures/static.svg)

A fleet can change the split by re-provisioning. Each role change then drains one engine and restarts it in the other pool.

![A planner resizes the pools by re-provisioning, and one engine drains and restarts while it moves to the decode pool.](../assets/architectures/coldswap.svg)

Narwhal changes the role of a running engine. The model weights stay loaded, new requests follow the new split, and the requests already on the engine finish there. For how the router decides each change, see [Role control](role-control.md).

![A controller reads load telemetry and relabels one engine from decode to prefill while its weights stay loaded, which changes the split from 2:2 to 3:1.](../assets/architectures/hotswap.svg)

## Processes of a fleet

| Process | Command | Purpose |
| --- | --- | --- |
| Router | `narwhal-serve` | Serves the completion routes for one model, places requests on prefill and decode engines, and runs role control and engine monitoring. |
| Engine | A vLLM, SGLang, TensorRT-LLM or llama.cpp server | Runs prefill or decode for the requests that the router sends to it. |
| Attestation sidecar | `narwhal-attest` | Runs beside one engine. It reports the engine's process and launch settings, and the prompt prefixes that the engine caches. |
| Standby router | `narwhal-serve` | Follows the primary's state. After the lease is released or expires, it acquires the lease and takes over. |
| Witness | `narwhal-witness` | Stores the router lease for a router pair that uses a witness. |

A fleet with one router needs only the router and the engines. A router pair also needs a lease and a load balancer that sends clients to the router whose `/ready` route returns HTTP 200. See [Router lease and failover](router-failover.md). On Kubernetes, the chart's controller creates and replaces these processes. See [Kubernetes controller](kubernetes-controller.md).

The engines of one fleet share a backend and a KV connector. For what each backend supports, see [Engine backends](../reference/backends.md).

## Path of one request

A request to `POST /v1/completions` or `POST /v1/chat/completions` passes through these steps. Each part of the router is named at the step where it first works on the request:

1. **Ingress.** The ingress middleware assigns the request an ID and a deadline of `serving.request_timeout_s` from its arrival. It rejects the request with HTTP 429 when the in-flight limit is reached or the router is saturated.
2. **Validation.** The router returns HTTP 503 while it is not ready. It rejects a body that is too large, is not valid JSON or specifies another model. It also rejects `n` or `best_of` above 1, because the prefill leg generates one token and the two legs would disagree on the sampling width.
3. **Arrival.** The router records the estimated prompt length and the requested output length as demand for the role controller, which uses it to move engines between prefill and decode. The estimate divides the characters of the text and tools by `engine.chars_per_token`, and adds the tokens of each image that the router estimates from its size, as in [Media prompt sizing](#media-prompt-sizing). The request then takes an admission seat or waits for one.
4. **Sizing.** The sizer asks the least busy live engine to tokenize the prompt, unless the prompt is already a list of token IDs. It hashes the token IDs into prefix blocks and looks up how many leading blocks each engine caches. See [Prefix residency](prefix-residency.md). When no engine counts a request with media within `engine.tokenize_timeout_s`, the sizer keeps the estimate.
5. **Prefill placement.** The scheduler prices the prefill engines for the request and picks one. In `predictive` admission mode, the router refuses the request when the projected time to first token exceeds the budget or no decode engine can take the request in time. See [Placement](placement.md) and [Admission and retries](admission.md).
6. **Prefill leg.** The engine client sends the body to the prefill engine with `max_tokens` set to 1, `stream` set to false and the fields of the KV connector. The router discards the token that the prefill engine returns.
7. **Decode placement.** The scheduler picks the decode engine. It avoids the engine that ran the prefill when another decode engine is available.
8. **Decode leg.** The engine client sends the original prompt to the decode engine with the handoff parameters and `stream` set to true. The decode engine takes the KV cache from the prefill engine and generates the output. See [KV handoff](kv-handoff.md).
9. **Relay.** The router relays the events of the decode stream to a streaming client as they arrive. For a request without `stream`, it collects the events and returns one JSON body.
10. **Outcome.** The router releases the request from both engines, counts the outcome, and queues a journal row with the engines, timings and attempts for the background writer.

With a concurrent connector, the router places the decode engine before the prefill leg starts, and both legs run at the same time.

When the prefill engine serves a request alone, the router in `predictive` admission mode refuses it only when its projected time to first token exceeds the budget. In place of the prefill leg, decode placement and decode leg, the router sends the request to the prefill engine as one streamed call, then relays or collects its events as in the Relay step. See [Sequential connectors](kv-handoff.md#sequential-connectors).

When an attempt fails before any output reaches the client, the router can run a new attempt on other engines. A failed leg also counts against its engine. See [Engine health](engine-health.md).

## Media prompt sizing

To count an image's tokens, an engine decodes the image and runs the model's image processor. The prefill and decode engines repeat that work during serving, so the router keeps a lightweight token estimator for arrival demand and for tokenization timeouts.

### Token estimate and online fit

The estimator sums three non-negative terms:

| Term | What it models | Starting value |
| --- | --- | --- |
| Per-request | Chat template overhead on media requests | `0` |
| Per-image | Framing tokens such as vision start and end markers | `2` |
| Per-pixel | Visual patch tokens | `1` token per 28×28 pixels (Qwen2-VL default) |

For a base64 `data:` URL, the router reads image width and height from the PNG, JPEG, GIF, or WebP header. Because image processors rescale inputs to a model-specific pixel range, configure `serving.media_min_pixels` and `serving.media_max_pixels` to match the model's processor limits (see [Serving](../reference/configuration/serving.md#media)). Without those settings, the router uses raw pixel counts, which over- or underestimates tokens for models that rescale images. When image dimensions are unreadable, such as at a web URL, the router substitutes `serving.media_max_pixels`, or 1,048,576 pixels if unset.

When `engine.tokenize` is `true`, the router updates the three terms from engine tokenize counts on requests whose image sizes it could read. It subtracts its text-and-tools estimate and runs a non-negative weighted least-squares fit that weights recent counts more heavily. Starting values carry a weight of 0.1 counts, so observed counts govern the fit once the router sees several image sizes. Two bounds stop a single unusual request, such as a tiny image, many tools, or a long system prompt, from shifting the estimate sharply:

- Observed counts are clamped to between 0.5× and 2× the current estimate.
- One count shifts the estimate for any image request by at most a factor of 1.5, plus or minus 1 token per image and 1 token per megapixel so a zero term can recover.

With `engine.tokenize` set to `false`, the three terms stay at their starting values.

### Tokenization timeouts and reporting

All tokenize attempts for a media request share one `engine.tokenize_timeout_s` deadline, because each engine decodes the media again:

- If an engine accepts the connection and misses the deadline, the sizer backs off from that engine without recording a failure and keeps the estimate.
- If an engine refuses the connection or returns a transient error, the sizer records a failure and tries another live engine while time remains. If every attempt fails or time expires, the sizer keeps the estimate instead of failing the request.

Each fallback increments `narwhal_media_length_estimates_total` and logs `estimated the length of <n> media prompts` at most once per minute. Each request's journal row records the length source in `input_len_source` and the arrival estimate in `input_estimate`. The router omits `usage` on non-streaming responses when only an estimate is available for a media prompt. See [Responses](../reference/http-api/completions.md#responses) for details, and [Request body](../reference/http-api/completions.md#request-body) for media body and pixel limits.

## Parts of the router

The router is one process with one event loop. The first four parts below serve each request. The role controller and the monitoring loop work between requests, and the journal records both:

- **Ingress**: The middleware that counts each completion request, enforces the in-flight limit and authenticates control requests.
- **Sizer**: The part that counts the prompt tokens of a request and matches the prompt against the prefix caches of the engines.
- **Scheduler**: The part that prices the engines for a request and picks one for each phase. It also keeps the list of engines that are excluded from placement.
- **Engine client**: The HTTP client that runs the prefill leg and the decode leg and probes engine health.
- **Role controller**: The part that estimates demand and moves engines between prefill and decode.
- **Monitoring loop**: The loop that runs role control, health checks, readmission and liveness sweeps. See [Monitoring loop](#monitoring-loop).
- **Journal**: The JSON Lines file that receives one row for each request and one row for each control event.

Every price comes from the engine profiles, which the deployment measures before the router starts. See [Profiles and cost models](profiles.md).

The router's HTTP server duplicates each listening socket across 16 file descriptors and runs a listener on each, because uvloop accepts only one new connection per listener on each event loop turn.

The router closes a client connection that stays idle for 620 s after a response. A client that sends a request as the router closes the connection loses the request, so the router keeps an idle connection open longer than AIPerf reuses one by default (300 s) and longer than the shipped HAProxy configuration keeps an idle connection to a router (`timeout server 10m`). In the `inferencePool` gateway mode, the Gateway connects to the routers directly and can keep an idle connection open longer than 620 s.

## Monitoring loop

The monitoring loop runs one pass every `controller.monitor_interval_s`. Only the router that controls the fleet runs it. Each pass runs these stages in order:

| Stage | Work |
| --- | --- |
| `controller` | Moves engines to a due [opening split](role-control.md#opening-split), restores a role that is below its minimum and runs one role evaluation when one is due. |
| `health` | Scores the decode timing of each engine against its profile. |
| `drains` | Records when the work that a role change left on an engine has finished. |
| `rollover` | Closes the measurement interval of the token timings. |
| `readmission` | Probes the ejected engines and readmits the ones that pass. |
| `transfer_refresh` | Refreshes the transfer state of decode engines whose handoff path is stale. |
| `liveness` | Probes every engine in service, on the passes that `recovery.liveness_every` selects. |
| `telemetry` | Updates the role floor state and logs the pool loads. |
| `handoff` | Publishes the control state for the standby router. |

A second loop refreshes the prefix cache views of the engines at the same interval, as the `residency` stage. Between passes, a request that is projected to miss its time to first token wakes the loop for an early role evaluation. With `controller.reactive.decode_recovery` set, a refusal for decode slot wait does the same.

A stage that raises an error counts as a failed pass. After `controller.monitor_failure_limit` consecutive failed passes, the router reports monitoring as degraded and stops placing new prefill work. `/ready` then returns HTTP 503 with a reason that starts with `monitoring degraded`. The first pass with no failure clears the state.

## What the operator observes

- `GET /narwhal/state` returns the live state of every part on this page: the pools, the loads, the last controller decision, the excluded engines and the monitoring stages. See [State route](../reference/http-api/state.md).
- `GET /metrics` exposes the same state as Prometheus metrics. See [Traffic metrics](../reference/telemetry/traffic-metrics.md).
- The journal has one row for each request with its prefill engine, its decode engine and its outcome. See [Request journal](../reference/files/journal.md).
