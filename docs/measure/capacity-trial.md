---
description: Offer a synthetic workload to a fleet at fixed rates with deploy run --trial or the load trial module, and check each rate against latency thresholds.
type: guide
---

# Running a capacity trial

A capacity trial submits a synthetic workload to a running fleet at predefined request rates and evaluates whether each rate satisfies the configured latency and attainment thresholds. `narwhal deploy run --trial` runs the trial as the last stage of an SSH deployment and checks the routers and the monitoring stack with it. Use `python -m narwhal.deployment.load_trial` to run the load client independently against a router.

For the trial file, the workload file and the result files, see [Capacity trial files](../reference/files/capacity-trial.md). For the options, see [`narwhal deploy`](../reference/cli/deploy.md) and [Module commands](../reference/cli/modules.md).

## Prerequisites

- A running fleet. Ensure no other client traffic reaches the fleet during the trial. The trial waits for an idle router before it offers load, and on SSH hosts it fails a rate when the routers served requests that the trial did not send.
- For `--trial`, a fleet on SSH hosts that `narwhal deploy run` deployed with its monitoring stack. See [Deploying to SSH hosts](../deploy/ssh.md).
- For `--trial`, engines that run with prefix caching off. Set the launch input `NARWHAL_PREFIX_CACHING` to `false` in `spec.engines.launch`, as in [Engine launch settings](../reference/configuration/engine-launch.md). `narwhal deploy run --trial` refuses to start while an engine has another value, and the stage fails when the runtime check of an engine shows prefix caching on.

## Pass criteria

A request passes if it completes successfully and satisfies both the TTFT limit `ttft_s` and the TPOT limit `tpot_s`. A request with one output token has no TPOT and needs only the TTFT limit. A request that fails, or that the client does not send, does not pass.

A request rate passes if the proportion of offered requests that pass is at least `attainment` and all requests were submitted on schedule. With 200 requests and an attainment of 0.95, at least 190 requests must pass.

## Run the trial stage

### Write the trial file

The trial file is a `narwhal.capacity-trial` JSON document. It sets the prompt and output length of every request, the number of requests at each rate, the rates in increasing order and the thresholds:

```json
{
  "schema": "narwhal.capacity-trial",
  "schema_version": 1,
  "input_tokens": 4096,
  "output_tokens": 64,
  "seed": 1729,
  "requests": 200,
  "rates_rps": [0.5, 1, 2],
  "ttft_s": 2.0,
  "tpot_s": 0.0333,
  "attainment": 0.95
}
```

Choose `input_tokens` and `output_tokens` within your engines' profiled ranges. The maximum output length comes from `decode_max_output_tokens` in `profiles.json` (64 tokens in the default sweep). The trial fails before sending traffic if either length is outside a profiled range or if a single request exceeds the profiled resident KV cache limit.

### Run the stage

```bash
narwhal deploy run --trial trial.json
```

With `--trial`, the run continues past `monitoring` to the `trial` stage. The stage offers the load from the workstation through SSH forwards, to the load balancer of a router pair or to the single router. For each rate, in order, it does this:

1. Sends `requests` requests at the rate and records the TTFT and the TPOT of each.
2. Compares the client's records with the request journals and the counters of the routers.
3. Checks that one router controlled the fleet before and after the rate.

Each rate is judged by the [pass criteria](#pass-criteria). The rate also fails if fleet control changes or the client and router records cannot be reconciled. The stage prints `trial: rate-<rate>: <count> of <offered> offers within the limits` for each rate and stops at the first rate that fails.

After the last rate, `narwhal deploy run` queries Prometheus for the required series: every engine target up at every scrape, requests served and decode tokens observed by the routers, prompt and output tokens computed by the engines, and the role and pool load series from the router currently controlling the fleet at every scrape. It then runs `narwhal-check --ring` on the configured primary router host and `narwhal-check --check-output` on whichever router host currently controls the fleet. When all of these checks pass, `narwhal deploy run` prints `trial: every rate, the reconciliation, the series, the KV ring and the output check passed`.

### Read the result

The run's stage directory contains `trial-result.json` with one row for each rate, and one `rate-<rate>` directory for each rate with the request records and the summary. The summary of a rate distinguishes between the offered request rate, achieved throughput and attainment:

| Figure | Field | Meaning |
| --- | --- | --- |
| Offered rate | `offered_rate_rps` | The requests per second that the client scheduled. It is the rate of the trial file, whatever the fleet completed. |
| Achieved throughput | `completed_rps_including_drain` | The completed requests per second over the window from the first offer to the end of the drain. `qualified_rps_including_drain` counts only the requests that passed. |
| Attainment | `attainment` | The requests that passed, divided by the requests offered. This figure decides the rate. |

A fleet can complete every request at the offered rate and still fail the rate, when too many of them miss a latency limit.

When the stage fails, `narwhal deploy run` reports the cause and the file to read. See [Run directory](../reference/files/run-directory.md).

To run the trial again with other rates or thresholds, change the trial file and repeat the command. A changed file reruns only the `trial` stage.

## Run the load client independently

The module `narwhal.deployment.load_trial` is the load client of the stage. It offers one rate for each run and checks only the client side.

### Prepare the workload

`prepare` queries the model that the router serves, requests a seed completion and writes `workload.json` and `seed-response.json` to a new directory:

```bash
python -m narwhal.deployment.load_trial prepare --base http://127.0.0.1:8000 \
  --input-tokens 4096 --output-tokens 128 --out trial/workload
```

Pass the fleet's backend with `--backend` to both `prepare` and `run`. The default is `vllm`. The backend determines the workload's token pool and how `run` counts output tokens:

| Backend | Token pool | Output token count |
| --- | --- | --- |
| `vllm`, `sglang` | Token IDs from the seed response | The token IDs in each stream event |
| `trtllm` | The fixed token IDs 1000 to 1999 | One token for each streamed choice |

`run` fails a request whose count differs from `completion_tokens` in the usage that the server reports. The client rejects `llamacpp`, which supports neither way of counting. For the request fields of each backend, see [Capacity trial files](../reference/files/capacity-trial.md).

This command prepares the workload for a TensorRT-LLM fleet:

```bash
python -m narwhal.deployment.load_trial prepare --base http://127.0.0.1:8000 \
  --backend trtllm --input-tokens 4096 --output-tokens 128 --out trial/workload
```

### Offer one rate

`run` waits until the router is idle, sends one warmup request, and then sends `--requests` requests at `--rate` requests per second.

Set `NARWHAL_ROUTER_TOKEN` to the router control token, then run:

```bash
python -m narwhal.deployment.load_trial run --base http://127.0.0.1:8000 \
  --workload trial/workload/workload.json --router-token-env NARWHAL_ROUTER_TOKEN \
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

If `--base` points to a load balancer that forwards only serving routes, pass the router URL with `--state-base` so the client can query `/narwhal/state` using the token in `--router-token-env`. If the serving endpoint requires a separate bearer token, pass its environment variable name with `--api-key-env`.
