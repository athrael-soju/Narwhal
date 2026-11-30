---
description: Deploy a Narwhal fleet on the SSH GPU hosts you list, from narwhal deploy init to a first completion.
---

# SSH hosts

This page deploys a fleet on every SSH host you list, with the same commands for one host or several. `discover` places the engines on the hosts, two on a host with two GPUs or more and one on each host of several, and one router runs on engine 1's host. One router has no failover; on three hosts or more, `init --router-pair` adds a standby, as [Adding a router pair](#adding-a-router-pair) shows. [Deploying a fleet](../../Deploy.md) covers each stage, and the [NarwhalFleet reference](../NarwhalFleet.md) lists every field.

Prepare each host as [Preparing SSH hosts](../Getting-Started.md#preparing-ssh-hosts) lists: Docker, the GPU driver and container runtime, and the checkpoint at one path on every engine host, unless the `model` stage fetches it. Each host must accept a key or the SSH agent, since `init` asks for no password.

## Installing and trusting the hosts

On the workstation, install the release and write the known-hosts file:

```bash
python3 -m venv .venv && . .venv/bin/activate
python -m pip install 'narwhal-inference==<version>'
ssh-keyscan -t ed25519 <host-a> <host-b> > ssh.known_hosts
ssh-keygen -lf ssh.known_hosts
```

Compare each fingerprint with one from a source you trust, such as the provider console, before you go on. [Preparing the workstation](../Getting-Started.md#preparing-the-workstation) covers a jump host and a port other than 22.

## Deploying in one command

```bash
narwhal deploy run --hosts deploy@<host-a>,deploy@<host-b> --known-hosts ssh.known_hosts --model /srv/models/<model> --engine-key
```

With no fleet file in the directory, `run` writes `narwhal-fleet.yaml` and its secrets file as `init` does below, checks each host as `plan` does, and runs every stage to a serving router with monitoring. A terminal shows the run as it goes, as [In a terminal](../../cli/Deploy.md#in-a-terminal) describes. Run `narwhal deploy run` again, with no options, to resume a run that stopped or to redeploy.

Add `--gpus-per-engine 1` on a host with several GPUs to run one engine on each. Without it, `discover` places two engines on one host and one on each of several, each with an equal share of its host's GPUs.

The sections below take the same steps one at a time, for when you want to read the fleet file or check the hosts before anything runs.

## Writing the fleet with init

```bash
narwhal deploy init --hosts deploy@<host-a>,deploy@<host-b> --known-hosts ssh.known_hosts \
  --model /srv/models/<model> --engine-key
```

`init` reads the manifest of the installed release from its GitHub release. On each host it pulls the release's `narwhal-host` image and checks its ID against the manifest, creates `~/narwhal/runs` for the engines' runs, and inspects the host from the image: its GPUs, interfaces, default route and HCA ports, `config.json` in the `--model` directory, and the checkpoint's tree digest. It refuses a host without the checkpoint there, or whose checkpoint differs from the first host's, naming the first file that differs.

It writes `narwhal-fleet.yaml` with every value `plan` needs, each under a comment that names its source:

- `spec.release`, the installed release and its manifest's SHA-256, and `spec.engines.image`, the release's tested engine image for the backend.
- `spec.engines.model`, named after the `--model` directory, with the tree digest the hosts share.
- `spec.ssh.router.url`, port 8000 at the address of engine 1's host's default route.
- `spec.ssh.modelDir` and `spec.ssh.runDir` on the hosts. When the SSH users' homes differ, `spec.ssh.engines` gives each engine the directories below its own host's home.
- The context, `NARWHAL_CONTEXT_LENGTH`: the model's or 16,384 tokens, whichever is shorter, and 8,192 at most when the engines send KV over `ucx_tcp`. The calibration lengths fit it.
- With `--backend sglang`, `NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB` at 2 as a starting value: the CUDA graph memory each engine reserves when it switches to decode. Raise it for a model whose decode graphs need more.

It writes no engine topology and no SLO targets. `discover` derives the engines from the hosts on every run, as [Engine topology](../../configuration/04-Deployment-Inputs.md#engine-topology) describes, and `init` prints what it will be. `fleet-limits` derives the SLO targets from the measured fleet, as [Deriving the targets](../06-Profile-and-Preflight.md#deriving-the-targets) describes. To read a whole file `init` writes, see the reference layout [`deploy/layouts/ssh/fleet.yaml`](https://github.com/athrael-soju/Narwhal/blob/main/deploy/layouts/ssh/fleet.yaml), written for two hosts with two GPUs and an HCA each.

`init` also writes `narwhal-fleet-secrets.yaml` at mode 0600, which `spec.ssh.secretsFile` names: `routerToken`, a new control token, and with `--engine-key`, `engineKey`, a new engine API key. It prints neither. For a host that logs in with a password, add `sshPasswords: {node-1: <password>}` to it.

To have the `model` stage fetch the checkpoint instead, give `--model hf://<owner>/<name>` or `s3://<bucket>/<prefix>`. `init` fetches it once into the workstation cache, `runs/models`, which the `model` stage reads, pins a Hub source to the commit `main` names, and writes the tree digest it found. The stage copies the tree to `~/narwhal/models/<name>` on each engine host. For a private source, `--model-token-env NAME` names the workstation variable that holds its token, which `init` writes to the secrets file as `modelToken`.

For a release that is not on GitHub, such as a pre-release or an air-gapped one, copy its `narwhal-release-manifest.json` and pass `--release-manifest FILE` to `init`, `plan` and `run`.

## Adding a router pair

On three hosts or more, add `--router-pair` to `init`:

```bash
narwhal deploy init --hosts deploy@<host-a>,deploy@<host-b>,deploy@<host-c> \
  --known-hosts ssh.known_hosts --model /srv/models/<model> --engine-key --router-pair
```

The standby router runs on the second host, and HAProxy and [`narwhal-witness`](../../cli/Witness.md), which grants the pair's lease, on the third. The third host needs no GPU and no checkpoint: list a small host with Docker, and `init` marks it `engines: false`, places no engine on it and gives it HAProxy and the witness wherever it comes in `--hosts`. Clients send requests to HAProxy at `spec.ssh.loadBalancer.url`, port 8080 on that host, and the fleet keeps serving through the loss of any one host. Open port 8470 on it to both router hosts. [Starting the router pair](../07-Serve-and-Measure.md#starting-the-router-pair) covers the stages it adds.

## Checking, running and following the fleet

```bash
narwhal deploy plan
narwhal deploy run
narwhal deploy status
```

Each reads `narwhal-fleet.yaml` and keeps its run in `.narwhal/runs/first-fleet`, after `spec.ssh.monitoring.fleetName`, which `init --name` sets. `plan` checks every field and [each host](../../cli/Deploy.md#what-plan-checks-on-each-host): its Docker daemon, the fleet's ports and listen addresses, the checkpoint directory and the engine image. It reads `config.json` on engine 1's host and the GPUs and HCA ports of each engine host to [estimate the first-token budget](../06-Profile-and-Preflight.md#estimating-the-budget-before-the-run), and prints each stage and why `run` would run it. `run` takes the stages from `access` to `monitoring`, which takes as long as hashing the checkpoint, starting the engines, profiling and calibrating. When a stage fails, fix the cause it prints and run `run` again; it resumes at the failed stage.

`narwhal fleet status` then reports the router, its lease and every engine. It reaches the router over SSH, as `status` reaches the hosts, so it needs no tunnel.

To send requests and open the dashboard from the workstation, open a tunnel to the router, and one to Prometheus and Grafana on its host, each in its own terminal:

```bash
narwhal deploy tunnel --remote-address <host-a address> --forward 18000:8000
narwhal deploy tunnel --forward 19090:9090 --forward 13000:3000
```

Then send a completion through the router:

```bash
curl -fsS http://127.0.0.1:18000/v1/completions \
  -H 'content-type: application/json' \
  -d '{"model": "<model>", "prompt": "The capital of France is", "max_tokens": 16}'
```

[Checking the fleet with status and the dashboard](../Getting-Started.md#checking-the-fleet-with-status-and-the-dashboard) shows the dashboard.

## Stopping the fleet

```bash
narwhal deploy down
```

`down` stops what the run started and keeps the run directory, so a later `run` starts the fleet again.
