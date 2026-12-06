---
description: Profile prefill and decode performance with narwhal-profile, and update the profiles of individual engines.
type: guide
---

# Profiling engines

A profile describes how fast an engine runs prefill and decode at different input lengths and concurrency levels. The router uses profiles to estimate TTFT and TPOT when it admits requests, selects engines and changes engine roles.

`narwhal deploy run` profiles every engine in the `profile` stage and reuses the results across releases. Run `narwhal-profile` yourself to profile a manually deployed fleet or to update the profile of one engine.

| Task | Command | Sends load to engines |
| --- | --- | :---: |
| [Profile every engine](#profile-every-engine) | `narwhal-profile --fleet fleet.json` | Yes |
| [Reprofile selected engines](#reprofile-selected-engines) | `--only` | Yes |
| [Merge profile stores](#merge-profile-stores) | `--merge` | No |
| [Copy a profile to a new engine](#copy-a-profile-to-a-new-engine) | `--copy-from` | No |
| [Refit the prefill curves](#refit-the-prefill-curves) | `--refit-samples` | No |

## Prerequisites

- A [router fleet file](../reference/configuration/router-fleet-file.md) that lists the engines. To create one for existing engines, see [Running a router with existing engines](../deploy/manual.md).
- Healthy, idle engines. Client traffic during profiling distorts the results.
- On SSH hosts, a shell from `narwhal deploy shell --role router`. The fleet file is `runs/deploy/<run id>/stages/fleet-limits/attempt-<n>/fleet.json`, and the limits file is `runs/deployment/profiling-limits.json`.

## Profile every engine

Run the following command:

```bash
narwhal-profile --fleet fleet.json --limits profiling-limits.json
```

`--limits` is optional. It provides the `max_num_seqs` of each engine, so that profiling covers the engine's maximum concurrency and skips higher levels. Without it, profiling fails with `insufficient complete-cohort intervals` if a concurrency level exceeds `max_num_seqs`. For the file format, see [Profile and calibration files](../reference/files/profiles.md).

The command measures prefill, cached prefill and decode on each engine and fits a profile to the results. Engines with dedicated GPUs are profiled in parallel. Engines that share GPUs are profiled one at a time.

When profiling completes, the command prints the fitted coefficients, the fit error and the duration of each phase, followed by `wrote <count> profile(s) to <path>`. It writes two files:

- The profile store, at `profiles.path` from the fleet file (default `runs/profiles.json`).
- The raw samples, at the same path with the suffix `.samples.json`.

The command does not replace existing files. Use `--out` to write to a new path or `--overwrite` to replace both files.

## Tune the measurement points

The measurement points should cover the input lengths and concurrency levels that you expect in production:

| Option | Fleet file field | Default | Description |
| --- | --- | --- | --- |
| `--prefill-lens` | `spec.profiling.prefillLens` | `1024` to `12300`, 8 values | Input lengths for prefill. At least three are required. |
| `--decode-input-lens` | `spec.profiling.decodeInputLens` | `512,4096,8192` | Input lengths for decode. At least two are required. |
| `--decode-concurrency` | `spec.profiling.decodeConcurrency` | `1,4,16,48` | Numbers of concurrent decode streams. At least two are required. |
| `--decode-repeats` | `spec.profiling.decodeRepeats` | `3`; `1` for SGLang deployments | Measurements per decode point. |

Input lengths that exceed the context limit of an engine are skipped. For a model with a short context, specify shorter lengths:

```bash
narwhal-profile --fleet fleet.json --prefill-lens 256,512,1024,2048 --decode-input-lens 512,1024
```

Keep at least three decode repeats on vLLM and TensorRT-LLM. In live tests with fewer repeats, some fits exceeded the default error limit. On SGLang, one repeat changed the fit error by at most 0.004.

## Resolve a rejected profile

`narwhal-profile` rejects a profile and exits with status 1 if the decode fit is not accurate enough:

| Fleet file field | Default | Description |
| --- | --- | --- |
| `spec.profiles.maxDecodeFitMape` | `0.05` | Maximum error (MAPE) on the measured samples. |
| `spec.profiles.maxDecodeCvMape` | `0.13` | Maximum cross-validation error (MAPE). |

If both errors are within twice their limits, the command repeats the decode measurements up to two times and uses the first fit that meets the limits. It repeats prefill only if the engine restarted in the meantime. Rejected measurements are saved in `rejected_measurements` in the samples file.

To try again, make sure that the engines are idle and run `narwhal deploy run`, which resumes at the `profile` stage. For a manually deployed fleet, run `narwhal-profile` with `--overwrite`. To change the limits, see [`spec.profiles`](../reference/configuration/measurement.md#specprofiles).

## Reprofile selected engines

Reprofile an engine after its hardware, image or launch settings change.

1. Drain the engine as described in [Draining and readmitting engines](../operate/drain.md). On SGLang, also drain the peer engine that profiling pairs it with.

2. Profile the engine and write the result to a new file. Set `NARWHAL_ROUTER_TOKEN` to the control token:

    ```bash
    narwhal-profile --fleet fleet.json --only n3 --out profiles-n3.json --router-url http://127.0.0.1:8000
    ```

    With `--router-url`, the command fails if the router still sends traffic to an engine that it needs.

3. [Merge](#merge-profile-stores) the result into the full profile store.

SGLang engines switch roles during profiling and return to their original roles afterward. For these engines, `--only` requires `--router-url`, or `--no-router` if no router uses the engines.

Do not combine `--only` with `--overwrite` on the full store. The new store would contain only the selected engines.

## Merge profile stores

Combine a full store with the new profile of one engine:

```bash
narwhal-profile --fleet fleet.json --merge profiles.json --merge profiles-n3.json --out profiles-merged.json
```

If an engine appears in more than one store, the last store takes precedence. Engines that are not in the fleet file are removed, and the command fails if an engine in the fleet file has no profile. Each store requires its samples file in the same directory.

Set `profiles.path` in the fleet file to the merged store.

## Copy a profile to a new engine

To add an engine that is identical to a profiled engine, copy the existing profile instead of measuring a new one:

```bash
narwhal-profile --fleet fleet.json --copy-from n1 --only n5 --out profiles-n5.json
```

Then [merge](#merge-profile-stores) the copy into the full store. The new engine and its attestation sidecar must be running, and the following conditions must be met:

- The fleet file has a complete `engine_contract`.
- Both engines attest the same contract, launch settings and model files, and have the same KV cache capacity.
- The source engine has a measured profile in `profiles.path`, and the new engine has none.
- The source profile was not measured on shared GPUs.

Even identical engines don't perform identically. When we profiled eight engines with the same hardware and settings, the predicted token interval differed by up to 15% for a single request and 5% at the highest concurrency, and the TTFT of a 512-token prompt by up to 23%. This is why `narwhal deploy run` measures every engine rather than copying profiles.

## Refit the prefill curves

Recalculate the prefill curves from saved samples without measuring the engines again:

```bash
narwhal-profile --fleet fleet.json --refit-samples profiles.samples.json --out profiles-refit.json
```

The samples file must cover every engine in the fleet file. Decode fits are not changed. The command prints the prefill fit error of each engine.

## Verify the profiles

Run [preflight](preflight.md#run-preflight). The `profile` gate passes when every engine has a valid profile that was measured on its current process.

## Related documentation

- [Profiles and cost models](../concepts/profiles.md): How the router uses profiles.
- [`narwhal-profile`](../reference/cli/narwhal-profile.md): All options and defaults.
