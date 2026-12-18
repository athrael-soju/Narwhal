---
description: Fetch and verify model checkpoints from Hugging Face Hub, S3-compatible object storage, pre-staged host directories, and Kubernetes volumes.
type: guide
---

# Model storage

Narwhal verifies every checkpoint against cryptographic digests before engines start. You can fetch checkpoints automatically from Hugging Face Hub or S3-compatible object storage during deployment, or point the fleet at pre-staged storage on SSH hosts and Kubernetes.

For every schema field and validation rule, see [Engines and model](../reference/configuration/engines.md).

## Choose a model source

| Source | Supported targets | Fetching behavior |
| --- | --- | --- |
| `hf://<owner>/<name>` | SSH, Kubernetes | Downloads a pinned 40-character Git commit from Hugging Face Hub or a Hub mirror |
| `s3://<bucket>/<prefix>` | SSH, Kubernetes | Downloads every object under a bucket prefix from AWS S3 or an S3-compatible endpoint |
| Pre-staged directory | SSH, Kubernetes (`modelVolume`) | Uses files already present on the engine hosts or mounted volume |
| Workstation path or `host:<path>` | SSH | Copies a local directory from the workstation or stages from a host path |
| Single `.gguf` file | vLLM (SSH, Kubernetes), llama.cpp (local) | Sets `spec.engines.model.file` and `fileSha256` alongside a tokenizer directory |

## Integrity and digest pinning

- **`spec.engines.model.treeSha256`**: Required on SSH fleets and whenever `spec.engines.model.fetch` is set. On Kubernetes without `fetch`, omitting `treeSha256` lets the first successful `discover` pin the mounted tree and record it in `status.model.treeSha256`.
- **`spec.engines.model.fileSha256`**: Required together with `spec.engines.model.file` for single-file `.gguf` models.
- **`NARWHAL_MODEL_CONFIG_SHA256`**: Optional launch input that verifies the SHA-256 digest of `config.json` during discovery.
- **Immutable revisions**: `hf://` fetches accept only a full 40-character hexadecimal commit hash in `revision`. Mutable branches and tags are rejected.

## Hugging Face Hub (`hf://`)

### Automated fetch on SSH hosts

Pass an `hf://` URI to `narwhal deploy init`. For gated or private repositories, export your Hub token first and name the variable with `--model-token-env`:

```bash
export HF_TOKEN=<your-hub-token>
narwhal deploy init \
  --hosts deploy@host-a,deploy@host-b \
  --known-hosts ssh.known_hosts \
  --model hf://<owner>/<name> \
  --model-token-env HF_TOKEN
```

`init` resolves the `main` commit SHA, downloads the checkpoint once to `runs/models` on the workstation, computes `treeSha256`, and writes `modelToken` into the secrets file. During `narwhal deploy run`, the `model` stage copies files to each engine host under `~/narwhal/models/<name>` and skips hosts that already match.

### Automated fetch on Kubernetes

Set `spec.engines.model.fetch` with a 40-character `revision` and `treeSha256`, plus an optional `tokenSecret` for private repos and `endpoint` for an internal Hub mirror:

```yaml
spec:
  engines:
    model:
      name: served-model
      treeSha256: <64-hex-sha256>
      fetch:
        source: hf://<owner>/<name>
        revision: <40-hex-commit>
        endpoint: https://huggingface.co
        tokenSecret:
          name: model-token
          key: token
```

Only the `model` stage Job mounts the model volume writable and reads `tokenSecret`. Engine pods always mount the volume read-only at `/model`.

### Manual Hub download caveat

When staging a Hugging Face repository manually onto hosts or a PersistentVolumeClaim, download directly into a real directory (`hf download <repo> --revision <commit> --local-dir <dir>`). Do not point Narwhal at a Hugging Face cache `snapshots/<revision>` folder, because its symlinks resolve outside the model directory.

## S3-compatible object storage (`s3://`)

Use `s3://<bucket>/<prefix>` for AWS S3 or any S3-compatible store such as MinIO, Ceph RGW, or Cloudflare R2.

### Credential format

Narwhal reads S3 credentials as a single colon-delimited string:

```text
<access key ID>:<secret access key>
```

Append `:<session token>` for temporary Security Token Service (STS) credentials. Store that value in your `--model-token-env` variable on SSH hosts or in `fetch.tokenSecret` on Kubernetes.

### Custom endpoints and regions

Set `fetch.endpoint` to an `https://` URL for non-AWS stores, and `fetch.region` (default `us-east-1`) to match the bucket's signing region:

```yaml
spec:
  engines:
    model:
      name: served-model
      treeSha256: <64-hex-sha256>
      fetch:
        source: s3://models-bucket/served-model/v1
        endpoint: https://s3.example.com
        region: us-east-1
        tokenSecret:
          name: s3-model-creds
          key: token
```

## Kubernetes model volumes

Every Kubernetes `NarwhalFleet` declares exactly one volume source in `spec.engines.modelVolume`. By default, the Helm chart permits only `persistentVolumeClaim`.

To allow other volume types, the cluster administrator enables them in the chart values:

| Volume type | Helm chart values to enable | Notes |
| --- | --- | --- |
| `persistentVolumeClaim` | Enabled by default | Claim in the fleet namespace, mounted read-only on engine pods |
| `hostPath` | `modelVolumeSources`, `modelHostPathPrefixes` | Existing node directory outside system, kubelet, and runtime paths. Runs one fetch Job per node when `fetch` is set |
| `nfs` | `modelVolumeSources`, `modelNfsServers`, `modelNfsPathPrefixes` | Must not overlap or contain the NFS export backing `narwhal-state` |
| `csi` | `modelVolumeSources`, `modelCsiDrivers` | Ephemeral Container Storage Interface (CSI) volume with optional `volumeAttributes`. The driver must not reach `narwhal-state` |

!!! warning

    The state claim stores the salt of every run. Do not list an NFS directory that is the export behind the state claim, contains it or lies within it, or a CSI driver that can reach its storage.

For the full list of blocked `hostPath` system directories and Helm install flags, see [Allow the model volume source](../deploy/helm-chart.md#allow-the-model-volume-source).

## Pre-staged directories on SSH hosts

Over slow links from your management workstation, stage the checkpoint directly on every engine host at the same absolute path (with `config.json` at the root and no `:` or `,` in the path) or mount shared storage there, then pass that path to `narwhal deploy init --model <path>`. See [Configure the checkpoint source](../deploy/ssh.md#configure-the-checkpoint-source).
