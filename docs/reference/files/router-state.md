---
description: Fields of the state handoff, the lease file, the witness state file, the lease fence file, the residency state file and the lifecycle, membership and engine builds documents.
type: reference
---

# Router state files

The files on this page serve two purposes. The state handoff persists router state for recovery and failover: the membership, roles, ejections, lifecycle state and counters that a restarted or standby router restores. The lease identifies the router of a pair that controls the fleet. The lease is in a lease file on shared storage, in the state file of the lease witness or in a Kubernetes Lease object, and it contains no router state.

| File | Contents | Written by | Read by |
| --- | --- | --- | --- |
| [State handoff](#state-handoff) | Saved router state | The router. A standby writes the handoff that it receives from the primary. | A router that starts with `--resume` or `recovery.resume`, and a standby when it starts |
| [Lease file](#lease-file) | Lease epoch, holder and expiry | The router that claims, renews or releases the lease | Both routers of the pair |
| [Witness state file](#witness-state-file) | Latest grant of the witness | The lease witness | The lease witness, when it starts |
| [Lease fence file](#lease-fence-file) | Highest router lease epoch that the attestation sidecar accepted | The attestation sidecar of an engine | The same sidecar, when it starts |
| [Residency state file](#residency-state-file) | Saved residency index of the attestation sidecar | The attestation sidecar of an engine | The same sidecar, when it starts |

The page also lists the fields of the lifecycle, membership and engine builds documents that the control routes return. For how the lease and the handoff work together, see [Router lease and failover](../../concepts/router-failover.md).

Every document on this page starts with `schema` and `schema_version`. For the versions that this build writes and reads, see [Command results and contract versions](command-results.md).

## State handoff

| | |
| --- | --- |
| Schema | `narwhal.handoff`, version 3. This build also reads version 2. |
| Path | `recovery.state_path` of the [router fleet file](../configuration/router-fleet-file.md), `runs/state.json` by default |
| Written by | The router |

The router writes the handoff at these times:

- At the end of every monitoring pass, and after a role change between passes.
- After each drain, readmission, join and leave request, and each successful engine build change.
- When it shuts down while its lease is valid.

The router writes a temporary file in the directory of the state path and atomically renames it to that path. A standby router writes the handoff that it receives from the primary to the same path.

`narwhal-serve --resume`, or `recovery.resume` in the router fleet file, restores the membership, roles, ejections, lifecycle state, engine builds and counters from the file.

| Field | Type | Meaning |
| --- | --- | --- |
| `at` | float | Time of the snapshot as a Unix timestamp, in seconds. |
| `nonce` | string or null | Nonce that the standby sent in its handoff request: 32 lowercase hexadecimal digits. Null in a handoff that the router persists locally and in the response to a request without a nonce. |
| `run` | string | Journal run ID of the router that wrote the handoff. See [Request journal](journal.md). |
| `model` | string | Served model name. |
| `epoch` | integer | Lease epoch of the writer. `0` without a lease. |
| `holder` | string | Lease holder name of the writer. |
| `engines` | list of strings | Engine IDs of the membership, sorted. |
| `membership.generation` | integer | Membership generation. |
| `membership.engines` | list | One fleet-file engine entry for each member: `iid`, `url`, `role`, and `pin`, `attestation_url` and `shared_device` when set. |
| `roles` | object | Role of each engine, by engine ID. |
| `ejected` | list of strings | Ejected engines, sorted. |
| `inference_sources` | object | For each engine suspected of an inference failure, the peers that reported it. An empty string stands for a report without a peer. |
| `counters` | object | Request totals: `offered`, `unsized_offered`, `served`, `slo_met`, `expired`, `invalid_requests`, `failed`, `refused`, `rejected`, `cancelled` and `unserved`. |
| `outcome_reasons` | object | Count of each reason, by outcome. |
| `lifecycle` | object | Lifecycle state. See the next table. |
| `builds` | object | Accepted engine builds. See [`builds`](#builds). A router reads a missing field as the builds of its own fleet file. |
| `demand_risk` | object or null | Latest demand risk event: `kind`, its age `age_s` in seconds and the count of each event kind in `events`. Null when none occurred. |

`lifecycle` has these fields:

| Field | Type | Meaning |
| --- | --- | --- |
| `wave_id` | string | ID of the open whole-wave drain or recovery. Empty when none is open. |
| `records` | list | One [drain record](#drain-record) for each engine in a drain, restart or readmission. |
| `events` | list | Last 200 lifecycle events. Each has the fields of an `engine_lifecycle` journal row without `schema`, `schema_version` and `run`. |
| `engine_restart_policy` | string | `individual` or `whole_wave`. A router refuses a handoff whose policy differs from its own. |
| `process_starts` | object | Process start time of each engine, by engine ID. |
| `opening_pending` | boolean | Whether the router moves engines to the [opening split](../../concepts/role-control.md#opening-split) when the active restart wave completes. A router reads a missing field as `false`. |

### `builds`

| Field | Type | Meaning |
| --- | --- | --- |
| `current` | object or null | Engine contract fields of the current build. Null without an `engine_contract`. |
| `next` | object or null | Engine contract fields of the accepted next build. Null when the router accepts one build. |
| `bound` | list of strings | Engines that may attest the next build. |
| `on_next` | list of strings | Bound engines whose latest attestation matched the next build, sorted. |
| `origin` | string or null | Fingerprint of the `engine_contract` in the fleet file of the router that wrote the handoff. |

A router adopts the saved builds when the `engine_contract` of its fleet file has the fingerprint in `origin` or equals `current`. It then makes the saved `current` its engine contract. The router drops the saved builds and keeps its fleet file's contract in these cases:

- The fleet file sets another `engine_contract`.
- `current` or `next` differs from the fleet file's contract in a model or cache-geometry field.

A router with a lease or a standby peer drops the saved `next` and its bound engines, and logs a warning.

### Drain record

| Field | Type | Meaning |
| --- | --- | --- |
| `iid` | string | Engine ID. |
| `state` | string | State of the engine in its drain: `draining`, `drained`, `deadline_exceeded`, `blocked`, `validating` or `active`. |
| `requested_at` | float | Time of the drain request. |
| `deadline_at` | float | Drain deadline. |
| `restart_required` | boolean | Whether the engine must restart before readmission. |
| `wave_id` | string | Wave that the record belongs to. Empty for a single drain. |
| `old_process_start` | float or null | Process start of the engine when the drain was bound to it. |
| `new_process_start` | float or null | Process start of the restarted engine. |
| `error` | string | Latest error. |
| `checks` | list of strings | Checks that the engine passed in validation. |
| `leaving` | boolean | Present and `true` when the drain removes the engine from the membership. |

### Signature

The standby reads the handoff from `GET /narwhal/handoff` of the primary. With each request it sends a new random nonce of 16 bytes in the header `X-Narwhal-Handoff-Nonce`, as 32 lowercase hexadecimal digits. The primary responds with a version 3 handoff whose `nonce` is that value, and with the header `X-Narwhal-Handoff-Signature: sha256=<hex>`. `<hex>` is the HMAC-SHA256, under the control token, of the JSON list `["handoff", <epoch>, <holder>, <at>, <nonce>]`, a newline and the response body. The list is serialized as Python's `json.dumps` writes it, with a comma and a space between items.

To a request without a nonce, which a standby of an earlier release sends, the primary responds with version 2. Its `nonce` is null, and the signed list omits `nonce`.

The standby refuses a handoff in these cases:

- The signature does not match, or the standby cannot read the `schema_version`.
- A version 3 handoff carries another `nonce` than the one the standby sent with the request. A recorded handoff therefore cannot be replayed to the standby.
- A version 2 handoff has a `nonce` field. Only a primary of this release writes the field, and it responds to a standby of this release with version 3. Such a handoff is a replay, or the nonce header did not reach the primary.

The standby accepts a version 2 handoff without a `nonce` field, which a primary of an earlier release serves, and logs a warning that identifies the primary. It checks such a handoff only by its age, its order and the lease record, as in [Standby](../../concepts/router-failover.md#standby). The next major release drops version 2.

The file on disk carries no signature.

## Lease file

| | |
| --- | --- |
| Schema | `narwhal.router-lease`, version 1 |
| Path | `narwhal-serve --lease-path` |
| Written by | The router that claims, renews or releases the lease |

The lease file is on storage that both routers mount. A router acquires an exclusive `flock` on `<path>.lock`, reads the file, writes a temporary file and renames it over the lease file. With `--lease-witness`, the router reads and writes the lease only while that marker file exists.

| Field | Type | Meaning |
| --- | --- | --- |
| `epoch` | integer | Fencing token, at least 1. A claim of a free or expired lease adds 1. |
| `holder` | string | Holder name: the router ID, a colon and 32 hexadecimal digits that change at each router start. |
| `expires_at` | float | Wall-clock expiry. A claim or renewal sets it to the current time plus `--lease-ttl`. A release sets it to the current time. |
| `updated_at` | float | Wall-clock time of the write. |

The router rejects a lease file with an unknown or missing field.

The lease directory can also contain `.<name>.<pid>.<hex>.tmp` and `.<name>.<pid>.<hex>.now` files of a writer that crashed. A router deletes those older than ten lease TTLs.

## Witness state file

| | |
| --- | --- |
| Schema | `narwhal.witness-lease`, version 1 |
| Path | `narwhal-witness --state`. On SSH hosts, `~/Narwhal-deploy/<run_id>/witness/lease.json` on the witness host. See [Run directory](run-directory.md). |
| Written by | The lease witness |

The witness writes and syncs the file before it responds to each grant of a new epoch, each grant with a changed time to live (TTL) and each release. A renewal does not write it.

| Field | Type | Meaning |
| --- | --- | --- |
| `epoch` | integer | Epoch of the latest grant. |
| `holder` | string | Holder name of the latest grant, at most 256 characters. |
| `ttl_s` | float | TTL of the latest grant in seconds. |
| `released` | boolean | Whether the holder released the lease. |

The file has no expiry time. A witness that starts with an unreleased lease in the file treats it as held for `ttl_s` from its start. A witness that starts without the file grants no lease for `--max-ttl` seconds.

For the witness routes, see [Witness routes](../http-api/witness.md).

## Lease fence file

| | |
| --- | --- |
| Schema | `narwhal.lease-fence`, version 1 |
| Path | `narwhal-attest --fence-state`. `narwhal deploy` sets it to `lease-fence.json` in the engine's launch directory on SSH hosts, and in the pod's `/narwhal-state` volume on Kubernetes. |
| Written by | The attestation sidecar of the engine |

The sidecar writes and syncs the file before it responds to a router request whose lease epoch is higher than the one in the file. It refuses to start when the file cannot be read or has another schema.

| Field | Type | Meaning |
| --- | --- | --- |
| `epoch` | integer | Highest router lease epoch the sidecar has admitted. |

For how the routers use it, see [Engine-side fence](../../concepts/router-failover.md#engine-side-fence).

## Residency state file

| | |
| --- | --- |
| Schema | `narwhal.residency-state`, version 1 |
| Path | `narwhal-attest --residency-state`. `narwhal deploy` sets it to `residency-state.msgpack` in the directory of the [lease fence file](#lease-fence-file). |
| Written by | The attestation sidecar of the engine |

The sidecar writes the file in MessagePack, with owner-only permissions, while its residency index is known. A starting sidecar deletes the temporary files of unfinished writes and loads the file when it belongs to the same engine process. See [Restart of the sidecar](../../concepts/prefix-residency.md#restart-of-the-sidecar).

For SGLang, `index` holds the token IDs of each cached page, so the file contains cached prompts as token IDs. `narwhal diagnostics collect` leaves the file out of diagnostic bundles.

| Field | Type | Meaning |
| --- | --- | --- |
| `engine` | object | `version` and `process_start_time_seconds` of the engine process. |
| `index` | object | Served model name, engine contract fingerprint, latest `sequence`, `block_size`, cache groups, block identities and SGLang pages of the index. |

## Lifecycle document

| | |
| --- | --- |
| Schema | `narwhal.lifecycle`, version 1 |
| Returned by | `/narwhal/lifecycle` and the drain and readmit routes. See [Control routes](../http-api/control.md). |

The router builds the document on each request and does not write it to disk. Diagnostic bundles and the router stages of `narwhal deploy run` save copies of it.

| Field | Type | Meaning |
| --- | --- | --- |
| `router.controls_fleet` | boolean | Whether this router controls the fleet. |
| `router.ready` | boolean | Whether this router is ready. |
| `router.fleet_sha256` | string | SHA-256 of the fleet file that the router loaded. |
| `wave.id` | string | ID of the open wave. |
| `wave.active` | boolean | Whether a wave is open. |
| `wave.ready_to_stop` | boolean | Whether a wave is open and every engine of it is drained. |
| `engines` | object | State of each engine, by engine ID. See the next table. |
| `events` | list | Last 200 lifecycle events. |
| `engine_restart_policy` | string | `individual` or `whole_wave`. |
| `process_starts` | object | Process start time of each engine. |
| `error` | string | Error of the request that returned the document. |

Each entry of `engines` has these fields:

| Field | Type | Meaning |
| --- | --- | --- |
| `state` | string | State of the engine. `active` for an engine with no drain record. |
| `draining` | boolean | Whether the scheduler treats the engine as draining. |
| `accepts_new` | boolean | Whether the engine is eligible for placement. |
| `ready_to_stop` | boolean | Whether the operator can stop the engine process: it is drained, its process start is recorded, its wave is ready and no handoff is pending. |
| `resident` | object | Requests on the engine, under `prefill` and `decode`. |
| `pending_handoffs` | integer | KV handoffs that the engine still owes. |
| `deadline_at` | float or null | Drain deadline. |
| `restart_required` | boolean | Whether the engine must restart before readmission. |
| `leaving` | boolean | Whether the drain removes the engine from the membership. |
| `wave_id` | string | Wave of the engine. |
| `old_process_start`, `new_process_start` | float or null | Process starts before and after the restart. |
| `checks` | list of strings | Validation checks that the engine passed. |
| `error` | string | Latest error. |
| `relaunch` | boolean | Whether validation blocked the engine with fabric failures only and the engine needs no restart, so that a relaunch of the engine can clear them. |

## Membership document

| | |
| --- | --- |
| Schema | `narwhal.membership`, version 1 |
| Returned by | `/narwhal/engines` and `POST /narwhal/engine-builds/pair`. See [Control routes](../http-api/control.md). |

| Field | Type | Meaning |
| --- | --- | --- |
| `generation` | integer | Membership generation. It starts at 0 and each join or leave adds 1. |
| `engines` | list | One fleet-file engine entry for each member. |
| `leaving` | list of strings | Engines whose drain removes them, sorted. |
| `error` | string | Error of the request. |
| `join` | object or null | Result of a join request: `iid`, `joined`, `checks` and `failures`. Null on other requests. |
| `pair` | list or null | Result of each engine of a pair join, with the fields of `join`: the prefill engine, then the decode engine. Null on other requests. |

For joins and leaves, see [Engine lifecycle and membership](../../concepts/engine-lifecycle.md).

## Engine builds document

| | |
| --- | --- |
| Schema | `narwhal.engine-builds`, version 1 |
| Returned by | `/narwhal/engine-builds` and `POST /narwhal/engine-builds/promote`. See [Control routes](../http-api/control.md). |

| Field | Type | Meaning |
| --- | --- | --- |
| `current` | object or null | Current build: its contract `fingerprint` and its `contract` fields. Null without an `engine_contract`. |
| `next` | object or null | Accepted next build: `fingerprint`, `contract` and the bound `engines`. Null when the router accepts one build. |
| `engines` | object | Build that each member last attested, by engine ID: `current` or `next`. |
| `error` | string | Error of the request. |

For accepted builds, see [Engine builds](../../concepts/engine-lifecycle.md#engine-builds).
