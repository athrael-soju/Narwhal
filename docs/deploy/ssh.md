---
description: Generate a fleet file for SSH hosts, deploy the fleet with narwhal deploy, send a request and stop the fleet.
type: guide
---

# Deploying to SSH hosts

`narwhal deploy` can set up a fleet on any GPU hosts you can reach over SSH. It looks at the hardware on each host, writes a fleet file for you to review, and then runs the engines, routers and monitoring stack as Docker containers.

## Prerequisites

- The Narwhal CLI and OpenSSH 8.5 or later on the workstation. See [Get started](../get-started/index.md).
- Prepared hosts. See [SSH host preparation](ssh-hosts.md).

Run all commands in this guide from the same directory. The fleet file, the secrets file and the run directory are created there.

## Create the fleet file

Generate the configuration for your hosts. This example uses two engine hosts, with the checkpoint at the same path on both:

```bash
narwhal deploy init \
  --hosts deploy@host-a,deploy@host-b \
  --known-hosts ssh.known_hosts \
  --model /srv/models/served-model
```

`init` inspects the GPUs, network interfaces and checkpoint on each host and writes two files:

- `narwhal-fleet.yaml`: the fleet configuration. A comment above each field explains where its value came from.
- `narwhal-fleet-secrets.yaml`: the generated credentials.

It prints a summary of the fleet, followed by the `narwhal deploy plan` command to run next. `init` does not overwrite existing files.

This configuration runs a single router on the first engine host. For high availability, see [Add a router pair](#add-a-router-pair). The TTFT and TPOT targets are derived from the measured performance of the fleet unless you set `slo.ttftS` and `slo.tpotS`.

!!! warning

    `init` prints a warning if the router URL is a public address, because the router, engines and sidecars listen on that interface. Close the ports with a firewall, or delete both files and run `init` again with `--interface`.

### Options

| Option | Description |
| --- | --- |
| `--hosts` | SSH destination of each host. Repeat the option or separate hosts with commas. Required. |
| `--known-hosts` | File with the SSH host key of each host. Required. |
| `--model` | Checkpoint directory or source. Required. See [Configure the checkpoint source](#configure-the-checkpoint-source). |
| `--name` | Name of the fleet and its run directory. Default: `first-fleet`. |
| `--backend` | Engine backend. See [Engine backends](../reference/backends.md). |
| `--gpus-per-engine` | GPUs per engine. Each host runs as many engines as its GPUs allow. |
| `--router-pair` | Adds a standby router, HAProxy and a lease witness. |
| `--engine-key` | Generates an engine API key. Always enabled for SGLang, which requires a key. |
| `--interface` | Network interface to use on each host. Default: the interface of the default route. |
| `--transport` | KV transfer transport, `ucx_tcp` or `ucx_rdma`. Default: detected from the hosts. |
| `--jump` | SSH jump host. |

For all options, see [`narwhal deploy`](../reference/cli/deploy.md). For the generated fields, see [NarwhalFleet](../reference/configuration/narwhalfleet.md).

`init` verifies the signature of the Narwhal release that it uses. For offline verification, see [Verifying a release](release.md).

### Configure the checkpoint source

`--model` accepts the following values:

| Value | Description |
| --- | --- |
| An absolute path | Checkpoint directory that exists at this path on every engine host. |
| `hf://<owner>/<name>` | Hugging Face Hub repository. `init` pins the latest commit of `main`. |
| `s3://<bucket>/<prefix>` | All objects under a prefix in an S3-compatible bucket. |

For an `hf://` or `s3://` source, `init` downloads the checkpoint to `runs/models` on the workstation. The `model` stage then copies it to `narwhal/models/<name>` in the SSH user's home directory on each engine host, and skips hosts that already have it.

For a private source, export the access token and pass the name of the variable:

```bash
export MODEL_TOKEN=<token>
narwhal deploy init \
  --hosts deploy@host-a,deploy@host-b \
  --known-hosts ssh.known_hosts \
  --model hf://<owner>/<name> \
  --model-token-env MODEL_TOKEN
```

For S3, the token format is `<access key ID>:<secret access key>`. Append `:<session token>` for temporary credentials.

`init` records the checkpoint digest in `spec.engines.model.treeSha256`, and engines reject a checkpoint with a different digest. For endpoint, region and cache settings, see [Engines and model](../reference/configuration/engines.md).

### Keep the secrets file private

The secrets file contains the following credentials:

| Key | Description |
| --- | --- |
| `routerToken` | Control token of the routers. |
| `attestationKey` | Key that signs engine attestations. |
| `engineKey` | Engine API key. Required for SGLang and optional for other backends. |
| `modelToken` | Access token for a private checkpoint source. |

`init` creates the file with mode `0600`. Other commands reject the file if it belongs to another user or if its group or other users can access it.

If a host uses password authentication, add the password to this file. See [SSH target](../reference/configuration/ssh.md). For how containers receive credentials, see [Credentials in containers](../concepts/security.md#credentials-in-containers).

## Add a router pair

A router pair keeps the fleet available when a router fails. It requires at least three hosts. Generate the configuration with `--router-pair`:

```bash
narwhal deploy init \
  --hosts deploy@host-a,deploy@host-b,deploy@host-c \
  --known-hosts ssh.known_hosts \
  --model /srv/models/served-model \
  --router-pair
```

`init` adds three components:

| Section | Component | Port | Default host |
| --- | --- | :---: | --- |
| `spec.ssh.standby` | Standby router | 8000 | A host other than the primary router host |
| `spec.ssh.loadBalancer` | HAProxy, the client endpoint | 8080 | A host without a GPU, or else a host without a router |
| `spec.ssh.lease.witnessHost` | Witness, which grants the router lease | 8470 | The load balancer host |

To move a component, change its host to another name from `spec.ssh.hosts`. A comment above `spec.ssh.standby` lists the host failures that the fleet can tolerate, and `narwhal deploy plan` prints the same information for your changes.

HAProxy forwards the completion routes, `/v1/models`, `/health`, `/ready` and `/narwhal/targets`, which requires the control token. Other requests receive HTTP 404. For failover, see [Router lease and failover](../concepts/router-failover.md).

!!! note

    Configure clients to use HTTP/1.1. HAProxy rejects HTTP/2 connections with `HTTP/1.1 405 Method Not Allowed`.

### Serve over TLS

HAProxy serves plain HTTP by default. To add a TLS listener:

1. Create a PEM file on the load balancer host with the certificate, its chain and the private key. The SSH user must be able to read it.
2. Add the `tls` section to the fleet file:

    ```yaml
    spec:
      ssh:
        loadBalancer:
          host: host-c
          url: http://192.0.2.30:8080
          tls:
            url: https://inference.example.com:8443
            certificate: /etc/narwhal/tls.pem
    ```

3. If the host in `tls.url` does not resolve to the load balancer's own address, for example behind NAT, set `tls.bind` to the listen address, such as `0.0.0.0:8443`.
4. Open only the TLS port to clients. See [Open the firewall](ssh-hosts.md#open-the-firewall).

The certificate must be valid for the host in `tls.url`. The `load-balancer` stage verifies it with a request to `/ready`.

The listener supports TLS 1.2 and later and advertises only `http/1.1` through ALPN. Clients that support both HTTP/2 and HTTP/1.1 use HTTP/1.1. Clients that offer only HTTP/2, such as gRPC clients, cannot connect. Requests for `/narwhal/targets` receive HTTP 404 on this listener. Monitoring continues to use the HTTP listener.

After you renew the certificate, restart HAProxy on the load balancer host:

```bash
docker restart narwhal-<run id>-load-balancer
```

## Deploy the fleet

### Preview the run

```bash
narwhal deploy plan
```

`plan` checks the Docker daemon, ports, model directory and engine image on each host, and the clocks of a router pair. It then lists each stage, whether it will run and why. It does not start any containers.

If a check fails, `plan` names the host and exits with status 1. Fix the host and run `plan` again.

### Run the stages

```bash
narwhal deploy run
```

`run` repeats the host checks and then runs the stages in this order:

| Stages | Purpose |
| --- | --- |
| `access`, `images`, `model`, `discover`, `roles` | Connect to the hosts, pull images, copy the checkpoint and configure the engines. |
| `engine-inspect` to `engine-probe`, `cache-capture` | Start and check the engines. |
| `transfer-measure`, `cache-groups`, `fabric-budget`, `fabric-edge` | Measure KV transfer between the hosts. |
| `fleet-inventory`, `attest-capture`, `sidecar-start`, `sidecar-verify`, `finalize-fleet` | Verify the identity of each engine. |
| `profile`, `calibrate`, `fleet-limits`, `preflight` | Profile the engines, calibrate the first-token deadline, set the SLO targets and test the KV handoff. |
| `witness-start`, `router-start`, `load-balancer`, `monitoring` | Start the routers, HAProxy and the monitoring stack. |

`model` runs only with an `hf://` or `s3://` source. `witness-start` and `load-balancer` run only with a router pair. For details, see [Deployment stages](../reference/stages.md).

When everything is up, `run` prints a panel titled `<name> is serving` with the fleet URL, the SLO targets and the next commands. In non-interactive output, the last line is `Run <id> reached <stage>; <count> stage instances ran.`

If a stage fails, `run` prints the failed stage, the cause, the location of its output and a link to the recovery steps. After you fix the cause, run `narwhal deploy run` again to resume from the failed stage. See [Deployment stages](../troubleshooting/deploy.md) for common failures.

Results are stored in `.narwhal/runs/<name>`. Later deployments reuse `profile` and `calibrate` results while they remain valid, including after a Narwhal upgrade. See [Rerunning a deployment](rerun.md).

### Check the fleet

```bash
narwhal deploy status
```

`status` shows the result of each stage and checks that every process is still running. It exits with status 1 if a stage failed or timed out, and with status 3 if a process is not running as recorded.

To inspect engine roles and health, see [Checking fleet state](../operate/state.md).

### Send a request

Open a tunnel to the router. Replace `<router address>` with the address that `run` printed:

```bash
narwhal deploy tunnel --remote-address <router address> --forward 18000:8000
```

For a router pair, use the tunnel command that `run` printed, which connects to HAProxy with `--role load-balancer`. Press Ctrl-C to close the tunnel.

In a second terminal, send a chat completion with the value of `spec.engines.model.name` as the model:

```bash
curl http://127.0.0.1:18000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model": "served-model", "messages": [{"role": "user", "content": "What is the capital of France?"}]}'
```

For the API, see [Completion routes](../reference/http-api/completions.md). To open Prometheus and Grafana, see [Setting up monitoring](../observe/monitoring.md).

### Validate the router fleet file

The `fleet-limits` stage generates `fleet.json`, the configuration that the routers load. To validate it, load the engine addresses that `discover` exported and run `narwhal config validate`. This example uses the first attempt of each stage in a fleet named `first-fleet`:

```bash
(. .narwhal/runs/first-fleet/stages/discover/attempt-1/config/deployment.env &&
  narwhal config validate --fleet .narwhal/runs/first-fleet/stages/fleet-limits/attempt-1/fleet.json)
```

The command prints `Validated <file>: <count> engines`. If the file is invalid, it prints the first problem and exits with status 2. See [Router fleet file](../reference/configuration/router-fleet-file.md).

## Stop the fleet

```bash
narwhal deploy down
```

`down` stops the monitoring stack, HAProxy, routers, witness, sidecars and engines that the deployment started. It does not stop a process that was replaced since the deployment recorded it.

The fleet file, the secrets file and the run directory are kept. To start the fleet again, run `narwhal deploy run`.
