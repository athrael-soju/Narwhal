---
description: Start the Narwhal router and validate fleet capacity through the private path.
---

# Serve and measure

The last gate starts the routers, the load balancer and the monitoring stack. With `--trial` it also runs the capacity trial:

| Stage | Runs | Evidence in its attempt |
| --- | --- | --- |
| `witness-start` | Once per run, after `images`, on fleets with a standby router | `witness.json`. The witness's log stays on its host |
| `router-start` | Once for each router host, the primary first, after `preflight` and `witness-start` | `router.json`, `overhead.json` and `router/`. The router's log and journal stay on its host |
| `load-balancer` | Once per run, after `router-start`, on fleets with a standby router | `haproxy.cfg` and `router/` |
| `monitoring` | Once per run, after `load-balancer` | The monitoring containers' identities in the run record |
| `trial` | Once per run, after `monitoring`, with `--trial` | The files under [Running the initial capacity trial](#running-the-initial-capacity-trial) |

The pair's inputs are in [Deployment inputs](../configuration/04-Deployment-Inputs.md#router-pair). Only the monitoring stack has a command of its own. To run any other stage, use `narwhal deploy run --until <stage>` once the stages before it hold.

A router pair elects its primary through a [witness](../operate/01-Start-Routers.md#electing-the-primary-through-a-witness). `narwhal deploy init --router-pair` puts the standby on the second host, and HAProxy and the witness on the third. The routers then survive the loss of either router host, and the fleet keeps serving while two engines remain. The loss of the third host stops HAProxy and the witness. `init` writes the host losses the fleet survives into the fleet file, and `narwhal deploy plan` names the layout and the host losses that the routers survive.

A fleet without `spec.ssh.standby` runs one router with no router failover, which is the default that `init` writes. `witness-start` and `load-balancer` do not run. `router-start` starts the router at `spec.ssh.router.url` without `--standby-of`, `--lease-url` or `--first-start-primary`. It waits for the router to control the fleet and measures its overhead as described below. Monitoring scrapes that router and reads its targets from it.

To add a pair to a fleet that serves with one router, add `spec.ssh.standby` and `spec.ssh.loadBalancer` to the fleet file, with any new host in `spec.ssh.hosts`, and run `narwhal deploy run`. The engines keep running: the run repeats `discover`, the role files, `fleet-limits` and the stages that check or start the routers, the load balancer, the witness and monitoring.

When the fleet file moves the witness, the load balancer or a router to another host, the next `run` stops it on the earlier host before it starts it on the new one. A router whose host leaves the pair, and the load balancer and witness of a pair that the fleet file drops, stop when the primary's `router-start` runs, and the run record drops their stages. `status`, `down` and later runs leave them out. `run` reaches only the hosts in `spec.ssh.hosts`, so move a role and run before you remove its earlier host from the list. The run record keeps a host's ID and not its SSH destination, so no command reaches a host that the list no longer names. For each process the run started there, `plan` and `run` print a `Note:` with the command that stops it on that host, such as `docker stop narwhal-<run-id>-witness && docker rm narwhal-<run-id>-witness`.

## Starting the lease witness

`witness-start` starts [`narwhal-witness`](../cli/Witness.md) as the container `narwhal-<run-id>-witness`, which Docker restarts on failure. It starts on `spec.ssh.lease.witnessHost`, or on the load balancer's host when that field is unset. The container runs from the deployment directory with the witness's role environment, which holds only `NARWHAL_ROUTER_TOKEN`:

```bash
narwhal-witness --state <deployment directory>/witness/lease.json \
  --host <witness address> --port 8470
```

The witness address is the address of a router or the load balancer on the same host, as `spec.ssh.router.url`, `spec.ssh.standby.url` or `spec.ssh.loadBalancer.url` give it. If none is on that host, it is the host part of the host's SSH destination. The state file sits in the deployment directory, outside the run. A restarted witness and a later `run` of the same run directory therefore keep the lease and its epoch. A new run directory installs a new deployment directory. Its witness starts at epoch 0 and waits out its start hold.

The witness must answer `/health` on its host within 60 seconds. Each router host then reads `GET /lease` with a request that it signs with the token from its role environment. The stage fails and names the host when a host cannot read it. Open port 8470 on the witness host to both router hosts and to no other host.

A witness that starts without its state file, as on its first start, grants no lease for its `--max-ttl`, 30 seconds. `router-start` waits for that time before it starts the primary, and `plan` prints the wait.

A witness that Docker restarted, or that you restarted with `docker restart`, keeps running. Once it answers `/health`, the next `run` or `status` records its new identity, and `witness-start` does not run again. When the stage does run again, as after a new package, it prepares the new container first. It then stops the old witness and starts the new one in one command on the host. The witness is down only while it stops and starts, which is well inside the primary's lease deadline. It keeps the lease in its state file, so the primary renews the lease and keeps serving.

## Starting the router pair

`router-start` runs for the primary first, then for the standby. Each router runs as a container that Docker restarts on failure:

- The primary serves `spec.ssh.router.url` with `--standby-of` the standby and [`--first-start-primary`](../cli/Serve.md#standby-takeover-and-lease-fencing). It claims the lease when no router ever held it, or when the lease expired more than 30 seconds ago. That time is the standby's `--standby-max-handoff-age`, so no standby can take the lease over. Otherwise the primary starts as the standby of its peer.
    - When the lease expired more recently, as when the pair stopped moments before, the stage waits until no standby can take it over. It then starts the primary.
    - When the lease holder is this host's router from an earlier attempt of the stage, the stage stops that router first. An example is a router that claimed the lease and then failed its overhead check. The stage then waits as above, from the lease's expiry. Otherwise the new primary would start as the standby of the router that it replaces, and no router would hold the lease.
- The standby serves `spec.ssh.standby.url` with `--standby-of` the primary.

The running standby can watch a lease other than the run's, as after a change of the witness. The stage then stops the standby before the primary starts. Otherwise the standby could take over the old lease when it expires and serve beside the new primary. The standby's own `router-start` starts it again on the run's lease. Until then the pair serves through the primary alone.

The stage never removes the lease. Before the start, it reads the lease's holder and expiry from the witness on the router's host and keeps them in `router.json`. The container `narwhal-<run-id>-router` runs from the deployment directory with the router's role environment:

```bash
narwhal-serve --fleet <fleet-limits attempt>/fleet.json --host <host> --port <port> \
  --journal <attempt>/journal.jsonl --lease-url http://<witness address>:8470 \
  --router-id <host-id> --standby-of <other router's URL> \
  --deployment-status runs/deployment/deployment-status.json
```

The primary also gets `--first-start-primary`. A single router runs without the lease and `--standby-of` options. Each router must pass `/health` within 60 seconds. The stage then waits up to 180 seconds for one router of the pair to control the fleet. It keeps that router's health, readiness, state, metrics and lifecycle responses and one completion under `router/`. `docker logs narwhal-<run-id>-router` shows the router's output. The request journal goes to `journal.jsonl` in the stage's attempt directory on the router's host. Docker restarts the container when its process fails. The next `run` or `status` checks the router's health before it records the new identity. A stopping router finishes its requests in flight for up to `spec.serving.gracefulTimeoutS`, 30 seconds by default. The container's stop timeout is that timeout plus 10 seconds, after which Docker sends SIGKILL.

Every `router-start` then measures the router overhead under load on the router that controls the fleet. This includes a readmission and a primary that rejoins as the standby.

The stage first sends 16 warm-up completions, 8 at a time, and does not measure them. It then measures five rounds. Each round sends 64 completions, 8 at a time, and reads the router's `/metrics` before and after. Consider the completions of a round that reached a first token. Their overhead per completion is the router's time to first token, less two times. One is the time in the prefill legs. The other is the time in the admission and prefill seat queues:

```text
overhead = (Δ narwhal_ttft_seconds_sum
            − Δ narwhal_upstream_seconds_total{phase="prefill"}
            − Δ narwhal_queue_wait_seconds_sum{stage="admission"}
            − Δ narwhal_queue_wait_seconds_sum{stage="prefill"})
           / Δ narwhal_ttft_seconds_count
```

The stage judges the median of the five rounds. One noisy round does not fail the deploy, but an overhead above the budget in three rounds does. A round in which a counter decreased, or in which the router counted fewer first tokens than the completions that succeeded, measured a restarted router. The stage discards that round and measures again. The stage fails in three cases: after three discarded rounds, when a completion fails, and when the median exceeds `spec.slo.routerOverheadS`. That field is the `slo.router_overhead_s` that preflight's [`slo` gate](../cli/Check.md#the-slo-gate) budgets. The failure message and the `router-start` line name each round's overhead. `overhead.json` keeps the warm-up statuses, the terms of every round and the median.

When an engine restarts and the routers run on an unchanged fleet, the router that holds the lease readmits the engine. Its standby follows through state handoffs.

A router's container can run with router pair settings that differ from the fleet file's, such as another URL, standby URL or witness URL. The stage then restarts the router. The primary's host goes first. Its router drains and starts on the new settings. It must answer `/health` and pass the overhead check. The standby's host then does the same.

## Starting the load balancer

The `load-balancer` stage renders [`deploy/ha/haproxy.cfg`](https://github.com/athrael-soju/Narwhal/blob/main/deploy/ha/haproxy.cfg), which the wheel carries. It sets `bind` to the `spec.ssh.loadBalancer.url` address and sets the two `server` lines to the routers' origins. On the load balancer's host, the stage checks the file with `haproxy -c`. It then starts the release's HAProxy as the container `narwhal-<run-id>-load-balancer`, using the image ID that the `images` stage checked and `--pull never`. The container uses host networking and Docker's `on-failure` restart policy. HAProxy reads the file from the attempt directory as the deployment user.

The stage passes when `/ready` answers HTTP 200 through HAProxy within 180 seconds. It keeps `haproxy.cfg` and the health, readiness and completion responses through HAProxy under `router/`. These are the routes that HAProxy forwards. A container that fails to start keeps its last 200 log lines in `haproxy.log` in the attempt directory on its host. A running container's logs are in `docker logs narwhal-<run-id>-load-balancer`. The stage removes a container that starts but does not answer `/ready` within 180 seconds, and keeps no logs for it. Clients and the capacity trial use `spec.ssh.loadBalancer.url`.

## Starting the monitoring stack

The `monitoring` stage starts the [monitoring stack](../observability/01-Start-and-Verify.md) on the primary router's host. It runs from the `narwhal-host` image, in the deployment directory. To start the stack alone, run the same command in the router's [role shell](02-Install.md#opening-a-role-shell):

```bash
python -m narwhal.observability.stack.start.cli \
  --router-url "$NARWHAL_ROUTER_URL" --router-url <spec.ssh.standby.url> \
  --targets-url <spec.ssh.loadBalancer.url> \
  --sidecar-url http://<engine-1 sidecar host>:<port> --sidecar-url http://<engine-2 sidecar host>:<port>
```

On a fleet with one router, leave out the standby's `--router-url` and `--targets-url`. The stage runs the command with the fleet name, the Alertmanager and the listen addresses of `spec.ssh.monitoring` in its environment. Each listen address takes its default when the fleet sets none. A changed setting reruns `monitoring` and `roles`, which writes the setting to the router role files.

Prometheus scrapes each router and each engine's attestation sidecar. It reads the engine targets through the load balancer, or from the router on a fleet with one router. Every series carries the `fleet` label. Prometheus sends alerts to the Alertmanager when you set `spec.ssh.monitoring.alertmanagerUrl`. Without it, alerts show only on the Prometheus alerts page. Prometheus runs on the primary router's host, so route `NarwhalWatchdog` to a dead man's switch that pages while that host is down, as in [Monitor](../operate/02-Monitor.md).

After every run, the command uploads the [deployment status](../telemetry/06-Deployment-Runs.md#deployment-status) to both router hosts, and the dashboard's [Deployment row](../observability/05-Dashboard.md#deployment) shows it. The stage prints the command's `<service> ready at <URL> (<container ID>, <image>)` lines and records each container of the Compose project `narwhal-observability-<spec.ssh.monitoring.fleetName>`. Docker Compose runs each container with the `always` restart policy. When a container stops or you replace it, the next run starts the stack again. The stack's state is in `runs/observability/` in the deployment directory. That directory also holds Grafana's admin password in `grafana-admin-password`, as [Access](../observability/02-Access.md) describes. Each service's output is in `docker logs` of its container.

A stack that you start by hand is not in the run record, so `down` leaves it running. The exception is a run that reached its `monitoring` stage. In that case `down` removes the monitoring containers that run from the deployment directory. To stop the stack on its host, run `docker compose -p narwhal-observability-<fleet name> stop`. To remove its containers, run `docker compose -p narwhal-observability-<fleet name> rm -f`. Both commands keep the volumes, as `down` does.

## Tunnelling router, Prometheus, and Grafana to the workstation

The router and HAProxy listen on the addresses in `spec.ssh.router.url` and `spec.ssh.loadBalancer.url`. Prometheus and Grafana listen on `127.0.0.1` of the primary router's host. A tunnel forwards to one remote address, so open one tunnel for each address, each in its own terminal:

```bash
narwhal deploy tunnel --forward 19090:9090 --forward 13000:3000
narwhal deploy tunnel --remote-address <router host address> --forward 18000:8000 --forward 18080:8080
```

Each tunnel reaches the primary router's host, as the run's record names it. Replace the remote ports with the listen ports of the router, the load balancer and the monitoring stack. On a fleet with one router, leave out `18080:8080`. Ctrl+C, SIGTERM or SIGHUP closes a tunnel and its forwards. From another workstation shell, run:

```bash
curl -fsS http://127.0.0.1:18000/health
curl -fsS http://127.0.0.1:18000/ready
curl -fsSG http://127.0.0.1:19090/api/v1/query \
  --data-urlencode 'query=up{job=~"narwhal-router|engines"}' | python3 -m json.tool
```

Open Grafana at `http://127.0.0.1:13000/d/narwhal-router/narwhal-orchestrator`. To run a load client by hand, as the [measurement pages](../Measure.md) do, point it at `http://127.0.0.1:18000`. That is the primary router's own address, and its drain reads of `/narwhal/state` work only while it holds the lease. To offer the load through the load balancer at `http://127.0.0.1:18080`, give the client `--state-base` with the address of the router that holds the lease.

The tunnel listens on workstation loopback ports and forwards them to `--remote-address` on the router's host, `127.0.0.1` by default. It verifies the router against its key in the `spec.ssh.knownHosts` file and authenticates with the router role's configured password, key or agent. It logs to `runs/access-<id>/`. Latency through the tunnel includes the SSH network and encryption overhead.

### Troubleshooting the tunnel

If a workstation port is already in use, the tunnel prints `bind [127.0.0.1]:<port>: Address already in use` and exits without holding any of its forwards. Pick another local port in `--forward` and match the client URL to it.

If a forwarded request fails after SSH connects, check that the tunnel's `--remote-address` is the address that the service listens on. Then inspect the listener on the router's host.

## Running the initial capacity trial

`narwhal deploy run --trial <workload>` runs the capacity trial after the monitoring stack, as the `trial` stage. `<workload>` is a trial file that holds the [synthetic load trial](../measure/03-Load-Trial.md)'s workload, its offered rates and the thresholds each rate must meet:

```bash
narwhal deploy run --trial config/capacity-trial.json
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

`plan` and `run` read the file once and name every problem in it before they reach a host. The run's `trial` input is the SHA-256 of the bytes they read, which the run record keeps keyed under `run.salt`. The stage runs the trial that those bytes hold, so an edit to the file after `run` starts changes neither the input nor the trial. `plan` and `run` also refuse `--trial` while an engine's inputs leave prefix caching on. Set `NARWHAL_PREFIX_CACHING=false` before discovery, as in [Preparing, checking, and starting each engine](03-Validate-Engines.md#preparing-checking-and-starting-each-engine). Unset any `NARWHAL_NODE_<n>_PREFIX_CACHING` that turns it on again.

The load client runs on the workstation, from its own Narwhal. While the stage runs, SSH forwards reach three targets. They are the load balancer (or the router, on a fleet with one router), each router, and Prometheus on the primary router's host. Each forward listens on a Unix socket in a directory that only your user can open. The stage removes the directory when it ends. The stage fails when a forward's `ssh` exits. The stage runs these steps:

1. Refuses to run in either of these cases:
    - An engine's `checked.json` shows `prefix_caching` other than `false`.
    - The workload leaves an engine's profiled domain. That means a prompt outside the profile's `prefill_min_tokens` to `prefill_max_tokens`, an output outside `decode_min_output_tokens` to `decode_max_output_tokens`, or one request with tokens above `decode_max_kv_tokens`.
2. Prepares the workload from the router's served model with `load_trial prepare`.
3. Offers each rate in order with `load_trial run`, against the file's thresholds. The command first waits for a drained router. The load balancer forwards only the serving routes. On a pair, the client therefore reads the drain state from `/narwhal/state` of the router that controls the fleet, through that router's forward. It offers the load through the load balancer.

    Before and after each rate, the client reads each router's `/narwhal/state` and `/metrics`. A standby also answers the `/narwhal/state` read, which is diagnostic. The client [reconciles](../measure/04-Reconcile-and-Accept.md) every offer with the routers' journals and counters. The state reads also name the router that controls the fleet, with its lease epoch and holder.

    A rate fails in any of these cases:
    - The client missed its schedule.
    - Fewer offers than `attainment` met both limits.
    - An offer, a journal row or a counter disagrees.
    - No single router reported control before or after the rate.
    - Control moved or the lease epoch changed during the rate, as in a failover.
4. Checks these series in Prometheus. Each query uses the scope `spec.ssh.monitoring.fleetName`. Its window runs from 15 seconds before the stage prepared the workload to the time of the query.

    The window never starts before Prometheus scraped every target once, 10 seconds after Prometheus started. The stage reads that time from Prometheus's runtime information. When `monitoring` started Prometheus moments before, the stage waits for those first scrapes before it prepares the workload. A Prometheus that starts again during the trial fails the stage.

    A series must hold a sample for every 5-second scrape of the window, less one, so a series that stopped partway fails. The `role` and `pool-load` checks read only the controlling router. That is the router whose `narwhal_router_role{role="active"}` was 1 at every scrape of the window:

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

The trial passes when every rate, every series and the KV ring pass. Any other request to the routers during the trial breaks the reconciliation, so keep other clients off the fleet. With `--format json`, the result's `data.trial` holds the trial result.

The stage keeps its evidence in `stages/trial/attempt-<n>/` of the run directory:

| Path | Contents |
| --- | --- |
| `trial.json` | The trial file, as `run` read it |
| `prefix-caching.json` | Each engine's `prefix_caching` from its `checked.json` |
| `workload/` | The prepared `workload.json`, `seed-response.json` and `manifest.json` |
| `rate-<rate>/` | The [client's records](../measure/04-Reconcile-and-Accept.md) of the rate, with `samples.json`, the router reads before and after it, `journal-rows.json`, the routers' journal rows of its offers, and `reconcile.json` |
| `series.json` | Each series query, the samples Prometheus returned and its verdict |
| `host/ring.json` | The KV ring's command result |
| `trial-result.json` | Each rate's counts, attainment and verdicts, and the router that held control before and after it. Also each series verdict, the ring, and the failure of a failed trial |
| `workload.log`, `rate-<rate>.log`, `logs/` | The load client's output and the SSH logs |

A failed check fails the stage's gate. Fix the cause and run `run --trial` again. The stage skips a trial that passed while its file and the inputs that the [rerun table](../Deploy.md#rerunning-after-a-change) names for `trial` stay the same. To repeat the trial, change the file, for example with another `seed`.

After the trial, archive the run directory with the private deployment record. Keep the engines, attestation sidecars, routers and monitoring stack running until a planned drain or shutdown, as [Operating Narwhal](../Operate.md) describes.
