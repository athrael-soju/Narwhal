---
description: The attestation sidecar, the process generation of an engine, the launch digest, the signature over the router's nonce and the engine contract that the router checks.
type: concept
---

# Engine attestation

The router uses engine attestation to verify that an engine matches the fleet's build, model and KV transfer configuration and that its process has not changed since admission. For the sidecar routes, see [Attestation sidecar routes](../reference/http-api/sidecar.md). For the fields of the documents, see [Attestation and fabric evidence](../reference/files/evidence.md).

## Attestation components

Attestation has four parts:

- **Attestation document**: A document generated for each engine launch. It records the engine's contract fields, the source of each field and the launch record.
- **Attestation sidecar**: One `narwhal-attest` process for each engine. It serves the attestation document and the identity of the running engine process, and signs each reply.
- **Attestation key**: A shared fleet secret used by sidecars to sign attestations and by routers to verify signatures. See [Signed attestations](#signed-attestations).
- **Engine contract**: The `engine_contract` key of the router fleet file. It contains the contract fields that every engine of the fleet must attest. See [Router fleet file](../reference/configuration/router-fleet-file.md).

Without `engine_contract` in the fleet file, the router does not perform attestation checks and trusts all configured engines. The `whole_wave` restart policy and a lifecycle drain both need a complete contract.

## Process generation

The engine version and process start time identify an engine process. Each new process at the same URL is a new generation.

Suppose engine `n1` stops and restarts. Its URL, image, model, launch arguments, engine ID, contract and launch digest remain unchanged. Its process start time changes, so the router recognizes a new process, ejects `n1` with reason `process_identity` and requires a fresh attestation before readmission.

A vLLM engine reports its process start over HTTP. SGLang, TensorRT-LLM and llama.cpp engines do not, so their sidecar reads the start time on the engine's host and serves it at `/v1/process`. `narwhal-attest` refuses to start for these backends without one of these options:

- **`--engine-container`**: The start time is the `StartedAt` time of the running Docker container.
- **`--engine-pid`**: The start time is the host's boot time plus the start ticks of the process. The sidecar records the host boot time once per boot so subsequent system clock adjustments do not affect the calculated process start time.
- **`--engine-pod-container`**: The start time belongs to the first process of the engine container in a Kubernetes pod. The sidecar finds that process through the pod's shared process namespace.

For the complete option reference, see [`narwhal-attest`](../reference/cli/narwhal-attest.md).

## The attestation document

The `capture` subcommand of `python -m narwhal.deployment.attestation_contract.cli` writes `engine-attestation.json` for a running engine. It derives the contract from the launch plan, the runtime check of the engine and the captures of the attempt: the startup log, the model dimensions and the captures of the engine's backend. Each populated contract field has a corresponding entry in `sources` containing the source file path and its SHA-256 digest.

The `launch` section records how the engine was started: the launch arguments without the values that differ between launches, the image ID, the pinned packages, the digests of the model configuration and the model files, and the digest of the launcher code.

`capture` publishes one attestation for each engine launch and refuses to capture an engine that already has one. For the commands, see [Module commands](../reference/cli/modules.md). To run them manually, see [Running a router with existing engines](../deploy/manual.md).

### Sequence limit

The router and `narwhal-check` read the sequence limit of an engine from its attested launch arguments: `--max-num-seqs` for vLLM, `--max-running-requests` for SGLang, `--max_batch_size` for TensorRT-LLM and `--parallel` for llama.cpp. For SGLang and TensorRT-LLM, `narwhal-profile --limits` also keeps its sweep within that limit.

SGLang can lower its running request limit below `--max-running-requests` to fit its KV cache in GPU memory. SGLang derives the limit from free GPU memory and can derive a different one at each launch.

- When `runtime.max_sequences` is unset (the `NARWHAL_MAX_SEQUENCES` entry of `spec.engines.launch`), `capture` reads each `max_running_requests` value in SGLang's startup log and records the lowest in the `launch` section. `capture` fails when SGLang doesn't log a `max_running_requests` value. The router, `narwhal-check` and `narwhal-profile --limits` use the lower of `--max-running-requests` and the recorded limit. When the recorded limit changes, the router ejects the engine until `narwhal deploy run` profiles it again.
- When you set `NARWHAL_MAX_SEQUENCES` and SGLang logs a lower limit, `capture` fails. Lower `NARWHAL_MAX_SEQUENCES` to the lowest `max_running_requests` value in SGLang's startup log, or give SGLang more GPU memory for its KV cache.

## The sidecar

At startup the sidecar loads the document and reads the identity of the engine. It exits when the engine's version differs from the `engine_version` of the document. Otherwise it binds to that identity for its lifetime.

On each request to `/v1/attestation`, the sidecar reads the identity of the engine again. When the version or the process start differs from the bound identity, the sidecar returns HTTP 503 with `engine process changed; restart the attestation sidecar`. `/health`, `/v1/hca` and the residency routes make the same check. A sidecar therefore attests one engine process, and a restarted engine needs a new capture and a new sidecar.

The reply to `/v1/attestation` contains the contract, the sources, the live identity under `engine`, the launch record and two digests:

```text
launch_digest      = SHA-256 of the canonical JSON of {contract, launch}
attestation_digest = SHA-256 of the canonical JSON of the reply without attestation_digest
```

The launch digest stays the same across restarts of an engine with the same contract and launch record. The attestation digest covers the process start, so it changes with every process. Neither digest covers the `signature`.

In a Kubernetes engine pod, the sidecar is a container of the pod. It reads its pod from the Kubernetes API, checks the pod UID and the image digest of the engine container, and requires `shareProcessNamespace: true`. It captures the attestation itself once the engine responds on `/health`, and it exits when the engine process ends.

## Signed attestations

The sidecar signs each reply to `/v1/attestation` with the fleet's attestation key. The reply carries the signature as `signature`:

| Field | Meaning |
| --- | --- |
| `nonce` | The `nonce` query parameter of the request, or `null` without one. |
| `attestation_url` | The sidecar's own attestation URL, from its `--attestation-url`. |
| `engine_url` | The URL of the sidecar's engine, from `--engine-url` or else `--engine-base`, without a trailing slash. |
| `hmac_sha256` | Hex HMAC-SHA256 under the attestation key of canonical JSON containing `purpose: "narwhal.attestation"`, the reply's `attestation_digest`, and the signature's `nonce`, `attestation_url` and `engine_url`. The canonical JSON sorts keys and uses no spaces after separators. |

The router sends a new random nonce of 32 bytes with each read. It verifies the HMAC with its own copy of the key, over the nonce it sent and the `attestation_url` of the engine in its fleet file. It accepts each signed URL as the fleet file configures it or in its normalized form, with a lower-case scheme and no empty query string or fragment. Deployment-managed sidecars sign the normalized form.

The router reads the key from the file in `engine.attestation_key_path` of its fleet file, which must contain at least 32 random bytes as 64 hex digits or 43 base64url characters. A router whose fleet file has `engine_contract` does not start without a valid key. Each target supplies the key:

- **SSH**: `narwhal deploy` reads the key from `attestationKey` in the secrets file, or derives it from `routerToken` with HMAC-SHA256 when the file has none, and copies it to `runs/deployment/attestation.key` on every engine and router host.
- **Kubernetes**: The controller generates the Secret `narwhal-attestation-key`, owned by the fleet. Each router and each sidecar mounts it at `/narwhal-attestation`. The engine container does not.
- **Local**: `narwhal deploy --target local` writes the file `attestation-key` in its run directory.
- **Manual deployment**: Write a key file for the routers and the sidecars, as in [Running a router with existing engines](../deploy/manual.md).

The attestation key is a separate secret from the engine key. The engine containers do not mount it. To rotate it, see [Attestation key](security.md#attestation-key).

A reader checks the signature when its fleet file specifies an attestation key file that is present: the routers, and `narwhal-check` and `narwhal-profile` on a host that has the key. `finalize-fleet`, and those two commands on a host without the key, read the attestation without a nonce and check its contract and digests.

## Verification by the router

The router verifies a reply against its attestation key, its `engine_contract` and the identity it reads from the live engine. A reply fails when any of these is true:

- The reply has no `signature`.
- `signature.nonce` is not the nonce of the read, `signature.attestation_url` is not the engine's `attestation_url`, or `signature.engine_url` is not the engine's `url`.
- `signature.hmac_sha256` does not verify with the router's attestation key, or the router cannot read a valid key from `engine.attestation_key_path`.
- A required field is missing, or the reply has an unknown field.
- The reply has `launch` without `launch_digest`, or `launch_digest` without `launch`.
- `launch_digest` does not match the contract and launch record of the reply.
- `attestation_digest` does not match the reply.
- A contract field differs from the same field of `engine_contract`.
- `engine.version` differs from the version that the live engine reports.
- `engine.process_start_time_seconds` differs from the live process start.

For an SGLang or llama.cpp engine that requires an API key, the router first reads the process start from the sidecar and verifies the reply, its signature included, with the attested version. It sends the key to the engine and reads the live version only after that check passes. When the router already trusts a process start for the engine, the sidecar must also report the same one. See [Security model](security.md).

The router attests the engines in service at these times:

- At startup, when it controls the fleet.
- When a standby takes over the fleet. See [Router lease and failover](router-failover.md).
- On each liveness sweep, for the engines that responded on `/health`. With `recovery.liveness_every` at 0, the router attests every 10 monitoring passes.
- Before it readmits an engine. See [Engine lifecycle and membership](engine-lifecycle.md).

When the attestation fails, the sidecar cannot be read, or the process start differs from the one that the router recorded, the router ejects the engine with the reason `process_identity` and records a `process_excluded` lifecycle event with the previous and the observed process start. Under the `whole_wave` restart policy, the router then requires a restart wave. When an engine refuses a connection from the router, the router keeps it out of placement until it attests again. When the router cannot read the attestation because it ran out of file descriptors or memory, it does not eject the engine and retries on the next pass. For the other causes of ejection, see [Engine health](engine-health.md).

When the attestation of an engine in service passes, the router compares the binding digest of the reply with the generation digest of the engine's profiles. It ejects the engine with the reason `process_identity` when the digests differ, when the engine has no loaded profile, or when its profile is nominal. When the profiles match, the router records that process start as trusted for the engine key and stores the engine's launch record, with its sequence limit and KV lease. The binding digest is the `launch_digest`, or the `attestation_digest` when the reply has no launch record. See [Profiles and cost models](profiles.md).

## The engine contract

The `finalize-fleet` command reads the sidecar of every engine in a router fleet file and verifies each reply against the live engine. It fails when two sidecars report different contracts or different model digests, and names the contract fields that differ or the first model digest that differs. Otherwise it saves a copy of the fleet file beside it and writes the shared contract as `engine_contract`. When the file already has a contract, `finalize-fleet` checks it against the sidecars and writes nothing. For the command, see [Module commands](../reference/cli/modules.md).

Each backend attests a subset of the contract fields. For the rules that the router applies to the contract of a fleet file, see [Router fleet file](../reference/configuration/router-fleet-file.md).
