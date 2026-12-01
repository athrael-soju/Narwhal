---
description: Run a plan of ordered benchmark points against a Narwhal router.
---

# Ordered benchmark points

`tools/measurement/benchmark_runner.py` runs the plan's points in order, with these steps per point:

1. Check that `/ready` reports `ready`.
2. Check that `/v1/models` lists exactly the `--model` name.
3. Wait for an idle router.
4. Start the [evidence collector](06-Benchmark-Evidence.md) when the plan has an `evidence` object.
5. Run the point's client.
6. Wait for an idle router.
7. Write `result.json`.

Prerequisites:

- A passing preflight against the current fleet.
- A router reserved for this run.
- A router and engines that stay running through the benchmark.

For a plan with an `evidence` object, run the runner on a host that meets both conditions:

- It reads the router's append-only JSONL journal as a local file.
- It reaches the router and every engine metrics endpoint.

Run other plans from the workstation repository root, through the private router tunnel.

A fleet that `narwhal deploy run` started keeps each router's journal in `router-start`'s attempt directory on that router's host. The hosts hold the release images, not this repository. An evidence plan for such a fleet needs a repository checkout on the router's host.

The drain checks and the evidence collector read `/narwhal/state`. The collector also reads the router's `/metrics`.

Only the router that holds the lease answers the state read. A standby answers it with 503. The load balancer of a router pair answers both reads with 404. A run through the load balancer alone therefore ends its first point with `initial_drain_state_error`.

`--base` takes the URL that the client offers load to and the runner probes. It can be the load balancer. `--state-base` takes the lease holder's own URL for the state reads, and defaults to `--base`. The lease holder is the router whose `/narwhal/lifecycle` reports `router.controls_fleet: true`. If a takeover moves the lease to the other router during the run, the reads at `--state-base` fail too.

## Running a plan

1. Prepare the workload with the [load trial helper](03-Load-Trial.md#creating-the-trial-directory-and-workload).
2. Write a private plan at `runs/benchmark-plan.json` with `workload.file` and `--workload` set to the prepared file:

    ```json
    {
      "schema": 1,
      "points": [
        {
          "id": "rate-0_5",
          "workload": {"file": "runs/load-trial-EXAMPLE/workload/workload.json", "rate_rps": 0.5, "requests": 200},
          "client_argv": [
            ".venv/bin/python", "-m", "narwhal.deployment.load_trial", "run",
            "--base", "{base}", "--expected-model", "{model}",
            "--workload", "runs/load-trial-EXAMPLE/workload/workload.json",
            "--rate", "0.5", "--requests", "200",
            "--ttft", "2", "--tpot", "0.0333", "--attainment", "0.95",
            "--out", "{point_dir}/client"
          ],
          "client_timeout_s": 900,
          "drain_timeout_s": 180
        },
        {
          "id": "rate-1",
          "workload": {"file": "runs/load-trial-EXAMPLE/workload/workload.json", "rate_rps": 1, "requests": 200},
          "client_argv": [
            ".venv/bin/python", "-m", "narwhal.deployment.load_trial", "run",
            "--base", "{base}", "--expected-model", "{model}",
            "--workload", "runs/load-trial-EXAMPLE/workload/workload.json",
            "--rate", "1", "--requests", "200",
            "--ttft", "2", "--tpot", "0.0333", "--attainment", "0.95",
            "--out", "{point_dir}/client"
          ],
          "client_timeout_s": 900,
          "drain_timeout_s": 180
        }
      ]
    }
    ```

3. Run the plan through the private router tunnel:

    ```bash
    umask 077
    .venv/bin/python tools/measurement/benchmark_runner.py \
      --base http://127.0.0.1:18000 \
      --model '<served-model>' \
      --plan runs/benchmark-plan.json \
      --out runs/benchmark-001
    ```

## Running AIPerf points

AIPerf 0.13.0 is the standard benchmark client for fleet runs.

1. Install AIPerf 0.13.0 in a Python 3.11 through 3.13 virtual environment on the runner host, with `<aiperf-venv>` replaced by the environment path:

    ```bash
    python3 -m venv <aiperf-venv>
    <aiperf-venv>/bin/python -m pip install aiperf==0.13.0
    ```

2. Check the installed version:

    ```bash
    <aiperf-venv>/bin/aiperf --version
    ```

    Expected output:

    ```text
    0.13.0
    ```

3. Add an AIPerf point to the plan's `points`, with `<tokenizer-path>` replaced by the served model's tokenizer directory:

    ```json
    {
      "id": "aiperf-rate-1",
      "workload": {"client": "aiperf 0.13.0", "isl": 512, "osl": 256, "rate_rps": 1, "requests": 200},
      "client_argv": [
        "<aiperf-venv>/bin/aiperf", "profile",
        "--url", "{base}", "--model", "{model}",
        "--tokenizer", "<tokenizer-path>",
        "--endpoint-type", "chat", "--streaming",
        "--isl", "512", "--osl", "256",
        "--request-rate", "1", "--request-count", "200",
        "--ui", "none", "--no-gpu-telemetry",
        "--artifact-dir", "{point_dir}/aiperf"
      ],
      "client_timeout_s": 900,
      "drain_timeout_s": 180
    }
    ```

4. Set these fields in the plan's [`evidence` object](06-Benchmark-Evidence.md):

    | Field | Value |
    | --- | --- |
    | `client_records` | `{point_dir}/aiperf/profile_export.jsonl` |
    | `identity.benchmark_client_version` | `aiperf 0.13.0` |

## Plan fields

A plan is a JSON object with these fields:

| Field | Value |
| --- | --- |
| `schema` | `1` |
| `points` | Ordered array of points |
| `evidence` | Optional [evidence collector](06-Benchmark-Evidence.md) settings |
| `attainment` | [SLO settings](10-Trace-Replay.md#finding-the-highest-rate-within-the-slos) for traced points. Required when a point has a `trace` |
| `points[].id` | Unique name of letters, digits, hyphens, and underscores |
| `points[].workload` | Nonempty object copied into `result.json` |
| `points[].client_argv` | Nonempty argument vector that contains `{base}` and `{model}` |
| `points[].client_timeout_s` | Positive client deadline in seconds |
| `points[].drain_timeout_s` | Positive drain deadline in seconds for each drain wait |
| `points[].trace` | Optional `name` and `file` of the [trace replay](10-Trace-Replay.md) the point scores. `name` uses letters, digits, hyphens, and underscores, and `client_argv` must contain `file` |

`client_argv` placeholders:

| Placeholder   | Value                     |
| ------------- | ------------------------- |
| `{base}`      | The `--base` URL          |
| `{model}`     | The `--model` served name |
| `{point_id}`  | The point's `id`          |
| `{point_dir}` | The point's directory     |

Bearer-token ingress:

1. Export the token in an environment variable.
2. Pass the variable name with `--api-key-env NAME` for the runner's probes, drain checks, and router samples.
3. Pass client credentials in `client_argv`, such as the load trial helper's `--api-key-env NAME`.

## Output and exit status

The new private `--out` directory holds:

| File                             | Location        | Contents                                                                                        |
| -------------------------------- | --------------- | ----------------------------------------------------------------------------------------------- |
| `manifest.json`                  | Output root     | Plan, its SHA-256 digest, runner digest, model, `--base` and `--state-base` URLs, and invocation |
| `result.json`                    | Point directory | Readiness, client exit status, initial and final drain condition, timestamps, last state snapshot, evidence diagnostic count, and a traced point's [attainment](10-Trace-Replay.md#attainment-rate) |
| `client.stdout`, `client.stderr` | Point directory | External client output                                                                          |
| `attainment.json`                | Output root     | Highest rate within the SLOs for each trace, when the plan contains traced points                    |

The runner exits `0` when every point reaches `completed`. It exits `1` when the plan fails validation or a point ends with another `condition`.

The runner stops at the first point that ends with one of these `result.json` conditions:

| `condition` | Cause |
| --- | --- |
| `readiness_refused` | `/ready` returned a status other than `200` with `ready` |
| `models_unavailable` | `/v1/models` returned a status other than `200` |
| `model_mismatch` | `/v1/models` listed models other than exactly `--model` |
| `probe_error` | A readiness or model probe failed |
| `initial_drain_timeout`, `initial_drain_state_error` | The drain wait before the client timed out or failed to read `/narwhal/state` |
| `drain_timeout`, `drain_state_error` | The drain wait after the client timed out or failed to read `/narwhal/state` |
| `client_failure` | The client timed out, failed to start, or returned a nonzero [exit code](03-Load-Trial.md#measuring-05-requests) |
| `evidence_error` | The evidence collector failed |
| `attainment_error` | The client records of a traced point were missing or unreadable |
