---
description: Freeze the deployment inputs and discover the hosts of a Narwhal fleet.
---

# Discover the deployment

The first gate runs up to three stages. `access` logs in to every host. `model` runs when `spec.engines.model.fetch` names a model source: it fetches the checkpoint and stages it on every engine host. `discover` inspects each engine host's GPUs, engine image and checkpoint, and writes the host inventory, the launch records, the fleet and the derived variables that every later stage reads. None of them installs Narwhal on a host.

Before the first `narwhal deploy run`, write the fleet file, its secrets file and the known-hosts file, and load the engine image on every engine host. Get the checkpoint there in one of two ways: name its source in `spec.engines.model.fetch` and let `model` fetch it, as in [Fetching the checkpoint](#fetching-the-checkpoint), or stage it by hand, as in [Staging and identifying the checkpoint](#staging-and-identifying-the-checkpoint). Narwhal checks the image but never copies it.

## Writing the fleet file

`narwhal deploy` reads its inputs from one [NarwhalFleet](NarwhalFleet.md) file, which every subcommand takes with `--fleet`, and its secrets from the file that `spec.ssh.secretsFile` names. Keep both in the ignored `config/` directory, such as `config/fleet.yaml` and `config/fleet-secrets.yaml`. A source checkout holds `config/fleet.example.yaml` and its secrets, `config/fleet-secrets.example.yaml`, to start from, and [Getting started](Getting-Started.md#writing-the-fleet-file) walks through one.

`discover` derives the engines from `spec.ssh.hosts`: every host runs the fewest engines that give the fleet two, each with an equal share of the host's GPUs, as [Engine topology](../configuration/04-Deployment-Inputs.md#engine-topology) describes. To place the engines yourself, give each one an entry of `spec.engines.nodes` whose `node` names a host of `spec.ssh.hosts`; engine `<n>` is the `<n>`-th entry, starting at 1. Discovery requires at least two engines with the same GPU product, GPU count and TP size. The primary router runs on `spec.ssh.router.host`, which defaults to engine 1's host.

A host's `destination` is `user@host`, `ssh://user@host:port`, or an OpenSSH alias carrying the username, port, and identity. `narwhal deploy` ignores a jump host in your SSH config; set `spec.ssh.jump` instead, as in [Jump host](../configuration/04-Deployment-Inputs.md#jump-host). Engines and routers that name one host share its entry and credential.

For password authentication, put the host's password under `sshPasswords` in the secrets file, keyed by the host's name. Key authentication uses the configured identity or the SSH agent, and never prompts: load a key that has a passphrase into the agent first.

Set `spec.ssh.knownHosts` to a known-hosts file that holds the key of every destination and of the jump host. Collect each key from a source you trust, such as the provider console, and check its fingerprint before you add it. Every `narwhal deploy` command checks each host's key against this file before it logs in, and never adds or changes a key in it.

Default service URLs use the global address on the engine's fabric interface: the one `discover` derives, or `spec.engines.fabricInterface` or the engine's own in `spec.engines.nodes`. The engine listens at `http://<address>:<engine port>`, and the attestation service at `http://<address>:<attestation port>/v1/attestation`.

Overrides for one engine, in its entry of `spec.ssh.engines`, where `engine` is its number:

| Field | Use when |
| --- | --- |
| `address` | The interface has several global addresses |
| `url` | The engine service is reachable through another address |
| `attestationUrl` | The attestation service is reachable through another address |

An engine bound to other ports sets them in `ports` of its entry of `spec.engines.nodes`.

## Fetching the checkpoint

Set `spec.engines.model.fetch`, and the `model` stage fetches the checkpoint once, on the workstation, then copies it into `spec.ssh.modelDir` on every engine host. It runs after `access` and before `discover`. The source is one of:

| `spec.engines.model.fetch.source` | Fetches |
| --- | --- |
| `hf://<owner>/<name>` | A Hugging Face Hub model repository at the commit `revision` names, by its full 40-character hash. A branch or tag is refused, because it can move |
| `s3://<bucket>/<prefix>` | Every object under the prefix of an S3-compatible bucket. `region` sets the bucket's region, `us-east-1` by default |
| An absolute path, or `file://<path>` | A directory on the workstation |
| `host:<path>` | A directory on each engine host, such as a shared mount, which each host copies into `spec.ssh.modelDir` |

`endpoint` points a `hf://` source at a Hub mirror, or an `s3://` source at a store other than AWS, such as `https://minio.example.com`. It must use `https`.

For a private repository or bucket, put the token in `modelToken` in the secrets file. An object storage token is `<access key ID>:<secret access key>`, with `:<session token>` after them for temporary credentials. The token stays in the workstation's `narwhal deploy` process and goes only into request headers, to the host it was issued for: a redirect to another host, as from the Hub to its download servers, goes without it. It never reaches an engine host, a command line, a log or the run record.

```yaml
spec:
  engines:
    model:
      name: <served model name>
      treeSha256: <model_tree_sha256>
      fetch:
        source: hf://<owner>/<name>
        revision: <full commit hash>
  ssh:
    modelDir: /srv/models/<model>
```

The stage fetches on the workstation, not on each host, so the token stays on the workstation, the source serves the checkpoint once, and the tree's digest is checked before any host receives it. The price is that every byte crosses the workstation's link to each host. For a large checkpoint behind a slow workstation link, use a `host:` source on shared storage, or stage the checkpoint by hand.

The fetch writes to `spec.ssh.modelCache`, `runs/models` by default, one directory per source and revision. Each file downloads beside its place as `<name>.narwhal-part`, and is renamed into place once it is whole and matches the size and the SHA-256 or Git blob ID the Hub lists. A fetch that stops part way resumes each part with a range request on the next run, but only onto the version it started from: the SHA-256 or Git blob ID the Hub lists, or the object's ETag, which the resumed request also sends as `If-Range`. A part of another version, or of an object storage source that lists no ETag, downloads again from the start. The cache keeps a record of each file's version and the SHA-256 of the bytes that arrived, in `files/` beside the tree. A cached file stays only while the source lists the same version and the file still holds those bytes, so a corrected object of the same size downloads again. The tree counts as fetched only once its digest equals `spec.engines.model.treeSha256`. When it differs, the fetch downloads again, once, each file whose bytes differ from its record and each file of a source that names no version, then fails if the digest still differs. A cache that still holds the expected tree, unchanged since, is used without fetching again.

On each engine host, the stage streams the tree over the SSH session into a hidden directory beside the model directory, hashes it there with the same code discovery uses, and renames it into place only when the digest matches. The model directory therefore holds the old tree or the whole new one, never part of one. A stage that stops part way leaves the hidden directory, and the next stage of that directory removes it. A host whose directory already holds the tree keeps it and receives nothing, so a directory staged by hand is hashed once and then reused. Engines that share a host and a model directory share one copy; hosts that share the directory through a network mount take turns under a lock beside it.

`spec.ssh.modelDir`, and each `modelDir` of `spec.ssh.engines`, must be an absolute path whose parent the SSH user can write, and must not be a symbolic link.

To learn a new checkpoint's digest, set `spec.engines.model.treeSha256` to 64 zeros and run `narwhal deploy run --until model`. The stage fetches the tree, checks each file against the source's listing, and fails with the tree's digest. Record the source and revision in the private record, set the digest in the fleet file, and run again: the cache keeps the files, so the second run only hashes them.

The stage's inputs are the source, the revision, the endpoint, the region, and the tree digest and each engine's model directory. A change to any of them runs it again; the token and the cache do not. Every run also reads the file status of each staged directory, without reading a file, and runs the stage again for a directory whose files changed or went, followed by `discover` and every stage after it.

The record of each host's staged directory is `staged.json`, in `stages/model/attempt-<n>/`. The host commands log to `logs/<host-id>.log` there.

With no `spec.engines.model.fetch`, the stage does not run, and the checkpoint is yours to stage.

## Staging and identifying the checkpoint

Set `spec.engines.model.name` to the served model name and `spec.ssh.modelDir` to the checkpoint directory on each engine host. `MODEL_DIR` in the commands below stands for that directory.

For an empty directory with a Hugging Face source:

1. Set `MODEL_REPO_ID` to the repository.
2. Set `MODEL_REVISION` to the full commit SHA.
3. Stage the same snapshot on every engine host:

    ```bash
    hf download "$MODEL_REPO_ID" --revision "$MODEL_REVISION" --local-dir "$MODEL_DIR"
    ```

4. Record the repository ID and commit SHA in the private record.
5. Compute the checkpoint's tree digest on one engine host. The digest module uses only the Python standard library, so the host's `python3` runs a copy of it from the workstation's Narwhal. With `KNOWN_HOSTS` set to the path of `spec.ssh.knownHosts`, and `<port>` the host's SSH port:

    ```bash
    K=(-o UserKnownHostsFile="$KNOWN_HOSTS" -o StrictHostKeyChecking=yes)
    CHECKPOINT=$(python -c 'import narwhal.deployment.launch_engine.checkpoint as m; print(m.__file__)')
    scp "${K[@]}" -P <port> "$CHECKPOINT" deploy@<host-a>:/tmp/narwhal-checkpoint.py
    ssh "${K[@]}" -p <port> deploy@<host-a> "echo '{\"model_dir\": \"$MODEL_DIR\"}' |
      python3 -I /tmp/narwhal-checkpoint.py"
    ssh "${K[@]}" -p <port> deploy@<host-a> rm /tmp/narwhal-checkpoint.py
    ```

    The options check the host's key against the known-hosts file that `narwhal deploy` uses, and refuse a host that is not in it. Leave out `-P` and `-p` for port 22, or when the destination is an SSH config alias that sets `Port`.

6. Set `spec.engines.model.treeSha256` to the output's `model_tree_sha256`.

Discovery hashes every regular file in each engine's model directory and refuses an engine whose tree digest differs from `spec.engines.model.treeSha256`. It also compares the path, size, and SHA-256 of every file across replicas. The comparison excludes the root `README.md` and the `.cache/huggingface/` metadata. Discovery refuses a symbolic link that resolves outside the model directory, names an absolute path, or has a relative target that climbs above the directory, because the container mounts only that directory. A directory of links into a Hugging Face cache, such as a `snapshots/<revision>` directory, fails this check; stage the checkpoint with `hf download --local-dir` as above. A replica mismatch stops discovery with an error that names the first differing file. When the replicas match each other but not the expected digest, the error names the engine and the digest it found.

### Staging a GGUF model on vLLM

A vLLM fleet can serve a GGUF file from an engine image that includes `vllm-gguf-plugin`, such as the one in [Building a GGUF engine image](#building-a-gguf-engine-image). Stage the GGUF file in the model directory beside the `config.json` and tokenizer files of the model it was converted from:

1. Set `BASE_REPO_ID` and `BASE_REVISION` to the repository and full commit SHA of the model the file was converted from.
2. Set `GGUF_REPO_ID`, `GGUF_REVISION` and `GGUF_FILE` to the GGUF repository, its full commit SHA and the file name.
3. Stage the same files on every engine host:

    ```bash
    hf download "$BASE_REPO_ID" --revision "$BASE_REVISION" \
      --include '*.json' --include '*.txt' --include '*.jinja' --local-dir "$MODEL_DIR"
    hf download "$GGUF_REPO_ID" "$GGUF_FILE" --revision "$GGUF_REVISION" \
      --local-dir "$MODEL_DIR"
    ```

    For a model with a multimodal projector, add the projector's file name after `"$GGUF_FILE"`. The GGUF plugin reads the projector from the directory of the GGUF file.

4. Set `spec.engines.model.file` to the GGUF file's path below the model directory, such as `<file>.gguf`.
5. Record both repository IDs and commit SHAs in the private record.

When an engine host keeps the model in another directory, set `modelDir` in that engine's entry of `spec.ssh.engines`; `model.file` is then below that directory. Every engine's directory must hold the same files, so `spec.engines.model.treeSha256` covers them all.

Discovery hashes the GGUF file with the rest of the directory and writes its SHA-256 to `NARWHAL_NODE_<n>_MODEL_SHA256` in `config/deployment.env`. To have discovery check the file against a known SHA-256, set `spec.engines.model.fileSha256`.

In each launch record, discovery pins the image's `vllm-gguf-plugin` version in `runtime.expected_packages`, and records the `NARWHAL_GGUF_PLUGIN_PYTHON_SHA256` and `NARWHAL_GGUF_PLUGIN_EXTENSION_SHA256` launch entries as `runtime.gguf_plugin_python_sha256` and `runtime.gguf_plugin_extension_sha256`. It adds `--load-format gguf` and `--hf-config-path /model` to `runtime.extra_args` when the `NARWHAL_ENGINE_ARGS` entry does not set them, and sets `runtime.tokenizer` to `/model` when no `NARWHAL_TOKENIZER` entry is set. The container mounts the model directory at `/model`.

When `config.json` has a `vision_config` or an `audio_config`, discovery also adds `--language-model-only`. vLLM then sets every multimodal input limit to 0, and the engine serves text prompts only. To keep multimodal input on every engine, add the `spec.engines.launch` entry `NARWHAL_LANGUAGE_MODEL_ONLY` with value `"false"` and stage the multimodal projector as in step 3.

Discovery fails when:

- the image has no `vllm-gguf-plugin`
- the `NARWHAL_GGUF_PLUGIN_PYTHON_SHA256` or `NARWHAL_GGUF_PLUGIN_EXTENSION_SHA256` entry is unset or is not a SHA-256 digest
- `spec.engines.model.file` names no file in the model directory, or a file without the `.gguf` extension
- the engines' GGUF files differ in SHA-256
- the `NARWHAL_ENGINE_BACKEND` entry selects SGLang or TensorRT-LLM

#### Building a GGUF engine image

[`deploy/vllm-gguf/Dockerfile`](https://github.com/athrael-soju/Narwhal/blob/main/deploy/vllm-gguf/Dockerfile) builds a CUDA engine image from `vllm/vllm-openai:v0.30.0`, pinned by digest. It installs `vllm-gguf-plugin` 0.0.5 and `gguf` 0.19.0, each checked against the SHA-256 in `deploy/vllm-gguf/requirements.txt`, and replaces the plugin's Python files with those at plugin revision `d4c1f0d082fc7cd4350da56689109a01c1f29d6c`, as the [dev CUDA runtime](../dev/CUDA-Runtime.md) does. The build fails unless the image holds the package versions and plugin digests of the vLLM dev templates.

Build the image once, then copy it to the engine hosts:

1. On a Linux x86-64 host with Docker, network access and a Narwhal checkout, build the image from the checkout root:

    ```bash
    docker build --progress=plain -t narwhal-vllm-gguf:0.30.0 deploy/vllm-gguf
    ```

    The build prints the plugin digests:

    ```text
    gguf_plugin_python_sha256=b08b2ffdf18e4314ed7e4a8cfd49de3520edd5d9bc9be4564d8a71b2265771e0
    gguf_plugin_extension_sha256=64521127698503e4b72053cd06adc9aa0448debb07715b2663b1250a816b2c1e
    ```

2. Copy the image to each engine host that did not build it, replacing `<engine-host>` with its SSH destination:

    ```bash
    docker save narwhal-vllm-gguf:0.30.0 | ssh <engine-host> docker load
    ```

3. On every engine host, print the image ID:

    ```bash
    docker image inspect --format '{{.Id}}' narwhal-vllm-gguf:0.30.0
    ```

    Every host must print the same ID.

4. Set `spec.engines.image` to that ID, and add the plugin digests as `spec.engines.launch` entries:

    ```yaml
        launch:
          - name: NARWHAL_GGUF_PLUGIN_PYTHON_SHA256
            value: <gguf_plugin_python_sha256>
          - name: NARWHAL_GGUF_PLUGIN_EXTENSION_SHA256
            value: <gguf_plugin_extension_sha256>
    ```

`narwhal-engine check` hashes the plugin in the image and fails when either digest differs from the launch record. An image with the plugin wheel's own Python files fails this check.

## Running discovery and access checks

`access` runs once for each host of the inventory. It logs in once and keeps the host's `hostname` output in `hostname.txt`, in `stages/access/<host-id>/attempt-<n>/` of the run directory. Its inputs are the SSH destinations and roles, which hosts have a password, `spec.ssh.jump` and the SHA-256 of the `spec.ssh.knownHosts` file, so a change to any of them repeats it.

`discover` runs once on the workstation after every `access` passes. It logs in to every host and inspects each engine host twice, read-only. The first inspection lists the GPUs with `nvidia-smi` or `rocminfo`, the interfaces and default routes with `ip`, and the HCA ports in `/sys/class/infiniband`, from which `discover` derives the [engine topology](../configuration/04-Deployment-Inputs.md#engine-topology) the fleet leaves out. The second inspects the GPUs, the engine image and the checkpoint, checks each checkpoint against `spec.engines.model.treeSha256`, and writes its output to `stages/discover/attempt-<n>/`: the generated configuration in `config/` and the inspection records in `discovery/`, both listed under [Discovery output](#discovery-output). Every later stage reads these files, never the ones in your `config/` directory. Its inputs are every field of the fleet that no later stage claims, which [Deployment run inputs](../configuration/04-Deployment-Inputs.md#deployment-run-inputs) describes, so a change to the hardware, model, image, checkpoint, launch policy, route or transport repeats discovery and every stage after it.

Each engine host needs:

- Python 3
- Docker, usable by the SSH user
- `ip`
- `rocminfo` or `nvidia-smi`
- the pinned engine image
- the checkpoint at `spec.ssh.modelDir`
- the run directory at `spec.ssh.runDir`

Each host runs every command under coreutils `timeout` and needs a writable `~/.cache/narwhal-commands/`, as [Host keys and time limits](../cli/Deploy.md#host-keys-and-time-limits) describes.

To run the stages alone, from the workstation:

```bash
narwhal deploy discover --fleet config/fleet.yaml --out runs/discovery/first-deploy
narwhal deploy access --fleet config/fleet.yaml
```

Alone, `discover` writes the generated configuration to the directory `--config` names, `config` by default, and its inspection records to `--out`. It prints `Generated private configuration in config; the subcommands read config/deployment.env from there`: the subcommands run alone after it read `deployment.env` from `--config` themselves. `access` reads the inventory discovery wrote, logs in once per physical host, prints each host ID with its roles, and saves the `hostname` output under `runs/access-<id>/`.

### Discovery output

Discovery reads the checkpoint's `config.json` and `tokenizer_config.json` and sets the [custom-code and convolutional-state launch settings](../configuration/05-Engine-Launch.md#runtime-launch-records-and-image-verification).

Discovery writes the generated configuration at mode 0600, in `config/` of the `discover` attempt:

| File                                | Content                                                                                                            |
| ----------------------------------- | ------------------------------------------------------------------------------------------------------------------ |
| `hosts.local.json`                  | Host IDs, SSH destination and password variable names, and the router, standby router, load balancer and engine roles on each host |
| `engine-launch.local.json`          | GPU allocation, image and model metadata, transfer devices, launch policy                                          |
| `engine-launch.sources.json`        | Inspection and policy records for each role                                                                        |
| `fleet.json`                        | Model, measured hardware and TP shape, engine URL references, initial roles, initial latency targets, profile path |
| `deployment.env`                    | Generated paths, fabric addresses, engine and attestation URLs, per-engine image and model-file hash values, and the topology variables discovery derived |

The inspection records, in `discovery/` at mode 0700:

| File                                                         | Content                                                                                                                                                                                                                                                                       |
| ------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `engine-<n>.json`                                            | GPU products and device mappings, the GPU driver, CUDA or ROCm version and HCA firmware under `drivers`, image identity and package versions, model-config hash and dtype, custom-code, convolutional-state and `multimodal` flags, fabric interface addresses, image runtime environment, and for a GGUF model `model_file` and `model_file_sha256` |
| `topology.json`                                              | Each engine's host, slot, GPU IDs, ports, fabric interface, transport, HCA port, GID index and RoCE mode, and the source of each value discovery derived. The run record keeps it, without the sources, as the `topology` product of `discover`                                                                                                      |
| `engine-<n>-checkpoint.json`                                 | Path, size, and SHA-256 of every checkpoint file, the exclusion policy, and `model_tree_sha256`                                                                                                                                                                               |
| `logs/`                                                      | SSH command logs                                                                                                                                                                                                                                                              |
| `engine-<n>-inputs.json`, `engine-launch.json`, `hosts.json` | Probe inputs and the candidate launch and host records                                                                                                                                                                                                                        |
| `manifest.json`                                              | Hashes of the generated configuration files and of the `spec.ssh.knownHosts` file, the engine roles, and the shared `model_tree_sha256`                                                                                                                                       |

## Confirming the launch policy

Each engine takes the GPU IDs `discover` derives, an equal share of its host's GPUs, with tensor parallelism set to that count. A `NARWHAL_GPU_IDS` or `NARWHAL_NODE_<n>_GPU_IDS` entry in `spec.engines.launch` replaces them; engines that share a host need disjoint lists. Every replica must have the same accelerator product, GPU count, and TP size.

Default serving policy:

| Setting                | Default                                                        |
| ---------------------- | -------------------------------------------------------------- |
| Transfer               | The transport `discover` derives, on the engine's fabric interface |
| Model dtype            | The checkpoint's dtype, otherwise bfloat16                     |
| KV dtype               | automatic                                                      |
| Requested cache block  | 128 tokens                                                     |
| Execution              | eager                                                          |
| Maximum context        | The model's `max_position_embeddings`, capped at 16,384 tokens |
| Maximum sequences      | 8                                                              |
| GPU memory utilisation | 0.9                                                            |
| Initial TTFT limit     | 10 s                                                           |
| Initial TPOT limit     | 0.125 s                                                        |
| Initial prefill pool   | The lowest-numbered engine                                     |
| Initial decode pool    | The remaining engines                                          |
| Profile path           | `runs/profiles.json` in the router's deployment directory      |

Override the policy with `spec.engines.launch` entries, each a `name` from the table and its `value` as a string:

```yaml
    launch:
      - name: NARWHAL_ENGINE_BACKEND
        value: sglang
      - name: NARWHAL_NODE_2_GPU_IDS
        value: "1"
```

| Entry name                                                                               | Meaning                                                                                                                       |
| ---------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------- |
| `NARWHAL_ENGINE_BACKEND`, `NARWHAL_ENGINE_CONNECTOR`                                     | Fleet `engine.backend` (`vllm`, the default, `sglang` or `trtllm`) and `engine.connector`                                     |
| `NARWHAL_DECODE_CUDA_GRAPH_MEMORY_GB`                                                    | GB of decode CUDA graph memory for each SGLang engine, required with the `mooncake` connector                                 |
| `NARWHAL_GPU_IDS`, `NARWHAL_TENSOR_PARALLEL_SIZE`                                        | Comma-separated GPU indices or NVIDIA UUIDs, and the replica TP size                                                          |
| `NARWHAL_MODEL_DTYPE`, `NARWHAL_BLOCK_SIZE`                                              | Model dtype (`bfloat16` or `float16`) and requested cache block size                                                          |
| `NARWHAL_CONTEXT_LENGTH`, `NARWHAL_MAX_SEQUENCES`                                        | `runtime.context_length` and `runtime.max_sequences`                                                                          |
| `NARWHAL_PREFIX_CACHING`, `NARWHAL_KV_EVENTS`, `NARWHAL_TOKENIZER`                       | `runtime.prefix_caching` and `runtime.kv_events`, each `true` or `false`, and `runtime.tokenizer`                             |
| `NARWHAL_LANGUAGE_MODEL_ONLY`                                                            | `true` or `false` for the fleet; `false` keeps multimodal GGUF input on vLLM. Discovery refuses a per-engine override         |
| `NARWHAL_ENGINE_ARGS`                                                                    | JSON array that replaces the default `runtime.extra_args`                                                                     |
| `NARWHAL_ENGINE_ENV`                                                                     | JSON object of launcher-supported environment fields that overrides the image environment                                     |
| `NARWHAL_TRANSFER_TRANSPORT`, `NARWHAL_TRANSFER_NET_DEVICES`, `NARWHAL_TRANSFER_DEVICES` | Transport (`ucx_tcp` or `ucx_rdma`), UCX network devices (`HCA:port` entries for RDMA), and a JSON array of RDMA device paths |

Discovery reads the transmit counter of each `HCA:port` that a `ucx_rdma` engine sharing its host with another `ucx_rdma` engine sends KV through, and refuses the fleet when a counter is unreadable: preflight needs it to check that their KV crossed the HCA.

Per-engine overrides use `NARWHAL_NODE_<n>_<name>`, such as `NARWHAL_NODE_2_GPU_IDS`. The initial TTFT and TPOT limits come from `spec.slo.ttftS` and `spec.slo.tpotS`, or 10 s and 0.125 s while the fleet leaves the targets to `fleet-limits`, and the engine API key, which discovery names in `engine.engine_api_key_env`, from `engineKey` in the secrets file. The fleet refuses a launch entry that another field sets or that names a credential.

With the `NARWHAL_ENGINE_BACKEND` entry set to `sglang`, discovery writes the [SGLang runtime fields](../configuration/05-Engine-Launch.md#sglang-runtime-fields) and requires the `sglang`, `torch` and `mooncake-transfer-engine` versions installed in the image, including CUDA builds such as `mooncake-transfer-engine-cuda13`. The cache block, execution, maximum sequence and GPU memory defaults apply to vLLM only. For SGLang, `NARWHAL_ENGINE_ARGS` defaults to an empty list, and discovery writes [`runtime.max_sequences`](../configuration/05-Engine-Launch.md#launch-settings-for-every-backend) only when you set a `NARWHAL_MAX_SEQUENCES` entry, from 1 to 256.

With the `NARWHAL_ENGINE_BACKEND` entry set to `trtllm`, discovery writes the [TensorRT-LLM runtime fields](../configuration/05-Engine-Launch.md#tensorrt-llm-runtime-fields) and requires the `tensorrt_llm` and `torch` versions installed in the image. `NARWHAL_ENGINE_ARGS` defaults to an empty list, and discovery writes [`runtime.max_sequences`](../configuration/05-Engine-Launch.md#launch-settings-for-every-backend) only when you set a `NARWHAL_MAX_SEQUENCES` entry.

Discovery writes the maximum context to `runtime.context_length` and `NARWHAL_ENGINE_ARGS` to `runtime.extra_args`. It fails when `NARWHAL_ENGINE_ARGS` sets a flag that one of the [launch settings for every backend](../configuration/05-Engine-Launch.md#launch-settings-for-every-backend) controls.

## Access failure handling

A failed remote command prints `<host-id>: blocked at <operation>; inspect <log>`. When the `model` stage cannot fetch or stage the checkpoint, the message names the reason in the same place, as in `<host-id>: blocked at stage the checkpoint: the tree's digest <digest> differs from NARWHAL_MODEL_TREE_SHA256 <digest>; inspect <log>`; a fetch on the workstation names the file or the source. When discovery cannot hash a model directory, the message names the reason after the operation, as in `<host-id>: blocked at hash checkpoint files: checkpoint entry resolves outside the model directory: <file>; inspect <log>`. A command that exceeds its stage's time limit prints `<host-id>: <operation> exceeded the <limit> <stage> time limit; inspect <log>`; [Host keys and time limits](../cli/Deploy.md#host-keys-and-time-limits) lists the limits and how to raise one.

If an input is missing, set the field the message names.

If the message says that the host key differs from the `spec.ssh.knownHosts` file or is missing from it:

1. Verify the destination and fingerprint independently, such as through the provider console.
2. Add or replace the entry in that file.

If authentication or the connection fails, check the username, credential, route, SSH port, and firewall.

Then run `narwhal deploy run` again. It repeats `access` for the hosts whose inputs changed, and resumes at the stage that failed.

[Pull the release images](02-Install.md)
