---
description: Start the Narwhal router and validate fleet capacity through the private path.
---

# Serve and measure

The last gate starts the routers, the load balancer and the monitoring stack, and with `--trial` runs the capacity trial:

| Stage | Runs | Evidence in its attempt |
| --- | --- | --- |
| `witness-start` | Once per run, after `images`, on router pairs that elect through a witness | `witness.json`; the witness's log stays on its host |
| `lease-check` | Once per run on the workstation, after `images`, on router pairs on a lease file | `lease-check.json` |
| `router-start` | Once for each router host, the primary first, after `preflight` and `witness-start` or `lease-check` | `router.json`, `overhead.json` and `router/`; the router's log and journal stay on its host |
| `load-balancer` | Once per run, after `router-start`, on fleets with a standby router | `haproxy.cfg` and `router/` |
| `monitoring` | Once per run, after `load-balancer` | The monitoring containers' identities in the run record |
| `trial` | Once per run, after `monitoring`, with `--trial` | The files under [Running the initial capacity trial](#running-the-initial-capacity-trial) |

The pair's inputs are in [Deployment inputs](../configuration/04-Deployment-Inputs.md#router-pair). None of these stages has a command of its own besides the monitoring stack's: `narwhal deploy run --until <stage>` runs one once the stages before it hold.

A router pair elects its primary through a [witness](../operate/01-Start-Routers.md#electing-the-primary-through-a-witness) unless `spec.ssh.lease` says `kind: file` or gives a `path`, when it uses a [lease file](../operate/01-Start-Routers.md#electing-the-primary-through-a-lease-file). `narwhal deploy plan` names the layout and which host's loss it survives.

A fleet without `spec.ssh.standby` runs one router instead, with no router failover. `witness-start`, `lease-check` and `load-balancer` do not run. `router-start` starts the router at `spec.ssh.router.url` without `--standby-of`, `--lease-path` or `--first-start-primary`, waits for it to control the fleet and measures its overhead as below. Monitoring scrapes that router and reads its targets from it.

## Starting the lease witness

`witness-start` starts [`narwhal-witness`](../cli/Witness.md) on `spec.ssh.lease.witnessHost`, or on the load balancer's host when that is unset, as the container `narwhal-<run-id>-witness`, which Docker restarts on failure. It runs from the deployment directory with the witness's role environment, which holds only `NARWHAL_ROUTER_TOKEN`:

```bash
narwhal-witness --state <deployment directory>/witness/lease.json \
  --host <witness address> --port 8470
```

The witness address is that of a router or the load balancer on the same host, as `spec.ssh.router.url`, `spec.ssh.standby.url` or `spec.ssh.loadBalancer.url` give it, else the host part of the host's SSH destination. The state file sits in the deployment directory, outside the run, so a restarted witness and a later `run` of the same run directory keep the lease and its epoch. A new run directory installs a new deployment directory, whose witness starts at epoch 0 and waits out its start hold.

The witness must answer `/health` on its host within 60 seconds. Each router host then reads `GET /lease` with a request it signs with the token from its role environment, and the stage fails, naming the host, when one cannot. Open port 8470 on the witness host to both router hosts and to nothing else.

A witness that starts without its state file, as on its first start, grants no lease for its `--max-ttl`, 30 seconds. `router-start` waits that out before it starts the primary, and `plan` prints the wait.

A witness that Docker restarted, or that you restarted with `docker restart`, keeps running: once it answers `/health`, the next `run` or `status` records its new identity, and `witness-start` does not run again. When the stage does run again, as after a new package, it prepares the new container first and then stops the old witness and starts the new one in one command on the host. The witness is down only while it stops and starts, well inside the primary's lease deadline, and it keeps the lease in its state file, so the primary renews it and keeps serving.

## Checking the shared lease path

Both routers hold one lease at `spec.ssh.lease.path`, so both router hosts must mount that file's directory at the same path, with POSIX `flock`, coherent reads and atomic rename. The `lease-check` stage proves this with the router's own lease code before either router starts. On a probe lease beside the pair's lease:

1. The primary router's host claims the lease.
2. The standby router's host reads that claim, and its own claim is refused.
3. While the primary's host holds the lease lock, `flock` on the standby's host reports it held.
4. Once the lease expires, the standby's host claims it, and the primary's host reads the new claim.
5. The primary's host leaves the lease witness, `.narwhal-lease-witness`, in the lease directory, and the standby's host reads it.
6. The stage reads the lease directory's mount on each host from `/proc/self/mountinfo`, records its file system type and options, and fails on a mount whose options break the lease, as [Mount options for the lease](#mount-options-for-the-lease) lists, or when the two hosts mount different file system types.
7. The stage reads each host's clock several times over SSH and fails when the hosts' clocks may differ by more than 1 second, the `--lease-safety-margin` the routers reserve for skew. A lease's expiry is a wall-clock time that the other host compares with its own clock.

A failed step names the host, what it read and what it expected, and the stage removes the probe files. The witness stays. The stage keeps each step's output, the mounts and the measured skew in `lease-check.json`. Fix the mount or the clocks on both hosts, then rerun `narwhal deploy run`.

### Mount options for the lease

On NFS, mount the lease directory on both router hosts with these options:

- Close-to-open consistency, the default. With `nocto`, an open of the lease can read what this host cached rather than what the other host wrote.
- `local_lock=none`, the default, and not `nolock`. Otherwise `flock` stays on each host and the two hosts' locks do not exclude each other.
- `actimeo=1` or `noac`. The client may cache the lease's attributes for no longer than the 1 second the routers reserve with `--lease-safety-margin`. Without `actimeo`, Linux caches them for up to 60 seconds.

For example, in `/etc/fstab`:

```text
nfs-server:/export/narwhal  /srv/shared  nfs4  rw,hard,actimeo=1  0  0
```

Then, as root on both router hosts, create the mount point and mount it:

```bash
mkdir -p /srv/shared
mount /srv/shared
```

Create the lease directory once, on the shared storage, owned by the SSH user. For a `spec.ssh.lease.path` of `/srv/shared/narwhal/router.lease`, as that user on one router host:

```bash
mkdir -p /srv/shared/narwhal
```

The stage names each offending option and its fix. Other file systems pass this check, and the lease checks above still test them.

## Starting the router pair

`router-start` runs for the primary first, then for the standby. With a lease file, before either starts, the stage checks on that router's host that the lease directory holds the `.narwhal-lease-witness` file and has the file system type that `lease-check` recorded, so a host that rebooted without the shared mount starts no router. It also checks the mount's options again, since a remount may have changed them. Each router runs as a container that Docker restarts on failure:

- The primary serves `spec.ssh.router.url` with `--standby-of` the standby and [`--first-start-primary`](../cli/Serve.md#standby-takeover-and-lease-fencing). It claims the lease when no lease file exists, or when the lease expired more than 30 seconds ago, the standby's `--standby-max-handoff-age`, so no standby can still take it over. Otherwise it starts as the standby of its peer. When the lease expired more recently, as when the pair stopped moments before, the stage waits until no standby can take it over before it starts the primary. When the lease's holder is this host's router from an earlier attempt of the stage, such as one that claimed the lease and then failed its overhead check, the stage stops that router first and waits the same way, from the lease's expiry. Otherwise the new primary would start as the standby of a router it then replaces, and no router would hold the lease.
- The standby serves `spec.ssh.standby.url` with `--standby-of` the primary.

When the running standby watches another lease than the run's, after a change of the lease kind, path or witness, the stage stops it before the primary starts. Otherwise the standby could take over the old lease as it ages out and serve beside the new primary. The standby's own `router-start` starts it again on the run's lease, so the pair serves through the primary alone until then.

The stage never removes the lease. It reads the lease's holder and expiry on the router's host before the start and keeps them in `router.json`. The container `narwhal-<run-id>-router` runs, from the deployment directory with the router's role environment:

```bash
narwhal-serve --fleet <fleet-limits attempt>/fleet.json --host <host> --port <port> \
  --journal <attempt>/journal.jsonl --lease-path <spec.ssh.lease.path> \
  --lease-witness <lease directory>/.narwhal-lease-witness --router-id <host-id> \
  --standby-of <other router's URL> --deployment-status runs/deployment/deployment-status.json
```

with `--first-start-primary` added for the primary. With a witness, `--lease-url http://<witness address>:8470` takes the place of `--lease-path` and `--lease-witness`. A single router runs without the lease and `--standby-of` options. Each router must pass `/health` within 60 seconds. The stage then waits up to 180 seconds for one router of the pair to control the fleet, and keeps that router's health, readiness, state, metrics and lifecycle responses and one completion under `router/`. `docker logs narwhal-<run-id>-router` reads the router's output, and its request journal goes to `journal.jsonl` in the stage's attempt directory on its host. Docker restarts the container when its process fails, and the next `run` or `status` checks the router's health before it records the new identity. A stopping router finishes its requests in flight for up to `spec.serving.gracefulTimeoutS`, 30 seconds by default, so the container's stop timeout is that timeout plus 10 seconds, after which Docker sends SIGKILL.

Every `router-start`, including a readmission and a primary that rejoins as the standby, then measures the router overhead under load on the router that controls the fleet. It first sends 16 warm-up completions, 8 at a time, which it does not measure. It then measures five rounds. Each round sends 64 completions, 8 at a time, and reads that router's `/metrics` before and after. Over the completions that reached a first token in a round, the overhead is the router's time to first token less the time in the prefill legs and in the admission and prefill seat queues, per completion:

```text
overhead = (Δ narwhal_ttft_seconds_sum
            − Δ narwhal_upstream_seconds_total{phase="prefill"}
            − Δ narwhal_queue_wait_seconds_sum{stage="admission"}
            − Δ narwhal_queue_wait_seconds_sum{stage="prefill"})
           / Δ narwhal_ttft_seconds_count
```

The stage judges the median of the five rounds, so one noisy round does not fail the deploy, while an overhead above the budget in three rounds does. A round in which a counter went back, or in which the router counted fewer first tokens than the completions that succeeded, measured a restarted router, so the stage discards it and measures again. The stage fails after three discarded rounds, when a completion fails, or when the median exceeds `spec.slo.routerOverheadS`, the `slo.router_overhead_s` that preflight's [`slo` gate](../cli/Check.md#the-slo-gate) budgets. Its message and `router-start` line name each round's overhead, and `overhead.json` keeps the warm-up statuses, the terms of every round and the median.

When an engine restarts and the routers still run on an unchanged fleet, the router that holds the lease readmits the engine, and its standby follows through state handoffs.

A router whose container runs with other router pair settings than the fleet file's, such as another URL, standby, lease path, lease kind or witness URL, starts again instead. The primary's host goes first: its router drains, starts on the new settings and must answer `/health` and pass the overhead check before the standby's host does the same.

## Starting the load balancer

The `load-balancer` stage renders [`deploy/ha/haproxy.cfg`](https://github.com/athrael-soju/Narwhal/blob/main/deploy/ha/haproxy.cfg), which the wheel carries, with `bind` set to the `spec.ssh.loadBalancer.url` address and the two `server` lines set to the routers' origins. On the load balancer's host, it checks the file with `haproxy -c`, then starts the release's HAProxy, by the image ID the `images` stage checked and with `--pull never`, as the container `narwhal-<run-id>-load-balancer`, with host networking and Docker's `on-failure` restart policy. HAProxy reads the file from the attempt directory as the deployment user.

The stage passes when `/ready` answers HTTP 200 through HAProxy within 180 seconds. It keeps `haproxy.cfg` and the health, readiness and completion responses through HAProxy under `router/`, the routes HAProxy forwards. A container that fails to start keeps its last 200 log lines in `haproxy.log` in the attempt directory on its host, and a running container's logs are in `docker logs narwhal-<run-id>-load-balancer`. A container that starts but does not answer `/ready` within 180 seconds is removed without keeping its logs. Clients and the capacity trial use `spec.ssh.loadBalancer.url`.

## Starting the monitoring stack

The `monitoring` stage starts the [monitoring stack](../observability/01-Start-and-Verify.md) on the primary router's host from the `narwhal-host` image, in the deployment directory. The same command, run in the router's [role shell](02-Install.md#opening-a-role-shell), starts it alone:

```bash
python -m narwhal.observability.stack.start.cli \
  --router-url "$NARWHAL_ROUTER_URL" --router-url <spec.ssh.standby.url> \
  --targets-url <spec.ssh.loadBalancer.url> \
  --sidecar-url http://<engine-1 sidecar host>:<port> --sidecar-url http://<engine-2 sidecar host>:<port>
```

On a fleet with one router, leave out the standby's `--router-url` and `--targets-url`. The stage runs it with the fleet name, the Alertmanager and the listen addresses of `spec.ssh.monitoring` in its environment. Prometheus scrapes each router and each engine's attestation sidecar, and reads the engine targets through the load balancer, or from the router on a fleet with one router. Every series carries the `fleet` label. Prometheus sends alerts to the Alertmanager when `spec.ssh.monitoring.alertmanagerUrl` is set; without one, they show only on the Prometheus alerts page. Prometheus runs on the primary router's host, so route `NarwhalWatchdog` to a dead man's switch that pages while that host is down, as in [Monitor](../operate/02-Monitor.md). After every run, the command uploads the [deployment status](../telemetry/06-Deployment-Runs.md#deployment-status) to both router hosts, and the dashboard's [Deployment row](../observability/05-Dashboard.md#deployment) shows it. The stage prints the command's `<service> ready at <URL> (<container ID>, <image>)` lines and records each container of the Compose project `narwhal-observability-<spec.ssh.monitoring.fleetName>`. Docker Compose runs each container with the `always` restart policy. When a container stops or is replaced, the next run starts the stack again. The stack's state is `runs/observability/` in the deployment directory, which also holds Grafana's admin password in `grafana-admin-password`, as [Access](../observability/02-Access.md) describes. Each service's output is in `docker logs` of its container.

A stack you start by hand is not in the run record, so `down` leaves it running. Stop it on its host with `docker compose -p narwhal-observability-<fleet name> stop`, and remove its containers with `docker compose -p narwhal-observability-<fleet name> rm -f`. Both keep the volumes, as `down` does.

## Tunnelling router, Prometheus, and Grafana to the workstation

The router and HAProxy listen on the addresses in `spec.ssh.router.url` and `spec.ssh.loadBalancer.url`, and Prometheus and Grafana on `127.0.0.1` of the primary router's host. A tunnel forwards to one remote address, so open one for each, each in its own terminal:

```bash
H=runs/deploy/first-deploy/stages/discover/attempt-<n>/config/hosts.local.json
narwhal deploy tunnel --fleet config/fleet.yaml --hosts "$H" --forward 19090:9090 --forward 13000:3000
narwhal deploy tunnel --fleet config/fleet.yaml --hosts "$H" --remote-address <router host address> \
  --forward 18000:8000 --forward 18080:8080
```

`--hosts` names `config/hosts.local.json` in the attempt directory of the run's last passed `discover`. `narwhal deploy status` prints that attempt and directory in the line `discover: passed, attempt <n>, <directory>`. Replace the remote ports with the router's, the load balancer's and the monitoring stack's listen ports, and leave out `18080:8080` on a fleet with one router. Ctrl+C, SIGTERM or SIGHUP closes a tunnel and its forwards. From another workstation shell:

```bash
curl -fsS http://127.0.0.1:18000/health
curl -fsS http://127.0.0.1:18000/ready
curl -fsSG http://127.0.0.1:19090/api/v1/query \
  --data-urlencode 'query=up{job=~"narwhal-router|engines"}' | python3 -m json.tool
```

Open Grafana at `http://127.0.0.1:13000/d/narwhal-router/narwhal-orchestrator`. To run a load client by hand, as the [measurement pages](../Measure.md) do, point it at `http://127.0.0.1:18000`. That is the primary router's own address, and its drain reads of `/narwhal/state` work only while it holds the lease. To offer the load through the load balancer at `http://127.0.0.1:18080` instead, give the client `--state-base` with the address of the router that holds the lease.

The tunnel listens on workstation loopback ports and forwards them to `--remote-address` on the router's host, `127.0.0.1` by default. It verifies the router against its key in the `spec.ssh.knownHosts` file, authenticates with the router role's configured password, key, or agent, and logs to `runs/access-<id>/`. Latency through the tunnel includes SSH network and encryption overhead.

### Troubleshooting the tunnel

If a workstation port is already in use, the tunnel prints `bind [127.0.0.1]:<port>: Address already in use` and exits without holding any of its forwards. Pick another local port in `--forward` and match the client URL to it.

If a forwarded request fails after SSH connects, check that the tunnel's `--remote-address` is the address the service listens on, then inspect the listener on the router's host.

## Running the initial capacity trial

`narwhal deploy run --trial <workload>` runs the capacity trial after the monitoring stack, as the `trial` stage. `<workload>` is a trial file that holds the [synthetic load trial](../measure/03-Load-Trial.md)'s workload, its offered rates and the thresholds each rate must meet:

```bash
narwhal deploy run --fleet config/fleet.yaml --run runs/deploy/first-deploy --trial config/capacity-trial.json
```

```json
{
  "schema": "narwhal.capacity-trial",
  "schema_version": 1,
  "input_tokens": 8192,
  "output_tokens": 64,
  "seed": 1729,
  "requests": 200,
  "rates_rps": [0.5, 1],
  "ttft_s": 2.0,
  "tpot_s": 0.0333,
  "attainment": 0.95
}
```

| Field | Value |
| --- | --- |
| `schema`, `schema_version` | `narwhal.capacity-trial` and `1` |
| `input_tokens`, `output_tokens` | Prompt and output tokens of every request, integers of at least 1. Both must lie in every engine's profiled range. `narwhal deploy` profiles decode with `narwhal-profile`'s 64 decode tokens, so `output_tokens` can be at most 64 |
| `seed` | Seed of the synthetic prompts, an integer of at least 0 |
| `requests` | Requests offered at each rate, an integer of at least 1 |
| `rates_rps` | Offered rates in requests per second, in increasing order. The trial stops at the first rate that fails |
| `ttft_s`, `tpot_s` | The time to first token and time per output token that a request must meet, positive seconds |
| `attainment` | The fraction of offered requests that must meet both limits, above 0 and at most 1 |
| `max_inflight`, `max_lag_s`, `timeout_s` | Optional client limits: concurrent requests, default `64`, scheduling lag, default `0.05`, and the per-request and drain timeout, default `120` |

`plan` and `run` read the file once and name every problem in it before they reach a host. The run's `trial` input is the SHA-256 of those bytes, which the run record keeps keyed under `run.salt`, and the stage runs the trial they hold, so an edit to the file after `run` starts changes neither. They also refuse `--trial` while an engine's inputs leave prefix caching on: set `NARWHAL_PREFIX_CACHING=false` before discovery, as in [Preparing, checking, and starting each engine](03-Validate-Engines.md#preparing-checking-and-starting-each-engine), and unset any `NARWHAL_NODE_<n>_PREFIX_CACHING` that turns it on again.

The load client runs on the workstation, from its own Narwhal. For the length of the stage, SSH forwards reach the load balancer, or the router of a fleet with one router, each router, and Prometheus on the primary router's host. Each forward listens on a Unix socket in a directory that only your user can open, which the stage removes when it ends. The stage fails when a forward's `ssh` exits. The stage then:

1. Refuses to run when an engine's `checked.json` shows `prefix_caching` other than `false`, and when the workload leaves an engine's profiled domain: a prompt outside the profile's `prefill_min_tokens` to `prefill_max_tokens`, an output outside `decode_min_output_tokens` to `decode_max_output_tokens`, or one request's tokens above `decode_max_kv_tokens`.
2. Prepares the workload from the router's served model with `load_trial prepare`.
3. Offers each rate in order with `load_trial run`, which waits for a drained router first, against the file's thresholds. The load balancer forwards only the serving routes, so on a pair the client reads the drain state from `/narwhal/state` of the router that controls the fleet, through that router's forward, and offers the load through the load balancer. It reads each router's `/narwhal/state`, as a diagnostic read that a standby answers too, and `/metrics` before and after the rate and [reconciles](../measure/04-Reconcile-and-Accept.md) every offer with the routers' journals and counters. A rate fails when the client missed its schedule, when fewer offers than `attainment` met both limits, or when an offer, a journal row or a counter disagrees. The state reads also give the router that controls the fleet, with its lease epoch and holder. A rate fails as well when no single router reported control before or after it, or when control moved or the lease epoch changed during it, as in a failover.
4. Checks these series in Prometheus, each scoped to `spec.ssh.monitoring.fleetName` over a window from 15 seconds before the workload was prepared to the query. The window never starts before Prometheus has scraped every target once, 10 seconds after Prometheus started, as read from its runtime information: when `monitoring` started Prometheus moments before, the stage waits for those first scrapes before it prepares the workload, and a Prometheus that started again during the trial fails the stage. A series must hold a sample for every 5-second scrape of the window, less one, so a series that stopped partway fails. The `role` and `pool-load` checks read only the controlling router, the one whose `narwhal_router_role{role="active"}` was 1 at every scrape of the window:

    | Series | Passes when |
    | --- | --- |
    | `engine` | Every engine's scrape target was up at every scrape of the trial, and scraped throughout |
    | `request` | `narwhal_served_total` grew |
    | `token` | `narwhal_decode_tokens_observed_total` grew, and the engines computed prompt tokens and generated output tokens |
    | `role` | The controlling router reported every engine in a pool, as `narwhal_instance_role` shows, at every scrape. An engine that changed pool passes |
    | `pool-load` | The controlling router reported `narwhal_pool_load` for the prefill and the decode pool at every scrape. A pool whose engines run at their idle pace reports 0, which passes |

5. Runs the post-load KV ring on the primary router's host, with the fleet that `fleet-limits` wrote:

    ```bash
    narwhal-check --fleet <fleet-limits fleet> --ring --format json
    ```

The trial passes when every rate, every series and the KV ring pass. Every other request to the routers during the trial breaks the reconciliation, so keep other clients off the fleet. With `--format json`, the result's `data.trial` holds the trial result.

The stage keeps its evidence in `stages/trial/attempt-<n>/` of the run directory:

| Path | Contents |
| --- | --- |
| `trial.json` | The trial file, as `run` read it |
| `prefix-caching.json` | Each engine's `prefix_caching` from its `checked.json` |
| `workload/` | The prepared `workload.json`, `seed-response.json` and `manifest.json` |
| `rate-<rate>/` | The [client's records](../measure/04-Reconcile-and-Accept.md) of the rate, with `samples.json`, the router reads before and after it, `journal-rows.json`, the routers' journal rows of its offers, and `reconcile.json` |
| `series.json` | Each series query, the samples Prometheus returned and its verdict |
| `host/ring.json` | The KV ring's command result |
| `trial-result.json` | Each rate's counts, attainment, verdicts and the router that held control before and after it, each series verdict, the ring, and the failure of a failed trial |
| `workload.log`, `rate-<rate>.log`, `logs/` | The load client's output and the SSH logs |

A failed check fails the stage's gate. Fix the cause and run `run --trial` again. A trial that passed is skipped while its file and the inputs that the [rerun table](../Deploy.md#rerunning-after-a-change) names for `trial` are unchanged, so give a changed file, such as another `seed`, to repeat it.

After the trial, archive the run directory with the private deployment record. Leave the engines, attestation sidecars, routers and monitoring stack running until a planned drain or shutdown in [Operating Narwhal](../Operate.md).
