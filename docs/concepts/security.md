---
description: Media URLs, control token, engine key and process check, secrets file, redaction, and the chart's admission and network policies.
type: concept
---

# Security model

Authenticate clients at an ingress in front of Narwhal's serving routes. Operators and standby routers use the control token; the router sends each engine its API key. For credential settings, see [Environment variables](../reference/configuration/environment.md), [SSH target](../reference/configuration/ssh.md) and [NarwhalFleet](../reference/configuration/narwhalfleet.md).

| Credential | Presented by | Checked by | Authorizes |
| --- | --- | --- | --- |
| None | A client | No part of Narwhal. An ingress in front of the routers must authenticate clients. | `POST /v1/completions`, `POST /v1/chat/completions`, `GET /v1/models`, `GET /health` and `GET /ready`. |
| Control token | An operator's tool such as `narwhal fleet`, and each router of a pair | The router, for its fleet management and inspection routes. The witness, for lease requests. The standby, for the signature of the handoff. | Draining, readmitting, adding and removing engines. Reading `/narwhal/*` and `/metrics`. Claiming, renewing and releasing the router lease on a witness. |
| Engine key | The router, `narwhal-check` and `narwhal-profile` | Each engine | Requests to the engine's own HTTP API. |
| Attestation key | Each attestation sidecar, to sign its attestations | The router, to verify them | Receiving the engine key and joining placement. |

The control token and the engine key are the two credentials that callers present. The two values must differ, because every engine has the engine key: the router refuses to start when they are equal, `narwhal deploy` rejects equal values in the secrets file, and the NarwhalFleet schema rejects a `spec.controlTokenSecret` that names the same Secret and key as `spec.engines.apiKeySecret`.

To report a vulnerability, open a [GitHub security advisory](https://github.com/athrael-soju/Narwhal/security/advisories/new).

## Client requests

`POST /v1/completions`, `POST /v1/chat/completions`, `GET /v1/models`, `GET /health` and `GET /ready` need no client credential. Every other route needs the control token. Put an ingress in front of the routers that does the following:

- Terminates TLS and authenticates the client. HAProxy on SSH hosts and a Gateway on Kubernetes can terminate TLS: see [Serve over TLS](../deploy/ssh.md#serve-over-tls) and [Create the Gateway](../deploy/gateway.md#create-the-gateway). Neither authenticates the client.
- Removes the credentials and the internal request IDs that the client sent, and sets the trusted values.
- Forwards only the completion routes. `/narwhal/*`, `/metrics`, the engine APIs and the attestation sidecars stay on the private network. HAProxy's TLS listener and the chart's HTTPRoute also forward `GET /v1/models`, `GET /health` and `GET /ready`; an ingress that needs them private must deny them.

## Media URLs

An engine downloads the image, video and audio URLs in a chat request from its own network, where a client could point it at private services. By default, the router accepts only `data:` URLs for media and returns HTTP 400 for any other URL before it contacts an engine. It also refuses each media type that Narwhal is not tested with on the backend: see [Media types](../reference/backends.md#media-types).

To let vLLM engines download media, list the hosts in `spec.serving.mediaDomains`. The router then also accepts HTTP and HTTPS URLs on those hosts, on any port. A listed host does not include its subdomains. `narwhal deploy` starts the engines with the same list and turns off redirects. Narwhal supports this setting only for vLLM, so `narwhal deploy` refuses it for SGLang and TensorRT-LLM.

The list checks host names, not the addresses they resolve to. List only hosts whose DNS records and content you trust.

Some audio and video formats can refer to other files, which the engine's decoder then reads from its own network. For any backend that accepts a media type, the router also enforces inline checks (today only images on vLLM are accepted; see [Media types](../reference/backends.md#media-types)):

- Inline audio in an `audio_url` `data:` URL or an `input_audio` part must start with a WAV, FLAC, Ogg, or MP3 header in base64. The router inspects the start of the decoded bytes, not the declared MIME type; an engine that fails to decode the rest of the payload may fall back to another decoder, so this check narrows the risk without removing it.
- Video URLs must use HTTP or HTTPS on a host in `spec.serving.mediaDomains`. The router rejects video in `data:` URLs.
- Images in `data:` URLs up to 178,956,970 pixels reach the engines unchanged; larger images return HTTP 400.
- The router rejects the `media_io_kwargs` request field, which lets some vLLM versions choose the decoder for a request.

The router can't check a file that an engine downloads from a listed host. Limit the engines' outbound network access to the hosts they need, such as the listed media hosts, the image registry and the model store. The router's checks add to that limit and don't replace it.

If you start vLLM yourself, set `serving.media_domains` in the router fleet file, pass the same hosts to `--allowed-media-domains`, and set `VLLM_MEDIA_URL_ALLOW_REDIRECTS=0`. The router cannot check these engine settings. Requests sent directly to an engine skip the router's check.

## Control token

The control token is a shared secret of at least 32 random bytes, written as at least 64 hex digits or at least 43 base64url characters. The router reads it from `NARWHAL_ROUTER_TOKEN` and refuses to start without a valid value.

The router requires the token as `Authorization: Bearer <token>` on every request except the completion routes, `/v1/models`, `/health` and `/ready`. So `/metrics` and the fleet management and inspection routes under `/narwhal/*` need the token. A request without the token receives HTTP 401 with the error code `router_token_required`. The router compares the token in constant time. For each route that needs no token and the reason, see [Authentication](../reference/http-api/control.md#authentication).

The witness of a router pair uses the same token. Each router signs its lease requests with the token, and the witness signs its responses, so both routers and the witness need the same value. See [Router lease and failover](router-failover.md).

Each target supplies the token in its own way:

- **SSH**: `routerToken` in the secrets file.
- **Kubernetes**: The Secret in `spec.controlTokenSecret`. Without that field, the controller generates a Secret that the fleet owns.
- **Manually started router**: `NARWHAL_ROUTER_TOKEN` in the environment of `narwhal-serve`, of `narwhal-witness`, of `narwhal fleet`, of `narwhal diagnostics collect` and of `make observe`.

## Engine key

The engine key is the API key that the engines require on their own HTTP APIs. When the router fleet file sets a variable in `engine.engine_api_key_env`, the router reads the key from that variable and sends it to the engines as a bearer token. Each target supplies the key in its own way:

- **SSH**: `engineKey` in the secrets file. The key is optional.
- **Kubernetes**: The Secret in `spec.engines.apiKeySecret`. Without that field, the controller generates a Secret that the fleet owns.
- **Manually started router**: The variable in `engine.engine_api_key_env`. The key is optional.

### Process check

A process that takes over an engine's port after the engine stops would receive the engine key with the next request. The router therefore ties the key to the engine process that it trusts, identified by its process start time.

The fleet's `engine_contract` decides how the router trusts an engine:

- **With `engine_contract`**: The router trusts an engine once the engine passes attestation, and records the process start time from that attestation. See [Engine attestation](attestation.md).
- **Without `engine_contract`**: The router trusts every configured engine and runs no process check.

In an attested fleet, the router checks each new TCP connection that carries the key. It reads the engine's process start time, from the engine or from its attestation sidecar, and compares it with the trusted value. When the value differs or cannot be read, the router closes the connection before any request leaves, withdraws its trust in the engine and excludes the engine from placement. A failed connection to an engine has the same effect. The engine receives the key again after it passes attestation. To an engine that it does not trust, the router sends requests without the key.

`narwhal-check` and `narwhal-profile` also use the engine key. They trust the first process start time that they read from each configured engine, and they refuse a later connection to an engine whose process changed.

## Attestation key

The router sends an engine the key and places requests on it only after the engine's attestation passes, so the attestation decides who receives the engine key. Each sidecar signs the attestation digest, the nonce from the router, its attestation URL and its engine URL with the attestation key. The router rejects unsigned attestations and signatures that do not match those values or the configured key. It withholds the engine key and excludes the engine from placement. See [Signed attestations](attestation.md#signed-attestations) for the payload encoding.

Any component with access to the fleet's attestation key can sign attestations for any engine in that fleet. On SSH hosts the key is `attestationKey` in the secrets file, and only the engine hosts and the router hosts receive it. When a host stops running a router or an engine, the next run's `roles` stage removes the key from it, and the run removes the credential directory of each process it stops there. A secrets file without `attestationKey` derives the key from `routerToken`, so every holder of the control token can sign: the routers and the witness. `narwhal deploy plan` prints a note for such a fleet. To rotate the key there, replace `attestationKey`, or `routerToken` without one, and run the deployment again. On Kubernetes, delete the Secret `narwhal-attestation-key` and restart the routers and the engine pods once the controller has generated it again.

## Credentials in containers

Narwhal mounts credentials as read-only files rather than storing their values in the container configuration, so neither the control token nor the engine key appears in `docker inspect`, in a pod spec or in the node's container runtime records. Each credential file is in `/narwhal-credentials`, named after the environment variable that the process reads. The container entrypoint, a `/bin/sh` script that runs `cat` and that every image must be able to run, reads each credential file, exports its value to the corresponding environment variable and starts the application process, so the value is only in the environment of the running process. When a required credential file is missing or empty, the script reports `credential file <path> is missing or empty` and exits with status 1 without starting the application process. `discover` refuses an engine image without `/bin/sh` and `cat`.

| Target | Container | Credential files |
| --- | --- | --- |
| SSH | Router | Control token and engine key, from `runs/deployment/credentials/router/` in the run's directory on the host |
| SSH | Witness | Control token, from `runs/deployment/credentials/witness/` |
| SSH | Attestation sidecar | Engine key, from `runs/deployment/credentials/sidecar-<n>/` |
| SSH | Engine | Engine key in the backend's variable, from `credentials/` in the engine's launch directory |
| Kubernetes | Router | Control token and engine key, from their Secrets |
| Kubernetes | Engine and attestation sidecar | Engine key, from the Secret in `spec.engines.apiKeySecret`: in the backend's variable for the engine and in `NARWHAL_ENGINE_KEY` for the sidecar |
| Kubernetes | Gate Job | The credentials of its gate kind, from their Secrets |

On an SSH host, the files and directories are private to the SSH user. The router, witness and sidecar containers mount the run directory. Empty read-only mounts hide `runs/deployment/env/`, `runs/deployment/credentials/` and the engine launch directories under `runs/deploy/<run id>/stages/engine-prepare/`. Each container receives its own credential directory read-only at `/narwhal-credentials`. Each sidecar also mounts its engine's launch directory to read the engine key and write fence state. The containers can read `attestation.key`. All three mount the Docker socket, which gives access to the host.

On Kubernetes, the files come from a projected volume containing the Secret keys. Every container in the pod that mounts the volume can read the files.

## Secrets file

An SSH fleet keeps its credentials in the `spec.ssh.secretsFile` file, outside the fleet file. `narwhal deploy init` writes it with mode 0600. `narwhal deploy` refuses a secrets file that is not a regular file, that belongs to another user, or that has any group or other permission. For its keys, see [SSH target](../reference/configuration/ssh.md).

A local fleet keeps its control token in a `router-token` file, which it also creates with mode 0600. Both writes refuse a path that already exists, a symbolic link included.

## Redaction

Narwhal removes credential values from command output, structured errors and diagnostic bundles: the data, artifact paths and errors of a command result, what a command writes to stderr under `--format json`, the tool output that a Kubernetes gate Job reports, and every file of a diagnostic bundle. The redactor replaces each match with `[REDACTED]`. It removes these values:

- The value of every environment variable whose name contains a credential word, such as `KEY`, `TOKEN` or `SECRET`. [Redaction](../reference/files/diagnostic-bundle.md#redaction) lists every word.
- The value of a field whose name ends in a credential word such as `password`, `token`, `api_key` or `secret`, and that value wherever else it appears.
- The user and password of an HTTP URL, a bearer or basic credential, a credential in a query string, and the value of an assignment such as `token=<value>`.
- The argument that follows a command-line option whose name ends in a credential word.

A diagnostic bundle also omits request content unless the collection includes it. See [Diagnostic bundle](../reference/files/diagnostic-bundle.md).

## Admission policy

The Helm chart installs a `ValidatingAdmissionPolicy` that rejects resources which violate the fleet namespace's security requirements. It checks pods, ephemeral containers, Jobs, StatefulSets, Deployments and ReplicaSets when they are created or updated. Its rules have four purposes:

- **Host access**: No container is privileged, and no pod shares the host's process or IPC namespace or binds a host port. Only the controller's engine pods and its fabric and transfer-measure gate Jobs use the host network or add a capability. Every container except an AMD GPU engine runs a confined seccomp profile, no pod runs without an AppArmor profile or with an SELinux type outside the container types, no container unmasks `/proc`, and a pod sets only the sysctls of the Pod Security baseline level. A pod's RuntimeClass must be one that the chart value `runtimeClassNames` lists.
- **Images**: Every image is referenced by registry digest. Only the controller and the chart's installer change an image of the controller's pod or of a pod that the controller made, and no one adds an ephemeral container to such a pod.
- **Model volume**: The model volume uses a source that the chart value `modelVolumeSources` lists. Every container except the controller's model-fetch gate mounts it read-only.
- **State and identity**: Only the controller's Deployment runs as the controller's ServiceAccount, and only its router StatefulSet runs as the routers' ServiceAccount. Only the controller's Deployment and its gate Jobs mount the state claim. Only the controller sets the annotation that marks an engine pod's launch as checked and the annotation with its attestation port.

A second policy limits the Secrets that the controller creates to the ones it generates, Opaque, immutable and owned by the NarwhalFleet. The controller generates no Secret until that policy and its denying binding exist.

For the values that widen the model volume sources and the RuntimeClasses, see [Helm chart values](../reference/configuration/helm-values.md). For what the controller does with these rights, see [Kubernetes controller](kubernetes-controller.md).

## Network policy

With the chart value `networkPolicy.enabled`, which is on by default, the chart installs a NetworkPolicy for the router pods. The policy admits TCP port 8000 from the fleet's HAProxy pods, gate Job pods and router pods, from the chart's Prometheus when the chart runs one, from the peers that `networkPolicy.monitoring` adds, and from the peers in `gateway.peers` when `gateway.mode` is `inferencePool`. The routes that need the control token are therefore closed to every other pod in the cluster, with or without the token. The cluster's network plugin must enforce NetworkPolicy.
