---
description: Prefix block identities, the residency index of the attestation sidecar and its recovery after a sidecar restart, the router's cache views and their use in placement.
type: concept
---

# Prefix residency

Take two prefill engines, A and B, and two requests that start with the same system prompt. Engine A prefills the first request and keeps the KV cache of its prompt. For the second request, A computes only the tokens after the shared prefix, and B computes the whole prompt. The router prices the second prefill lower on A, so the scheduler tends to send it there. For the sidecar routes, see [Attestation sidecar routes](../reference/http-api/sidecar.md).

## Purpose

The router needs to know the cache contents of each engine without asking the engine for each request. The information reaches placement in four steps:

1. The engine publishes an event each time it stores or removes cache blocks.
2. The engine's attestation sidecar applies the events to its residency index, the set of prefixes the engine has cached.
3. The router copies each index into a cache view and refreshes the view every `controller.monitor_interval_s`.
4. For each request, the router counts the prompt tokens in each view, and the scheduler lowers the prefill price on those engines.

vLLM and SGLang engines publish cache events. TensorRT-LLM and llama.cpp engines do not, and the router prices every prefill on them as cold.

## Block identities

An engine caches a prompt in blocks of a fixed number of tokens. Narwhal gives each block an identity that covers the whole prefix up to the end of that block:

```text
root        = SHA-256(version, model, tokenizer, adapter, cache_salt, block_size)
identity[0] = SHA-256(root, tokens of block 0)
identity[n] = SHA-256(identity[n-1], tokens of block n)
```

Two prompts share an identity only when they share every token up to that block, the model, the cache salt and the block size. The `tokenizer` value is a digest of the engine contract, so engines with different contracts never match. See [Engine attestation](attestation.md).

Both the sidecar and the router compute identities this way. The sidecar computes them from the tokens in the cache events. The router computes them from the tokens of the prompt.

## Residency index of the sidecar

The attestation sidecar of an engine subscribes to the cache events of that engine when it starts with `--kv-events`. It keeps a residency index: the identities of the blocks the engine has on the GPU.

- A stored-blocks event adds identities. The event carries the tokens of the new blocks and the hash of their parent block, which the index maps to the identity of the parent.
- A removed-blocks event removes identities.
- A cleared event empties the index.

Each event batch has a sequence number. When the sidecar starts, it asks the engine to replay every batch from sequence 0. A sidecar with a saved index asks only for the later batches, as in [Restart of the sidecar](#restart-of-the-sidecar). When the sidecar sees a gap, it asks for the missing batches. A vLLM engine keeps its last 1,000 batches for replay.

The index is `known` only while the sidecar has applied every batch since the cache was last empty. It becomes unknown, with a `reason`, when:

- A batch is missing or unreadable, such as a batch that the engine dropped from its replay buffer before a restarted sidecar asked for it.
- The engine reports different block sizes for two cache groups.
- The index exceeds its size limits.
- The cache-event subscription fails, or the engine's replay is unavailable.

The index stays unknown until the engine clears its cache. Narwhal does not clear the cache of a serving engine, and vLLM serves its cache reset route, `POST /reset_prefix_cache`, only with `VLLM_SERVER_DEV_MODE=1`. To make an unknown index known again, restart the engine as in [Restarting engines](../operate/restart-engines.md).

While the sidecar requests and applies missed batches, the sidecar reports the index as unknown, with the reason `replaying buffered history`, in its snapshot. An unknown index reports no cached blocks, and the router prices prefill on that engine as cold.

SGLang publishes events for pages smaller than 64 tokens. The index merges them into runs of at least 64 tokens and tracks the runs as blocks.

The sidecar serves the index on two routes:

- `GET /v1/residency` returns a full snapshot: every identity by cache group, the sequence number and an `epoch` that changes when the sidecar restarts.
- `GET /v1/residency/events?after=<sequence>` returns the changes after a sequence number. The sidecar keeps only the changes of its latest batches, within the limits in [`GET /v1/residency/events`](../reference/http-api/sidecar.md#get-v1residencyevents), and returns HTTP 410 for changes it has dropped.

### Restart of the sidecar

A sidecar can restart beside an engine that keeps serving, such as after a crash, or when `narwhal deploy run` replaces the sidecar container. `narwhal deploy` starts each sidecar with `--residency-state`. The sidecar then saves its known index to that file every 10 seconds while the index changes, and when the sidecar stops. After a write that took longer than 0.5 seconds, the sidecar waits 20 times as long before the next one. For the file, see [Residency state file](../reference/files/router-state.md#residency-state-file).

A restarted sidecar loads the saved index when the file belongs to the engine process that the sidecar attests. It then asks the engine to replay the batches after the saved sequence number:

- When the engine still keeps all of them, the sidecar applies them, and the index is `known` again with the reason `restored at sequence <n>`.
- When the engine has dropped some of them, the index becomes unknown with the reason `sequence gap after <n>`.

A vLLM sidecar recovers its index when the engine publishes at most 1,000 batches between the last save and the restarted sidecar's replay request. The sidecar ignores the file and replays from sequence 0 when the file belongs to another engine process, served model or engine contract. A new engine process numbers its batches from 0 again, so a saved sequence from an earlier process does not match its batches.

For SGLang, the index keeps the token IDs of each cached page, so the file holds the cached prompts as token IDs. The file stays beside the lease fence file of the engine, readable only by its owner.

The recovery does not drain, clear or restart the engine. The router prices prefill on the engine as cold until it reads a known snapshot from the restarted sidecar, which has a new `epoch`. A liveness sweep that runs while the sidecar is down still ejects the engine, as in [Verification by the router](attestation.md#verification-by-the-router).

## Cache views of the router

The router that controls the fleet keeps a view of each engine's index. Every `controller.monitor_interval_s`, it asks each sidecar for the changes after the sequence number of its view. It reads the full snapshot instead when it has no view, when the `epoch` changed, when the changes do not follow its sequence number, or when the sidecar returns HTTP 410.

When a refresh fails, the router marks the view of that engine as unknown until a later refresh succeeds.

## Use in placement

When the router sizes a request, it asks an engine to tokenize the prompt. With the token IDs, it computes the block identities of the prompt for each block size that the engines use. The last token of the prompt is excluded. For each engine, it counts the leading blocks in the view. The count times the block size is the number of cached tokens of the request on that engine.

The router skips the lookup and treats the request as cold in these cases:

- The fleet file has no engine contract.
- No engine has a known view.
- The prompt is not a list of token IDs and `engine.tokenize` in the router fleet file is false.
- The prompt has fewer than two tokens.
- The engine returns no token IDs.
- The engine contract sets a `speculative_config` other than `disabled`.
- The body has content that is not text, or sets `truncate_prompt_tokens`, `documents` or `reasoning_effort`.

A request can set `cache_salt`. The salt is part of the identity, so the request matches only blocks that were stored with the same salt.

The scheduler uses the cached tokens in the prefill price of each engine. See [Placement](placement.md). The role controller uses them in the prefill work of the arrival. See [Role control](role-control.md).

A cache can change while a request waits. The router matches the request against the views again when it places the request, and it drops an engine whose view lacks the prefix.

## What the operator observes

- `residency` in `GET /narwhal/state` reports each view: `known`, `reason`, `epoch`, `sequence`, `block_size`, the resident blocks of each cache group and the number of full snapshots in `resyncs`. See [State route](../reference/http-api/state.md).
- A request's journal row has `cached_tokens` for each engine and `cache_placement` for the choice. See [Request journal](../reference/files/journal.md).
- A sidecar that loads a saved index logs `narwhal-attest: restored the residency index at sequence <n> from <path>`. A sidecar that cannot use the file logs `narwhal-attest: ignored the residency index in <path>: <reason>`. A sidecar that cannot write the file logs the warning `cannot save the residency index to <path>: <error>` once, until a later write succeeds.
