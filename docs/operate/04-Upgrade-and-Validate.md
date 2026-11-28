---
description: Upgrade from 0.13.0, roll Narwhal upgrades out across state handoff versions, and roll back.
---

# Upgrade and rollback

On a fleet that `narwhal deploy` runs, a new release redeploys from `package` onward: set `NARWHAL_WHEEL`, `NARWHAL_WHEEL_SHA256` and the lock's inputs to the new release and run `narwhal deploy run` again, as [Deploying a new release](../Deploy.md#deploying-a-new-release) describes. That run stops the engines before it starts them again, so the fleet serves nothing until `router-start` passes. To roll back, run it again with the previous release's inputs.

The procedures below upgrade a router pair that you start and supervise yourself, as [Starting a router pair](01-Start-Routers.md#starting-a-router-pair) describes. Upgrade the standby, hand traffic to it, then upgrade the former active router, so one router admits traffic throughout. This needs both releases to write the same [handoff version](01-Start-Routers.md#keeping-one-deployment-set), because a router reads a handoff only when its `schema_version` equals the version its own build writes. When the versions differ, use the maintenance window below. 0.13.0 writes handoff version `1` and this release version `2`, so a pair cannot roll from 0.13.0: follow [Upgrading from 0.13.0](#upgrading-from-0130). Do not [join or remove engines](08-Joining-and-Removing-Engines.md) while the two routers run different releases.

## Upgrading from 0.13.0

A 0.13.0 fleet cannot be upgraded in place. This release removes `tools/deployment/`, the inline gate scripts and the router host's tools checkout, refuses the launch directories 0.13.0 prepared, and its routers refuse to start without a control token. Redeploy the fleet with `narwhal deploy` in one maintenance window:

1. Stop ingress. Keep the 0.13.0 checkout, `.env`, `config/`, `runs/` and fleet file together as the rollback set.
2. Stop both routers, the fleet control service, every attestation sidecar and every engine with the supervisor that started them. `narwhal deploy` adopts none of them, and `engine-inspect` fails on an engine port that is still in use.
3. Write a new `.env` from [Writing the inputs file](../deploy/Getting-Started.md#writing-the-inputs-file). Keep the 0.13.0 values of `NARWHAL_NODE_<n>_SSH`, the engine, attestation and side-channel ports, `NARWHAL_UCX_TCP_PORT_RANGE`, `NARWHAL_ENGINE_IMAGE`, `NARWHAL_ENGINE_MODEL_NAME`, `NARWHAL_MODEL_DIR`, `NARWHAL_RUN_DIR` and `NARWHAL_FABRIC_INTERFACE`. Delete `NARWHAL_DEPLOYMENT_REVISION` and every `NARWHAL_NODE_<n>_MODEL_TREE_SHA256`, and set `NARWHAL_MODEL_TREE_SHA256` once. Add `NARWHAL_WHEEL`, `NARWHAL_WHEEL_SHA256`, `NARWHAL_REQUIREMENTS`, `NARWHAL_REQUIREMENTS_SHA256`, `NARWHAL_SSH_KNOWN_HOSTS` (the 0.13.0 `config/ssh.known_hosts` works; a host missing from it is refused), the SLO, profiling and calibration inputs, `NARWHAL_ROUTER_URL`, `NARWHAL_FLEET_NAME` and a new `NARWHAL_ROUTER_TOKEN`. For a router pair, add `NARWHAL_STANDBY_ROUTER_SSH` and the other [pair inputs](../configuration/04-Deployment-Inputs.md#router-pair), and mount the lease directory as [Mount options for the lease](../deploy/07-Serve-and-Measure.md#mount-options-for-the-lease) shows. An unset `NARWHAL_TRANSFER_TRANSPORT` now means `ucx_tcp` on one host and `ucx_rdma` across hosts. `plan` names the missing inputs and refuses `NARWHAL_DEPLOYMENT_REVISION` by name, but it ignores the other retired ones without a word, so delete those yourself.
4. Run `narwhal deploy plan` and `narwhal deploy run` with a new run directory. The run prepares every engine from a fresh launch directory and measures the fabric, profiles and calibrates again: 0.13.0 fabric edge evidence is not reused.
5. Send clients to `NARWHAL_LOAD_BALANCER_URL`, or to `NARWHAL_ROUTER_URL` with one router, and restore ingress. The HAProxy that `narwhal deploy` runs forwards only the completion, model, health, readiness and targets routes.
6. Send `Authorization: Bearer $NARWHAL_ROUTER_TOKEN` from every script that calls `POST /narwhal/engines`, `DELETE /narwhal/engines/{iid}`, `POST /narwhal/lifecycle/drain` or `POST /narwhal/lifecycle/readmit`, including copies of the 0.13.0 drain and readmission commands. Without it the router answers HTTP 401 with an [error body](../HTTP-API.md#control-token) that names `NARWHAL_ROUTER_TOKEN`. A control body over 64 KiB gets HTTP 413.
7. Start fleet control with `python -m narwhal.fleet_control.cli` and `NARWHAL_ROUTER_TOKEN` exported, after you move its engine hooks to the wheel's module and make its `fleet` path absolute, as [Upgrading from 0.13](fleet-control/01-Set-Up-the-Service.md#upgrading-from-013) describes. The service refuses a relative `fleet` path, which 0.13.0 resolved against its working directory.

These changes also affect scripts written against 0.13.0:

- The `tunnel` stage is now the `trial` stage, and the capacity trial reads a `narwhal.capacity-trial` file. `make observe` runs the monitoring stack from the wheel.
- The gate commands of 0.13.0 are gone: `narwhal deploy fabric` takes `--groups`, `narwhal deploy cache-groups` takes `--run`, attestation capture is `python -m narwhal.deployment.attestation_contract.cli capture --run <ENGINE_RUN>`, and `narwhal-engine probe` reads the served model name from the plan. Engine hosts no longer receive `fabric_budget.py`, so their role environments carry no `NARWHAL_FABRIC_BUDGET_TOOL` or `NARWHAL_FABRIC_BUDGET_SHA256`.
- A `narwhal deploy` stage's host script exits 4 when a host precondition fails. `narwhal-engine` keeps its 0.13.0 exit statuses.
- A `ucx_rdma` launch record refuses `transfer.gpu_tls: cuda` and sets `UCX_SHM_DEVICES` itself, so `runtime.environment` cannot set it. A `ucx_rdma` record that leaves `transfer.gpu_tls` unset now takes `cuda_copy`, or `rocm_copy` on ROCm, where 0.13.0 took `cuda` or `rocm`.
- A router pair cannot roll from 0.13.0, as [Upgrading across a handoff-version change](#upgrading-across-a-handoff-version-change) explains.

To roll back, run `narwhal deploy down` and start the fleet from the rollback set with the 0.13.0 procedure. A 0.13.0 router refuses the new fleet file with `unknown slo key 'router_overhead_s'`, so use the 0.13.0 fleet file.

On Kubernetes, the 0.13.0 chart's Helm-driven path and shared-volume lease are replaced by the [NarwhalFleet](../deploy/Kubernetes.md) controller and a Lease. The chart refuses the old values by name. Delete router volumes an older image wrote, so the pair starts cold.

For `narwhal dev`, install the new release in the environment that ran `setup`, run `narwhal dev down`, then `narwhal dev up`. `down` also stops the engines of a fleet that 0.13.0 started, which 0.13.0 recorded only in `run/engine-*/native-process.json`. The instance and its downloads carry over. `up` writes `router-token` once, and keeps stage logs, launch directories, profiles and slot files under `launch/stages/` in the run directory. A failed `up` now leaves the processes of the stages that passed running and reports `failed`; run `down` before `setup` or an `up` that changes the instance.

A wheel built from a source checkout before its release carries the version of the last release, so `pip install --upgrade` over that release keeps the old code. Test such a wheel with `pip install --force-reinstall --no-deps <wheel>`.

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

A router rejects a handoff whose `schema_version` differs from its own, whether older or newer. A standby that polls such a handoff from the primary logs `refused the primary's handoff: incompatible handoff version: ...` once, reports `no fresh handoff: incompatible handoff version: ...` from `/ready` and `/narwhal/state`, and cannot take over. On a lease file it does not serve even after the primary stops and frees the lease, because a standby there never [starts the pair cold](../cli/Serve.md#standby-takeover-and-lease-fencing): over NFS, two routers can both miss the other's claim. A router started with `--resume` fails at startup on a saved handoff of another version. The upgrade therefore needs a maintenance window, and no router serves from step 1 until the first router is ready in step 3.

1. Stop ingress, then stop both routers gracefully, so the primary releases the lease. After a `SIGKILL`, wait `--lease-ttl` seconds for the lease to expire.
2. Install the same deployment set on both hosts. Set `recovery.resume: false` and drop `--resume`, since neither router can resume from the other release's handoff. A standby ignores an old handoff at its state path and logs `ignoring the saved handoff`.
3. Start the first router as [Starting a router pair](01-Start-Routers.md#starting-a-router-pair) shows, without `--standby-of`, and wait for its `/ready` to return HTTP 200. It claims the free lease and serves its configured engine set. With `--first-start-primary` instead, it starts as the primary only once the lease has been expired for longer than `--standby-max-handoff-age`, 30 seconds by default, and as a standby before then.
4. Start the second router with `--standby-of` set to the first, and wait for its `/ready` to return HTTP 503 with reason `shadowing`.
5. Confirm that the first router holds the lease and is the only backend returning HTTP 200 from `/ready`, then restore ingress.

## Upgrading to model file digests

These steps upgrade a fleet deployed by hand. On a fleet that `narwhal deploy` runs, the run with the new release prepares, attests and profiles every engine again and restarts both routers. Each engine's attested `launch` evidence carries `model_tree_sha256`, the digest of every model file it reads. An engine prepared by an earlier release attests none. The router refuses a joining or readmitted engine whose model files differ from those of the members, and it counts a member that attests no `model_tree_sha256` as different, so a re-prepared engine cannot rejoin a fleet whose other members run the earlier release. Upgrade the router hosts and every engine in one maintenance window:

1. Stop ingress.
2. Archive the generated `config/` files and [run discovery](../deploy/01-Discover.md#running-discovery-and-access-checks) into a new output directory with the new release. Engine export requires `NARWHAL_MODEL_TREE_SHA256`, which discovery checks against every engine's checkpoint.
3. Stop every engine and its attestation sidecar, and [package and install the release's wheel](../deploy/02-Install.md#building-the-deployment-package) on every host. The new release refuses a launch directory prepared by the earlier release.
4. [Prepare, check and start](../deploy/03-Validate-Engines.md#preparing-checking-and-starting-each-engine) every engine from a fresh launch directory, then [attest it](../deploy/05-Attest.md) and run `finalize-fleet`.
5. [Profile every engine](../deploy/06-Profile-and-Preflight.md#profiling-idle-engines) and [calibrate the first-token deadline](../deploy/06-Profile-and-Preflight.md#calibrating-the-first-token-deadline) again, because each engine has a new `launch_digest`.
6. Stop both routers and install the new deployment set on both router hosts. Set `recovery.resume: false`, start the intended primary without `--resume` and then its standby, and run preflight.
7. Restore ingress.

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
