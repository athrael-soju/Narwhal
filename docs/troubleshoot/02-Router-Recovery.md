---
description: Fail over to the standby Narwhal router and roll back a router release.
---

# Router failover and rollback

The steps are for routers you start yourself. The note under them gives the `narwhal deploy` counterpart. On Kubernetes, the Lease picks the holder and the kubelet restarts a failed router, as [Node loss](../deploy/Kubernetes.md#node-loss) describes.

## Router failover

### Primary router failed

1. Query `/ready` and `/narwhal/lifecycle` on both routers.
2. Identify the lease holder: its `/narwhal/lifecycle` reports `router.controls_fleet: true`.
3. Wait for the lease holder's `/ready` to return HTTP 200.
4. Send load-balancer traffic to that router.
5. Check the active router against the last persisted state handoff:
    - Its lease epoch is higher than the failed primary's last epoch.
    - Its roles match the handoff.
    - Its `/narwhal/state` counters match the handoff.
6. Add `--standby-of <active-router>` (the active router's URL) to the old primary's launch command.
7. Restart the old primary.

On a `narwhal deploy` fleet, the HAProxy checks send traffic to the lease holder, so step 4 needs no action. Both router containers run with `--standby-of` the other router, so skip step 6. Docker restarts a router that failed. A router stopped with `SIGTERM` exits cleanly and Docker does not restart it. For step 7, run `narwhal deploy run --run <run>`. Its `router-start` stage starts the old primary again, and the old primary rejoins as the standby.

The recovered standby:

- returns HTTP 503 from `/ready`
- rejects direct completion requests with HTTP 503

When both routers return HTTP 503 from `/ready`, read the refusal reasons. If a reason names lease storage or a clock bound, repair the storage or clock. Leave the lease holder and fencing in place. For any other reason, fix what the reason names.

### State handoff is stale or incompatible

The standby's `/ready` returns HTTP 503 with the reason `no fresh handoff` in two cases. The state handoff of the previous lease epoch expired, or the previous router exited before it saved one. A wrong epoch in the state handoff also makes the standby's `/ready` return HTTP 503.

On a Kubernetes Lease, the standby claims the Lease as a [cold start](../cli/Serve.md#standby-takeover-and-lease-fencing) when the Lease is absent, or expired for longer than `--standby-max-handoff-age`. The reason then clears.

On a lease file, a standby never serves without a handoff, so the reason stays until you restart the pair. Follow the steps under "If handoff restoration fails" below.

When the primary runs a release with another handoff version, the reason reads `no fresh handoff: incompatible handoff version: the primary writes version 1 and this router reads version 2, ...`. The standby logs the same refusal once at `ERROR`. The standby keeps refusing the handoff of that primary, so it cannot take over. Run both routers on one release, as [Upgrading across a handoff-version change](../operate/04-Upgrade-and-Validate.md#upgrading-across-a-handoff-version-change) describes.

1. Keep client traffic stopped.
2. Restore a compatible router release.
3. Restore the [deployment set](../operate/01-Start-Routers.md#keeping-one-deployment-set).

If handoff restoration fails:

1. Open a maintenance window.
2. Set `recovery.resume: false` in the fleet configuration.
3. Drop `--resume` and `--standby-of` from one router's launch command.
4. Wait until the old router stops or fences itself and its lease expires.
5. Start that router from its opening roles.
6. Admit traffic.

## Router rollback

1. Follow [Rolling back](../operate/04-Upgrade-and-Validate.md#rolling-back).
2. Run the drills in [Validating every release](../operate/05-Release-Drills.md#validating-every-release).
