---
description: Deploy vLLM, SGLang or TensorRT-LLM engines on SSH hosts with narwhal deploy, from host discovery to a serving router or router pair.
---

# Deploying a fleet

`narwhal deploy run` takes engine hosts that hold a staged checkpoint and engine image to a serving fleet. It checks, starts and attests the engines. It qualifies the fabric, profiles and calibrates the engines, and passes preflight. It ends with one router, or a router pair behind HAProxy, and the monitoring stack running. It runs from a management workstation, needs no shell on a host and asks no questions. [Getting started](deploy/Getting-Started.md) takes a first fleet through it on one host or several.

From the directory that holds `narwhal-fleet.yaml`, which [`narwhal deploy init`](deploy/getting-started/SSH.md#writing-the-fleet-with-init) writes:

```bash
narwhal deploy plan
narwhal deploy run
narwhal deploy status
narwhal deploy down
```

`plan` checks every input before it touches a host. Then it logs in to each host and checks these points:

- The SSH user reaches a rootful Docker daemon.
- Each port the fleet listens on is free.
- The host holds each address that a router, the load balancer, Prometheus or Grafana binds.
- The host has the checkpoint directory and the engine image that no stage brings.

On an engine host that holds the release's host image, `plan` also inspects the GPUs from that image, as `discover` will. It prints each stage with whether `run` would run it and why.

`run` runs every stage of the [stage table](#rerunning-after-a-change) in order and records each attempt in the run directory. It stops at the first stage that fails and prints the cause, the recovery section and the evidence directory. Fix the cause and run `run` again. It resumes at that stage and skips every stage whose inputs, outputs and live processes still verify. `status` reports each stage and checks every process the run started. `down` stops only those processes. Each keeps the run in `.narwhal/runs/<fleet name>`. `--fleet` and `--run` name another fleet file or run directory. [`narwhal deploy`](cli/Deploy.md) lists every option and exit code.

With `--trial`, `run` continues past the monitoring stack with the [capacity trial](deploy/07-Serve-and-Measure.md#running-the-initial-capacity-trial) of the workload and thresholds in the trial file:

```bash
narwhal deploy run --trial config/capacity-trial.json
```

On Kubernetes, a `NarwhalFleet` resource holds the inputs and a fleet controller in the cluster runs the stages, as [Deploying on Kubernetes](deploy/Kubernetes.md) describes. `narwhal deploy --target kubernetes` does three things from the workstation. It applies that resource server-side, unless another field manager owns its spec. It follows the resource's status. It copies the evidence back through export Jobs that the controller makes on the workstation's request.

## Requirements

Deploy one model per fleet. Its engines need a compatible KV layout, KV transfer between every eligible producer and consumer, and one active role controller. vLLM transfers KV through NIXL `kv_both`. SGLang transfers KV through the `mooncake` connector. TensorRT-LLM transfers KV through its C++ cache transceiver, over UCX or NIXL. `narwhal deploy` runs container engines.

| Host | What `narwhal deploy` runs there | What the host needs |
| --- | --- | --- |
| Management workstation | `narwhal deploy` itself, the run directory, and the capacity trial's load client | Python 3.11 or later with Narwhal installed and OpenSSH 8.5 or later. The fleet file, its secrets file and the known-hosts file |
| Router host | The router as a supervised container of the `narwhal-host` image. On the primary router's host, Prometheus and Grafana, and HAProxy unless the load balancer has a host of its own | coreutils, and rootful Docker Engine whose socket the SSH user can reach. For a router pair, Docker on the load balancer's host and the lease directory mounted on both router hosts |
| Engine host | The engine containers, and their attestation sidecars as supervised containers of the `narwhal-host` image | coreutils, rootful Docker Engine whose socket the SSH user can reach, the accelerator driver and container runtime, `ip`, `rocminfo` or `nvidia-smi`, and the transfer devices. The pinned engine image and the staged checkpoint |

One host can hold every role. Preparing a host needs root, which `narwhal deploy` never uses. [Preparing SSH hosts](deploy/Getting-Started.md#preparing-ssh-hosts) lists what to prepare.

### Deployment record

The run directory is the deployment record. `run.json` records each stage instance's latest attempt. It holds the inputs as digests, the SHA-256 of every file the attempt wrote and the identity of every process it started. Earlier attempts' directories stay under `stages/`. Each attempt's directory holds its evidence and the log of every command it ran on a host. Archive the run directory with the fleet file, its secrets file and the known-hosts file. Replace private addresses, paths, and credentials with stable aliases before exporting evidence.

## Deployment sequence

The stages fall into seven gates. Each gate page lists its stages with what they run, their inputs, their evidence and their recovery, and the command that runs each stage alone.

<div class="grid cards" markdown>

-   [Discover the deployment](deploy/01-Discover.md)

    ---

    `access` and `discover`: log in to every host and inspect the engine hosts.

-   [Pull the release images](deploy/02-Install.md)

    ---

    `images`: pull and check the release's images on every host and copy its role files.

-   [Validate and start engines](deploy/03-Validate-Engines.md)

    ---

    Inspect each engine host, then prepare, check, start and probe each engine.

-   [Qualify the transfer fabric](deploy/04-Qualify-Fabric.md)

    ---

    Measure every directed edge between engine hosts against its KV budget.

-   [Attest live engines](deploy/05-Attest.md)

    ---

    Capture, serve and verify each engine's attestation, and finalize the fleet contract.

-   [Profile engines and run preflight](deploy/06-Profile-and-Preflight.md)

    ---

    Profile, calibrate the first-token deadline, set the SLOs and run preflight.

-   [Serve and measure](deploy/07-Serve-and-Measure.md)

    ---

    Start the routers, HAProxy and monitoring, and run the capacity trial.

</div>

After the capacity trial passes, run [advisory mode](configuration/02-Serving-and-Role-Control.md#advisory-rollout) on representative traffic before you allow production role movement.

Turn it on with `spec.controller.advisory: true` in the fleet file and run `narwhal deploy run`, which reruns `fleet-limits`, `preflight`, `router-start` and `trial`. Set it back to `false` the same way to let the controller move roles.

### Running one stage alone

`run --until <stage>` stops after that stage. `run` skips stages whose result holds. On a run that passed up to there, it runs only the stages that changed. Each gate page also gives the command that a stage runs. You can run it alone, usually in the [role shell](deploy/02-Install.md#opening-a-role-shell) of the stage's host. A command that you run alone writes where you point it and changes nothing in the run record.

### Rerunning after a change

Each stage in the first table runs one section of a gate page. The stage runner writes a [run record](telemetry/06-Deployment-Runs.md) of every stage. The record holds the stage's input digests and the SHA-256 of each file it wrote. On the next run it skips a stage whose last attempt passed, whose digests match and whose files did not change. Before that, it checks engine, sidecar and router processes and fabric routes live. A stage whose process is gone runs again.

A change reruns the stages its row lists and no others. A change that touches several rows reruns all of them. For example, an engine restart that changes the engine's attested binding digest reruns the engine process row and the binding digest row. A changed output file reruns its stage and every stage after it.

When an engine's container stops or restarts, its launch directory is also spent. A launch directory starts one recorded engine. `engine-prepare` writes a fresh directory. Then `engine-check` and `engine-start` run from it, and the engine process row follows.

An interrupted `engine-start` records no engine. The next run resumes at `engine-start` from the same directory, as [Preparing, checking, and starting each engine](deploy/03-Validate-Engines.md#preparing-checking-and-starting-each-engine) describes.

A fresh directory of an unchanged launch record attests the same planned launch. The binding digest row adds its stages only when the live captures differ.

A stage marked concurrent runs its instances at once, up to [`run --concurrency`](cli/Deploy.md#options), 8 by default. Each instance works on its own host or engine and measures nothing another instance could disturb.

Every host command opens its own SSH connection. At most 8 of them [log in at once](cli/Deploy.md#host-keys-and-time-limits) whatever the concurrency, under OpenSSH's default `MaxStartups` of 10.

Some stages take turns:

- `transfer-measure` loads a second engine with its handoffs.
- `fabric-edge` samples links that other edges share.
- `preflight` measures prefill pace and sends handoffs between the engines.
- `fabric-budget` is a short read for each cache group.
- `router-start` starts the primary router before the standby.

When an instance of a concurrent stage fails, the instances that already run finish and keep their evidence, and no other instance starts. The next run reruns only the instances that did not pass.

<!-- Generated from src/narwhal/deployment/deploy_graph.py by tools/maintenance/stage_graph_doc.py. Edit the graph, then run the tool. -->

| Stage | Runs | After | Reusable | Concurrent | Gate section |
| --- | --- | --- | --- | --- | --- |
| `access` | Once for each host in the inventory |  | No | Yes | [Running discovery and access checks](deploy/01-Discover.md#running-discovery-and-access-checks) |
| `images` | Once for each host in the inventory | `access` | No | Yes | [Pulling the release images](deploy/02-Install.md#pulling-the-release-images) |
| `model` | Once per run, on the management workstation, on runs with a model source | `images` | No | No | [Fetching the checkpoint](deploy/01-Discover.md#fetching-the-checkpoint) |
| `discover` | Once per run, on the management workstation | `images`, `model` | No | No | [Running discovery and access checks](deploy/01-Discover.md#running-discovery-and-access-checks) |
| `roles` | Once for each host in the inventory | `discover` | No | Yes | [Copying the role files](deploy/02-Install.md#copying-the-role-files) |
| `engine-inspect` | Once for each engine role, on its engine host | `roles` | No | Yes | [Inspecting every engine host](deploy/03-Validate-Engines.md#inspecting-every-engine-host) |
| `engine-prepare` | Once for each engine role, on its engine host | `engine-inspect` | No | Yes | [Preparing, checking, and starting each engine](deploy/03-Validate-Engines.md#preparing-checking-and-starting-each-engine) |
| `engine-check` | Once for each engine role, on its engine host | `engine-prepare` | No | Yes | [Preparing, checking, and starting each engine](deploy/03-Validate-Engines.md#preparing-checking-and-starting-each-engine) |
| `engine-start` | Once for each engine role, on its engine host | `engine-check` | No | Yes | [Preparing, checking, and starting each engine](deploy/03-Validate-Engines.md#preparing-checking-and-starting-each-engine) |
| `engine-probe` | Once for each engine role, on its engine host | `engine-start` | No | Yes | [Proving the live HTTP process](deploy/03-Validate-Engines.md#proving-the-live-http-process) |
| `cache-capture` | Once for each engine role, on its engine host, on TensorRT-LLM or vLLM | `engine-probe` | No | Yes | [Capturing the live cache layout](deploy/03-Validate-Engines.md#capturing-the-live-cache-layout) |
| `transfer-measure` | Once for each engine role, on its engine host, on SGLang | `engine-probe` | No | No | [Measuring KV handoffs](deploy/04-Qualify-Fabric.md#measuring-kv-handoffs) |
| `cache-groups` | Once per run, on the management workstation | `discover`, `cache-capture`, `transfer-measure` | No | No | [Deriving cache-equivalence groups](deploy/03-Validate-Engines.md#deriving-cache-equivalence-groups) |
| `fabric-budget` | Once for each cache-equivalence group | `cache-groups` | No | No | [Building the source budget](deploy/04-Qualify-Fabric.md#building-the-source-budget) |
| `fabric-edge` | Once for each directed edge between engine hosts | `fabric-budget` | No | No | [Binding each sample to a directed route](deploy/04-Qualify-Fabric.md#binding-each-sample-to-a-directed-route) |
| `fleet-inventory` | Once for each router host | `roles` | No | Yes | [Checking the router inventory](deploy/05-Attest.md#checking-the-router-inventory) |
| `attest-capture` | Once for each engine role, on its engine host | `fabric-edge`, `fleet-inventory` | No | Yes | [Capturing the attestation](deploy/05-Attest.md#capturing-the-attestation) |
| `sidecar-start` | Once for each engine role, on its engine host | `attest-capture` | No | Yes | [Starting the sidecar](deploy/05-Attest.md#starting-the-sidecar) |
| `sidecar-verify` | Once for each engine role, on its engine host | `sidecar-start` | No | Yes | [Verifying the sidecar](deploy/05-Attest.md#verifying-the-sidecar) |
| `finalize-fleet` | Once for each router host | `sidecar-verify` | No | Yes | [Finalizing the fleet contract](deploy/05-Attest.md#finalizing-the-fleet-contract) |
| `profile` | Once per run, on the management workstation | `finalize-fleet` | Yes | No | [Profiling idle engines](deploy/06-Profile-and-Preflight.md#profiling-idle-engines) |
| `calibrate` | Once per run, on the management workstation | `profile` | Yes | No | [Calibrating the first-token deadline](deploy/06-Profile-and-Preflight.md#calibrating-the-first-token-deadline) |
| `fleet-limits` | Once per run, on the management workstation | `calibrate` | No | No | [Reusing or repeating the calibration](deploy/06-Profile-and-Preflight.md#reusing-or-repeating-the-calibration) |
| `preflight` | Once for each router host | `fleet-limits` | No | No | [Running preflight](deploy/06-Profile-and-Preflight.md#running-preflight) |
| `witness-start` | Once per run, on the management workstation, on fleets with a standby router | `roles` | No | No | [Starting the lease witness](deploy/07-Serve-and-Measure.md#starting-the-lease-witness) |
| `router-start` | Once for each router host | `preflight`, `witness-start` | No | No | [Starting the router pair](deploy/07-Serve-and-Measure.md#starting-the-router-pair) |
| `load-balancer` | Once per run, on the management workstation, on fleets with a standby router | `router-start` | No | No | [Starting the load balancer](deploy/07-Serve-and-Measure.md#starting-the-load-balancer) |
| `monitoring` | Once per run, on the management workstation | `load-balancer` | No | No | [Starting the monitoring stack](deploy/07-Serve-and-Measure.md#starting-the-monitoring-stack) |
| `trial` | Once per run, on the management workstation | `monitoring` | No | No | [Running the initial capacity trial](deploy/07-Serve-and-Measure.md#running-the-initial-capacity-trial) |

| Change | Recorded as | Reruns |
| --- | --- | --- |
| SSH credentials, jump host or expected host keys | The hosts that have a password, `spec.ssh.jump` and the SHA-256 of the `spec.ssh.knownHosts` file | `access` |
| SSH destination or engines of an engine host | Each engine host's SSH destination and engine roles | `access`, `images`, `model` on runs with a model source, `discover` and every stage after it |
| Router, load balancer or witness host, or its SSH destination | The SSH destination and roles of each host that runs a router, the load balancer or the witness | `access`, `images`, `discover`, `roles`, `fleet-inventory`, `finalize-fleet`, `fleet-limits`, `preflight`, `witness-start` on fleets with a standby router, `router-start`, `load-balancer` on fleets with a standby router, `monitoring`, `trial` |
| Hardware, model, image, checkpoint, launch policy, route or transport | The engine, model, port, fabric interface and launch fields of the fleet file, the live image ID and the checkpoint tree digest | `discover` and every stage after it |
| Model source, revision or endpoint, or the checkpoint's digest or directory | `spec.engines.model.fetch` without its token, `spec.engines.model.treeSha256`, and each engine's model directory | `model` on runs with a model source |
| Staged checkpoint changed or removed on an engine host | The file status fingerprint of each engine host's model directory, checked live on every run | `model` on runs with a model source, `discover` and every stage after it |
| Topology discover derived | Each engine's host, GPU IDs, ports, fabric interface, transport, HCA port, GID index and RoCE mode, and the source of each derived value | `roles` and every stage after it |
| Release | `spec.release.version` and `spec.release.manifestSha256`, whose SHA-256 each role environment records as `NARWHAL_DEPLOYMENT_REVISION` | `images` and every stage after it |
| Release image removed from a host | The image ID of each release image the host runs, checked live on every run | `images` for that host |
| SLO targets, router overhead, or the router's controller, serving and recovery settings | `slo.ttft_s`, `slo.tpot_s`, `slo.router_overhead_s`, and the `controller`, `serving` and `recovery` sections the fleet file sets | `fleet-limits`, `preflight`, `router-start`, `trial` |
| First-token deadline margin | The margin above the calibrated first-token candidate | `fleet-limits`, `preflight`, `router-start`, `trial` |
| Profiling sweep or warmup | The prefill and decode sweep lengths, the decode concurrency and the warmup requests | `profile`, `fleet-limits`, `preflight`, `router-start`, `trial` |
| First-token calibration inputs | The input tokens, samples and observation timeout | `calibrate`, `fleet-limits`, `preflight`, `router-start`, `trial` |
| Fabric budget workload | The prompt tokens, handoffs per second, burst, transfer budget and headroom | `transfer-measure` on SGLang when the prompt tokens change, `fabric-budget`, `fabric-edge` |
| Fabric test settings | The test port, and each engine's RDMA GID index and RoCE mode | `fabric-edge` |
| Router pair settings | Both routers' origins, the load balancer's origin, the witness's origin, and the HAProxy image | `witness-start` on fleets with a standby router, `router-start`, `load-balancer` on fleets with a standby router, `monitoring`, `trial` |
| Monitoring settings | The Prometheus and Grafana listen addresses, the fleet name and the Alertmanager URL | `monitoring` |
| Router or monitoring setting that the router role files hold | The primary router's origin, `spec.ssh.monitoring.targetsUrl`, the fleet name, the Alertmanager URL and the Prometheus and Grafana listen addresses | `roles` |
| Trial workload, rates, request count or thresholds | The SHA-256 of the `--trial` file | `trial` from a drained router |
| Launch directory whose recorded engine has stopped | The launch directory and the SHA-256 of its `launch.json`, checked live on every run | `engine-check`, `engine-start` for that engine |
| Engine process restarted | The container ID and start time, or the PID, boot ID and start ticks, checked live on every run | `engine-probe`, `cache-capture` on TensorRT-LLM or vLLM, `transfer-measure` on SGLang, `attest-capture`, `sidecar-start`, `sidecar-verify` for that engine; `finalize-fleet`, `preflight`, `router-start` to readmit the engine to a router that still runs |
| Engine cache geometry | The SHA-256 of `cache-layout.json` without `plan_sha256`, which names its launch directory's plan | `cache-groups`; `fabric-budget` for the engine's cache group; `fabric-edge` for every edge leaving a host of the engine's group |
| Measured KV handoff size of an engine | The SHA-256 of the engine's `transfer.json` handoff measurement | `cache-groups`; `fabric-budget` for the engine's cache group; `fabric-edge` for every edge leaving a host of the engine's group |
| Fabric route of a directed edge | The link fingerprint: roles, addresses, interfaces, both live routes, transport, tool version and test parameters, checked live on every run | `fabric-edge` for that edge; `calibrate`, `fleet-limits`, `preflight`, `router-start`, `trial` |
| Attested binding digest of an engine | The `launch_digest`, or the `attestation_digest` when the attestation has no launch evidence | `profile`, `calibrate`, `fleet-limits`, `preflight`, `router-start`, `trial` |
| Engine contract fields of an engine | The `EngineContract` fields of its attestation | `attest-capture` for every engine; `finalize-fleet`, `profile`, `calibrate`, `fleet-limits`, `preflight`, `router-start`, `trial` |
| Attestation sidecar restarted | The sidecar's recorded process identity, checked live on every run | `sidecar-start`, `sidecar-verify` for that engine; `finalize-fleet` |
| Router restarted | The router's recorded process identity, checked live on every run | `router-start` for that router host |
| Lease witness restarted | The witness's recorded process identity, checked live on every run | `witness-start` on fleets with a standby router |
| Load balancer restarted | The HAProxy container ID and start time, checked live on every run | `load-balancer` on fleets with a standby router |
| Monitoring container stopped or replaced | The container ID of each monitoring service, checked live on every run | `monitoring` |

<!-- End of the generated stage tables. -->

### Reusing profiles and calibration

A redeploy into a new run directory can copy `profile` and `calibrate` from an earlier run instead of measuring the engines again. Stop the old fleet, then name its run directory with `--reuse-from`:

```bash
narwhal deploy down
narwhal deploy plan --run .narwhal/runs/second-fleet --reuse-from .narwhal/runs/first-fleet
narwhal deploy run --run .narwhal/runs/second-fleet --reuse-from .narwhal/runs/first-fleet
```

The runner copies only the stages marked `Yes` under `Reusable` in the stage table. Everything that proves the live fleet runs again in the new directory: discovery, the engine checks, fabric qualification, attestation, preflight and the routers. Before `profile` or `calibrate` runs, the runner compares the digests that would rerun it, as the rerun table lists, with the earlier run's record of the stage:

- The discovery inputs, which hold the model tree digest, the engine image, the launch policy and the transport.
- The SSH destination and engine roles of every engine host, which fix the engines' layout.
- The approved release.
- The profiling inputs for `profile` and the calibration inputs for `calibrate`.
- Each engine's attested binding digest and engine contract. They cover its launch settings, image and model. They leave out what each launch names afresh, such as the container name, the pod and the run directory. An unchanged fleet therefore attests the same binding in every run.
- for `calibrate`, the link fingerprint of every directed edge, which covers the transport and routes.

The runner also compares each engine host's fingerprint in the discovery records of the two runs. The fingerprint holds these fields:

- the hostname
- the GPU runtime
- the GPUs with their UUIDs
- the device nodes
- the GPU driver version
- the CUDA version that driver supports, or the ROCm runtime version
- each RDMA HCA's firmware version
- the fabric interface's name, link type, hardware address, MTU and addresses

A driver or firmware upgrade therefore blocks reuse. The mismatch names the field, as in `host_fingerprint[engine-1] differs in gpu_driver`. A run whose discovery did not read these versions has none to compare, so it cannot be a source.

When every digest matches, the runner reads the stage's files from the earlier run. It checks each file against the digest, size and mode in the record, and copies it into a new attempt directory. It links nothing and writes nothing in the earlier run directory. The earlier run directory must pass the same owner and mode check as `--run`.

A mismatch, or a file that does not match its record, runs the stage normally. The runner copies a stage whole or runs it. If a runner or controller stops during a copy, the next pass copies again into a new attempt directory. No pass clears a copied attempt as partial output.

The SLO targets and the first-token margin feed only `fleet-limits`, which every new run directory runs, so they never block reuse. `fleet-limits` writes the routers' fleet file with this run's paths.

The run record keeps a copied stage as `passed`. Its `reused` field names the earlier run, its attempt, the time that run measured the evidence, and the digests compared.

`plan` prints `reuses run <id>'s evidence` for a stage it would copy. For a stage with a mismatch, it prints `reuse of run <id> blocked:` with every mismatch. A stage that runs because reuse failed records that line among its reasons. `status` and the fleet's stage condition then name the mismatch.

A new run directory has no attestations or routes yet. `plan` then compares only the inputs. It prints `reuses run <id>'s evidence if ... match` with the facts that `run` decides.

`status` prints `reused from run <id>`. The dashboard's **Reused evidence** panel lists the copied stages.

On Kubernetes, `spec.reuseFrom` names an earlier fleet's UID from `status.previousRuns`, and `--reuse-from <uid>` with `--target kubernetes` sets it. On SSH hosts the earlier run is a directory, so `--reuse-from` names it. `narwhal deploy` refuses a fleet file that sets `spec.reuseFrom`. The controller compares and copies on its pass, as [Reusing an earlier fleet's evidence](deploy/Kubernetes.md#reusing-an-earlier-fleets-evidence) describes.

## Evidence and recovery

Each attempt writes its evidence to `stages/<stage>/<instance>/attempt-<n>/` in the run directory. A stage that runs once per run writes to `stages/<stage>/attempt-<n>/`. The log of every command the attempt ran on each host is in `logs/<host-id>.log`.

On a host, the attempt works in `runs/deploy/<run-id>/` of the same path under the deployment directory. The files it names come back to the workstation, including those of a failed attempt. `narwhal deploy status` prints each stage's evidence directory. Each gate page lists the files.

A failed stage prints the link to its section, whose recovery applies:

- Discovery and access: [Access failure handling](deploy/01-Discover.md#access-failure-handling).
- Release images: [Pulling the release images](deploy/02-Install.md#pulling-the-release-images).
- Engines: the section of the failed stage in [Validate and start engines](deploy/03-Validate-Engines.md).
- Fabric: [Troubleshooting an edge below its budget](deploy/04-Qualify-Fabric.md#troubleshooting-an-edge-below-its-budget).
- Attestation: when `capture` fails, fix the cause it names, as in [Capturing the attestation](deploy/05-Attest.md#capturing-the-attestation). When `verify` or `finalize-fleet` fails, fix the failing engine. Then run again.
- Profiling: [Reusing or repeating profiles](deploy/06-Profile-and-Preflight.md#reusing-or-repeating-profiles).
- Preflight: follow the reported engine, transfer leg or budget into [Troubleshooting a fleet](Troubleshoot.md).
- Routers: [Starting the lease witness](deploy/07-Serve-and-Measure.md#starting-the-lease-witness) and [Starting the router pair](deploy/07-Serve-and-Measure.md#starting-the-router-pair).
- Capacity trial: [Running the initial capacity trial](deploy/07-Serve-and-Measure.md#running-the-initial-capacity-trial).

## After a host reboot

`narwhal deploy` does not bring a fleet back after a host reboots. The sidecar, router, witness and HAProxy containers run with Docker's `on-failure` policy, which does not restart a container when the Docker daemon starts. The engine containers have no restart policy. All of these containers stay stopped. The monitoring containers run with the `always` policy, so Docker starts them when it starts. The host's own mount configuration, such as `/etc/fstab`, must mount the lease directory again.

While an engine host is down, `NarwhalHostDown` fires, and while the standby router's host is down, `NarwhalStandbyRouterDown`, as [Monitor](operate/02-Monitor.md) lists. Prometheus runs on the primary router's host, so no rule fires while that host is down. Route `NarwhalWatchdog` to a dead man's switch outside the fleet.

When the hosts are back, run `narwhal deploy run` again. It finds each recorded process gone. It prepares and starts the engines from fresh launch directories. It captures and verifies their attestations, starts the sidecars, finalizes the fleet, runs preflight and starts the routers. It profiles and calibrates again only when an engine's attested binding digest changed. `router-start` refuses a host whose lease directory comes back without the shared mount.

## Deploying a new release

`narwhal deploy` has no rolling upgrade. A new release is a new `spec.release`: its version and the SHA-256 of its manifest. The next `run` repeats `images` and every stage after it. It pulls the new images on every host, inspects, prepares, starts and attests every engine again, profiles, calibrates and restarts the routers. `engine-inspect` stops the running engines and sidecars first, so the fleet serves nothing until `router-start` passes. [Upgrade and rollback](operate/04-Upgrade-and-Validate.md) covers the router pair.

To move a fleet that 0.13.0 deployed by hand onto `narwhal deploy`, follow [Upgrading from 0.13.0](operate/04-Upgrade-and-Validate.md#upgrading-from-0130).

## Where each process logs

| Process | Log |
| --- | --- |
| `narwhal deploy` | Its own output. In the run directory, each attempt's `logs/<host-id>.log` holds the scripts it ran on each host, with their exit status and output. `live/` holds the logs of the process checks of `run`, `status` and `down`. It has a `live/<instance>/` directory for each host's images and each engine's launch directory, engine and sidecar |
| Engine container | `docker logs <container>` on the engine host, with the container ID in the `engine-start` attempt's `container.id`. A start that fails keeps the last 200 lines in the attempt's `engine.log` |
| Attestation sidecar | `docker logs narwhal-<run-id>-sidecar-<n>` on the engine host, which keeps the output of every automatic restart |
| Router | `docker logs narwhal-<run-id>-router` on the router host, and the request journal `journal.jsonl` in the `router-start` attempt directory there |
| Witness | `docker logs narwhal-<run-id>-witness` on the witness host |
| HAProxy | `docker logs narwhal-<run-id>-load-balancer` on the load balancer's host |
| Prometheus and Grafana | `docker logs` of each container of the Compose project `narwhal-observability-<fleet name>` on the primary router's host |

Docker keeps the output of each supervised container across its automatic restarts. The containers are `narwhal-<run-id>-router`, `narwhal-<run-id>-sidecar-<n>` and `narwhal-<run-id>-witness`. Read the output on the host with `docker logs <container>`. Read the restart count with `docker inspect --format '{{.RestartCount}}' <container>`. The run ID is the run record's `run_id`. The daemon's log driver decides where Docker keeps the output and how it rotates. Docker recommends the `local` driver, which rotates by default.

## Runtime and tooling references

<div class="grid cards" markdown>

-   [Configuration](Configuration.md)

    ---

    Fleet fields and defaults.

-   [Measuring a fleet](Measure.md)

    ---

    Profiling and service-level objective (SLO) calibration.

-   [Setting up observability](Observability.md)

    ---

    Prometheus and Grafana setup.

-   [Troubleshooting a fleet](Troubleshoot.md)

    ---

    Symptom-based diagnosis.

</div>

