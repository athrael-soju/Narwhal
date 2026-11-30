---
description: Fail over to the standby Narwhal router and roll back a router release.
---

# Router failover and rollback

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

On a `narwhal deploy` fleet, HAProxy's checks send traffic to the lease holder by themselves, so step 4 needs nothing. Both router containers already run with `--standby-of` the other router, so skip step 6. Docker restarts a router that failed. A router stopped with `SIGTERM` exits cleanly, and Docker does not restart it, so run `narwhal deploy run --run <run>` for step 7: its `router-start` starts the old primary again, which rejoins as the standby.

The recovered standby:

- returns HTTP 503 from `/ready`
- rejects direct completion requests with HTTP 503

When both routers return HTTP 503 from `/ready`, read the refusal reasons. If a reason names lease storage or a clock bound, repair the storage or clock with the lease holder and fencing left in place. For any other reason, fix what the reason names.

### State handoff is stale or incompatible

The standby's `/ready` returns HTTP 503 with reason `no fresh handoff` when the previous lease epoch's state handoff expired or the previous router exited before persisting one. On a Kubernetes Lease, once the Lease has been absent, or expired for longer than `--standby-max-handoff-age`, the standby claims it as a [cold start](../cli/Serve.md#standby-takeover-and-lease-fencing) and the reason clears. On a lease file the reason stays until you restart the pair, because a standby there never serves without a handoff: follow the steps under "If handoff restoration fails" below. A wrong epoch in the state handoff also returns HTTP 503 from the standby's `/ready`.

When the primary runs a release with another handoff version, the reason reads `no fresh handoff: incompatible handoff version: the primary writes version 1 and this router reads version 2, ...`, and the standby logs the same refusal once at `ERROR`. The standby keeps refusing that primary's handoff, so it cannot take over. Run both routers on one release, as [Upgrading across a handoff-version change](../operate/04-Upgrade-and-Validate.md#upgrading-across-a-handoff-version-change) describes.

1. Keep client traffic stopped.
2. Restore a compatible router release.
3. Restore the [deployment set](../operate/01-Start-Routers.md#keeping-one-deployment-set).

If handoff restoration fails:

1. Open a maintenance window.
2. Set `recovery.resume: false` in the fleet configuration.
3. Drop `--resume` and `--standby-of` from one router's launch command.
4. Wait until the old router has stopped or fenced itself and its lease has expired.
5. Start that router from its opening roles.
6. Admit traffic.

## Router rollback

1. Follow [Rolling back](../operate/04-Upgrade-and-Validate.md#rolling-back).
2. Run the drills in [Validating every release](../operate/05-Release-Drills.md#validating-every-release).
