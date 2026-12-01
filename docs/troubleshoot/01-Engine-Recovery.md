---
description: Recover failed engines and whole engine waves in a Narwhal fleet.
---

# Engine and whole-wave recovery

The steps are for a fleet you supervise yourself. On a fleet that `narwhal deploy` runs, follow the `narwhal deploy run --run <run>` paragraph under [One engine failed unexpectedly](#one-engine-failed-unexpectedly). On Kubernetes, the kubelet restarts a failed container, as [Engine restarts](../deploy/Kubernetes.md#engine-restarts) describes.

Prerequisites:

- the management host from [Engine restart and process replacement](../operate/03-Restart-Engines.md) for lifecycle requests
- a complete [`engine_contract`](../configuration/01-Fleet-Schema.md#engine-shape-and-compatibility-contract) in the fleet configuration

## Engine failure

### One engine failed unexpectedly

1. Check that the router ejected or quarantined the engine.
2. Check that the other engines receive work.
3. Save the engine boot log.
4. Save the supervisor exit reason.

For a planned restart, follow [Restarting one engine](../operate/03-Restart-Engines.md#restart-one-engine). When `recovery.engine_restart_policy` is `whole_wave`, follow [Whole-wave recovery](#whole-wave-recovery). On a `narwhal deploy` fleet, nothing restarts a failed engine. Run `narwhal deploy run --run <run>`. It starts the engine from a fresh launch directory and attests it. It then restarts the sidecar of the engine and asks the router that controls the fleet to readmit the engine. [On a fleet that `narwhal deploy` runs](../operate/03-Restart-Engines.md#on-a-fleet-that-narwhal-deploy-runs) describes these steps. Then follow steps 7 and 8 below.

When it is `individual` on a fleet you supervise yourself, recover the engine with these steps:

1. Start the engine.
2. Verify its endpoints per [Replacing the process](../operate/03-Restart-Engines.md#replace-the-process).
3. Restart its attestation sidecar through the configured process manager.
4. Read the sidecar log.
5. Repair each named endpoint or contract failure.
6. If the engine's [process generation](../Core-Concepts.md#terms) changed:
    1. [Activate fresh profiles while preserving its hold](../operate/03-Restart-Engines.md#activating-replacement-profiles).
    2. Request readmission.
7. Follow `/narwhal/lifecycle` until readmission completes.
8. Confirm `accepts_new: true`.

If the lifecycle state becomes `blocked`:

1. Repair the failure named in `engines.<id>.error`.
2. Send `POST /narwhal/lifecycle/readmit` with body `{"engines":["<id>"]}`.

## Whole-wave recovery

Triggers for whole-wave recovery:

- `recovery.engine_restart_policy` is `whole_wave`
- a stale-peer assertion
- a transfer stall that kills a peer
- a process replacement that invalidates shared peer state

Steps for whole-wave recovery:

1. [Start a whole-wave drain](../operate/03-Restart-Engines.md#drain-the-wave).
2. If drain identity capture fails, follow [Recovering an unplanned whole-wave hold](../operate/03-Restart-Engines.md#recover-an-unplanned-whole-wave-hold).
3. Wait until `wave.ready_to_stop` is `true`.
4. Confirm `/ready` returns HTTP 503.
5. Stop every engine process tree through the external supervisor.
6. Verify that only the intended worker processes hold accelerator memory.
7. Launch every engine from the same immutable image and launch contract.
8. Start a fresh attestation sidecar for each engine.
9. While the hold is in effect, [activate one replacement profile store](../operate/03-Restart-Engines.md#activating-replacement-profiles) covering every engine whose process generation changed.
10. Request whole-wave readmission.
11. Wait for fabric validation to pass.
12. Confirm `/ready` returns HTTP 200.
13. Restore ingress.
14. Run the drills in [Validating every release](../operate/05-Release-Drills.md#validating-every-release).
