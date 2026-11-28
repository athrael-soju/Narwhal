---
description: Apply a configuration overlay to a running fleet, cold-restart it, or restore the baseline configuration from the fleet control console.
---

# Overlays, cold restarts and restores

The **Configuration** view shows the session's baseline file and, under **Changed from baseline**, each setting in the current configuration that differs from the baseline.

Overlays, cold restarts and restores are [exclusive actions](04-Sessions.md#exclusive-actions).

## Configuration overlays

An overlay is a partial fleet document that the service merges onto the current fleet configuration as a JSON merge patch (RFC 7386):

- An object merges key by key.
- `null` removes a key, which returns the field to its default.
- Any other value, arrays included, replaces the current value.

An overlay may change the `slo`, `controller`, `serving` and `recovery` sections, with the fields in [Fleet schema](../../configuration/01-Fleet-Schema.md#minimal-fleet-definition), [Serving and role control](../../configuration/02-Serving-and-Role-Control.md) and [Recovery and validation](../../configuration/03-Recovery-and-Validation.md), plus keys that start with `_`.

For example, this overlay adds 10% of the TTFT target to the admission budget:

```json
{"serving": {"admission_margin": 0.1}}
```

### Apply an overlay

Applying an overlay requires the `router_restart` hook.

1. Enter the overlay in the **Configuration** view.
2. Select **Check overlay**. This dry run lists each setting the overlay changes, with its current and new value, or the validation errors.
3. Select **Apply overlay** and confirm.

The service validates the merged configuration as `narwhal config validate` does, saves it in the session directory, and restarts the router with it through the `router_restart` hook.

On a router pair, the hook must restart both routers, each with a copy of the file at `NARWHAL_CONTROL_FLEET` on its own host, the standby first. Copy the file unchanged: the service compares its SHA-256 with the file each router loaded. On a fleet that `narwhal deploy` runs, the routers are systemd units, so a hook that restarts them by hand leaves `narwhal deploy status` reporting them as `mismatch`, and the next `narwhal deploy run` replaces them with routers that load the run's own fleet file.

## Cold restart

**Cold restart** runs the `cold_restart` hook with the current fleet configuration file.

## Restore the baseline

Select **Restore baseline** to return the fleet to the state the session started from. For membership, that state is the set of engines the baseline fleet configuration names, so restore also removes an engine that joined before the session and returns a baseline engine that left before it. Ending a session keeps its changes, so restore before you end it.

Restore baseline is an [exclusive action](04-Sessions.md#exclusive-actions) and undoes the session's changes in this order:

1. If the current configuration differs from the baseline, the service restarts the router with the baseline through the `router_restart` hook and waits for readiness, as in [Router readiness](#router-readiness).
2. The service then returns each member engine the session changed, one engine at a time. For each engine, it first runs the `engine_resume` hook if the session paused the engine, or the `engine_start` hook if the session stopped it. It then calls the router's readmit if the session drained the engine.
3. The service brings back each baseline engine missing from the router's membership. It runs the `engine_start` hook when one of your own is configured, then joins the engine with its baseline entry, with each `${VARIABLE}` endpoint resolved from the service's environment.
4. The service removes from the router's membership each engine missing from the baseline.

For step 3, set each `${VARIABLE}` that a returning engine's endpoints use to the value the router uses, in the service's environment. For an engine of step 3, the `engine_start` hook runs even when the engine's process is running, so the hook must succeed for a running engine. The router refuses a returning engine unless its profile store holds a profile for each member and that engine, as in [Joining and removing engines](../08-Joining-and-Removing-Engines.md#profile-the-engine). After a removal, the store keeps the removed engine's profiles until a merge whose `--fleet` file omits the engine drops them, as the [store update after a removal](../08-Joining-and-Removing-Engines.md#update-the-fleet-file-and-the-profile-store) and the merge for another engine's join do. While the store still holds them, an engine that left returns with its stored profile when its [process generation](../../configuration/01-Fleet-Schema.md#attestation) matches that profile.

After step 1, the service reads the router's `GET /narwhal/engines` and compares it with the baseline to find the engines of steps 3 and 4. With a router that lacks this route, the service uses the joins and leaves the session recorded.

The run record holds each step as it completes. When a step fails, the run record holds that step too, and the restore fails with its status. Select **Restore baseline** again to continue from the fleet's current state.

## Router readiness

After an overlay, a cold restart or a configuration restore, the service polls `GET /ready` every second until it returns HTTP 200. With `router.urls`, it asks every router of the pair each time, and the wait ends when one of them returns HTTP 200 and every other one answers, as a standby does with HTTP 503. When `router.timeout_s` passes first, the action fails with HTTP 504, and `router <url> did not answer` names a router that never answered. The readiness record lists each router's answer under `routers`.

Once the routers answer, the service also reads each router's `router.fleet_sha256` from [`GET /narwhal/lifecycle`](../../http-api/07-Handoff-and-Lifecycle.md#get-narwhallifecycle), the SHA-256 of the fleet file it loaded, and keeps waiting until every router names the file it gave the hook. A router the hook did not restart, such as a standby that took the lease with the previous configuration, fails the action with HTTP 504 and `router <url> did not load <file>`. Each router's digest is in the readiness record beside its answer.

If the `router_restart` hook succeeds but the router misses that deadline, the overlay still applies to the session.
