---
description: Control token, engine key and process check, secrets file, redaction, and the chart's admission and network policies.
---

# Security model

A fleet has three kinds of caller, and each is handled differently. Clients send completions and present no credential to the router. Operators and the routers of a pair present the control token. The router presents the engine key to the engines. For where each credential is set, see [Environment variables](../reference/configuration/environment.md), [SSH target](../reference/configuration/ssh.md) and [NarwhalFleet](../reference/configuration/narwhalfleet.md).

| Credential | Presented by | Checked by | Authorizes |
| --- | --- | --- | --- |
| None | A client | No part of Narwhal. An ingress in front of the routers must authenticate clients. | `POST /v1/completions`, `POST /v1/chat/completions` and every `GET` route of the router. |
| Control token | An operator's tool such as `narwhal fleet`, and each router of a pair | The router, for its control routes. The witness, for lease requests. The standby, for the signature of the handoff. | Draining, readmitting, adding and removing engines. Claiming, renewing and releasing the router lease on a witness. |
| Engine key | The router, `narwhal-check` and `narwhal-profile` | Each engine | Requests to the engine's own HTTP API. |
| Attestation key | Each attestation sidecar, as the key of the signature on its attestation | The router | Receiving the engine key and joining placement. |

The control token and the engine key are the two credentials that callers present. The two values must differ, because every engine has the engine key: the router refuses to start when they are equal, `narwhal deploy` rejects equal values in the secrets file, and the NarwhalFleet schema rejects a `spec.controlTokenSecret` that points to the Secret and key of `spec.engines.apiKeySecret`.

To report a vulnerability, open a [GitHub security advisory](https://github.com/athrael-soju/Narwhal/security/advisories/new).

## Client requests

The router does not authenticate clients. `POST /v1/completions` and `POST /v1/chat/completions` need no credential, and neither does any `GET` route, including `/narwhal/state` and `/metrics`. Put an ingress in front of the routers that does the following:

- Terminates TLS and authenticates the client.
- Removes the credentials and the internal request IDs that the client sent, and sets the trusted values.
- Forwards only the completion routes. `/narwhal/*`, `/metrics`, `/health`, `/ready`, the engine APIs and the attestation sidecars stay on the private network.

## Control token

The control token is a shared secret of at least 32 random bytes, written as at least 64 hex digits or at least 43 base64url characters. The router reads it from `NARWHAL_ROUTER_TOKEN` and refuses to start without a valid value.

The router requires the token as `Authorization: Bearer <token>` on every request that is not a `GET`, `HEAD` or `OPTIONS` and is not a completion. These are the routes that drain and readmit engines and that add and remove them. A request without the token receives HTTP 401 with the error code `router_token_required`. The router compares the token in constant time. For the routes, see [Control routes](../reference/http-api/control.md).

The witness of a router pair uses the same token. Each router signs its lease requests with the token, and the witness signs its responses, so both routers and the witness need the same value. See [Router lease and failover](router-failover.md).

Each target supplies the token in its own way:

- **SSH**: `routerToken` in the secrets file.
- **Kubernetes**: The Secret in `spec.controlTokenSecret`. Without that field, the controller generates a Secret that the fleet owns.
- **Router run by hand**: `NARWHAL_ROUTER_TOKEN` in the environment of `narwhal-serve`, of `narwhal-witness` and of `narwhal fleet`.

## Engine key

The engine key is the API key that the engines require on their own HTTP APIs. When the router fleet file sets a variable in `engine.engine_api_key_env`, the router reads the key from that variable and sends it to the engines as a bearer token. Each target supplies the key in its own way:

- **SSH**: `engineKey` in the secrets file. The key is optional.
- **Kubernetes**: The Secret in `spec.engines.apiKeySecret`. Without that field, the controller generates a Secret that the fleet owns.
- **Router run by hand**: The variable in `engine.engine_api_key_env`. The key is optional.

### Process check

A process that takes over an engine's port after the engine stops would receive the engine key with the next request. The router therefore ties the key to the engine process that it trusts, identified by its process start time.

The fleet's `engine_contract` decides how the router trusts an engine:

- **With `engine_contract`**: The router trusts an engine once the engine passes attestation, and records the process start time from that attestation. See [Engine attestation](attestation.md).
- **Without `engine_contract`**: The router trusts every configured engine and runs no process check.

In an attested fleet, the router checks each new TCP connection that carries the key. It reads the engine's process start time, from the engine or from its attestation sidecar, and compares it with the trusted value. When the value differs or cannot be read, the router closes the connection before any request leaves, withdraws its trust in the engine and excludes the engine from placement. A failed connection to an engine has the same effect. The engine receives the key again after it passes attestation. To an engine that it does not trust, the router sends requests without the key.

`narwhal-check` and `narwhal-profile` also use the engine key. They trust the first process start time that they read from each configured engine, and they refuse a later connection to an engine whose process changed.

## Attestation key

The router sends an engine the key and places requests on it only after the engine's attestation passes, so the attestation decides who receives the engine key. Each attestation sidecar signs its reply with the attestation key over a nonce that the router sends with the read and over the sidecar's own attestation URL. The router refuses an unsigned reply, a reply signed with another key, and a reply signed over another nonce or URL. It sends that engine no key and keeps it out of placement. See [Signed attestations](attestation.md#signed-attestations).

These parties cannot forge an attestation that a router accepts:

- A party that observes or records attestations on the network. It can replay a recorded reply, but the reply covers an old nonce.
- A process that takes over an engine's or a sidecar's port. It can relay a live reply from another sidecar, but that reply names the other sidecar's URL.
- The engine process. On SSH hosts the engine container does not mount the run directory that holds the key. In a Kubernetes pod only the sidecar container mounts the key's Secret, and the engine container runs as another user without `CAP_SYS_PTRACE`, so it cannot read the sidecar's files through the shared process namespace.

These parties hold the key or can read it, and can sign any attestation for any engine of the fleet:

- On an SSH host that runs an engine or a router, the user that runs the deployment and root. Both can already read the engine key in the role environment files of that host.
- On Kubernetes, anyone who can read Secrets or create pods in the fleet's namespace, and root on a node that runs an engine pod or a router pod.
- Anyone who holds the control token of an SSH fleet, since its attestation key derives from `routerToken`.
- On the local target, every process of the workstation user, which also runs the engines.

The key is one per fleet, so a party that reads it on one engine host can sign for every engine. To rotate it on SSH hosts, rotate `routerToken` and run the deployment again. On Kubernetes, delete the Secret `narwhal-attestation-key` and restart the routers and the engine pods once the controller has generated it again.

## Secrets file

An SSH fleet keeps its credentials in the `spec.ssh.secretsFile` file, outside the fleet file. `narwhal deploy init` writes it with mode 0600. `narwhal deploy` refuses a secrets file that is not a regular file, that belongs to another user, or that has any group or other permission. For its keys, see [SSH target](../reference/configuration/ssh.md).

A local fleet keeps its control token in a `router-token` file, which it also creates with mode 0600. Both writes refuse a path that already exists, a symbolic link included.

## Redaction

Narwhal redacts credentials from the text that it prints or saves for others to read: the data, artifact paths and errors of a command result, what a command writes to stderr under `--format json`, the tool output that a Kubernetes gate Job reports, and every file of a diagnostic bundle. The redactor replaces each match with `[REDACTED]`. It removes these values:

- The value of every environment variable whose name contains `KEY`, `TOKEN`, `PASSWORD`, `PASSWD`, `SECRET`, `CREDENTIAL` or `AUTHORIZATION`.
- The value of a field whose name ends in a credential word such as `password`, `token`, `api_key` or `secret`, and that value wherever else it appears.
- The user and password of an HTTP URL, a bearer or basic credential, a credential in a query string, and the value of an assignment such as `token=<value>`.
- The argument that follows a command-line option whose name ends in a credential word.

A diagnostic bundle also leaves out request content unless the collection includes it. See [Diagnostic bundle](../reference/files/diagnostic-bundle.md).

## Admission policy

The Helm chart installs a `ValidatingAdmissionPolicy` that is bound to the fleet's namespace and denies a request that breaks a rule. It checks pods, ephemeral containers, Jobs, StatefulSets, Deployments and ReplicaSets when they are created or updated. Its rules have four purposes:

- **Host access**: No container is privileged, and no pod shares the host's process or IPC namespace or binds a host port. Only the controller's engine pods and its fabric and transfer-measure gate Jobs use the host network or add a capability. Every container except an AMD GPU engine runs a confined seccomp profile, no pod runs without an AppArmor profile or with an SELinux type outside the container types, no container unmasks `/proc`, and a pod sets only the sysctls of the Pod Security baseline level. A pod's RuntimeClass must be one that the chart value `runtimeClassNames` lists.
- **Images**: Every image is named by registry digest. Only the controller and the chart's installer change an image of the controller's pod or of a pod that the controller made, and no one adds an ephemeral container to such a pod.
- **Model volume**: The model volume uses a source that the chart value `modelVolumeSources` lists. Every container except the controller's model-fetch gate mounts it read-only.
- **State and identity**: Only the controller's Deployment runs as the controller's ServiceAccount, and only its router StatefulSet runs as the routers' ServiceAccount. Only the controller's Deployment and its gate Jobs mount the state claim. Only the controller sets the annotation that marks an engine pod's launch as checked and the annotation with its attestation port.

A second policy limits the Secrets that the controller creates to the ones it generates, Opaque, immutable and owned by the NarwhalFleet. The controller generates no Secret until that policy and its denying binding exist.

For the values that widen the model volume sources and the RuntimeClasses, see [Helm chart values](../reference/configuration/helm-values.md). For what the controller does with these rights, see [Kubernetes controller](kubernetes-controller.md).

## Network policy

With the chart value `networkPolicy.enabled`, which is on by default, the chart installs a NetworkPolicy for the router pods. The policy admits TCP port 8000 from the fleet's HAProxy pods, gate Job pods and router pods, from the chart's Prometheus when the chart runs one, from the peers that `networkPolicy.monitoring` adds, and from the peers in `gateway.peers` when `gateway.mode` is `inferencePool`. The control routes and `/narwhal/state` are therefore closed to every other pod in the cluster. The cluster's network plugin must enforce NetworkPolicy.
