---
description: Every environment variable that a Narwhal command or process reads, with its reader, its default and the fleet field that sets it.
type: reference
---

# Environment variables

The Narwhal commands and processes read the environment variables listed here. `narwhal deploy` sets most `NARWHAL_` variables from the fleet file, and the operator sets only the few in the first section. For the fleet fields, see [NarwhalFleet](narwhalfleet.md). For the launch inputs of `spec.engines.launch`, which have the same form, see [Engine launch settings](engine-launch.md).

## Variables that the operator sets

| Variable | Read by | Default | Meaning |
| --- | --- | --- | --- |
| `NARWHAL_ROUTER_TOKEN` | `narwhal-serve`, `narwhal-witness` | None. Required | Router control token: at least 64 hexadecimal digits or 43 base64url characters. |
| `NARWHAL_ROUTER_TOKEN` | `narwhal fleet` on SSH hosts | None | Control token for the request, when no fleet file sets one. Every action requires one. |
| `NARWHAL_ROUTER_TOKEN` | `narwhal diagnostics collect`, the monitoring stack command, and `narwhal-check` and `narwhal-profile` with `--router-url` | None. Required | Control token that the command sends to the router's read routes. The monitoring stack command stages it for Prometheus. |
| `NARWHAL_ROUTER_TOKEN` | `narwhal deploy --target local` | A token the command writes to `router-token` in the run directory | Control token of the local router. |
| `NARWHAL_ENGINE_API_KEY` | `narwhal deploy --target local` | Unset | Engine API key of a local fleet whose fleet file sets no key variable. |
| `NARWHAL_TOOL_METRICS_URL` | `narwhal-check`, `narwhal-profile` | Unset: no listener | Default of `--metrics-url`, as `http://host:port`. The monitoring stack command reads the same variable for its scrape target. |
| `NARWHAL_KUBECTL` | `narwhal deploy` and `narwhal fleet` with `--target kubernetes` | `kubectl` | Path of the `kubectl` program. |
| `NARWHAL_KUBERNETES_CONTEXT` | `narwhal deploy` and `narwhal fleet` with `--target kubernetes` | Unset: the current context | Context in which `kubectl` runs. |
| `NARWHAL_KUBERNETES_STATE_CLAIM` | `narwhal deploy` with `--target kubernetes` | `narwhal-state` | Name of the claim of the state volume, used when the workstation validates a fleet file. |
| `NARWHAL_STAGE_CLEANUP_GRACE_SECONDS` | `narwhal deploy`, `narwhal-engine` | `10` | Seconds between SIGTERM and SIGKILL when a stage command is stopped. |
| `NARWHAL_STAGE_KILL_GRACE_SECONDS` | `narwhal deploy`, `narwhal-engine` | `5` | Time to wait after SIGKILL, in seconds. |
| `NARWHAL_STAGE_TIMEOUT_SECONDS` | `narwhal-engine` | `300` | Default timeout of each command that `narwhal-engine` runs, in seconds. `narwhal deploy` sets it from `spec.timeouts.defaultSeconds`. |
| `NARWHAL_STAGE_<STAGE>_TIMEOUT_SECONDS` | `narwhal-engine` | `NARWHAL_STAGE_TIMEOUT_SECONDS` | Timeout of one stage, in seconds. `<STAGE>` is the stage name in upper case with each other character replaced by `_`. `narwhal deploy` sets it from `spec.timeouts.stages`. |
| `NARWHAL_DOCKER_RECONCILE_SECONDS` | `narwhal-engine` | `30` | Time budget in seconds for reporting and removing the containers of a launch directory. |
| `NARWHAL_SUPERVISOR_CONTAINER` | `narwhal-serve`, `narwhal-attest` | Unset: no restart count | Name of the Docker container that runs the process. The process reads the restart count of that container. `narwhal deploy` sets it in the containers that it starts. |
| `NARWHAL_FLEET` | The router application, when it is created without a configuration | None. Required in that case | Path of the router fleet file. `narwhal-serve` reads `--fleet` instead. |

Each duration must be a finite number above zero.

For the SSH and Kubernetes targets, `narwhal deploy` removes every other inherited `NARWHAL_` variable from the environment of its stages and sets the values from the fleet file. It keeps `NARWHAL_KUBECTL`, `NARWHAL_KUBERNETES_CONTEXT`, `NARWHAL_KUBERNETES_STATE_CLAIM`, `NARWHAL_STAGE_CLEANUP_GRACE_SECONDS` and `NARWHAL_STAGE_KILL_GRACE_SECONDS`.

<a id="variables-that-a-setting-names"></a>

### Variables referenced by a setting

Some settings accept the name of an environment variable, and the command reads the value from that variable:

| Setting | Read by | Meaning |
| --- | --- | --- |
| `engine.engine_api_key_env` of the [router fleet file](router-fleet-file.md) | `narwhal-serve` | Engine API key that the router sends to the engines. The router fails to start when the variable is unset, or when the key equals the control token. |
| `${VARIABLE}` in `engines[].url` or `engines[].attestation_url` of the router fleet file | Every command that loads the file | Endpoint of the engine. The reference must be the whole value. The load fails when the variable is unset or empty, or contains another reference. |
| `--engine-key-env` | `narwhal-attest` | Engine API key that the sidecar sends to its engine. |
| `--model-token-env` | `narwhal deploy init` and `narwhal deploy run` | Token of a private `hf://` or `s3://` checkpoint source. |
| `--api-key-env` | `python -m narwhal.deployment.load_trial` | Bearer token of the trial requests. |
| `--router-token-env` | `python -m narwhal.deployment.load_trial` | Router control token for the requests to `/narwhal/state`. |

### Monitoring stack

`python -m narwhal.observability.stack.start.cli` reads these variables. For the command, see [Module commands](../cli/modules.md). On SSH hosts, `narwhal deploy` sets `NARWHAL_FLEET_NAME`, `NARWHAL_ALERTMANAGER_URL`, `NARWHAL_PROMETHEUS_LISTEN_ADDRESS` and `NARWHAL_GRAFANA_BIND_ADDRESS` from `spec.ssh.monitoring`, and passes the router, sidecar and witness URLs and the engine GPUs as options. See [SSH target](#ssh-target).

| Variable | Default | Meaning |
| --- | --- | --- |
| `NARWHAL_ROUTER_URL` | None. Required without `--router-url` | Router origins that Prometheus scrapes, with commas between the origins of a pair. |
| `NARWHAL_TARGETS_URL` | The router | Default of `--targets-url`. A router pair requires it. |
| `NARWHAL_SIDECAR_URLS` | Unset | Attestation sidecar origins that Prometheus scrapes, with commas between them. |
| `NARWHAL_WITNESS_URL` | Unset | Default of `--witness-url`. |
| `NARWHAL_FLEET_NAME` | `default` | Default of `--fleet-name`. |
| `NARWHAL_ALERTMANAGER_URL` | Unset | Default of `--alertmanager-url`. |
| `NARWHAL_PROMETHEUS_LISTEN_ADDRESS` | `127.0.0.1:9090` | Listen address of Prometheus. |
| `NARWHAL_GRAFANA_BIND_ADDRESS` | `127.0.0.1` | Bind address of Grafana, without a port. |
| `NARWHAL_TOOL_METRICS_URL` | Unset | Metrics listener of a Narwhal tool, added as a scrape target. |
| `NARWHAL_ENGINE_GPUS` | Unset | Default of `--engine-gpu`: engine GPUs that Prometheus scrapes from the NVIDIA Data Center GPU Manager (DCGM) exporter on their hosts, as `IID=UUID@ORIGIN` with commas between them. IID is the engine ID, such as `n1`, UUID the GPU UUID that `nvidia-smi -L` prints, and ORIGIN the exporter's `http://HOST:PORT`. |

The command sets `NARWHAL_PROMETHEUS_URL`, `NARWHAL_GRAFANA_URL`, `NARWHAL_GRAFANA_ANONYMOUS`, `NARWHAL_RENDERER_ADDRESS`, `NARWHAL_RENDERER_TOKEN` and `NARWHAL_PROMETHEUS_CONFIG_DIGEST` for the Compose file of the stack.

## Engine role environment

`narwhal-engine inspect-host` and `narwhal-engine prepare` read the settings of one engine from the environment. `narwhal deploy` writes these variables for each engine from the fleet file. To change one that a fleet field sets, edit the field listed in [Variables that the fleet file sets](#variables-that-the-fleet-file-sets). An operator who runs `narwhal-engine` manually sets them, as in [Running a router with existing engines](../../deploy/manual.md). `<n>` is the number of the engine role `engine-<n>`.

| Variable | Required | Meaning |
| --- | --- | --- |
| `NARWHAL_ENGINE_LAUNCH_CONFIG` | Yes | Path of the [launch record](engine-launch.md#launch-record-of-one-engine) of the engine. |
| `NARWHAL_ENGINE_IMAGE` | Container and Kubernetes plans | Engine image. A container plan accepts an image ID or a registry digest. A Kubernetes plan accepts a registry digest. |
| `NARWHAL_ENGINE_MODEL_NAME` | Yes | Served model name. |
| `NARWHAL_ENGINE_PORT` | Yes | TCP port of the engine. |
| `NARWHAL_ATTEST_PORT` | Yes | TCP port of the attestation sidecar. |
| `NARWHAL_KV_SIDE_CHANNEL_PORT` | Yes | TCP port of the KV side channel. The three ports are distinct. |
| `NARWHAL_NCCL_PORT` | SGLang engines | Port passed to SGLang as `--nccl-port`, where the engine's processes meet to set up NCCL. It differs from the engine's other ports. A `--nccl-port` in the engine arguments takes its place. |
| `NARWHAL_UCX_TCP_PORT_RANGE` | Yes | Value of `UCX_TCP_PORT_RANGE` of the engine. |
| `NARWHAL_NODE_<n>_URL` | Yes | Engine URL. It is an `http` URL whose port is `NARWHAL_ENGINE_PORT`. |
| `NARWHAL_NODE_<n>_IP` | `inspect-host`, container and native plans | Address of the engine on the transfer fabric. `inspect-host` requires an IP address. |
| `NARWHAL_NODE_<n>_ATTESTATION_URL` | `inspect-host` and Kubernetes plans | URL of the attestation route of the sidecar. A Kubernetes plan requires the path `/v1/attestation` and the port `NARWHAL_ATTEST_PORT`. |
| `NARWHAL_MODEL_DIR` | Yes | Model directory. |
| `NARWHAL_MODEL_CONFIG_SHA256` | Yes | SHA-256 of `config.json` in the model directory. |
| `NARWHAL_MODEL_TREE_SHA256` | No | Digest that the files of the model directory must have. |
| `NARWHAL_MODEL_PATH` | No | Model file. For a container plan it is a regular file in `NARWHAL_MODEL_DIR`. |
| `NARWHAL_MODEL_SHA256` | With `NARWHAL_MODEL_PATH` in a container plan | SHA-256 of the model file. |
| `NARWHAL_MODEL_REVISION` | Native plans | Model revision: a 40-character commit or `sha256:` and 64 hexadecimal digits. |
| `NARWHAL_DEPLOYMENT_REVISION` | Yes | Revision recorded in the plan. |
| `NARWHAL_ENGINE_API_KEY` | No | Engine API key. A Kubernetes plan refuses it and reads the key from the Secret in `NARWHAL_KUBERNETES_API_KEY_SECRET`. |
| `NARWHAL_CACHE_CAPTURE_HOOK`, `NARWHAL_CACHE_CAPTURE_HOOK_SHA256` | vLLM and TensorRT-LLM | Path and SHA-256 of the cache capture hook. |
| `NARWHAL_FABRIC_INTERFACE`, `NARWHAL_RUN_DIR` | `inspect-host` | Fabric interface and run directory that the inspection checks. |

For an SGLang engine, `narwhal deploy` also sets `NARWHAL_TRANSFER_MEASURE_TOOL` and `NARWHAL_TRANSFER_MEASURE_SHA256`, the path and SHA-256 of the transfer measurement tool. The `transfer-measure` stage checks the digest before it runs the tool, and the tool reads the engine API key from `NARWHAL_ENGINE_API_KEY`.

`narwhal-engine prepare --backend kubernetes` also reads these variables. For the fleet fields behind the GPU resource, the remote direct memory access (RDMA) resource, the model volume, the API key Secret and the RuntimeClass, see [Kubernetes target](#kubernetes-target). The other variables have no fleet field.

| Variable | Default | Meaning |
| --- | --- | --- |
| `NARWHAL_KUBERNETES_GPU_RESOURCE` | None. Required | Extended resource name of the GPUs. |
| `NARWHAL_KUBERNETES_RDMA_RESOURCE` | None. Required for `ucx_rdma` | Extended resource name of the RDMA devices. It differs from the GPU resource. |
| `NARWHAL_KUBERNETES_MODEL_VOLUME` | None. Required | Volume source of the model, as JSON. |
| `NARWHAL_KUBERNETES_SERVICE_ACCOUNT` | None. Required | Service account with which the attestation sidecar reads its pod. |
| `NARWHAL_KUBERNETES_SIDECAR_IMAGE` | None. Required | Registry digest of the Narwhal image the sidecar runs. |
| `NARWHAL_KUBERNETES_API_KEY_SECRET` | Unset | Secret with the engine API key, as `<secret name>/<key>`. |
| `NARWHAL_KUBERNETES_RUNTIME_CLASS` | Unset | RuntimeClass of the engine pod. |
| `NARWHAL_KUBERNETES_RUN_AS_USER`, `NARWHAL_KUBERNETES_RUN_AS_GROUP` | `10001` | Non-root user and group IDs of the Narwhal containers. |
| `NARWHAL_KUBERNETES_SIDECAR_USER` | `10002` | Non-root user ID of the attestation sidecar. It differs from the run-as user and from `10001`. |

## Variables that the fleet file sets

`narwhal deploy` builds the environment of its stages from the fleet file. To change one of these variables, edit the field in this table. An error message that mentions a variable refers to the same field. The `discover` stage writes the values that it derives to `deployment.env` in the `--config` directory. `<n>` is the engine number, counted from 1.

| Variable | Fleet field |
| --- | --- |
| `NARWHAL_ROUTER_TOKEN` | `routerToken` in the secrets file. On Kubernetes, `spec.controlTokenSecret` |
| `NARWHAL_ENGINE_KEY` | `engineKey` in the secrets file. On Kubernetes, `spec.engines.apiKeySecret` |
| `NARWHAL_ENGINE_IMAGE` | `spec.engines.image` |
| `NARWHAL_ENGINE_MODEL_NAME` | `spec.engines.model.name` |
| `NARWHAL_MODEL_TREE_SHA256` | `spec.engines.model.treeSha256` |
| `NARWHAL_MODEL_PATH` | `spec.engines.model.file`, below `spec.ssh.modelDir` or the model volume |
| `NARWHAL_MODEL_SHA256` | `spec.engines.model.fileSha256` |
| `NARWHAL_MODEL_SOURCE` | `spec.engines.model.fetch.source` |
| `NARWHAL_MODEL_SOURCE_REVISION` | `spec.engines.model.fetch.revision` |
| `NARWHAL_MODEL_SOURCE_ENDPOINT` | `spec.engines.model.fetch.endpoint` |
| `NARWHAL_MODEL_SOURCE_REGION` | `spec.engines.model.fetch.region` |
| `NARWHAL_ENGINE_PORT`, `NARWHAL_NODE_<n>_ENGINE_PORT` | `spec.engines.ports.engine`, `spec.engines.nodes[<n-1>].ports.engine` |
| `NARWHAL_ATTEST_PORT`, `NARWHAL_NODE_<n>_ATTEST_PORT` | `spec.engines.ports.attestation`, `spec.engines.nodes[<n-1>].ports.attestation` |
| `NARWHAL_KV_SIDE_CHANNEL_PORT`, `NARWHAL_NODE_<n>_KV_SIDE_CHANNEL_PORT` | `spec.engines.ports.sideChannel`, `spec.engines.nodes[<n-1>].ports.sideChannel` |
| `NARWHAL_NCCL_PORT`, `NARWHAL_NODE_<n>_NCCL_PORT` | `spec.engines.ports.nccl`, `spec.engines.nodes[<n-1>].ports.nccl` |
| `NARWHAL_UCX_TCP_PORT_RANGE`, `NARWHAL_NODE_<n>_UCX_TCP_PORT_RANGE` | `spec.engines.ports.ucxTcpPortRange`, `spec.engines.nodes[<n-1>].ports.ucxTcpPortRange` |
| `NARWHAL_FABRIC_INTERFACE`, `NARWHAL_NODE_<n>_FABRIC_INTERFACE` | `spec.engines.fabricInterface`, `spec.engines.nodes[<n-1>].fabricInterface` |
| `NARWHAL_RDMA_GID_INDEX`, `NARWHAL_NODE_<n>_RDMA_GID_INDEX` | `spec.engines.rdma.gidIndex`, `spec.engines.nodes[<n-1>].rdma.gidIndex` |
| `NARWHAL_RDMA_ROCE_MODE`, `NARWHAL_NODE_<n>_RDMA_ROCE_MODE` | `spec.engines.rdma.roceMode`, `spec.engines.nodes[<n-1>].rdma.roceMode` |
| `NARWHAL_GPUS_PER_ENGINE` | `spec.engines.gpusPerEngine` |
| `NARWHAL_TTFT_S` | `spec.slo.ttftS` |
| `NARWHAL_TPOT_S` | `spec.slo.tpotS` |
| `NARWHAL_ROUTER_OVERHEAD_S` | `spec.slo.routerOverheadS` |
| `NARWHAL_FIRST_TOKEN_MARGIN_S` | `spec.firstTokenMarginS` |
| `NARWHAL_FLEET_SETTINGS` | `spec.controller`, `spec.serving` and `spec.recovery`, as one JSON object |
| `NARWHAL_MEDIA_DOMAINS` | `spec.serving.mediaDomains`, as a JSON array |
| `NARWHAL_PROFILE_LIMITS` | `spec.profiles`, as one JSON object |
| `NARWHAL_PROFILE_PREFILL_ON_DECODE` | `spec.serving.prefillOnDecode`, set to `true` only when the field is `true` |
| `NARWHAL_PROFILE_PREFILL_LENS` | `spec.profiling.prefillLens` |
| `NARWHAL_PROFILE_DECODE_INPUT_LENS` | `spec.profiling.decodeInputLens` |
| `NARWHAL_PROFILE_DECODE_CONCURRENCY` | `spec.profiling.decodeConcurrency` |
| `NARWHAL_PROFILE_WARMUP_REQUESTS` | `spec.profiling.warmupRequests` |
| `NARWHAL_PROFILE_DECODE_REPEATS` | `spec.profiling.decodeRepeats` |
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
| A launch input, such as `NARWHAL_ENGINE_BACKEND` or `NARWHAL_NODE_<n>_GPU_IDS` | The `spec.engines.launch` entry of that name |

When the fleet sets no port for an engine, `narwhal deploy` assigns engine `<n>` the engine port `8000 + n`, the attestation port `9000 + n`, the side channel port `5600 + n`, the NCCL port `5700 + n` and a UCX TCP port range of 100 ports that starts at `20000 + 100 × (n - 1)`. Only SGLang engines use the NCCL port.

### SSH target

| Variable | Fleet field |
| --- | --- |
| `NARWHAL_SSH_KNOWN_HOSTS` | `spec.ssh.knownHosts` |
| `NARWHAL_SSH_JUMP` | `spec.ssh.jump` |
| `NARWHAL_SSH_HOST_NAMES` | `spec.ssh.hosts[].name` |
| `NARWHAL_NODE_<n>_SSH` | `spec.ssh.hosts[].destination` of the host in `spec.engines.nodes[<n-1>].node` |
| `NARWHAL_ROUTER_SSH`, `NARWHAL_ROUTER_URL` | `spec.ssh.router.host`, `spec.ssh.router.url` |
| `NARWHAL_STANDBY_ROUTER_SSH`, `NARWHAL_STANDBY_ROUTER_URL` | `spec.ssh.standby.host`, `spec.ssh.standby.url` |
| `NARWHAL_LOAD_BALANCER_SSH`, `NARWHAL_LOAD_BALANCER_URL` | `spec.ssh.loadBalancer.host`, `spec.ssh.loadBalancer.url` |
| `NARWHAL_LOAD_BALANCER_TLS_URL`, `NARWHAL_LOAD_BALANCER_TLS_BIND`, `NARWHAL_LOAD_BALANCER_TLS_CERTIFICATE` | `spec.ssh.loadBalancer.tls.url`, `spec.ssh.loadBalancer.tls.bind`, `spec.ssh.loadBalancer.tls.certificate` |
| `NARWHAL_WITNESS_SSH` | `spec.ssh.lease.witnessHost` |
| `NARWHAL_WITNESS_URL` | The address of `spec.ssh.lease.witnessHost`, at port 8470 |
| `NARWHAL_NODE_<n>_SSH_PASSWORD`, `NARWHAL_ROUTER_SSH_PASSWORD`, `NARWHAL_STANDBY_ROUTER_SSH_PASSWORD`, `NARWHAL_LOAD_BALANCER_SSH_PASSWORD`, `NARWHAL_WITNESS_SSH_PASSWORD` | `sshPasswords.<host>` in the secrets file |
| `NARWHAL_ATTESTATION_KEY` | `attestationKey` in the secrets file |
| `NARWHAL_MODEL_DIR`, `NARWHAL_NODE_<n>_MODEL_DIR` | `spec.ssh.modelDir`, `spec.ssh.engines[engine=<n>].modelDir` |
| `NARWHAL_NODE_<n>_MODEL_PATH` | `spec.engines.model.file`, below `spec.ssh.engines[engine=<n>].modelDir` when that differs from `spec.ssh.modelDir` |
| `NARWHAL_MODEL_SOURCE_TOKEN_ENV`, `FLEET_MODEL_TOKEN` | `modelToken` in the secrets file. `NARWHAL_MODEL_SOURCE_TOKEN_ENV` is set to the name `FLEET_MODEL_TOKEN`, and `FLEET_MODEL_TOKEN` is set to the token |
| `NARWHAL_RUN_DIR`, `NARWHAL_NODE_<n>_RUN_DIR` | `spec.ssh.runDir`, `spec.ssh.engines[engine=<n>].runDir` |
| `NARWHAL_NODE_<n>_IP` | `spec.ssh.engines[engine=<n>].address` |
| `NARWHAL_NODE_<n>_URL` | `spec.ssh.engines[engine=<n>].url` |
| `NARWHAL_NODE_<n>_ATTESTATION_URL` | `spec.ssh.engines[engine=<n>].attestationUrl` |
| `NARWHAL_MODEL_SOURCE_CACHE` | `spec.ssh.modelCache` |
| `NARWHAL_HAPROXY_IMAGE` | `spec.images.haproxy` |
| `NARWHAL_RELEASE_VERSION` | `spec.release.version` |
| `NARWHAL_RELEASE_MANIFEST_SHA256` | `spec.release.manifestSha256` |
| `NARWHAL_FLEET_NAME` | `spec.ssh.monitoring.fleetName` |
| `NARWHAL_ALERTMANAGER_URL` | `spec.ssh.monitoring.alertmanagerUrl` |
| `NARWHAL_GRAFANA_BIND_ADDRESS` | `spec.ssh.monitoring.grafanaBindAddress` |
| `NARWHAL_PROMETHEUS_LISTEN_ADDRESS` | `spec.ssh.monitoring.prometheusListenAddress` |
| `NARWHAL_TARGETS_URL` | `spec.ssh.monitoring.targetsUrl` |
| `NARWHAL_GPU_EXPORTER_PORT` | `spec.ssh.monitoring.gpuExporterPort` |
| `NARWHAL_HOSTS` | `hosts.local.json` in the `--config` directory |
| `NARWHAL_FLEET` | `fleet.json` in the `--config` directory |
| `NARWHAL_LAUNCH_CONFIG` | `engine-launch.local.json` in the `--config` directory |

### Kubernetes target

| Variable | Fleet field |
| --- | --- |
| `NARWHAL_KUBERNETES_NAMESPACE` | `metadata.namespace` |
| `NARWHAL_KUBERNETES_FLEET_UID` | `metadata.uid` |
| `NARWHAL_KUBERNETES_STATE_CLAIM` | No fleet field. The workstation variable of the same name, or `narwhal-state` |
| `NARWHAL_NODE_<n>_KUBERNETES_NODE` | `spec.engines.nodes[<n-1>].node` |
| `NARWHAL_KUBERNETES_NODE_COUNT` | `spec.engines.nodeCount` |
| `NARWHAL_KUBERNETES_NODE_SELECTOR` | `spec.engines.nodeSelector` |
| `NARWHAL_KUBERNETES_TOLERATIONS` | `spec.engines.tolerations` |
| `NARWHAL_KUBERNETES_MODEL_VOLUME` | `spec.engines.modelVolume` |
| `NARWHAL_KUBERNETES_GPU_RESOURCE` | `spec.engines.resources.gpu` |
| `NARWHAL_KUBERNETES_RDMA_RESOURCE` | `spec.engines.resources.rdma` |
| `NARWHAL_KUBERNETES_RUNTIME_CLASS` | `spec.engines.resources.runtimeClassName` |
| `NARWHAL_KUBERNETES_API_KEY_SECRET` | `spec.engines.apiKeySecret` |
| `NARWHAL_KUBERNETES_CONTROL_TOKEN_SECRET` | `spec.controlTokenSecret` |
| `NARWHAL_KUBERNETES_MODEL_TOKEN_SECRET` | `spec.engines.model.fetch.tokenSecret` |
| `NARWHAL_KUBERNETES_HAPROXY_IMAGE` | `spec.images.haproxy` |
| `NARWHAL_KUBERNETES_FABRIC_IMAGE` | `spec.images.host` |
| `NARWHAL_KUBERNETES_ROUTERS` | `spec.routers` |
| `NARWHAL_KUBERNETES_HAPROXY` | `spec.haproxy` |

On Kubernetes, `NARWHAL_NODE_<n>_URL` and `NARWHAL_NODE_<n>_ATTESTATION_URL` name the Service host of engine `<n>` with its engine port and its attestation port.

## Variables that Narwhal sets in its own processes

Narwhal sets these variables in the containers, pods and engine processes that it starts. The operator does not set them.

| Variable | Set in | Meaning |
| --- | --- | --- |
| `NARWHAL_POD_IP` | Engine, sidecar and router pods | Pod address, from `status.podIP`. |
| `NARWHAL_POD_NAME` | Sidecar, router and controller pods | Pod name, from `metadata.name`. |
| `NARWHAL_POD_UID`, `NARWHAL_NODE_NAME` | Engine and sidecar pods | Pod UID and node name, from `metadata.uid` and `spec.nodeName`. |
| `NARWHAL_ROUTERS_DOMAIN` | Router pods | DNS domain under which a router finds its peer. |
| `NARWHAL_ROLE` | Engine pod containers | Engine role, from `metadata.name`. The container launcher checks its launch file against the SHA-256 pinned for this role. |
| `NARWHAL_EXPORT_ATTEMPTS`, `NARWHAL_EXPORT_AFTER`, `NARWHAL_EXPORT_CAPPED`, `NARWHAL_EXPORT_BYTES` | The Job that exports run files from the state volume | Attempts to export, the cursor to continue after, whether the export is capped (`1`) and the byte budget of the export log. |
| `NARWHAL_ENGINE_KEY` | Sidecar pods | Engine API key, from a file of the Secret in `spec.engines.apiKeySecret` that the container loads before the sidecar starts. |
| `NARWHAL_MODEL_TOKEN` | The Job that stages the checkpoint in the model volume | Token of the checkpoint source, from a file of its Secret. |
| `NARWHAL_GATE_KEEP` | Gate Jobs | Directory in which the gate keeps the files that it returns. |
| `NARWHAL_HOST_DEV` | The host container on an SSH host | Device number of `/dev` on the host. |
| `NARWHAL_CAPTURE_CACHE`, `NARWHAL_CACHE_PLAN`, `NARWHAL_CACHE_OUTPUT` | vLLM and TensorRT-LLM engine processes | Switch, plan path and output path of the cache capture hook. The hook runs when `NARWHAL_CAPTURE_CACHE` is `1`. |
| `NARWHAL_SGLANG_BOOTSTRAP_HOST`, `NARWHAL_SGLANG_BOOTSTRAP_PORT`, `NARWHAL_SGLANG_API_KEY` | SGLang engine processes | Bootstrap address and API key that the SGLang launcher reads. |
| `NARWHAL_TRTLLM_TRANSFER_HOST`, `NARWHAL_TRTLLM_TRANSFER_PORT`, `NARWHAL_TRTLLM_API_KEY` | TensorRT-LLM engine processes | KV transfer address and API key that the TensorRT-LLM launcher reads. |

## Other variables

| Variable | Read by | Meaning |
| --- | --- | --- |
| `KUBERNETES_SERVICE_HOST`, `KUBERNETES_SERVICE_PORT` | Narwhal processes in a pod | Address of the Kubernetes API server. |
| `LD_LIBRARY_PATH` | `narwhal deploy --target local` with a llama.cpp template | Library search path. The command puts the directory of the server binary in front of it. |
| `PATH`, `HOME`, `TERM`, `SSH_AUTH_SOCK`, `XDG_RUNTIME_DIR` | `narwhal deploy` on SSH hosts | The only variables of the shell that the SSH client receives. |
| Every variable whose name contains `KEY`, `TOKEN`, `PASSWORD`, `PASSWD`, `SECRET`, `CREDENTIAL` or `AUTHORIZATION`, in any case | `narwhal diagnostics collect` and every command with `--format json` | Value that the command redacts from the diagnostic bundle or the command result. |
