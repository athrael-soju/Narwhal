---
description: Docker, GPUs, host keys, images, the model directory, ports and the fabric interface that each SSH host needs before narwhal deploy init.
type: guide
---

# SSH host preparation

Prepare each host of an SSH fleet before `narwhal deploy init` inspects it, then record the host keys on the management workstation. Package installation, firewall changes and sysctl settings need root on the host. The deployment itself logs in as an unprivileged user.

To deploy the fleet once the hosts are ready, see [Deploying to SSH hosts](ssh.md).

## Requirements

| Requirement | Supported |
| --- | --- |
| Docker | Docker Engine that runs as root, with user namespace remapping off |
| SSH user | One SSH user on each host with access to the Docker daemon without `sudo` |
| Home directory | A separate home directory for the SSH user on each host |
| GPUs | All engine hosts must use the same GPU product, and the fleet must contain at least two engines |
| GPU access from containers | Docker passes the host's GPUs to a container |
| Host keys | A known-hosts file on the workstation containing the host keys of all deployment hosts and any jump host |
| Images | Access to the registry of the release images, or the images already loaded on the host |
| Checkpoint | One directory at the same absolute path on every engine host, or a source that the deployment fetches |
| Ports | The ports in [Required ports](#required-ports) free on each host and open between the hosts |
| Network interface | A network interface on each host with one address and connectivity to the other hosts |
| Clock | Synchronized clocks on the router hosts and the witness host of a router pair |

## Where each step runs

Every step runs on the hosts except the last, which writes the known-hosts file on the management workstation.

| Step | Runs on | Needs root |
| --- | --- | :---: |
| [Install Docker Engine](#install-docker-engine) | Each host | Yes |
| [Configure Docker access](#configure-docker-access) | Each host | Yes |
| [Configure GPU access for containers](#configure-gpu-access-for-containers) | Each engine host | Yes, to change Docker or a device node |
| [Provide the images](#provide-the-images) | Each host | No |
| [Stage the checkpoint](#stage-the-checkpoint) | Each engine host, unless the deployment fetches a source | No, in a directory that the user can write |
| [Keep the UCX ports out of the ephemeral range](#keep-the-ucx-ports-out-of-the-ephemeral-range) | Each engine host | Yes |
| [Open the firewall](#open-the-firewall) | Each host | Yes |
| [Check the network interface](#check-the-network-interface) | Each host | No |
| [Synchronize the clocks](#synchronize-the-clocks) | The router hosts and the witness host of a router pair | Yes |
| [Verify the host](#verify-the-host) | Each host, as the SSH user | No |
| [Record the host keys](#record-the-host-keys) | The management workstation | No |

## Choose the hosts

Each host that has a GPU runs engines, and the first of them also runs the router. With no engine count set, the deployment places two engines on a single host, or one engine on each of several hosts.

Containers or VMs that pass through GPUs of one machine can serve as hosts, as long as no two engines get the same GPU. `init` refuses hosts that report a GPU with the same UUID. `discover` refuses them only when engines on both hosts would use that GPU: select distinct GPUs with `NARWHAL_NODE_<n>_GPU_IDS` in `spec.engines.launch`, or leave one of the hosts out.

A router pair needs three hosts or more. The standby router runs on a second host, and HAProxy and the lease witness run on a third. The third host needs Docker only: it can have no GPU and no checkpoint.

## Prepare Docker

### Install Docker Engine

Every step of the deployment on a host runs in a container of the release's host image, through the Docker socket at `/var/run/docker.sock`. Install Docker Engine on each host as root and run its daemon as root. The deployment refuses rootless Docker and a daemon that remaps user namespaces.

### Configure Docker access

As root, add the SSH deployment user to the `docker` group on each host. The deployment runs `docker` as that user and never uses `sudo`.

### Configure GPU access for containers

The deployment inspects each engine host from a container that Docker starts with the host's GPUs. On a host with NVIDIA GPUs, the deployment starts the container with `docker run --gpus all`, so Docker on the host must accept that option.

On a host with ROCm GPUs, the container receives `/dev/kfd` and `/dev/dri`. The engine image must give its user the group of those devices, `render` or `video`, with the group ID of the host, unless the devices grant access to every user.

GPU device nodes must grant the engine user access through their owner, group or other mode bits. In a fleet that uses remote direct memory access (RDMA), the transfer devices must too. The `engine-inspect` stage refuses a device that carries a POSIX access control list.

## Provide the images

`init` pulls the release's host image on each host, and the `images` stage pulls the other release images that the roles of the host need: the engine image that the release tested, HAProxy on the load balancer host, and Prometheus, Grafana and the Grafana image renderer on the primary router host. Both pull only an image that the host lacks, and both refuse an image whose ID the release manifest does not record.

Give each host access to the registry, or load the images on it first. An engine image other than the one the release tested is never pulled. Load it on every engine host before `plan`.

For the images of a release and how to build them, see [Verifying a release](release.md).

## Stage the checkpoint

Choose one of two ways to provide the checkpoint:

- **A directory on the hosts**: Every engine host has the checkpoint at the same absolute path, with `config.json` at its top. The path contains no `:` or `,`. `init` hashes the directory on every host and stops when two hosts differ.
- **A source to fetch**: The workstation fetches an `hf://` or `s3://` source once, and the `model` stage copies it to each engine host. This path uses the link from the workstation to each host. Over a slow link, stage the checkpoint manually or serve it from storage that the hosts share.

To stage a Hugging Face checkpoint manually, download one revision into the model directory on every engine host, at the same path:

```bash
hf download "$MODEL_REPO_ID" --revision "$MODEL_REVISION" --local-dir "$MODEL_DIR"
```

`MODEL_REVISION` is the full commit SHA. A `snapshots/<revision>` directory of the Hugging Face cache is not usable as a model directory, because its files are symbolic links that resolve outside the directory.

## Required ports

`plan` checks that each of these ports is free on its host. Engine `n` is the `n`th engine of the fleet, counted from 1.

| Process | Host | Default port |
| --- | --- | --- |
| Engine `n` | Its engine host | `8000 + n` |
| Attestation sidecar of engine `n` | Its engine host | `9000 + n` |
| KV side channel of engine `n` | Its engine host | `5600 + n` |
| NCCL rendezvous of SGLang engine `n` | Its engine host | `5700 + n` |
| UCX listeners of engine `n`, over `ucx_tcp` | Its engine host | `20000 + 100 (n - 1)` and the 99 ports above it |
| Fabric test listener | Every engine host of a fleet with several | 5201 |
| Router | Each router host | 8000 |
| HAProxy | The load balancer host of a router pair | 8080 |
| Lease witness | The witness host of a router pair | 8470 |
| Prometheus | The primary router host | 9090 on `127.0.0.1` |
| Grafana and its image renderer | The primary router host | 3000 and 8081 on `127.0.0.1` |

To move a port, see [Engines and model](../reference/configuration/engines.md) and [SSH target](../reference/configuration/ssh.md).

### Keep the UCX ports out of the ephemeral range

`plan` refuses a UCX TCP port range that shares ports with `net.ipv4.ip_local_port_range` of its host. Outgoing connections take their source ports from that range and keep them in TIME-WAIT for about one minute after an engine stops. If the UCX ports fall inside that range on an engine host, reserve them there as root. The command replaces the whole list, so include any ports already shown by `sysctl net.ipv4.ip_local_reserved_ports`:

```bash
sudo sysctl -w net.ipv4.ip_local_reserved_ports=20000-20199
```

The example covers engines 1 and 2 with the default ranges. To keep the setting after a reboot, add it to a file in `/etc/sysctl.d/`.

### Open the firewall

| From | To | Ports |
| --- | --- | --- |
| Router hosts | Engine hosts | The engine port and the attestation port of each engine |
| Engine hosts | Each other | The KV side-channel ports and the UCX TCP port ranges |
| Engine hosts | Each other, on the fabric addresses | The fabric test port |
| Router hosts and the load balancer host | Router hosts | The ports of both routers |
| Clients | The router host, in a fleet with one router | The router port |
| Clients | The load balancer host | The load balancer port. With `spec.ssh.loadBalancer.tls`, the TLS port only |
| The primary router host | The load balancer host | The load balancer port, which the monitoring stack reads |
| Router hosts | The witness host | The witness port, open to both router hosts only |

The NCCL port of an SGLang engine needs no rule, because only the engine's own processes connect to it.

## Check the network interface

The routers, HAProxy, the engines and their sidecars listen on the address of one interface on their host. The default is the interface of the default route, so each host needs a default route unless `--interface` sets another interface. The interface must have one global address, or exactly one of the IP version of the default route.

List the interfaces and their addresses on a host:

```bash
ip -brief -4 address
```

The transport of the KV handoff adds a rule:

- **`ucx_tcp`**: The interface is not a bridge such as `docker0`. UCX does not list a bridge as a TCP device.
- **`ucx_rdma`**: Every engine host has a host channel adapter (HCA) port in the `ACTIVE` state with a verbs device.

## Synchronize the clocks

For a router pair, run NTP or chrony on both router hosts and on the witness host. The witness refuses a request that is signed more than 30 s from its own clock, and `plan` reports a router host whose clock is that far from the clock of the witness host.

## Verify the host

Print the platform of the Docker daemon as the SSH user of the host:

```bash
docker version --format '{{.Server.Os}}/{{.Server.Arch}}'
```

The command prints the operating system and architecture of the daemon when the user has access to it.

Print the security options of the daemon:

```bash
docker info --format '{{json .SecurityOptions}}'
```

The list must contain neither `name=rootless` nor `name=userns`.

On an engine host with NVIDIA GPUs, list the GPUs:

```bash
nvidia-smi --query-gpu=index,name,uuid,memory.total,memory.used --format=csv
```

Every engine host must report the same GPU name.

## Record the host keys

Run this step on the management workstation, in the directory that you deploy from. The deployment accepts only the host keys in the `--known-hosts` file, and reads no other known-hosts file.

Collect the key of each host into the file:

```bash
ssh-keyscan -t ed25519 <host> >> ssh.known_hosts
```

For an SSH port other than 22, add `-p <port>` to the command. Add the key of the jump host when the fleet uses one.

Print the fingerprint of each key and compare it with a trusted source, such as the console of the provider:

```bash
ssh-keygen -lf ssh.known_hosts
```

If your SSH key has a passphrase, load the key into the workstation's SSH agent. `init` and the first `run --hosts` can't log in with a password. For password-only hosts, write the fleet file and secrets file by hand and put the password in `sshPasswords`. See [SSH target](../reference/configuration/ssh.md).
