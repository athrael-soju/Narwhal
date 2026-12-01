---
description: Generate and serve attestation documents for the live vLLM, SGLang or TensorRT-LLM engines of a Narwhal fleet.
---

# Attest live engines

The fifth gate binds each live engine to its checked plan and serves that binding from an attestation sidecar. It then writes the attested engine contract into each router's fleet. It runs five stages:

| Stage | Runs | Evidence in its attempt |
| --- | --- | --- |
| `fleet-inventory` | Once for each router host, after `images` | `inventory.json` |
| `attest-capture` | Once for each engine role, after `fabric-edge` and `fleet-inventory` | `published-attestation.json` and `attestation/`, the published capture attempt |
| `sidecar-start` | Once for each engine role, after `attest-capture` | The sidecar container's identity in the run record |
| `sidecar-verify` | Once for each engine role, after `sidecar-start` | `check/`, the verification's captures |
| `finalize-fleet` | Once for each router host, after every `sidecar-verify` | `host/`: the fleet with its `engine_contract`, and the copy from before |

Each engine's binding digest and contract fields are products of `attest-capture`. A changed binding digest repeats profiling, calibration, preflight and the routers. Changed contract fields repeat every capture. The [rerun table](../Deploy.md#rerunning-after-a-change) lists both. To run a stage alone, run its command in the role shell of its host.

## Checking the router inventory

`fleet-inventory` reads the fleet and role environment that `images` copied to the router host, and fails, naming each problem, when:

- the fleet's engines differ from the engines of the launch records
- an engine's `url` or `attestation_url` reference is unset in the router's role environment
- `runs/deployment/fleet.json` on the router host differs from the one `images` wrote

It writes the engines, the model, the initial roles and the copied fleet's SHA-256 to `inventory.json`. Restore a changed fleet file, or correct the input behind an unset reference, and run again. The stage has no command of its own. `narwhal deploy run --until fleet-inventory` runs it once the stages before it hold.

## Capturing the attestation

`attest-capture` captures the engine's attestation inputs and generates its document, in the engine's role environment:

```bash
python -m narwhal.deployment.attestation_contract.cli capture --run <launch>
```

A launch directory that has published an attestation keeps it, and the stage only reads the published attempt back. For a vLLM engine that uses another engine's [fabric budget](04-Qualify-Fabric.md#building-the-source-budget), the stage also passes `--representative-layout` with the one layout named in the representative's `cache-layout.json`:

```bash
python -m narwhal.deployment.attestation_contract.cli capture --run <launch> \
  --representative-layout '<layout name from the representative cache-layout.json>'
```

`capture` reads the engine's launch directory: `launch.json`, `checked.json` and the check log, and `container.id` and `container-start.json`, or the start records of a native engine. A vLLM engine also needs the `cache-layout.json` from [Capturing the live cache layout](03-Validate-Engines.md#capturing-the-live-cache-layout).

Each run of `capture` writes its captures to a new attempt directory, `<launch>/attestation/<UTC time>-<id>/`. It runs these captures in order and stops at the first that fails:

| Capture | Engines | Writes or checks |
| --- | --- | --- |
| `startup-log` | All | `startup.log`. For a container, `docker logs --since` the container start in `container-start.json`. For a native engine, a copy of the `startup.log` it keeps writing |
| `model-dimensions` | All | `model-dimensions.live.json` on vLLM, `model-dimensions.json` on SGLang and TensorRT-LLM |
| `http-identity` | vLLM | `version.json` and `metrics.txt` from the live engine |
| `connector-version` | vLLM | `nixl-connector-version.json` |
| `cache-registration` | vLLM | `cache-registration.json` |
| `transfer-mode` | vLLM | `transfer-mode.json` |
| `startup-connector` | vLLM | The attempt's `startup.log` names the connector class in `transfer-mode.json` |
| `handshake-policy` | vLLM | `handshake-policy.json` |
| `server-info` | SGLang, TensorRT-LLM | `server-info.json` |
| `document` | All | `engine-attestation.json` |

When every capture passes, `capture` publishes the attempt. It writes `<launch>/published-attestation.json` with the attempt's name and the SHA-256 of its `engine-attestation.json`, and prints `Generated private engine attestation in <attempt>/engine-attestation.json`. `serve` and `verify` read the published attempt. Once an attempt is published, `capture` refuses to run again for that launch directory.

When two captures run at once, the first to finish publishes. The other exits with `Attempt <name> already published ...` and records the attempt that won in its `capture-failure.json`.

A failure exits with status 1 and names the capture, its output and the cause, such as `Capture transfer-mode (transfer-mode.json) failed: ...`. The attempt directory stays as evidence on the engine host, with the cause in `capture-failure.json`. Fix the cause and run again. The next attempt starts from the first capture.

Every capture checks that the container in `container.id` runs the checked image and that its `State.StartedAt` matches `container-start.json`. When the container has started again since `narwhal-engine` started it, the engine's earlier evidence, such as `cache-layout.json`, describes another process. Prepare, check and start the engine in a fresh launch directory. On vLLM, `http-identity` also requires the process start in `/metrics` to be within 2 seconds of the container start, or to equal the native start record.

`--representative-layout` applies only to vLLM. `capture` checks it before the first capture: the layout must match the one layout in the engine's `cache-layout.json`, which `cache-registration` then registers. For an SGLang or TensorRT-LLM engine, `capture` refuses the option.

### Model dimensions

For a vLLM engine, the capture reads the dimensions from the live engine into `model-dimensions.live.json`. It requires the live container's plan and launcher hashes to match `launch.json`.

For an SGLang or TensorRT-LLM engine, the capture reads the dimensions and the first listed architecture from the checkpoint's `config.json`, or from its `text_config`. It writes them to `model-dimensions.json`. `config.json` must match `model_config_sha256` in `launch.json`.

### vLLM connector and cache evidence

`contract.connector_version` comes from the installed connector's `NIXL_CONNECTOR_VERSION`. `transfer_version` records the version of `nixl` in `runtime.expected_packages`, or of `nixl-rocm` when `nixl` is not listed.

`cache-registration.json` records the engine's `kv_cache_layout`, and that layout's `is_block_outermost` value as `cross_layers_blocks`. The `cache-layout.json` file must hold one resolved layout across every TP rank.

When the group signature, resolved layout and page geometry all match the representative's, the engine inherits the representative's fabric budget. When the layout or page geometry differs, the engine needs a separate serving capture, budget and edge comparisons.

`transfer-mode.json` records the connector class that the runtime check resolved through vLLM's connector factory. It reads the class from the check attempts for this launch plan in `image-check.log`, or in `runtime-check.log` for a native engine. `NixlPullConnector` gives `transfer_mode` `pull` and `NixlPushConnector` gives `push`. In the pinned API, `NixlConnector` is an alias for `NixlPullConnector`, and `kv_both` means the engine produces and consumes KV.

When the check log holds no connector class or several, rerun `narwhal-engine check` for this launch plan. Any other class fails the capture. Inspect the pinned connector implementation for its transfer protocol.

The serving engine logs each connector it creates:

```text
[factory.py:62] Creating v1 connector with name: NixlPullConnector and engine_id: <engine id>
```

`startup-connector` requires every such line in the startup log to name the class in `transfer-mode.json`, and fails when the log has none. It does not read lines such as `NixlConnector setting KV cache layout to LBHNC`, because they name the configured alias.

The effective `enforce_handshake_compat` value is:

- The plan's transfer config setting, when set.
- The pinned NIXL worker default of `True`, otherwise.

The `handshake-policy` capture passes when the effective value is Boolean `true`. When it fails:

1. Fix the launch configuration.
2. Check a new plan.
3. Restart the engine from the new plan.

### SGLang and TensorRT-LLM server evidence

For an SGLang engine, the `server-info` capture writes fields from `/server_info` and the process start time to `server-info.json`. `/server_info` supplies `engine_version`, `model_dtype`, `attention_backend`, `kv_cache_dtype` and `speculative_config`. `transfer_version` records the version of `mooncake-transfer-engine` in `runtime.expected_packages`, or of the one CUDA build listed there, such as `mooncake-transfer-engine-cuda13`.

For a TensorRT-LLM engine, the capture writes `version` from `/version`, `tokens_per_block`, `max_batch_size` and `kv_cache_hash_algo` from `/server_info`, and the process start time to `server-info.json`. `model_dtype`, `kv_cache_dtype`, `connector` and `speculative_config` come from the launch. `transfer_version` records the `tensorrt_llm` version in `runtime.expected_packages`. The document fails when:

- the launch's `engine.json` sets a block size other than the live `tokens_per_block`
- the live `max_batch_size` differs from `--max_batch_size`
- `engine.json` names a transceiver backend other than the planned connector's

The document fails when an SGLang engine's live `decode_attention_backend` in `/server_info` differs from its `--decode-attention-backend` launch argument, or is set when the launch passes none.

The document fails when an SGLang engine's startup log reports a `max_running_requests` below its `--max-running-requests`. Lower `runtime.max_sequences` to the logged value, or raise the limit the log names, such as `--max-mamba-cache-size`. Then relaunch the engine.

### The document

For a GGUF model, the document's `launch` records the file's `model_sha256` from `launch.json`. The document fails when the file no longer matches it, has become a symbolic link, or has left the model directory.

## Serving the attestation

### Starting the sidecar

`sidecar-start` runs the sidecar as the container `narwhal-<run-id>-sidecar-<n>` on the engine host. It runs from the deployment directory with the engine's role environment, as the SSH user that started the engine. For a container engine, that user needs Docker access, as `narwhal-engine start` requires. The container runs:

```bash
python -m narwhal.deployment.attestation_contract.cli serve --run <launch>
```

The stage stops the previous attempt's container first, then waits up to 60 seconds for the engine's attestation URL to answer. `docker logs narwhal-<run-id>-sidecar-<n>` reads the sidecar's output on the engine host. Docker restarts the container when its process fails. The run records the container's name, ID, image ID, start time and restart count. After an automatic restart, the next `run` or `status` repeats `sidecar-verify` before it records the new identity, as [Running the stage graph](../cli/Deploy.md#running-the-stage-graph) describes. Run alone in the role shell, the same command serves in the foreground with no supervisor.

`serve` refuses to start when the published `engine-attestation.json` differs from the launch directory's current evidence, or when the container has started again. On vLLM, it also reads the live `/metrics`. It refuses when the process start differs from the attempt's `metrics.txt`, which means the engine process started again inside its container. [`narwhal-attest`](../cli/Attest.md) exits when the engine's version differs from the document's. When `checked.json` shows prefix caching on and cache events published, the sidecar serves the [residency routes](../cli/Attest.md#residency).

### Verifying the sidecar

`sidecar-verify` runs, in the engine's role environment:

```bash
python -m narwhal.deployment.attestation_contract.cli verify --run <launch>
```

`verify` requests the sidecar's `/health` and `/v1/attestation` at `NARWHAL_NODE_<n>_ATTESTATION_URL`. It reads the live engine's version and process start. It then checks the attestation against them and against the contract in the published `engine-attestation.json`. On SGLang and TensorRT-LLM, which publish no process start, it reads the start from the sidecar's `/v1/process`.

It writes a new `attestation-check-XXXXXX` directory in the launch directory with `health.json`, `health.status`, `attestation.json`, `attestation.status` and `identity.json`. The stage copies that directory to `check/` in its attempt. On success it prints `Sidecar attestation matches the live engine and contract; captures in <directory>`. It exits with status 1 and names the route when a sidecar route returns a status other than HTTP 200. It exits with status 1 and names the failed checks when the attestation fails a check.

## Finalizing the fleet contract

`finalize-fleet` runs on each router host once every engine's `sidecar-verify` passes. It copies the deployment directory's `runs/deployment/fleet.json` into its attempt directory and finalizes the copy, in the router's role environment:

```bash
python -m narwhal.deployment.attestation_contract.cli finalize-fleet --fleet <attempt>/fleet.json
```

The deployment directory's file stays as `images` copied it, which `fleet-inventory` checks. When you run the stage alone, point `--fleet` at a copy too.

`finalize-fleet` requests every sidecar's attestation from the router over the trusted control network, and requires:

- Each sidecar's attestation matches its engine's live identity.
- Every engine carries the same complete contract.
- Every engine attests the same model files: the same `model_config_sha256`, `model_tree_sha256` and `model_sha256` in its `launch` evidence.

`finalize-fleet` writes:

- `engine_contract` in the fleet file it was given.
- A copy of the previous fleet file beside it, as `fleet.before-attestation-<id>.json`.

Both come back to `host/` in the attempt, and `profile` starts from the primary router's fleet.

If the fleet file has an `engine_contract`, `finalize-fleet` checks it against the live contract instead. On a mismatch, `finalize-fleet` exits with status 1 and prints `Existing router contract differs from the live sidecars`.

On success it prints `Router fleet contract verified across live sidecars: <fingerprint>`.

If a sidecar fails, the error output names the engine and the failed checks.

- `Engine sidecars report different contracts`: compare the `contract` objects in each engine's published `engine-attestation.json`.
- `Engine sidecars attest different model files`: the message names the differing field and the engines that attest each value. Start those engines from the same checkpoint.

To recover, fix the failing engine and run again. The run repeats the engine's stages from the first one that no longer holds. It restarts the engine's sidecar against the checked process and finalizes the fleet again.

Leave every engine and sidecar running through profiling, preflight, and the trial.

## What the router trusts

The router sends the engine credential to an engine only while that engine is a member of the fleet or a join candidate under validation. It sends it only after the engine serves an attestation that verifies against the fleet's `engine_contract` for the process it runs.

The router checks that process again on each liveness sweep, and on each new connection to the engine. Before a new connection carries the credential, the router reads the engine's process start with no credential, from the engine or its sidecar, and the start must be the attested one. A connection that opened before that read began is covered by it, so connections that open together share one read. A process that replaces an attested one therefore gets neither the credential nor a request on any connection. The router treats a failed check as a refused connection: it withdraws the credential and holds the engine out of placement until it attests again. While the router does not trust an engine, its requests to that engine close their connection after the response, so no unchecked connection stays open for a later request with the credential. Sweeps start every `recovery.liveness_every * controller.monitor_interval_s` seconds, 10 s by default, or every `10 * controller.monitor_interval_s` seconds when `recovery.liveness_every` is `0`. The check itself takes up to a `/health` probe and an attestation read. Members come from the fleet file the deployment writes, or from a join that passed validation.

Only a caller that holds the router's [control token](../HTTP-API.md#control-token) can make a candidate. A join, removal, drain or readmission without it gets HTTP `401` before the router contacts any engine. A join with the token may name any HTTP address, so the address alone gives no trust. The token decides who may ask, and the attestation decides which process gets the credential.

Attestations are not signed. Take a host at a member's address, or at the address a token holder joins. If that host serves a copy of a member's attestation with its version and process start, it passes the same checks and receives the credential. Keep the network between the routers, the engines and their sidecars private.

## Attesting an engine pod

A [Kubernetes engine pod](../cli/Engine.md#kubernetes-plans) runs its attestation sidecar as its `attestation` container. You do not run `capture` or `serve`. The sidecar serves the pod's records on `GET /v1/pod-evidence` of its attestation port, to callers that send the engine API key. After `narwhal-engine check` passes on them, write its `checked.json` to the pod's `narwhal-inference.com/checked-launch` annotation. The fleet controller does this at `engine-check`, and the chart's admission policy lets no one else. Until the annotation is there, the sidecar logs that it waits for it.

The sidecar then waits for the engine to answer `/health`. It also waits while it cannot reach the API server, or the API server answers HTTP 429 or 5xx, as during a control plane upgrade. A pod that does not bind, or a refused read such as HTTP 403, stops the sidecar. It captures the engine container's attestation unless that container already published one. It binds the engine through the pod's shared process namespace and the Kubernetes API. The engine container's first process, its start ticks and the container ID in its cgroup path must match the pod's `containerStatuses` entry for `engine`.

The first process is the earliest-started process of the container whose parent lies outside the pod's process namespace. A `kubectl exec` session in the engine container does not count. That process must not have started more than 2 seconds after the container's `startedAt`. A later start means the engine process has ended, and the sidecar waits for the engine again.

The attestation reads the image ID that the pod status reports, and keeps the `{image_id, container_id}` binding that a container engine's attestation has. The sidecar refuses the engine in two cases. The pod specification names another image for `engine` than the checked `planned_image`. Or the digest in the pod status's `imageID` is not the `@sha256:` digest of `planned_image`.

Each attestation also compares the status of the files under `/model` with the status that the `checkpoint` init container recorded when it hashed them. It reads no file. The kubelet restarts the engine container without its init containers. A model file that changed since then makes the attestation refuse until the pod is replaced.

The sidecar serves [`/v1/hca`](../cli/Attest.md#routes) for a `ucx_rdma` pod with the HCA the device plugin allocated, as `narwhal-engine check` recorded it in `transfer_device`.

The captures differ from a container's:

- `pod-identity` runs first and writes `pod-identity.json`. The file records the pod, its UID and node. It records the engine container's runtime, ID, image, image ID, start and restart count. It records the engine's process ID, start ticks and start time, and the allocated HCA as `transfer_device`. Every later capture requires the engine process to be the one it records. The attempt publishes only when that record names the container whose directory holds the attempt.
- `startup-log` copies the `startup.log` of the engine process's directory in the engine volume.
- The vLLM inspections read the output the `engine` container recorded in `inspections.json` before the engine started, and refuse output of other arguments. The live cache layout is the `cache-layout.json` the cache capture hook wrote in that directory.

Each engine container's attempts and published attempt lie under `containers/<container ID>/` of the pod's emptyDir at `/narwhal-state`. The sidecar serves the published attempt, or the record of why it published none, on `/v1/pod-evidence`. When the engine process ends, the sidecar stops. The kubelet restarts the engine container and the sidecar, and the sidecar captures the new container's attestation before it serves.

Verify from the sidecar container, which holds the service account token:

```bash
kubectl exec <pod> -c attestation -- python3 -I -m narwhal.deployment.attestation_contract.cli \
  verify --run /narwhal-state/launch --pod-evidence /narwhal-state
```

A gate Job copies the pod's evidence with `fetch`. `fetch` asks the sidecar named by the plan's `attestation_url` until the evidence it waits for is there, then writes it laid out as the pod's own directory:

```bash
python -m narwhal.deployment.attestation_contract.cli fetch --run <launch> --into <copy> \
  [--published <container ID>] [--seconds 900]
```

Without `--published`, `fetch` waits for the checkpoint and runtime-check records. With it, `fetch` waits for that engine container's published attempt, and fails with the sidecar's reason when the capture was refused. `check` and `verify` then take the copy as `--pod-evidence`.

`verify` reads the pod through the Kubernetes API and takes the attestation of the engine container that runs now. It refuses when that container has published no attestation. It refuses when the pod is not the checked pod. It refuses when the container ID, image ID or start differs from the identity its attestation binds. It also refuses a served attestation whose `launch.image_id` or process start differs from that identity. It writes its `attestation-check-XXXXXX` directory beside the container's attempts.

`capture`, `serve` and `verify` take `--pod-evidence` for a Kubernetes plan and refuse a Kubernetes plan without it. They refuse `--pod-evidence` for other plans. They read only `launch.json` for that check, so the refusal comes before any check of the launch directory. `serve --pod-evidence` refuses a host plan as soon as its `launch.json` appears.

[Profile engines and run preflight](06-Profile-and-Preflight.md)
