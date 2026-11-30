---
description: Pull the release's narwhal-host image and the other images each SSH host runs. Check each image ID against the release manifest. After discovery, copy each host's role files.
---

# Pull the release images

Two stages run once for each host.

- `images` runs right after `access`. It pulls the images the host runs from the release that `spec.release` pins, and checks every image ID against the [release manifest](Kubernetes.md#the-release-manifest).
- `roles` runs after `discover`. It copies the host's role files into its deployment directory.

Every stage after `images`, the model staging and discovery included, runs its host commands in a container of the release's `narwhal-host` image. A host needs Docker and its accelerator runtime, and no Python.

## Pulling the release images

Each host needs Docker Engine, running as root, with the SSH user able to reach `/var/run/docker.sock`, usually through membership of the `docker` group. Rootless Docker does not work: the host image refuses a remapped user namespace. [Preparing SSH hosts](Getting-Started.md#preparing-ssh-hosts) lists the rest.

`images` reads the release manifest that `plan` and `run` read, from the GitHub release of `spec.release.version` or from the copy that `--release-manifest FILE` names. Its SHA-256 must equal `spec.release.manifestSha256` in both cases. Each host pulls:

| Image | Hosts |
| --- | --- |
| `narwhal-host` | Every host. It runs every Narwhal command, and the routers, sidecars and witness |
| `haproxy` | The load balancer's host |
| `prometheus`, `grafana`, `grafana-image-renderer` | The primary router's host, which runs the monitoring stack |
| The release's tested engine image for the fleet's backend | Each engine host, when `spec.engines.image` names that image by reference, digest or image ID |

Every image a host runs comes from the manifest. The exception is an engine image of the fleet's own, which the operator loads on the engine hosts and `engine-check` checks by ID. The stage refuses a `spec.images.haproxy` other than the release's HAProxy:

```text
spec.images.haproxy is <image>, but release <version> pins HAProxy <reference>; SSH hosts run the release's HAProxy, so remove spec.images.haproxy or pin the release whose manifest names that image
```

The stage also refuses a release whose Prometheus, Grafana or renderer differ from the ones that the monitoring stack of the workstation's Narwhal runs. Deploy with the Narwhal of the release the fleet pins.

The stage pulls an image by its pinned reference only when the host lacks it, then reads its ID with `docker image inspect`. It accepts two IDs. One is the image's digest, which Docker's containerd image store reports as the ID. The other is the config digest that the manifest records for the host's platform, which the classic image store reports. Any other ID stops the stage:

```text
node-1: narwhal-host ghcr.io/athrael-soju/narwhal-host@sha256:<digest> has image ID sha256:<id> on linux/amd64, which the release manifest does not record; remove that image from the host and run again, or pin the manifest of the release it belongs to
```

The host then holds an image under that reference that is not the release's, for example one built or loaded by hand. Remove it with `docker image rm` and run again. `images` then pulls the release's image. A host where the SSH user cannot reach the daemon stops with `<user> cannot reach the Docker daemon: <Docker's error>; add the user to the docker group`.

Each run checks that every image a host's `images` stage recorded is on that host. When an image is gone, `images` reruns for that host only.

The evidence of each host is in `stages/images/<host-id>/attempt-<n>/`. `images.json` records the release, the host's platform, and each image's reference and ID. The host's log is in `logs/` beside it. Each host command of the stage may run for 1,800 seconds. `spec.timeouts.stages.images` changes this limit.

## Copying the role files

`roles` writes every host's role files from the configuration that `discover` wrote. It copies this host's files into its deployment directory, `~/Narwhal-deploy/<run ID>`, where every later stage of the run works. The files go over SSH as one archive. The stage checks each file against its SHA-256 on the host before the file replaces the previous copy. Each file is mode 0600:

| File | Content | Path in the deployment directory |
| --- | --- | --- |
| `.env.<role>` | One role environment per role on the host | `runs/deployment/.env.<role>` |
| `engine-launch.engine-<n>.json` | The selected launch record for each engine role | `config/engine-launch.engine-<n>.json` |
| `fleet.local.json` | The fleet configuration from discovery, on the router hosts | `runs/deployment/fleet.json` |
| `profiling-limits.json` | Profiling limits from each engine's sequence limit, on the router hosts | `runs/deployment/profiling-limits.json` |
| `cache_capture_hook.py`, `transfer_measure.py` | Helper snapshots for engine hosts of a backend that uses them | `runs/deployment-tools/` |

The stage refuses a fleet whose `hardware.accelerator`, `hardware.accelerators_per_engine` or `hardware.tensor_parallel` differs from an engine's launch record `accelerator`, number of `gpu_ids` or `tensor_parallel_size`. The error names the role and the field. [Inspecting every engine host](03-Validate-Engines.md#inspecting-every-engine-host) then checks each launch record against its host's GPUs.

Each role environment sets `NARWHAL_DEPLOYMENT_REVISION` to `spec.release.manifestSha256`, so every launch plan and attestation records the release the host runs.

Every value in a role environment comes from an input whose change reruns `roles`, as [Rerunning after a change](../Deploy.md#rerunning-after-a-change) lists. The router role files also hold the primary router's origin and the `spec.ssh.monitoring` settings, for a [role shell](#opening-a-role-shell) or a monitoring stack started by hand. A change to one of those settings reruns `roles` on every host and restarts no engine.

Engine hosts of a backend that captures its cache layout or measures its handoffs receive a helper snapshot. It comes from the Narwhal that runs `narwhal deploy`. Each engine's role environment holds the path and the SHA-256 of every snapshot:

| Helper snapshot | Delivered for | Path variable | SHA-256 variable |
| --- | --- | --- | --- |
| `cache_capture_hook.py`, from `narwhal.backends.<backend>` | vLLM, the default, and TensorRT-LLM | `NARWHAL_CACHE_CAPTURE_HOOK` | `NARWHAL_CACHE_CAPTURE_HOOK_SHA256` |
| `transfer_measure.py`, from `narwhal.backends.sglang` | SGLang | `NARWHAL_TRANSFER_MEASURE_TOOL` | `NARWHAL_TRANSFER_MEASURE_SHA256` |

The snapshots use the Python standard library only. `narwhal-engine prepare` and `narwhal deploy fabric` check a snapshot against its SHA-256 before they use it.

`stages/roles/<host-id>/attempt-<n>/roles/` holds every host's role files as that attempt wrote them, with the host's log in `logs/` beside it.

## How host steps run

Every stage after `images` runs its host commands with `docker run --pull never` from the `narwhal-host` image ID that `images` recorded. The load balancer runs the HAProxy image ID that `images` recorded in the same way. A host therefore never runs a release image that the stage did not check. The container runs as the SSH user, with:

- the host's network and user namespace,
- the Docker socket, so the engine and HAProxy containers it starts run beside it on the host,
- `/dev` read-only,
- the deployment directory, and each engine's model and run directory, at their host paths. A path the step passes to Docker then names the same file on the host.

A step that needs more asks for it:

- Discovery gets whichever GPUs the host has.
- `model` gets a writable parent of each model directory.
- Engine inspection gets the GPUs.
- Fabric qualification over RDMA gets the verbs devices and locked memory.
- The monitoring stage gets the host's process namespace.

 The router, sidecars and witness run as detached containers of the same image, with `--init` and Docker's `on-failure` restart policy.

## Opening a role shell

`narwhal deploy shell --run` opens a shell in the host image on a role's host, in the run's deployment directory, with the role environment loaded. The commands that run a stage alone run there:

```bash
narwhal deploy shell --role engine-1
```

`--run` names a run directory whose `roles` stage passed. The shell finds the host and the deployment directory from its record. The router shell takes `--role router`. Without `--run`, `shell` opens a login shell on the host itself.

Each stage of the run works in `runs/deploy/<run-id>/stages/<stage>/<instance>/attempt-<n>/` under the deployment directory. An engine's launch directory is therefore `runs/deploy/<run-id>/stages/engine-prepare/engine-<n>/attempt-<k>/launch`. The run ID is in the run record.

[Validate and start engines](03-Validate-Engines.md)
