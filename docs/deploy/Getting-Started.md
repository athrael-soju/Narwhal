---
description: Take a new Narwhal fleet from bare hosts to serving with narwhal deploy, on one SSH host, several SSH hosts, or a Kubernetes cluster of one node or several.
---

# Getting started

This page takes a fleet from hosts with nothing of Narwhal's on them to a serving fleet you can watch on the dashboard. Pick a layout:

| Layout | Engines | Routers |
| --- | --- | --- |
| [One SSH host](getting-started/SSH-One-Host.md) | Two or more engines on one host, each with its own GPUs | One router on the same host, with no failover |
| [Two or more SSH hosts](getting-started/SSH-Two-Hosts.md) | Engines on two or more hosts | A primary and a standby router on two hosts, behind HAProxy, electing the primary through a witness or a shared lease file. Or one router, with no failover |
| [One Kubernetes node](getting-started/Kubernetes-One-Node.md) | Two engine pods on one node, each with its own GPUs and ports, sending KV over TCP | A router pair, both on that node |
| [Two or more Kubernetes nodes](getting-started/Kubernetes-Two-Nodes.md) | Engine pods on two or more nodes, sending KV over RDMA | A router pair on two different nodes |

Each layout's page starts from `narwhal deploy init`, which writes the fleet from read-only inspection of the SSH hosts or from the cluster's nodes, and from the model's configuration. Each page also links its reference layout under [`deploy/layouts`](https://github.com/athrael-soju/Narwhal/tree/main/deploy/layouts), the file `init` writes for that layout with each value of your site left as `CHANGE-ME`. The sections below cover what both SSH layouts share: preparing the workstation and the hosts, the fleet file `init` writes, which you can also write by hand, and running and watching the fleet.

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

`narwhal deploy` checks every host key against this file and never adds one. Add the jump host's key too when you reach the hosts through one, which `spec.ssh.jump` names. The jump connection authenticates with a key or the SSH agent. Load a key that has a passphrase into the agent first, since key authentication never prompts.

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
- The engine image, loaded under the same image ID on every engine host. Print the ID on each engine host, and set `spec.engines.image` to it once every host prints the same one:

    ```bash
    docker image inspect --format '{{.Id}}' <image>
    ```

- The checkpoint at `spec.ssh.modelDir`. The simplest way is to name its source in `spec.engines.model.fetch`, and the `model` stage fetches it once on the workstation and copies it to every engine host, as [Fetching the checkpoint](01-Discover.md#fetching-the-checkpoint) describes. The parent of `spec.ssh.modelDir` must then be writable by the SSH user. Otherwise, stage it by hand on every engine host, as [Staging and identifying the checkpoint](01-Discover.md#staging-and-identifying-the-checkpoint) describes.
- The directory `spec.ssh.runDir`.
- A firewall that lets the routers reach each engine and attestation port, lets the engines reach each other's KV side-channel ports and UCX port range, and lets the hosts reach each other's `spec.fabric.testPort`, 5201 by default, on the fabric addresses.

On the primary router's host, Docker Compose v2, the `docker-compose-plugin` package, for the monitoring stack. `plan` checks for it.

For a router pair, on both router hosts, a firewall that lets each router and HAProxy reach both routers' ports, and clients reach the load balancer's. With the default witness lease, also:

- Port 8470 on the witness host open to both router hosts, and to nothing else.
- Clocks within 30 seconds of each other on the router hosts and the witness host, kept by NTP or chrony.

With `spec.ssh.lease.kind: file`, instead, on both router hosts:

- The lease directory, the directory of `spec.ssh.lease.path`, mounted from shared storage at the same path, writable by the SSH user, and mounted again at boot. On NFS, mount it and create the lease directory as [Mount options for the lease](07-Serve-and-Measure.md#mount-options-for-the-lease) shows, with the options that `lease-check` checks.
- Clocks within one second of each other, kept by NTP or chrony. `lease-check` measures the skew.

A router pair also needs Docker on the load balancer's host, which is the primary router's host unless `spec.ssh.loadBalancer.host` names another.

## Writing the fleet file

`narwhal deploy` reads every input from one [NarwhalFleet](NarwhalFleet.md) file, and the secrets from a second file the first one names. Keep both in the ignored `config/` directory. A source checkout holds `config/fleet.example.yaml` to copy. Every field the reference does not mark required has a default, which it states. For one host with two engines, each on its own GPU, write `config/fleet.yaml`:

```yaml
apiVersion: narwhal.example.com/v1alpha1
kind: NarwhalFleet
metadata:
  name: fleet
spec:
  engines:
    image: sha256:<image ID>
    model:
      name: <served model name>
      treeSha256: <model_tree_sha256>
      # Where the model stage fetches the checkpoint from; leave fetch out to stage it by hand
      fetch:
        source: hf://<owner>/<name>
        revision: <full commit hash>
    fabricInterface: <interface>
    nodes:
      - node: host-a
      - node: host-a
    launch:
      - name: NARWHAL_NODE_1_GPU_IDS
        value: "0"
      - name: NARWHAL_NODE_2_GPU_IDS
        value: "1"
  slo:
    ttftS: "<seconds>"
    tpotS: "<seconds>"
  calibration:
    inputTokens: [256, 8192, 16382]
  ssh:
    knownHosts: config/ssh.known_hosts
    secretsFile: config/fleet-secrets.yaml
    hosts:
      - name: host-a
        destination: deploy@<host-a>
    router:
      url: http://<host address>:8000
    package:
      wheel: dist/narwhal_inference-<version>-py3-none-any.whl
      wheelSha256: <wheel SHA-256>
      requirements: requirements.lock
      requirementsSha256: <lock SHA-256>
    modelDir: /srv/models/<model>
    runDir: /srv/narwhal/runs
    monitoring:
      fleetName: first-fleet
```

Then write the secrets file, `config/fleet-secrets.yaml`, at mode 0600, the name `init` gives it. It holds the router's [control token](../HTTP-API.md#control-token), generated once per fleet:

```bash
umask 077
printf 'routerToken: %s\n' "$(python -c 'import secrets; print(secrets.token_hex(32))')" > config/fleet-secrets.yaml
```

`narwhal deploy` refuses a secrets file that is not a regular file you own, or that other users can read or write. It also takes `engineKey`, the engine API key, `modelToken`, the access token of a private `spec.engines.model.fetch` source, and `sshPasswords`, a map from a host's name to its SSH password. Without a password, a host's connection uses a key or the SSH agent. No secret goes in the fleet file.

Engine `n`, counted from 1 in `nodes`, takes engine port `8000+n`, attestation port `9000+n`, side-channel port `5600+n` and the UCX TCP ports from `20000+100(n-1)`, so engines on one host never share a port. Set `spec.engines.ports`, or `ports` in an entry of `nodes`, to choose others. The fabric workload, profiling and calibration take the defaults the reference lists; the file above changes only the calibration lengths, for a live context of 16,384 tokens.

The profiling and calibration lengths suit engines whose live context is 16,384 tokens; [Profile engines and run preflight](06-Profile-and-Preflight.md) explains how to choose them, and [Setting production SLOs](../measure/02-Targets-and-Freeze.md#setting-production-slos) the SLO targets. The default prefill lengths, `spec.profiling.prefillLens`, start at 1,024 tokens because a small model on a fast GPU can show a step in prefill time below that, which fails the prefill fit. Change them when the prompts you serve fall outside 1,024 to 12,300 tokens, or when the engines' live context is shorter, since the sweep drops the lengths that do not fit. If `profile` fails with a prefill fit error, change the lengths as [Profiling idle engines](06-Profile-and-Preflight.md#profiling-idle-engines) describes. A fleet on one host has no fabric edges to measure, and preflight checks the transfers between its engines.

The longest calibration length must leave two output tokens within each engine's live context. An SGLang engine reports a live context six tokens below its `NARWHAL_CONTEXT_LENGTH`, so with a context length of 16,384 set `spec.calibration.inputTokens` to `[256, 8192, 16376]`. If `profile` fails with `insufficient complete-cohort intervals`, shorten the decode lengths as [Profiling idle engines](06-Profile-and-Preflight.md#profiling-idle-engines) describes.

The default router overhead, `spec.slo.routerOverheadS` of 0.05 s, and first-token margin, `spec.firstTokenMarginS` of 0.1 s, are starting values. `router-start` measures the overhead in five rounds and fails when the median round exceeds `spec.slo.routerOverheadS`. Preflight's [`slo` gate](../cli/Check.md#the-slo-gate) fails when the calibrated first-token deadline plus the margin, the slowest prefill of the longest calibrated input and the overhead add up to more than `spec.slo.ttftS`. [When the first-token budget fails](06-Profile-and-Preflight.md#when-the-first-token-budget-fails) says what to change.

For several hosts, give each engine its own host and add the standby router and the load balancer. Engines on different hosts can keep one set of ports:

```yaml
spec:
  engines:
    ports:
      engine: 8001
      attestation: 9001
      sideChannel: 5601
      ucxTcpPortRange: 20000-20099
    nodes:
      - node: host-a
      - node: host-b
    launch:
      - name: NARWHAL_GPU_IDS
        value: "0"
  ssh:
    hosts:
      - name: host-a
        destination: deploy@<host-a>
      - name: host-b
        destination: deploy@<host-b>
    router:
      url: http://<host-a address>:8000
    standby:
      host: host-b
      url: http://<host-b address>:8000
    loadBalancer:
      url: http://<host-a address>:8080
```

Without GPU IDs, each engine takes every GPU on its host, with tensor parallelism set to that count. `NARWHAL_GPU_IDS` of `0` gives each engine the host's first GPU. The primary router runs on `spec.ssh.router.host`, which defaults to engine 1's host, and HAProxy on the same host unless `spec.ssh.loadBalancer.host` names another. HAProxy runs `spec.images.haproxy`, which defaults to the image the shipped `haproxy.cfg` is tested with. The routers elect their primary through `narwhal-witness`, which runs on `spec.ssh.lease.witnessHost`, or on the load balancer's host when that is unset. The pair keeps serving while the load balancer's host, the witness's host and one router host remain, so this pair survives the loss of `host-b` but not of `host-a`. To survive the loss of either router host, put the load balancer on a third host with `spec.ssh.loadBalancer.host`; the witness follows it there. A lease file on shared storage replaces the witness, as [Router pair](../configuration/04-Deployment-Inputs.md#router-pair) shows, but the load balancer's host is still needed. `init` on two hosts leaves `witnessHost` as `CHANGE-ME` instead, as [Two or more SSH hosts](getting-started/SSH-Two-Hosts.md#setting-the-placeholders) describes. Leave out `spec.ssh.standby` and the pair's fields for one router on several hosts.

For KV over RDMA, also name each engine's HCA port and devices, and the GID index and RoCE mode. For example, with engine 1 on port 1 of `mlx5_0` and engine 2 on port 1 of `mlx5_1`, on an InfiniBand link:

```yaml
spec:
  engines:
    rdma:
      gidIndex: 0
      roceMode: infiniband
    launch:
      - name: NARWHAL_TRANSFER_TRANSPORT
        value: ucx_rdma
      - name: NARWHAL_NODE_1_TRANSFER_NET_DEVICES
        value: mlx5_0:1
      - name: NARWHAL_NODE_1_TRANSFER_DEVICES
        value: '["/dev/infiniband/uverbs0"]'
      - name: NARWHAL_NODE_2_TRANSFER_NET_DEVICES
        value: mlx5_1:1
      - name: NARWHAL_NODE_2_TRANSFER_DEVICES
        value: '["/dev/infiniband/uverbs1"]'
```

[Fabric qualification inputs](../configuration/04-Deployment-Inputs.md#fabric-qualification-inputs) shows how to read each value from the host, and how to check that the verbs device exists there. Quote JSON values such as `NARWHAL_TRANSFER_DEVICES` and `NARWHAL_ENGINE_ARGS` with single quotes, so YAML keeps them as strings. Each engine needs only the verbs device of its HCA port; KV transfers do not use `/dev/infiniband/rdma_cm`.

If you have a `.env` from an earlier release, `narwhal deploy convert-env` writes both files from it, as [Moving from an .env to a fleet file](../operate/04-Upgrade-and-Validate.md#moving-from-an-env-to-a-fleet-file) describes.

## Checking the inputs with plan

Run `plan` with the fleet file and a new run directory:

```bash
narwhal deploy plan --fleet config/fleet.yaml --run runs/deploy/first-deploy --model models/<model>
```

`--model` names a copy of the model's directory, or its `config.json`, on the workstation. With it, `plan` first [estimates the first-token budget](06-Profile-and-Preflight.md#estimating-the-budget-before-the-run) and exits 1 when it cannot fit `spec.slo.ttftS`.

`plan` names every missing or malformed field and exits 2 before it touches a host. It also exits 2 when the environment still sets a deployment variable such as `NARWHAL_TTFT_S`, naming the field to move it to, so unset an old `.env` you loaded. It then logs in to each host and checks its systemd user manager, lingering and `systemd-run`, and Docker Compose on the primary router's host. It prints each stage and why `run` would run it, and exits 1 naming each host that failed a check. On a fleet with one router it also prints `Note: spec.ssh.standby is unset, so the fleet runs one router with no standby, lease or load balancer: it has no router failover`.

## Running the deployment

```bash
narwhal deploy run --fleet config/fleet.yaml --run runs/deploy/first-deploy
```

`run` prints each stage instance as it starts and passes, from `access` to `monitoring`, through the seven gates of [Deploying a fleet](../Deploy.md#deployment-sequence). The first run takes as long as hashing the checkpoint, starting the engines, measuring the fabric, profiling and calibrating, which can be hours. Keep other traffic off the engines until it ends.

When a stage fails, `run` prints its cause, the link to the gate section that covers it and its evidence directory:

```text
narwhal: deploy run: engine-check[engine-1] failed: node-1: check the image and plan exited 1; inspect ...
Recovery: https://athrael-soju.github.io/Narwhal/deploy/03-Validate-Engines/#preparing-checking-and-starting-each-engine
Evidence: runs/deploy/first-deploy/stages/engine-check/engine-1/attempt-1
```

Fix the cause and run the same command again. It resumes at the failed stage and skips every stage whose result still holds. To also run the capacity trial, add `--trial` with a trial file, as [Running the initial capacity trial](07-Serve-and-Measure.md#running-the-initial-capacity-trial) describes. The trial needs a `NARWHAL_PREFIX_CACHING` entry of `"false"` in `spec.engines.launch`.

## Checking the fleet with status and the dashboard

```bash
narwhal deploy status --fleet config/fleet.yaml --run runs/deploy/first-deploy
```

`status` prints each stage's state, attempt and evidence directory, then checks every engine container, sidecar unit, router unit, HAProxy container, monitoring container and fabric route the run recorded. It exits 1 while the last run stopped at a failed stage, and 3 when a recorded process or route is gone or changed. Run `run` again in either case.

Clients send requests to `spec.ssh.loadBalancer.url`, or to `spec.ssh.router.url` on a fleet with one router. The router and HAProxy listen on the addresses in those URLs, and Prometheus and Grafana on the primary router's host at `127.0.0.1:9090` and `127.0.0.1:3000` by default, so the workstation needs one tunnel for each address, as [Tunnelling router, Prometheus, and Grafana to the workstation](07-Serve-and-Measure.md#tunnelling-router-prometheus-and-grafana-to-the-workstation) shows. With those tunnels open, send a completion through the router:

```bash
curl -fsS http://127.0.0.1:18000/v1/completions \
  -H 'content-type: application/json' \
  -d '{"model": "<served model name>", "prompt": "The capital of France is", "max_tokens": 16}'
```

The model is `spec.engines.model.name`, and the reply's text is in `choices[0].text`. On a router pair, clients use the load balancer, so send it to `http://127.0.0.1:18080` as well, which reaches the routers through HAProxy. [Completion requests](../http-api/01-Requests.md) lists the fields the router checks.

Then open `http://127.0.0.1:13000/d/narwhal-router/narwhal-orchestrator`. The **Router** tile counts the firing Narwhal page and warning alerts, so a healthy fleet shows **Alerts** 0. It leaves out `NarwhalWatchdog`, which always fires so that a dead man's switch can tell Prometheus is evaluating the rules. A higher count means an alert fires, and the Prometheus alerts page, `http://127.0.0.1:19090/alerts`, names it. The dashboard's [Deployment row](../observability/05-Dashboard.md#deployment) shows each stage of the last run, the fabric margins, the attestation generations and the supervisor restarts. Set `spec.ssh.monitoring.alertmanagerUrl` to deliver its alerts, as [Monitor](../operate/02-Monitor.md) describes.

Grafana and Prometheus keep their data across `down`, and the **Fleet** selector opens on the first fleet they hold. If the dashboard shows an earlier fleet, with its engines at N/A and its router down, pick yours in **Fleet**, or open `http://127.0.0.1:13000/d/narwhal-router/narwhal-orchestrator?var-fleet=<fleet name>`, with the name `spec.ssh.monitoring.fleetName` gives.

## Stopping the fleet with down

```bash
narwhal deploy down --fleet config/fleet.yaml --run runs/deploy/first-deploy
```

`down` stops the monitoring containers, HAProxy, the routers, the sidecars and the engine containers that the run started, each only while its recorded identity still matches. It keeps the monitoring volumes, the deployment directories on the hosts and the run directory, so a later `run` starts the fleet again from the stages that no longer hold.

After a host reboot, a new release, or to find a process's logs, see [After a host reboot](../Deploy.md#after-a-host-reboot), [Deploying a new release](../Deploy.md#deploying-a-new-release) and [Where each process logs](../Deploy.md#where-each-process-logs).
