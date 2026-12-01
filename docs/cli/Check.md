---
description: Run the narwhal-check deployment preflight gates, from engine reachability to live KV transfer probes.
---

# `narwhal-check`

`narwhal-check` checks the running engines and their measured profiles before you start the router. It has three modes:

- **Preflight**, the default, runs a fixed sequence of gates against the fleet.
- **Evidence** records the KV transfers of every directed pair with `--evidence-out`, or checks a saved record with `--verify-evidence`.
- **Calibration** measures first-token times of fresh KV handoffs with `--calibrate-first-token`.

## Options

General options:

| Option | Default | Description |
| --- | --- | --- |
| `--fleet PATH` | required, except with a print option | Fleet configuration file for preflight, calibration, and evidence verification. |
| `--format` | `text` | `text` or `json` for [versioned command results](../Command-Results.md). |
| `--version` | | Print the installed version. |
| `--print-example-config` | off | Print the packaged, annotated config and exit. |
| `--print-contract-versions` | off | Print the versioned JSON interface registry and exit. |
| `--metrics-url URL` | `$NARWHAL_TOOL_METRICS_URL` | Serve [tool metrics](../telemetry/03-Metrics-and-Control.md#tool-metrics) at `URL/metrics` during preflight and calibration, where `URL` is `http://host:port`. `--verify-evidence` rejects it with exit code 2. |

When both print options are set, `--print-example-config` wins.

KV transfer probe and evidence options:

| Option | Default | Description |
| --- | --- | --- |
| `--repeats N` | 1 | Probes per pair. |
| `--ring` | off | Test `consume` in a ring. |
| `--no-kv` | off | Skip `produce` and `consume`. |
| `--evidence-out PATH` | none | Save full-mesh KV evidence to a new JSON file. |
| `--verify-evidence PATH` | none | Check saved evidence against the current fleet, profiles, and engine processes. |

Options for first-token calibration. `--calibrate-first-token` requires `--input-tokens`, `--observation-timeout-s` and `--calibration-out`, and the other calibration options require `--calibrate-first-token`.

| Option | Default | Description | Valid values |
| --- | --- | --- | --- |
| `--calibrate-first-token` | off | Measure fresh KV handoffs at each input length and report a first-token deadline. | |
| `--input-tokens LIST` | none, required | Comma-separated input lengths. | Distinct positive lengths, each leaving room for two output tokens within both engines' live context limits. |
| `--observation-timeout-s SECONDS` | none, required | First-output wait. | Above `engine.first_token_timeout_s` and at most `serving.request_timeout_s`. |
| `--calibration-out PATH` | none, required | Raw samples and group summaries file. | A new JSON file |
| `--samples N` | 100 | Fresh handoffs per pair and input length. | At least 100 for valid evidence |
| `--calibration-base PATH` | none | Previous calibration artifact. Calibration reuses its complete groups and measures the rest. | An artifact with the same model, contract, `--input-tokens` and `--samples` |
| `--pairs-with IID` | none | Measure only the groups that include this engine. The artifact lists the other groups it lacks in `unmeasured_groups`. | An engine in the fleet file |
| `--router-url URL` | none | The active router, at the lease holder's own address. Before its first probe, the run stops unless this router reports each measured engine as drained or outside its fleet. | `http://` or `https://` URL |

## Preflight

`narwhal-check --fleet fleet.json` runs the gates below in order. Under each gate's name, it prints result lines marked `ok`, `FAIL`, `SKIP`, or `WARN`.

| Gate | Checks |
| --- | --- |
| `reach` | Each engine answers `/health` with HTTP 200. Later gates skip an engine that fails here. |
| `calibration` | The [first-token calibration](#the-calibration-gate) at `engine.first_token_calibration_path` matches the running engines. |
| `contract` | With `engine_contract` set, each engine's identity is readable, its version matches the contract, and its attestation sidecar verifies against the contract and the live process. Without it, the gate reads engine versions only. Mixed engine versions fail on either fleet. With `engine_contract` set, the gate also fails engines whose verified attestations differ in `launch.model_config_sha256`, `launch.model_tree_sha256` or `launch.model_sha256`. The failure names the field and the engines that attest each value. |
| `profile` | Each engine has a profile within `profiles.max_decode_fit_mape` and `profiles.max_decode_cv_mape`. The store holds no profile for an unconfigured engine. Each profile's generation matches the live engine. The gate warns when a profile measures decode below the engine's sequence limit (see [Profile and preflight](../deploy/06-Profile-and-Preflight.md)). |
| `model` | Each engine lists the fleet's `model` in `/v1/models`. |
| `pace` | Each engine's best time over two cold one-token completions of a long prompt stays within 1.5 times its own profile's prefill time. With at least three timed engines, it also stays within 1.5 times the fleet median. |
| `tokenize` | Each engine returns an exact token count for the probe prompt. With `engine.tokenize` off, the gate is skipped. |
| `hca`, `produce`, `consume` | [KV transfer probes](#kv-transfer-probes) between engines, and the [same-host HCA path](#same-host-hca-path) of engines that send KV through their HCA. |
| `slo` | Each engine's profile meets the [SLO targets](#the-slo-gate). |

Under `recovery.engine_restart_policy: individual` on vLLM, preflight warns between `reach` and `calibration` about host-sharing producers. These producers need a [whole-wave restart](../concepts/03-Failure-and-State.md#whole-wave-fallback) to recover from a crash.

When `pace`, `contract`, profile generation or `model` fails on an engine, preflight skips `produce` and `consume`.

With `engine.engine_api_key_env` set, a request that carries the engine key goes only to the engine process that preflight first found at that address. On a connection that finds another process start, or none it can read, the request fails, and its gate reports the engine as it reports any failed request. [Engine authentication](../configuration/03-Recovery-and-Validation.md#engine-authentication-and-protocol-adapters) describes the check. Calibration and `--verify-evidence` check their connections the same way.

On SGLang, each timed `pace` request runs its decode leg on a peer, and its time includes that leg. The peer is the first other live engine. `pace` and `consume` switch engines into the roles each request needs. At the end, preflight returns every engine to its starting role. A failed return shows as a `FAIL` on `role restore`. Calibration switches engines the same way and also returns every engine to its starting role. A failed return prints `role restore failed` and exits with status 1.

### KV transfer probes

A KV probe sends the prompt `"benchmark " * 64` and asks for four output tokens with `min_tokens` and `ignore_eos`. Each attempt carries a fresh `cache_salt`, so it starts from a cold cache.

On vLLM, `produce` runs a prefill on each engine and checks that it returns handoff parameters. `consume` then moves KV from producer to consumer. It uses every ordered pair that role pins permit. With `--ring`, it uses rotating pairs that give every consumer a producer. On SGLang, `produce` defers to `consume`, which checks each pair's whole transfer.

A probe passes when the consumer produces at least one token within `serving.request_timeout_s`. The first token must arrive within `engine.first_token_timeout_s`. On SGLang, it must arrive within the smaller of that value and 30 seconds. When the first token misses its deadline, `narwhal-check` fails the pair and reports the deadline. The transfer stays unconfirmed. Run [first-token calibration](#first-token-calibration) after a miss.

### Same-host HCA path

Before `produce`, preflight reads [`GET /v1/hca`](Attest.md#routes) from each live engine's attestation sidecar. A sidecar serves it for an engine whose launch sends KV through its HCA even to engines on its own host. For any other engine, the sidecar answers HTTP 404. The `hca` gate prints one `ok` line for each engine that publishes its HCA. It fails an engine whose sidecar returns any other error. It prints nothing when no sidecar publishes an HCA.

Only engines on one host need the transmit counter. A sidecar may not read the counter. Preflight then fails that engine in one case: another live engine shares its host, and the two can send KV to each other:

```text
  FAIL  n1 HCA mlx5_0:1 counters are unreadable, and its same-host KV with n2 needs them: /sys/class/infiniband/mlx5_0/ports/1/counters/port_xmit_data: Permission denied
```

A container that sees the host's RDMA devices from its own network namespace has no counter files under the port. This happens under the kernel's shared RDMA namespace mode. The sidecar then sets `counter_missing`, and preflight skips the same-host HCA check of that engine instead of failing it. The line names the engine and its host:

```text
  SKIP  n1 on node-a: same-host HCA check skipped, because HCA mlx5_0:1 has no counter files. Its KV with n2 goes unchecked
```

This skip does not count as a skipped gate. `consume` still probes the pair, without the counter check, and the run passes. The JSON result and the evidence file list the engine in `hca_unchecked`.

An engine without such a peer passes with `n1 sends KV through HCA mlx5_0:1 and has no same-host peer; the same-host HCA check does not apply`.

Two engines that publish an HCA share a host when both readings name the same `host`. A Kubernetes engine pod's sidecar names its node. When either reading names no host, the engines share a host when they report the same `boot_id`. Nodes that run as containers on one kernel, such as kind nodes, share a boot ID, so the node name tells them apart. For each such pair that `consume` probes, preflight reads the producer's `port_xmit_data` before and after the transfer. The pair passes when the counter grew. It prints the bytes sent, which equal four times the counter's growth:

```text
  ok    n1 -> n2 sent 1179648 bytes through n1's HCA
```

When the counter did not grow, the pair fails with `n1 -> n2: same-host KV left no traffic on n1's HCA mlx5_0:1, so UCX moved it through shared memory or CUDA IPC`. A pair also fails when the transfer changes the producer's HCA or host between the two readings. When `--ring` probes no same-host pair from such an engine, preflight skips its check with `n2 HCA path: no probe sent KV from n2 to n1 on its host; run the full mesh to check it`.

The counter holds every byte the port sent between the two readings, including traffic besides the probe. Other traffic on the port, such as IPoIB or NFS over RDMA, also grows it. A pair can then pass while its KV moved another way. Keep such traffic off the port while preflight runs. A 32-bit `port_xmit_data` at its maximum stops growing. It fails a pair that did send KV through the HCA.

## Recording and verifying KV evidence

KV evidence ties each directed pair's transfers to specific engine processes. Both evidence options need an `engine_contract` in the fleet configuration. `--evidence-out` probes the full mesh, so it excludes `--ring`, `--no-kv` and `--verify-evidence`.

```bash
narwhal-check --fleet fleet.json --repeats 3 --evidence-out runs/kv-evidence.json
narwhal-check --fleet fleet.json --verify-evidence runs/kv-evidence.json
```

With `--evidence-out`, preflight reads each engine's attestation and transfer metrics before and after every probe. A transfer passes when both the count and the sum of the decode engine's transfer histogram grow. On vLLM this histogram is `vllm:nixl_xfer_time_seconds`. On SGLang it is the `decode_transferred` stage of `sglang:per_stage_req_latency_seconds`. TensorRT-LLM reports each transfer in the decode leg's reply. Preflight asks for that report on the probe's decode leg. A transfer passes when the reply reports a transfer time above zero.

Each pair record holds the histogram name in `transfer_metric` and its growth in `transfer_count_delta` and `transfer_seconds`. It also holds the fields that tell the decode engine where to fetch the cache: `transfer_mode`, `remote_engine_id`, `remote_host` and `remote_port` on vLLM, or `bootstrap_host`, `bootstrap_port` and `bootstrap_room` on SGLang. On TensorRT-LLM, `transfer_metric` is `null`, `transfer_count_delta` is `1.0` for each confirmed transfer, `transfer_seconds` is the transfer time the reply reports, and `ctx_request_id` names the context leg.

The run fails in any of these cases:

- A pair has fewer passing probes than `--repeats`.
- An engine's process changes during or after the probes.
- An engine's profiles no longer match its live generation.
- The fleet or profile file changes during the run.

`narwhal-check` writes the evidence file either way, with `status` `passed` or `failed`. Its `hca_unchecked` lists the engines whose [same-host HCA check](#same-host-hca-path) preflight skipped because their port has no counter files. KV between such an engine and its same-host peers passed without proof that it crossed the HCA. A file without `hca_unchecked` left no engine unchecked.

`--verify-evidence` runs in place of preflight. It fails in any of these cases:

- The saved file contains failed or skipped gates.
- The fleet file, profile store, engine contract or eligible pairs changed.
- A pair has fewer passing records than the saved repeat count, or lacks token and transfer evidence.
- An engine's process changed during the saved run or differs from it now.

After an engine restart or a configuration change, record new evidence.

## First-token calibration

Calibration measures how long fresh KV handoffs take to produce their first token. It reports a candidate deadline that `engine.first_token_timeout_s` must exceed. Before you record evidence for a fleet, run calibration as the [calibration guide](../deploy/06-Profile-and-Preflight.md#calibrating-the-first-token-deadline) describes.

Calibration probes every directed pair, so it excludes the evidence options, `--ring`, `--no-kv`, and a `--repeats` value other than 1. Include the longest input the service admits in `--input-tokens`, and keep the output file under `runs/`.

Calibration needs at least one directed pair that role pins permit, and an engine tokenizer route that returns exact counts. It exits with status 0 when the artifact is `complete` and every switched engine returns to its starting role. Otherwise it exits with status 1.

### Sampling schedule

A group is one directed pair at one input length, sampled `--samples` times. Sweep 1 runs each group alone, ordered by producer ID, then input length, then pair. Each later sweep runs the pairs in rounds, one lockstep step per round and input length:

1. Calibration sizes each pair's prompt and sends every prefill in the round together.
2. On vLLM, each consumer decodes from its producer's KV handoff after every prefill finishes or fails. On SGLang, each consumer starts its decode leg after calibration sends every prefill. The step ends when every decode finishes or fails.

A device slot is an engine's [`shared_device.group`](../configuration/01-Fleet-Schema.md#shared-device-allocation), or the engine itself without one. In a round, each device slot produces at most once and consumes at most once. So `n` engines on separate slots that permit every pair need `n - 1` rounds per input length. On SGLang, calibration splits the pairs into phases that keep each engine in one role. It runs every sweep within one phase before the next phase, and gives each device slot one leg per round. Round numbers continue across phases.

Three timers bound each attempt. Prompt sizing and the wait from decode start to first output each get `--observation-timeout-s`. The whole attempt gets `serving.request_timeout_s`. On SGLang, the first-output wait is at most 30 seconds, and the first-token time includes the prefill. An attempt asks for four output tokens. It asks for as few as two when the paired engines' live context limit leaves less room. It completes when it generates a token.

With `--calibration-base`, calibration reuses a base group that completed every sample when both its engines keep their URL and process generation. An engine listed in the base's `changed_generations` or `generation_errors` counts as changed. Calibration measures the other groups. The output line of each reused group ends with `, reused`.

With `--pairs-with`, calibration measures only the groups that include the named engine and that it would otherwise measure. It leaves the rest out of `groups` and `attempts`, lists them in `unmeasured_groups`, and writes an `incomplete` artifact. Pass that artifact as `--calibration-base` to the next run. A run that measures every remaining group writes a `complete` artifact.

With `--router-url`, calibration reads the router's `/narwhal/engines` and `/narwhal/lifecycle` before its first probe. It stops with exit code 1 unless each engine it would measure is outside the router's fleet, or drained and `ready_to_stop`. The [router drain check](Profile.md#router-drain-check) of `narwhal-profile` applies the same condition.

Give `--router-url` the lease holder's own address, not the load balancer's. A standby answers `/narwhal/engines` with HTTP 503, the load balancer answers it with HTTP 404, and the check exits with code 1. On SSH hosts, reach a router at its own address with `narwhal deploy tunnel --remote-address <router address> --forward <local port>:<router port>`, as [Tunnelling router, Prometheus, and Grafana](../deploy/07-Serve-and-Measure.md#tunnelling-router-prometheus-and-grafana-to-the-workstation) shows. On Kubernetes, the Lease `narwhal-router` names the holder in its `holderIdentity`, which starts with the pod name, `router-0` or `router-1`. A `kubectl port-forward` to a router pod fails, because routers listen on the pod address. Run the command in that pod with `kubectl exec <pod> -c router`, at `http://$NARWHAL_POD_IP:8000`. A run under client traffic uses this check, so that the probes and any role switches meet no client request.

### Calibration artifact

The artifact at `--calibration-out` holds these fields:

| Field | Contents |
| --- | --- |
| `status` | `complete` or `incomplete` |
| `captured_at_unix` | Unix time of the write |
| `calibration_base` | The `--calibration-base` path, or `null` |
| `duration_s` | Seconds from the first engine read to the write |
| `model`, `contract_fingerprint`, `engine_urls` | The fleet the run measured |
| `generations` | Each engine's process generation digest at the start of the run |
| `process_starts` | Each engine's process start time at the start of the run |
| `changed_generations`, `generation_errors` | Engines whose process changed during the run, and identity reads that failed at its end |
| `input_tokens`, `samples_per_group`, `observation_timeout_s`, `configured_deadline_s` | The run's inputs |
| `groups` | Per group: input token range, completed and failed counts, `p99_seconds`, `maximum_seconds`, `candidate_deadline_s` and `captured_at_unix` |
| `attempts` | Every attempt, with its `attempt` sweep number, its `round` (`null` in sweep 1), timings, and `status` |
| `candidate_deadline_s` | The largest group candidate |
| `unmeasured_groups` | `[producer, consumer, input_tokens]` for each group that `--pairs-with` left for a later run, empty otherwise |

A group's candidate deadline is the larger of its maximum and 1.2 times its nearest-rank p99, plus 0.5 seconds. An attempt's `status` is `completed`, `observation_expired`, `request_expired`, `failed_sizing`, `failed_prefill` or `failed_transfer`. `groups` follow the sweep 1 order. `attempts` follow the group order and then the sweep number.

The artifact is `complete` when all of these hold:

- Every group completed every sample with zero failures.
- `unmeasured_groups` is empty.
- `--samples` is at least 100.
- No engine's process changed, and every final identity read succeeded.
- The largest candidate is below `serving.request_timeout_s`.

An engine's process counts as changed when its attestation digest changes. With `engine_contract` unset, it counts as changed when its engine version or process start time changes. On SGLang, `narwhal-check` reads the process start from the engine's [attestation sidecar](Attest.md#routes).

## The `calibration` gate

The `calibration` gate reads the artifact at `engine.first_token_calibration_path`. It warns when the path is unset. It rejects an artifact in any of these cases:

- The artifact is not `complete`.
- The artifact names a different model or contract, lacks a configured engine, or records a different address for one.
- Its groups and attempts do not cover every current directed pair at every recorded input length.
- Its recomputed p99, maximum and candidate differ from the recorded ones.
- It lacks a capture time, a run duration, a process start for every engine or a round for every attempt.
- `engine.first_token_timeout_s` is at or below its candidate deadline.

It then compares each running engine's [process generation](../configuration/01-Fleet-Schema.md#attestation) with `generations`.

An engine whose generation differs fails with `<iid> process differs from first-token calibration`. An engine with the same generation is `measured` when its process start matches the one in `process_starts`. It is `reused` when its process start differs.

| Status | Condition | Output |
| --- | --- | --- |
| `uncalibrated` | `engine.first_token_calibration_path` is empty | `WARN` |
| `rejected` | The artifact fails validation, or an engine's process generation differs or is unreadable | One `FAIL` per problem |
| `measured` | Every engine is `measured` | `ok` |
| `reused` | One or more engines are `reused` | `ok` with the IDs of the reused engines |

In JSON mode, `data.first_token_calibration` holds:

| Field | Value |
| --- | --- |
| `status` | `uncalibrated`, `rejected`, `measured`, or `reused` |
| `path` | `engine.first_token_calibration_path`, or `null` when the path is empty |
| `captured_at_unix` | The artifact's capture time when `status` is `measured` or `reused`, otherwise `null` |
| `candidate_deadline_s` | The artifact's candidate deadline when `status` is `measured` or `reused`, otherwise `null` |
| `engines` | The label of each engine when `status` is `measured` or `reused`, otherwise `{}` |

## The `slo` gate

The `slo` gate checks each engine's profile against the SLO targets. An engine without a profile is skipped. When every check passes, the gate reports the batch tokens the engine holds at the TPOT target and the request count behind them.

| Check | Fails when |
| --- | --- |
| Decode bounds | The profile's measured decode request or KV-token bound is missing. |
| TPOT | The token interval at the profile's smallest measured decode cohort exceeds `slo.tpot_s`. |
| TTFT | `slo.ttft_s` is at or below the profile's single-token prefill time. |
| First-token budget | With a `measured` or `reused` calibration, `engine.first_token_timeout_s` plus the slowest profiled engine's prefill of the longest calibrated input plus `slo.router_overhead_s` exceeds `slo.ttft_s`. |

Preflight prints the targets at the start of its output with their [`slo.origin`](../configuration/01-Fleet-Schema.md#minimal-fleet-definition), such as `slo:   ttft <= 2.5s, tpot <= 0.1s, configured`. Targets that `fleet-limits` [derives](../deploy/06-Profile-and-Preflight.md#deriving-the-targets) hold these figures with headroom, so they pass.

## Exit codes

Text mode uses the [text-mode exit codes](../CLI-Reference.md#text-mode-exit-codes):

| Outcome | Exit code |
| --- | :--: |
| A failed gate, a failed evidence verification, an incomplete calibration, or a failed role restore | `1` |
| A skipped gate with `--evidence-out` | `1` |
| Invalid arguments | `2` |
| A fleet config that fails to load or validate | `2` |

Skipped gates alone leave preflight at exit code `0` in text mode. JSON mode follows the [command result contract](../Command-Results.md): failed gates set the status `failed_gate`, and skipped gates set `degraded`.
