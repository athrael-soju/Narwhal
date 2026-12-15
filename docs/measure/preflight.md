---
description: Run the preflight gates with narwhal-check, save and verify directed KV evidence, calibrate the first-token deadline, and check the output of split requests.
type: guide
---

# Running preflight and calibration

`narwhal-check` supports preflight checks, directed KV transfer evidence collection, first-token calibration, and output checks. All four operations require a router fleet file and running engines:

| Operation | Options besides `--fleet` | Result | Run it again when |
| --- | --- | --- | --- |
| [Preflight](#run-preflight) | None. Reads the profile store at `profiles.path` | One line for each check and the exit status | A router is about to start, or the fleet file, the profiles or an engine changed |
| [Directed KV evidence](#save-directed-kv-evidence) | `--evidence-out` with a new path. Needs `engine_contract` and the attestation sidecars | The evidence file | `--verify-evidence` reports a problem: the fleet file, the profile store, the engine contract, the eligible pairs, an engine process or its attestation changed |
| [First-token calibration](#calibrate-the-first-token-deadline) | `--calibrate-first-token`, `--input-tokens`, `--observation-timeout-s` and `--calibration-out` with a new path | The calibration file with `candidate_deadline_s` | An engine process restarts or an engine joins. `--calibration-base` measures only the groups of those engines |
| [Output check](#check-the-output-of-split-requests) | `--check-output`, `--router-url` and `--journal` | One line for each step and the exit status | The engine image, the model or the KV transport changed |

The `calibrate`, `preflight` and `trial` stages of `narwhal deploy run` run the same command. Use these commands to repeat checks, recalibrate after an engine restart or validate a manually deployed fleet.

For the complete option and gate reference, see [`narwhal-check`](../reference/cli/narwhal-check.md). For the files the command writes, see [Profile and calibration files](../reference/files/profiles.md) and [Attestation and fabric evidence](../reference/files/evidence.md).

## Prerequisites

- A [router fleet file](../reference/configuration/router-fleet-file.md) that lists the engines. `narwhal-check --print-example-config` prints an annotated example.
- All engines listed in the fleet file must be running.
- A profile store at `profiles.path`, from [Profiling engines](profiling.md).
- For directed KV evidence, an `engine_contract` in the fleet file and an attestation sidecar for each engine.
- Stop client traffic before running preflight or calibration. The gates and the calibration send their own requests and, on backends whose engines store their own role, switch engine roles. The command restores the roles when it ends.

## Run preflight

```bash
narwhal-check --fleet fleet.json
```

The command prints the fleet size, the model and the SLO targets, then one heading for each gate with a line for each check. A line starts with `ok`, `FAIL`, `SKIP` or `WARN`. The gates run in this order:

| Gate | Checks |
| --- | --- |
| `reach` | The health route of each engine returns HTTP 200. |
| `calibration` | The first-token calibration file in `engine.first_token_calibration_path` applies to the configured fleet and the currently running engine processes. The gate warns when the fleet file sets no calibration file. |
| `contract` | The version and the attestation of each engine match `engine_contract`. Without an `engine_contract`, the gate compares the engine versions only. |
| `profile` | Each engine has a valid profile, measured on the currently running engine process. |
| `model` | Each engine serves the model of the fleet file. |
| `pace` | The faster of two timed prefills on each engine stays within 1.5 times the fleet median when three or more engines respond, and within 1.5 times the prediction of its own profile. |
| `tokenize` | Each engine returns an exact token count. |
| `hca` | Each engine whose sidecar publishes the counters of a host channel adapter (HCA) port has readable counters when it shares a host with a KV peer. |
| `produce` | A prefill probe on each engine returns handoff parameters. |
| `consume` | KV transfers between eligible engine pairs produce decoded output tokens on the receiving engine. |
| `slo` | Each profiled engine meets `slo.tpot_s` at its measured bounds, and the first-token deadline, the slowest prefill and `slo.router_overhead_s` together fit `slo.ttft_s`. |

When an engine fails `contract`, `model` or `pace`, or its profile was measured on another engine process, the command skips `hca`, `produce` and `consume`.

The last line is `all gates pass`, `all gates pass, <count> skipped` or `<count> gate(s) failed, <count> skipped`. The command exits with status 1 when a gate fails.

### Choose the pairs of the consume gate

By default, `consume` probes every directed pair of engines that their role pins allow, so each engine produces for and consumes from every other engine. These options change the probes:

- **`--ring`**: Tests a ring of directed engine pairs in which every engine participates as both producer and consumer.
- **`--repeats N`**: Probes each pair `N` times.
- **`--no-kv`**: Skips `hca`, `produce` and `consume`.

Before probing each consumer, `consume` sends it one warm-up handoff without enforcing the first-token deadline. It prints the first-token time on a `warm` line. The deadline comes from measurements on engines already in use, so the first handoff after a restart or a switch to decode can take longer. The warm-up result does not affect the gate.

For engines that share a host and whose sidecars publish HCA port counters, `consume` also checks that each handoff sent bytes through the HCA of the producer. A ring can leave such a pair without a probe. The command then reports the untested shared-host transfer path as skipped.

This command checks the engines without a KV transfer:

```bash
narwhal-check --fleet fleet.json --no-kv
```

## Save directed KV evidence

`--evidence-out` writes the pair results of a full-mesh preflight to a new file. It cannot be combined with `--ring` or `--no-kv`.

```bash
narwhal-check --fleet fleet.json --evidence-out preflight-evidence.json
```

The file records each probe with the attested identity of both engine processes before and after it, and the SHA-256 of the fleet file and of the profile store. Its `status` is `passed` only when no gate failed and none was skipped. The command exits with status 1 when a gate is skipped, when an eligible pair has no passing probe, or when the fleet file, the profile store or an engine process changed during the run.

### Verify saved evidence

`--verify-evidence` checks a saved evidence file against the fleet as it is now. It sends no completion requests.

```bash
narwhal-check --fleet fleet.json --verify-evidence preflight-evidence.json
```

The command reports a problem when the fleet file, the profile store, the engine contract or the set of eligible pairs changed since the evidence was written, and when an engine process or its attestation changed. It prints each problem on a `FAIL` line and exits with status 1. When the evidence is still valid, it prints `directed KV evidence matches the current fleet, profiles, and processes`.

## Calibrate the first-token deadline

`engine.first_token_timeout_s` sets the base time the router allows from the decode call to the first decoded token. At runtime, the router can add lent prefill time and a projected decode seat wait to this base. See [First token limit](../concepts/kv-handoff.md#first-token-limit). Calibration measures the time from the decode call to the first token across every directed engine pair and proposes a deadline above the slowest pair.

### Measure every pair

`--calibrate-first-token` needs the input lengths, the observation timeout and a new output path. `--observation-timeout-s` is above `engine.first_token_timeout_s` and at most `serving.request_timeout_s`. Each input length plus two output tokens fits the live context limit of every engine.

```bash
narwhal-check --fleet fleet.json --calibrate-first-token \
  --input-tokens 512,4096 --observation-timeout-s 30 \
  --calibration-out first-token-calibration.json
```

A group is one directed pair at one input length. The command sends `--samples` handoffs for each group, 10 by default. It runs the first handoff of each group alone, then runs the others in rounds in which several pairs transfer at the same time.

Calibration takes longer as you add groups or increase `--samples`. Solo handoffs run one group at a time, and each additional sample requires another set of rounds. At each input length, a fleet of n engines has n(n - 1) directed engine pairs. Backends such as SGLang also spend time switching engine roles between rounds.

For each group, the candidate deadline is the larger of the slowest sample and 1.2 times the 99th percentile, plus 0.5 s. The candidate of the file, `candidate_deadline_s`, is the largest group candidate. The command prints one line for each group with its completed and failed samples, then `candidate deadline: above <seconds>s`.

The calibration is `complete` when `--samples` is at least 10, every sample of every group completed, every group was measured, no engine process changed during the run, and the candidate is below `serving.request_timeout_s`. Otherwise the file has the status `incomplete` and the command exits with status 1. The command also exits with status 1 when it cannot restore the engine roles.

### Calibrate a running fleet

!!! warning

    The fleet stops serving requests during this procedure.

This procedure applies to manually started engines with a launch record in each attestation.

1. Set `NARWHAL_ROUTER_TOKEN` to the router control token.
2. Start a [whole-wave drain](../operate/restart-engines.md#request-the-wave-drain).
3. Wait until `wave.ready_to_stop` is `true` in `/narwhal/lifecycle`.
4. Restart all engines with the same launch settings.
5. Run calibration with `--router-url <router URL>`, using the address of the router that controls the fleet.
6. [Readmit the wave](../operate/restart-engines.md#readmit-the-wave).

### Set the deadline

Set `engine.first_token_timeout_s` above the candidate and set `engine.first_token_calibration_path` to the calibration file. In a deployment, the `fleet-limits` stage sets the deadline to the candidate plus the margin of the fleet file. See [Profiling, calibration and fabric](../reference/configuration/measurement.md).

### Extend an earlier calibration

`--calibration-base` is the calibration file from an earlier run. `narwhal-check` reuses each complete group whose two engines have the same address, process generation, and process start time as in that file, and measures the rest. The model, engine contract, `--input-tokens`, and `--samples` must match the base file.

This command measures again only the groups of the engines that restarted since `first-token-calibration.json` was written:

```bash
narwhal-check --fleet fleet.json --calibrate-first-token \
  --input-tokens 512,4096 --observation-timeout-s 30 \
  --calibration-base first-token-calibration.json \
  --calibration-out first-token-calibration-2.json
```

`--pairs-with IID` measures only the groups that include one engine and lists the other missing groups as unmeasured. The file is then `incomplete`, and a later run takes it as `--calibration-base` to measure the rest.

## Check the output of split requests

Use `--check-output` to verify that responses are still correct when prefill and decode run on different engines. Each prompt contains a random code that the response must repeat. The check supports vLLM, SGLang, and TensorRT-LLM.

Set `engine.first_token_calibration_path` in the fleet file, set `NARWHAL_ROUTER_TOKEN` to the router's control token, and run the command on the host of the router that controls the fleet:

```bash
narwhal-check --fleet fleet.json --check-output \
  --router-url http://127.0.0.1:8000 --journal journal.jsonl
```

1. `narwhal-check` sends 300 prompts to a single prefill engine. If any response omits its code, it reports an invalid run because the model or engine failed even without a KV transfer. On SGLang, this step can take several minutes because a prefill engine returns one token per request.
2. Next, it sends 300 prompts through the router and reads the journal to check which engines served each request. Only unretried requests split across two engines count; it replaces any others with new prompts for up to three more rounds.

Prompts use four lengths: one token below a KV block boundary, on the boundary, one token above it, and the longest length that leaves room for the response within the calibrated length. `narwhal-check` retries on HTTP 429 or HTTP 503, and exits with status 1 if any response omits its code or fewer than 300 split requests count.

## Check the result

Run preflight again with the calibrated fleet file. The `calibration` gate prints the candidate and the deadline, and the `slo` gate prints the sum of the deadline, the slowest prefill and the router overhead against `slo.ttft_s`.
