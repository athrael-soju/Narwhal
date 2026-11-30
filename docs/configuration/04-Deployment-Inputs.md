---
description: The fleet file's deployment inputs, the secrets file, generated artifacts, host inventory and SSH trust for a Narwhal fleet.
---

# Deployment inputs and SSH trust

## Deployment inputs and generated artifacts

`narwhal deploy` reads its inputs from one [NarwhalFleet](../deploy/NarwhalFleet.md) file, which `--fleet` names, and its secrets from the file that `spec.ssh.secretsFile` names. The [reference](../deploy/NarwhalFleet.md#fields) lists every field with its target and default; this page explains what the SSH target does with them. `plan` and `run` name the field of each input that is missing or malformed before they reach a host. [Writing the fleet file](../deploy/01-Discover.md#writing-the-fleet-file) shows how to start one.

`narwhal deploy` reads no `.env`. It refuses a `--fleet` that holds `NAME=value` lines, and `plan` and `run` refuse an environment that still sets a deployment variable, each naming the field that replaces the variable. [Moving from an .env to a fleet file](../operate/04-Upgrade-and-Validate.md#moving-from-an-env-to-a-fleet-file) maps every variable to its field.

The trust inputs pin what the deployment accepts. The commands that read them refuse to run without them:

| Field | Read by | Value |
| --- | --- | --- |
| `spec.ssh.knownHosts` | Every `narwhal deploy` subcommand that reaches a host | Known-hosts file with the verified key of every SSH destination, as in [Known-hosts handling](#known-hosts-handling) |
| `spec.engines.model.treeSha256` | The `model` stage, `narwhal deploy discover`, and `narwhal-engine prepare` through each engine's role environment | The checkpoint's `model_tree_sha256`, computed as in [Staging and identifying the checkpoint](../deploy/01-Discover.md#staging-and-identifying-the-checkpoint) or reported by the [`model` stage](../deploy/01-Discover.md#fetching-the-checkpoint). Every engine serves the same checkpoint |
| `spec.ssh.package.wheel` | `narwhal deploy package` | Path of the release wheel, `narwhal_inference-<major>.<minor>.<patch>-py3-none-any.whl`, that every host installs |
| `spec.ssh.package.wheelSha256` | `narwhal deploy package`, then `narwhal deploy install` on each host | SHA-256 of that wheel, 64 lowercase hex digits |
| `spec.ssh.package.requirements` | `narwhal deploy package`, then `pip` on each host | Hash-checking lock of the wheel's dependencies, as in [Dependency lock](#dependency-lock) |
| `spec.ssh.package.requirementsSha256` | `narwhal deploy package`, then `narwhal deploy install` on each host | SHA-256 of that lock |
| `spec.release.version`, `spec.release.manifestSha256` | `narwhal deploy plan` and `run` | Optional. The release whose [release manifest](../deploy/Kubernetes.md#the-release-manifest) the fleet deploys, and the SHA-256 of its `narwhal-release-manifest.json`. With them set, `plan` and `run` read the manifest from the release over HTTPS, or from `--release-manifest FILE`, refuse it unless both match, and default `spec.images.haproxy` to the manifest's HAProxy image. Without them, `plan` and `run` refuse `--release` and `--release-manifest` and print the two values to set |

Relative paths in the file are relative to the directory `narwhal deploy` runs in.

### The secrets file

The secrets file is YAML, at mode 0600 or 0400, a regular file the user owns. `narwhal deploy` refuses it otherwise, and refuses a key it does not know:

```yaml
routerToken: <64 hex digits>
engineKey: <engine API key>
modelToken: <model source access token>
sshPasswords:
  host-a: <SSH password of host-a>
```

| Key | Value |
| --- | --- |
| `routerToken` | Required. The router's [control token](../HTTP-API.md#control-token), at least 32 random bytes: 64 hex digits or 43 base64url characters. Generate it with `python -c 'import secrets; print(secrets.token_hex(32))'` |
| `engineKey` | Optional engine API key, which every engine requires of its callers and discovery names in `engine.engine_api_key_env` |
| `modelToken` | Optional access token of a private [model source](#model-fetch-inputs) |
| `sshPasswords` | Optional SSH password of each host, by its name in `spec.ssh.hosts`. Without one, the host's connection uses a key or the SSH agent |

The control token is a credential, and `plan` refuses one equal to `engineKey`, which every engine holds. It reaches only the router role files, `.env.router` and `.env.standby-router` at mode 0600, which the routers and the readmission in `router-start` read. The run record holds only its HMAC under the run's salt, as part of the `discovery` input, so changing the token reruns `discover` and every stage after it, as changing `engineKey` does. A Kubernetes fleet takes the token and the engine key from Secrets instead, `spec.controlTokenSecret` and `spec.engines.apiKeySecret`.

`spec.ssh.jump` is optional. It names the one jump host, an alias or `user@host`, through which every connection reaches its destination, as in [Jump host](#jump-host).

### Hosts and roles

| Field | Value |
| --- | --- |
| `spec.ssh.hosts` | Each host's `name` and SSH `destination`: an alias, `user@host`, or `ssh://user@host:port` for a port other than 22. Each host must run an engine, a router, the load balancer or the lease witness |
| `spec.engines.nodes[].node` | Optional. The host each engine runs on, by name. Engines that name one host share it. Without it, `discover` places the engines on every host of `spec.ssh.hosts`, as [Engine topology](#engine-topology) describes |
| `spec.ssh.router.host` | Optional host of the primary router. It defaults to engine 1's host |
| `spec.ssh.standby.host`, `spec.ssh.loadBalancer.host`, `spec.ssh.lease.witnessHost` | The hosts of the [router pair](#router-pair)'s standby, load balancer and lease witness |

[Host inventory and SSH trust](#host-inventory-and-ssh-trust) describes the inventory that discovery builds from them.

### Engine and discovery inputs

Discovery reads these, and each engine's role environment carries the engine values. A field of `spec.engines` holds for every engine; the same field in an engine's entry of `spec.engines.nodes`, or of `spec.ssh.engines` for the host paths and addresses, sets it for that engine alone.

| Field | Value |
| --- | --- |
| `spec.engines.image` | The engine image, pinned by image ID or registry digest |
| `spec.engines.model.name` | The served model name |
| `spec.ssh.modelDir` | The checkpoint directory on each engine host, which the engine mounts read-only at `/model` |
| `spec.engines.model.file`, `spec.engines.model.fileSha256` | For a [GGUF model](../deploy/01-Discover.md#staging-a-gguf-model-on-vllm), the `.gguf` file below the model directory, and an optional SHA-256 that discovery checks it against |
| `spec.ssh.runDir` | An existing directory on each engine host |
| `spec.engines.fabricInterface` | Optional. The interface that carries KV, whose global address gives the engine and attestation URLs. Without it, `discover` derives each engine's |
| `spec.engines.ports.engine`, `spec.engines.ports.attestation` | The engine's HTTP port and its attestation sidecar's port |
| `spec.engines.ports.sideChannel` | The vLLM NIXL side channel, SGLang bootstrap server or TensorRT-LLM transfer port |
| `spec.engines.ports.ucxTcpPortRange` | `LOW-HIGH`, the ports UCX TCP listeners take |
| `spec.ssh.engines[].address`, `url`, `attestationUrl` | Optional overrides of one engine's fabric address and service URLs, as [Writing the fleet file](../deploy/01-Discover.md#writing-the-fleet-file) lists |
| `spec.engines.launch` | The optional launch policy, one entry each for `NARWHAL_ENGINE_BACKEND`, `NARWHAL_ENGINE_CONNECTOR`, `NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB`, `NARWHAL_GPU_IDS`, `NARWHAL_TENSOR_PARALLEL_SIZE`, `NARWHAL_MODEL_DTYPE`, `NARWHAL_BLOCK_SIZE`, `NARWHAL_CONTEXT_LENGTH`, `NARWHAL_MAX_SEQUENCES`, `NARWHAL_PREFIX_CACHING`, `NARWHAL_KV_EVENTS`, `NARWHAL_TOKENIZER`, `NARWHAL_LANGUAGE_MODEL_ONLY`, `NARWHAL_ENGINE_ARGS`, `NARWHAL_ENGINE_ENV`, `NARWHAL_TRANSFER_TRANSPORT`, `NARWHAL_TRANSFER_NET_DEVICES`, `NARWHAL_TRANSFER_DEVICES`, `NARWHAL_GGUF_PLUGIN_PYTHON_SHA256` and `NARWHAL_GGUF_PLUGIN_EXTENSION_SHA256`, each also as `NARWHAL_NODE_<n>_<name>` for engine `<n>`, as [Confirming the launch policy](../deploy/01-Discover.md#confirming-the-launch-policy) lists |
| `spec.slo.ttftS`, `spec.slo.tpotS` | Optional. The fleet's initial latency targets, which `fleet-limits` later sets as the SLO |

Engine `n` without ports of its own or shared takes engine port `8000+n`, attestation port `9000+n`, side-channel port `5600+n` and the UCX TCP ports from `20000+100(n-1)`.

### Engine topology

`discover` derives the fleet's engine topology from the inventory on every run: on SSH hosts from a read-only inspection of each engine host, and on Kubernetes from the Ready, schedulable nodes that offer `spec.engines.resources.gpu` and the interface probe Job it runs on each. A value the fleet sets takes precedence over the derived one, whether `spec.engines.nodes[]`, a field of `spec.engines` that every engine shares, or a `NARWHAL_NODE_<n>_<name>` or `NARWHAL_<name>` entry of `spec.engines.launch`. So leave these out unless a derived value is wrong.

| Value | Derived as |
| --- | --- |
| The engines and their hosts or nodes | Each machine runs the fewest engines that give the fleet two. On Kubernetes it runs the fewest that keep two through the loss of any one node, where every node has a GPU for each. Engine `n` takes the `n`-th place in that order, the first engine of every machine before any second one. `spec.engines.nodes[]` places the engines instead |
| `NARWHAL_NODE_<n>_GPU_IDS` | An equal share of its machine's GPUs: the GPUs of the machine with the fewest per engine, divided evenly. On Kubernetes the device plugin picks which GPUs, and the count sets how many |
| The ports | The defaults above, by engine number across the fleet, whatever machine the engine runs on: engine 2 on a second host takes 8002, 9002, 5602 and 20100-20199 |
| `NARWHAL_TRANSFER_TRANSPORT` | `ucx_rdma` when the engines span machines that each have an ACTIVE HCA port with a verbs device, and on Kubernetes when the fleet names `spec.engines.resources.rdma`; `ucx_tcp` otherwise |
| `NARWHAL_NODE_<n>_TRANSFER_NET_DEVICES`, `NARWHAL_NODE_<n>_TRANSFER_DEVICES` | Over `ucx_rdma`, the first ACTIVE HCA port with a verbs device on the engine's machine, preferring one whose interface has a global address, and that HCA's verbs device. When the fleet names the HCA port in `NARWHAL_TRANSFER_NET_DEVICES`, the verbs device, fabric interface, GID index and RoCE mode are that port's, and none of them is derived for a port the inspection does not list |
| `spec.engines.nodes[].fabricInterface` | Over `ucx_rdma`, the chosen HCA's interface, else the default route's, when it has one global address. On an interface with both an IPv4 and an IPv6 global address, the address of the default route's IP version, or the route's source address when it names one |
| `spec.engines.nodes[].rdma` | The GID index and RoCE mode of the chosen HCA port: `infiniband` and index 0 on an InfiniBand port, else `v2` and the RoCE v2 GID with the lowest index on the fabric interface. A value the fleet sets reruns only `fabric-edge`, which measures it in place of the one an earlier `discover` derived |
| The engine and attestation URLs on Kubernetes | The engine's headless Service name at its ports |

`discover` writes the topology, with the source of each derived value, to `topology.json` in its attempt directory, and records it without the sources as its `topology` product in the [run record](../telemetry/06-Deployment-Runs.md). A changed topology reruns every stage after `discover`; a change to a source alone, such as an unused HCA port going down, changes no product. Without `spec.engines.nodes`, every host of `spec.ssh.hosts` runs engines, so a host that should run only the lease witness needs the engines listed in `spec.engines.nodes`.

Discovery writes each engine's `NARWHAL_NODE_<n>_IP`, `NARWHAL_NODE_<n>_URL` and `NARWHAL_NODE_<n>_ATTESTATION_URL`, its observed image ID as `NARWHAL_NODE_<n>_ENGINE_IMAGE`, and its model digests as `NARWHAL_NODE_<n>_MODEL_CONFIG_SHA256` and `NARWHAL_NODE_<n>_MODEL_SHA256` to `deployment.env`, which `package` reads.

Discovery writes one private set of files per fleet at mode 0600. The subcommands run alone find them in the directory `--config` names, `config` by default; `run` keeps each stage's in its attempt:

| File                         | Default path                                           |
| ---------------------------- | ------------------------------------------------------ |
| Host inventory               | `config/hosts.local.json`                              |
| Launch records               | `config/engine-launch.local.json`                      |
| Launch-record sources        | `engine-launch.sources.json` beside the launch records |
| Fleet                        | `config/fleet.json`                                    |
| Derived deployment variables | `deployment.env` beside the fleet                      |

| Directory                    | Host                 | Contents                                                                                     |
| ---------------------------- | -------------------- | -------------------------------------------------------------------------------------------- |
| `runs/discovery/<run>/`      | Workstation          | Per-engine checkpoint file hashes, the checked tree digest, observations, and command logs   |
| `runs/deployment-env/<run>/` | Workstation          | The packaged wheel, role files by host ID, manifest, and command logs                        |
| `~/Narwhal-deploy/<id>/`     | Each host            | The deployment directory, with `package/`, `.venv` and the role files at their working paths |
| `runs/deployment/`           | Deployment directory | Role environments, the effective fleet, and `profiling-limits.json`                          |

`package`, `install`, `transfer-measure`, `fabric`, `shell` and `tunnel` read `deployment.env` from `--config` themselves when you reuse saved discovery output.

### Model fetch inputs

`spec.engines.model.fetch` turns on the [`model` stage](../deploy/01-Discover.md#fetching-the-checkpoint), which fetches the checkpoint and stages it in `spec.ssh.modelDir` on every engine host. Leave it out to stage the checkpoint by hand.

| Field | Value |
| --- | --- |
| `spec.engines.model.fetch.source` | `hf://<owner>/<name>`, `s3://<bucket>/<prefix>`, an absolute workstation path or `file://<path>`, or `host:<path>` on every engine host |
| `spec.engines.model.fetch.revision` | For `hf://`, the full 40-character commit hash, and only for `hf://` |
| `spec.engines.model.fetch.endpoint` | Optional `https` URL of a Hub mirror or of an S3-compatible store other than AWS |
| `spec.engines.model.fetch.region` | For `s3://`, the bucket's region, `us-east-1` by default |
| `modelToken` in the secrets file | Optional access token: a Hub token, or `<access key ID>:<secret access key>[:<session token>]` for object storage. A Kubernetes fleet names a Secret in `spec.engines.model.fetch.tokenSecret` instead |
| `spec.ssh.modelCache` | The workstation directory the fetch writes to, `runs/models` by default |

The source, revision, endpoint and region are the `model` input, with each engine's tree digest and model directory. The token and the cache are not inputs, so rotating the token or moving the cache reruns nothing.

### Narwhal wheel and deployment package

Build the package for [host installation](../deploy/02-Install.md):

```bash
narwhal deploy package --fleet config/fleet.yaml --out <directory>
```

| Command                  | Output                                                                                                         |
| ------------------------ | -------------------------------------------------------------------------------------------------------------- |
| `narwhal deploy package` | A copy of the wheel checked against `spec.ssh.package.wheelSha256`, and role files under `<directory>/<host-id>/` |
| `narwhal deploy install` | The package, and a virtual environment with the wheel installed, in each selected host's deployment directory |

Each role environment sets `NARWHAL_DEPLOYMENT_REVISION` to `spec.ssh.package.wheelSha256`, and launch plans record it as `revision`.

### Dependency lock

Every host installs the same dependency files: `pip` runs in hash-checking mode with `--require-hashes --only-binary :all:`, from the lock that `spec.ssh.package.requirements` names, and installs the wheel itself with `--no-deps --no-index`. `pip check` then confirms that the lock satisfies every dependency of the wheel. The hosts still download the locked files from their Python package index.

Compile the lock from the wheel with `uv`, for every platform and Python version that the wheel supports, and record its SHA-256 with the wheel's. `WHEEL` is the wheel's path:

```bash
echo "narwhal-inference @ file://$(realpath "$WHEEL")" > requirements.in
uv pip compile requirements.in --universal --python-version 3.11 --generate-hashes \
  --no-emit-package narwhal-inference -o requirements.lock
sha256sum requirements.lock
```

Keep `requirements.lock` with the wheel, and set `spec.ssh.package.requirements` to its path and `requirementsSha256` to its SHA-256. Compile it again only to take new dependency releases, and package a new run when you do.

`package` refuses a lock with a line that does not pin one exact version with its `--hash=sha256` values, a lock with pip options such as `--index-url`, and a lock that names `narwhal-inference`.

### Generated host-side files

Paths are relative to the deployment directory. The sources name the variables each fleet field becomes inside `narwhal deploy`, which the role files carry; [Moving from an .env to a fleet file](../operate/04-Upgrade-and-Validate.md#moving-from-an-env-to-a-fleet-file) gives the field of each.

| Remote file                                   | Contents                                                                                                                                                                       | Source                                                                                                                                                                                                   |
| --------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `runs/deployment/.env.router`                 | Revision, `NARWHAL_FLEET=runs/deployment/fleet.json`, the router control token, referenced engine and attestation URLs, configured engine credential, and optional router and monitoring stack settings. | `NARWHAL_WHEEL_SHA256`, `NARWHAL_ROUTER_TOKEN`, variables referenced by fleet endpoint fields and `engine.engine_api_key_env`, `NARWHAL_ROUTER_URL`, `NARWHAL_TARGETS_URL`, `NARWHAL_FLEET_NAME`, `NARWHAL_ALERTMANAGER_URL`, `NARWHAL_GRAFANA_BIND_ADDRESS`, `NARWHAL_PROMETHEUS_LISTEN_ADDRESS`. |
| `runs/deployment/.env.standby-router`         | The same values as `.env.router`, on the standby router's host of a router pair. | The same as `.env.router`. |
| `runs/deployment/.env.engine-<n>`             | Revision, launch and artifact fields, helper snapshot paths and SHA-256 values, selected node URLs, fabric peer addresses, and configured engine credential.                  | `NARWHAL_WHEEL_SHA256`, shared engine fields, optional `NARWHAL_NODE_<n>_<field>` overrides, derived service URLs and fabric addresses, the packaged helper snapshots, and configured engine credential. |
| `config/engine-launch.engine-<n>.json`        | GPU allocation, TP size, device mappings, resolved UCX selection, and generated launch arguments.                                                                              | The engine role in the `engine-launch.local.json` that discovery writes.                                                                                                                                                  |
| `runs/deployment-tools/cache_capture_hook.py` | Copy of the cache-capture hook for a vLLM or TensorRT-LLM fleet, with its path and SHA-256 in `.env.engine-<n>`.                                                               | `narwhal/backends/<backend>/cache_capture_hook.py` in the wheel that `NARWHAL_WHEEL` names, for `vllm` or `trtllm`.                                                                                    |
| `runs/deployment-tools/transfer_measure.py`   | Standalone KV handoff measurement tool for an SGLang fleet, with its path and SHA-256 in `.env.engine-<n>`.                                                                    | `narwhal/backends/sglang/transfer_measure.py` in the wheel that `NARWHAL_WHEEL` names.                                                                                                                |
| `runs/deployment/fleet.json`                  | Effective generated fleet copied before deployment edits.                                                                                                                      | Workstation file selected by `NARWHAL_FLEET`.                                                                                                                                                            |
| `runs/deployment/profiling-limits.json`       | Each engine's `runtime.max_sequences` by engine ID, or the backend default when unset (`256` on SGLang, `64` on TensorRT-LLM), on the router host.                                                               | Each engine's generated launch record.                                                                                                                                                                   |

Engine export requires:

```text
NARWHAL_ENGINE_IMAGE
NARWHAL_ENGINE_MODEL_NAME
NARWHAL_MODEL_DIR
NARWHAL_RUN_DIR
NARWHAL_MODEL_CONFIG_SHA256
NARWHAL_MODEL_TREE_SHA256
NARWHAL_FABRIC_INTERFACE
NARWHAL_ENGINE_PORT
NARWHAL_ATTEST_PORT
NARWHAL_UCX_TCP_PORT_RANGE
NARWHAL_KV_SIDE_CHANNEL_PORT
```

With `engine.engine_api_key_env` set, engine export requires the variable it names.

For a [GGUF model](../deploy/01-Discover.md#staging-a-gguf-model-on-vllm), engine export also carries `NARWHAL_MODEL_PATH` and `NARWHAL_MODEL_SHA256`, and fails when only one of them is set.

Each `.env.engine-<n>` sets `NARWHAL_ENGINE_LAUNCH_CONFIG=config/engine-launch.engine-<n>.json`.

Per-node overrides insert `NODE_<n>_` after `NARWHAL_`. For example, `NARWHAL_NODE_2_ENGINE_PORT` overrides `NARWHAL_ENGINE_PORT` in `.env.engine-2`.

Export fails when:

- a required value is unset or empty
- a per-node override is set to an empty value
- a variable name contains `SSH`
- a variable name matches an access variable from the host inventory

### Kubernetes launch inputs

[`narwhal-engine prepare --backend kubernetes`](../cli/Engine.md#kubernetes-plans) reads these variables as well as the engine inputs above, except `NARWHAL_NODE_<n>_IP`. It refuses a missing or malformed value. On a cluster, the fleet controller sets each of them from the `NarwhalFleet` and the narwhal chart's settings when it prepares an engine.

| Variable | Value |
| --- | --- |
| `NARWHAL_KUBERNETES_GPU_RESOURCE` | The GPU device plugin's extended resource name, `<domain>/<name>`, such as `gpu.example.com/gpu` |
| `NARWHAL_KUBERNETES_RDMA_RESOURCE` | The RDMA device plugin's extended resource name, which hands each engine pod one HCA. On each engine node it must hold only the HCA that `NARWHAL_TRANSFER_NET_DEVICES` names, as [Cluster requirements](../deploy/Kubernetes.md#cluster-requirements) describes |
| `NARWHAL_KUBERNETES_MODEL_VOLUME` | A JSON volume source that serves the staged checkpoint, with one of `persistentVolumeClaim`, `hostPath`, `nfs` or `csi`, such as `{"persistentVolumeClaim": {"claimName": "models", "readOnly": true}}` |
| `NARWHAL_KUBERNETES_API_KEY_SECRET` | `<secret name>/<key>` of the Secret that holds `NARWHAL_ENGINE_API_KEY`. Required when `NARWHAL_ENGINE_API_KEY` is set, and refused when it is not |
| `NARWHAL_KUBERNETES_SERVICE_ACCOUNT` | The service account the engine pod's attestation sidecar runs as. `kubernetes.json` holds it with a Role and RoleBinding that grant `get` on pods in its namespace. On a cluster it is the narwhal chart's `<release>-engine`, which no fleet sets |
| `NARWHAL_KUBERNETES_SIDECAR_IMAGE` | The Narwhal image the attestation sidecar runs, as a registry digest, `<repository>@sha256:<hex>` |
| `NARWHAL_KUBERNETES_SIDECAR_USER` | Optional. The non-root user and group the attestation sidecar runs as, 10002 by default. On a cluster it is the narwhal chart's `sidecarUser` |
| `NARWHAL_KUBERNETES_RUNTIME_CLASS` | Optional. The RuntimeClass the engine pod runs under, such as `nvidia`, for nodes whose default container runtime exposes no GPUs |

A resource name in the `kubernetes.io` or `k8s.io` domain is refused, because Kubernetes reserves those domains. `NARWHAL_ENGINE_IMAGE` must be a registry digest, and `NARWHAL_NODE_<n>_URL` must name the engine pod. `NARWHAL_NODE_<n>_ATTESTATION_URL` must name the pod's sidecar route, `http://<pod>:<NARWHAL_ATTEST_PORT>/v1/attestation`, which the plan pins.

### Kubernetes target inputs

On a cluster, the same [`NarwhalFleet`](../deploy/NarwhalFleet.md) file holds the deployment inputs. `narwhal deploy --target kubernetes` applies it as written, apart from `spec.until` and `spec.stopped`, and the fleet controller turns its fields back into the variables above, so validation, digests and rerun rules are the same on both targets. The controller ignores `spec.ssh`.

A cluster fleet needs `metadata.namespace`, `spec.engines.modelVolume` and `spec.controlTokenSecret`, which SSH hosts do not read, and names its engine image, and any HAProxy or narwhal-host image it sets, by registry digest. HAProxy and the fabric Jobs run the narwhal chart's `images.haproxy` and `images.host` unless `spec.images.haproxy` or `spec.images.host` names another. The engine key and the control token stay in the Secrets that `spec.engines.apiKeySecret` and `spec.controlTokenSecret` name. On a cluster, the routers, gate Jobs and attestation sidecars run the controller's own image, the narwhal chart's `images.narwhal`.

Engine pods and fabric Jobs run on the node's host network, so the controller refuses a fleet in which two engines on one node share a port or overlapping UCX TCP port ranges, an engine's port lies in its own UCX TCP port range, or an engine port holds `fabric.testPort`. Run one fleet on each GPU node. Engines on one node also take their own GPUs, with the `NARWHAL_NODE_<n>_GPU_IDS` that `discover` derives or `engines.launch` sets, as on SSH hosts; the device plugin chooses which GPUs each pod gets, so the IDs set how many. The fleet refuses a launch name that another field sets, or that names a credential. A failure names the fleet field, such as `spec.engines.nodes[0].rdma.gidIndex`, or the `spec.engines.launch` entry `NARWHAL_TRANSFER_DEVICES`.

`NARWHAL_KUBERNETES_CONTEXT` and `NARWHAL_KUBECTL` in the workstation's environment choose the kubeconfig context and the `kubectl` executable, and `NARWHAL_KUBERNETES_STATE_CLAIM` names the state claim; none of them is a fleet field.

### Fabric qualification inputs

[`narwhal deploy fabric`](../cli/Deploy.md#fabric-qualification) reads these fields from the fleet file. It refuses to start, before it reaches any host, when one is invalid.

| Field | Value | Default |
| --- | --- | --- |
| `spec.fabric.workload.promptTokens` | Prompt tokens per KV handoff, a positive integer. `narwhal deploy transfer-measure` reads it too, for the SGLang handoffs it measures | `1024` |
| `spec.fabric.workload.handoffsPerS` | Peak remote KV handoffs per second that each directed host edge carries for each source cache group | `"1"` |
| `spec.fabric.workload.burst` | Handoffs in a burst, a positive integer | `1` |
| `spec.fabric.workload.transferBudgetS` | Seconds in which one burst must transfer | `"1"` |
| `spec.fabric.workload.headroom` | Multiplier of at least 1 on the required rate | `"1.25"` |
| `spec.fabric.testPort` | TCP port that `iperf3` or `ib_write_bw` listens on at the destination of each sample. The firewall between the fabric addresses must already allow it | `5201` |
| `spec.engines.rdma.gidIndex` | For `ucx_rdma` engines, the GID index of the HCA port in `transfer.net_devices` | None |
| `spec.engines.rdma.roceMode` | For `ucx_rdma` engines, `v2` or `v1` for RoCE, or `infiniband` for a native InfiniBand port | None |

`rdma` in an engine's entry of `spec.engines.nodes` sets the value for that engine, for example when engines on one host use different HCAs. The HCA and port come from the engine's `transfer.net_devices`, which the `NARWHAL_TRANSFER_NET_DEVICES` or `NARWHAL_NODE_<n>_TRANSFER_NET_DEVICES` launch entry sets before discovery. Each `ucx_rdma` engine names exactly one `device:port`.

Read each value from sysfs on the engine's host, for the HCA and port you choose:

```bash
cat /sys/class/infiniband/<hca>/ports/<port>/state       # 4: ACTIVE
cat /sys/class/infiniband/<hca>/ports/<port>/link_layer  # InfiniBand or Ethernet
ls /sys/class/infiniband/<hca>/device/infiniband_verbs   # uverbs<k>
```

Pick an `ACTIVE` port. Its verbs device is `/dev/infiniband/uverbs<k>`, which goes in the `NARWHAL_NODE_<n>_TRANSFER_DEVICES` launch entry. sysfs can list HCAs whose verbs device the host does not have, so check that the device node exists before you choose the HCA:

```bash
ls -l /dev/infiniband/uverbs<k>
```

Choose another HCA when the node is missing. The engines need no `/dev/infiniband/rdma_cm`. On an `InfiniBand` link layer, set the RoCE mode to `infiniband` and the GID index to `0`. On `Ethernet`, set the RoCE mode to `v2` and the GID index to the `<i>` whose `ports/<port>/gid_attrs/types/<i>` reads `RoCE v2` and whose `ports/<port>/gid_attrs/ndevs/<i>` names the engine's fabric interface. [Getting started](../deploy/Getting-Started.md#writing-the-fleet-file) shows the fields for two engines.

[Building the source budget](../deploy/04-Qualify-Fabric.md#building-the-source-budget) shows how the workload sets the required rate.

### Deployment run inputs

[`narwhal deploy plan` and `run`](../cli/Deploy.md#running-the-stage-graph) read these fields besides the discovery, package and fabric inputs above. Both name every one that is invalid, before they reach a host.

| Field | Read by | Default | Value |
| --- | --- | --- | --- |
| `spec.slo.ttftS`, `spec.slo.tpotS` | `fleet-limits` | Derived | The fleet's `slo.ttft_s` and `slo.tpot_s`, positive seconds. Set both or neither: without them, `fleet-limits` [derives both](../deploy/06-Profile-and-Preflight.md#deriving-the-targets) from the profiles and calibration and marks them `derived` |
| `spec.slo.routerOverheadS` | `fleet-limits` | `"0.05"` | The fleet's [`slo.router_overhead_s`](01-Fleet-Schema.md#minimal-fleet-definition), seconds of at least 0 |
| `spec.firstTokenMarginS` | `fleet-limits` | `"0.1"` | Positive seconds that `engine.first_token_timeout_s` adds to the calibrated candidate deadline |
| `spec.controller`, `spec.serving`, `spec.recovery` | `fleet-limits` | The router's own | The router fleet file's [`controller`](02-Serving-and-Role-Control.md#role-control), `serving` and `recovery` settings, with the fleet file's keys in camelCase, as [Admission queue and retry settings](../operate/07-Admission-Queue-and-Retry-Settings.md) shows |
| `spec.profiling.prefillLens`, `spec.profiling.decodeInputLens` | `profile` | `[1024, 1300, 2300, 4096, 4300, 8192, 8300, 12300]`, `[512, 4096, 8192]` | `narwhal-profile --prefill-lens` and `--decode-input-lens`, lists of positive integers |
| `spec.profiling.decodeConcurrency` | `profile` | None | Optional `--decode-concurrency`, a list of positive integers |
| `spec.profiling.warmupRequests` | `profile` | `2` | `--warmup-requests`, an integer of at least 0 |
| `spec.calibration.inputTokens` | `calibrate` | `[256, 1024, 4096]` | `narwhal-check --input-tokens`, a list of positive integers |
| `spec.calibration.samples` | `calibrate` | `100` | `--samples`, an integer of at least 100, the fewest that preflight accepts as calibration evidence |
| `spec.calibration.observationTimeoutS` | `calibrate` | `"20"` | `--observation-timeout-s`, positive seconds |
| `spec.ssh.router.url` | `router-start` | Required | `http://HOST:PORT` that the primary router binds, as in [Router pair](#router-pair) |
| `spec.ssh.standby`, `spec.ssh.loadBalancer`, `spec.ssh.lease`, `spec.images.haproxy` | `witness-start`, `lease-check`, `router-start`, `load-balancer`, `monitoring` | None | The [router pair](#router-pair) |
| `spec.ssh.monitoring.fleetName` | `monitoring` | `default` | The `fleet` label of every series, 1 to 63 lowercase letters, digits, `.`, `_` or `-`, starting with a letter or digit |
| `spec.ssh.monitoring.alertmanagerUrl` | `monitoring` | None | Optional Alertmanager that Prometheus sends alerts to, `http(s)://HOST:PORT` with an optional path. Without one, alerts show only on the Prometheus alerts page |
| `spec.ssh.monitoring.grafanaBindAddress`, `spec.ssh.monitoring.prometheusListenAddress` | `monitoring`, `trial` | The stack's own | Optional listen addresses of the [monitoring stack](../observability/02-Access.md). The trial queries Prometheus at its listen address |
| The `NARWHAL_PREFIX_CACHING` or `NARWHAL_NODE_<n>_PREFIX_CACHING` entry of `spec.engines.launch` | Discovery, and `plan` and `run` with `--trial` | None | `"false"` for every engine when `run` has `--trial`, which [the capacity trial](../deploy/07-Serve-and-Measure.md#running-the-initial-capacity-trial) needs |

Each group is one input of the [stage table](../Deploy.md#rerunning-after-a-change), and a change reruns the stages of its row. `spec.controller`, `spec.serving` and `spec.recovery` belong to the SLO input, so a change to them reruns `fleet-limits`, `preflight`, `router-start` and `trial`, and a fleet that sets none of them keeps its stages. The `--trial` file is the `trial` input. The [model fetch inputs](#model-fetch-inputs) are the `model` input. Every other field belongs to discovery, apart from the SSH access fields, `spec.timeouts` and the `NARWHAL_TRIAL_` variables that the [measurement pages](../Measure.md) set. A secret enters the run record only as part of a digest.

### Router pair

With `spec.ssh.standby` set, `run` deploys a primary router, a standby router and an HAProxy load balancer, as in [Serve and measure](../deploy/07-Serve-and-Measure.md), and needs every field below but the lease's.

The routers elect their primary through [`narwhal-witness`](../cli/Witness.md) on a third host, unless `spec.ssh.lease` says `kind: file` or gives a `path`, when they use a lease file on shared storage. [Starting a router pair](../operate/01-Start-Routers.md#starting-a-router-pair) compares the two. `narwhal deploy plan` says which host's loss the layout survives, and how long a first start waits for the witness:

```yaml
spec:
  ssh:
    hosts:
      - {name: node-1, destination: "deploy@<node-1>"}
      - {name: node-2, destination: "deploy@<node-2>"}
      - {name: arbiter, destination: "deploy@<arbiter>"}
    standby: {host: node-2, url: "http://<node-2 address>:8000"}
    loadBalancer: {host: arbiter, url: "http://<arbiter address>:8080"}
    lease: {kind: witness}
```

Here the witness runs on `arbiter`, the load balancer's host, so the pair keeps serving through the loss of either router host.

Without it, the fleet runs one router at `spec.ssh.router.url` with no standby, no lease and no load balancer, so it has no router failover; `plan` and `run` say so. The `witness-start`, `lease-check` and `load-balancer` stages do not run, clients use `spec.ssh.router.url`, and the other fields below are not read. A fleet on one SSH host lists one host in `spec.ssh.hosts`, names it in every entry of `spec.engines.nodes`, and leaves out `spec.ssh.standby`.

| Field | Value |
| --- | --- |
| `spec.ssh.standby.host` | The standby router's host, another host than the primary router's |
| `spec.ssh.loadBalancer.host` | Optional host of the load balancer. Without it, HAProxy runs on the primary router's host |
| `spec.ssh.router.url` | `http://HOST:PORT` the primary router binds. The standby and the load balancer reach it there, so HOST is not a loopback address |
| `spec.ssh.standby.url` | `http://HOST:PORT` the standby router binds, reachable from the primary and the load balancer |
| `spec.ssh.loadBalancer.url` | `http://HOST:PORT` that HAProxy binds on its host, and the origin clients use |
| `spec.ssh.lease.kind` | Optional `witness` or `file`. It defaults to `file` when `path` is set, and to `witness` otherwise |
| `spec.ssh.lease.witnessHost` | Optional host of the witness, which listens on port 8470. It defaults to the load balancer's host. The witness listens at the address of a router or the load balancer on its host, as their URLs give it, else at the host part of its SSH destination, which both router hosts must reach |
| `spec.ssh.lease.path` | With `kind: file`, the absolute path of the pair's lease file, in a directory below the root that both router hosts mount at that path with the [mount options the lease needs](../deploy/07-Serve-and-Measure.md#mount-options-for-the-lease), as the [`lease-check` stage](../deploy/07-Serve-and-Measure.md#checking-the-shared-lease-path) checks. Each path segment holds only letters, digits, `.`, `_` and `-`, and starts with a letter, digit or `_` |
| `spec.images.haproxy` | Optional HAProxy image pinned by image ID or registry digest. It defaults to the release manifest's HAProxy image when `spec.release` pins one, and otherwise to the same image this build pins, which `tools/measurement/takeover_check.py` checks the shipped `haproxy.cfg` with |

Each router binds its own port, so a router and HAProxy on one host need different ports.

### Stage time limits

| Input | Value |
| --- | --- |
| `spec.timeouts.stages.<stage>` | Optional time limit of one stage, in seconds, by its name, such as `fabric-edge`. [Host keys and time limits](../cli/Deploy.md#host-keys-and-time-limits) lists each stage's default |
| `spec.timeouts.defaultSeconds` | Optional time limit of every stage |
| `NARWHAL_STAGE_CLEANUP_GRACE_SECONDS`, `NARWHAL_STAGE_KILL_GRACE_SECONDS` | Optional cleanup budgets of the commands a stage runs on the workstation, read from the workstation's environment, as [Stage deadlines and recovery](../Dev-Runtime.md#stage-deadlines-and-recovery) describes |

None of these is a run input, so changing one reruns no stage.

### Variables that are not inputs

Narwhal sets these itself, in the role environments, the units and containers it starts, or the processes it runs. No field sets them, and `spec.engines.launch` refuses them. `package` sets `NARWHAL_DEPLOYMENT_REVISION` to `spec.ssh.package.wheelSha256` in each role environment.

| Variables | Set by and for |
| --- | --- |
| `NARWHAL_HOSTS`, `NARWHAL_LAUNCH_CONFIG`, `NARWHAL_FLEET` | `run` points them at each stage's generated files. The subcommands run alone find those files under `--config`, as in [Deployment inputs and generated artifacts](#deployment-inputs-and-generated-artifacts) |
| `NARWHAL_DEPLOYMENT_REVISION`, `NARWHAL_ENGINE_LAUNCH_CONFIG`, `NARWHAL_ENGINE_API_KEY`, `NARWHAL_CACHE_CAPTURE_HOOK`, `NARWHAL_CACHE_CAPTURE_HOOK_SHA256`, `NARWHAL_TRANSFER_MEASURE_TOOL`, `NARWHAL_TRANSFER_MEASURE_SHA256` | `package`, in each role environment, as [Generated host-side files](#generated-host-side-files) lists |
| `NARWHAL_DEPLOY` | Every SSH connection, set to `1` on the host |
| `NARWHAL_SUPERVISOR_UNIT` | Each systemd unit, naming the unit whose restart count its process exports |
| `NARWHAL_SGLANG_API_KEY`, `NARWHAL_SGLANG_BOOTSTRAP_HOST`, `NARWHAL_SGLANG_BOOTSTRAP_PORT`, `NARWHAL_TRTLLM_API_KEY`, `NARWHAL_TRTLLM_TRANSFER_HOST`, `NARWHAL_TRTLLM_TRANSFER_PORT`, `NARWHAL_CACHE_PLAN`, `NARWHAL_CACHE_OUTPUT`, `NARWHAL_CAPTURE_CACHE` | The launcher, in the engine container, as [Engine endpoints and launch](05-Engine-Launch.md) describes |
| `NARWHAL_POD_IP`, `NARWHAL_POD_NAME`, `NARWHAL_POD_UID`, `NARWHAL_NODE_NAME`, `NARWHAL_ROLE` | The engine pod's specification, from the pod's own fields |
| `NARWHAL_GATE_KEEP` | A Kubernetes gate Job, for the directory that keeps its returned files |
| `NARWHAL_KUBERNETES_FLEET_UID` | The fleet controller, from the `NarwhalFleet`'s uid |
| `NARWHAL_PROMETHEUS_URL`, `NARWHAL_GRAFANA_URL`, `NARWHAL_RENDERER_ADDRESS`, `NARWHAL_RENDERER_TOKEN`, `NARWHAL_PROMETHEUS_CONFIG_DIGEST` | The monitoring stack's start, for Docker Compose |

Other commands read their own variables: `NARWHAL_TARGETS_URL` and `NARWHAL_SIDECAR_URLS` the [monitoring stack](../observability/01-Start-and-Verify.md) started by hand, `NARWHAL_TOOL_METRICS_URL` [`narwhal-check`](../cli/Check.md) and [`narwhal-profile`](../cli/Profile.md), `NARWHAL_MODEL_REVISION` [`narwhal-engine`](../cli/Engine.md), `NARWHAL_DOCKER_RECONCILE_SECONDS` the [Docker command reconciliation](../dev/Recovery-and-Qualification.md#docker-command-reconciliation) of `narwhal dev`, and the `NARWHAL_TRIAL_` variables the [measurement pages](../Measure.md).

### Profiling limits

Profile with the generated limits from the router shell:

```bash
.venv/bin/narwhal-profile --fleet runs/deployment/fleet.json --limits runs/deployment/profiling-limits.json
```

### Role shells

Open a shell for a role on its host. With `--run`, the shell starts in the deployment directory with the role environment loaded and the deployment's virtual environment active, as [Opening installed role shells](../deploy/02-Install.md#opening-installed-role-shells) shows:

```bash
narwhal deploy shell --fleet config/fleet.yaml --run <directory> --role <role>
```

A host with both roles holds both role files in one deployment directory.


## Host inventory and SSH trust

`narwhal deploy access`, `package`, `install`, `shell` and `tunnel` read the physical-host inventory from `--hosts PATH`, else from `hosts.local.json` in the `--config` directory, as in `narwhal deploy access --fleet config/fleet.yaml --hosts <path>`.

Roles that name the same host of `spec.ssh.hosts` share one physical-host record.

Each `hosts` entry contains:

| Field          | Value                                                                                          |
| -------------- | ---------------------------------------------------------------------------------------------- |
| `id`           | Unique lowercase host ID                                                                       |
| `ssh_env`      | The variable that carries the host's destination inside `narwhal deploy`, such as `NARWHAL_NODE_1_SSH` |
| `password_env` | Optional variable that carries the host's password from the secrets file                       |
| `roles`        | Assigned roles                                                                                 |

Role names:

- `router`, the primary router, assigned once
- `standby-router`, the standby router of a pair, on another host than `router`
- `load-balancer`, the HAProxy host of a pair
- `engine-<n>`, where `<n>` is the engine's number, its position in `spec.engines.nodes` or in the [topology](#engine-topology) `discover` derives, starting at 1

The [example inventory](https://github.com/athrael-soju/Narwhal/blob/main/config/hosts.example.json) assigns `router` and `engine-1` to one machine and `engine-2` to another.

The fleet file holds the destinations and the secrets file the passwords; the inventory holds only the variable names.

With `password_env` omitted, SSH connections use OpenSSH key or agent authentication, which never prompts. With `password_env` set, they use password authentication with the host's password from the secrets file.

### Inventory validation

Every command that reads the inventory checks it first: unique host IDs, one host per role, a `router` role, at least one engine role, distinct destination entries, and set access variables. Check the inventory and every login:

```bash
narwhal deploy access --fleet config/fleet.yaml
```

`access` prints each host ID with its roles once its login succeeds. `shell --role <role>` and `tunnel --role <role>` resolve the role's host from the inventory.

### Known-hosts handling

`spec.ssh.knownHosts` selects the SSH known-hosts file, such as `config/ssh.known_hosts`, which the publication check keeps out of the repository. Its path may not contain whitespace or `%`. Discovery and every later command require it. They check each host's key against this file alone, with OpenSSH `StrictHostKeyChecking=yes`, before they log in, and never write to it. A host whose key is missing from the file or differs from it stops the command at that host. The discovery manifest records the file's SHA-256.

Options on the command line take precedence over `~/.ssh/config` and `/etc/ssh/ssh_config`, so every connection also sets `KnownHostsCommand=none`, `VerifyHostKeyDNS=no`, `ControlMaster=no` and `ControlPath=none`, which stop it from consulting other keys or reusing a connection whose host key it did not check. It sets `ProxyJump=none` and `ProxyCommand=none`, so a jump host in your SSH config is ignored, and `PermitLocalCommand=no`, `RemoteCommand=none`, `ForwardAgent=no` and `ForwardX11=no`. It sets `SetEnv=NARWHAL_DEPLOY=1`, which displaces any `SetEnv` in your SSH config, because OpenSSH keeps the first value it reads. OpenSSH adds a config file's `SendEnv` to the command line's instead, so `ssh` runs with only `PATH`, `HOME`, `TERM`, `SSH_AUTH_SOCK` and `XDG_RUNTIME_DIR` from your environment, and `SendEnv` has nothing else to forward. `XDG_RUNTIME_DIR` stays so that an `IdentityAgent` written as `${XDG_RUNTIME_DIR}/…` still finds its socket. Your SSH config still supplies each alias's `HostName`, `User`, `Port` and `IdentityFile`.

Write the file before discovery, with one entry for each SSH destination. Take each key from a source you trust, such as the provider console, and compare fingerprints with `ssh-keygen -lf <file>`. For a destination alias, write the entry for its `HostName`, in `[host]:port` form when the port is not 22.

The workstation needs OpenSSH 8.5 or later. For password authentication, OpenSSH asks a private askpass helper, which reads the password from a FIFO that `narwhal deploy` holds open. The password stays in the pipe until OpenSSH reads it, and is never written to a file.

For key or agent authentication:

1. Put the address, username, identity, and optional `Port` configuration under an alias in the workstation's private SSH config.
2. Set the host's `destination` in `spec.ssh.hosts` to that alias.

### Jump host

Set `spec.ssh.jump` to reach every host through one jump host. Each connection then runs `ssh -W` to the jump host with the same options, so the jump host's key must also be in the `spec.ssh.knownHosts` file. The jump connection authenticates with a key or the SSH agent, never a password.

To replace the key of a changed server:

1. Verify the replacement through the private access source.
2. Replace its entry in the `spec.ssh.knownHosts` file.

### Packages and deployment directories

`narwhal deploy package --fleet config/fleet.yaml --out <directory>` writes the wheel, role files grouped by host ID and a private manifest, as [Building the deployment package](../deploy/02-Install.md#building-the-deployment-package) lists. Use a new directory for each deployment.

`narwhal deploy install --fleet config/fleet.yaml --run <directory>` installs the package once on each selected host.

| `install` option | Selected hosts                                      |
| ---------------- | --------------------------------------------------- |
| `--role <role>`  | The host that runs `<role>` and its colocated roles |
| `--host <id>`    | One physical host by inventory ID                   |
| Default          | Every inventory host                                |

Each deployment directory at `~/Narwhal-deploy/<run-id>/` holds:

- `package/`, the transferred wheel and role files
- `.venv`, with the wheel installed
- the role files at their working paths under `runs/deployment/`, `runs/deployment-tools/` and `config/`
- the installation lock `.install-lock`, while `install` runs, with an `owner` file that names the installer's process, host and start time
- the `installed` completion marker, which holds the wheel's SHA-256

`<run-id>` is a random 32-hex ID that `package` records in the manifest.

A repeated `install` on a host reuses files that match their manifest SHA-256. With an `installed` marker for the packaged wheel, it reuses the virtual environment. A changed file, or a marker for another wheel, stops the install at that host.

The package's private `logs/` directory holds one log per host with executed scripts, exit status, and host output.
