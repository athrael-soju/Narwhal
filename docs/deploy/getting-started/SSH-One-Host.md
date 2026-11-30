---
description: Deploy a first Narwhal fleet on one SSH GPU host, starting from narwhal deploy init.
---

# One SSH host

This page deploys two engines on one GPU host with two GPUs or more, each engine with half of them and its own ports, sending KV to each other over TCP, and one router on the same host. One router has no failover. [Deploying a fleet](../../Deploy.md) covers each stage, and the [NarwhalFleet reference](../NarwhalFleet.md) lists every field.

Prepare the host as [Preparing SSH hosts](../Getting-Started.md#preparing-ssh-hosts) lists: Python, systemd lingering, Docker, the GPU driver and runtime, the engine image, the checkpoint and the run directory. The host needs at least two GPUs and must accept a key or the SSH agent, since `init` asks for no password. On the workstation, install the release and write the known-hosts file, as [Preparing the workstation](../Getting-Started.md#preparing-the-workstation) shows:

```bash
python3 -m venv .venv && . .venv/bin/activate
python -m pip install 'narwhal-inference==<version>'
mkdir -p config
ssh-keyscan -t ed25519 <host-a> >> config/ssh.known_hosts
ssh-keygen -lf config/ssh.known_hosts
```

Compare the fingerprint with one from a source you trust before you go on.

## Writing the fleet with init

Point `--model` at the checkpoint's directory on the host, then run `init`:

```bash
narwhal deploy init --target ssh --hosts deploy@<host-a> --known-hosts config/ssh.known_hosts \
  --model /srv/models/<model> --engine-key --out config/fleet.yaml
```

`init` logs in once and runs one read-only command, which lists the host's GPUs, interfaces, default route and HCA ports, and reads `config.json` in the `--model` directory. It changes nothing on the host. It writes no engine topology: `discover` derives it on every run, as [Engine topology](../../configuration/04-Deployment-Inputs.md#engine-topology) describes, and `init` prints what it will be. Here that is two engines on the host, each with half the GPUs, such as `0` and `1` on two or `0,1` and `2,3` on four, the last GPU of an odd count unused, on the default ports, 8001 and 8002, and `ucx_tcp` between them. `init` refuses a host with one GPU. It sets the context to the model's or 8,192 tokens, whichever is shorter, and the calibration lengths to fit it, `[256, 4096, 8190]` at 8,192. `spec.ssh.router.url` is port 8000 at the address of the host's default route, and `spec.ssh.modelDir` the `--model` directory. It prints each value with its source, and each placeholder it left.

The context stops at 8,192 because over `ucx_tcp` the first token of a long prompt waits for its KV to cross TCP. [One Kubernetes node](Kubernetes-One-Node.md#writing-the-fleet-with-init) shows a fleet that failed preflight's `slo` gate with longer lengths.

`init` also writes `config/fleet-secrets.yaml` at mode 0600, which `spec.ssh.secretsFile` names: `routerToken`, a new control token, and with `--engine-key`, `engineKey`, a new engine API key. It prints neither. Without `--engine-key` the engines run without an API key.

To read the whole file before you run `init`, or to write it by hand, start from the reference layout [`deploy/layouts/ssh-one-host/fleet.yaml`](https://github.com/athrael-soju/Narwhal/blob/main/deploy/layouts/ssh-one-host/fleet.yaml). It is the file `init --engine-key` writes for a host with two GPUs, with each value that names your site, such as the host's SSH destination and the router's URL, left as `CHANGE-ME`. Copy it to `config/fleet.yaml`, and write `config/fleet-secrets.yaml` yourself at mode 0600 with `routerToken` and `engineKey`, as [Writing the fleet file](../Getting-Started.md#writing-the-fleet-file) shows for `routerToken`.

## Setting the placeholders

Each value `init` could not derive holds `CHANGE-ME`, with a `Set:` comment above it. On one host they are:

- `engines.image`: the engine image's ID, which `docker image inspect --format '{{.Id}}' <image>` prints on the host.
- `engines.model.treeSha256`: the checkpoint's digest, as [Staging and identifying the checkpoint](../01-Discover.md#staging-and-identifying-the-checkpoint) shows.
- `release.version` and `release.manifestSha256`: the Narwhal release whose images the hosts run, and the SHA-256 of its `narwhal-release-manifest.json`, as [The release manifest](../Kubernetes.md#the-release-manifest) describes.
- `ssh.runDir`: an existing directory on the host for the engines' runs.
- `slo.ttftS` and `slo.tpotS`: the SLO targets, as [Setting production SLOs](../../measure/02-Targets-and-Freeze.md#setting-production-slos) describes.

`ssh.modelDir` holds `CHANGE-ME` too when the host had no `config.json` in the `--model` directory. For a host that logs in with a password, add `sshPasswords: {node-1: <password>}` to the secrets file.

## Checking the fleet with plan

```bash
narwhal deploy plan --fleet config/fleet.yaml --run runs/deploy/first-deploy --model models/<model>
```

`plan` names each field that still holds `CHANGE-ME`, then each missing or malformed field, and exits 2 before it touches the host. It then logs in, checks the systemd user manager, lingering and Docker Compose, and prints each stage and why `run` would run it. `--model` names a copy of the model's directory, or its `config.json`, on the workstation, not the path on the host that `init` read: copy `config.json` from the host to `models/<model>/` first. With it, `plan` first [estimates the first-token budget](../06-Profile-and-Preflight.md#estimating-the-budget-before-the-run) and exits 1 when it cannot fit `spec.slo.ttftS`.

## Running and following the fleet

```bash
narwhal deploy run --fleet config/fleet.yaml --run runs/deploy/first-deploy
narwhal deploy status --fleet config/fleet.yaml --run runs/deploy/first-deploy
```

`run` takes the stages from `access` to `monitoring`, which takes as long as hashing the checkpoint, starting the engines, profiling and calibrating. When a stage fails, fix the cause it prints and run the same command again; it resumes at the failed stage. [Checking the fleet with status and the dashboard](../Getting-Started.md#checking-the-fleet-with-status-and-the-dashboard) shows how to tunnel to the router and Grafana and send a first completion.

## Stopping the fleet

```bash
narwhal deploy down --fleet config/fleet.yaml --run runs/deploy/first-deploy
```

`down` stops what the run started and keeps the run directory, so a later `run` starts the fleet again.
