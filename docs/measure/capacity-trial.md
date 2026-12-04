---
description: Offer a synthetic workload to a fleet at fixed rates with deploy run --trial or the load trial module, and check each rate against latency thresholds.
---

# Running a capacity trial

A capacity trial offers a synthetic workload to a serving fleet at fixed request rates and passes a rate when enough of the offered requests meet both latency limits. `narwhal deploy run --trial` runs the trial as the last stage of an SSH deployment and checks the routers and the monitoring stack with it. `python -m narwhal.deployment.load_trial` runs the load client alone against any router.

For the trial file, the workload file and every result file, see [Capacity trial files](../reference/files/capacity-trial.md). For the options, see [`narwhal deploy`](../reference/cli/deploy.md) and [Module commands](../reference/cli/modules.md).

## Prerequisites

- A fleet that serves, with no other client traffic. The trial waits for an idle router before it offers load, and on SSH hosts it fails a rate when the routers served requests that the trial did not send.
- For `--trial`, a fleet on SSH hosts that `narwhal deploy run` deployed with its monitoring stack. See [Deploying to SSH hosts](../deploy/ssh.md).
- For `--trial`, engines that run with prefix caching off. Set the launch input `NARWHAL_PREFIX_CACHING` to `false` in `spec.engines.launch`, as in [Engine launch settings](../reference/configuration/engine-launch.md). `narwhal deploy run --trial` refuses to start while an engine has another value, and the stage fails when the runtime check of an engine shows prefix caching on.

## What passes

A request passes when it completes with a TTFT of at most `ttft_s` and a TPOT of at most `tpot_s`. A request with one output token has no TPOT and needs only the TTFT limit. A request that fails, or that the client does not send, does not pass.

A rate passes when the share of offered requests that pass is at least `attainment` and the client sent every request on schedule. With 200 requests and an attainment of 0.95, at least 190 requests must pass.

## Run the trial stage

### Write the trial file

The trial file is a `narwhal.capacity-trial` JSON document. It sets the prompt and output length of every request, the number of requests at each rate, the rates in increasing order and the thresholds:

```json
{
  "schema": "narwhal.capacity-trial",
  "schema_version": 1,
  "input_tokens": 4096,
  "output_tokens": 128,
  "seed": 1729,
  "requests": 200,
  "rates_rps": [0.5, 1, 2],
  "ttft_s": 2.0,
  "tpot_s": 0.0333,
  "attainment": 0.95
}
```

Choose `input_tokens` and `output_tokens` inside the range that the profiles cover. The stage fails before it offers load when a length is outside an engine's profiled range, or when one request has more tokens than the profiled resident KV tokens.

### Run the stage

```bash
narwhal deploy run --trial trial.json
```

With `--trial`, the run continues past `monitoring` to the `trial` stage. The stage offers the load from the workstation through SSH forwards, to the load balancer of a router pair or to the single router. For each rate, in order, it does this:

1. Sends `requests` requests at the rate and records the TTFT and the TPOT of each.
2. Compares the client's records with the request journals and the counters of the routers.
3. Checks that one router controlled the fleet before and after the rate.

Each rate is judged as in [What passes](#what-passes). The stage also fails a rate when control of the fleet moved or the records do not reconcile. The stage prints `trial: rate-<rate>: <count> of <offered> offers within the limits` for each rate and stops at the first rate that fails.

After the last rate, the stage queries Prometheus for the series that the trial must show: every engine target up at every scrape, requests served and decode tokens observed by the routers, prompt and output tokens computed by the engines, and the role and pool load series of the controlling router at every scrape. It then runs `narwhal-check --ring` on the primary router host. When all of this passes, the stage prints `trial: every rate, the reconciliation, the series and the KV ring passed`.

### Read the result

The run's stage directory contains `trial-result.json` with one row for each rate, and one `rate-<rate>` directory for each rate with the request records and the summary. The summary of a rate keeps three figures apart:

| Figure | Field | Meaning |
| --- | --- | --- |
| Offered rate | `offered_rate_rps` | The requests per second that the client scheduled. It is the rate of the trial file, whatever the fleet completed. |
| Achieved throughput | `completed_rps_including_drain` | The completed requests per second over the window from the first offer to the end of the drain. `qualified_rps_including_drain` counts only the requests that passed. |
| Attainment | `attainment` | The requests that passed, divided by the requests offered. This figure decides the rate. |

A fleet can complete every request at the offered rate and still fail the rate, when too many of them miss a latency limit.

When the stage fails, `narwhal deploy run` reports the cause and the file to read. See [Run directory](../reference/files/run-directory.md).

To run the trial again with other rates or thresholds, change the trial file and repeat the command. A changed file reruns only the `trial` stage.

## Run the load client alone

The module `narwhal.deployment.load_trial` is the load client of the stage. It offers one rate for each run and checks only the client side.

### Prepare the workload

`prepare` reads the one model that the router serves, requests a seed completion and builds a token pool from it. It writes `workload.json` and `seed-response.json` to a new directory:

```bash
python -m narwhal.deployment.load_trial prepare --base http://127.0.0.1:8000 \
  --input-tokens 4096 --output-tokens 128 --out trial/workload
```

### Offer one rate

`run` waits until the router state shows no work, sends one warmup request, then offers `--requests` requests at `--rate` requests per second:

```bash
python -m narwhal.deployment.load_trial run --base http://127.0.0.1:8000 \
  --workload trial/workload/workload.json \
  --rate 0.5 --requests 200 --ttft 2.0 --tpot 0.0333 --attainment 0.95 \
  --out trial/rate-0.5
```

The command writes one record for each request to `requests.jsonl` and the summary to `summary.json` in `--out`, and prints the summary. The summary reports the offered rate, the achieved throughput, the attainment, the outcome counts, and the TTFT and TPOT at the 50th, 95th and 99th percentile of the completed requests. For how the first three differ, see [Read the result](#read-the-result).

The client does not send a request that is due more than `--max-lag` seconds late or while `--max-inflight` requests are in flight. It counts such a request as a schedule miss, and one miss fails the run.

| Exit status | Meaning |
| :---: | --- |
| 0 | The attainment reached `--attainment` and the client kept its schedule. |
| 2 | The attainment is below `--attainment`, or the client missed its schedule. |
| 1 | The run could not start or finish, for example because the warmup request failed or the router did not become idle. |

When `--base` is a load balancer that forwards only the serving routes, pass `--state-base` with the origin of the router, where the client reads `/narwhal/state`. `/narwhal/state` needs the router control token: pass the environment variable that contains it with `--router-token-env`. When the serving endpoint needs a bearer token of its own, pass the environment variable that contains it with `--api-key-env`.
