---
description: Upgrade from 0.13.0, roll Narwhal upgrades out across state handoff versions, and roll back.
---

# Upgrade and rollback

On a fleet that `narwhal deploy` runs, a new release redeploys from `images` onward. Set `spec.release` to the new release's version and the SHA-256 of its manifest. Upgrade the workstation's Narwhal to the same release. Then run `narwhal deploy run` again, as [Deploying a new release](../Deploy.md#deploying-a-new-release) describes. That run stops the engines before it starts them again, so the fleet serves nothing until `router-start` passes. To roll back, run it again with the previous release's `spec.release` and workstation Narwhal.

The procedures below upgrade a router pair that you start and supervise yourself, as [Starting a router pair](01-Start-Routers.md#starting-a-router-pair) describes. Upgrade the standby, hand traffic to it, then upgrade the former active router, so one router admits traffic throughout. This needs both releases to write the same [handoff version](01-Start-Routers.md#keeping-one-deployment-set). A router reads a handoff only when its `schema_version` equals the version its own build writes. When the versions differ, use the maintenance window below. 0.13.0 writes handoff version `1` and this release writes version `2`, so a pair cannot roll from 0.13.0. Follow [Upgrading from 0.13.0](#upgrading-from-0130). Do not [join or remove engines](08-Joining-and-Removing-Engines.md) while the two routers run different releases.

## Moving from an .env to a fleet file

This release reads a [NarwhalFleet](../deploy/NarwhalFleet.md) file and no `.env`, on SSH hosts and on Kubernetes. This is a breaking change. Every `narwhal deploy` subcommand but `init` and `cache-groups` reads the fleet file, `narwhal-fleet.yaml` unless `--fleet` names another. A fleet file that holds `NAME=value` lines is refused. `plan` and `run` refuse an environment that sets a deployment variable. Each refusal exits 2 and names the field of every variable. Unload the environment the `.env` set, then write the fleet with `init` from the same hosts and checkpoint:

```bash
narwhal deploy init --hosts <each NARWHAL_NODE_<n>_SSH> --known-hosts config/ssh.known_hosts \
  --model <NARWHAL_MODEL_DIR>
narwhal deploy plan
```

`init` reads every value from the hosts and the release, as [SSH hosts](../deploy/getting-started/SSH.md#writing-the-fleet-with-init) describes. `init` does not derive some values that the `.env` set, such as an engine's ports, a launch entry or the SLO targets. Carry each of them over to the field that the table below names.

Other things this changes:

- `NARWHAL_HOSTS`, `NARWHAL_FLEET` and `NARWHAL_LAUNCH_CONFIG` are gone. The subcommands run alone read the files `discover` writes from `--config`, `config` by default, and read `deployment.env` there themselves, so you do not source it.
- The stage time limits are `spec.timeouts`. `NARWHAL_STAGE_CLEANUP_GRACE_SECONDS`, `NARWHAL_STAGE_KILL_GRACE_SECONDS`, `NARWHAL_KUBERNETES_CONTEXT`, `NARWHAL_KUBECTL`, `NARWHAL_KUBERNETES_STATE_CLAIM` and the `NARWHAL_TRIAL_` variables stay in the environment.
- One fleet serves one engine image and model, so `NARWHAL_NODE_<n>_ENGINE_IMAGE`, `_ENGINE_MODEL_NAME`, `_MODEL_TREE_SHA256`, `_MODEL_PATH` and `_MODEL_SHA256` have no field.
- On a `narwhal deploy` fleet, set the router fleet file's `controller`, `serving` and `recovery` sections in `spec.controller`, `spec.serving` and `spec.recovery`, which replace the fleet control overlays.
- The CRD gains `spec.ssh`, the router settings, `engines.fabricInterface` and `engines.rdma`, and defaults for the fields that have a safe one. Apply the release's CRD before you upgrade the chart, as [Upgrading the chart and its CRD](../deploy/Kubernetes.md#upgrading-the-chart-and-its-crd) shows.

Each variable maps to one field:

<!-- Generated from MAPPING in src/narwhal/deployment/fleet_spec.py by tools/maintenance/fleet_reference_doc.py. Edit the mapping, then run the tool. -->

| `.env` variable | Replaced by |
| --- | --- |
| `NARWHAL_SSH_KNOWN_HOSTS` | `spec.ssh.knownHosts` |
| `NARWHAL_SSH_JUMP` | `spec.ssh.jump` |
| `NARWHAL_NODE_<n>_SSH_PASSWORD` | `sshPasswords.<host>` in the secrets file |
| `NARWHAL_ROUTER_SSH_PASSWORD`, `NARWHAL_STANDBY_ROUTER_SSH_PASSWORD`, `NARWHAL_LOAD_BALANCER_SSH_PASSWORD` | `sshPasswords.<host>` in the secrets file |
| `NARWHAL_NODE_<n>_SSH` | `spec.ssh.hosts[].destination`, of the host `spec.engines.nodes[<n-1>].node` names |
| `NARWHAL_ROUTER_SSH` | `spec.ssh.router.host` |
| `NARWHAL_STANDBY_ROUTER_SSH` | `spec.ssh.standby.host` |
| `NARWHAL_LOAD_BALANCER_SSH` | `spec.ssh.loadBalancer.host` |
| `NARWHAL_ROUTER_URL` | `spec.ssh.router.url` |
| `NARWHAL_STANDBY_ROUTER_URL` | `spec.ssh.standby.url` |
| `NARWHAL_LOAD_BALANCER_URL` | `spec.ssh.loadBalancer.url` |
| `NARWHAL_LEASE_PATH`, `NARWHAL_ROUTER_LEASE` | Nothing: a router pair elects its primary through narwhal-witness only. Name its host in `spec.ssh.lease.witnessHost` |
| `NARWHAL_WITNESS_SSH` | `spec.ssh.lease.witnessHost` |
| `NARWHAL_SSH_HOST_NAMES` | `spec.ssh.hosts[].name` |
| `NARWHAL_WITNESS_URL` | `spec.ssh.lease.witnessHost`, whose address the witness listens on at port 8470 |
| `NARWHAL_HAPROXY_IMAGE` | `spec.images.haproxy` |
| `NARWHAL_RELEASE_VERSION` | `spec.release.version` |
| `NARWHAL_WHEEL`, `NARWHAL_WHEEL_SHA256`, `NARWHAL_REQUIREMENTS`, `NARWHAL_REQUIREMENTS_SHA256` | Nothing: the hosts run the release's images, which `spec.release` pins |
| `NARWHAL_RELEASE_MANIFEST_SHA256` | `spec.release.manifestSha256` |
| `NARWHAL_MODEL_DIR` | `spec.ssh.modelDir` |
| `NARWHAL_NODE_<n>_MODEL_DIR` | `spec.ssh.engines[engine=<n>].modelDir` |
| `NARWHAL_RUN_DIR` | `spec.ssh.runDir` |
| `NARWHAL_NODE_<n>_RUN_DIR` | `spec.ssh.engines[engine=<n>].runDir` |
| `NARWHAL_NODE_<n>_IP` | `spec.ssh.engines[engine=<n>].address` |
| `NARWHAL_NODE_<n>_URL` | `spec.ssh.engines[engine=<n>].url` |
| `NARWHAL_NODE_<n>_ATTESTATION_URL` | `spec.ssh.engines[engine=<n>].attestationUrl` |
| `NARWHAL_FLEET_NAME` | `spec.ssh.monitoring.fleetName` |
| `NARWHAL_ALERTMANAGER_URL` | `spec.ssh.monitoring.alertmanagerUrl` |
| `NARWHAL_GRAFANA_BIND_ADDRESS` | `spec.ssh.monitoring.grafanaBindAddress` |
| `NARWHAL_PROMETHEUS_LISTEN_ADDRESS` | `spec.ssh.monitoring.prometheusListenAddress` |
| `NARWHAL_TARGETS_URL` | `spec.ssh.monitoring.targetsUrl` |
| `NARWHAL_ROUTER_TOKEN` | `routerToken` in the secrets file. On Kubernetes, `spec.controlTokenSecret` |
| `NARWHAL_ENGINE_KEY` | `engineKey` in the secrets file. On Kubernetes, `spec.engines.apiKeySecret` |
| `NARWHAL_CONTROL_METRICS_URL`, `NARWHAL_CONTROL_CONSOLE_URL`, `NARWHAL_CONTROL_TOKEN` | Nothing: narwhal fleet drains, readmits and resets engines |
| `NARWHAL_ENGINE_IMAGE` | `spec.engines.image` |
| `NARWHAL_ENGINE_MODEL_NAME` | `spec.engines.model.name` |
| `NARWHAL_MODEL_TREE_SHA256` | `spec.engines.model.treeSha256` |
| `NARWHAL_MODEL_PATH` | `spec.engines.model.file`, below `spec.ssh.modelDir` or the model volume |
| `NARWHAL_MODEL_SHA256` | `spec.engines.model.fileSha256` |
| `NARWHAL_MODEL_SOURCE` | `spec.engines.model.fetch.source` |
| `NARWHAL_MODEL_SOURCE_REVISION` | `spec.engines.model.fetch.revision` |
| `NARWHAL_MODEL_SOURCE_ENDPOINT` | `spec.engines.model.fetch.endpoint` |
| `NARWHAL_MODEL_SOURCE_REGION` | `spec.engines.model.fetch.region` |
| `NARWHAL_MODEL_SOURCE_TOKEN_ENV` | Nothing: put the token itself in `modelToken` in the secrets file. On Kubernetes, name its Secret in `spec.engines.model.fetch.tokenSecret` |
| `NARWHAL_MODEL_SOURCE_CACHE` | `spec.ssh.modelCache` |
| `NARWHAL_ENGINE_PORT` | `spec.engines.ports.engine` |
| `NARWHAL_ATTEST_PORT` | `spec.engines.ports.attestation` |
| `NARWHAL_KV_SIDE_CHANNEL_PORT` | `spec.engines.ports.sideChannel` |
| `NARWHAL_UCX_TCP_PORT_RANGE` | `spec.engines.ports.ucxTcpPortRange` |
| `NARWHAL_NODE_<n>_ENGINE_PORT` | `spec.engines.nodes[<n-1>].ports.engine` |
| `NARWHAL_NODE_<n>_ATTEST_PORT` | `spec.engines.nodes[<n-1>].ports.attestation` |
| `NARWHAL_NODE_<n>_KV_SIDE_CHANNEL_PORT` | `spec.engines.nodes[<n-1>].ports.sideChannel` |
| `NARWHAL_NODE_<n>_UCX_TCP_PORT_RANGE` | `spec.engines.nodes[<n-1>].ports.ucxTcpPortRange` |
| `NARWHAL_NIXL_SIDE_CHANNEL_PORT`, `NARWHAL_SGLANG_BOOTSTRAP_PORT` | `spec.engines.ports.sideChannel` |
| `NARWHAL_NODE_<n>_NIXL_SIDE_CHANNEL_PORT`, `NARWHAL_NODE_<n>_SGLANG_BOOTSTRAP_PORT` | `spec.engines.nodes[<n-1>].ports.sideChannel` |
| `NARWHAL_FABRIC_INTERFACE` | `spec.engines.fabricInterface` |
| `NARWHAL_NODE_<n>_FABRIC_INTERFACE` | `spec.engines.nodes[<n-1>].fabricInterface` |
| `NARWHAL_RDMA_GID_INDEX` | `spec.engines.rdma.gidIndex` |
| `NARWHAL_RDMA_ROCE_MODE` | `spec.engines.rdma.roceMode` |
| `NARWHAL_NODE_<n>_RDMA_GID_INDEX` | `spec.engines.nodes[<n-1>].rdma.gidIndex` |
| `NARWHAL_NODE_<n>_RDMA_ROCE_MODE` | `spec.engines.nodes[<n-1>].rdma.roceMode` |
| `NARWHAL_NODE_<n>_KUBERNETES_NODE` | `spec.engines.nodes[<n-1>].node` |
| `NARWHAL_NODE_<n>_ENGINE_IMAGE`, `_ENGINE_MODEL_NAME`, `_MODEL_TREE_SHA256`, `_MODEL_PATH`, `_MODEL_SHA256` | Nothing: every engine of a fleet serves one image and model. Set `spec.engines.image` and `spec.engines.model` |
| `NARWHAL_KUBERNETES_NAMESPACE` | `metadata.namespace` |
| `NARWHAL_KUBERNETES_HAPROXY_IMAGE` | `spec.images.haproxy` |
| `NARWHAL_KUBERNETES_FABRIC_IMAGE` | `spec.images.host` |
| `NARWHAL_KUBERNETES_MODEL_VOLUME` | `spec.engines.modelVolume` |
| `NARWHAL_KUBERNETES_GPU_RESOURCE` | `spec.engines.resources.gpu` |
| `NARWHAL_KUBERNETES_RDMA_RESOURCE` | `spec.engines.resources.rdma` |
| `NARWHAL_KUBERNETES_RUNTIME_CLASS` | `spec.engines.resources.runtimeClassName` |
| `NARWHAL_KUBERNETES_API_KEY_SECRET` | `spec.engines.apiKeySecret` |
| `NARWHAL_KUBERNETES_CONTROL_TOKEN_SECRET` | `spec.controlTokenSecret` |
| `NARWHAL_KUBERNETES_MODEL_TOKEN_SECRET` | `spec.engines.model.fetch.tokenSecret` |
| `NARWHAL_KUBERNETES_ROUTERS` | `spec.routers` |
| `NARWHAL_KUBERNETES_HAPROXY` | `spec.haproxy` |
| `NARWHAL_KUBERNETES_SIDECAR_IMAGE` | Nothing: the sidecars run the controller's image, the narwhal chart's `images.narwhal` |
| `NARWHAL_TTFT_S` | `spec.slo.ttftS` |
| `NARWHAL_TPOT_S` | `spec.slo.tpotS` |
| `NARWHAL_ROUTER_OVERHEAD_S` | `spec.slo.routerOverheadS` |
| `NARWHAL_FIRST_TOKEN_MARGIN_S` | `spec.firstTokenMarginS` |
| `NARWHAL_PROFILE_PREFILL_LENS` | `spec.profiling.prefillLens` |
| `NARWHAL_PROFILE_DECODE_INPUT_LENS` | `spec.profiling.decodeInputLens` |
| `NARWHAL_PROFILE_DECODE_CONCURRENCY` | `spec.profiling.decodeConcurrency` |
| `NARWHAL_PROFILE_WARMUP_REQUESTS` | `spec.profiling.warmupRequests` |
| `NARWHAL_CALIBRATION_INPUT_TOKENS` | `spec.calibration.inputTokens` |
| `NARWHAL_CALIBRATION_SAMPLES` | `spec.calibration.samples` |
| `NARWHAL_CALIBRATION_OBSERVATION_TIMEOUT_S` | `spec.calibration.observationTimeoutS` |
| `NARWHAL_FABRIC_PROMPT_TOKENS` | `spec.fabric.workload.promptTokens` |
| `NARWHAL_FABRIC_HANDOFFS_PER_S` | `spec.fabric.workload.handoffsPerS` |
| `NARWHAL_FABRIC_BURST` | `spec.fabric.workload.burst` |
| `NARWHAL_FABRIC_TRANSFER_BUDGET_S` | `spec.fabric.workload.transferBudgetS` |
| `NARWHAL_FABRIC_HEADROOM` | `spec.fabric.workload.headroom` |
| `NARWHAL_FABRIC_TEST_PORT` | `spec.fabric.testPort` |
| `NARWHAL_STAGE_TIMEOUT_SECONDS` | `spec.timeouts.defaultSeconds` |
| `NARWHAL_STAGE_<STAGE>_TIMEOUT_SECONDS` | `spec.timeouts.stages.<stage>` |
| `NARWHAL_HOSTS`, `NARWHAL_FLEET`, `NARWHAL_LAUNCH_CONFIG` | Nothing: run names the files each stage generates. The subcommands run alone read them from `--config` |
| `NARWHAL_DEPLOYMENT_REVISION` | Nothing: images writes `spec.release.manifestSha256` into each role environment |
| `NARWHAL_ENGINE_BACKEND`, `NARWHAL_GPU_IDS`, `NARWHAL_TRANSFER_TRANSPORT` and the rest of the launch policy, each also as `NARWHAL_NODE_<n>_<name>` | One `spec.engines.launch` entry each, with the variable's name and value |
| Fleet-control overlays of the router fleet file's `controller`, `serving` and `recovery` sections | `spec.controller`, `spec.serving` and `spec.recovery`, with the same keys in camelCase |

<!-- End of the generated mapping table. -->

## Retiring the fleet control service

This release removes the fleet control service, its console and its configuration. This is a breaking change. `python -m tools.fleet_control.cli` does not exist, the monitoring stack has no `fleet-control` scrape job, and the dashboard has no **Fleet control** link. Stop the service and its tunnel forward, and delete its private `config/fleet-control.*.json` when you do not need it. Each capability has a replacement:

| Retired | Replacement |
| --- | --- |
| Drain and readmit from the console | [`narwhal fleet drain`](../cli/Fleet.md) and `narwhal fleet readmit`, on SSH hosts and on Kubernetes |
| Engine state and the engine list in the console | `narwhal fleet status`, and the engine table on the Narwhal Orchestrator dashboard |
| Sessions, their baseline copy and **Restore baseline** | The fleet file the run's routers loaded is the baseline. `narwhal fleet status` lists what differs from it, and `narwhal fleet reset` returns the fleet to it |
| The session action log and run record under `runs/fleet-control/` | `<run>/fleet/actions.jsonl`, which every `drain`, `readmit` and `reset` appends to |
| Join and leave of an engine for a session | Add or remove the engine in the fleet file and run `narwhal deploy run`. `narwhal fleet reset` joins an engine the file names that left |
| **Available engines** on the console and on the dashboard | `narwhal fleet status`, whose `not_a_member` rows name the engines of the fleet file that are not members |
| Pause and resume | None. To freeze an engine for a fault test, run `docker pause` on its container, as the [frozen engine drill](05-Release-Drills.md#frozen-engine-drill) describes |
| Stop, start and cold restart hooks | `narwhal deploy run`, which restarts what changed, and `narwhal deploy down` |
| Configuration overlays and overlay checks | `spec.controller`, `spec.serving` and `spec.recovery` in the fleet file, checked with `narwhal deploy plan` and applied with `narwhal deploy run` |
| Load jobs and their live results | [Benchmark runner](../measure/05-Benchmark-Runner.md) points, and `narwhal deploy run --trial` |
| The **Fleet control actions** and **Load jobs** annotations | The **Engine drains** and **Engine readmissions** annotations, from `narwhal_engine_draining` and `narwhal_engine_readmissions_total` |
| `NARWHAL_CONTROL_METRICS_URL`, `NARWHAL_CONTROL_CONSOLE_URL` and `NARWHAL_CONTROL_TOKEN` | None. `make observe` ignores them, and `narwhal deploy plan` refuses them in the environment |
| `GF_SECURITY_ALLOW_EMBEDDING` in the monitoring stack and the chart's Grafana | None. Nothing embeds the dashboards in frames, so Grafana again refuses to render in one |

## Moving a dev instance to the local target

A workstation's fleet runs through `narwhal deploy` with `--target local`, from a fleet file, with `verify` as the last stage. This is a breaking change. `narwhal dev setup`, `init`, `up`, `verify`, `status` and `down` print the command that replaces them and exit 2, and `--run` replaces `--instance`. `narwhal dev ask`, `watch` and `demo` stay. `narwhal dev demo` sets up, starts and exercises the fleet in one step.

| Retired | Replacement |
| --- | --- |
| `narwhal dev setup [--model-name M] [--accelerator A] [--engine-count N] [--port-base P]` | `narwhal deploy init --target local [--template T] [--accelerator A] [--engine-count N] [--port-base P]`, which writes `runs/dev/fleet.yaml` and downloads the pinned files |
| `narwhal dev init --template T` and its options | `narwhal deploy init --target local --template T`, with each option as a [`spec.local` field](../cli/Dev.md#the-fleet-file). `--gpu` or `--gpus` maps to `gpus`. `--model` maps to `model`. `--model-dir` maps to `tokenizerDir`. `--interface` maps to `interface`. The memory options map to `memory`. `--engine-binary` maps to `engineBinary`. `--no-accelerator` maps to `accelerator: none` |
| `narwhal dev up [--alongside]` | `narwhal deploy run --target local [--alongside]`, which ends `ready` |
| `narwhal dev verify` | The `verify` stage of `narwhal deploy run --target local`, which a later run skips while the verified router runs and answers `/ready` |
| `narwhal dev status` | `narwhal deploy status --target local`, with the same five states beside the stage table |
| `narwhal dev down`, `down --remove` | `narwhal deploy down --target local`, `--delete` |
| `--instance DIR` | `--run DIR`, default `runs/dev`, on `narwhal deploy` and on `narwhal dev ask`, `watch` and `demo` |
| `python -m tools.measurement.dev_cycle --instance DIR` | `python -m tools.measurement.dev_cycle --run DIR` |
| A fresh `--instance` directory to change a setting | Edit `fleet.yaml`, run `narwhal deploy down --target local`, then `narwhal deploy run --target local`, which writes the instance again and reruns every stage |

A failed `verify` fails the run. `run` exits 1, the engines and router keep running, and the next `run` resumes at `verify`. Its evidence is in the stage's attempt directory. `lifecycle.json` does not record `verification_failure`.

To move a 0.13.0 instance, install the new release in the environment that ran `setup` or `init`, then:

1. Stop its fleet with `narwhal deploy down --target local --run runs/dev`. It also stops the engines of a fleet that 0.13.0 started, which 0.13.0 recorded only in `run/engine-*/native-process.json`.
2. Write the fleet file into the same directory with `narwhal deploy init --target local --run runs/dev`, giving the template and the settings the instance had. A 0.13.0 instance from `init` that served a model outside the Hugging Face cache needs `spec.local.model` and `spec.local.tokenizerDir` set to those paths.
3. Run `narwhal deploy run --target local --run runs/dev`. It reuses the downloads in `assets` whose SHA-256 matches, writes the instance again from the fleet file, and starts a new run directory.

## Upgrading from 0.13.0

A 0.13.0 fleet cannot be upgraded in place. This release removes `tools/deployment/`, the inline gate scripts and the router host's tools checkout. It refuses the launch directories 0.13.0 prepared. Its routers refuse to start without a control token. Redeploy the fleet with `narwhal deploy` in one maintenance window:

1. Stop ingress. Keep the 0.13.0 checkout, `.env`, `config/`, `runs/` and router fleet file together as the rollback set.
2. Stop both routers, the 0.13.0 fleet control service if you ran one, every attestation sidecar and every engine with the supervisor that started them. `narwhal deploy` adopts none of them, and `engine-inspect` fails on an engine port that is still in use.
3. Write a fleet file and its secrets file with `narwhal deploy init` on the 0.13.0 hosts, as [Moving from an .env to a fleet file](#moving-from-an-env-to-a-fleet-file) shows. You can also write them by hand from [Writing the fleet file](../deploy/Getting-Started.md#writing-the-fleet-file). Keep the 0.13.0 hosts and ports: the engine, attestation and side-channel ports, and the UCX TCP port range. Keep the engine image, the model name, the model and run directories and the fabric interface. `init` writes these: `spec.engines.model.treeSha256` once for every engine. `spec.release`, with the release's version and the SHA-256 of its manifest. `spec.ssh.knownHosts` and `spec.ssh.router.url`. A new `routerToken` in the secrets file. The 0.13.0 `config/ssh.known_hosts` works for `spec.ssh.knownHosts`, and a host missing from it is refused. Set the 0.13.0 SLO targets in `spec.slo`, or leave them out for `fleet-limits` to derive. For a router pair, give `init` `--router-pair` and a third host, or add `spec.ssh.standby` and the other [pair fields](../configuration/04-Deployment-Inputs.md#router-pair). A 0.13.0 pair on a lease file elects through `narwhal-witness` instead, so it needs no shared storage. Without a `NARWHAL_TRANSFER_TRANSPORT` launch entry, engines on one host take `ucx_tcp` and engines across hosts take `ucx_rdma`. `plan` names each missing field. It refuses a 0.13.0 variable that the environment still sets, such as `NARWHAL_DEPLOYMENT_REVISION`, and names what replaces it.

    `init` pins the SHA-256 of the release manifest but does not check its signature. Verify the manifest with cosign v3 before you run `init`, then pass `--release-manifest narwhal-release-manifest.json` to it:

    ```bash
    gh release download v<version> --repo athrael-soju/Narwhal \
      --pattern 'narwhal-release-manifest.json*'
    cosign verify-blob narwhal-release-manifest.json \
      --bundle narwhal-release-manifest.json.sigstore.json \
      --certificate-identity-regexp '^https://github\.com/athrael-soju/Narwhal/\.github/workflows/release\.yml@refs/heads/main$' \
      --certificate-oidc-issuer https://token.actions.githubusercontent.com
    ```

4. Run `narwhal deploy plan` and `narwhal deploy run`, which keep the run in a new run directory, `.narwhal/runs/<fleet name>`. The run prepares every engine from a fresh launch directory and measures the fabric, profiles and calibrates again: 0.13.0 fabric edge evidence is not reused.
5. Send clients to `spec.ssh.loadBalancer.url`, or to `spec.ssh.router.url` with one router, and restore ingress. The HAProxy that `narwhal deploy` runs forwards only the completion, model, health, readiness and targets routes.
6. Send `Authorization: Bearer <routerToken>`, the token of the secrets file, from every script that calls one of these routes. This includes copies of the 0.13.0 drain and readmission commands:
    - `POST /narwhal/engines`
    - `DELETE /narwhal/engines/{iid}`
    - `POST /narwhal/lifecycle/drain`
    - `POST /narwhal/lifecycle/readmit`

    Without the header the router answers HTTP 401 with an [error body](../HTTP-API.md#control-token) that names `NARWHAL_ROUTER_TOKEN`. A control body over 64 KiB gets HTTP 413.
7. Replace the fleet control service with `narwhal fleet`, as [Retiring the fleet control service](#retiring-the-fleet-control-service) lists.

These changes also affect scripts written against 0.13.0:

- `python -m narwhal.deployment.load_trial` replaces `tools/measurement/load_trial.py`, with the same `prepare` and `run` commands. `narwhal deploy run --trial` runs the capacity trial as its `trial` stage from a `narwhal.capacity-trial` file. `make observe` runs the monitoring stack from the wheel.
- The gate commands of 0.13.0 are gone, as [Commands removed since 0.13.0](#commands-removed-since-0130) lists. `narwhal deploy fabric` takes `--groups`, `narwhal deploy cache-groups` takes `--run`, and attestation capture is `python -m narwhal.deployment.attestation_contract.cli capture --run <ENGINE_RUN>`. `narwhal-engine` gains `inspect-host` and `probe`, which the `engine-inspect` and `engine-probe` stages run. Engine hosts do not receive `fabric_budget.py`, so their role environments carry no `NARWHAL_FABRIC_BUDGET_TOOL` or `NARWHAL_FABRIC_BUDGET_SHA256`.
- A `narwhal deploy` stage's host script exits 4 when a host precondition fails. The `narwhal-engine` subcommands that 0.13.0 had keep their exit statuses.
- A `ucx_rdma` launch record refuses `transfer.gpu_tls: cuda` and sets `UCX_SHM_DEVICES` itself, so `runtime.environment` cannot set it. A `ucx_rdma` record that leaves `transfer.gpu_tls` unset takes `cuda_copy`, or `rocm_copy` on ROCm. 0.13.0 took `cuda` or `rocm`.
- The monitoring stack runs as the Compose project `narwhal-observability-<fleet name>`, not `observability`. Its first start on a host removes the containers of the 0.13.0 `observability` project, which `make observe` started from `tools/observability` in a checkout, and then starts its own on the same ports. The `observability_prom-data` and `observability_grafana-data` volumes stay, unmounted, with the 0.13.0 metrics. Scripts that pass `-p observability` or name `observability-prometheus-1` need the new name.
- The monitoring stack's Grafana grants anonymous Viewer access only when it listens on a loopback address. 0.13.0 granted it on every address. Where `grafanaBindAddress` or `NARWHAL_GRAFANA_BIND_ADDRESS` names another address, such as `0.0.0.0`, readers sign in. Sign in as `admin` with the password in `runs/observability/grafana-admin-password`, add Grafana users for the readers, or bind Grafana to `127.0.0.1` and reach it through `narwhal deploy tunnel`.
- The metrics contract moves from `narwhal.metrics` 3 to 4. `narwhal_slo_seconds` carries an `origin` label, `configured` or `derived`, as [Schema version changes](../telemetry/05-Compatibility.md#schema-version-changes) describes. A recording rule or alert that matches its whole label set needs the new label.
- `narwhal-profile --decode-repeats` defaults to 3, not 1, so a decode sweep takes three passes over each cell and its profile differs from a 0.13.0 one. Pass `--decode-repeats 1` to keep one pass.
- A router whose lease renewal failed answers `/health` with HTTP 503 and `status: fenced` until it exits, as [`/health`](02-Monitor.md#health) describes. 0.13.0 answered HTTP 200 in every state, so a health check that expects 200 marks that router down.
- A router pair cannot roll from 0.13.0, as [Upgrading across a handoff-version change](#upgrading-across-a-handoff-version-change) explains.

To roll back, run `narwhal deploy down` and start the fleet from the rollback set with the 0.13.0 procedure. A 0.13.0 router refuses the new fleet file with `unknown slo key 'router_overhead_s'`, so use the 0.13.0 fleet file.

0.13.0 has no Kubernetes deployment. Start a cluster fleet from [Deploying on Kubernetes](../deploy/Kubernetes.md).

For a workstation's fleet, follow [Moving a dev instance to the local target](#moving-a-dev-instance-to-the-local-target). A run keeps stage logs, launch directories, profiles and slot files under `launch/stages/` in its run directory, and writes `router-token` once. A failed run leaves the processes of the stages that passed running and reports `failed`.

A wheel built from a source checkout before its release carries the version of the last release, so `pip install --upgrade` over that release keeps the old code. Test such a wheel with `pip install --force-reinstall --no-deps <wheel>`.

### Commands removed since 0.13.0

These commands of the 0.13.0 procedures are gone. Each runs as a stage of `narwhal deploy run`, or as the command in the right column:

| 0.13.0 command | Replacement |
| --- | --- |
| `tools/deployment/discover_deployment.py --out <dir>` | `narwhal deploy discover --out <dir>`, or the `discover` stage |
| `tools/deployment/deploy_hosts.py plan` | `narwhal deploy plan` |
| `tools/deployment/deploy_hosts.py check-access` | `narwhal deploy access`, or the `access` stage |
| `tools/deployment/deploy_hosts.py prepare --out <dir>` and `tools/deployment/prepare_host_env.py --role router` or `--role engine` | The `roles` stage, which writes each host's role files from the configuration `discover` generates |
| `tools/deployment/deploy_hosts.py install` | The `images` stage. Each host runs the release's `narwhal-host` image and holds no checkout |
| `tools/deployment/deploy_hosts.py shell --role <role>` | `narwhal deploy shell --role <role>`. Add `--run` for a shell with the role environment loaded |
| `tools/deployment/deploy_hosts.py tunnel` | `narwhal deploy tunnel --role <role> --forward <local port>:<remote port>` |
| `tools/deployment/fabric_budget.py calculate`, `compare`, `link`, `record-edge` and `reuse-edge` | `narwhal deploy fabric --groups <file>`, or the `fabric-budget` and `fabric-edge` stages |
| `tools/deployment/fabric_budget.py measure-transfer` | `narwhal deploy transfer-measure`, or the `transfer-measure` stage |
| `narwhal-engine cache-registration --run <ENGINE_RUN>` with `--startup-log` or `--runtime-layout` | `python -m narwhal.deployment.attestation_contract.cli capture --run <ENGINE_RUN>`, which writes `cache-registration.json` from the live engine. The `attest-capture` stage runs it |
| `narwhal-engine handshake-policy --run <ENGINE_RUN>` | The same `capture`, which writes `handshake-policy.json` |
| `python -m narwhal.deployment.attestation_contract.cli capture-connector`, `native-capture`, `capture-model-dimensions` and `generate --startup-log` | The same `capture`, which runs every capture of the engine and writes its document. `--representative-layout` replaces the comparison with the representative's layout |
| `python -m tools.observability.start.cli` | `make observe`, `python -m narwhal.observability.stack.start.cli`, or the `monitoring` stage |
| `docker compose -f tools/observability/compose.yml ps` or `logs` | `docker compose -p narwhal-observability-<fleet name> ps`, and `docker logs` of a container such as `narwhal-observability-<fleet name>-prometheus-1` |

## Renaming `spec.images.fabric`

A cluster fleet written for a pre-release build of this release names the fabric Jobs' image in `spec.images.fabric`. Rename it to `spec.images.host` before you upgrade the charts, or delete it to run the narwhal chart's `images.host`, the default of `spec.images.host`. The upgraded CRD has no `spec.images.fabric`. The API server drops it from a fleet it already stores, so that fleet's fabric Jobs run the chart's image. The API server refuses a fleet file that sets it under strict field validation, which `kubectl apply` uses by default.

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

A router rejects a handoff whose `schema_version` differs from its own, whether older or newer. A standby that polls such a handoff from the primary logs `refused the primary's handoff: incompatible handoff version: ...` once, reports `no fresh handoff: incompatible handoff version: ...` from `/ready` and `/narwhal/state`, and cannot take over. On a lease file it does not serve even after the primary stops and frees the lease. A standby there never [starts the pair cold](../cli/Serve.md#standby-takeover-and-lease-fencing), because over NFS two routers can both miss the other's claim. A router started with `--resume` fails at startup on a saved handoff of another version. The upgrade therefore needs a maintenance window, and no router serves from step 1 until the first router is ready in step 3.

1. Stop ingress, then stop both routers gracefully, so the primary releases the lease. After a `SIGKILL`, wait `--lease-ttl` seconds for the lease to expire.
2. Install the same deployment set on both hosts. Set `recovery.resume: false` and drop `--resume`, since neither router can resume from the other release's handoff. A standby ignores an old handoff at its state path and logs `ignoring the saved handoff`.
3. Start the first router as [Starting a router pair](01-Start-Routers.md#starting-a-router-pair) shows, without `--standby-of`, and wait for its `/ready` to return HTTP 200. It claims the free lease and serves its configured engine set. With `--first-start-primary` instead, it starts as a standby until the lease expires for longer than `--standby-max-handoff-age`, 30 seconds by default. It then starts as the primary.
4. Start the second router with `--standby-of` set to the first, and wait for its `/ready` to return HTTP 503 with reason `shadowing`.
5. Confirm that the first router holds the lease and is the only backend returning HTTP 200 from `/ready`, then restore ingress.

## Upgrading to model file digests

These steps upgrade a fleet deployed by hand. On a fleet that `narwhal deploy` runs, the run with the new release prepares, attests and profiles every engine again and restarts both routers. Each engine's attested `launch` evidence carries `model_tree_sha256`, the digest of every model file it reads. An engine prepared by an earlier release attests none. The router refuses a joining or readmitted engine whose model files differ from those of the members. It counts a member that attests no `model_tree_sha256` as different, so a re-prepared engine cannot rejoin a fleet whose other members run the earlier release. Upgrade the router hosts and every engine in one maintenance window:

1. Stop ingress.
2. Archive the generated `config/` files and [run discovery](../deploy/01-Discover.md#running-discovery-and-access-checks) into a new output directory with the new release. Engine export requires `spec.engines.model.treeSha256`, which discovery checks against every engine's checkpoint.
3. Stop every engine and its attestation sidecar, and [pull the release's images](../deploy/02-Install.md#pulling-the-release-images) on every host. The new release refuses a launch directory prepared by the earlier release.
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
