---
description: Define the production boundary and start a Narwhal primary and standby router pair.
---

# Production boundary and router pair

The production boundary covers SSH hosts and Kubernetes. The router-pair procedures start routers by hand. `narwhal deploy run` starts them on SSH hosts and the fleet controller starts them on Kubernetes.

## Production boundary

On SSH hosts, `narwhal deploy` starts and supervises the fleet's processes, and the site keeps the hosts and everything around the fleet:

| Component | Owner | Responsibility |
| --- | --- | --- |
| Engines | Narwhal | `narwhal deploy run` starts each engine container from a checked launch plan and checks it on every run. The container has no restart policy, so an engine that stops stays down until the next `run` restarts it, as [Engine restart and process replacement](03-Restart-Engines.md) describes |
| Attestation sidecars and routers | Narwhal | Detached containers that Docker's `on-failure` restart policy restarts. `run` and `status` check each restarted container before they record its new identity |
| Load balancer | Narwhal | HAProxy from the shipped configuration, in a container that Docker restarts on failure. It polls `/ready`, routes to the router that returns HTTP 200, and retries requests through a takeover |
| Prometheus and Grafana | Narwhal | The monitoring stack on the primary router's host, in containers that Docker restarts |
| Router | Narwhal | Admission, queueing, prefill and decode placement on the running fleet, retry, health ejection, role control, drain, readmission |
| Hosts | Site | Provisioning, the operating system, drivers, the container runtime, Docker, SSH access and host keys, firewalls, clocks, and the staged checkpoint and engine image |
| Lease store | Narwhal or site | With a witness, `narwhal-witness` in a container that `witness-start` starts and Docker restarts on failure. The site keeps its port open to the router hosts. A pair you start yourself may use a lease file on a shared mount instead, as below |
| Recovery | Site | Running `narwhal deploy run` again after a host reboot, a stopped engine or a new release, as [After a host reboot](../Deploy.md#after-a-host-reboot) and [Deploying a new release](../Deploy.md#deploying-a-new-release) describe |
| Public ingress | Site | TLS, client authentication, rate limits, model routing, streaming proxy settings |
| Alerting and logs | Site | The Alertmanager and its paging, the dead man's switch for `NarwhalWatchdog`, and the Docker log driver that keeps container logs. Retention of the request journals, which Narwhal does not rotate |

On Kubernetes, the [fleet controller](../deploy/Kubernetes.md) runs the stages for the namespace's `NarwhalFleet` and builds the fleet's workloads. The kubelet restarts their containers, and the site keeps the cluster:

| Component | Owner | Responsibility |
| --- | --- | --- |
| Engines and attestation sidecars | Narwhal | The controller builds one StatefulSet of engine pods from checked launch plans. Each pod has an engine container and a sidecar, and the controller pins it to the node discovery measured. The kubelet restarts a failed container. The controller checks the new identity on its next pass, as [Engine restarts](../deploy/Kubernetes.md#engine-restarts) describes |
| Routers | Narwhal | The controller builds the router pair's StatefulSet, and the kubelet restarts a failed router. The routers elect the primary through a `Lease`, as [Electing the primary on Kubernetes](#electing-the-primary-on-kubernetes) describes |
| Load balancer | Narwhal | The controller builds HAProxy's Deployment and Service from the shipped configuration |
| Gate Jobs | Narwhal | The controller runs every check as a Job and adopts the Jobs a restarted controller left running. It deletes Jobs in the background, so their pods go too |
| Prometheus and Grafana | Narwhal or site | The chart runs both, or leaves them to the cluster's Prometheus Operator and Grafana, as [Monitoring](../deploy/Kubernetes.md#monitoring) describes |
| Cluster | Site | Kubernetes 1.35 or later, the nodes, the GPU and RDMA device plugins and the storage classes. A network plugin that enforces NetworkPolicy, and the images in a registry the nodes reach |
| Chart and access | Site | Installing and upgrading the chart and its CRD, and the namespace of each fleet. The RBAC bindings of whoever writes the fleet. The Secrets that hold the engine key and the routers' control token, as [Security and access](../deploy/Kubernetes.md#security-and-access) describes |
| Staged inputs | Site | The staged checkpoint on the model volume, and the deployment inputs in the `NarwhalFleet` |
| Recovery | Site | Asking a stalled fleet to run again, and stopping it before a change that reruns discovery. Replacing a lost controller node, and deleting what a deleted fleet leaves, as [Recovery](../deploy/Kubernetes.md#recovery) describes |
| Cluster health, alerting and logs | Site | Node GPU health, volume usage and Job outcomes in the cluster's own monitoring, the Alertmanager, and retention of the container logs, which the kubelet rotates |
| Public ingress | Site | TLS, client authentication, rate limits, model routing, streaming proxy settings |

## Keeping one deployment set

`narwhal deploy run` installs one release on every host, and its `fleet-limits` stage copies one fleet, profile store and calibration to both router hosts. A pair you start yourself needs the same on both router hosts, with the same release identifier:

- the Narwhal release
- the router control token in `NARWHAL_ROUTER_TOKEN`
- the fleet configuration
- the profile store
- the first-token calibration artifact, readable from each router's working directory, when you set `engine.first_token_calibration_path`
- the [deployment evidence set](../measure/02-Targets-and-Freeze.md#freezing-the-deployment-under-test)

When preflight's `calibration` gate rejects the first-token calibration artifact:

1. [Recalibrate](../deploy/06-Profile-and-Preflight.md#reusing-or-repeating-the-calibration).
2. Distribute the new artifact and fleet configuration.
3. Restart the routers.

Inspect state handoff contracts before a router change:

```bash
narwhal-check --print-contract-versions
```

When the handoff contract versions match on both routers, follow the [rolling upgrade](04-Upgrade-and-Validate.md#rolling-upgrade-with-compatible-handoff-versions). When they differ, follow [Upgrading across a handoff-version change](04-Upgrade-and-Validate.md#upgrading-across-a-handoff-version-change).

## Configuring the client path

Public ingress carries the completion routes clients use. The private network carries `/narwhal/*`, `/metrics`, `/health`, `/ready`, the engine APIs, and the attestation endpoints.

Ingress must:

- remove client-supplied internal credentials and request IDs
- insert trusted replacements
- authenticate clients
- apply identity policy and rate limits
- route each model to its router pair
- forward streaming chunks as they arrive
- enforce connect and idle timeouts set from the service budget

Each engine leg receives:

- a request ID per attempt and phase
- the engine credential identified by `engine.engine_api_key_env`

Configure the load balancer from the shipped [HAProxy configuration](https://github.com/athrael-soju/Narwhal/blob/main/deploy/ha/haproxy.cfg). Every 200 milliseconds, HAProxy checks each router with `GET /narwhal/targets` and then `GET /ready`. A router is in rotation while two conditions hold:

- `/narwhal/targets` returns HTTP 200. It does so while the router holds the lease and is not shutting down.
- `/ready` does not report `engine identity validation pending`. A router reports this while it validates engine identities after it starts or takes over.

HAProxy takes a router out of rotation at the first check that fails, and returns it at the first check that passes. A check also fails when the router does not accept its connection within 200 milliseconds or does not answer within one second.

`narwhal deploy` and the Kubernetes fleet controller forward only these requests through HAProxy, matched by method and exact path: `POST /v1/completions`, `POST /v1/chat/completions`, `GET /v1/models`, `GET /health`, `GET /ready` and `GET /narwhal/targets`. HAProxy answers every other request with HTTP 404, so a client of the load balancer cannot reach `/narwhal/state`, `/metrics`, membership or lifecycle routes. Stages, the other router and monitoring read those at a router's own address. The shipped file forwards every path. `narwhal deploy` adds the filter when it binds the file to the pair.

A standby, a fenced router, a router that is shutting down and a stopped router are therefore out of rotation. While no router is in rotation, HAProxy holds each new request and retries every second, up to 10 times. It then answers HTTP 503 itself. It retries a request whose connection to a router fails in the same way. A new request waits for the standby when the standby takes over within 10 seconds of the request, as it does at the default `--lease-ttl`. The held requests reach the new router together, and admission can refuse some of them with HTTP 429. A request in flight on a crashed router fails.

When the supervisor restarts a stopped router at once, HAProxy has already taken the stopped router out of rotation. The restarted process is a standby, so HAProxy sends it no requests, and new requests wait for the new holder.

The lease holder stays in rotation while it is not ready for another reason. HAProxy passes it each request, and the client receives the router's own HTTP 503 with `Retry-After: 1`. The router counts it as `rejected` with reason `not_ready`. The error type is `backend_unavailable` when no engine is live, and `not_ready` during a whole-wave hold or degraded engine monitoring. The body's `reason` names the hold. [Admission and responses](../http-api/02-Admission-and-Responses.md) lists each refusal.

When a router answers HTTP 503 while both routers are in rotation, HAProxy retries the request, alternating between them up to 10 times. Both are in rotation only during a takeover, after the new holder passes its checks and before HAProxy's next check of the old router. One client request can reach one router up to 6 times. Each router journals every attempt that it answers. It records a `standby` or `not_ready` refusal as `rejected` with reason `not_ready`. It records a `no_schedulable_engines` failure, or a `backend_unavailable` failure after prefill, as `failed` with reason `no_engine`. A request that a router fails after prefill can therefore appear in up to 6 journal rows on that router. Each row's `attempts` field lists up to `serving.max_attempts` attempts. The 503 retry applies to requests up to about 127 KiB, headers included.

A router that does not hold the lease answers the fleet-state reads, such as `GET /narwhal/engines` and `GET /narwhal/state`, with an HTTP 503 [fleet-state refusal](../http-api/04-Inspection.md#fleet-state-reads-on-a-router-without-the-lease). Read them at each router's own address. A load balancer that `narwhal deploy` or the controller runs answers them with HTTP 404. Run HAProxy from the shipped file as is, and it forwards every path. A read during a takeover then waits with other requests for the new holder, for up to 10 seconds. A read that reaches the old router before HAProxy's next check of it gets that 503, which names the reason.

## Starting a router pair

`narwhal deploy run` starts the pair in its [`router-start` stage](../deploy/07-Serve-and-Measure.md#starting-the-router-pair), with the options below. To run a pair under your own supervisor instead, run the final [preflight](../deploy/06-Profile-and-Preflight.md#running-preflight) against the deployment set first.

The routers elect the primary through a lease. On SSH hosts, prefer a witness. Use a lease file when the router hosts already share storage you trust more than a third host:

| Lease | Needs | Survives | Fails when |
| --- | --- | --- | --- |
| [Witness](#electing-the-primary-through-a-witness), `--lease-url` | `narwhal-witness` on a third host that both router hosts reach, such as the load balancer host | The loss of either router host | The witness host is lost or cut off from both routers: the primary fences and neither router serves until it returns. On the load balancer host this adds no failure, since clients lose the load balancer with it. On a router host, as on a two-host fleet, the pair survives the loss of the other router host only |
| [Lease file](#electing-the-primary-through-a-lease-file), `--lease-path` | One shared mount with POSIX `flock`, coherent reads and atomic rename on both router hosts, and host clocks within `--lease-safety-margin` of each other | The loss of either router host while the storage stays up | The storage is lost or stalls: the primary fences and neither router serves until it returns |
| [Kubernetes Lease](#electing-the-primary-on-kubernetes), `--kubernetes-lease` | A Kubernetes API server | The loss of either router node | The API server is unreachable for longer than the holder's deadline |

`--lease-ttl` must exceed the sum of `--lease-renew-interval` and `--lease-safety-margin`.

Export the same [control token](../HTTP-API.md#control-token) in `NARWHAL_ROUTER_TOKEN` on both router hosts, and on the witness host. A router without one exits 2. The primary signs its handoff with the token. The standby checks the signature with its own token, so a standby with another token never takes over. The routers and the witness [sign every lease request and answer](../cli/Witness.md#signed-requests) with it too. Generate one with `python -c 'import secrets; print(secrets.token_hex(32))'` and keep it in a mode 0600 file.

Configure the supervisor to restart each router with the same command. A restarted router-a whose peer holds the lease rejoins as its standby. These are the options `narwhal deploy` gives the pair, as [Starting the router pair](../deploy/07-Serve-and-Measure.md#starting-the-router-pair) shows.

### Electing the primary through a witness

Start [`narwhal-witness`](../cli/Witness.md) on the third host, with its state file on local disk and a private address both router hosts reach. Allow only the router hosts to reach its port, 8470 by default. Run it under a supervisor that restarts it on failure, such as a systemd user unit:

```bash
export NARWHAL_ROUTER_TOKEN="$(cat <token-file>)"
narwhal-witness --state ~/narwhal/witness/lease.json --host <private-address> --port 8470
```

Start the first router with `--lease-url` set to the witness. `--first-start-primary` lets it claim the lease on the pair's first start and after both routers stopped:

```bash
export NARWHAL_ROUTER_TOKEN="$(cat <token-file>)"
narwhal-serve \
  --fleet config/fleet.production.json \
  --host <private-listen-address> --port 8000 \
  --router-id router-a \
  --lease-url http://<witness-address>:8470 \
  --standby-of http://router-b:8000 \
  --first-start-primary
```

Start the standby on the second host with the same `--lease-url`, `--router-id router-b` and `--standby-of http://router-a:8000`.

The witness decides every claim, so no lease decision compares one host's clock with another's. The hosts' wall clocks must agree only within the 30 seconds a [signed request](../cli/Witness.md#signed-requests) may be off. A router past that cannot reach the witness and fences. On SSH hosts, `narwhal deploy plan` reads the clocks of both router hosts and the witness host, and refuses a router host whose clock lies further than that from the witness host's.

- The holder controls the fleet until `--lease-ttl` less `--lease-safety-margin` after it sent its last renewal that the witness granted: 4 seconds with the defaults. When the witness does not answer, the holder keeps serving until that deadline and then fences itself.
- The witness counts the TTL from when it granted that renewal, which is later. It grants the lease to another router only after the TTL expires on its own clock. The holder therefore stops at least `--lease-safety-margin` seconds before the standby can take over. This holds while the clocks' rates differ by less than `--lease-safety-margin` over twice `--lease-ttl`, 10 % with the defaults.
- The witness refuses a renewal or release that carries an old epoch, such as one a partition delayed.

`--lease-safety-margin` must be positive, and `--lease-ttl` at most the witness's `--max-ttl`. A standby polls and claims as on a [Kubernetes Lease](#electing-the-primary-on-kubernetes). With the defaults it takes over 5 to about 7 seconds after the primary's last renewal, and at the next poll after a release. It may start the pair cold when the lease is free for longer than `--standby-max-handoff-age`.

A witness that starts without its state file grants no lease for its `--max-ttl`, 30 seconds by default. This happens on its first start on a new host. It cannot tell whether it granted one before the file was lost. A first start of the pair therefore serves about 30 seconds after the witness starts. Keep the state file on local disk that survives a reboot, so later restarts of the witness wait for nothing.

While the witness is down or cut off from both routers, no router can renew or claim the lease.

- A restart that ends inside the holder's deadline changes nothing. The witness keeps the lease it wrote, and the holder renews it.
- After a longer outage the primary fences. Once the witness returns, the first router to claim the lease serves. The primary claims it as soon as it reads the lease, which keeps its state. The standby can claim it one `--lease-ttl` after the witness returns.
- A primary cut off from the witness alone fences. The standby takes over as if the primary stopped.
- A standby cut off from the witness changes nothing while the primary reaches the witness. Two routers cut off from each other also change nothing.
- A fenced primary that finds the standby's epoch on the witness stays fenced until its supervisor restarts it. It then rejoins as the standby.

### Electing the primary through a lease file

The shared lease path must support POSIX `flock`, coherent reads, and atomic rename. The router does not create the lease directory, so create it on the shared mount first. The host clock offset must stay below `--lease-safety-margin`.

Start the first router, with its private listen address as `--host`. `--first-start-primary` lets it claim the lease on the pair's first start and after both routers stopped:

```bash
export NARWHAL_ROUTER_TOKEN="$(cat <token-file>)"
mkdir -p /shared/narwhal
narwhal-serve \
  --fleet config/fleet.production.json \
  --host <private-listen-address> --port 8000 \
  --router-id router-a \
  --lease-path /shared/narwhal/router.lease \
  --standby-of http://router-b:8000 \
  --first-start-primary
```

Start the standby on the second host:

```bash
export NARWHAL_ROUTER_TOKEN="$(cat <token-file>)"
narwhal-serve \
  --fleet config/fleet.production.json \
  --host <private-listen-address> --port 8000 \
  --router-id router-b \
  --lease-path /shared/narwhal/router.lease \
  --standby-of http://router-a:8000
```

### Electing the primary on Kubernetes

On Kubernetes the routers elect the primary through a `coordination.k8s.io` Lease instead of a file, so no shared volume holds the lease. Start both routers with `--kubernetes-lease` set to the same Lease name in place of `--lease-path`. The [fleet controller](../deploy/Kubernetes.md#starting-the-router-pair) starts them on the Lease `narwhal-router`. The narwhal chart creates that Lease free, and the routers' ServiceAccount, which may only `get` and `update` it. A router started with `--first-start-primary` claims a Lease that no router ever held, as it claims an absent one. Elsewhere, create the Lease beforehand in the same way, or grant `create` on Leases so the first router can create it. RBAC cannot limit `create` to one name, since the name is in the request body. A router with that grant could create any Lease in the namespace.

Each router fences itself on its own clock, `CLOCK_BOOTTIME` on Linux. That clock keeps counting while the host is suspended, so a holder that resumes finds its deadline gone. No decision compares one router's clock with the other's or with the API server's:

- The holder controls the fleet until `--lease-ttl` less `--lease-safety-margin` after it sent its last renewal that the API server accepted: 4 seconds with the defaults. When the API server does not answer, the holder keeps serving until that deadline and then fences itself.
- A standby takes the Lease only when both conditions hold. First, it saw one version of the Lease, by `resourceVersion`, stay unchanged on its own clock. The time is the longer of the Lease's `leaseDurationSeconds` and its own `--lease-ttl`. Second, it uses an update that fails if the Lease changed since. Every renewal that lands is a new version, so the holder's deadline passes at least `--lease-safety-margin` seconds before the standby can take over.
- A standby that saw the holder release the Lease claims it at once. A release keeps the epoch and carries the annotation `narwhal-inference.com/released-by`, naming the holder and epoch. A Lease patched free by hand has no such mark and counts as a free Lease the standby never saw released.
- A router that creates the Lease, or claims a free Lease it never saw released, holds it at once. It serves one lease duration later, so any holder it never saw fences by then. This happens on a fleet's first start, and after someone deletes the Lease where the routers may create one. Under the narwhal chart they may not, so a deleted Lease stays gone, and neither router can hold it, until the next `helm upgrade` makes it again.

The holder's claim and each renewal also write the annotation `narwhal-inference.com/held-engines`: `{"epoch": <leaseTransitions>, "engines": {<engine>: <why>}}`, naming each engine it keeps out of placement, and a release removes it. The fleet controller reads it for the fleet's [`Ready` and `ENGINES`](../deploy/Kubernetes.md#held-engines), and ignores a value whose epoch is not the Lease's. No router reads it.

Both routers must run with the same `--lease-ttl`. A router refuses to claim a Lease that lasts longer than its own `--lease-ttl`, and reports `lease unavailable`. A router that creates the Lease after a deletion waits only the longest duration it saw. A peer on a longer `--lease-ttl` that it never saw could still be inside its deadline.

A hypervisor that pauses a holder's virtual machine and stops its guest clock also stops the holder's deadline. When the machine resumes, the holder keeps serving until its next renewal, at most `--lease-renew-interval` later, meets the standby's update as a conflict and fences it. Keep such pauses from router hosts, or count that interval as a window with two routers.

A standby reads the Lease after every poll that reaches the primary. It also reads the Lease on each takeover attempt, once `--standby-takeover-after` polls fail. With the defaults it therefore takes over 5 to about 7 seconds after the primary's last renewal, inside the 10 seconds HAProxy holds a request. A conflict or a write whose reply was lost never counts as a lost or won Lease. The router reads the Lease again and checks the holder, the epoch and the renewal time it wrote. The Lease's `renewTime` and `acquireTime` carry the holder's wall clock for people who read the Lease. No router decision reads them.

While the API server is unreachable, no router can renew or claim the Lease. An outage shorter than the holder's deadline changes nothing. A longer one fences the primary, and no router serves until the API server answers. The first router to claim the Lease then serves. When the fenced primary reads the Lease first, it still finds its own write there, keeps its epoch and serves again. When the standby claimed the Lease first, the fenced primary exits once it reads the Lease, and the kubelet starts it again as the standby. Until then its `/health` answers HTTP 503, so its pod is not `Ready`. The standby receives no handoff while it cannot read the Lease, so after an outage longer than `--standby-max-handoff-age` it reports `no fresh handoff`. When the Lease stays expired for that long, the standby claims it as a [cold start](../cli/Serve.md#standby-takeover-and-lease-fencing) and serves without a handoff.

The Lease outlives the routers. A router that stops cleanly frees it. A first start claims only a Lease that does not exist. A pair that finds the Lease free starts cold, about 36 seconds after its start with the default timings. Delete it with `kubectl delete lease narwhal-router` only while no router runs.

Admission sequence:

1. Wait for the active router's `/ready` to return HTTP 200.
2. Send the deployment workload through the intended ingress path.
3. Open client admission.

### Lease behavior

A router that holds a valid lease and admits traffic returns HTTP 200 from `/ready`. During a network partition, the active lease holder fences itself before its local lease deadline, and the standby claims the lease at expiry. When the lease store, the witness or the shared storage, becomes unavailable, both routers withdraw readiness.

With `--lease-path`, a router takes the lease's coordination lock with non-blocking attempts every 10 ms. A standby on a network file system therefore claims the lease at expiry, not when the file system next retries a blocked lock. A renewal that cannot take the lock before the holder's local lease deadline fences the holder. A claim waits one lease period at most, `--lease-ttl` less `--lease-safety-margin`, and reports the held lock as `lease unavailable`.

At shutdown, the `/ready` and fleet-state reads of the active lease holder return HTTP 503 with reason `shutting down`. Its load balancer checks and the probes of the standby therefore fail. For `--shutdown-drain` seconds, 0.5 by default, the router still accepts connections and serves every request, while the load balancer takes it out of rotation. Set `--shutdown-drain` longer than the load balancer's check interval. The shipped HAProxy configuration checks every 0.2 seconds. A router that stops listening or closes its idle connections earlier resets a connection that the load balancer just opened or reused. The client then receives HTTP 502. After the drain, the router stops accepting connections and closes its idle ones. For 0.1 seconds it still admits the requests it already received. Then it writes its handoff, releases the lease and finishes the requests it dispatched to prefill. A request that still needs a prefill placement gets HTTP 503 `standby`. An example is a request that waits for an admission or prefill seat. The standby takes over during that drain and counts the drained streams as offered but not served. A standby or fenced router retains its saved primary state handoff when it shuts down.

When the supervisor restarts the stopped router at once with `--standby-of` set to the standby, both routers are standbys until one claims the lease. Each counts the other's `/ready` answer, HTTP 503 with reason `shadowing`, as a failed poll. The first router to reach its `--standby-takeover-after` failed polls while the lease is free claims it. The standby resumes from the handoff it received from the stopped router. The restarted router resumes from the handoff the stopped router last saved. The other router then shadows the new primary. After a `SIGTERM`, which frees the lease, the standby claims first when both routers run with the same options. It starts counting failed polls before the restarted process starts. After a `SIGKILL`, both routers wait for the lease to expire, and either can claim it.

When both routers restart at once, each with `--standby-of` set to the other, the same rule elects one holder. Each router counts the `shadowing` answers of the other as failed polls. The first router that finds the lease free claims it and resumes from the handoff at its state path. That handoff must be at most `--standby-max-handoff-age` seconds old. On a Kubernetes Lease, suppose neither router holds a handoff that fresh, as after both stopped for longer. The first router that finds the lease absent, or expired for longer than `--standby-max-handoff-age`, claims it as a [cold start](../cli/Serve.md#standby-takeover-and-lease-fencing). The other router then shadows the new holder. HAProxy holds new requests until the holder is ready. When a SIGKILL stopped the old holder, the new holder is ready only after the lease expires.

## Monitoring the router pair

To scrape both routers and discover the engines through the load balancer, start the monitoring stack as in [Monitoring a router pair](../observability/01-Start-and-Verify.md#monitoring-a-router-pair).

On the dashboard, **Router roles** shows which router holds the lease, and a marker on every chart shows each takeover. [Selectors](../observability/05-Dashboard.md#selectors) lists the panels that read the active router and the panels that add both routers.
