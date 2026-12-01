---
description: Validate every Narwhal release with drills on an idle fleet.
---

# Release drills

The drills use engines and routers that your own supervisor starts. On a fleet that `narwhal deploy` runs, replace each supervisor step with `narwhal deploy run --run <run>`, as [Engine restart and process replacement](03-Restart-Engines.md#on-a-fleet-that-narwhal-deploy-runs) describes. Drain and readmit with [`narwhal fleet`](../cli/Fleet.md).

## Validating every release

Run the release drills on an idle fleet with external admission closed:

1. Run the restart drill for your `recovery.engine_restart_policy`.
2. Run the [router failover drill](#router-failover-drill) through the production supervisor and load balancer.
3. [Restore service](#restoring-service-after-the-drill).

Keep the release, fleet configuration, profiles, engine build, supervisor commands, and drill results in the private deployment directory.

An earlier drill run that meets the pass conditions counts for this release. If an earlier drill used a launcher other than the production supervisor, repeat it with the production supervisor.

### Release drill pass conditions

The individual engine restart drill passes when:

- The drain completes.
- Stale profiles block readmission.
- Fresh profiles load with the hold preserved.
- A routed request reaches the returned engine.

The whole-wave restart drill passes when:

- The router withdraws readiness before the first stop.
- One failed member holds the whole wave.
- Every member returns together after validation.

The unplanned whole-wave hold drill passes when:

- The drain records current identities for the whole excluded wave before member replacement and readmission.

The router failover drill passes when:

- The load balancer selects one lease holder.
- The standby admits traffic while the stopped primary drains.
- The open stream completes.
- Roles survive takeover, and the new primary's `/narwhal/state` counters match the handoff.
- The previous primary stays fenced.

### Individual restart drill

Use `recovery.engine_restart_policy = individual` and the prerequisites in [Restarting one engine](03-Restart-Engines.md#restart-one-engine).

1. Drain the engine.
2. Replace it through the production supervisor. Use a launch that changes its attested [`launch_digest`](../configuration/01-Fleet-Schema.md#attestation). When its sidecar reports an attestation digest only, any relaunch works.
3. Save the pre-stop drain observation, both process identities, and the supervisor output.
4. Request readmission with the previous profile loaded, through `curl` with `--fail` removed.
5. Keep the rejection: HTTP 409, the profile generation error, and `accepts_new = false`.
6. [Activate the fresh profiles](03-Restart-Engines.md#activating-replacement-profiles).
7. Request explicit readmission.
8. Save the successful response.
9. Confirm it shows `state = active`, `accepts_new = true`, a newer process start, and every [readmission check](03-Restart-Engines.md#request-readmission) passing.
10. Send concurrent routed requests, at least twice as many as the live engines in the returned engine's role.
11. Confirm that at least one placement includes the returned engine.
12. Match each client response and request ID to the [journal's terminal event](../telemetry/01-Journal.md#diagnosing-a-request-from-the-journal) and the router's cumulative counters.
13. Keep state snapshots from before and after the routed requests.

### Whole-wave drill

Use `recovery.engine_restart_policy = whole_wave` and the setup in [Engine restart and process replacement](03-Restart-Engines.md), including `ROUTER_URL` and `RUN_DIR`.

#### Draining and restarting

1. [Drain the wave](03-Restart-Engines.md#drain-the-wave).
2. Save the HTTP 503 readiness reading.
3. Save the drain identities.
4. Confirm zero resident work and `wave.ready_to_stop = true`.
5. Restart every engine from the recorded build through its supervisor.
6. Restart every attestation sidecar from the recorded build through its supervisor.
7. While the wave remains held, [activate replacement profiles](03-Restart-Engines.md#activating-replacement-profiles) for each member whose [process generation](../Core-Concepts.md#terms) changed.
8. If step 7 activated profiles, verify that resume preserves every drain identity and the whole-wave hold.

#### Failing one member

1. Stop one member's attestation sidecar with the recorded supervisor command.
2. Confirm its engine stays healthy.
3. Confirm the other sidecars keep running.
4. Request readmission, saving the failure response:

    ```bash
    curl -sS -o "$RUN_DIR/wave-failed.json" -w '%{http_code}\n' \
      -X POST "$ROUTER_URL/narwhal/lifecycle/readmit" \
      -H "Authorization: Bearer $NARWHAL_ROUTER_TOKEN" \
      -H 'content-type: application/json' -d '{"wave":true}' \
      > "$RUN_DIR/wave-failed-status.txt"
    curl -sS -o /dev/null -w '%{http_code}\n' "$ROUTER_URL/ready" \
      > "$RUN_DIR/wave-failed-ready-status.txt"
    python3 - "$RUN_DIR/wave-failed.json" \
      "$RUN_DIR/wave-failed-status.txt" "$RUN_DIR/wave-failed-ready-status.txt" <<'PY'
    import json
    import sys

    state = json.load(open(sys.argv[1]))
    assert open(sys.argv[2]).read().strip() == "409"
    assert open(sys.argv[3]).read().strip() == "503"
    assert state["wave"]["active"] and not state["router"]["ready"], state
    for iid, engine in state["engines"].items():
        assert engine["state"] == "blocked" and not engine["accepts_new"], (iid, engine)
        print(iid, engine["error"], engine["checks"])
    PY
    ```

5. Confirm the stopped sidecar's member reports `attestation unreadable` on vLLM, or `process identity unreadable` on SGLang and TensorRT-LLM, where the router reads the engine's process start from the sidecar.
6. Confirm every other member reports `another engine in the wave failed validation`.

#### Sampling the hold

1. In a second terminal, set the same `ROUTER_URL` and `RUN_DIR` values.
2. Start this sampler while the whole-wave hold is active:

    ```bash
    python3 - "$ROUTER_URL" "$RUN_DIR/wave-samples.jsonl" <<'PY'
    import json
    import sys
    import time
    import urllib.request

    url = sys.argv[1].rstrip("/") + "/narwhal/lifecycle"
    with open(sys.argv[2], "x") as output:
        while True:
            with urllib.request.urlopen(url, timeout=10) as response:
                state = json.load(response)
            output.write(json.dumps({"at": time.time(), "lifecycle": state}) + "\n")
            output.flush()
            engines = state["engines"]
            accepting = {iid for iid, engine in engines.items() if engine["accepts_new"]}
            assert not accepting or accepting == set(engines), state
            if not state["wave"]["active"]:
                assert accepting == set(engines) and state["router"]["ready"], state
                assert all(engine["state"] == "active" for engine in engines.values()), state
                print("complete wave readmitted")
                break
            assert not accepting and not state["router"]["ready"], state
            time.sleep(0.25)
    PY
    ```

    After a complete readmission, the sampler prints `complete wave readmitted` and exits. A partial readmission fails its assertion, and Ctrl+C stops the sampler early.

#### Recovering and verifying

1. Restart the failed member's sidecar with the attestation inputs from profiling.
2. Leave the replacement engine running.
3. Check that its attestation endpoint returns the digest from its loaded profile.
4. Check that the whole-wave hold remains active.
5. [Request and verify whole-wave readmission](03-Restart-Engines.md#restart-the-fleet).
6. Verify that every member passed every [readmission check](03-Restart-Engines.md#request-readmission).
7. Find the journal's `engine_lifecycle` event with `action = wave_readmitted`.
8. Send a routed request.
9. Match its client result to the journal and the router's cumulative counters.
10. Save the samples, readmission response, and lifecycle events.

### Unplanned whole-wave hold drill

`whole_wave` requires a [liveness sweep](03-Restart-Engines.md#detect-process-replacement): `recovery.liveness_every` above `0`, default `10`.

1. Set `recovery.engine_restart_policy = whole_wave`.
2. Wait until the router admits every engine and every engine is idle.
3. Stop one attestation sidecar through the production supervisor.
4. Wait for the router to withdraw readiness.
5. Wait for the router to exclude every member.
6. Save the `process_excluded` and `restart_required` lifecycle events.
7. [Recover the unplanned whole-wave hold](03-Restart-Engines.md#recover-an-unplanned-whole-wave-hold).
8. Check that the drain recorded identities before member replacement.
9. Verify full readmission and a routed request.

Already-stopped-engine case:

1. Stop an engine before requesting the drain.
2. Keep the drain response and the process start time from identity collection.
3. Replace that process after the drain.
4. Record the trigger and the branch tested.

If the router ejected the stopped engine before the drain request, the drain succeeds with the last process identity the router verified. If the stopped engine is in placement at the drain request, the drain fails and names the missing identity. Retry the drain after the router ejects the engine.

### Router failover drill

Run the routers as in [Starting a router pair](01-Start-Routers.md#starting-a-router-pair), with the same standby options on both. The standby then takes over after the `SIGTERM`. A restarted router that reaches its failed-poll count first claims the lease instead, as [Lease behavior](01-Start-Routers.md#lease-behavior) describes.

1. Through the load balancer, start a streaming completion. It must run for at least 10 seconds and end within the router's [`serving.graceful_timeout_s`](../configuration/03-Recovery-and-Validation.md), 30 seconds by default. The stopped router ends a stream that is still open at that limit, without its last frames.
2. After its first chunk, save the active router's `/narwhal/state`, then stop that router with `SIGTERM` through the supervisor.
3. Confirm that the stopped router's log reports `released the lease at epoch <n> for shutdown`. Confirm that its port refuses a new connection, with `curl` exiting with code 7, while the stream from step 1 continues.
4. Confirm that the stream completes with its final usage frame.
5. While the stopped router drains, confirm that the standby's `/ready` returns HTTP 200 with a higher `epoch` and that the load balancer marks it up.
6. Confirm that the new primary is the only backend returning HTTP 200 from `/ready`.
7. Compare `/narwhal/state` on the new primary with the state saved in step 2. The roles match, and the new primary counts the open stream as offered but not served.
8. After the supervisor restarts the stopped router with `--standby-of`, confirm that its `/ready` and its `/narwhal/engines` return HTTP 503 with reason `shadowing`. On a `narwhal deploy` fleet, Docker does not restart a router that `docker stop` or `docker kill` stopped. Run `narwhal deploy run --run <run>` to start it again. Docker does restart a router that crashed, such as one whose process received SIGKILL on its host.
9. At the new primary's own address, confirm that `/narwhal/engines` returns HTTP 200 with the new primary's `generation`. Through the load balancer, confirm that `/narwhal/targets` returns HTTP 200. The load balancer of a `narwhal deploy` pair answers `/narwhal/engines` with HTTP 404.

### Frozen engine drill

`docker pause` freezes an engine's container without ending its process. The engine stops answering, and its process identity does not change. Use this drill to check that the router takes an engine that stops answering out of placement. The router must return the engine when it answers again, with no restart and no new profiles. Run the drill on an idle fleet, with the dashboard open:

1. Run `narwhal fleet status --fleet <fleet file> --run <run>` and save the result. It exits `0`.
2. On the engine's host, in the deployment directory, freeze the container, whose ID is in `container.id` in the engine's newest launch directory:

    ```bash
    docker pause "$(cat runs/deploy/<run-id>/stages/engine-prepare/engine-<n>/attempt-<k>/launch/container.id)"
    ```

3. Wait until `narwhal fleet status` reports the engine `ejected` and exits `3`. It also exits `3` while the router quarantines the engine first.
4. Unfreeze it with `docker unpause` and the same container ID, at once. Keep the whole freeze under about 15 seconds: see below.
5. Wait until `narwhal fleet status` exits `0` again. The router readmits the engine itself, and the **Engine readmissions** annotation marks it.
6. Send a routed request and confirm it completes.

The drill passes when the router ejects the frozen engine, keeps serving from the others, and readmits it after `docker unpause` without a restart.

The freeze has a bound. On a vLLM fleet whose engines transfer KV over UCX on RDMA, freezes of up to 41 seconds recovered. A 45-second freeze did not. When the frozen engine resumed, NIXL logged `remote agent '...' was invalidated` and `NIXL_ERR_REMOTE_DISCONNECT`. Every fabric check of the readmission then failed, although the engine answered the health, attestation and generation checks.

These engines use the UCX `rc` transport, which `UCX_UD_TIMEOUT` does not govern. The bound is about two periods of `UCX_KEEPALIVE_INTERVAL`, 20 seconds by default. [Needs verification: whether two missed keepalives set the bound. The fleet file sets no `UCX_` variable, so the drill could not change the interval.]

Past the bound, the router holds the engine `blocked`, and `narwhal fleet status` reports that it needs a relaunch. Stop its container and run `narwhal deploy run --run <run>`. That command starts a new engine process and readmits it, as [On a fleet that `narwhal deploy` runs](03-Restart-Engines.md#on-a-fleet-that-narwhal-deploy-runs) describes.

Kubernetes cannot freeze a container, and the admission policy refuses a privileged pod that could. Run this drill on SSH hosts.

### Restoring service after the drill

1. Confirm the final profile store covers the serving fleet's current process generations.
2. Keep the measurements activated for readmission.
3. Keep the evidence for unchanged engines.
4. If the drill used an isolated subset:
    1. Complete the subset's held readmission.
    2. Assemble the complete serving fleet's profile store.
    3. Run [preflight](../deploy/06-Profile-and-Preflight.md#running-preflight) with the original fleet configuration and that profile store.
    4. Stop the temporary routers before starting the serving router.
5. Confirm the intended router controls the complete fleet.
6. Confirm `/ready` returns HTTP 200.
7. Send a routed request.
8. Match its result to the journal and the router's counters.
9. Restore external admission.

A process replacement that changes an engine's process generation needs fresh measurements and another activation.

If a hold is outstanding on the same fleet when you replace a router, follow [profile activation with resume](03-Restart-Engines.md#activating-replacement-profiles). Keep both journals and the state snapshots.
