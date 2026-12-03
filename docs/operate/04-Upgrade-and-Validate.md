---
description: Roll Narwhal upgrades out across state handoff versions, and roll back.
---

# Upgrade and rollback

On a fleet that `narwhal deploy` runs, a new release is a new `spec.release` and a new `narwhal deploy run`, as [Deploying a new release](../Deploy.md#deploying-a-new-release) describes. To roll back, run it again with the previous release's `spec.release` and workstation Narwhal.

The procedures below upgrade a router pair that you start and supervise yourself, as [Starting a router pair](01-Start-Routers.md#starting-a-router-pair) describes. Upgrade the standby, hand traffic to it, then upgrade the former active router, so one router admits traffic throughout. This needs both releases to write the same [handoff version](01-Start-Routers.md#keeping-one-deployment-set). A router reads a handoff only when its `schema_version` equals the version its own build writes. When the versions differ, use the maintenance window below. Do not [join or remove engines](08-Joining-and-Removing-Engines.md) while the two routers run different releases.

## Rolling upgrade with compatible handoff versions

### Upgrading the standby

1. Record the active router's `ha.epoch` from `/narwhal/state`.
2. Stop the standby and install the new deployment set on its host.
3. Start the upgraded router as standby.
4. Check that its `/health` returns HTTP 200 and its `/ready` returns HTTP 503.

### Handing off to the upgraded router

1. Stop the old active router gracefully.
2. Check that the upgraded router's `ha.epoch` exceeds the epoch you recorded in [Upgrading the standby](#upgrading-the-standby).
3. Check that it is the only backend returning HTTP 200 from `/ready`.

### Upgrading the former active router

1. Install the same deployment set on the stopped router's host.
2. Start that router as standby and wait for its `/ready` to return HTTP 503.

## Upgrading across a handoff-version change

A router rejects a handoff whose `schema_version` differs from its own, whether older or newer. A standby that polls such a handoff from the primary logs `refused the primary's handoff: incompatible handoff version: ...` once, reports `no fresh handoff: incompatible handoff version: ...` from `/ready` and `/narwhal/state`, and cannot take over. On a lease file it does not serve even after the primary stops and frees the lease. A standby there never [starts the pair cold](../cli/Serve.md#standby-takeover-and-lease-fencing), because over NFS two routers can both miss the other's claim. A router started with `--resume` fails at startup on a saved handoff of another version. The upgrade therefore needs a maintenance window, and no router serves from step 1 until the first router is ready in step 3.

1. Stop ingress, then stop both routers gracefully, so the primary releases the lease. After a `SIGKILL`, wait `--lease-ttl` seconds for the lease to expire.
2. Install the same deployment set on both hosts. Set `recovery.resume: false` and drop `--resume`, since neither router can resume from the other release's handoff. A standby ignores an old handoff at its state path and logs `ignoring the saved handoff`.
3. Start the first router as [Starting a router pair](01-Start-Routers.md#starting-a-router-pair) shows, without `--standby-of`, and wait for its `/ready` to return HTTP 200. It claims the free lease and serves its configured engine set. With `--first-start-primary` instead, it starts as a standby until the lease expires for longer than `--standby-max-handoff-age`, 30 seconds by default. It then starts as the primary.
4. Start the second router with `--standby-of` set to the first, and wait for its `/ready` to return HTTP 503 with reason `shadowing`.
5. Confirm that the first router holds the lease and is the only backend returning HTTP 200 from `/ready`, then restore ingress.

## Rolling back

1. Remove the router you are rolling back from the load balancer, then stop the new router gracefully.
2. Inspect the rollback build's contract support:

    ```bash
    narwhal-check --print-contract-versions
    ```

3. Restore these as one unit:
    - the code
    - the configuration
    - the profiles
    - the first-token calibration artifact for the live process generations
    - a state handoff the restored build supports
4. Run preflight. If its `profile` or `calibration` gate reports a changed process generation, regenerate the profiles and the [first-token calibration](../deploy/06-Profile-and-Preflight.md#reusing-or-repeating-the-calibration).
5. To start with fresh roles and zeroed counters, set `recovery.resume: false` and drop `--resume`.
6. Confirm that exactly one router holds the lease: the rollback router or its fenced peer.
7. Start the rollback build and check that `/health` reports `status: ok` and `/ready` returns HTTP 200.
8. Check that roles and cumulative counters are present, then send one completion request and confirm it succeeds.
9. Return the router to service, then restore its standby.
