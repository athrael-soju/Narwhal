---
description: Validate a fleet before it serves traffic, save KV transfer evidence and calibrate the first-token deadline with narwhal-check.
type: guide
---

# Running preflight and calibration

Preflight verifies that the engines are healthy, match the fleet file, can transfer KV cache to each other and can meet the SLO. Calibration measures how long a KV handoff takes and sets the deadline after which the router treats a handoff as failed.

`narwhal deploy run` runs both in the `calibrate` and `preflight` stages. Run `narwhal-check` yourself to validate a manually deployed fleet, or to repeat a check after an engine restarts.

| Task | When to run it |
| --- | --- |
| [Preflight](#run-preflight) | Before a router starts, and after the fleet file, a profile or an engine changes. |
| [Calibration](#calibrate-the-first-token-deadline) | After an engine joins or restarts. |
| [KV transfer evidence](#save-kv-transfer-evidence) | To record the result of a full preflight and verify it later without sending requests. |

## Prerequisites

- A [router fleet file](../reference/configuration/router-fleet-file.md) that lists the engines. `narwhal-check --print-example-config` prints an example.
- Running engines with [profiles](profiling.md).
- No client traffic. Preflight and calibration send their own requests and can switch engine roles. The roles are restored when the command ends.

## Run preflight

```bash
narwhal-check --fleet fleet.json
```

The command runs the following gates in order and prints `ok`, `FAIL`, `SKIP` or `WARN` for each check:

| Gate | Passes when |
| --- | --- |
| `reach` | Every engine responds to its health check. |
| `calibration` | The calibration file matches the fleet and the running engine processes. Warns if no calibration file is configured. |
| `contract` | Every engine matches the version and attestation in `engine_contract`. Without a contract, the engine versions must match each other. |
| `profile` | Every engine has a valid profile that was measured on its current process. |
| `model` | Every engine serves the configured model. |
| `pace` | Prefill on every engine takes at most 1.5 times its profiled time and, with three or more engines, at most 1.5 times the fleet median. |
| `tokenize` | Every engine returns exact token counts. |
| `hca` | HCA port counters are readable for engines that share a host with a KV transfer peer. |
| `produce` | Every engine completes a prefill and returns KV transfer parameters. |
| `consume` | KV transfers between engine pairs produce output tokens within the first-token deadline. |
| `slo` | Every profiled engine meets `slo.tpot_s`, and the first-token deadline, the slowest prefill and `slo.router_overhead_s` add up to at most `slo.ttft_s`. |

The last line is `all gates pass`, `all gates pass, <count> skipped` or `<count> gate(s) failed, <count> skipped`. The command exits with status 1 if a gate fails.

If `contract`, `model` or `pace` fails, or a profile belongs to an earlier engine process, the command skips the KV transfer gates `hca`, `produce` and `consume`.

### Reduce the number of KV transfers

By default, `consume` tests every pair of engines in both directions. Use these options to change the coverage:

| Option | Description |
| --- | --- |
| `--ring` | Test each engine once as a sender and once as a receiver. |
| `--repeats N` | Test each pair `N` times. |
| `--no-kv` | Skip all KV transfer gates. |

Each receiving engine gets one warm-up request before its first test, because the first transfer after a restart or role switch can exceed the deadline. The command reports the warm-up time on a `warm` line and does not count it toward the result.

For engines on the same host, `consume` also verifies that the transfer used the HCA if the sidecars publish HCA port counters. With `--ring`, some of these pairs are not tested and are reported as skipped.

## Calibrate the first-token deadline

`engine.first_token_timeout_s` is how long the router waits for the first decoded token after prefill before it gives up on the handoff. Calibration measures how long your engines actually take, so that the deadline can be set just above that.

### Measure every pair

```bash
narwhal-check --fleet fleet.json --calibrate-first-token \
  --input-tokens 512,4096 --observation-timeout-s 30 \
  --calibration-out first-token-calibration.json
```

| Option | Description |
| --- | --- |
| `--input-tokens` | Input lengths to measure. Each length plus two output tokens must fit the context limit of every engine. |
| `--observation-timeout-s` | Maximum time to wait for a first token. Must be greater than `engine.first_token_timeout_s` and at most `serving.request_timeout_s`. |
| `--samples` | Measurements per engine pair and input length. The default and minimum for a complete calibration is 10. |
| `--calibration-out` | Output file. The file must not exist. |

The command measures every pair of engines in both directions. That is n(n−1) pairs for n engines, so expect this to take a while on a large fleet, and longer still with SGLang, where the engines have to switch roles between measurements.

The result is a candidate deadline for the slowest engine pair and input length:

```text
candidate_deadline_s = max(slowest_sample, 1.2 * p99) + 0.5
```

The command prints `candidate deadline: above <seconds>s`. It exits with status 1 and marks the file `incomplete` if a measurement fails or is missing, an engine restarts during the run, or the candidate is not below `serving.request_timeout_s`. It also exits with status 1 if it cannot restore the engine roles.

### Calibrate a fleet with a running router

Calibration uses every engine, so the fleet cannot serve requests while it runs.

1. Take all engines out of service with a [whole-wave drain](../operate/restart-engines.md#request-the-wave-drain). The drain ends only after every engine has restarted.
2. Set `NARWHAL_ROUTER_TOKEN` to the control token.
3. Add `--router-url` with the URL of the active router to the calibration command. The command fails if the router still sends traffic to an engine.

### Set the deadline

In the router fleet file, set `engine.first_token_timeout_s` to a value above the candidate and `engine.first_token_calibration_path` to the calibration file. `narwhal deploy run` does this in the `fleet-limits` stage and adds `spec.firstTokenMarginS` (default 0.1 s) to the candidate.

Run [preflight](#run-preflight) again to verify the new deadline. The `calibration` gate fails if the deadline is not above the candidate, and the `slo` gate shows whether the deadline fits the TTFT target.

### Recalibrate after an engine restart

Use `--calibration-base` to measure only the engines that joined or restarted since an earlier calibration:

```bash
narwhal-check --fleet fleet.json --calibrate-first-token \
  --input-tokens 512,4096 --observation-timeout-s 30 \
  --calibration-base first-token-calibration.json \
  --calibration-out first-token-calibration-2.json
```

The model, engine contract, `--input-tokens` and `--samples` must match the earlier calibration.

To measure one engine at a time, add `--pairs-with <engine ID>`. The resulting file is `incomplete` until later runs, with the file as `--calibration-base`, have measured the remaining pairs.

## Save KV transfer evidence

Save the results of a full preflight to a file:

```bash
narwhal-check --fleet fleet.json --evidence-out preflight-evidence.json
```

This requires `engine_contract` in the fleet file and an attestation sidecar for each engine, and cannot be combined with `--ring` or `--no-kv`. The command exits with status 1 if a gate fails or is skipped, a pair has no successful transfer, or the fleet file, profiles or an engine process change during the run.

To check later whether the evidence still applies, run:

```bash
narwhal-check --fleet fleet.json --verify-evidence preflight-evidence.json
```

If nothing has changed, the command prints `directed KV evidence matches the current fleet, profiles, and processes`. Otherwise, it prints a `FAIL` line for each change and exits with status 1. Verification sends no completion requests.

## Related documentation

- [`narwhal-check`](../reference/cli/narwhal-check.md): All options and gates.
- [Profile and calibration files](../reference/files/profiles.md) and [Attestation and fabric evidence](../reference/files/evidence.md): File formats.
- [Profiling, calibration and fabric](../reference/configuration/measurement.md): Fleet file fields for deployments.
