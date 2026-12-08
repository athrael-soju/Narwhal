---
description: Follow a takeover by the standby router, restart a router, resume a single router from its saved state and recover a fenced router.
type: guide
---

# Recovering a router

Select the recovery procedure based on the results of `narwhal fleet status` and `/ready`:

| Situation | Procedure |
| --- | --- |
| A router of a pair stopped | [Verify router failover](#verify-router-failover). The standby takes over automatically. Confirm the new lease holder and recover the other router. |
| You stop a router yourself | [Restart a router](#restart-a-router) |
| The fleet has one router, and it must keep its roles and counters across a restart | [Resume a single router from its saved state](#resume-a-single-router-from-its-saved-state) |
| A router runs, `/health` reports `fenced` and `/ready` returns HTTP 503 | [Recover a fenced router](#recover-a-fenced-router) |

For the lease and the takeover mechanism, see [Router lease and failover](../concepts/router-failover.md). For the router options named here, see [`narwhal-serve`](../reference/cli/narwhal-serve.md). For symptoms that these steps do not clear, see [Routers and failover](../troubleshooting/routers.md).

## Prerequisites

- Run the commands where `narwhal fleet` finds the fleet file. See [Commands and routes](index.md#commands-and-routes).
- Know the state of both routers from `narwhal fleet status`. See [Checking fleet state](state.md).

## Verify router failover

In a router pair, the standby initiates takeover automatically. No operator command is required.

The standby polls the lease holder's `/ready` route and fetches its state handoff every 0.25 seconds. It reports `shadowing` on its own `/ready` route. Four failed probes in a row trigger a takeover attempt. The standby accepts handoffs up to 30 seconds old and can claim the lease after the former holder releases it or the lease expires. Set `--standby-probe-interval`, `--standby-takeover-after` and `--standby-max-handoff-age` to change these values. After claiming the lease, the standby restores roles, ejections, lifecycle state and counters from the handoff, then checks each engine's process identity before serving. Its log entry begins `TAKEOVER: claimed epoch`.

### Confirm the new lease holder

```bash
narwhal fleet status
```

After takeover, `narwhal fleet status` shows the new primary as `holds the lease, ready`, with the lease epoch increased by one. The command exits with 3 and reports `no router stands by to take over` until the other router starts shadowing the new primary.

### Recover the former lease holder

A router that cannot renew its lease fences itself: it stops serving requests and reports `lease renewal failed`. When another router has claimed the lease, the fenced router exits with status 3. On SSH hosts, Docker starts its container again, and the router starts as the standby of the new holder.

Rerun the deployment if the router container has stopped:

```bash
narwhal deploy run
```

`run` starts a router whose container is gone. In a pair, the `router-start` stage reads the lease first. While the other router holds the lease, the stage prints `router-start: the lease is held by <holder>`, and the started router shadows that holder.

Run `narwhal fleet status` again. The new primary should report `holds the lease, ready`, and the recovered router should report `not ready (shadowing)`. Once both lines appear, the pair is back in service.

## Restart a router

A router that stops on a signal fails its readiness, stops listening, saves its state handoff and releases the lease. Its requests in flight then have the graceful timeout to finish. In a pair, the standby then takes over as in [Verify router failover](#verify-router-failover).

On SSH hosts, upgrading only the CLI can change router container mounts. If the mounts change, the next `narwhal deploy run` restarts every router. In a pair, the standby takes the lease during the restart, then returns it to the primary. A single router stops serving during its restart.

To restart a router on SSH hosts:

!!! warning

    A single router stops serving requests during the restart.

1. Stop the container on the router host. Replace `<run id>` with `run_id` from `run.json`:

    ```bash
    docker stop narwhal-<run id>-router
    ```

2. Run the deployment from the workstation:

    ```bash
    narwhal deploy run
    ```

When Docker restarts a router after a failure, `narwhal deploy status` shows `restarted and checked`. In a pair, `narwhal fleet status` confirms that the recovered router is shadowing the lease holder. It exits with 0 when every engine matches the fleet file.

Before starting the primary, `router-start` checks the standby. If the standby uses different lease options, the stage removes its container. If it uses the same lease options but serves a different fleet file or different engines, the stage stops the container and keeps it. After a successful primary start, the stage removes the retained container.

If primary startup fails, the stage reports the failure. What happens to the retained standby depends on the primary host and the standby container.

| Condition | What to expect |
| --- | --- |
| No router is running on the primary host | The stage restarts the retained standby. The standby takes the lease and serves once its takeover checks pass. |
| The stage cannot reach the primary host to check | It also restarts the retained standby. The error reports that the primary host could not be checked. |
| A router is still running on the primary host | The standby remains stopped. The error gives the `docker start` command for its container. |
| The standby container has been removed, replaced or is already running | The error identifies the standby host. Run `docker ps -a` there to check the container's state. |

When the stage restarts the retained standby after confirming that no router is running on the primary host, it prints this line before the error:

```text
router-start: <primary>'s router did not start; started <standby>'s halted router again, which takes the lease and serves when its takeover checks pass
```

## Resume a single router from its saved state

A fleet with one router has no standby with a copy of its state. By default, a restarted router starts from the fleet file: each engine has its configured role, and the counters start at zero. With `recovery.resume`, the router restores the roles, the ejections, the lifecycle state and the counters from the state handoff that it saved at `recovery.state_path`. A router with `--standby-of` ignores the setting, because it takes its state from the lease holder.

### Turn resume on

Set `spec.recovery.resume` to `true` in the fleet file, and run the deployment again. For the field, see [Engine recovery](../reference/configuration/recovery.md).

```yaml
spec:
  recovery:
    resume: true
```

A manually started router accepts the option `--resume` in place of the setting.

### Check the resumed router

The router log has a line that starts with `handoff applied:`. It reports the gap since the handoff, the number of roles and ejected engines the router restored, and the restored request counters.

!!! warning

    When the router refuses its saved handoff and the fleet has an engine contract, the router keeps every engine out of placement and reports `whole-wave restart required: handoff rejected: ...` on `/ready`. Restart the engines as [Restarting engines](restart-engines.md#restart-the-entire-fleet-under-whole_wave) describes.

The router refuses a handoff that lists other engines than the fleet, that was written under another `recovery.engine_restart_policy`, or that lacks the process identity of an available engine.

## Recover a fenced router

A fenced router reports `fenced` on `/health` and returns HTTP 503 on `/ready`. The `reason` field of `/ready` gives the cause:

| `reason` | Action |
| --- | --- |
| `lease renewal failed` | The router lost contact with the lease store. When the store responds again and no other router claimed the lease, the router resumes serving automatically. Otherwise it exits, and its supervisor starts it as the standby. Restore the lease store: the witness on SSH hosts, the Lease on Kubernetes. |
| `lease unavailable: ...` | The router cannot reach the lease store to claim the lease. Restore the lease store. |
| `no fresh handoff` | The last handoff is older than `--standby-max-handoff-age`. With a lease file, restart the lease holder. With a witness or Kubernetes Lease, wait for a cold start. |
| `no fresh handoff: incompatible handoff version ...` | The two routers run releases that share no handoff version. Stop both and start both on the same release. See [Upgrading a fleet](upgrade.md#upgrade-manually-started-routers). |
| `lease held by another router` | A router without a peer started while another router holds its lease. Stop the other router, or start this one with `--standby-of`. |

For every other reason, see [Routers and failover](../troubleshooting/routers.md).

The router has recovered when its `/health` reports a status other than `fenced`. `/ready` then returns HTTP 200 on the router that holds the lease, unless it reports another `reason`, and HTTP 503 with the reason `shadowing` on its standby.
