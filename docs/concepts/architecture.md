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
| Router | `narwhal-serve` | Serves the completion routes for one model, places each request on a prefill engine and a decode engine, and runs role control and engine monitoring. |
| Engine | A vLLM, SGLang, TensorRT-LLM or llama.cpp server | Runs prefill or decode for the requests that the router sends to it. |
| Attestation sidecar | `narwhal-attest` | Runs beside one engine. It reports the engine's process and launch settings, and the prompt prefixes that the engine caches. |
| Standby router | `narwhal-serve` | Follows the primary's state. After the lease is released or expires, it acquires the lease and takes over. |
| Witness | `narwhal-witness` | Stores the router lease for a router pair that uses a witness. |

A fleet with one router needs only the router and the engines. A router pair also needs a lease and a load balancer that sends clients to the router whose `/ready` route returns HTTP 200. See [Router lease and failover](router-failover.md). On Kubernetes, the chart's controller creates and replaces these processes. See [Kubernetes controller](kubernetes-controller.md).

The engines of one fleet share a backend and a KV connector. For what each backend supports, see [Engine backends](../reference/backends.md).

## Path of one request

A request to `POST /v1/completions` or `POST /v1/chat/completions` passes through these steps. Each part of the router is named at the step where it first works on the request:

1. **Ingress.** The ingress middleware assigns the request an ID and a deadline of `serving.request_timeout_s` from its arrival. It rejects the request with HTTP 429 when the in-flight limit is reached or the router is saturated.
2. **Validation.** The router returns HTTP 503 while it is not ready. It rejects a body that is too large, is not valid JSON or specifies another model. It also rejects `n` or `best_of` above 1, because the prefill leg generates one token and the two legs would disagree on the sampling width, and an output limit below the minimum output of the KV connector.
3. **Arrival.** The router records the estimated prompt length and the requested output length as demand for the role controller, which uses it to move engines between prefill and decode. The estimate divides the characters of the text and tools by `engine.chars_per_token`, and adds the tokens of each image that the router estimates from its size, as in [Prompt length of media](#prompt-length-of-media). The request then takes an admission seat or waits for one.
4. **Sizing.** The sizer asks the least busy live engine to tokenize the prompt, unless the prompt is already a list of token IDs. It hashes the token IDs into prefix blocks and looks up how many leading blocks each engine caches. See [Prefix residency](prefix-residency.md). When no engine counts a request with media within `engine.tokenize_timeout_s`, the sizer keeps the estimate.
5. **Prefill placement.** The scheduler prices the prefill engines for the request and picks one. In `predictive` admission mode, the router refuses the request when the projected time to first token exceeds the budget or no decode engine can take the request in time. See [Placement](placement.md) and [Admission and retries](admission.md).
6. **Prefill leg.** The engine client sends the body to the prefill engine with `max_tokens` set to 1, `stream` set to false and the fields of the KV connector. The router discards the token that the prefill engine returns.
7. **Decode placement.** The scheduler picks the decode engine. It avoids the engine that ran the prefill when another decode engine is available.
8. **Decode leg.** The engine client sends the original prompt to the decode engine with the handoff parameters and `stream` set to true. The decode engine takes the KV cache from the prefill engine and generates the output. See [KV handoff](kv-handoff.md).
9. **Relay.** The router relays the events of the decode stream to a streaming client as they arrive. For a request without `stream`, it collects the events and returns one JSON body.
10. **Outcome.** The router releases the request from both engines, counts the outcome, and queues a journal row with the engines, timings and attempts for the background writer.

With a concurrent connector, the router places the decode engine before the prefill leg starts, and both legs run at the same time.

When an attempt fails before any output reaches the client, the router can run a new attempt on other engines. A failed leg also counts against its engine. See [Engine health](engine-health.md).

## Prompt length of media

To count the tokens of an image, an engine decodes the image and runs the image processor of the model, which the prefill and decode engines do again later. The router estimates the media tokens of a request before that count, and in place of a count that takes too long. The estimate has three parts:

- A part for each request with media, for the tokens that the chat template adds. It starts at 0.
- A part for each image, for tokens such as the vision start and end tokens. It starts at 2.
- A part for each pixel, which starts at one token for each 28 by 28 pixels, as in the Qwen2-VL image processor.

The router reads the width and height of an image in a base64 `data:` URL from its PNG, JPEG, GIF or WebP header. An image processor scales each image to between a smallest and a largest number of pixels, which differ between models. The router clamps the pixels of each image to `serving.media_min_pixels` and `serving.media_max_pixels`. Set them to the `min_pixels` and `max_pixels`, or `size.shortest_edge` and `size.longest_edge`, in the model's `preprocessor_config.json`. By default the router doesn't clamp, and the estimate of a model that clamps images can then be far off for images outside its range. An image whose size the router can't read, such as an image at a web URL, counts as `serving.media_max_pixels`, or as 1,048,576 pixels without that setting.

The router learns the three parts from engine counts of requests whose image sizes it reads. It subtracts its estimate of the text and tools from each count, and fits the parts to the results by least squares, with recent counts weighing more and no part below 0. The starting values weigh as a tenth of a count, so the counts decide the parts once they cover images of a few sizes. Two bounds keep one unusual request, such as a tiny image, many tools or a long system prompt, from moving the estimate far:

- A count more than twice or less than half its own estimate counts as that limit.
- One count changes the estimate of any request with images by at most a factor of 1.5, give or take a token for each image and each million pixels, so that a part at 0 can grow again.

With `engine.tokenize` set to `false`, the parts keep their starting values.

The counts of a request with media share one deadline of `engine.tokenize_timeout_s`, because an engine decodes the media again for each count:

- When an engine takes the connection but doesn't answer before the deadline, the sizer backs off from that engine without counting a failure against it, and keeps the estimate.
- When an engine doesn't take the connection, or fails with an error that another engine might not have, the sizer counts a failure against it and asks another live engine while time remains. When no engine counts the request, the sizer keeps the estimate instead of failing the request.

Each time the sizer keeps the estimate, the router adds one to `narwhal_media_length_estimates_total`, and logs `estimated the length of <n> media prompts` at most once a minute.

The router returns HTTP 400 for an image in a `data:` URL whose header declares more than 178,956,970 pixels. The engines decode images with Pillow, which refuses that many pixels, so such a request would fail on every engine that it reached.

The journal row of each request records the source of `input_len` in `input_len_source` and the arrival estimate in `input_estimate`. The router doesn't report the estimate of a prompt with media as `usage.prompt_tokens`. See [Responses](../reference/http-api/completions.md#responses).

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

## Monitoring loop

The monitoring loop runs one pass every `controller.monitor_interval_s`. Only the router that controls the fleet runs it. Each pass runs these stages in order:

| Stage | Work |
| --- | --- |
| `controller` | Restores a role that is below its minimum and runs one role evaluation when one is due. |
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
