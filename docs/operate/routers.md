---
description: Verify router failover, restart routers, resume a single router from its saved state and recover a fenced router.
type: guide
---

# Recovering a router

Use this guide to verify an automatic failover, restart a router, or recover a router that has stopped serving requests. Start with `narwhal fleet status`, then choose a procedure:

| Situation | Procedure |
| --- | --- |
| A router in a pair stopped | [Verify router failover](#verify-router-failover) |
| You need to restart a router | [Restart a router](#restart-a-router) |
| `router-start` failed during a deployment | [Recover from a failed router start](#recover-from-a-failed-router-start) |
| A single router must keep its roles and counters across restarts | [Resume a single router from its saved state](#resume-a-single-router-from-its-saved-state) |
| `/health` reports `fenced` and `/ready` returns HTTP 503 | [Recover a fenced router](#recover-a-fenced-router) |

For the failover design, see [Router lease and failover](../concepts/router-failover.md).

## Prerequisites

- Run the commands from a location where `narwhal fleet` can find the fleet file. See [Commands and routes](index.md#commands-and-routes).
- For SSH fleets, run `narwhal deploy` from the directory that contains the fleet file, the secrets file and the run directory.

## Verify router failover

In a router pair, the standby takes over automatically when the primary fails. Use these steps to confirm the takeover and restore redundancy.

### Confirm the new lease holder

```bash
narwhal fleet status
```

The new primary reports `holds the lease, ready`, and the lease epoch is one higher than before. Until the other router is back, the command also reports `no router stands by to take over` and exits with status 3.

In the log of the new primary, the takeover entry starts with `TAKEOVER: claimed epoch`.

### Recover the former lease holder

On SSH hosts, Docker restarts the former primary, which then joins as the standby. If its container has stopped or is missing, run the deployment again:

```bash
narwhal deploy run
```

The `router-start` stage prints `router-start: the lease is held by <holder>` and starts the router as the standby.

Run `narwhal fleet status` again. Redundancy is restored when one router reports `holds the lease, ready` and the other reports `not ready (shadowing)`.

### Tune failure detection

The standby probes the primary and copies its state at a fixed interval. After the configured number of consecutive failed probes, it attempts a takeover. It can claim the lease once the primary has released it or the lease has expired.

| `narwhal-serve` option | Default | Description |
| --- | --- | --- |
| `--standby-probe-interval` | 0.25 s | Interval between probes. |
| `--standby-takeover-after` | 4 | Consecutive failed probes before a takeover attempt. |
| `--standby-max-handoff-age` | 30 s | Maximum age of the copied state that the standby can take over with. |

For all options, see [`narwhal-serve`](../reference/cli/narwhal-serve.md).

## Restart a router

On SSH hosts, stop the router container on its host:

```bash
docker stop <router container>
```

The router stops accepting requests, saves its state and releases the lease. Requests in flight can finish within the graceful timeout. In a pair, the standby takes over. A fleet with a single router is unavailable until the router starts again.

Start the router again from the workstation:

```bash
narwhal deploy run
```

Verify the result with `narwhal fleet status`. In a pair, the restarted router reports `not ready (shadowing)`. The command exits with status 0 when every engine matches the fleet file.

If Docker restarted the router after a crash, `narwhal deploy status` reports it as `restarted and checked`, and no action is required.

!!! note

    On SSH hosts, `narwhal deploy run` also restarts every router when the installed Narwhal version uses different container mounts, even if only the CLI was upgraded. Router pairs fail over to the standby and back. Single-router fleets are unavailable during the restart.

## Recover from a failed router start

On SSH hosts, a deployment that changes the fleet file or the engines replaces both routers of a pair. The `router-start` stage stops the outdated standby so that the new primary can claim the lease. If the new primary fails to start, the stage restores service as follows:

1. The stage checks whether a router is running on the primary host.
2. If no router is running, or the host cannot be checked, the stage restarts the standby container that it stopped.
3. The standby claims the lease.
4. The standby runs its takeover checks and starts serving.

The stage still fails. When it has restarted the standby, it prints:

```text
router-start: <primary>'s router did not start; started <standby>'s halted router again, which takes the lease and serves when its takeover checks pass
```

Fix the cause of the failed start and run `narwhal deploy run` again. Once the new primary is running, the stage removes the old standby container.

If the stage did not restart the standby, follow the error message:

| Error message | Action |
| --- | --- |
| `a router still runs on <primary>` | Check the running router with `narwhal fleet status`. To start the standby manually, run the `docker start` command from the message on the standby host. |
| `did not start again` | Run the `docker start` command from the message on the standby host. |
| `was removed, replaced or is already running` | Run `docker ps -a` on the standby host to check the container. |

A standby that was configured with different lease options cannot join the new pair. The stage removes its container before it starts the primary and does not restart it.

## Resume a single router from its saved state

By default, a restarted single router starts with the roles from the fleet file and resets its counters. Enable resume to restore roles, ejections, lifecycle state and counters from the state file that the router saved at `recovery.state_path`. Routers started with `--standby-of` ignore this setting and copy their state from the lease holder.

### Turn resume on

Set `spec.recovery.resume` in the fleet file:

```yaml
spec:
  recovery:
    resume: true
```

Apply the change:

```bash
narwhal deploy run
```

For manually started routers, use the `--resume` option instead. For all recovery settings, see [Engine recovery](../reference/configuration/recovery.md).

### Check the resumed router

Check the router log for a line that starts with `handoff applied:`. It reports the age of the saved state, the number of restored roles and ejected engines, and the restored request counters.

The router rejects the saved state if it lists different engines, was saved under a different `recovery.engine_restart_policy`, or lacks the process identity of an available engine.

!!! warning

    If the router rejects the saved state and the fleet has an engine contract, no engine receives requests, and `/ready` reports `whole-wave restart required: handoff rejected: ...`. Restart the engines as described in [Restarting engines](restart-engines.md#restart-the-entire-fleet-under-whole_wave).

## Recover a fenced router

A router that cannot confirm its lease fences itself and stops serving. Read the `reason` field of its `/ready` response and take the matching action:

| `reason` | Action |
| --- | --- |
| `lease renewal failed` | Restore the lease store: the witness on SSH hosts or the Lease on Kubernetes. The router resumes automatically if no other router has claimed the lease. Otherwise it exits with status 3, and its supervisor restarts it as the standby. |
| `lease unavailable: ...` | Restore the lease store. The router cannot reach it to claim the lease. |
| `no fresh handoff` | Start the former lease holder again. The standby cannot take over because its copied state is older than `--standby-max-handoff-age`. |
| `no fresh handoff: incompatible handoff version ...` | Stop both routers and start them on the same release. See [Upgrading a fleet](upgrade.md#upgrade-manually-started-routers). |
| `lease held by another router` | Stop the other router, or start this one with `--standby-of`. |

For any other reason, see [Routers and failover](../troubleshooting/routers.md).

The router has recovered when `/health` reports a status other than `fenced`. `/ready` then returns HTTP 200 on the lease holder and HTTP 503 with the reason `shadowing` on the standby.
