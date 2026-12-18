---
description: The prefill and decode legs of a request, the KV connector of each backend, the handoff time bound and the transfer transport.
type: concept
---

# KV handoff

The prefill leg of a request produces the KV cache of the prompt on the prefill engine. The decode leg needs that cache on the decode engine before it can generate the first token. The KV connector of the fleet decides how the cache moves between the two engines and how long the handoff may take. For the connectors that each backend supports, see [Engine backends](../reference/backends.md).

## Two legs

The router serves a request with two engine calls:

- **Prefill leg**: The router sends the request body to the prefill engine with `max_tokens` set to 1 and `stream` set to false. The engine processes the prompt, which fills its KV cache. The router discards the token that the engine returns.
- **Decode leg**: The router sends the original prompt to the decode engine with `stream` set to true. The decode engine takes the KV cache from the prefill engine and generates the whole output.

On TensorRT-LLM, the router serves a request with an output limit of 1 in one call to the prefill engine instead. See [Sequential connectors](#sequential-connectors).

The KV connector adds the request fields that coordinate the KV transfer between the two engines. `engine.connector` in the router fleet file sets it, and every engine of a fleet uses the same one. The KV cache moves between the engines and never passes through the router.

With a sequential connector, the decode leg can run on the engine that ran the prefill. The decode leg then carries no handoff fields, and no transfer takes place. The scheduler avoids this when another decode engine is available.

## Connectors

| Backend | Connector | Leg order | Handoff |
| --- | --- | --- | --- |
| vLLM | `nixl` | Sequential | The prefill response identifies the prefill engine and the KV blocks. The decode request carries those parameters, and the decode engine pulls the blocks. |
| TensorRT-LLM | `ucx` or `nixl` | Sequential | The prefill leg is a context-only request. The decode leg is a generation-only request with the parameters and the prompt token IDs that the prefill leg returned. |
| SGLang | `mooncake` | Concurrent | Both legs carry the bootstrap address of the prefill engine and a room number that the router generates for the request. |
| llama.cpp | `slot-file` | Sequential, staged | The router saves the slot of the prefill engine to a file and restores the file into a slot of the decode engine. |

### Sequential connectors

The prefill leg finishes before the router places the decode leg. The prefill response must include the connector's handoff parameters. A response without them fails the attempt with the failure class `kv_handoff`. See [Engine health](engine-health.md).

With the TensorRT-LLM connectors, the decode leg returns at least 2 tokens. For a request with an output limit of 1 (`max_completion_tokens`, or `max_tokens` if that is absent), the router sends the whole request to the prefill engine as one streamed call without handoff fields. The router prices the request on that engine alone and skips the [decode checks](admission.md#decode-checks). If the first token misses `serving.prefill_timeout_s`, the router counts a `timeout` failure against that engine. The router sets `single_leg` to true in the request's journal row.

### Concurrent connector

The router places both engines first. It then starts the prefill leg in the background and sends the decode leg at once. While the prefill leg runs, the decode leg has 30 s to return its first token. When the prefill leg fails, the router ends the decode leg and reports the prefill failure.

### Staged connector

A llama.cpp server keeps each prompt in a numbered slot. The router runs the handoff in steps:

1. It claims a free slot on the prefill engine and runs the prefill leg in that slot.
2. It asks the prefill engine to save the slot to a file.
3. It claims a free slot on the decode engine and asks that engine to restore the file.
4. It runs the decode leg in the restored slot.

A request waits for a slot when an engine has none free. Both engines must read the same directory for slot files.

## Handoff bound

Two time limits apply between the end of prefill and the first token. They measure different spans:

| Limit | Span | Set by | When it is missed |
| --- | --- | --- | --- |
| Handoff bound | From the end of the prefill leg to the dispatch of the decode leg | The KV lease of the prefill engine | The attempt fails as an expired handoff. A request with no attempt left gets HTTP 504 with `handoff_expired`. |
| [First token limit](#first-token-limit) | From the decode call to the first token, including the KV transfer | `engine.first_token_timeout_s`, lent prefill, and projected seat wait | The decode leg fails, and the failure counts against the decode engine. |

The handoff bound covers router-side seat waits before dispatch. The first-token limit covers seat waits after dispatch, either on the engine or in the router's slot claim with `slot-file`.

With a sequential connector, the prefill engine keeps the KV cache of a request for a limited time. The router reads that time, the KV lease, from the attested launch settings of each engine:

| Backend | KV lease | Bound |
| --- | --- | --- |
| vLLM | `kv_lease_duration` of the NIXL connector configuration | The lease less one sixth |
| TensorRT-LLM | The KV transfer timeout of the engine configuration | The lease less one sixth |
| SGLang, llama.cpp | None | None |

The router must dispatch the decode leg within the bound after the prefill leg ends. A request that waits longer for a decode seat fails the attempt as an expired handoff. An expired handoff is transient, so the router can run a new attempt. A request with no attempt left gets HTTP 504 with `handoff_expired`.

`handoff` in `GET /narwhal/state` reports `kv_lease_s`, `renewal_s` and `bound_s` for each engine.

## First token limit

Once the router dispatches a decode leg, the decode engine has a fixed time limit to return its first token, including KV transfer time. With the concurrent connector, that clock starts when the prefill leg ends and is capped at 30 s.

The first token is the first stream chunk that carries an output token. TensorRT-LLM sends a chunk at each decoding step, and the text of a chunk is empty when its tokens hold only part of a multi-byte character or text that TensorRT-LLM holds back. The router counts each of these chunks as a token, even when its text is empty.

The router computes the limit when the decode leg starts by summing up to three parts:

- `engine.first_token_timeout_s`.
- The remaining cold-priced duration of any resident lent prefill on the decode engine at dispatch time. See [Prefill on decode engines](placement.md#prefill-on-decode-engines).
- Under `serving.admission: predictive` with a sequential connector, when admission expects all decode slots to be busy, it computes when a slot should open (plus slot headroom), capped at the request's TTFT deadline. At dispatch, the router adds whatever wait remains before that timestamp. See [Decode checks](admission.md#decode-checks). With the concurrent connector, the seat wait finishes before prefill ends, so the router adds nothing.

The first two parts form the calibrated limit. Once a decode leg starts, its limit stays fixed, and the scheduler caps any new lent prefill at 80% of each waiting leg's remaining slack before its calibrated limit.

When a decode leg's first token arrives past its calibrated limit during a seat-wait extension, the router still accepts it, records a risk event for the role controller, and excludes the handoff from admission's mean handoff delay. See [TTFT check](admission.md#ttft-check).

Both extensions delay stall detection on a decode engine. Lent prefill can add up to about `slo.ttft_s`, because engines only lend within the TTFT budget. A seat-wait extension can also approach the TTFT budget if prefill finishes faster than projected, because the decode leg starts earlier while the projected seat timestamp stays fixed.

A decode leg that misses the limit fails the attempt unless it is queued: another request on its engine had a token in the last second, and no leg that started there later has had its first token. A queued leg waits up to three times its limit. It fails as soon as a later leg on its engine gets a first token, or when the engine is lost. Each request's [journal row](../reference/files/journal.md#request-row) records the time its legs waited past the limit in `queued_past_limit_s`. The router records each failed attempt as a risk for the role controller, which then collects demand evidence again before it moves a decode engine to prefill. See [Role control](role-control.md#demand-evidence).

A deployment calibrates `engine.first_token_timeout_s` from measured handoffs. See [Running preflight and calibration](../measure/preflight.md).

After the first token, or the first chat chunk on SGLang, the decode leg fails when the engine sends nothing for `engine.decode_read_timeout_s`. SGLang chat requests with `tools` are an exception. See [SGLang](../reference/configuration/engine-launch.md#sglang).

## Stale handoff paths

An SGLang engine stores its own role, and a decode engine keeps a transfer endpoint for each prefill engine it has received from. A prefill engine opens a new endpoint each time it enters the prefill role. A decode engine that still has the old endpoint cannot receive from it, and a handoff through the old endpoint times out after 30 s.

The router tracks this with a generation for each prefill engine, which it advances at each entry into prefill. A handoff path is stale when the decode engine last received from an earlier generation of the prefill engine.

- The scheduler avoids a stale pair while a decode engine with a fresh path is available, even one at its seat limit.
- The `transfer_refresh` stage of the monitoring loop refreshes one idle decode engine with a stale path at a time. A refresh switches the engine to prefill and back to decode.
- When a prefill engine has no decode engine with a fresh path, the router keeps the least loaded stale decode engine out of placement until it is idle, then refreshes it.
- SGLang rejects role switches while a decode engine still holds KV memory from aborted transfers. The router keeps the engine out of placement and retries for up to 45 s. If the switch still fails, the router tries again on a later pass.

Backends with router-assigned roles have no stale paths.

## Transport

A deployment launches the engines with one of two KV transports:

- **`ucx_tcp`**: UCX over TCP.
- **`ucx_rdma`**: UCX over remote direct memory access (RDMA), through the host channel adapter (HCA) of each engine machine.

The `discover` stage of a deployment chooses `ucx_rdma` when the engines span machines and every one of those machines has an active HCA port. It chooses `ucx_tcp` otherwise. A fleet can set the transport itself. For the fields, see [Engine launch settings](../reference/configuration/engine-launch.md). For the checks that a transport must pass before a fleet serves, see [Fabric qualification](fabric-qualification.md).
