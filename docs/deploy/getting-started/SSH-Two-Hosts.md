---
description: Deploy a first Narwhal fleet on two or more SSH GPU hosts that send KV over RDMA, with a router pair, starting from narwhal deploy init.
---

# Two or more SSH hosts

This page deploys one engine on each of two or more GPU hosts, sending KV between hosts over RDMA, and a primary and a standby router on the first two hosts behind HAProxy. The routers elect their primary through [`narwhal-witness`](../../cli/Witness.md) on a third host. The pair keeps serving while HAProxy's host, the witness's host and one router host remain. HAProxy runs on the first host, so the pair survives the loss of the second host but not of the first or the witness host, as `plan` notes. When the first host goes, the standby takes over, but clients reach it only through HAProxy, which went with that host. To keep serving through the loss of either router host, put HAProxy on the witness host with `spec.ssh.loadBalancer.host`. [Deploying a fleet](../../Deploy.md) covers each stage, and the [NarwhalFleet reference](../NarwhalFleet.md) lists every field.

Prepare every host as [Preparing SSH hosts](../Getting-Started.md#preparing-ssh-hosts) lists, including what a router pair needs: port 8470 on the witness host open to both router hosts, and clocks within 30 seconds of each other on the router hosts and the witness host. Each host must accept a key or the SSH agent, since `init` asks for no password. On the workstation, install the release and write the known-hosts file, as [Preparing the workstation](../Getting-Started.md#preparing-the-workstation) shows:

```bash
python3 -m venv .venv && . .venv/bin/activate
python -m pip install 'narwhal-inference==<version>'
mkdir -p config
ssh-keyscan -t ed25519 <host-a> <host-b> >> config/ssh.known_hosts
ssh-keygen -lf config/ssh.known_hosts
```

Compare each fingerprint with one from a source you trust before you go on. Add `--jump <bastion>` to `init` when you reach the hosts through a jump host, whose key the file must hold too.

## Writing the fleet with init

This page assumes a fresh checkout: after [One SSH host](SSH-One-Host.md), stop that fleet first with `narwhal deploy down --fleet config/fleet.yaml --run runs/deploy/first-deploy`, then give `init` another `--out`, such as `config/fleet.two-hosts.yaml`, and the later commands that file and another `--run`, such as `runs/deploy/two-hosts`, since `init` never overwrites a file and the run directory holds the first fleet's record.

Point `--model` at the checkpoint's directory on the hosts, then run `init`:

```bash
narwhal deploy init --target ssh --hosts deploy@<host-a>,deploy@<host-b> \
  --known-hosts config/ssh.known_hosts --model /srv/models/<model> --engine-key --out config/fleet.yaml
```

`init` logs in to each host once and runs one read-only command, which lists the host's GPUs, interfaces, default route and HCA ports, and reads `config.json` in the `--model` directory. It changes nothing on the hosts, and refuses hosts with different GPU products. It writes no engine topology: `discover` derives it on every run, as [Engine topology](../../configuration/04-Deployment-Inputs.md#engine-topology) describes, and `init` prints what it will be. Here that is one engine on each host with every GPU of it, `ucx_rdma` through the first ACTIVE HCA port with a verbs device on each host, with its interface, GID index and RoCE mode, or `ucx_tcp` when a host has no such port. `init` writes these values:

- The context, the model's or 16,384 tokens, whichever is shorter, and the calibration lengths to fit it, `[256, 8192, 16382]` at 16,384.
- `spec.ssh.router.url` and `spec.ssh.standby.url`, port 8000 at the address of the first and second hosts' default routes, and `spec.ssh.loadBalancer.url`, port 8080 on the first host.
- `spec.ssh.lease.kind` `witness`, and with three or more hosts `spec.ssh.lease.witnessHost`, the third host. With two hosts, `witnessHost` holds `CHANGE-ME`.
- `spec.ssh.modelDir`, the `--model` directory, when every host holds `config.json` there.

It prints each value with its source, and each placeholder it left. Check the HCA `discover` chose, in `topology.json` of its attempt, against [Fabric qualification inputs](../../configuration/04-Deployment-Inputs.md#fabric-qualification-inputs) when a host has several.

`init` also writes `config/fleet-secrets.yaml` at mode 0600, which `spec.ssh.secretsFile` names: `routerToken`, a new control token, and with `--engine-key`, `engineKey`, a new engine API key. It prints neither.

To read the whole file before you run `init`, or to write it by hand, start from the reference layout [`deploy/layouts/ssh-two-hosts/fleet.yaml`](https://github.com/athrael-soju/Narwhal/blob/main/deploy/layouts/ssh-two-hosts/fleet.yaml). It is the file `init --engine-key` writes for two hosts with two GPUs and an ACTIVE HCA port each, with the witness host that [Setting the placeholders](#setting-the-placeholders) adds, and with each value that names your site, such as each host's SSH destination, its HCA port and the routers' URLs, left as `CHANGE-ME`. Copy it to `config/fleet.yaml`, and write `config/fleet-secrets.yaml` yourself at mode 0600 with `routerToken` and `engineKey`, as [Writing the fleet file](../Getting-Started.md#writing-the-fleet-file) shows for `routerToken`.

## Setting the placeholders

Each value `init` could not derive holds `CHANGE-ME`, with a `Set:` comment above it. On several hosts they are:

- `engines.image`: the engine image's ID, the same on every engine host, which `docker image inspect --format '{{.Id}}' <image>` prints.
- `engines.model.treeSha256`: the checkpoint's digest, as [Staging and identifying the checkpoint](../01-Discover.md#staging-and-identifying-the-checkpoint) shows.
- `release.version` and `release.manifestSha256`: the Narwhal release whose images the hosts run, and the SHA-256 of its `narwhal-release-manifest.json`, as [The release manifest](../Kubernetes.md#the-release-manifest) describes.
- `ssh.runDir`: an existing directory on each host for the engines' runs.
- `ssh.lease.witnessHost`, with two hosts: the witness needs a third host. A witness on the first host, beside HAProxy, survives only the loss of the second host, and a witness on the second host survives neither. Add the third host to `spec.ssh.hosts` and name it here. `discover` places engines on every host of `spec.ssh.hosts`, so list the engines in `spec.engines.nodes` to keep the third host for the witness alone:

    ```yaml
    engines:
      nodes:
        - node: node-1
        - node: node-2
    ssh:
      hosts:
        - name: witness
          destination: deploy@<host-c>
      lease:
        kind: witness
        witnessHost: witness
    ```

    The witness listens on port 8470 at the host part of that destination, so give an address both router hosts reach, not a forwarded loopback port. When the workstation reaches the witness host only through a jump host, set `spec.ssh.jump` and scan the witness host's key from the jump host, then compare its fingerprint as above:

    ```bash
    ssh <bastion> ssh-keyscan -t ed25519 <host-c> >> config/ssh.known_hosts
    ```

    Without a third host, use a lease file on NFS that both router hosts mount at the same path instead: set `kind` to `file`, replace `witnessHost` with `path`, such as `/srv/shared/narwhal/router.lease`, and mount it as [Mount options for the lease](../07-Serve-and-Measure.md#mount-options-for-the-lease) shows.
- `slo.ttftS` and `slo.tpotS`: the SLO targets, as [Setting production SLOs](../../measure/02-Targets-and-Freeze.md#setting-production-slos) describes.

When `discover` finds no single global address on a host's HCA or default route interface, it names the engine and asks for `spec.engines.fabricInterface` or the engine's entry of `spec.engines.nodes`. For a host that logs in with a password, add it under `sshPasswords` in the secrets file, by the host's name in `spec.ssh.hosts`.

## Checking the fleet with plan

```bash
narwhal deploy plan --fleet config/fleet.yaml --run runs/deploy/first-deploy --model models/<model>
```

`plan` names each field that still holds `CHANGE-ME`, then each missing or malformed field, and exits 2 before it touches a host. It then logs in to each host, checks its systemd user manager and lingering, and Docker Compose on the primary router's host, and prints each stage and why `run` would run it. `--model` names a copy of the model's directory, or its `config.json`, on the workstation, not the path on the hosts that `init` read: copy `config.json` from a host to `models/<model>/` first. With it, `plan` first [estimates the first-token budget](../06-Profile-and-Preflight.md#estimating-the-budget-before-the-run) and exits 1 when it cannot fit `spec.slo.ttftS`.

## Running and following the fleet

```bash
narwhal deploy run --fleet config/fleet.yaml --run runs/deploy/first-deploy
narwhal deploy status --fleet config/fleet.yaml --run runs/deploy/first-deploy
```

`run` takes the stages from `access` to `monitoring`, which takes as long as hashing the checkpoint, starting the engines, measuring the fabric, profiling and calibrating. When a stage fails, fix the cause it prints and run the same command again; it resumes at the failed stage. Clients send requests to `spec.ssh.loadBalancer.url`. [Checking the fleet with status and the dashboard](../Getting-Started.md#checking-the-fleet-with-status-and-the-dashboard) shows how to tunnel to the load balancer and Grafana and send a first completion.

## Stopping the fleet

```bash
narwhal deploy down --fleet config/fleet.yaml --run runs/deploy/first-deploy
```

`down` stops what the run started and keeps the run directory, so a later `run` starts the fleet again.
