---
description: Write the fleet file and secrets file for SSH hosts, configure the checkpoint source, add a router pair, then plan, run, check and stop the fleet.
type: guide
---

# Deploying to SSH hosts

Use `narwhal deploy` to deploy engines, a router or a router pair, and the monitoring stack to remote hosts over SSH. Then check the fleet and stop it.

For the complete option reference, see [`narwhal deploy`](../reference/cli/deploy.md). For every field of the fleet file, see [NarwhalFleet](../reference/configuration/narwhalfleet.md).

## Prerequisites

- Complete [Get started](../get-started/index.md) on the workstation, with OpenSSH 8.5 or later.
- Complete [SSH host preparation](ssh-hosts.md) on every host.
- Install cosign v3 on the workstation and allow HTTPS access to GitHub and Sigstore.
- Run every command on this page from one directory. The fleet file, the secrets file and the run directory are relative to it.

## Write the fleet file

### Configure the fleet

`init` connects to each host over SSH, pulls the release's host image and uses it to inspect the GPUs, network interfaces and model checkpoint. It writes the fleet file to `narwhal-fleet.yaml` and the secrets file to `narwhal-fleet-secrets.yaml`, and refuses to overwrite either.

`init` requires the following options:

| Option | Value |
| --- | --- |
| `--hosts` | The SSH destination of each host, such as `deploy@host-a`. Repeat the option or separate the hosts with commas. |
| `--known-hosts` | The known-hosts file with the SSH host key of each host. |
| `--model` | The checkpoint directory on the engine hosts, or the source to fetch. See [Configure the checkpoint source](#configure-the-checkpoint-source). |

Add any of these options to change the fleet:

| Option | Effect |
| --- | --- |
| `--name NAME` | Names the fleet and its run directory. The default is `first-fleet`. |
| `--jump DESTINATION` | Connects to the deployment hosts through an SSH jump host. |
| `--router-pair` | Adds a standby router, HAProxy and the lease witness. Optional. See [Add a router pair](#add-a-router-pair). |
| `--engine-key` | Generates an engine API key in the secrets file. `init` always generates one for SGLang. Other engines run without a key unless you pass this option. |
| `--gpus-per-engine N` | Assigns each engine `N` GPUs and places as many engines on a host as its GPUs allow. |
| `--interface NAME` | Specifies the network interface used on each host. The default is the interface of the default route. |
| `--backend NAME` | Chooses the engine backend. See [Engine backends](../reference/backends.md). |
| `--transport` | Sets the KV handoff transport to `ucx_tcp` or `ucx_rdma`. Without it, `discover` derives the transport from the hosts. |

`init` reads the manifest of the installed Narwhal release and checks its signature. To use a local manifest file, and for the checks, see [Verifying a release](release.md).

### Configure the checkpoint source

`--model` accepts one of these values:

| Value | Checkpoint |
| --- | --- |
| An absolute path | A directory that exists at that path on every engine host. `init` reads its `config.json` and hashes it on every host. |
| `hf://<owner>/<name>` | A Hugging Face Hub model repository. `init` records the commit at the head of `main` as `spec.engines.model.fetch.revision`. |
| `s3://<bucket>/<prefix>` | Every object under the prefix of an S3-compatible bucket. |

`init` downloads an `hf://` or `s3://` source once to `runs/models` on the workstation and calculates its digest. During `run`, the `model` stage reads that copy and stages it on each engine host below the home directory of the SSH user, in `narwhal/models/<name>`. The stage skips hosts where the required checkpoint is already present.

For a private source, export the access token as an environment variable on the workstation and specify its name using `--model-token-env`. A Hugging Face token is the token itself. An S3 token is `<access key ID>:<secret access key>`, with `:<session token>` after them for temporary credentials. `init` writes the token to the secrets file as `modelToken`.

With either kind of source, `init` writes the digest of the checkpoint as `spec.engines.model.treeSha256`, and the engines refuse a checkpoint with another digest. For the endpoint, region and cache fields of a source, see [Engines and model](../reference/configuration/engines.md).

### Run init

This command writes the fleet file for two engine hosts with the checkpoint at `/srv/models/served-model`:

```bash
narwhal deploy init \
  --hosts deploy@host-a,deploy@host-b \
  --known-hosts ssh.known_hosts \
  --model /srv/models/served-model
```

The fleet file has one router, on the host of the first engine. For a standby router, use the command in [Add a router pair](#add-a-router-pair) instead.

`init` prints the hosts with their GPUs, the engine layout and transport, the model and its context length, the engine image, the router URL, the release and the secrets it wrote. Its last lines show the `narwhal deploy plan` command to run next.

Each field of the fleet file has a comment above it with the source of its value. `init` leaves `slo.ttftS` and `slo.tpotS` unset, and the `fleet-limits` stage derives both from the measured fleet. Edit the file to change a value, and see [NarwhalFleet](../reference/configuration/narwhalfleet.md) for the fields.

!!! warning

    When the router URL is a public address, `init` prints a warning: the router, the engines and the sidecars listen on that interface. Close the ports with a firewall, or remove both files and run `init` again with `--interface`.

### Keep the secrets file private

The secrets file contains `routerToken` for router control and `attestationKey` for attestation. It also contains `engineKey` if you select SGLang or pass `--engine-key`, and `modelToken` if you pass `--model-token-env`. `init` writes it at mode `0600`. Every later command refuses a secrets file that belongs to another user or whose mode grants its group or other users any access. On the hosts, the containers receive the control token and the engine key as read-only files, so `docker inspect` shows neither. See [Credentials in containers](../concepts/security.md#credentials-in-containers).

`init` and the first `run --hosts` need a key or an SSH agent. For password-only hosts, see [SSH host preparation](ssh-hosts.md#record-the-host-keys). For the secrets file fields, see [SSH target](../reference/configuration/ssh.md#secrets-file).

## Add a router pair

Skip to [Deploy the fleet](#deploy-the-fleet) to serve through one router.

For a standby router, run `init` with `--router-pair` in place of the command in [Run init](#run-init). `init` then writes three more sections to the fleet file. The option needs three hosts or more.

| Section | Process | Host that `init` chooses |
| --- | --- | --- |
| `spec.ssh.standby` | The standby router | A host other than the host of the primary router |
| `spec.ssh.loadBalancer` | HAProxy, which clients send requests to | A host without a GPU when the fleet has one, and otherwise a host that runs neither router |
| `spec.ssh.lease.witnessHost` | `narwhal-witness`, which grants the lease of the pair | The load balancer host |

This command uses a third host for HAProxy and the witness:

```bash
narwhal deploy init \
  --hosts deploy@host-a,deploy@host-b,deploy@host-c \
  --known-hosts ssh.known_hosts \
  --model /srv/models/served-model \
  --router-pair
```

`init` assigns the routers port 8000 and HAProxy port 8080, and the witness listens on port 8470. HAProxy forwards the completion routes, `/v1/models`, `/health`, `/ready` and `/narwhal/targets` to a router that passes its health checks, and returns HTTP 404 for every other request. `/narwhal/targets` needs the control token, which the monitoring stack's Prometheus sends.

Both SSH HAProxy listeners accept HTTP/1.0 and HTTP/1.1. A client that opens with the HTTP/2 preface receives `HTTP/1.1 405 Method Not Allowed`.

A comment above `spec.ssh.standby` lists the host losses the fleet keeps serving through. To move a role, set the `host` of its section to another name from `spec.ssh.hosts`. `plan` prints the same survival note for the layout as edited. For how the pair elects its primary, see [Router lease and failover](../concepts/router-failover.md).

### Serve over TLS

HAProxy serves plain HTTP at `spec.ssh.loadBalancer.url`. To add a TLS listener, put a PEM file with the certificate, its chain and the private key on the load balancer host, readable by the SSH user, and specify it in the fleet file:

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

HAProxy binds the host and port of `tls.url` with the certificate and accepts TLS 1.2 and later. HAProxy advertises only `http/1.1` through ALPN. A client offering both `h2` and `http/1.1` negotiates HTTP/1.1. If the client offers only `h2`, no protocol is selected. Go's HTTP/2 transport and gRPC abort at that point. A client that sends the HTTP/2 preface receives HTTP 405. The listener forwards the same routes as the HTTP one, except `/narwhal/targets`, for which it returns HTTP 404. HAProxy reads the certificate when its container starts: after a renewal, restart the load balancer container, `narwhal-<run id>-load-balancer`, with `docker restart`. The `load-balancer` stage requests `/ready` at `tls.url` and verifies the certificate against the host name in the URL, so the certificate must name that host.

When `tls.url` names a host that does not resolve to the load balancer's own address, for example behind NAT or on every interface, set `tls.bind` to the address and port HAProxy binds, such as `0.0.0.0:8443`. The stage then requests `/ready` at `tls.bind`, at the loopback address for a wildcard, and still verifies the certificate against the host in `tls.url`.

The monitoring stack and the stages keep using the HTTP listener. Open only the TLS port to clients, as in [Open the firewall](ssh-hosts.md#open-the-firewall).

## Deploy the fleet

### Preview the run

`plan` reads the fleet file and the secrets file and logs in to each host. It checks the Docker daemon, the ports of the fleet, the model directories and the engine image of each host, and the clocks of a router pair. It starts nothing.

```bash
narwhal deploy plan
```

`plan` prints a note for each finding that does not stop a deployment, then each stage, whether `run` would run or skip it, and why. It exits with status 1 and reports the host when a check fails. Repair the host and run `plan` again.

### Run the stages

```bash
narwhal deploy run
```

`run` repeats the host checks of `plan`, then runs the stages in order and shows the state of each stage instance while it runs. It keeps the run record and the evidence of each stage in `.narwhal/runs/<name>`, where `<name>` is `spec.ssh.monitoring.fleetName`.

The stages run in these groups:

| Stages | What they do |
| --- | --- |
| `access`, `images`, `model`, `discover`, `roles` | Log in to each host, pull the release images, stage the checkpoint, derive the engine layout and copy the role files |
| `engine-inspect` to `engine-probe`, `cache-capture` | Check each engine host, start each engine and prove its HTTP process |
| `transfer-measure`, `cache-groups`, `fabric-budget`, `fabric-edge` | Qualify the transfer fabric between the engine hosts |
| `fleet-inventory`, `attest-capture`, `sidecar-start`, `sidecar-verify`, `finalize-fleet` | Attest each engine and start its sidecar |
| `profile`, `calibrate`, `fleet-limits`, `preflight` | Profile the idle engines, calibrate the first-token deadline, derive the SLO targets and run preflight |
| `witness-start`, `router-start`, `load-balancer`, `monitoring` | Start the witness, the routers, HAProxy and the monitoring stack |

The `model` stage runs only with a checkpoint source, and `witness-start` and `load-balancer` only with a router pair. For every stage, see [Deployment stages](../reference/stages.md).

When the last stage passes on a terminal, `run` prints a panel titled `<name> is serving` with the URL of the router or the load balancer, the SLO targets and the run directory, followed by the commands for the status and for a tunnel to the fleet. Piped, it prints `Run <id> reached <stage>; <count> stage instances ran.`

When a stage fails, `run` stops and prints the stage, the cause, the evidence directory and a recovery link. Repair the cause and run the command again, and `run` resumes at that stage. For the causes, see [Deployment stages](../troubleshooting/deploy.md). For running again after a change, see [Rerunning a deployment](rerun.md).

### Validate the router fleet file

The `fleet-limits` stage writes the router fleet file that the routers load, as `fleet.json` in its evidence directory. The file names each engine's URLs as environment variables, which `discover` exports in `config/deployment.env` of its evidence directory. This command reads those variables and validates the file of the first attempt of the stage, for a fleet named `first-fleet`:

```bash
(. .narwhal/runs/first-fleet/stages/discover/attempt-1/config/deployment.env &&
  narwhal config validate --fleet .narwhal/runs/first-fleet/stages/fleet-limits/attempt-1/fleet.json)
```

`validate` prints `Validated <file>: <count> engines`, or the first problem and exit status 2. For the file, see [Router fleet file](../reference/configuration/router-fleet-file.md).

### Check the fleet

```bash
narwhal deploy status
```

`status` prints the state, the attempt and the evidence directory of each stage from the run record, then logs in to the hosts and checks that each process the run started still runs. It exits with status 1 when a stage failed or timed out, and with status 3 when a process does not run as recorded.

For the engines and their roles as the router reports them, see [Checking fleet state](../operate/state.md).

### Send a request

The router listens on its host address. By default, Prometheus and Grafana listen on loopback on the primary router host. `narwhal deploy run` prints a tunnel command for each service. To forward local port 18000 to port 8000 on a single router, replace `<router address>` with the address `run` printed:

```bash
narwhal deploy tunnel --remote-address <router address> --forward 18000:8000
```

Keep the terminal open. Ctrl-C closes the forward. For a router pair, `run` prints the command with `--role load-balancer` and the address and port of HAProxy.

Send a chat completion through the tunnel from a second terminal, with the value of `spec.engines.model.name` as the model:

```bash
curl http://127.0.0.1:18000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model": "served-model", "messages": [{"role": "user", "content": "What is the capital of France?"}]}'
```

For the routes and their fields, see [Completion routes](../reference/http-api/completions.md). For Prometheus and Grafana, see [Setting up monitoring](../observe/monitoring.md).

## Stop the fleet

```bash
narwhal deploy down
```

`down` stops the monitoring stack, HAProxy, the routers, the witness, the sidecars and the engines that the run started, in that order. It stops a process only while the identity that the run recorded still matches, and prints each as stopped or not running.

`down` keeps the run directory, the fleet file and the secrets file. A later `narwhal deploy run` starts the fleet again from the same run record.
