---
description: Trust model, credentials, key rotation, container isolation, redaction and Kubernetes policies of a Narwhal fleet.
type: concept
---

# Security model

Narwhal does not authenticate inference clients. Place an ingress that authenticates them in front of the routers, and keep the routers, engines and attestation sidecars on a private network.

Within the fleet, Narwhal uses three shared secrets:

| Credential | Presented by | Verified by | Grants |
| --- | --- | --- | --- |
| Control token | Operators, through tools such as `narwhal fleet`, and both routers of a pair | The router, the lease witness and the standby router | Adding, removing, draining and readmitting engines; reading `/narwhal/*` and `/metrics`; claiming, renewing and releasing the router lease |
| Engine key | The router, `narwhal-check` and `narwhal-profile` | Each engine | Access to the engine's HTTP API |
| Attestation key | Attestation sidecars, which sign attestations with it | The router | Admission of an engine to the fleet, after which the router sends it the engine key |

The control token and the engine key must be different, because every engine has the engine key. The router does not start if they are equal. `narwhal deploy` rejects equal values in the secrets file, and the NarwhalFleet schema rejects a `spec.controlTokenSecret` that references the same Secret and key as `spec.engines.apiKeySecret`.

To report a vulnerability, open a [GitHub security advisory](https://github.com/athrael-soju/Narwhal/security/advisories/new).

## Client access

The following routes do not require a credential. All other router routes require the control token.

- `POST /v1/completions`
- `POST /v1/chat/completions`
- `GET /v1/models`
- `GET /health`
- `GET /ready`

Configure the ingress to:

- Terminate TLS and authenticate clients.
- Remove credentials and internal request IDs sent by the client, and set trusted values.
- Forward only the completion routes. Do not expose `/narwhal/*`, `/metrics`, the engine APIs or the attestation sidecars.

HAProxy on SSH hosts and a Gateway on Kubernetes can terminate TLS, but neither authenticates clients. HAProxy's TLS listener and the chart's HTTPRoute also forward `GET /v1/models`, `GET /health` and `GET /ready`. Block these routes at the ingress if they must stay private. See [Serve over TLS](../deploy/ssh.md#serve-over-tls) and [Create the Gateway](../deploy/gateway.md#create-the-gateway).

## Configure credentials

Each credential requires at least 32 random bytes, encoded as at least 64 hexadecimal digits or 43 base64url characters. Generate one with Python:

```bash
python -c 'import secrets; print(secrets.token_hex(32))'
```

| Credential | SSH secrets file | Kubernetes | Manually started router |
| --- | --- | --- | --- |
| Control token | `routerToken`. Required | `spec.controlTokenSecret`, or a generated Secret | `NARWHAL_ROUTER_TOKEN`. Required |
| Engine key | `engineKey`. Required for SGLang, optional for other backends | `spec.engines.apiKeySecret`, or a generated Secret | The variable named in `engine.engine_api_key_env`. Optional, except for SGLang role switching |
| Attestation key | `attestationKey`. Derived from `routerToken` if not set | Always generated, in the Secret `narwhal-attestation-key` | The file in `engine.attestation_key_path` |

On Kubernetes, the controller generates the control token and the engine key when the fleet does not specify a Secret. The fleet owns the generated Secrets.

For a manually started router, set `NARWHAL_ROUTER_TOKEN` for `narwhal-serve`, `narwhal-witness`, `narwhal fleet`, `narwhal diagnostics collect` and `make observe`.

### Secrets file

SSH fleets store credentials in the file specified by `spec.ssh.secretsFile`, separate from the fleet file. `narwhal deploy init` creates it with mode `0600`. `narwhal deploy` rejects the file if it is not a regular file, belongs to another user, or grants any permission to its group or other users. See [SSH target](../reference/configuration/ssh.md) for the supported keys.

Local fleets store the control token in a `router-token` file, also with mode `0600`. Neither command overwrites an existing path or follows a symbolic link when it creates the file.

### Rotate credentials

- **SSH hosts**: Replace the value in the secrets file and run `narwhal deploy run`. A changed credential reruns `discover` and every stage after it.
- **Kubernetes, control token or engine key**: Create a new Secret and reference it in the fleet.
- **Kubernetes, attestation key**: Delete the Secret `narwhal-attestation-key`. After the controller generates a new one, restart the routers and the engine pods.

## Control token

Clients send the control token as `Authorization: Bearer <token>`. The router compares it in constant time and returns HTTP 401 with the code `router_token_required` if it is missing or incorrect. The router does not start without a valid `NARWHAL_ROUTER_TOKEN`. For the routes that do not require the token, see [Authentication](../reference/http-api/control.md#authentication).

Router pairs also use the token to sign messages. Each router signs its lease requests, the witness signs its responses, and the standby verifies the signature of the state handoff. Both routers and the witness must therefore use the same token. See [Router lease and failover](router-failover.md).

## Engine key

Engines require the engine key on their HTTP APIs. The router reads it from the environment variable named in `engine.engine_api_key_env` and sends it as a bearer token.

### Process check

If an engine stops, another process could bind its port and receive the engine key with the next request. To prevent this, fleets with an `engine_contract` send the key only to the engine process that passed [attestation](attestation.md), identified by its start time.

The router checks the start time on every new TCP connection that carries the key, through the engine or its attestation sidecar. If the start time has changed or cannot be read, or the connection fails, the router:

1. Closes the connection before it sends a request.
2. Stops trusting the engine and excludes it from placement.
3. Withholds the key until the engine passes attestation again.

Requests to an untrusted engine do not include the key.

Without an `engine_contract`, the router trusts every configured engine and does not check the process.

`narwhal-check` and `narwhal-profile` trust the first process start time that they read from each configured engine. They refuse to connect again if the process changes.

## Attestation key

An engine must pass attestation before the router sends it the engine key or any requests. Each sidecar uses the attestation key to sign the attestation digest, the router's nonce, the attestation URL and the engine URL. The router rejects attestations that are unsigned or whose signature does not match these values and its own key. For the payload format, see [Signed attestations](attestation.md#signed-attestations).

Any component that can read the attestation key can sign an attestation for any engine in the fleet.

On SSH hosts, only engine and router hosts receive the key. When a host stops running an engine or a router, the `roles` stage of the next deployment removes the key, and the deployment removes the credential directory of each process that it stops on the host.

If the secrets file does not set `attestationKey`, the key is derived from `routerToken`. The routers and the witness, which have the control token, can then sign attestations. `narwhal deploy plan` prints a note for these fleets.

## Credentials in containers

Containers receive credentials as read-only files in `/narwhal-credentials`, one for each environment variable. The values do not appear in `docker inspect`, in pod specs or in the container runtime records of a node.

| Target | Container | Credentials | Source |
| --- | --- | --- | --- |
| SSH | Router | Control token, engine key | `runs/deployment/credentials/router/` in the run's directory on the host |
| SSH | Witness | Control token | `runs/deployment/credentials/witness/` |
| SSH | Attestation sidecar | Engine key | `runs/deployment/credentials/sidecar-<n>/` |
| SSH | Engine | Engine key, in the backend's variable | `credentials/` in the engine's launch directory |
| Kubernetes | Router | Control token, engine key | Their Secrets |
| Kubernetes | Engine | Engine key, in the backend's variable | The engine key Secret |
| Kubernetes | Attestation sidecar | Engine key, in `NARWHAL_ENGINE_KEY` | The engine key Secret |
| Kubernetes | Gate Job | The credentials that the gate requires | Their Secrets |

The container entrypoint exports each file to its environment variable and then starts the application, so the values exist only in the environment of the running process. If a required file is missing or empty, the entrypoint prints `credential file <path> is missing or empty` and exits with status 1. The entrypoint requires `/bin/sh` and `cat` in every image, and `discover` rejects engine images without them.

### Isolation on SSH hosts

Credential files and directories are accessible only to the SSH user. Router, witness and sidecar containers mount the run's directory, but empty read-only mounts hide the following paths:

| Hidden path | Contents |
| --- | --- |
| `runs/deployment/env/` | Role environment files |
| `runs/deployment/credentials/` | Credential directories of all processes |
| `runs/deploy/<run id>/stages/engine-prepare/` | Engine launch directories |

Each container can access only its own credential directory. A sidecar can also access the launch directory of its engine, where it reads the engine key and writes its fence state.

!!! warning

    This isolation does not protect against a compromised container. Router, witness and sidecar containers mount the Docker socket, which gives access to the whole host. They can also read `attestation.key` in the run's directory.

### Isolation on Kubernetes

Credential files come from a projected volume of the Secret keys. Every container that mounts the volume can read all files in it.

## Redaction

Narwhal replaces credentials with `[REDACTED]` in the following output:

- The data, artifact paths and errors of command results.
- Standard error of commands that run with `--format json`.
- Tool output reported by Kubernetes gate Jobs.
- All files in a diagnostic bundle.

It redacts the following values:

- Environment variables whose name contains a credential word, such as `KEY`, `TOKEN` or `SECRET`. See [Redaction](../reference/files/diagnostic-bundle.md#redaction) for the full list.
- Fields whose name ends in a credential word, such as `password`, `token`, `api_key` or `secret`, and every other occurrence of the same value.
- Usernames and passwords in HTTP URLs, bearer and basic credentials, credentials in query strings, and assignments such as `token=<value>`.
- Arguments of command-line options whose name ends in a credential word.

Diagnostic bundles also omit request content by default. See [Diagnostic bundle](../reference/files/diagnostic-bundle.md).

## Kubernetes admission policy

The Helm chart installs a `ValidatingAdmissionPolicy` for the fleet namespace. The policy checks pods, ephemeral containers, Jobs, StatefulSets, Deployments and ReplicaSets when they are created or updated.

| Area | Rules |
| --- | --- |
| Host access | No privileged containers, host PID or IPC namespaces, or host ports. Only the controller's engine pods and its fabric and transfer-measure gate Jobs can use the host network or add a capability. |
| Container confinement | Every container except an AMD GPU engine requires a confined seccomp profile. Pods cannot disable AppArmor, use an SELinux type outside the container types or unmask `/proc`, and can set only the sysctls allowed by the Pod Security baseline level. |
| RuntimeClass | Only the classes listed in the chart value `runtimeClassNames`. |
| Images | Every image is referenced by registry digest. Only the controller and the chart's installer can change the images of the controller's pod and of pods that the controller created. No one can add an ephemeral container to these pods. |
| Model volume | Only the sources listed in the chart value `modelVolumeSources`. All containers except the controller's model-fetch gate mount the volume read-only. |
| Service accounts | Only the controller's Deployment can use the controller's ServiceAccount, and only its router StatefulSet can use the routers' ServiceAccount. |
| State volume | Only the controller's Deployment and its gate Jobs can mount the state claim. |
| Engine pod annotations | Only the controller can set the annotations that mark a launch as checked and that record the attestation port. |

A second policy restricts the Secrets that the controller can create. They must be Secrets that the controller generates, and they must be Opaque, immutable and owned by the NarwhalFleet. The controller does not generate Secrets until this policy and its denying binding exist.

To allow more model volume sources or RuntimeClasses, see [Helm chart values](../reference/configuration/helm-values.md). For the controller's permissions, see [Kubernetes controller](kubernetes-controller.md).

## Kubernetes network policy

The chart installs a NetworkPolicy for the router pods by default. Set `networkPolicy.enabled` to `false` to disable it. The policy allows connections to TCP port 8000 only from:

- The HAProxy, gate Job and router pods of the fleet.
- The chart's Prometheus, if the chart deploys one.
- Peers listed in `networkPolicy.monitoring`.
- Peers listed in `gateway.peers`, if `gateway.mode` is `inferencePool`.

All other pods are blocked, even if they have the control token. The cluster's network plugin must support NetworkPolicy.
