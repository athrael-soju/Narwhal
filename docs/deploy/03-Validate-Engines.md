---
description: Validate and start every vLLM, SGLang or TensorRT-LLM engine in a Narwhal fleet.
---

# Validate and start engines

The third gate checks each engine host. It then prepares, checks, starts and probes each engine, captures its live cache layout, and groups the engines that share a fabric budget. Each engine stage runs once for each engine role, on its engine host, in the role's environment of the installed deployment directory. `cache-groups` runs once on the workstation.

Each stage below gives the command it runs. To run a stage alone, run its command in the engine's [role shell](02-Install.md#opening-a-role-shell), with paths of your own in place of the attempt directories.

## Inspecting every engine host

`engine-inspect` runs after `images`, in the host image with the host's GPUs:

```bash
narwhal-engine inspect-host --out <attempt>/inspection
```

Before `engine-inspect` runs again, `run` stops this run's sidecar and engine container of that role, whose ports the inspection checks. It stops each one only while its recorded identity matches. When you run the command alone for a native engine, add `--backend native`. `narwhal deploy` starts container engines only. The inspection reads the launch record that `NARWHAL_ENGINE_LAUNCH_CONFIG` selects and the role environment, and runs every check:

| Check | Passes when |
| --- | --- |
| `accelerators` | The host's GPUs run the runtime that `gpu_visibility_env` selects: ROCm for `ROCR_VISIBLE_DEVICES`, CUDA for `CUDA_VISIBLE_DEVICES`. Each `gpu_ids` entry names a distinct GPU on the host by index or UUID. Each selected GPU's product equals `accelerator`. On ROCm, `accelerator_devices` maps `/dev/kfd` and the render device of each selected GPU. A ROCm GPU's index is its `rocminfo` agent number, and its product is the agent's `Marketing Name`. A CUDA GPU's index, product and UUID come from `nvidia-smi`. Its device node `/dev/nvidia<minor>` takes the minor number that the driver reports for its PCI bus ID. That number differs from the index on a host that exposes only some of a machine's GPUs |
| `image` | For a container engine, `NARWHAL_ENGINE_IMAGE` is the local image ID, or a registry digest among the local image's `RepoDigests` |
| `engine_user` | The inspection reads the user and groups the engine runs as. A container engine runs as the image's user with the image's groups, because its launch sets neither `--user` nor `--group-add`. The inspection reads them from a process it starts from the image with no network. A native engine runs as the user that runs `narwhal-engine`. The engine user must run in the inspection's user namespace. A container under rootless Docker or userns-remap fails, because its IDs are not the IDs that the device owners name |
| `model` | The model files pass the checks that `prepare` applies, read the same way. `NARWHAL_MODEL_DIR/config.json` matches `NARWHAL_MODEL_CONFIG_SHA256`. The directory's tree digest matches `NARWHAL_MODEL_TREE_SHA256` when it is set. When `NARWHAL_MODEL_SHA256` is set, `NARWHAL_MODEL_PATH` has that SHA-256 |
| `run_directory` | `NARWHAL_RUN_DIR` is a directory |
| `fabric_interface` | `NARWHAL_FABRIC_INTERFACE` is up and holds `NARWHAL_NODE_<n>_IP` |
| `ports` | These ports are free to bind. The engine port, at the address the engine binds. A container engine binds every address of the endpoint's family. A native engine binds the endpoint's host. The vLLM NIXL side channel, SGLang bootstrap server or TensorRT-LLM transfer port. The attestation port of `NARWHAL_NODE_<n>_ATTESTATION_URL`. For `ucx_tcp`, each UCX listener needs one free port of `NARWHAL_UCX_TCP_PORT_RANGE` at `NARWHAL_NODE_<n>_IP`. There is one listener per TP rank on each device of `transfer.net_devices` |
| `devices` | Each path in `accelerator_devices` and `transfer.devices` is a character device. So is each selected GPU's device node. None has an access control list, and the engine's user can read and write each one |

A device passes the permission check when the engine's user is root, or when the device's mode grants read and write to that user. The check applies the owner bits when the user owns the device. Otherwise it applies the group bits when the user's group or one of its groups owns the device. Otherwise it applies the other bits. It reads the mode bits only. It refuses a device that carries an access control list, because the list's mask replaces the group bits.

On ROCm, the check covers `/dev/kfd` and each selected `/dev/dri/renderD<minor>`. A ROCm container that runs as a non-root user passes in one of two cases. Its image gives that user the devices' group, such as `render` or `video` with the host's group ID. Or the devices grant access to every user.

The inspection writes `host-inspection.json` at mode 0600. It holds the launch record's allocation fields (`role`, `accelerator`, `gpu_ids`, `tensor_parallel_size`, `accelerator_devices`, `network_mode`, `transfer` and `environment`), each check's observations, the failures and `passed`. Commands it runs on the host log to `inspection.log`. Both files come back to `stages/engine-inspect/engine-<n>/attempt-<k>/inspection/`.

On success the inspection prints `engine-<n>: host inspection passed; evidence in <path>`. When a check fails, it still writes `host-inspection.json`, then exits 1 and names every failed check. This fails the stage's gate. A missing or malformed input exits 2 before any check runs, such as an unset `NARWHAL_FABRIC_INTERFACE` or an attestation URL without an HTTP port. A failed check reads:

```text
narwhal-engine: inspect-host: ports: the engine port 8000 at 0.0.0.0 is unavailable: [Errno 98] Address already in use; inspect runs/host-inspection-<id>/host-inspection.json
```

Free an unavailable port, restore a missing device or its permissions, or correct the input that set the launch record. Then run again.

When an engine's UCX TCP port range lies inside the host's `net.ipv4.ip_local_port_range`, outgoing connections take ports of the range as their source ports. The range is `ucxTcpPortRange` in `spec.engines.ports` or in the engine's own `ports`. After an engine stops, those ports stay in TIME-WAIT for about a minute and cannot be bound. Reserve the range for listeners with `net.ipv4.ip_local_reserved_ports`, which needs root, or choose a range outside `ip_local_port_range`. `narwhal deploy plan` refuses a `ucx_tcp` engine whose range shares a port with `ip_local_port_range` that the host does not reserve, as [What plan checks on each host](../cli/Deploy.md#what-plan-checks-on-each-host) lists.

The `roles` stage checks the fleet's `hardware` fields against the launch records, as [Copying the role files](02-Install.md#copying-the-role-files) describes. An inspection that passes on every host ties them to the hosts.

## Preparing, checking, and starting each engine

`engine-prepare`, `engine-check` and `engine-start` run in turn for each engine, each after the one before it. `engine-prepare` writes the launch plan:

```bash
narwhal-engine prepare --out <attempt>/launch
```

The launch directory stays on the engine host, as `runs/deploy/<run-id>/stages/engine-prepare/engine-<n>/attempt-<k>/launch/` in the deployment directory. Every later stage of the engine uses that directory. `launch.json` comes back to the attempt on the workstation.

`container.env` in the launch directory holds the engine's environment, credentials included, at mode 0600. The run does not copy it back. `launch.json` records the file's `env_sha256` as an HMAC-SHA256 under `env.salt`, which is 32 random bytes at mode 0600 that also stay on the host. The copy of `launch.json` on the workstation therefore cannot confirm a guessed credential. A launch directory prepared by an earlier release keeps the file's plain SHA-256.

The launcher builds one launch plan per engine with these properties:

| Property                      | Value                                                                                                                                                                                                                                       |
| ----------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Serving command               | vLLM: `python3 -m vllm.entrypoints.openai.api_server` inside `NARWHAL_ENGINE_IMAGE`. SGLang: `python3 -m sglang.launch_server`, and TensorRT-LLM: `trtllm-serve serve`, each started by the Narwhal launch wrapper inside `NARWHAL_ENGINE_IMAGE`                                         |
| Model mount                   | `NARWHAL_MODEL_DIR`, read-only at `/model`. vLLM loads a GGUF file from its path under `/model`                                                                                                                                             |
| Devices                       | The configured devices with the selected TP allocation                                                                                                                                                                                      |
| KV connector                  | vLLM: `NixlConnector` with `kv_role=kv_both`, the UCX backend, `enforce_handshake_compat=true`, and `kv_load_failure_policy=fail`. SGLang: the `mooncake` transfer backend. Every engine launches as prefill with `--enable-pd-role-switch`. TensorRT-LLM: the C++ cache transceiver with the `UCX` or `NIXL` backend, set in `engine.json` |
| Side-channel address and port | The role environment, for the vLLM NIXL side channel, the SGLang bootstrap server or the TensorRT-LLM transfer port                                                                                                                                                         |
| Transport                     | `UCX_TLS` of `tcp,sm,self,<gpu>` for `ucx_tcp`, or `rc,sm,self,<gpu>` with `UCX_SHM_DEVICES=none` for `ucx_rdma`                                                                                                                                                       |
| Prefix caching                | On by default, turned off through `runtime.prefix_caching`                                                                                                                                                                                  |
| Cache events                  | Published by the engine over private IPC sockets under `/tmp/narwhal-<uid>/` while prefix caching and `runtime.kv_events` are on                                                                                                            |
| Cache event opt-out           | [Prefix caching and cache events documentation](../configuration/05-Engine-Launch.md#prefix-caching-and-cache-events)                                                                                                                       |

For the [capacity trial](07-Serve-and-Measure.md#running-the-initial-capacity-trial), turn prefix caching off with a `NARWHAL_PREFIX_CACHING` entry of `"false"` in `spec.engines.launch`. `narwhal deploy run --trial` refuses to run the trial otherwise. The entry is a discovery input. Changing it on a running fleet repeats discovery and every stage after it.

For a separate tokenizer at `PATH`, add a `NARWHAL_TOKENIZER` entry with value `PATH` to `spec.engines.launch`.

`launch.json` holds the immutable image, the complete serving command, the mounts and device mappings, the endpoint, the application revision and the source hashes.

For a GGUF model, `prepare` checks the file against `spec.engines.model.fileSha256`, or the SHA-256 discovery recorded, and records its SHA-256 as `model_sha256` in `launch.json`. `check` and `start` refuse the file if it changes, becomes a symbolic link, or leaves the model directory.

`engine-check` checks the image and the plan, and returns `checked.json` and `image-check.log`:

```bash
narwhal-engine check --run <launch>
```

A passing check confirms, for every backend:

- the immutable image identity and runtime identity
- the pinned package versions
- the custom-code requirements
- the plan hash
- the resolved prefix-caching setting and cache-event endpoints, matched against the plan

For vLLM, the check also confirms:

- the connector
- the tokenizer and its custom-code metadata
- the DS convolutional-state layout, when required
- the GGUF plugin's Python source and CUDA extension digests, when the launch record pins them

For SGLang, the check also parses the serving arguments. The launch wrapper replaces some SGLang parts to [keep Mooncake registrations across role switches](../configuration/05-Engine-Launch.md#sglang-runtime-fields). The check confirms that the image's SGLang has each of those parts. For TensorRT-LLM, it also checks for `trtllm-serve` and reads block reuse from the `--config` file.

The check writes [`checked.json`](../configuration/05-Engine-Launch.md#runtime-launch-records-and-image-verification).

A failed check names the failing package, tokenizer, identity check, or missing SGLang part.

The check uses the tokenizer at `runtime.tokenizer`, or the model directory when that field is unset.

For a container engine, the check logs to `image-check.log` and resolves the tokenizer path in the image and its mounts, including `/model` for `NARWHAL_MODEL_DIR`. For a native engine, the check logs to `runtime-check.log` and resolves the tokenizer path on the host. Each check appends its attempt identifier, the launch-plan hash, and the subprocess output to the check log.

A rejected check fails the stage's gate. Fix the image or the input it names and run again.

`engine-start` starts the engine and waits for its health endpoint, within the stage's time limit less 60 seconds:

```bash
narwhal-engine start --run <launch> --ready-seconds <seconds> --replace-unrecorded
```

It first removes the container of the engine's previous start, while that container still runs from its recorded start. It returns `container.id` and `container-start.json`, and records the container's ID and start time as the engine's identity, which every later `run` and `status` checks. When a container exits or does not answer, `engine-start` removes it and keeps its last 200 log lines in the attempt's `engine.log`. The container has no restart policy, so an engine that stops stays down until the next `run`.

A launch directory starts one recorded engine. When `engine-start` reruns on a directory whose container the run recorded, it stops nothing. `engine-prepare` writes a fresh directory and the run continues from there.

A run that is interrupted or cancelled during `engine-start` can leave a start it never recorded. Such a start spends nothing. The next `run` resumes at `engine-start` from the same checked directory. `--replace-unrecorded` first removes the container that the start left. This is the container in `container.id`. When the start stopped before it wrote `container.id`, it is the container that carries the plan's container name. It moves `container.id` and `container-start.json` to `released-starts/<container ID>/` in the launch directory.

A directory that holds `cache-layout.json`, `cache-layout.pending.json`, `cache-probe.id`, `attestation/` or `published-attestation.json` keeps its start, because those records name its engine. The run removes the unrecorded container and prepares a fresh directory.

When vLLM exits and requests `trust_remote_code=True` or `VLLM_SSM_CONV_STATE_LAYOUT=DS`, keep the failed attempt's evidence and correct the checkpoint or the discovery input. Then run again. The changed discovery input repeats every stage from `discover`.

### Docker command deadlines

Docker commands run within the stage budgets in [Stage deadlines and recovery](../Dev-Runtime.md#stage-deadlines-and-recovery). Cleanup after a timeout or cancellation follows [Docker command reconciliation](../dev/Recovery-and-Qualification.md#docker-command-reconciliation).

## Proving the live HTTP process

`engine-probe` runs once the engine answers `/health`, and returns its responses to `probe/` in the attempt:

```bash
narwhal-engine probe --run <launch> --out <attempt>/probe
```

The probe reads the engine's credential and served model name from the launch directory. It checks, in order, and stops at the first failure:

1. The plan hash in `checked.json` matches `launch.json`.
2. The engine that `start` recorded is still serving. For a container engine, the container in `container.id` runs the checked image and has not started again since `container-start.json`. For a native engine, the process in `native-process.json` is the same process. An endpoint answers for whichever process holds its port, so this keeps an engine left from another launch from passing.
3. `/health` answers with a 2xx status.
4. The engine version equals the checked `engine_version`. vLLM and TensorRT-LLM report it at `/version`, and SGLang at `/server_info`.
5. `/v1/models` lists the plan's `served_model_name`.
6. On vLLM, `/metrics` publishes a `process_start_time_seconds` within 2 seconds of the recorded container start, or equal to the native launch record's.
7. On vLLM and TensorRT-LLM, one completion of `The sea is` with `max_tokens` 32 and `temperature` 0 returns text.

SGLang publishes no process start over HTTP, and serves a completion only with a peer engine for the other leg. [Attestation](05-Attest.md) reads the SGLang process start on the host, and [preflight](06-Profile-and-Preflight.md) sends paired completions.

Each response lands in `--out` at mode 0600 as it arrives: `health.txt`, `version.json`, `models.json`, `metrics.txt` on vLLM and `completion.json` on vLLM and TensorRT-LLM. `version.json` holds only `{"version": ...}`, because `/server_info` also returns the engine's API key. When every check passes, the probe writes `probe.json`. It holds the role, endpoint, plan hash, checked version, container ID or native process, model, the vLLM process start, and the SHA-256 of each response. It then prints a line such as `engine-1: engine health, version, model, process start and completion passed.`

A failed check exits 1, fails the stage's gate and keeps the responses that led to it, such as `version.json` with the version the engine reported. If the probe reports another version, compare the container that serves the endpoint with the recorded image and container ID. The probe refuses an `--out` directory that already holds its files, so probe each attempt into its own directory.

Keep other traffic off the engines until the routers start: fabric qualification and profiling need them idle.

## Capturing the live cache layout

`cache-capture` runs after `engine-probe` for a vLLM or TensorRT-LLM engine, and writes `cache-layout.json`, with one record per TP rank, into the launch directory:

```bash
narwhal-engine capture-cache --run <launch>
```

The file comes back to the attempt. Its SHA-256 is the engine's cache geometry. A change repeats `cache-groups` and the fabric stages of the engine's group, as the [rerun table](../Deploy.md#rerunning-after-a-change) lists.

`narwhal-engine` rejects `capture-cache` for an SGLang plan. The cache geometry of an SGLang engine is its measured KV handoff, which `transfer-measure` measures, as [Measuring KV handoffs](04-Qualify-Fabric.md#measuring-kv-handoffs) describes.

## Deriving cache-equivalence groups

Engines in one cache-equivalence group share one fabric budget. Two engine roles share a group when they match in:

- the image ID and the model configuration SHA-256 that discovery observed
- `accelerator`, `tensor_parallel_size`, `gpu_visibility_env`, `runtime` and `transfer.transport` in their launch records
- their live cache geometry. On vLLM and TensorRT-LLM this is every TP rank's captured layers, page sizes, block sizes and `kv_cache_layout`. On SGLang it is the measured series, prompt length and payload bytes per handoff.

The group's representative is its lowest-numbered role.

`cache-groups` runs once on the workstation after every `cache-capture` or `transfer-measure`. It reads these files:

- the launch records that discovery wrote
- each role's discovery record, from its `sources.runtime`
- each role's launch record, from the role files of the `roles` stage

It also reads each engine's `cache-layout.json` or `transfer.json` from its attempt. It writes `cache-groups.json` to its attempt.

To run it alone, copy each engine's `cache-layout.json` to the workstation and pass one file for every engine role and the run directory. It reads the launch records from the `--config` directory:

```bash
narwhal deploy cache-groups --run .narwhal/runs/first-fleet --out runs/cache-groups/first-fleet \
  --cache-layout engine-1=runs/cache-layouts/engine-1.json \
  --cache-layout engine-2=runs/cache-layouts/engine-2.json
```

On SGLang, pass `--transfer-record engine-<n>=<path>` instead, with the `transfer.json` that [`narwhal deploy transfer-measure`](04-Qualify-Fabric.md#measuring-kv-handoffs) wrote for the role, such as `runs/transfer-measure/first-deploy/engine-1/transfer.json`. Run alone, the command reads the launch records from `engine-launch.local.json` in the `--config` directory. Every cache layout and transfer record names the SHA-256 of the launch record its engine was prepared from. The command refuses a record that names another.

It also refuses:

- a role without the file its engine needs
- a file for a role that has none
- a role file's record that differs from the launch records
- a cache layout that lacks a TP rank or was captured from another image or model configuration
- an `--out` directory that already holds `cache-groups.json`

It prints one line per group, such as:

```text
3f0c2a9d81b4e675: representative=engine-1; roles=engine-1,engine-2
```

and writes `cache-groups.json` at mode 0600. The file holds each group's ID, its static-input `signature`, representative, roles and geometry. It also holds each role's inputs and the SHA-256 of the files it read.

[Qualify the transfer fabric](04-Qualify-Fabric.md)
