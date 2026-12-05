---
description: Router lease stores, fencing of the lease holder and at the engine sidecars, state handoff and standby takeover.
type: concept
---

# Router lease and failover

A router pair uses a shared lease to determine which router controls the fleet. A primary that cannot renew the lease fences itself before the lease expires, and the standby takes over only after it claims the lease. For the steps after a takeover or a fenced router, see [Recovering a router](../operate/routers.md). For the options, see [`narwhal-serve`](../reference/cli/narwhal-serve.md).

## The lease

A router pair shares one lease. The router that holds the lease is the primary and controls the fleet. The other router is the standby and returns HTTP 503 to completion requests. A router that runs without a lease store always controls its fleet.

A lease record has three values:

- **Holder**: The router ID followed by a random suffix generated at each start of the router. `--router-id` sets the router ID.
- **Epoch**: A counter incremented whenever a router claims an absent, expired or released lease. A renewal keeps the epoch, and so does a claim of an unexpired lease by its holder.
- **Expiry**: The time at which the lease expires. Each successful claim or renewal sets the expiry `--lease-ttl` seconds ahead.

A claim succeeds when the lease is absent, expired, released or already held by the claiming router. The primary renews the lease every `--lease-renew-interval` seconds and releases it on a graceful shutdown, so the standby can claim it without waiting for the expiry.

## Failover following lease loss

The following timeline illustrates a primary router losing connectivity to the witness with the default lease settings: `--lease-ttl` 5, `--lease-renew-interval` 1, `--lease-safety-margin` 1, `--standby-probe-interval` 0.25 and `--standby-takeover-after` 4. Times are seconds after the primary sent the last renewal that reached the witness.

| Time | Primary | Standby |
| --- | --- | --- |
| 0 | Sends the last renewal that succeeds. The witness keeps the lease until 5, and the local deadline of the primary is 0 + 5 - 1 = 4. | Probes the primary every 0.25 s and reports `shadowing`. |
| 1 to 3 | Its renewals do not reach the witness. It still controls the fleet, because the local deadline has not passed. | Its probes pass. |
| 4 | The local deadline passes. The primary stops controlling the fleet, and `/health` reports `status: fenced`. Its next renewal fails, and `/health` then returns HTTP 503. | Its probes start to fail, because `/ready` of the primary reports `control_ready: false`. |
| About 5 | Stays fenced and waits for the witness to respond. | After 4 failed probes it attempts a takeover on every probe. The claim fails until the witness counts the lease as expired, at 5. |
| After 5 | When the witness responds with the new holder, the fenced router exits with status 3, and its supervisor starts it again as the standby. | Claims the lease at the next epoch, restores the handoff, checks the engines and serves as the primary. |

Between 4 and the takeover, no router controls the fleet. The primary stops controlling the fleet one safety margin before lease expiry, so the two routers never control the fleet at the same time. [Fencing](#fencing) describes the one exception, a paused virtual machine, and [Engine-side fence](#engine-side-fence) the writes that the engine sidecars refuse from it. The sections below give the rules of each step: [Fencing](#fencing), [Standby](#standby) and [Takeover](#takeover). [Lease stores](#lease-stores) compares the three stores.

## Fencing

Each claim and renewal sets a local deadline on the holder:

```text
deadline = time the request was sent + --lease-ttl - --lease-safety-margin
```

The holder controls the fleet only before this deadline, so it stops `--lease-safety-margin` seconds before the store lets another router claim the lease. The router measures the deadline on `CLOCK_BOOTTIME`, which keeps counting while the host is suspended.

Pausing a router's virtual machine can suspend its guest clock and prevent it from detecting lease expiry. A primary that is paused past its deadline then serves again after it resumes, beside the new primary, for up to `--lease-renew-interval` seconds until its next renewal fails. During this interval, the attestation sidecars reject role changes from the former primary, as [Engine-side fence](#engine-side-fence) describes, but the engines may continue processing its inference requests. Router hosts must not be paused by the hypervisor.

A renewal fails when the store reports another holder or epoch. With a lease file or a witness, it also fails when the store has no lease or counts the lease as expired. With a Kubernetes Lease, it also fails when the Lease was deleted. With a witness or a Kubernetes Lease, a store that cannot be reached fails the renewal once the local deadline passes. With a lease file, any error on the file fails the renewal at once. On a failed renewal, the router fences itself: it stops controlling the fleet, `/health` returns HTTP 503 with `status: fenced`, and `/ready` reports `reason: lease renewal failed`.

The fenced router then waits for the store to respond. When the store still reports it as the holder at the same epoch, the router claims the lease again and resumes as the primary. When the store has no lease or reports another holder or epoch, the fenced router exits with status 3, and its supervisor starts it again as the standby.

## Engine-side fence

An engine accepts any request that carries the engine API key. The attestation sidecar of each engine therefore keeps a lease fence for it: the highest lease epoch that the sidecar has admitted, in the file that `narwhal-attest --fence-state` specifies. `narwhal deploy` starts every sidecar with this file. For the file, see [Lease fence file](../reference/files/router-state.md#lease-fence-file), and for the routes, see [Lease fence](../reference/http-api/sidecar.md#lease-fence).

The fence covers the role changes of engines that hold their own role, which are SGLang engines with the `mooncake` connector. A router sends its role changes through the fence when it has a lease store, the fleet sets `engine_api_key_env` and the engine has an `attestation_url`:

- The router sends each role change to `POST /v1/engine-write/<route>` of the engine's sidecar, signed under the engine API key with its lease epoch. The sidecar passes it to the engine only when the epoch is at least the fence. The router reads the engine's role from the engine.
- When a router claims the lease, at start or in a takeover, it sends `POST /v1/fence` with its epoch to every sidecar before it serves. It sends them in parallel, each limited to `health_timeout_s`. A sidecar that does not respond keeps its fence until the router's next role change on that engine raises it.

A sidecar refuses an epoch below its fence with HTTP 409 and the code `stale_lease_epoch`. Each router acts on the refusal:

- **A role change is refused**: The router treats it as a lost lease. It does not retry the change or exclude the engine. It stops controlling the fleet, reports `a sidecar refused lease epoch <epoch>: it has seen epoch <fence>` in `/ready`, and exits with status 3 so that its supervisor starts it again as the standby.
- **`POST /v1/fence` is refused at a claim**: The router does not serve. It releases the lease and reports `the sidecar of <engine> refused lease epoch <epoch>: it has seen epoch <fence>`.

These writes pass without a check of the epoch:

- Completion legs, tokenization, the slot saves and restores of the llama.cpp connector and the router's probes. They go to the engine with the engine API key.
- Role changes of a router without a lease store, and of a fleet without an engine API key. They go to the engine.
- Role changes on an engine whose sidecar runs without `--fence-state`. The sidecar returns HTTP 404, and the router sends the change to the engine and logs `the sidecar <url> has no lease fence` once for each sidecar.
- A role change that the sidecar admitted before a new holder raised the fence. It reaches the engine, and the sidecar responds to the new holder only after it has.

The fence compares epochs of one lease store. A lease store that counts epochs from 1 again, such as a removed lease file, a recreated Kubernetes Lease or a witness that started without its state file, is below every fence, and the routers cannot claim the fleet until the fences are cleared. See [The standby does not take over](../troubleshooting/routers.md#the-standby-does-not-take-over).

## Standby

A router that starts with `--standby-of` shadows the primary at that URL. With `--first-start-primary`, the router first reads the lease and starts as the primary when the lease is absent or was never held. With a lease file or a witness, it also starts as the primary when the lease has no holder or expired more than `--standby-max-handoff-age` seconds ago.

The primary writes its control state as a handoff document to its state file after every monitoring pass and after every urgent role change. For each request to `/narwhal/handoff`, the primary builds a handoff document and signs it with HMAC-SHA256 using the control token. For the fields, see [Router state files](../reference/files/router-state.md).

Every `--standby-probe-interval` seconds, the standby runs one probe:

1. It requests `/ready` from the primary and requires `control_ready: true`.
2. It fetches the handoff with a new random nonce and verifies the signature, schema version, nonce and age. It rejects a handoff that is not signed over the nonce of this request, that is older than the last handoff it accepted, or that differs from its own clock by more than `--standby-max-handoff-age` seconds.
3. It reads the lease and requires an unexpired record with the holder and epoch in the handoff.

After a probe that passes, the standby writes the handoff to its own state file. A failed step counts as one failed probe. Two errors stop the probing instead: a signed handoff with another schema name or a non-integer schema version, and a lease file with a schema or schema version that the standby does not support. The standby then never takes over, and `/ready` reports a reason that starts with `standby polling stopped`.

### Replayed handoffs

The standby accepts only a handoff signed over the nonce it sent with the same request, so it rejects a signed handoff captured on the network and replayed. A version 2 handoff from a primary of an earlier release has no nonce. The standby accepts a captured one while it is at most `--standby-max-handoff-age` seconds old, no older than the last handoff it accepted, and its holder and epoch match the unexpired lease.

### Handoff compatibility between releases

A router of this release writes handoff version 3, signed over the nonce, and also reads version 2, so it exchanges handoffs with a router of the previous release:

| Standby | Primary | Handoff | Replay protection |
| --- | --- | --- | --- |
| This release | This release | Version 3 | Nonce, age, order and lease checks |
| This release | Earlier release | Version 2 | Age, order and lease checks. The standby logs a warning that identifies the primary. |
| Earlier release | This release | Version 2 | Age, order and lease checks |

A primary of this release responds to a standby of this release with version 3 only. The standby therefore refuses a version 2 handoff from it, so a replayed version 2 response or a stripped nonce header cannot downgrade the pair. The next major release drops version 2.

## Takeover

After `--standby-takeover-after` consecutive failed probes, the standby attempts a takeover on every probe:

1. It requires a handoff that is at most `--standby-max-handoff-age` seconds old. With a witness or a Kubernetes Lease, it also proceeds without a handoff when the store has no lease or the lease expired longer ago than that age. This is a cold start, and the router serves the engine set of its own configuration.
2. It claims the lease. The claim fails while the lease of the primary is unexpired, so the standby retries on the next probe.
3. It verifies that the claimed epoch is exactly one above the epoch of the handoff. With a Kubernetes Lease, it then waits out the serving delay of the [Kubernetes Lease](#kubernetes-lease).
4. It restores the handoff: membership, roles, ejections, suspects, lifecycle records, counters and demand risk.
5. It checks that the profile store covers the engine set and, when the set differs from the one checked at startup, verifies the first-token calibration again. It then confirms that its lease is still valid.
6. It sets the lease fence of every engine sidecar to the claimed epoch, as in [Engine-side fence](#engine-side-fence).
7. It checks the process identity of every engine when the fleet has an engine contract. See [Engine attestation](attestation.md).
8. It confirms that its lease is still valid, then serves as the primary.

The router logs `TAKEOVER:` or `COLD START:` with the claimed epoch and the seconds since the last probe that passed. When step 1 or step 2 fails, the standby tries again on the next probe. When a later step fails, the standby releases the lease, stays not ready and stops probing.

### Requests after a takeover

The handoff does not include resident requests, so the new primary prices placements from its own requests while the engines finish the former primary's streams.

A primary that loses or releases its lease stops accepting connections and lets its admitted requests finish for up to `serving.graceful_timeout_s`, unless its process exits first. A stopping primary does not reclaim a lease it released, so the standby claims the epoch after its last handoff, as step 3 requires.

- A completion request that reaches the new primary during the identity check of step 7 waits for the check, for up to `engine.health_timeout_s`. It receives HTTP 503 `not_ready` if the router is still not ready.
- Requests that a load balancer held during the takeover arrive together and follow the normal admission policy. In `predictive` admission mode, a request whose projected time to first token exceeds the budget receives HTTP 429 with `retry-after`. See [Admission and retries](admission.md).
- A decode leg placed on an engine that is still decoding the former primary's streams can miss its first-token deadline, which fails the attempt. The scheduler then excludes that engine from new decode legs while one of its legs awaits a first token and another decode engine is eligible. See [Placement](placement.md#candidates).
- A request whose decode leg fails before any output is retried on another engine, within `serving.max_attempts` and the shared retry budget. The new primary starts with `serving.retry_budget` credits. Each request replenishes `serving.retry_replenish` credits once, when its output starts streaming or a buffered response completes. A request that fails while the budget is empty ends with HTTP 504 and `retry_reason` `shared_budget`.

A larger `serving.retry_budget` permits more of these retries but does not guarantee that every request succeeds.

A handoff in a schema version the standby does not support blocks the takeover, as when the two routers share no handoff version. Upgrade both routers together, as in [Upgrading a fleet](../operate/upgrade.md#upgrade-manually-started-routers).

## Lease stores

One of three options selects the store. The stores differ in the clock that decides when a lease expires. Both routers of a pair use the same store and the same `--lease-ttl`.

| Option | Store | Clock that decides expiry |
| --- | --- | --- |
| `--lease-path` | A JSON file on storage that both router hosts mount | The wall clock of each router host |
| `--lease-url` | A `narwhal-witness` server | The witness's own clock |
| `--kubernetes-lease` | A `coordination.k8s.io` Lease in the namespace of the router pod | Each router's own clock, started when it first sees a version of the Lease |

### Lease file

The router acquires an exclusive `flock` on `<lease file>.lock`, reads the lease file, and replaces it with an atomic rename. The storage must therefore provide POSIX `flock`, coherent reads and atomic rename on one mount that both router hosts share. Each router compares the stored expiry with its own wall clock, so the clock offset between the router hosts must stay below `--lease-safety-margin`.

With `--lease-witness`, the router reads and writes the lease only while the named marker file exists. A host that lost the mount then fails its lease operations and cannot create a second lease file in the empty mount point.

### Witness

`narwhal-witness` is a small HTTP server on a third host that grants the lease to one router at a time. The routers send claims, renewals and releases as requests signed with the control token, and the witness signs each response. A router treats a response whose signature does not match as a failed lease operation. For the routes and the signed headers, see [Witness routes](../reference/http-api/witness.md).

The witness writes the epoch and the holder to its state file before it responds to a claim by a new holder or a release. After a restart it reads the file and keeps a held lease for one full TTL. A witness that starts without its state file grants no lease for `--max-ttl` seconds, which outlasts any lease that it granted before. For the options, see [`narwhal-witness`](../reference/cli/narwhal-witness.md).

### Kubernetes Lease

The router stores the holder in `holderIdentity`, the epoch in `leaseTransitions` and the TTL in `leaseDurationSeconds`, which is why `--lease-ttl` must be a whole number of seconds with this store. The API server rejects a write that is based on an older version of the object, so two routers cannot both claim the same version.

A Lease has no expiry time that a newly started router can read. The router therefore measures `leaseDurationSeconds` on its own clock from the moment it first sees a version of the Lease, and claims only after that time passes with no renewal. When the Lease does not exist or has no holder, the router claims it at once and then waits up to one lease duration before it serves, because a holder it never saw might still be serving. A router that watched the previous holder release the Lease serves at once.

## What the operator observes

- `/ready` reports `epoch`, `holder`, `control_ready` and a `reason` for a router that is not ready. The reason is `shadowing` on a healthy standby and the blocking step on a standby that could not take over, such as `no fresh handoff` or `lease unavailable: ...`. See [Checking fleet state](../operate/state.md).
- The `ha` object of [`/narwhal/state`](../reference/http-api/state.md) reports `role` as `active`, `standby` or `fenced`, with `epoch`, `holder` and `blocked`.
- `narwhal_router_role` and `narwhal_router_lease_epoch` export the role and the epoch. See [Engine and runtime metrics](../reference/telemetry/engine-metrics.md). The witness exports its own lease metrics, listed in [Deployment and process metrics](../reference/telemetry/process-metrics.md).

For a router that stays fenced or a standby that does not take over, see [Routers and failover](../troubleshooting/routers.md).
