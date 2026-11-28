---
description: Take a new Narwhal fleet from bare hosts to serving with narwhal deploy, on one SSH host, several SSH hosts, or a Kubernetes cluster of one node or several.
---

# Getting started

This page takes a fleet from hosts with nothing of Narwhal's on them to a serving fleet you can watch on the dashboard. Pick a layout:

| Layout | Engines | Routers |
| --- | --- | --- |
| One SSH host | Two or more engines on one host, each with its own GPUs | One router on the same host, with no failover |
| Several SSH hosts | Engines on two or more hosts | A primary and a standby router on two hosts, behind HAProxy, with a shared lease. Or one router, with no failover |
| One Kubernetes node | Two or more engine pods on one node, each with its own GPUs and ports, sending KV over TCP | A router pair, both on that node |
| Several Kubernetes nodes | Engine pods on two or more nodes | A router pair on two different nodes |

The SSH layouts share every step below; the inputs file is where they differ. The Kubernetes layouts are at the [end of the page](#deploying-on-kubernetes).

## Preparing the workstation

The workstation runs `narwhal deploy` and keeps the run directories. It needs Python 3.11 or later, OpenSSH 8.5 or later and `uv`:

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install 'narwhal-inference==<version>'
```

Download or build the same release's wheel for the hosts and compile its dependency lock, as [Building the deployment package](02-Install.md#building-the-deployment-package) describes. Keep both SHA-256 values.

Write the known-hosts file before anything connects. One way is to scan each host, then compare every fingerprint with one from a source you trust, such as the provider console:

```bash
mkdir -p config
ssh-keyscan -t ed25519 <host-a> >> config/ssh.known_hosts
ssh-keygen -lf config/ssh.known_hosts
```

For a host whose SSH port is not 22, scan it with `ssh-keyscan -t ed25519 -p <port> <host-a>`, which writes the entry in the `[host]:port` form that OpenSSH looks up, and write its destination as `ssh://deploy@<host-a>:<port>` or as an alias with a `Port` line in your SSH config.

`narwhal deploy` checks every host key against this file and never adds one. Add the jump host's key too when you reach the hosts through one, which `NARWHAL_SSH_JUMP` names. The jump connection authenticates with a key or the SSH agent. Load a key that has a passphrase into the agent first, since key authentication never prompts.

## Preparing SSH hosts

The site prepares the hosts; `narwhal deploy` installs no packages and never runs `sudo`. A missing piece fails `plan` or the stage that needs it, naming the host and what is missing.

On every host, for the SSH user that `narwhal deploy` logs in as:

- SSH access with a key or a password, through the optional jump host.
- Python 3.11 or later with `venv`, and access to a Python package index for the locked dependencies.
- coreutils, including `timeout`, and a writable home directory.
- systemd 240 or later with a running user manager, and lingering, so the user's units keep running after the SSH session ends. A non-interactive SSH session needs `XDG_RUNTIME_DIR`, which `pam_systemd` sets. Enable lingering as root:

    ```bash
    loginctl enable-linger deploy
    ```

- On each host that runs engines, HAProxy or the monitoring stack, Docker Engine, usable by the SSH user, such as through membership of the `docker` group.

On each engine host:

- The accelerator driver and a container runtime that exposes the GPUs, with `nvidia-smi` or `rocminfo`.
- `ip` and `ss` from `iproute2`, `setsid` from `util-linux`, and `iperf3` for `ucx_tcp` or `perftest` for `ucx_rdma`.
- The engine image, loaded under the same image ID on every engine host. Print the ID on each engine host, and set `NARWHAL_ENGINE_IMAGE` to it once every host prints the same one:

    ```bash
    docker image inspect --format '{{.Id}}' <image>
    ```

- The checkpoint at `NARWHAL_MODEL_DIR`. The simplest way is to name its source in the inputs file, and the `model` stage fetches it once on the workstation and copies it to every engine host, as [Fetching the checkpoint](01-Discover.md#fetching-the-checkpoint) describes. The parent of `NARWHAL_MODEL_DIR` must then be writable by the SSH user. Otherwise, stage it by hand on every engine host, as [Staging and identifying the checkpoint](01-Discover.md#staging-and-identifying-the-checkpoint) describes.
- The directory `NARWHAL_RUN_DIR`.
- A firewall that lets the routers reach each engine and attestation port, lets the engines reach each other's KV side-channel ports and UCX port range, and lets the hosts reach each other's `NARWHAL_FABRIC_TEST_PORT` on the fabric addresses.

On the primary router's host, Docker Compose v2, the `docker-compose-plugin` package, for the monitoring stack. `plan` checks for it.

For a router pair, on both router hosts:

- The lease directory, the directory of `NARWHAL_LEASE_PATH`, mounted from shared storage at the same path, writable by the SSH user, and mounted again at boot. On NFS, mount it and create the lease directory as [Mount options for the lease](07-Serve-and-Measure.md#mount-options-for-the-lease) shows, with the options that `lease-check` checks.

- Clocks within one second of each other, kept by NTP or chrony. `lease-check` measures the skew.
- A firewall that lets each router and HAProxy reach both routers' ports, and clients reach the load balancer's.

A router pair also needs Docker on the load balancer's host, which is the primary router's host unless `NARWHAL_LOAD_BALANCER_SSH` names another.

## Writing the inputs file

`narwhal deploy` reads its inputs from the environment. Write them to `.env` at mode 0600; [Deployment inputs](../configuration/04-Deployment-Inputs.md) lists every variable. For one host with two engines, each on its own GPU:

```bash
# The release the hosts install, and the host keys
NARWHAL_WHEEL=dist/narwhal_inference-<version>-py3-none-any.whl
NARWHAL_WHEEL_SHA256=<wheel SHA-256>
NARWHAL_REQUIREMENTS=requirements.lock
NARWHAL_REQUIREMENTS_SHA256=<lock SHA-256>
NARWHAL_SSH_KNOWN_HOSTS=config/ssh.known_hosts

# Two engines on one host, with their own GPUs and ports
NARWHAL_NODE_1_SSH=deploy@<host-a>
NARWHAL_NODE_2_SSH=deploy@<host-a>
NARWHAL_NODE_1_GPU_IDS=0
NARWHAL_NODE_2_GPU_IDS=1
NARWHAL_ENGINE_PORT=8001
NARWHAL_ATTEST_PORT=9001
NARWHAL_KV_SIDE_CHANNEL_PORT=5601
NARWHAL_UCX_TCP_PORT_RANGE=20000-20099
NARWHAL_NODE_2_ENGINE_PORT=8002
NARWHAL_NODE_2_ATTEST_PORT=9002
NARWHAL_NODE_2_KV_SIDE_CHANNEL_PORT=5602
NARWHAL_NODE_2_UCX_TCP_PORT_RANGE=20100-20199

# The engine image, the model and the host paths
NARWHAL_ENGINE_IMAGE=sha256:<image ID>
NARWHAL_ENGINE_MODEL_NAME=<served model name>
NARWHAL_MODEL_DIR=/srv/models/<model>
NARWHAL_MODEL_TREE_SHA256=<model_tree_sha256>
NARWHAL_RUN_DIR=/srv/narwhal/runs

# Where the model stage fetches the checkpoint from; leave these out to stage it by hand
NARWHAL_MODEL_SOURCE=hf://<owner>/<name>
NARWHAL_MODEL_SOURCE_REVISION=<full commit hash>
NARWHAL_MODEL_SOURCE_TOKEN_ENV=HF_TOKEN
NARWHAL_FABRIC_INTERFACE=<interface>

# The KV each fabric edge must carry, and the port that measures it
NARWHAL_FABRIC_PROMPT_TOKENS=1024
NARWHAL_FABRIC_HANDOFFS_PER_S=1
NARWHAL_FABRIC_BURST=1
NARWHAL_FABRIC_TRANSFER_BUDGET_S=1
NARWHAL_FABRIC_HEADROOM=1.25
NARWHAL_FABRIC_TEST_PORT=5201

# SLO targets, profiling and first-token calibration
NARWHAL_TTFT_S=<seconds>
NARWHAL_TPOT_S=<seconds>
NARWHAL_ROUTER_OVERHEAD_S=0.05
NARWHAL_FIRST_TOKEN_MARGIN_S=0.1
NARWHAL_PROFILE_PREFILL_LENS=1024,1300,2300,4096,4300,8192,8300,12300
NARWHAL_PROFILE_DECODE_INPUT_LENS=512,4096,8192
NARWHAL_PROFILE_WARMUP_REQUESTS=2
NARWHAL_CALIBRATION_INPUT_TOKENS=256,8192,16382
NARWHAL_CALIBRATION_SAMPLES=100
NARWHAL_CALIBRATION_OBSERVATION_TIMEOUT_S=20

# The router, its control token and the monitoring stack
NARWHAL_ROUTER_URL=http://<host address>:8000
NARWHAL_ROUTER_TOKEN=<64 hex digits>
NARWHAL_FLEET_NAME=first-fleet
```

Generate the router's [control token](../HTTP-API.md#control-token) once per fleet, and keep it only in `.env`:

```bash
python -c 'import secrets; print(secrets.token_hex(32))'
```

The profiling and calibration lengths above suit engines whose live context is 16,384 tokens; [Profile engines and run preflight](06-Profile-and-Preflight.md) explains how to choose them, and [Setting production SLOs](../measure/02-Targets-and-Freeze.md#setting-production-slos) the SLO targets. The prefill lengths start at 1,024 tokens because a small model on a fast GPU can show a step in prefill time below that, which fails the prefill fit. Change them when the prompts you serve fall outside 1,024 to 12,300 tokens, or when the engines' live context is shorter, since the sweep drops the lengths that do not fit. If `profile` fails with a prefill fit error, change the lengths as [Profiling idle engines](06-Profile-and-Preflight.md#profiling-idle-engines) describes. Engines on one host share its fabric interface, so they need distinct engine, attestation and side-channel ports and port ranges. A fleet on one host has no fabric edges to measure, and preflight checks the transfers between its engines.

The longest calibration length must leave two output tokens within each engine's live context. An SGLang engine reports a live context six tokens below `NARWHAL_CONTEXT_LENGTH`, so with a context length of 16,384 set `NARWHAL_CALIBRATION_INPUT_TOKENS=256,8192,16376`. If `profile` fails with `insufficient complete-cohort intervals`, shorten the decode lengths as [Profiling idle engines](06-Profile-and-Preflight.md#profiling-idle-engines) describes.

The router overhead and first-token margin above are starting values. `router-start` measures the overhead in five rounds and fails when the median round exceeds `NARWHAL_ROUTER_OVERHEAD_S`. Preflight's [`slo` gate](../cli/Check.md#the-slo-gate) fails when the calibrated first-token deadline plus the margin, the slowest prefill of the longest calibrated input and the overhead add up to more than `NARWHAL_TTFT_S`. [When the first-token budget fails](06-Profile-and-Preflight.md#when-the-first-token-budget-fails) says what to change.

For several hosts, give each engine its own destination and add the standby router, the load balancer and the lease. Engines on different hosts can keep one set of ports:

```bash
NARWHAL_NODE_1_SSH=deploy@<host-a>
NARWHAL_NODE_2_SSH=deploy@<host-b>
NARWHAL_GPU_IDS=0
NARWHAL_STANDBY_ROUTER_SSH=deploy@<host-b>
NARWHAL_ROUTER_URL=http://<host-a address>:8000
NARWHAL_STANDBY_ROUTER_URL=http://<host-b address>:8000
NARWHAL_LOAD_BALANCER_URL=http://<host-a address>:8080
NARWHAL_LEASE_PATH=/srv/shared/narwhal/router.lease
NARWHAL_HAPROXY_IMAGE=haproxy@sha256:<digest>
```

Without GPU IDs, each engine takes every GPU on its host, with tensor parallelism set to that count. `NARWHAL_GPU_IDS=0` gives each engine the host's first GPU. The primary router runs on the host of `NARWHAL_ROUTER_SSH`, which defaults to the lowest-numbered engine's host, and HAProxy on the same host unless `NARWHAL_LOAD_BALANCER_SSH` names another. Leave `NARWHAL_STANDBY_ROUTER_SSH` and the pair's variables unset for one router on several hosts.

For KV over RDMA, also name each engine's HCA port and devices, and the GID index and RoCE mode. For example, with engine 1 on port 1 of `mlx5_0` and engine 2 on port 1 of `mlx5_1`, on an InfiniBand link:

```bash
NARWHAL_TRANSFER_TRANSPORT=ucx_rdma
NARWHAL_NODE_1_TRANSFER_NET_DEVICES=mlx5_0:1
NARWHAL_NODE_1_TRANSFER_DEVICES='["/dev/infiniband/uverbs0"]'
NARWHAL_NODE_2_TRANSFER_NET_DEVICES=mlx5_1:1
NARWHAL_NODE_2_TRANSFER_DEVICES='["/dev/infiniband/uverbs1"]'
NARWHAL_RDMA_GID_INDEX=0
NARWHAL_RDMA_ROCE_MODE=infiniband
```

[Fabric qualification inputs](../configuration/04-Deployment-Inputs.md#fabric-qualification-inputs) shows how to read each value from the host, and how to check that the verbs device exists there. Single-quote JSON values such as `NARWHAL_TRANSFER_DEVICES` and `NARWHAL_ENGINE_ARGS`: the shell reads `.env` when you load it, and strips unquoted double quotes, which leaves `[/dev/infiniband/uverbs0]`. Each engine needs only the verbs device of its HCA port; KV transfers do not use `/dev/infiniband/rdma_cm`.

## Checking the inputs with plan

Load the inputs and run `plan` with a new run directory:

```bash
set +x; set -a; . ./.env; set +a
narwhal deploy plan --run runs/deploy/first-deploy
```

`plan` names every missing or malformed input and exits 2 before it touches a host. It then logs in to each host and checks its systemd user manager, lingering and `systemd-run`, and Docker Compose on the primary router's host. It prints each stage and why `run` would run it, and exits 1 naming each host that failed a check. On a fleet with one router it also prints `Note: NARWHAL_STANDBY_ROUTER_SSH is unset, so the fleet runs one router with no standby, lease or load balancer: it has no router failover`.

## Running the deployment

```bash
narwhal deploy run --run runs/deploy/first-deploy
```

`run` prints each stage instance as it starts and passes, from `access` to `monitoring`, through the seven gates of [Deploying a fleet](../Deploy.md#deployment-sequence). The first run takes as long as hashing the checkpoint, starting the engines, measuring the fabric, profiling and calibrating, which can be hours. Keep other traffic off the engines until it ends.

When a stage fails, `run` prints its cause, the link to the gate section that covers it and its evidence directory:

```text
narwhal: deploy run: engine-check[engine-1] failed: node-1: check the image and plan exited 1; inspect ...
Recovery: https://athrael-soju.github.io/Narwhal/deploy/03-Validate-Engines/#preparing-checking-and-starting-each-engine
Evidence: runs/deploy/first-deploy/stages/engine-check/engine-1/attempt-1
```

Fix the cause and run the same command again. It resumes at the failed stage and skips every stage whose result still holds. To also run the capacity trial, add `--trial` with a trial file, as [Running the initial capacity trial](07-Serve-and-Measure.md#running-the-initial-capacity-trial) describes. The trial needs `NARWHAL_PREFIX_CACHING=false`.

## Checking the fleet with status and the dashboard

```bash
narwhal deploy status --run runs/deploy/first-deploy
```

`status` prints each stage's state, attempt and evidence directory, then checks every engine container, sidecar unit, router unit, HAProxy container, monitoring container and fabric route the run recorded. It exits 1 while the last run stopped at a failed stage, and 3 when a recorded process or route is gone or changed. Run `run` again in either case.

Clients send requests to `NARWHAL_LOAD_BALANCER_URL`, or to `NARWHAL_ROUTER_URL` on a fleet with one router. The router and HAProxy listen on the addresses in those URLs, and Prometheus and Grafana on the primary router's host at `127.0.0.1:9090` and `127.0.0.1:3000` by default, so the workstation needs one tunnel for each address, as [Tunnelling router, Prometheus, and Grafana to the workstation](07-Serve-and-Measure.md#tunnelling-router-prometheus-and-grafana-to-the-workstation) shows. With those tunnels open, send a completion through the router:

```bash
curl -fsS http://127.0.0.1:18000/v1/completions \
  -H 'content-type: application/json' \
  -d '{"model": "<served model name>", "prompt": "The capital of France is", "max_tokens": 16}'
```

The model is `NARWHAL_ENGINE_MODEL_NAME`, and the reply's text is in `choices[0].text`. On a router pair, clients use the load balancer, so send it to `http://127.0.0.1:18080` as well, which reaches the routers through HAProxy. [Completion requests](../http-api/01-Requests.md) lists the fields the router checks.

Then open `http://127.0.0.1:13000/d/narwhal-router/narwhal-orchestrator`. The **Router** tile counts the firing Narwhal page and warning alerts, so a healthy fleet shows **Alerts** 0. It leaves out `NarwhalWatchdog`, which always fires so that a dead man's switch can tell Prometheus is evaluating the rules. A higher count means an alert fires, and the Prometheus alerts page, `http://127.0.0.1:19090/alerts`, names it. The dashboard's [Deployment row](../observability/05-Dashboard.md#deployment) shows each stage of the last run, the fabric margins, the attestation generations and the supervisor restarts. Set `NARWHAL_ALERTMANAGER_URL` to deliver its alerts, as [Monitor](../operate/02-Monitor.md) describes.

Grafana and Prometheus keep their data across `down`, and the **Fleet** selector opens on the first fleet they hold. If the dashboard shows an earlier fleet, with its engines at N/A and its router down, pick yours in **Fleet**, or open `http://127.0.0.1:13000/d/narwhal-router/narwhal-orchestrator?var-fleet=<NARWHAL_FLEET_NAME>`.

## Stopping the fleet with down

```bash
narwhal deploy down --run runs/deploy/first-deploy
```

`down` stops the monitoring containers, HAProxy, the routers, the sidecars and the engine containers that the run started, each only while its recorded identity still matches. It keeps the monitoring volumes, the deployment directories on the hosts and the run directory, so a later `run` starts the fleet again from the stages that no longer hold.

After a host reboot, a new release, or to find a process's logs, see [After a host reboot](../Deploy.md#after-a-host-reboot), [Deploying a new release](../Deploy.md#deploying-a-new-release) and [Where each process logs](../Deploy.md#where-each-process-logs).

## Deploying on Kubernetes

On Kubernetes, a `NarwhalFleet` resource holds what `.env` holds on SSH hosts, and the fleet controller that the narwhal chart runs in the cluster takes it through the same stages, as gate Jobs, to a router pair behind HAProxy. You install two charts and create the Secrets the fleet names; the controller does the rest. [Deploying on Kubernetes](Kubernetes.md) covers each stage, the status, recovery and access.

### Preparing the cluster

The cluster admin provides:

- Kubernetes 1.30 or later, and `helm` and `kubectl` on the workstation.
- A GPU device plugin on every engine node, and on several nodes an RDMA device plugin, which hand each engine pod its GPUs and one HCA under the resource names the fleet gives. On each engine node, the RDMA resource must hold only the HCA the engines send KV through, and the engine pods and the fabric Jobs must be able to hold it at once, as [Cluster requirements](Kubernetes.md#cluster-requirements) describes. [An RDMA resource from the generic device plugin](Kubernetes.md#an-rdma-resource-from-the-generic-device-plugin) gives a plugin configuration that does this.
- A ReadWriteMany storage class for the state volume that keeps the user and group of each file, and a PersistentVolumeClaim in the namespace for the checkpoint. For the `model` stage to fetch the checkpoint into it, the claim must be writable by the controller's user, `controller.runAsUser`. [Cluster requirements](Kubernetes.md#cluster-requirements) says what the state volume's storage must honour.
- A network plugin that enforces NetworkPolicy.
- The engine image, an HAProxy image, an image with `ib_write_bw` for the fabric Jobs, and Prometheus and Grafana images, in a registry the nodes pull from, each pinned by digest. The nodes also pull the Narwhal image from `ghcr.io`, or from your own registry on an [air-gapped cluster](#building-the-image-yourself). Any image with perftest's `ib_write_bw` and iproute2's `ip` serves for the fabric Jobs, such as one built `FROM ubuntu:24.04` with `apt-get install -y perftest iproute2`. The fabric probe Jobs of `discover` run `ip` from the same image. `make observe` pins Prometheus v3.14.0 and Grafana 13.2.1. The router pair is tested with HAProxy 3.0 (`haproxy:3.0`), pinned by digest in `fleet.images.haproxy`.

The model volume can also be a `hostPath`, `nfs` or `csi` volume once the admin allows it in the narwhal chart's values, as the [CRD chart](https://github.com/athrael-soju/Narwhal/blob/main/deploy/helm/narwhal-crds/README.md) describes.

### Writing the values file

The narwhal chart's values hold the state volume, the monitoring and, under `fleet`, the fleet itself. Keep the file with the workstation's other inputs, such as `config/helm/fleet.yaml`. For two engines on two nodes:

```yaml
runtimeClassNames: ["<GPU RuntimeClass>"]

state:
  storageClassName: <ReadWriteMany storage class>
  size: 200Gi

monitoring:
  enabled: true
  prometheus:
    image: <registry>/prometheus@sha256:<digest>
  grafana:
    image: <registry>/grafana@sha256:<digest>
    admin:
      secretName: grafana-admin
      userKey: user
      passwordKey: password

fleet:
  images:
    haproxy: <registry>/haproxy@sha256:<digest>
    fabric: <registry>/perftest@sha256:<digest>
  engines:
    image: <registry>/engine@sha256:<digest>
    model:
      name: <served model name>
      treeSha256: <model_tree_sha256>
      fetch:
        source: hf://<owner>/<name>
        revision: <full commit hash>
        tokenSecret:
          name: model-token
          key: token
    modelVolume:
      persistentVolumeClaim:
        claimName: models
    resources:
      gpu: <GPU resource name>
      rdma: <RDMA resource name>
      runtimeClassName: <GPU RuntimeClass>
    ports:
      engine: 8001
      attestation: 9001
      sideChannel: 5601
      ucxTcpPortRange: 20000-20099
    nodes:
      - node: <node-a>
        fabricInterface: <interface>
        rdma:
          gidIndex: <GID index>
          roceMode: <v2, v1 or infiniband>
      - node: <node-b>
        fabricInterface: <interface>
        rdma:
          gidIndex: <GID index>
          roceMode: <v2, v1 or infiniband>
    apiKeySecret:
      name: engine-key-v1
      key: key
    launch:
      - name: NARWHAL_TRANSFER_TRANSPORT
        value: ucx_rdma
      - name: NARWHAL_TRANSFER_NET_DEVICES
        value: mlx5_0:1
      - name: NARWHAL_TRANSFER_DEVICES
        value: '["/dev/infiniband/uverbs0"]'
  slo:
    ttftS: "<seconds>"
    tpotS: "<seconds>"
    routerOverheadS: "0.05"
  firstTokenMarginS: "0.1"
  profiling:
    prefillLens: [1024, 1300, 2300, 4096, 4300, 8192, 8300, 12300]
    decodeInputLens: [512, 4096, 8192]
    warmupRequests: 2
  calibration:
    inputTokens: [256, 8192, 16382]
    samples: 100
    observationTimeoutS: "20"
  fabric:
    workload:
      promptTokens: 1024
      handoffsPerS: "1"
      burst: 1
      transferBudgetS: "1"
      headroom: "1.25"
    testPort: 5201
  controlTokenSecret:
    name: router-token-v1
    key: token
```

The released chart sets `images.narwhal` to the release's Narwhal image by digest. The controller runs it, and so do the routers, gate Jobs and sidecars it makes; the fleet names only the engine, HAProxy and fabric images. The routers keep their journal and handoff state on their own nodes, and two engines on two nodes stop serving when either node is lost; [Node loss](Kubernetes.md#node-loss) gives the layout that survives one. Each node's `fabricInterface` is the interface on the node that carries KV, since the engine pods run on the host network. Engines on several nodes transfer KV over `ucx_rdma` unless the fleet sets `NARWHAL_TRANSFER_TRANSPORT` to `ucx_tcp`, and `NARWHAL_TRANSFER_NET_DEVICES` names the HCA and port, the HCA the RDMA resource holds on each node; give an engine whose node names its HCA differently its own `NARWHAL_NODE_<n>_TRANSFER_NET_DEVICES` and `NARWHAL_NODE_<n>_TRANSFER_DEVICES` in `launch`, such as `mlx5_1:1` and `'["/dev/infiniband/uverbs1"]'`. Discovery refuses a `ucx_rdma` engine without `NARWHAL_TRANSFER_DEVICES`, although each pod opens the HCA its RDMA resource hands it. `fabric-budget` needs `rdma.gidIndex` and `rdma.roceMode` for each engine; [Fabric qualification inputs](../configuration/04-Deployment-Inputs.md#fabric-qualification-inputs) shows how to read them.

On nodes whose default container runtime exposes no GPUs, name the GPU RuntimeClass in both places: the chart's `runtimeClassNames` allows it, and `engines.resources.runtimeClassName` uses it. Leave both out where the default runtime exposes the GPUs.

`engines.model.fetch` has the `model` stage fetch the checkpoint into the model volume with a Job, as [Fetching the checkpoint into the model volume](Kubernetes.md#fetching-the-checkpoint-into-the-model-volume) describes; `source` is a `hf://` repository with its commit hash in `revision`, or an `s3://` prefix. Make the token's Secret first, with `kubectl create secret generic model-token --namespace narwhal --from-file=token=<file>`, and leave `tokenSecret` out for a public source. To stage the checkpoint by hand instead, leave `fetch` out, and compute `treeSha256` on a node that sees the checkpoint, as [Staging and identifying the checkpoint](01-Discover.md#staging-and-identifying-the-checkpoint) shows for a host. For a `hostPath` model volume, also set `modelVolumeSources: [hostPath]` and `modelHostPathPrefixes: ["<parent directory>"]` in the values, which allow it. Without GPU IDs, each engine takes every GPU of its node; add `NARWHAL_GPU_IDS` to `engines.launch` to give it fewer, and `NARWHAL_NODE_<n>_GPU_IDS` to engines that share a node. The profiling, calibration and fabric values are the starting points of the SSH inputs above, and the [NarwhalFleet reference](NarwhalFleet.md) lists every field. Change `fleet.profiling.prefillLens` in the same cases as `NARWHAL_PROFILE_PREFILL_LENS`, including a prefill fit error from `profile`, which [Profiling idle engines](06-Profile-and-Preflight.md#profiling-idle-engines) covers.

### Installing and following the fleet

Each release publishes both charts and the Narwhal image to GitHub's container registry, and the released narwhal chart names that image by digest. Install the charts at the version of the `narwhal-inference` package you installed; you need no checkout and no image build.

Check first that Narwhal's release workflow signed all three. Read the image's digest from the chart:

```bash
helm show values oci://ghcr.io/athrael-soju/charts/narwhal --version <version> | grep -A3 '^images:'
```

Then verify the signatures with cosign v3:

```bash
cosign verify ghcr.io/athrael-soju/narwhal@sha256:<digest> \
  ghcr.io/athrael-soju/charts/narwhal:<version> ghcr.io/athrael-soju/charts/narwhal-crds:<version> \
  --certificate-identity-regexp '^https://github\.com/athrael-soju/Narwhal/\.github/workflows/release\.yml@refs/heads/main$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

cosign fails unless each signature's certificate names the release workflow running on `main` and the signature is in Sigstore's transparency log. The same flags with `cosign verify-attestation --type spdxjson` check the image's SBOM, and `gh attestation verify oci://ghcr.io/athrael-soju/narwhal@sha256:<digest> --repo athrael-soju/Narwhal` checks its SLSA build provenance.

Create the namespace and the Secrets the values name, render the dashboard, then install both charts:

```bash
kubectl create namespace narwhal
kubectl label namespace narwhal pod-security.kubernetes.io/enforce=privileged
kubectl create secret generic router-token-v1 --namespace narwhal \
  --from-literal=token="$(python -c 'import secrets; print(secrets.token_hex(32))')"
kubectl create secret generic engine-key-v1 --namespace narwhal \
  --from-literal=key="$(python -c 'import secrets; print(secrets.token_hex(32))')"
kubectl create secret generic grafana-admin --namespace narwhal --from-literal=user=admin \
  --from-literal=password="$(python -c 'import secrets; print(secrets.token_urlsafe(24))')"
python -m narwhal.observability.stack.chart_dashboard config/helm/dashboard.json
helm install narwhal-crds oci://ghcr.io/athrael-soju/charts/narwhal-crds --version <version> \
  --namespace narwhal-system --create-namespace
helm install narwhal oci://ghcr.io/athrael-soju/charts/narwhal --version <version> \
  --namespace narwhal --values config/helm/fleet.yaml \
  --set-file monitoring.grafana.dashboard=config/helm/dashboard.json
```

The CRD is cluster-wide, so its release record goes in a namespace of its own, `narwhal-system` here, and outlives the fleet's. The namespace label is needed only where the cluster enforces the Pod Security `baseline` level by default. After the second install, the controller runs every stage with no other command. Follow it:

```bash
kubectl get narwhalfleet --namespace narwhal --watch
```

`STAGE` names the stage that runs, and `READY` turns `True` and `SERVING` `true` once `router-start` passes. The first pass takes as long as hashing the checkpoint, starting the engines, measuring the fabric, profiling and calibrating, which can be hours. `kubectl describe narwhalfleet fleet --namespace narwhal` shows whether the fleet is `Stalled`, with the stage and its failure, and [Recovery](Kubernetes.md#recovery) says what clears a stall.

Reach Grafana, Prometheus and the fleet from the workstation, each in its own terminal. Port-forwarding needs get on services and create on `pods/portforward` in the namespace, which the workstation identity of [`narwhal deploy`](../cli/Deploy.md#on-a-kubernetes-cluster) does not hold; that page gives a Role for it.

```bash
kubectl port-forward --address 127.0.0.1 --namespace narwhal svc/grafana 13000:3000
kubectl port-forward --address 127.0.0.1 --namespace narwhal svc/prometheus 19090:9090
kubectl port-forward --address 127.0.0.1 --namespace narwhal svc/haproxy 18000:8000
```

If a local port is taken, `kubectl port-forward` without `--address 127.0.0.1` may bind only `[::1]` and print only that line; `http://127.0.0.1:<port>` then reaches another service. With the flag, it fails instead.

Open `http://127.0.0.1:13000/d/narwhal-router/narwhal-orchestrator`, sign in with the login in `grafana-admin`, and send completions to `http://127.0.0.1:18000/v1/completions`.

To stop the fleet and keep its volumes, set `fleet.stopped: true` in the values and run `helm upgrade` with the chart and flags of the install. Set it back to `false` to start the fleet again. `helm uninstall narwhal --namespace narwhal` deletes the fleet, and the garbage collector deletes the engines, the routers, HAProxy and the Jobs. The state claim, the router claims, the Leases, the admission policy and the CRD stay, as [Recovery](Kubernetes.md#recovery) lists. Once the namespace runs no fleet, delete the namespace, which takes the claims, the Leases and the Secrets with it, then the admission policy and its binding:

```bash
kubectl delete namespace narwhal
kubectl delete validatingadmissionpolicybinding narwhal-narwhal
kubectl delete validatingadmissionpolicy narwhal-narwhal
```

### Building the image yourself

A cluster that cannot reach `ghcr.io` runs a Narwhal image from your own registry. Build it from a checkout at the release tag, push it, and note the digest the push prints:

```bash
git clone --branch v<version> https://github.com/athrael-soju/Narwhal
cd Narwhal
docker build -t <registry>/narwhal:<version> .
docker push <registry>/narwhal:<version>
```

Install both charts from the checkout, with the image by digest:

```bash
helm install narwhal-crds deploy/helm/narwhal-crds --namespace narwhal-system --create-namespace
helm install narwhal deploy/helm/narwhal --namespace narwhal --values config/helm/fleet.yaml \
  --set images.narwhal=<registry>/narwhal@sha256:<digest> \
  --set-file monitoring.grafana.dashboard=config/helm/dashboard.json
```

The chart in the checkout has no default image, so the install fails without `images.narwhal`. You can instead copy the published image and charts into your registry, with a tool such as `crane copy` and `helm pull`, once they verify as above. The copy keeps the image's digest, so set `images.narwhal` to `<registry>/narwhal@sha256:<digest>` with the published digest.

### One node and several nodes

On several nodes, each entry of `fleet.engines.nodes` names the node its engine runs on, and a topology spread constraint keeps the two router pods on different nodes whenever more than one node can take them, so losing one node leaves a router. The values file above is that layout.

On one node, the routers both run on that node, and both entries of `fleet.engines.nodes` name it. Engine pods run on the node's host network, so the second engine takes its own ports, as `NARWHAL_NODE_2_ENGINE_PORT` and its neighbours do on one SSH host, and each engine takes its own GPUs. The engines send KV to each other over `ucx_tcp` through the node's network, as engines on one SSH host do, so they request no HCA and need no RDMA device plugin. Replace `nodes` in the values file above, set `launch` to the transport, the GPU IDs and a context of 8,192 tokens, set `fleet.calibration.inputTokens` to `[256, 4096, 8190]`, and leave out `engines.resources.rdma`:

```yaml
    nodes:
      - node: <node-a>
        fabricInterface: <interface>
      - node: <node-a>
        fabricInterface: <interface>
        ports:
          engine: 8002
          attestation: 9002
          sideChannel: 5602
          ucxTcpPortRange: 20100-20199
    launch:
      - name: NARWHAL_TRANSFER_TRANSPORT
        value: ucx_tcp
      - name: NARWHAL_NODE_1_GPU_IDS
        value: "0"
      - name: NARWHAL_NODE_2_GPU_IDS
        value: "1"
      - name: NARWHAL_CONTEXT_LENGTH
        value: "8192"
```

Over `ucx_tcp`, the first token of a long prompt waits for its KV to cross TCP, so the calibrated first-token deadline grows with the longest calibration length. With the lengths of the values file above, up to 16,382 tokens, a small model on one node calibrated a deadline of about 1.9 s, and preflight's `slo` gate failed a 2 s TTFT target:

```text
first-token deadline 1.993s + n1 prefill of 16382 tokens 0.088s + router overhead 0.050s = 2.130s exceeds slo.ttft_s 2.000s
```

The shorter context and calibration above fit that target. On SGLang, whose live context is six tokens shorter, make the longest length 8,184. If the `slo` gate still fails, [When the first-token budget fails](06-Profile-and-Preflight.md#when-the-first-token-budget-fails) says what to change next. Editing the values and running `helm upgrade` clears the stall, and a changed context reruns the fleet from `discover`.

The device plugin picks which GPUs each pod gets, so the GPU IDs set how many each engine takes. Each engine runs with `UCX_TLS=tcp,sm,self,cuda_copy` and `UCX_SHM_DEVICES=none`: GPU IPC (`cuda_ipc`) between pods needs the host's IPC namespace, which the admission policy refuses, and the pods share no memory. With no second node there is no fabric edge for `fabric-edge` to measure. The controller refuses a fleet whose engines on one node share a port. The sidecars publish no HCA, so preflight's `hca` gate does not apply and the node needs no readable HCA port counters, which many nodes cannot expose. `ucx_rdma` on one node still works where the node's counters are readable, as [Cluster requirements](Kubernetes.md#cluster-requirements) lists. [Needs verification: task 22, `ucx_rdma` on one node with readable HCA port counters]
