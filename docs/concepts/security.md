---
description: Control token, engine key and process check, secrets file, redaction, and the chart's admission and network policies.
---

# Security model

This page explains which credentials a fleet holds, what each one protects, and what the router and the Helm chart enforce. For where each credential is set, see [Environment variables](../reference/configuration/environment.md), [SSH target](../reference/configuration/ssh.md) and [NarwhalFleet](../reference/configuration/narwhalfleet.md).

A fleet has two credentials of its own. The control token protects the router routes that change the fleet. The engine key protects the engines' APIs. The two values must differ, because every engine holds the engine key: the router refuses to start when they are equal, and `narwhal deploy` and the NarwhalFleet schema reject the same input.

To report a vulnerability, open a [GitHub security advisory](https://github.com/athrael-soju/Narwhal/security/advisories/new).

## Client requests

The router does not authenticate clients. `POST /v1/completions` and `POST /v1/chat/completions` need no credential, and neither does any `GET` route, including `/narwhal/state` and `/metrics`. Put an ingress in front of the routers that does the following:

- Terminates TLS and authenticates the client.
- Removes the credentials and the internal request IDs that the client sent, and sets the trusted values.
- Forwards only the completion routes. `/narwhal/*`, `/metrics`, `/health`, `/ready`, the engine APIs and the attestation sidecars stay on the private network.

## Control token

The control token is a shared secret of at least 32 random bytes, written as 64 hex digits or 43 base64url characters. The router reads it from `NARWHAL_ROUTER_TOKEN` and refuses to start without a valid value.

The router requires the token as `Authorization: Bearer <token>` on every request that is not a `GET`, `HEAD` or `OPTIONS` and is not a completion. These are the routes that drain and readmit engines and that add and remove them. A request without the token receives HTTP 401 with the error code `router_token_required`. The router compares the token in constant time. For the routes, see [Control routes](../reference/http-api/control.md).

The witness of a router pair uses the same token. Each router signs its lease requests with the token, and the witness signs its answers, so both routers and the witness need the same value. See [Router lease and failover](router-failover.md).

Each target supplies the token in its own way:

- **SSH**: `routerToken` in the secrets file.
- **Kubernetes**: The Secret that `spec.controlTokenSecret` names. Without that field, the controller generates a Secret that the fleet owns.
- **Router run by hand**: `NARWHAL_ROUTER_TOKEN` in the environment of `narwhal-serve`, of `narwhal-witness` and of `narwhal fleet`.

## Engine key

The engine key is the API key that the engines require on their own HTTP APIs. It is optional. When the router fleet file names a variable in `engine.engine_api_key_env`, the router reads the key from that variable and sends it to the engines as a bearer token. On SSH hosts the key is `engineKey` in the secrets file, and on Kubernetes it is the Secret that `spec.engines.apiKeySecret` names.

### Process check

An engine key sent to the wrong process is a leaked key. A process that takes over an engine's port after the engine stops would otherwise receive the key with the next request. The router therefore ties the key to the engine process that it trusts, identified by its process start time.

The fleet's `engine_contract` decides how the router trusts an engine:

- **With `engine_contract`**: The router trusts an engine once the engine passes attestation, and records the process start time from that attestation. See [Engine attestation](attestation.md).
- **Without `engine_contract`**: The router trusts every configured engine and runs no process check.

In an attested fleet, the router checks each new TCP connection that carries the key. It reads the engine's process start time, from the engine or from its attestation sidecar, and compares it with the trusted value. When the value differs or cannot be read, the router closes the connection before any request leaves, withdraws its trust in the engine and excludes the engine from placement. The engine receives the key again after it passes attestation. To an engine that it does not trust, the router sends requests without the key.

`narwhal-check` and `narwhal-profile` also hold the engine key. They trust the first process start time that they read from each configured engine, and they refuse a later connection to an engine whose process changed.

## Secrets file

An SSH fleet keeps its credentials in the file that `spec.ssh.secretsFile` names, outside the fleet file. `narwhal deploy init` writes it with mode 0600. `narwhal deploy` refuses a secrets file that belongs to another user or that other users can read or write. For its keys, see [SSH target](../reference/configuration/ssh.md).

Narwhal creates the files that hold credentials with mode 0600. It opens them without following a symbolic link, and it replaces such a file by an atomic rename.

## Redaction

Narwhal redacts credentials from the text that it prints or saves for others to read: the errors of a command result, the tool output that a Kubernetes gate Job reports, and every file of a diagnostic bundle. The redactor replaces each match with `[REDACTED]`. It removes these values:

- The value of every environment variable whose name contains `KEY`, `TOKEN`, `PASSWORD`, `PASSWD`, `SECRET`, `CREDENTIAL` or `AUTHORIZATION`.
- The value of a field whose name ends in a credential word such as `password`, `token`, `api_key` or `secret`, and that value wherever else it appears.
- The user and password of an HTTP URL, a bearer or basic credential, a credential in a query string, and the value of an assignment such as `token=<value>`.
- The argument that follows a command-line option whose name ends in a credential word.

A diagnostic bundle also leaves out request content unless the collection includes it. See [Diagnostic bundle](../reference/files/diagnostic-bundle.md).

## Admission policy

The Helm chart installs a `ValidatingAdmissionPolicy` that is bound to the fleet's namespace and denies a request that breaks a rule. It checks pods, ephemeral containers, Jobs, StatefulSets, Deployments and ReplicaSets when they are created or updated. Its rules have four purposes:

- **Host access**: No container is privileged, and no pod shares the host's process or IPC namespace or binds a host port. Only the controller's engine pods and its fabric and transfer-measure gate Jobs use the host network or add a capability.
- **Images**: Every image is named by registry digest. Only the controller and the chart's installer change an image of the controller's pod or of a pod that the controller made, and no one adds an ephemeral container to such a pod.
- **Model volume**: The model volume uses a source that the chart value `modelVolumeSources` lists. Every container except the controller's model-fetch gate mounts it read-only.
- **State and identity**: Only the controller's Deployment runs as the controller's ServiceAccount, and only its router StatefulSet runs as the routers' ServiceAccount. Only the controller's Deployment and its gate Jobs mount the state claim. Only the controller sets the annotations that mark an engine pod as checked.

For the values that widen the model volume sources and the RuntimeClasses, see [Helm chart values](../reference/configuration/helm-values.md). For what the controller does with these rights, see [Kubernetes controller](kubernetes-controller.md).

## Network policy

With the chart value `networkPolicy.enabled`, which is on by default, the chart installs a NetworkPolicy for the router pods. The policy admits TCP port 8000 from the fleet's HAProxy pods, gate Job pods and router pods, from the chart's Prometheus when the chart runs one, and from the peers that `networkPolicy.monitoring` and `gateway.peers` add. The control routes and `/narwhal/state` are therefore closed to every other pod in the cluster. The cluster's network plugin must enforce NetworkPolicy.
