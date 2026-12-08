---
description: Causes and recovery for a router that does not start, is not ready, is fenced or does not take over, and for two ready routers.
type: troubleshooting
---

# Routers and failover

Determine whether the router process is running before investigating readiness or failover problems:

- **The process exited**: Check the error reported by `narwhal-serve` on stderr. See [Router startup failures](#router-startup-failures). A fenced router that exits with status 3 is covered in [The router is fenced](#the-router-is-fenced).
- **The process runs and `/ready` returns HTTP 503**: Inspect the `reason` field returned by `/ready` and follow the corresponding recovery procedure in [`/ready` returns HTTP 503](#ready-returns-http-503). In a pair, also read which router holds the lease from `narwhal fleet status`.
- **Both routers return HTTP 200 on `/ready`**: See [Two routers are ready](#two-routers-are-ready).

For how the lease and the takeover work, see [Router lease and failover](../concepts/router-failover.md). For the restart procedures, see [Recovering a router](../operate/routers.md).

Each section reads the state of a router from one of these sources:

- **`narwhal fleet status`**: The readiness and the `/ready` reason of each router, and the router that holds the lease. See [Checking fleet state](../operate/state.md).
- **`/ready` and `/health`**: The `status`, `reason`, `epoch` and `holder` of one router. See [Inspection routes](../reference/http-api/inspection.md).
- **The router log**: The lines of the `narwhal.app` and `narwhal.standby` loggers.

## Router startup failures

`narwhal-serve` prints one of these lines on stderr and exits:

| Line | Cause |
| --- | --- |
| `narwhal-serve: error: <problem>` after the usage text | An option fails validation. |
| `narwhal-serve: bind <host>:<port>: <error>` | The router could not bind to the configured address or port, for example because another process uses the port. |
| `narwhal-serve: load fleet <fleet file>: <problem>` | The fleet configuration could not be loaded or failed validation. |
| `narwhal-serve: configure router from <fleet file>: <problem>` | The control token or the lease store is unusable. |
| `narwhal-serve: start router: a startup check failed; the log above names it` | A startup check failed. Consult the preceding log entries for details. |

1. Read the problem and find it in this table.

    | Problem | Action |
    | --- | --- |
    | `--lease-ttl must exceed --lease-renew-interval plus --lease-safety-margin` | Raise `--lease-ttl` or lower the other two options. |
    | `give one of --lease-path, --kubernetes-lease and --lease-url` | Keep one lease store option. |
    | `--standby-of requires --lease-path, --kubernetes-lease or --lease-url for fenced takeover` | Configure the standby to use the same lease store as the primary router. |
    | `--first-start-primary requires --standby-of` | Add `--standby-of` with the URL of the other router. |
    | `the control token equals the engine API key in <variable>; generate a separate token` | Generate a control token that differs from the engine API key. |
    | `` no profile for <engines>: run `narwhal-profile` against the fleet first. Placement requires a profile for exactly the configured engine set. `` | Profile the named engines. See [Profiling engines](../measure/profiling.md). |
    | `` stale profiles for unconfigured engines: <engines>: run `narwhal-profile` against the fleet first. Placement requires a profile for exactly the configured engine set. `` | Profile the fleet again, so that the profile file has exactly the configured engines. |
    | `<engine> profile generation unreadable: <error>; restart its attestation sidecar if it answers HTTP 503` | Restart the attestation sidecar of the engine. |
    | A problem that starts with `first-token calibration` | Calibrate again. See [Running preflight and calibration](../measure/preflight.md). |

2. Start the router again with the same options.

For the complete option reference, see [`narwhal-serve`](../reference/cli/narwhal-serve.md).

<a id="ready-answers-http-503"></a>

## `/ready` returns HTTP 503

`/ready` returns HTTP 503 with `"status": "not_ready"` and a `reason`. `narwhal fleet status` reports the same reason for each router. A completion request to this router receives HTTP 503 with the error type `not_ready`, `standby` or `backend_unavailable`.

1. Request `/ready` from the router and read `reason`. This command prints the body:

    ```bash
    curl -s http://<router host>:<router port>/ready
    ```

2. Find the reason in this table. The earliest matching row sets the value.

    | `reason` | Cause | Section or page |
    | --- | --- | --- |
    | `lease renewal failed` | The router lost its lease and fenced itself. | [The router is fenced](#the-router-is-fenced) |
    | `a sidecar refused lease epoch <epoch>: it has seen epoch <fence>` | An engine sidecar refused a role change of the router, because another router claimed a later epoch. | [The router is fenced](#the-router-is-fenced) |
    | `lease unavailable: <error>` | The lease store did not respond to a claim. | [The lease store refuses or fails](#the-lease-store-refuses-or-fails) |
    | `lease held by another router` | A router that has no `--standby-of` found the lease held at start. | [A restarted router stays not ready](#a-restarted-router-stays-not-ready) |
    | `no fresh handoff`, or another takeover reason | The standby stopped a takeover. | [The standby does not take over](#the-standby-does-not-take-over) |
    | `shutting down` | The router received a stop signal and released its lease. | [Recovering a router](../operate/routers.md) |
    | `whole-wave drain <wave>`, `whole-wave recovery <wave>` or `whole-wave restart required: <reason>` | A whole-wave operation prevents request placement. `/health` reports `maintenance`. | [Restarting engines](../operate/restart-engines.md) |
    | `monitoring degraded: <stage> <class>` | The monitoring loop of the router failed in the named stage. | [Engines](engines.md) |
    | `shadowing` | The router is the standby and follows a primary that responds. | None. This is the state of a healthy standby. |
    | `lease expired` | The lease of the primary passed its safety margin before a renewal. | [The router is fenced](#the-router-is-fenced) |
    | `engine identity validation pending` | The router has not finished the check of each engine's process identity. | [Engines](engines.md) |
    | `no available engines` | Zero engines are eligible for placement. `/health` reports `degraded`. | [Engines](engines.md) |

## The router is fenced

`/health` reports `"status": "fenced"`. If it returns HTTP 503, the router lost its lease or a sidecar refused its lease epoch, and this section applies. If it returns HTTP 200, a problem blocks a takeover or a start. Read `reason` in `/ready` and follow [`/ready` returns HTTP 503](#ready-returns-http-503).

`narwhal_router_role{role="fenced"}` is 1. The router's log has this line:

```text
router fenced: lease renewal failed for epoch <epoch>
```

A fenced router admits no request. It then waits until the lease store responds again, and logs `router fenced: waiting for the lease store to answer: <error>` on the first failed read. Two outcomes follow:

- **No other router claimed the lease**: The router claims its own lease again and logs `router fenced at epoch <epoch> serves again at epoch <epoch>: the lease store answers again, and no other router claimed the lease meanwhile`.
- **Another router holds the lease**: The router logs `router fenced at epoch <epoch>: the router no longer holds the lease; exiting with status 3 so that its supervisor starts it again as the standby`, and exits with status 3.

A router whose role change an engine sidecar refused logs `router fenced at epoch <epoch>: a sidecar refused lease epoch <epoch>: it has seen epoch <fence>; exiting with status 3 so that its supervisor starts it again as the standby`, and exits with status 3. See [Engine-side fence](../concepts/router-failover.md#engine-side-fence).

1. Read the error in the `waiting for the lease store to answer` line, and repair the lease store as in [The lease store refuses or fails](#the-lease-store-refuses-or-fails).
2. Run `narwhal fleet status` and confirm that one router holds the lease and is ready.
3. When the router exited with status 3 and its supervisor did not start it again, start it as the standby. See [Recovering a router](../operate/routers.md).

## The lease store refuses or fails

The router logs `could not claim the lease at start: <error>`, or `/ready` reports `lease unavailable: <error>`. The error identifies the lease store.

### Lease file

| Error | Action |
| --- | --- |
| `lease directory <directory> does not exist` | Mount the shared lease directory on the router host. |
| `lease witness <file> is missing; the shared lease directory is not mounted here` | Mount the shared lease directory on the router host. The `--lease-witness` file exists only on the shared storage. |
| `lock <lock file> stayed held past the wait deadline` | Find the process that has locked the lock file on the shared storage. Check that the storage supports file locks from both router hosts. |
| `cannot claim lease <file>: <error>` with `malformed lease document`, `unknown fields` or `missing fields` | Check that `--lease-path` is the lease file of the pair and no other file. |

### Witness

| Error | Action |
| --- | --- |
| `cannot reach the witness at <url>: <error>` | Start `narwhal-witness`, and open its port to both router hosts. |
| `the answer from <url> carries no signature of this request under the control token; give both routers and the witness the same NARWHAL_ROUTER_TOKEN` | Give both routers and the witness the same control token, then restart the process that held another token. |
| `the witness at <url> refused the request: the request's signature does not match the router control token` | Give both routers and the witness the same control token. |
| `the witness at <url> refused the request: the request's time is <offset>s from the witness's clock, past 30s; synchronize the hosts' clocks` | Synchronize the clocks of the router hosts and the witness host. |
| `the witness answered HTTP 503 to a claim: <answer>` | The witness cannot write its state file. Read the `cannot write witness state <file>: <error>` line in the witness log and repair the file's directory. |

A witness that starts with no state file logs `no witness state at <file>; granting no lease for <seconds>s, until any lease granted before has expired`. Until that time passes, it refuses every claim with `the witness started without its state`, and `narwhal_witness_hold_seconds` reports the seconds that remain. Wait for the hold to end. To keep the hold from recurring, keep the `--state` file across restarts of the witness. For the options, see [`narwhal-witness`](../reference/cli/narwhal-witness.md).

### Kubernetes Lease

| Error | Action |
| --- | --- |
| `cannot read Lease <name>: <error>`, `cannot create Lease <name>: <error>` or `cannot claim Lease <name>: <error>` | Check that the API server is reachable from the router pod, and that the pod's ServiceAccount has access to the Lease. |
| `Lease <name> lasts <seconds>s, longer than this router's --lease-ttl <seconds>; run both routers with the same --lease-ttl` | Run both routers with the same `--lease-ttl`. |

## The standby does not take over

The primary stopped, and the standby still returns HTTP 503 on `/ready`. `narwhal fleet status` reports `no router stands by to take over: <url> is <reason>`, or the `NarwhalRouterDown` alert fires.

The standby attempts a takeover after `--standby-takeover-after` consecutive failed probes of the primary. It then writes the reason that stopped the takeover to `reason` in `/ready` and to `ha.blocked` in `/narwhal/state`.

1. Read `reason` in the standby's `/ready` response.
2. Find the reason in this table.

    | `reason` | Cause | Action |
    | --- | --- | --- |
    | `shadowing` | The standby still receives a valid handoff from the primary. | Check that the primary process stopped. |
    | `no fresh handoff` | The newest handoff that the standby accepted is older than `--standby-max-handoff-age`. With a witness or a Kubernetes Lease, the lease also expired less than that time ago. | With a witness or a Kubernetes Lease, wait. The standby starts cold when the lease has been expired for `--standby-max-handoff-age`. With a lease file, confirm that the primary stopped, then start this router with `--resume` and without `--standby-of`. |
    | `no fresh handoff: <problem>` | The standby refused every handoff of the primary because it cannot read the handoff version. | Run both routers from the same release. |
    | `lease unavailable: <error>` | The lease store did not respond to the claim. | Repair the lease store as in [The lease store refuses or fails](#the-lease-store-refuses-or-fails). |
    | `handoff epoch <epoch> cannot precede claimed epoch <epoch>` | Another router held the lease between the handoff and the claim. | Run `narwhal fleet status` and find the lease holder. |
    | `handoff names <engines>, this fleet is <engines>` | The two routers load different engine sets. | Give both routers the same router fleet file. |
    | `handoff engine restart policy mismatch` | The two routers load different values of `engine_restart_policy`. | Give both routers the same router fleet file. |
    | `handoff lacks an available engine's process identity` | The handoff has no process start for an engine that is eligible for placement. | Restart the engines as in [Restarting engines](../operate/restart-engines.md). |
    | A reason that starts with `no profile for <engines>:` | The profile file of the standby lacks an engine that the primary served. | Give the standby the profile file of the primary. |
    | `lease expired while applying handoff` or `lease expired during identity validation` | The router could not renew its lease during the takeover. | The router exits with status 3, and its supervisor starts it again as the standby. If this repeats, repair the lease store as in [The lease store refuses or fails](#the-lease-store-refuses-or-fails). |
    | `standby polling stopped: <error>` | The standby loop stopped on an error. The log has the traceback after `standby polling stopped on an error`. | Restart the standby. |
    | `the sidecar of <engine> refused lease epoch <epoch>: it has seen epoch <fence>` | The engine's sidecar admitted a later epoch than the claim. Another router claimed that epoch, or the lease store counts epochs from 1 again. | Run `narwhal fleet status`. When no other router holds the lease, [clear the lease fences](#clear-the-lease-fences). |

3. Search the log of the standby for `refused the primary's handoff` and `handoff request failed`, and find the rest of the line in this table.

    | Line ends with | Cause | Action |
    | --- | --- | --- |
    | `handoff signature does not match the control token` | The two routers have different control tokens. | Give both the same token and restart the standby. |
    | `handoff is not signed over the nonce of this request: a replay` | The handoff responds to a different request from the one the standby sent. Something between the routers replays recorded responses. | Find the process that responds in place of the primary at the URL of `--standby-of`. |
    | `handoff version 2 from a primary that signs over a nonce: a replay, or X-Narwhal-Handoff-Nonce did not reach the primary` | A proxy between the routers drops the nonce header, or recorded responses are replayed. | Let the proxy pass `X-Narwhal-Handoff-Nonce`, or point `--standby-of` at the primary directly. |
    | `HTTP 422` | A proxy between the routers changes `X-Narwhal-Handoff-Nonce`, so the primary refuses the request. | Let the proxy pass `X-Narwhal-Handoff-Nonce` unchanged, or point `--standby-of` at the primary directly. |

A completed takeover logs `TAKEOVER: claimed epoch <epoch> after <count> failed probes; applied run <run> with <count> roles; <seconds>s since last good answer`. A takeover with no handoff, which a witness or a Kubernetes Lease allows, logs a line that starts with `COLD START`.

### Clear the lease fences

A lease store that counts epochs from 1 again, such as a removed lease file, a recreated Kubernetes Lease or a witness that started without its state file, is below the fence of every engine sidecar. Clear the fences, then start the routers again:

1. Stop both routers.
2. Clear the fence of each engine:
    - On SSH hosts, remove `lease-fence.json` from the engine's launch directory, `runs/deploy/<run id>/stages/engine-prepare/<role>/attempt-<n>/launch` on its host, and restart its sidecar with `docker restart narwhal-<run id>-sidecar-<n>`.
    - On Kubernetes, delete the engine pods. Their replacements start with empty fences.
3. Start the routers as in [Recovering a router](../operate/routers.md).

## A restarted router stays not ready

A router that starts with no `--standby-of` while the other router holds the lease reports `lease held by another router` in `/ready`. It does not shadow the lease holder, so it never takes over.

1. Stop the router.
2. Start it again with `--standby-of` set to the URL of the router that holds the lease. With `--first-start-primary` as well, the router becomes the primary only when the lease is absent, free or expired for longer than `--standby-max-handoff-age`, and the standby otherwise. With `--kubernetes-lease`, it becomes the primary only when the Lease has never been held.

`narwhal deploy run` starts the routers of a pair with these options. See [Recovering a router](../operate/routers.md).

## The active router has no standby

`narwhal fleet status` ends with the outcome `degraded` and this error, or the `NarwhalStandbyRouterDown` alert fires:

```text
no router stands by to take over: <url> is <reason>
```

`<reason>` is `no answer` for a router that did not respond, and the router's `/ready` reason otherwise. Every reason other than `shadowing` counts as no standby.

1. For `no answer`, start the stopped router with `--standby-of` set to the active router.
2. For another reason, find it in [`/ready` returns HTTP 503](#ready-returns-http-503).

## Two routers are ready

The `NarwhalMultipleRoutersReady` alert fires: more than one router of the fleet reports `narwhal_router_ready` as 1 for 30 seconds.

1. Request `/ready` from each router and compare `epoch` and `holder`.
2. Compare the lease store options of the two routers: `--lease-path`, `--lease-url` or `--kubernetes-lease`. Two routers configured with different stores each hold a lease of their own.
3. For a lease file, check that both hosts mount the same shared directory at the path. Add `--lease-witness` so that a router whose mount is missing cannot write a lease to its local disk.
4. Stop the router with the lower epoch. When the epochs are equal, stop either router.
5. Start the stopped router as the standby of the other with the corrected options, and confirm with `narwhal fleet status` that one router is ready and the other reports `shadowing`.
