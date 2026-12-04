---
description: The attestation sidecar, the process generation of an engine, the launch digest, the signature over the router's nonce and the engine contract that the router checks.
---

# Engine attestation

Attestation lets the router check two things about an engine: that it runs the build, model and KV transfer configuration the fleet declares, and that it is still the process the router admitted. For the sidecar routes, see [Attestation sidecar routes](../reference/http-api/sidecar.md). For the fields of the documents, see [Attestation and fabric evidence](../reference/files/evidence.md).

## The parts

Attestation has four parts:

- **Attestation document**: A file written for one engine launch. It contains the engine's contract fields, the source file of each field and a record of the launch.
- **Attestation sidecar**: One `narwhal-attest` process for each engine. It serves the document together with the identity of the live engine process, and signs each reply.
- **Attestation key**: A secret of the fleet that the sidecars sign with and the routers verify with. See [Signed attestations](#signed-attestations).
- **Engine contract**: The `engine_contract` key of the router fleet file. It contains the contract fields that every engine of the fleet must attest. See [Router fleet file](../reference/configuration/router-fleet-file.md).

A router whose fleet file has no `engine_contract` attests nothing and trusts every configured engine. The `whole_wave` restart policy and a lifecycle drain both need a complete contract.

## Process generation

The identity of an engine is its version and the start time of its process. The start time separates one process from the next at the same URL, and each process is one generation of the engine.

For example, the process of engine `n1` stops, and a new process starts at the same URL with the same image, model and launch arguments. The engine ID, the contract fields and the launch digest are all the same as before, so none of them shows that the process changed. Only the start time differs. Build and model identity state what runs at the URL. They cannot state that the process is the one that the router checked and trusted with the engine key. The router therefore treats the new start time as a new generation: it ejects `n1` with the reason `process_identity`, and the engine returns only after a new capture, a new sidecar and a passed attestation.

A vLLM engine reports its process start over HTTP. SGLang, TensorRT-LLM and llama.cpp engines do not, so their sidecar reads the start time on the engine's host and serves it at `/v1/process`. `narwhal-attest` refuses to start for these backends without one of these options:

- **`--engine-container`**: The start time is the `StartedAt` time of the running Docker container.
- **`--engine-pid`**: The start time is the host's boot time plus the start ticks of the process. The sidecar records the boot time once for each boot, so a later change of the system clock does not move the start time.
- **`--engine-pod-container`**: The start time belongs to the first process of the engine container in a Kubernetes pod. The sidecar finds that process through the pod's shared process namespace.

For every option, see [`narwhal-attest`](../reference/cli/narwhal-attest.md).

## The attestation document

The `capture` command of `python -m narwhal.deployment.attestation_contract.cli` writes the document of a started engine as `engine-attestation.json`. It derives the contract from the launch plan, the runtime check of the engine and the captures of the attempt: the startup log, the model dimensions and the captures of the engine's backend. Each populated contract field has an entry in `sources` with the file the value came from and that file's SHA-256.

The `launch` section records how the engine was started: the launch arguments without the values that differ between launches, the image ID, the pinned packages, the digests of the model configuration and the model files, and the digest of the launcher code.

`capture` publishes one attestation for each engine launch and refuses to capture an engine that already has one. For the commands, see [Module commands](../reference/cli/modules.md). For running them by hand, see [Running a router over existing engines](../deploy/manual.md).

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
| `hmac_sha256` | HMAC-SHA256 under the attestation key, in hex, of the canonical JSON of `{"purpose": "narwhal.attestation", "attestation_digest", "nonce", "attestation_url"}`. |

The router sends a new random nonce of 32 bytes with each read. It verifies the HMAC with its own copy of the key, over the nonce it sent and the `attestation_url` of the engine in its fleet file. Since the attestation digest covers the rest of the reply, the signature binds the whole reply to that read and to that address:

- A party without the key cannot sign a reply, so it cannot serve a document it copied or edited.
- A signed reply recorded earlier carries another nonce, so it fails when it is served again.
- A signed reply relayed from another engine's sidecar names that sidecar's URL, so it fails at any other address.

The router reads the key from the file in `engine.attestation_key_path` of its fleet file, which must hold at least 32 random bytes as 64 hex digits or 43 base64url characters. A router whose fleet file has `engine_contract` does not start without a valid key. Each target supplies the key:

- **SSH**: `narwhal deploy` derives the key from `routerToken` with HMAC-SHA256 and copies it to `runs/deployment/attestation.key` on every engine and router host.
- **Kubernetes**: The controller generates the Secret `narwhal-attestation-key`, owned by the fleet. Each router and each sidecar mounts it at `/narwhal-attestation`. The engine container does not.
- **Local**: `narwhal deploy --target local` writes the file `attestation-key` in its run directory.
- **Run by hand**: Write a key file for the routers and the sidecars, as in [Running a router over existing engines](../deploy/manual.md).

The key is a separate secret from the engine key: the engines hold the engine key, and only the sidecars and the routers hold the attestation key. For who can forge an attestation, see [Attestation key](security.md#attestation-key).

Only the router checks the signature. `finalize-fleet`, `narwhal-check` and `narwhal-profile` read the attestation without a nonce and check its contract and digests.

## Verification by the router

The router verifies a reply against its attestation key, its `engine_contract` and the identity it reads from the live engine. A reply fails when any of these is true:

- The reply has no `signature`. A sidecar of an earlier release serves schema version 1 without one.
- `signature.nonce` is not the nonce of the read, or `signature.attestation_url` is not the engine's `attestation_url`.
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

When the attestation fails, the sidecar cannot be read, or the process start differs from the one that the router recorded, the router ejects the engine with the reason `process_identity` and records a `process_excluded` lifecycle event with the previous and the observed process start. Under the `whole_wave` restart policy, the router then requires a restart wave. When an engine refuses a connection from the router, the router keeps it out of placement until it attests again. For the other causes of ejection, see [Engine health](engine-health.md).

When the attestation of an engine in service passes, the router compares the binding digest of the reply with the generation digest of the engine's profiles. It ejects the engine with the reason `process_identity` when the digests differ, when the engine has no loaded profile, or when its profile is nominal. When the profiles match, the router trusts that process start with the engine key and stores the engine's launch record, with its sequence limit and KV lease. The binding digest is the `launch_digest`, or the `attestation_digest` when the reply has no launch record. See [Profiles and cost models](profiles.md).

## The engine contract

The `finalize-fleet` command reads the sidecar of every engine in a router fleet file and verifies each reply against the live engine. It fails when two sidecars report different contracts or different model digests. Otherwise it saves a copy of the fleet file beside it and writes the shared contract as `engine_contract`. When the file already has a contract, `finalize-fleet` checks it against the sidecars and writes nothing. For the command, see [Module commands](../reference/cli/modules.md).

Each backend attests a subset of the contract fields. For the rules that the router applies to the contract of a fleet file, see [Router fleet file](../reference/configuration/router-fleet-file.md).
