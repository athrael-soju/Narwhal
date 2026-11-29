---
description: Recovery procedures and reference GPU qualification checks for Narwhal development fleets.
---

# Narwhal dev recovery and qualification

Recover a development fleet after a failed stage by following [Stage deadlines and recovery](../Dev-Runtime.md#stage-deadlines-and-recovery). After an interrupted Docker command, follow [Docker command reconciliation](#docker-command-reconciliation). After an interrupted `narwhal deploy run --target local` process, follow [Interrupted `run` process](#interrupted-run-process).

Two optional checks qualify recovery on the reference GPU. The [timeout check](#reference-gpu-timeout-check) covers a startup budget that expires, and the [interruption check](#reference-gpu-interruption-check) covers SIGINT and SIGKILL.

## Docker command reconciliation

Each Docker create or run carries two labels. `io.narwhal.launch` holds the launch token from `docker-owner.json`, and `io.narwhal.operation` holds a unique operation token.

A Docker client timeout or cancellation starts a reconciliation with the daemon. `NARWHAL_DOCKER_RECONCILE_SECONDS` sets the reconciliation budget, 30 seconds by default, and final cleanup takes up to 15 seconds at default settings.

Reconciliation removes the containers the interrupted operation created and the explicit target of an interrupted start. It keeps the other containers in the launch directory and records their IDs as preserved resources.

Each reconciliation writes a `docker-reconcile-*.json` report with:

- the operation token
- the targeted, removed, preserved, and surviving IDs
- refusal decisions
- inspection errors
- the observation time

For an `inspection_required` report result from a stalled daemon:

1. Inspect the persisted launch-token label and the recorded IDs before a retry.
2. On the recovered daemon, list the containers that carry the report's operation token:

    ```bash
    docker ps -a --filter "label=io.narwhal.operation=OPERATION_TOKEN"
    ```

3. Keep the original launch directory until step 2 completes.

## Interrupted `run` process

After an interruption, run `narwhal deploy run --target local` from a fresh shell to [resume](../cli/Dev.md#resuming-an-interrupted-run), or `narwhal deploy down --target local` to stop the run. What `down` does depends on where the interruption landed:

| Interruption point | Signal | Result |
| --- | --- | --- |
| Child created, before identity capture | SIGINT | `down` reports `stopped` |
| Child created, before identity capture | SIGKILL | Recovery uses the last committed process set |
| Process record awaiting atomic replacement | SIGKILL | The previous complete document stays current |
| Process record committed | SIGINT or SIGTERM | The interrupted stage stops the process, and `down` reports `stopped` |
| Service readiness wait | SIGKILL | `down` terminates the recorded group |
| Profiling helper active | SIGINT or SIGTERM | The helper stops, and `down` stops the processes of the stages that passed |
| Profiling helper active | SIGKILL | `down` recovers the helper and service records |
| Verification helper active | SIGTERM | `down` terminates the retained services |
| Verification helper active | SIGKILL | `down` terminates the helpers and services |
| Recorded service leader exited, delayed worker surviving | SIGKILL | Teardown requests operator inspection |

A few cases need more from you:

- Child created before identity capture, SIGKILL: identify the newly created service from its command and log.
- Process record awaiting replacement, SIGKILL: inspect the service that the pending write describes.
- Service leader exited with a worker surviving: `status` lists the surviving group. Inspect the worker's identity.

`status` reports `degraded` after a SIGKILL during the service readiness wait, and reports `degraded` with the failed `verify` stage after a SIGTERM during the verification helper.

Stage documents record each observed descendant's boot ID and process start ticks.

When the `run` process dies abruptly, `status` lists matching interrupted helpers in `stage_processes`, and `down` terminates the helper supervisor process tree. Both commands retain stdout, stderr, and command evidence. A helper that exits before `down` runs takes its supervisor with it, and the supervisor stops whatever the helper left running. On SIGTERM, or when the stage's directory is deleted, the supervisor stops the helper's processes in the [two cleanup steps](../Dev-Runtime.md#stage-deadlines-and-recovery) and exits.

The stage record reads `recovered` when the processes stop, and `recovery_required` with the surviving PIDs when processes survive.

Recover a service left by a SIGKILL before its process or stage record commits:

1. Inspect the log, kernel start ticks, and listening ports.
2. Stop the confirmed process tree.
3. Repeat `down`.

If the service leader exited before teardown recorded its workers:

1. Wait for `down` to report `stopped`.
2. Check the status and teardown documents for a surviving worker group.

## Reference GPU timeout check

Prerequisites:

- an Ubuntu shell on the reference GPU host
- the pinned template
- a run directory you choose
- a separately identified process that stays alive during the check

1. From a successful process generation, retain the startup logs and
   `native-start-shared.log.*.stage.json`.
2. Run `narwhal deploy down --target local`.
3. Record idle device memory, process IDs, and engine, attestation, and NIXL ports.
4. Find the first CUDA allocation time and the startup completion time in the
   retained logs.
5. Set `STARTUP_BUDGET_SECONDS` to a budget that expires between the first CUDA
   allocation and startup completion.
6. Run:

    ```bash
    NARWHAL_STAGE_NATIVE_START_SHARED_TIMEOUT_SECONDS="$STARTUP_BUDGET_SECONDS" \
      narwhal deploy run --target local --run runs/dev-timeout
    narwhal deploy status --target local --run runs/dev-timeout
    narwhal deploy down --target local --run runs/dev-timeout
    nvidia-smi --query-compute-apps=pid,used_memory --format=csv
    ```

7. Record the pre-expiry allocation, command duration, and worker exit.
8. Compare the duration with the budget plus termination grace.
9. Record post-cleanup device memory and port release.
10. Compare the device memory with the idle baseline.
11. Retain `lifecycle.json` and the teardown, startup, memory, and stage
    artifacts.
12. Confirm the separately identified process survives.
13. Start a fresh process generation with the normal budget, and check that `run` reports `ready`.

## Reference GPU interruption check

Prerequisites:

- a run directory you choose on the reference GPU host, with the pinned runtime
- a completed normal `run` that reported `ready`
- its retained process generation, device-memory baseline, process tree, and
  engine, attestation, and NIXL port assignments
- a separately identified process that stays alive during both checks

### Interrupting startup with SIGINT

1. Start a fresh process generation with `narwhal deploy run --target local`.
2. Wait for a committed engine identity and an observed CUDA allocation.
3. Send SIGINT to the `run` process.
4. Record the process exit, retained startup failure, and worker exits.
5. Record device memory and port state.
6. From a fresh shell, run `narwhal deploy status --target local`.
7. From the same shell, run `narwhal deploy down --target local`.

### Interrupting verification with SIGKILL

1. Start a fresh process generation with `narwhal deploy run --target local`.
2. Wait for the process record of the preflight helper in its `verify` stage.
3. Send SIGKILL to that `run` process.
4. Record the output of `narwhal deploy status --target local`.
5. Run `narwhal deploy down --target local` twice.
6. Compare surviving process identities, device memory, and bound ports against the baseline.

### Retaining the evidence

1. Confirm the separately identified process's identity after teardown.
2. Record vLLM, driver, CUDA, and GPU versions with the signal and barrier.
3. Retain:
    - the `narwhal deploy` output and `lifecycle.json`
    - the stage and teardown documents
    - vLLM logs and GPU process listings
    - timestamped memory and port observations
4. Investigate the PID of each surviving CUDA allocation or engine port before
   you start another process generation.
