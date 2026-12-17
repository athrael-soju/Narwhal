---
description: Measure the prefill and decode curves of running engines with narwhal-profile, then refit, merge or copy the profiles.
type: guide
---

# Profiling engines

`narwhal-profile` can measure running engines, merge existing profile stores, refit saved samples or copy a profile to a compatible engine. Only measuring sends load to the engines:

| Task | Mode | Sends load | Reads | Writes |
| --- | --- | :---: | --- | --- |
| [Measure running engines](#measure-running-engines) | None. `--only` selects a subset of engines | Yes | The fleet file | A profile store and its sample sidecar |
| [Merge profile stores](#merge-profile-stores) | `--merge` | No | One or more stores with their sidecars | A new store that covers the fleet |
| [Refit the prefill curves](#refit-the-prefill-curves) | `--refit-samples` | No | A sample sidecar | A new store |
| [Copy a profile to a new engine](#copy-a-profile-to-a-new-engine) | `--copy-from` | No | The store at `profiles.path` with its sidecar, and the attestation and the KV capacity of the new engine | A store with the profile of the new engine |

The `profile` stage of `narwhal deploy run` runs the same command. Use this guide to reprofile after an engine changes or to profile a manually deployed fleet.

For how the router uses a profile, see [Profiles and cost models](../concepts/profiles.md). For the complete option reference, see [`narwhal-profile`](../reference/cli/narwhal-profile.md).

## Prerequisites

- A [router fleet file](../reference/configuration/router-fleet-file.md) that lists the engines. [Running a router with existing engines](../deploy/manual.md) shows how to write one.
- For a sweep, all engines listed in the fleet file must be running and responding on their health routes, and the engines the sweep uses must be idle. The sweep sends its own load to them.
- For a merge or a refit, the saved stores and sample sidecars. Neither contacts an engine.
- On SSH hosts, run the commands in `narwhal deploy shell --role router`. There, the router loads the fleet file `runs/deploy/<run id>/stages/fleet-limits/attempt-<n>/fleet.json`, whose `profiles.path` is the deployment's profile store. The fleet's limits file is `runs/deployment/profiling-limits.json`.
- For a copy, the store at `profiles.path` with its sample sidecar, and the new engine running with its attestation sidecar. The command does not contact the source engine.

## Measure running engines

### Profile every engine

This command profiles all engines listed in the fleet file:

```bash
narwhal-profile --fleet fleet.json
```

For each engine, the command checks the health route, reads the engine's context limit, and excludes measurement points that exceed it. It then measures cold prefill latency across input lengths, concurrent prompt bursts at one or two short lengths, decode token intervals across input lengths and concurrencies, and cached-prefix prefill latency, and fits one profile.

The command profiles engines on dedicated devices concurrently, each in a separate process, so that reading one engine's token streams does not delay the timing of another's. It profiles engines that share devices one after another.

By default, profiles are written to the configured `profiles.path`, or to `runs/profiles.json` if no path is configured. The command writes the raw samples to a sample sidecar at the same path with the suffix `.samples.json`. It stops with an error when either file exists. Pass `--out` with a new path to write elsewhere, or `--overwrite` to replace both files.

The command prints the fitted TTFT and TPOT coefficients, the decode fit error and the duration of each measurement phase for each engine, and `wrote <count> profile(s) to <path>` at the end. It exits with status 1 when an engine fails its health check or when a fit is rejected. The sample sidecar records the phase durations in each engine's `seconds` field. See [Profile and calibration files](../reference/files/profiles.md).

The command rejects a decode fit when its training-sample MAPE exceeds `profiles.max_decode_fit_mape` or its cross-validation MAPE exceeds `profiles.max_decode_cv_mape` in the fleet file. Both limits are fractions: `0.05` means 5%. A NarwhalFleet file sets them in [`spec.profiles`](../reference/configuration/measurement.md#specprofiles).

When both errors are at most twice their limits and the sweep covers more than one request count and more than one KV token count, the command measures the engine again, up to twice. A repeated measurement runs only the decode sweep and the prefill-share measurement. It reuses the cold- and cached-prefill samples while the engine's process generation is unchanged, and repeats the whole sweep otherwise. The command uses the first measurement that satisfies both limits and records the rejected ones in `rejected_measurements` of the sample sidecar. Any other rejection fails immediately, and the sidecar records the failed engine's error beside its samples.

After a rejected fit in a deployment, run `narwhal deploy run` again, which resumes at the `profile` stage. With `narwhal-profile`, pass `--overwrite`.

### Change the sweep

These options set the sweep points. Each takes a comma-separated list:

| Option | Sets |
| --- | --- |
| `--prefill-lens` | The input token counts of the prefill sweep |
| `--decode-input-lens` | The input token counts of the decode sweep |
| `--decode-concurrency` | The counts of simultaneous decode streams |

`--decode-repeats` sets the number of measurements per decode point. The profiler default is 3. During deployment, `spec.profiling.decodeRepeats` overrides the default. When the field is unset, the deployment uses one measurement on SGLang and three on the other backends. In the SGLang comparison, the one-repeat and three-repeat fits differed by at most 0.004. On vLLM and TensorRT-LLM, fewer than three repeats exceeded `profiles.max_decode_fit_mape`.

After the command drops the points above an engine's live context limit, the sweep needs at least three prefill lengths and two decode input lengths. For a model with a short context, pass shorter lengths:

```bash
narwhal-profile --fleet fleet.json --prefill-lens 256,512,1024,2048 --decode-input-lens 512,1024
```

Each decode point needs twice as many token intervals as it has streams, timed while all of its streams decode together. When a point has fewer, the sweep measures it again with outputs long enough for its streams to overlap, up to three times. If its streams would overlap only after more output tokens than fit, the sweep drops the point and lists it in `decode_skipped` of the sample sidecar in these cases:

- The overlap fits the context but not the KV cache.
- The overlap exceeds the context, and the point is within the engine's sequence limit from `--limits`.

The sweep also drops an input length left with fewer than two points, and stops when fewer than two input lengths remain.

For any other point from `--decode-concurrency` or `--limits` with too few intervals, the sweep stops with `insufficient complete-cohort intervals`. This covers a point whose streams still don't overlap after the last measurement, a point whose join and leave times the sweep can't read, and a point whose streams would overlap only past the context of an engine without a known sequence limit. When no interval had all the streams of the point decoding, the sweep adds a hint to pass `--limits`.

`--limits` specifies a profiling limits file with the `max_num_seqs` of every engine. The sweep then drops the decode concurrency points above the limit of an engine and adds the limit itself as a point. Without it, a point above the `max_num_seqs` of an engine never has that many streams decoding together. The sweep stops with the `--limits` hint at such a point, unless the overlap fits the context but not the KV cache. For the file, see [Profile and calibration files](../reference/files/profiles.md).

### Reprofile selected engines

`--only` selects the engines to sweep. Repeat it for more engines. The store at `profiles.path` already exists, so write the new profile to a path of its own:

```bash
narwhal-profile --fleet fleet.json --only n3 --out profiles-n3.json
```

Using `--only` with `--overwrite` creates a partial store containing profiles for the selected engines. Keep the full store, then [merge](#merge-profile-stores) the partial store into it.

With a connector that runs the prefill and decode legs at the same time, as the SGLang backend does, the sweep pairs each engine with a peer engine and switches the roles of both. It restores the roles when it ends. A sweep with `--only` on such a fleet needs one of these options:

- **`--router-url URL`**: The command reads `/narwhal/engines` and `/narwhal/lifecycle` from the router that controls the fleet, with the control token from `NARWHAL_ROUTER_TOKEN`, and fails unless the router shows the selected engines and their peers as drained or outside the fleet. Drain them first, as in [Draining and readmitting engines](../operate/drain.md).
- **`--no-router`**: Declares that no router serves the engines of the fleet.

This command profiles one drained engine of a running fleet:

```bash
narwhal-profile --fleet fleet.json --only n3 --out profiles-n3.json --router-url http://127.0.0.1:8000
```

## Work with saved profiles and samples

These modes run no sweep. Merge and refit read only files, and copy reads the attestation and the KV capacity of the new engine.

### Merge profile stores

`--merge` combines measured stores into a new store that covers the fleet. Each store needs its sample sidecar beside it. A later store replaces the profiles of an earlier one for the same engine, and the command drops the profiles of engines outside the fleet file.

This command replaces the profile of `n3` in the full store:

```bash
narwhal-profile --fleet fleet.json --merge profiles.json --merge profiles-n3.json --out profiles-merged.json
```

The command fails when the stores together miss an engine of the fleet file. Set `profiles.path` to the merged store afterwards.

### Refit the prefill curves

`--refit-samples` refits the prefill curves from a saved sample sidecar while keeping the decode fits. It refits `ttft_queue_b` and `ttft_queue_c` from saved bursts, or omits them if the sidecar lacks bursts and the cold curve changed. It runs offline without contacting any engines. The sidecar must cover every engine of the fleet file, and `--out` must be a new store:

```bash
narwhal-profile --fleet fleet.json --refit-samples profiles.samples.json --out profiles-refit.json
```

The command prints the prefill fit error of each engine.

### Copy a profile to a new engine

`--copy-from` copies a measured profile to one engine that `--only` selects, without a sweep. Use it for an engine that joins a fleet with the same launch as a profiled one.

```bash
narwhal-profile --fleet fleet.json --copy-from n1 --only n5 --out profiles-n5.json
```

The command reads the attestation and the KV capacity of the new engine and refuses the copy unless all of these are true:

- The fleet file has a complete `engine_contract`.
- The store at `profiles.path` has a measured profile for the source engine and none for the new engine.
- The source profile was not measured in a shared-device group.
- Both engines attest the same engine contract, launch and model files.
- The new engine reports the KV capacity that the source profile records.

Merge the copy into the full store as above.

A copied profile predicts performance from the source engine's measurements. Deployment profiles each engine individually. In eight-engine tests with matching hardware, images and launch settings, predicted decode intervals varied by up to 15% at one active request and 5% at the largest tested cohort. Predicted first-token times for a 512-token prompt varied by up to 23%.

## Check the profiles

Run preflight on the fleet file. Its `profile` gate checks that each engine has a valid profile that was measured on the currently running engine process. See [Running preflight and calibration](preflight.md).
