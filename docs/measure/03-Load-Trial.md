---
description: Run a synthetic load trial at 0.5 and 1 request/s against a frozen Narwhal deployment.
---

# Synthetic load trial

`narwhal deploy run --trial` runs this trial as its [`trial` stage](../deploy/07-Serve-and-Measure.md#running-the-initial-capacity-trial), with the rates and thresholds of a trial file. This page describes the load client and how to run it by hand.

## Running the synthetic deployment trial

1. Send 200 requests with 8,192 input tokens and 128 output tokens at 0.5 request/s from the management workstation, through the [router tunnel](../deploy/07-Serve-and-Measure.md#tunnelling-router-prometheus-and-grafana-to-the-workstation).
2. Confirm that the 0.5 request/s rate passes.
3. Wait for the router to drain.
4. Send the same 200 requests at 1 request/s.

A rate passes when:

- the client schedule is valid
- at least 190 of 200 requests meet both limits:
    - time to first token (TTFT) at or below 2.0 s
    - time per output token (TPOT) at or below 0.0333 s

HTTP refusals, stream errors, timeouts, and scheduling misses count in the 200-offer denominator.

### Prerequisites

- The workload fits the accepted profile domain.
- The workload fits the engine context limit.
- All router traffic is trial traffic.
- Each engine is [launched](../deploy/03-Validate-Engines.md#preparing-checking-and-starting-each-engine) with `runtime.prefix_caching` set to `false`.
- `checked.json` shows `"prefix_caching": false`.

### Creating the trial directory and workload

```bash
make setup

export NARWHAL_TRIAL_URL=http://127.0.0.1:18000

umask 077
mkdir -p runs

TRIAL_DIR=$(mktemp -d "$PWD/runs/load-trial-XXXXXXXX")

.venv/bin/python -m narwhal.deployment.load_trial prepare \
  --base "$NARWHAL_TRIAL_URL" \
  --input-tokens 8192 \
  --output-tokens 128 \
  --seed 1729 \
  --out "$TRIAL_DIR/workload"
```

`prepare` writes `seed-response.json` and `workload.json` under `workload/`. The workload uses the single served model from the router's `/v1/models`. Its seed request is one unscored 32-token completion from a fixed public seed prompt.

Preparation fails when neither the seed request's prompt token IDs nor its 32 output token IDs include two distinct IDs.

Request parameters for both rates:

```text
temperature        = 0
add_special_tokens = false
min_tokens         = 128
max_tokens         = 128
ignore_eos         = true
```

Each run manifest records:

- workload digest
- helper digest
- source revision
- command
- Python version
- httpx version
- every command-line setting, including the client limits

The client limits concurrent requests with `--max-inflight` (default 64) and scheduling lag with `--max-lag` (default 0.05 s).

`--unix-socket <path>` sends every request through a Unix socket, such as an SSH forward's. `--base` then sets only the scheme, the `Host` header and the path, for example `--base http://localhost`.

`--state-socket <path>` sends the drain reads of `/narwhal/state` through another socket. Use it when `--unix-socket` reaches a load balancer that forwards only the serving routes. The other socket can be the forward of the router that controls the fleet.

`run` reads `/narwhal/state` before and after each rate. Only the router that holds the lease answers. A standby answers 503, and the load balancer of a router pair answers 404. The run then stops with `Router drain state error`.

When `--base` is the load balancer, or a router that may lose the lease during the trial, pass `--state-base` with the lease holder's own address. The lease holder is the router whose `/narwhal/lifecycle` reports `router.controls_fleet: true`. Through the [router tunnel](../deploy/07-Serve-and-Measure.md#tunnelling-router-prometheus-and-grafana-to-the-workstation), an example is `--base http://127.0.0.1:18080 --state-base http://127.0.0.1:18000`. Pass `--state-base` or `--state-socket`, not both. On SSH hosts, reach a router at its own address with `narwhal deploy tunnel --remote-address <router address> --forward <local port>:<router port>`, as [Tunnelling router, Prometheus, and Grafana](../deploy/07-Serve-and-Measure.md#tunnelling-router-prometheus-and-grafana-to-the-workstation) shows. On Kubernetes, the Lease `narwhal-router` names the holder in its `holderIdentity`, which starts with the pod name, `router-0` or `router-1`. A `kubectl port-forward` to a router pod fails, because routers listen on the pod address. Give `--state-base` the pod's address, `http://<pod IP>:8000`, from a process that reaches it, such as one run with `kubectl exec <pod> -c router`.

An offer over either limit becomes a terminal `client_schedule_miss` record with `client_schedule_valid: false` in the summary.

Check client CPU and scheduling lag before raising either limit.

## Measuring 0.5 request/s

Run the first rate:

```bash
.venv/bin/python -m narwhal.deployment.load_trial run \
  --base "$NARWHAL_TRIAL_URL" \
  --workload "$TRIAL_DIR/workload/workload.json" \
  --rate 0.5 \
  --requests 200 \
  --ttft 2 \
  --tpot 0.0333 \
  --attainment 0.95 \
  --out "$TRIAL_DIR/rate-0.5"
```

`load_trial run` exits with one of these codes:

| Exit  | Meaning                                                | Required action                                          |
| :---: | ------------------------------------------------------ | -------------------------------------------------------- |
| `0`   | Schedule validity and candidate attainment both passed | Drain the router                                         |
| `1`   | Blocking error                                         | Check the error and the run directory                    |
| `2`   | Candidate attainment or client scheduling missed       | Inspect `client_schedule_valid` in `summary.json`        |
| `130` | Interrupted run with partial artifacts                 | Keep the partial output and rerun into a new `--out` path |

After exit code `2`, a `client_schedule_valid` value of `true` means the rate missed the attainment target. Keep the result and stop.

A `client_schedule_valid` value of `false` means client scheduling missed:

1. Inspect `requests.jsonl`.
2. Correct client scheduling.
3. Repeat the rate.

## Measuring 1 request/s

The drain is complete when `/narwhal/state` reports zero for:

- the `inflight`, `queued`, `waiting_prefill`, and `waiting_decode` admission counts
- `serving.http_retained`
- resident prefill and decode work on every engine

A drain wait longer than `--timeout` (default 120 s) exits `1` with a drain-deadline error.

Run the second rate:

```bash
.venv/bin/python -m narwhal.deployment.load_trial run \
  --base "$NARWHAL_TRIAL_URL" \
  --workload "$TRIAL_DIR/workload/workload.json" \
  --rate 1 \
  --requests 200 \
  --ttft 2 \
  --tpot 0.0333 \
  --attainment 0.95 \
  --out "$TRIAL_DIR/rate-1"
```
