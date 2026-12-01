---
description: Run the narwhal-check preflight gates against profiled, idle Narwhal engines.
---

# Profile engines and run preflight

The sixth gate measures the idle engines and calibrates the first-token deadline. It writes the service-level objective (SLO) targets and the deadline into the routers' fleet. It then runs the preflight checks on each router host:

| Stage | Runs | Evidence in its attempt |
| --- | --- | --- |
| `profile` | Once per run on the primary router's host, after `finalize-fleet` | `fleet.json`, the fleet it profiled, and `host/`: `profiles.json` and `profiles.samples.json` |
| `calibrate` | Once per run on the primary router's host, after `profile` | `host/`: `first-token-calibration.json` and the fleet it read |
| `fleet-limits` | Once per run on the workstation, after `calibrate` | `fleet.json`, the routers' fleet, with copies of the profiles and the calibration |
| `preflight` | Once for each router host, after `fleet-limits` | `host/preflight-evidence.json` and the `narwhal-check` output in `logs/` |

Their inputs are the profiling, calibration, SLO and margin fields of [Deployment run inputs](../configuration/04-Deployment-Inputs.md#deployment-run-inputs). The engines must be otherwise idle: no router serves them until `router-start`.

## Profiling idle engines

`profile` runs on the primary router's host, in its role environment, with the fleet that `finalize-fleet` wrote and the profile store in its attempt directory. Each list comes from `spec.profiling`, comma-separated:

```bash
narwhal-profile --fleet <attempt>/fleet.json --limits runs/deployment/profiling-limits.json \
  --prefill-lens <prefillLens> \
  --decode-input-lens <decodeInputLens> \
  --warmup-requests <warmupRequests>
```

The command adds `--decode-concurrency <decodeConcurrency>` when that field is set. On SGLang it adds `--no-router`, because the sweep switches each engine's peer while no router serves the engines. Choose the sweep from your production traffic:

- `spec.profiling.prefillLens` values that meet the [`ttft_split` length rules](../measure/01-Profile.md#prefill-sweep).
- `spec.profiling.decodeInputLens` values near the input lengths you serve.
- `spec.profiling.decodeConcurrency` values near the concurrency you serve, when it differs from the default `1,4,16,48`.

For each engine the profiler prints `<iid>: max_model_len <n>; prefill up to <x>, decode input up to <y>, decode concurrency up to <z>`, which shows how far the sweep went within that engine's checked serving plan.

The `roles` stage writes each engine's `runtime.max_sequences` to `profiling-limits.json`. An SGLang engine without the setting gets 256 and a TensorRT-LLM engine without it gets 64.

The profiler fits each sweep to the engine's live `max_model_len`, as [Prefill sweep](../measure/01-Profile.md#prefill-sweep) and [Decode sweep](../measure/01-Profile.md#decode-sweep) define. Decode concurrency stops at the engine's sequence limit.

Prefix caching can stay on during profiling. On an SGLang fleet, `narwhal-profile` requires the `mooncake` connector and at least two engines.

A decode cohort can fail in three ways. The engine refuses a request. The engine reports an error in its stream. The stream times out or drops, for example after a lost KV transfer. The profiler then discards that cohort's measurement and runs it again, up to twice. The log shows each rerun as `rerun after engine error`. A third consecutive error stops the profile.

The stage fails when the live context leaves fewer than three prefill lengths or two decode input lengths. Set shorter `spec.profiling.prefillLens` and `spec.profiling.decodeInputLens` and run again. If the sequence limit leaves fewer than two decode concurrency points, change the engine launch policy.

The stage also fails when the engine never ran a decode cohort's streams together for long enough to measure them:

```text
narwhal-profile: ... decode probe has insufficient complete-cohort intervals: got 0, need 96, isl=8192, c=48, tokens=64
```

The engine never decoded 48 streams of 8,192 input tokens at once within the 64 decode tokens. The sweep always ends at the engine's sequence limit, so a lower `spec.profiling.decodeConcurrency` does not remove a cohort at that limit. Replace the `isl` length in `spec.profiling.decodeInputLens` with a shorter one and run again. Keep at least three decode lengths. With two, the decode cross-validation has little to fit and can exceed its limit.

The stage also fails when the prefill curve misses the per-length medians. The limits are 20% mean error and 50% worst-point error, as [Prefill fit](../measure/01-Profile.md#prefill-fit) defines:

```text
narwhal-profile: ... n1: prefill median fit error 12.9%, worst point 55.6%; inspect the retained per-length measurements before using this profile
```

The medians are in `host/profiles.samples.json` in the stage's attempt directory. A small model on a fast GPU can give a flat curve with a step at short prompts. An example is 17.8 ms at 256 tokens, 33.8 ms at 700 and 64.1 ms at 12,300. The fit then misses the shortest length. Remove the lengths below the step from `spec.profiling.prefillLens` and run again. Keep at least three lengths. Keep two of them on cache-block boundaries, such as 1024, 4096 and 8192. The profiler then sets `ttft_split`, as [Prefill sweep](../measure/01-Profile.md#prefill-sweep) describes. The default lengths are above such a step:

```yaml
spec:
  profiling:
    prefillLens: [1024, 1300, 2300, 4096, 4300, 8192, 8300, 12300]
```

The profiler writes a `.samples.json` sidecar beside the `profiles.path` store. `fleet-limits` copies both.

Preflight warns when an engine's profile measures decode below its sequence limit. It reads the limit from the profile's sidecar, which `--limits` records. On a fleet with an engine contract, it reads the limit from the engine's attestation when the sidecar records a lower limit or none. Decode seats stop at the profiled maximum, as [Engine seats](../configuration/02-Serving-and-Role-Control.md#engine-seats) describes. To clear the warning, re-profile the engine with `--limits` after the applicable step:

- When the sidecar records a lower limit than the attestation, regenerate the limits file.
- When the sweep skipped cohorts that exceed the engine's KV capacity, set shorter decode input lengths. Or lower the engine's sequence limit and regenerate the limits file.

Preflight fails and router startup stops when the profile engine IDs differ from the configured fleet. A standby router starts even when its store has profiles for engines outside the fleet. When a live engine's process generation differs from its saved profile, preflight and router startup require a [new profile](#reusing-or-repeating-profiles). The role controller holds a role change when its projected decode point falls outside the measured profile range.

Set `spec.slo.ttftS` and `spec.slo.tpotS` from the service requirement and the measured engine curves, as [Setting production SLOs](../measure/02-Targets-and-Freeze.md#setting-production-slos) describes. `fleet-limits` writes them as `slo.ttft_s` and `slo.tpot_s`. Keep the time per output token (TPOT) target above the measured per-token floor. If you set neither, `fleet-limits` [derives them](#deriving-the-targets) from the profiles and calibration.

### Reusing or repeating profiles

A run profiles every engine again when the profiling inputs or an engine's attested binding digest change, as the [rerun table](../Deploy.md#rerunning-after-a-change) lists. A new run directory also profiles and calibrates, unless `--reuse-from` names an earlier run with matching evidence, as [Reusing profiles and calibration](../Deploy.md#reusing-profiles-and-calibration) describes. On a fleet in service, re-profile only the engines that the `profile` gate of preflight names. Use the same sweep options, then merge the new store into the current `profiles.path` store:

```bash
narwhal-profile \
  --fleet runs/deployment/fleet.json \
  --limits runs/deployment/profiling-limits.json \
  --prefill-lens 1024,1300,2300,4096,4300,8192,8300,12300 \
  --decode-input-lens 512,4096,8192 \
  --only <iid> --out runs/profiles-<iid>.json
narwhal-profile --fleet runs/deployment/fleet.json \
  --merge runs/profiles.json --merge runs/profiles-<iid>.json \
  --out runs/profiles-merged.json
```

On an SGLang fleet, the sweep also switches each selected engine's peer. Add `--router-url` with the active router's URL, or add `--no-router` when no router serves the fleet's engines. With `--router-url`, the router must hold every selected engine and peer that it serves, as [Router drain check](../cli/Profile.md#router-drain-check) describes. Outside a whole-wave drain, the router holds one engine at a time. When the selected engine and its peer are both members, profile during a whole-wave drain. Or pair the engine with a spare engine outside the fleet, as [Refresh profiles](../operate/03-Restart-Engines.md#refresh-profiles) describes. A sweep with `--colocated` takes its peers from the engine's own `shared_device` group, so it needs the whole-wave drain.

The later store replaces the earlier store's row for each engine variant that it holds. To drop a removed engine's rows, merge the current store alone.

Set `profiles.path` to the merged store and run preflight. To load it into a running router, follow [Activating replacement profiles](../operate/03-Restart-Engines.md#activating-replacement-profiles).

## Calibrating the first-token deadline

`calibrate` runs on the primary router's host after `profile`, with the fleet and profiles `profile` wrote and the engines idle. Each value comes from `spec.calibration`:

```bash
narwhal-check --fleet <attempt>/fleet.json --calibrate-first-token \
  --input-tokens <inputTokens> \
  --samples <samples> \
  --observation-timeout-s <observationTimeoutS> \
  --calibration-out <attempt>/first-token-calibration.json
```

Choose the inputs:

| Field | Value |
| --- | --- |
| `spec.calibration.inputTokens` | Lengths spanning the served range, up to the longest input that leaves room for two output tokens on both engines. For engines whose live context limit is 16,384 tokens, `[256, 8192, 16382]`. The default, `[256, 1024, 4096]`, suits only a short context |
| `spec.calibration.observationTimeoutS` | Above the fleet's `engine.first_token_timeout_s` and at most `serving.request_timeout_s`, which the command requires. Default `"20"` |
| `spec.calibration.samples` | At least 100, the minimum for qualifying evidence. Default `100` |

On SGLang the live context limit is the smaller of `context_length` and `max_req_input_len`. It is six tokens below the launch's context length, unless the KV pool sets a lower limit. For a context length of 16,384 the live limit is 16,378. The longest calibration length is then 16,376, and the inputs are `[256, 8192, 16376]`.

The command exits 0 when the artifact is [`complete`](../cli/Check.md#calibration-artifact) and every engine returns to its starting role. Otherwise it exits 1 and the stage fails.

`serving.request_timeout_s` bounds each attempt's prompt sizing, prefill, and decode completion. Each attempt records one of these statuses:

| Attempt status                                       | Meaning                                                          |
| ---------------------------------------------------- | ---------------------------------------------------------------- |
| `completed`                                          | Decode produced its first token within `--observation-timeout-s` |
| `request_expired`                                    | `serving.request_timeout_s` expired                              |
| `observation_expired`                                | The first token missed `--observation-timeout-s`                 |
| `failed_sizing`, `failed_prefill`, `failed_transfer` | The named phase failed                                           |

Only `completed` timings enter the candidate calculation.

For four engines in separate device slots, the command prints:

```text
calibration groups: 36; concurrent rounds per input length: 3; sweep 1 runs each group alone
n1 -> n2, target 256 tokens: 100/100 completed, 0 failed
...
first-token calibration: runs/deployment/first-token-calibration.json
candidate deadline: above 1.840s
duration 1200s
```

Diagnose failed transfers and observation expiries from the attempt's log before you rely on the candidate.

The client time to first token (TTFT) target must cover three terms. They are the deadline, the slowest engine's prefill of the longest calibrated input, and the router overhead. When their sum exceeds `slo.ttft_s`, preflight's [`slo` gate](../cli/Check.md#the-slo-gate) fails and prints each term:

```text
first-token deadline 2.100s + n3 prefill of 4096 tokens 0.412s + router overhead 0.050s = 2.562s exceeds slo.ttft_s 2.500s
```

### Estimating the budget before the run

`narwhal deploy plan --model PATH` estimates the three terms of the `slo` gate before any engine runs. It uses the model's `config.json` at `PATH`, the calibration lengths, the KV transport and the router overhead. It prices the terms at the longest calibration length:

- The deadline follows calibration's rule: 1.2 times a decode leg's first token, plus 0.5 s, plus `spec.firstTokenMarginS`. The first token waits for the input's KV, which takes two bytes for each key and value element of every layer. The slowest transport of any engine sets the price:
    - `ucx_rdma`: 0.05 s plus 10 GB/s.
    - `ucx_tcp` between engine pods: 0.3 s plus 1.6 GB/s. UCX's TCP path sets the rate, not the interface speed. The pods cross the pod network at the same pace on one node and on two.
    - Engines on one SSH host: 0.05 s plus 3 GB/s. They use the host's network and cross much faster.
    - Engines on several SSH hosts over `ucx_tcp`: the pods' price. No layout measures this case.
- The prefill is the input's floating-point operations: two for each active weight per token, plus the causal attention. The estimate prices them at 100 TFLOP/s on each GPU of the engine with the fewest GPUs. An engine's GPUs are its GPU IDs or its tensor parallel size, as the fleet sets them or `discover` derives them.
- The router overhead is `spec.slo.routerOverheadS`.

When a fleet leaves its engines to `discover`, each engine's GPUs and transport come from the topology that `discover` derives, and `plan` prices that topology:

- On SSH hosts, `plan` inspects each engine host as `discover` does, in the release's host image. It prints a note such as `the estimate prices the topology discover derives from the engine hosts: 4 GPUs on the engine with the fewest, and KV over ucx_rdma`. `plan` pulls no image, so a host without the host image gives no derived topology. `init` and the `images` stage of `run` pull the image.
- On Kubernetes, the controller derives the topology from the nodes, which the workstation does not read. Once the run directory holds a topology, `plan` prices the one that the run's last `discover` derived.

Without the derived topology, `plan` counts one GPU for each engine whose GPUs the fleet does not name, prints a note, and gives a higher estimate.

Each rate is slower than the hardware's real rate, so the estimate is high. The measured budget of preflight falls between the estimate divided by 1.25 and the estimate. With a small model and a 0.1 s margin, the measured budgets were:

| Layout | GPUs an engine | Longest length | Estimate | Measured | Measured / estimate |
| --- | ---: | ---: | ---: | ---: | ---: |
| Pods, one node, two engines, `ucx_tcp` | 2 | 8,190 | 1.377 s | 1.154 s | 0.84 |
| Pods, two nodes, four engines, `ucx_tcp` | 2 | 8,190 | 1.377 s | 1.264 s | 0.92 |
| Pods, two nodes, four engines, `ucx_tcp` | 2 | 4,096 | 1.185 s | 1.135 s | 0.96 |
| Pods, two nodes, four engines, `ucx_tcp` | 2 | 14,394 | 1.699 s | 1.608 s | 0.95 |
| Pods, one node, two engines, `ucx_tcp` | 2 | 16,382 | 1.810 s | 1.554 s | 0.86 |
| Pods, two nodes, four engines, `ucx_tcp` | 2 | 16,382 | 1.810 s | 1.682 s | 0.93 |
| Pods, two nodes, four engines, `ucx_rdma` | 2 | 16,382 | 1.002 s | 0.829 s | 0.83 |
| Pods, two nodes, two engines, `ucx_rdma` | 2 | 16,382 | 1.002 s | 0.840 s | 0.84 |
| One SSH host, two engines, `ucx_tcp` | 2 | 8,190 | 0.936 s | 0.857 s | 0.92 |
| Two SSH hosts, two engines, `ucx_rdma` | 4 | 16,382 | 0.905 s | 0.861 s | 0.95 |
| Two SSH hosts, engines left to `discover`: one on each, `ucx_rdma` | 4 | 16,382 | 0.905 s | 0.806 s to 0.847 s | 0.89 to 0.94 |
| Pods, two nodes, one engine on each by `engines.nodes` alone, `ucx_rdma` | 4 | 4,096 | 0.746 s | 0.818 s | 1.10 |

The last row lies above the band. The `ucx_rdma` price, 0.05 s plus 10 GB/s, fits the runs at 16,382 tokens, and this is the only `ucx_rdma` run at 4,096. Before a `discover` passes in the run directory, `plan` counts one GPU for each of those engines and estimates 0.783 s. The measured budget also exceeds that estimate.

`plan` exits 1 when even the estimate divided by 1.25 exceeds `spec.slo.ttftS`. The message names the term that does not fit (the deadline or the prefill) and the longest calibration length that the estimate fits:

```text
narwhal: deploy plan: the first-token budget cannot fit slo.ttft_s 1.750s: the estimate first-token deadline 1.564s + prefill of 16382 tokens 0.618s + router overhead 0.050s = 2.232s is above it by more than its 25% margin. The first-token deadline does not fit: the KV of 16382 tokens crosses ucx_tcp before the first token. The longest calibration length the estimate fits is 10717; end spec.calibration.inputTokens there, or raise spec.slo.ttftS
```

When the estimate exceeds the target but its lower end does not, `plan` warns and continues. A fleet without `spec.slo.ttftS` has no target to compare. `plan` then prints the TTFT target that it expects `fleet-limits` to derive, 1.25 times the estimate, and the result's `data.estimate` has `verdict` `derived`. Without `--model`, `plan` prints a note that it made no estimate. The prefill term is small on these layouts. A fast GPU prefills well above 100 TFLOP/s. With a large model, whose prefill dominates, the estimate can lie more than 25% above the measured budget.

### When the first-token budget fails

The failure line shows which term is too large. The deadline is the calibrated candidate plus `spec.firstTokenMarginS`. It grows with the longest calibration length, and grows most over `ucx_tcp`, where the KV of a long prompt crosses TCP before decode starts. Change one thing at a time, in this order:

1. If the prompts you serve are shorter than the longest calibration length, shorten the engines' context and the calibration lengths together. Change the `spec.engines.launch` entry `NARWHAL_CONTEXT_LENGTH` and the longest of `spec.calibration.inputTokens`. The longest input must still leave two output tokens. A shorter longest input also shortens the prefill term.
2. If the engines send KV over `ucx_tcp` between hosts that have HCAs, send it over `ucx_rdma`.
3. Otherwise raise `spec.slo.ttftS` to a target the fleet can hold.

A new context length reruns `discover` and every stage after it. New calibration lengths rerun `calibrate`. A new TTFT target reruns `fleet-limits`, `preflight` and the stages after them.

### Deriving the targets

A fleet that sets neither `spec.slo.ttftS` nor `spec.slo.tpotS` gets both from `fleet-limits`, each 1.25 times the figure the run measured:

- `slo.ttft_s` is 1.25 times the first-token budget of preflight's `slo` gate. The budget is the sum of the deadline, the slowest profiled engine's prefill of the longest calibrated input, and `spec.slo.routerOverheadS`.
- `slo.tpot_s` is 1.25 times the slowest profiled engine's token interval at the largest decode cohort it measured, or at its smallest when that is slower.

Profiling accepts a prefill fit with up to 20% mean error. A prefill can therefore take up to 1 / (1 - 0.2) = 1.25 times its fitted time. The decode fit must stay within 5%, and within 13% when cross-validated. The same headroom covers it. `fleet-limits` refuses a fleet that sets only one of the two targets.

`fleet-limits` sets `slo.origin` to `derived` in the routers' fleet. It keeps the measured figures and the headroom in `slo-targets.json` in its attempt. `narwhal deploy status` prints a line such as `slo: ttft 2.871s, tpot 0.0275s, derived`, `narwhal_slo_seconds` carries `origin="derived"`, and the dashboard names the SLO line `SLO (derived)`. A target that the fleet sets is `configured` in all of these.

Derived targets pass the `slo` gate by construction, because they are preflight's own figures plus headroom. They describe the fleet as measured, not what the service needs. Before a load test or production traffic, set both targets from the service requirement, as [Setting production SLOs](../measure/02-Targets-and-Freeze.md#setting-production-slos) describes. Preflight then fails a target that the fleet cannot hold. A new profile or calibration reruns `fleet-limits`, which derives the targets again.

### Reusing or repeating the calibration

`fleet-limits` runs on the workstation after `calibrate`. It writes into the primary router's fleet:

- `slo.ttft_s`, `slo.tpot_s` and `slo.router_overhead_s` from `spec.slo.ttftS`, `tpotS` and `routerOverheadS`, with `slo.origin` `configured`, or the [derived targets](#deriving-the-targets) with `slo.origin` `derived`
- `engine.first_token_timeout_s`, the calibrated candidate plus `spec.firstTokenMarginS`
- the `controller`, `serving` and `recovery` keys that `spec.controller`, `spec.serving` and `spec.recovery` set
- `engine.first_token_calibration_path`, `profiles.path` and `recovery.state_path`, in its attempt directory

It then copies that fleet, the calibration and the profiles to the same path on every router host. It prints the deadline and the SLO targets that it chose. A calibration without a candidate deadline fails the stage. The stage has no command of its own. Run `narwhal deploy run --until fleet-limits` once the stages before it hold. A changed SLO or margin repeats `fleet-limits` and the stages after it, without profiling or calibrating again.

A run calibrates again when the calibration inputs, the profiles, a fabric route or an engine's binding digest change. On a fleet in service, run preflight after a change to the fleet or its engines. When the `calibration` gate fails, apply the fix that its message names. If the message names none, recalibrate. Also recalibrate when either of these changes:

- the fabric route or host behind an unchanged engine URL
- an engine's context limit, when it exceeds the longest calibrated input by more than two tokens

The artifact stays valid when you remove or pin an engine.

To measure only the groups that a previous artifact lacks or did not complete, pass that artifact with `--calibration-base` and the same `--input-tokens` and `--samples`. When an artifact records a length that leaves room for fewer than two output tokens, recalibrate without `--calibration-base`.

```bash
narwhal-check --fleet runs/deployment/fleet.json \
  --calibrate-first-token --input-tokens 256,8192,16382 \
  --samples 100 --observation-timeout-s 20 \
  --calibration-base runs/deployment/first-token-calibration.json \
  --calibration-out runs/deployment/first-token-calibration-2.json
```

Point `engine.first_token_calibration_path` at the new artifact on every router host before preflight.

## Running preflight

`preflight` runs on each router host after `fleet-limits`, in its role environment, with the fleet `fleet-limits` wrote:

```bash
narwhal-check --fleet <fleet-limits attempt>/fleet.json --evidence-out <attempt>/preflight-evidence.json
```

A failed gate fails the stage. Take the reported engine, transfer leg or budget to [Troubleshooting a fleet](../Troubleshoot.md), fix the cause and run again. For a `slo` gate failure whose line ends `exceeds slo.ttft_s`, see [When the first-token budget fails](#when-the-first-token-budget-fails).

The full preflight runs these gates:

| Gate          | What must pass                                                                                                                                               |
| ------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `reach`       | Every engine returns HTTP 200 within the configured health HTTP I/O timeout                                                                                  |
| `calibration` | The configured first-token calibration is valid, matches every running process generation, and has a candidate deadline below `engine.first_token_timeout_s` |
| `contract`    | Attestation matches the current process and declared runtime, and every engine attests the same model files                                                  |
| `profile`     | Each saved process generation digest matches its live engine, the profile IDs match the fleet, and the measured decode errors stay within policy             |
| `model`       | Every engine serves the configured model                                                                                                                     |
| `pace`        | Prefill latency stays within the [permitted slowdown](#pace-gate)                                                                                            |
| `tokenize`    | Exact input sizing succeeds when `engine.tokenize` is on                                                                                                     |
| `hca`         | Every sidecar of an engine that sends KV through its HCA, even on its own host, publishes that HCA. When the engine has a peer on its host, it also publishes the HCA's send counter |
| `produce`     | Every tested vLLM producer can export a KV handoff. An SGLang producer passes here, and its consume pairs check the transfer                                 |
| `consume`     | Every tested peer can consume that KV handoff                                                                                                                |
| `slo`         | The TTFT and TPOT targets, configured or derived, are feasible against the measured profiles                                                                 |

Preflight and router startup report the first-token calibration:

| Calibration                                                                   | Preflight          | Router startup         |
| ----------------------------------------------------------------------------- | ------------------ | ---------------------- |
| `engine.first_token_calibration_path` is empty                                | `WARN`             | Logs a warning         |
| The artifact fails validation                                                 | `FAIL`             | Stops                  |
| An engine's process generation differs from the artifact                      | `FAIL`             | Stops                  |
| `engine.first_token_timeout_s` is at or below the candidate deadline          | `FAIL`             | Stops                  |
| Every engine runs the measured process                                        | `ok` measured line | Logs the measured line |
| One or more engines run a relaunched process with the same process generation | `ok` reused line   | Logs the reused line   |

For a fleet that runs the measured processes, preflight prints:

```text
calibration
  ok    first-token calibration measured on the running engines: candidate 1.840s, deadline 2.5s
```

For a fleet with relaunched engines `n2` and `n4`, preflight prints:

```text
calibration
  ok    first-token calibration reused for n2, n4: launch unchanged since capture; candidate 1.840s, deadline 2.5s
```

### Pace gate

Preflight fails the [`pace` gate](../cli/Check.md#preflight) when a probe fails.

When three or more engines probe successfully, the gate compares each engine against the fleet median. It also compares every profiled engine against its profile's prefill prediction at the exact `usage.prompt_tokens`. With fewer than three successful engines, the gate skips an unprofiled engine.

### KV transfer gates

[`narwhal-check`](../cli/Check.md) selects transfer pairs with these options:

| Option        | Pairs and probes                                         |
| ------------- | -------------------------------------------------------- |
| Default mesh  | Every eligible ordered pair                              |
| `--ring`      | The pairs covering each eligible producer and consumer   |
| `--repeats N` | `N` transfer probes per pair, with one verdict per probe |

In the consume gate, a transfer across a role-permitted engine pair passes when:

- Decode produces its first generated token within `engine.first_token_timeout_s`. On SGLang, the deadline is at most 30 seconds.
- Decode finishes a valid stream with output.
- Prefill and decode complete within `serving.request_timeout_s`.

The gate reports the first-token time for each passing transfer.

[Fabric qualification](04-Qualify-Fabric.md) measures KV between hosts. Preflight checks KV between engines of one host when those engines send it through their HCAs. Their launches then set `transfer.transport` to `ucx_rdma`, `transfer.gpu_tls` to `cuda_copy` and `UCX_SHM_DEVICES` to `none`, with one HCA port in `transfer.net_devices`. For each probed pair of such engines on one host, the producer's HCA send counter must grow during the transfer. If it does not, the pair fails, because UCX moved the KV through shared memory or CUDA IPC. An engine with no peer on its host needs no counter. An engine whose port has no counter files skips the check, and the evidence lists it in `hca_unchecked`. [Same-host HCA path](../cli/Check.md#same-host-hca-path) gives the lines that the gate prints. Under `--ring`, the gate skips an engine whose same-host pair the ring never probes. Run the full mesh to qualify the path.

If the first-token deadline expires, check the calibration artifact and the deadline. For any other failure, keep the pair, the error and the engine logs.

[Serve and measure](07-Serve-and-Measure.md)
