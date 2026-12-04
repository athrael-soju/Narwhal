---
description: Measure the prefill and decode curves of running engines with narwhal-profile, then refit, merge or copy the profiles.
---

# Profiling engines

`narwhal-profile` has one mode that sends load to running engines and three that work from saved profiles and samples:

| Task | Mode | Sends load | Reads | Writes |
| --- | --- | :---: | --- | --- |
| [Measure running engines](#measure-running-engines) | No mode option, with `--only` for some engines | Yes | The fleet file | A profile store and its sample sidecar |
| [Merge profile stores](#merge-profile-stores) | `--merge` | No | One or more stores with their sidecars | A new store that covers the fleet |
| [Refit the prefill curves](#refit-the-prefill-curves) | `--refit-samples` | No | A sample sidecar | A new store |
| [Copy a profile to a new engine](#copy-a-profile-to-a-new-engine) | `--copy-from` | No | The store at `profiles.path` with its sidecar, and the attestation and the KV capacity of the new engine | A store with the profile of the new engine |

The `profile` stage of `narwhal deploy run` runs the same command, so use this guide to profile again after an engine changes or to profile a fleet that you run by hand.

For how the router uses a profile, see [Profiles and cost models](../concepts/profiles.md). For every option and its default, see [`narwhal-profile`](../reference/cli/narwhal-profile.md).

## Prerequisites

- A [router fleet file](../reference/configuration/router-fleet-file.md) that lists the engines. [Running a router over existing engines](../deploy/manual.md) shows how to write one.
- For a sweep, every engine of the fleet file runs and responds on its health route, and the engines the sweep uses are idle. The sweep sends its own load to them.
- For a merge or a refit, the saved stores and sample sidecars. Neither contacts an engine.
- For a copy, the store at `profiles.path` with its sample sidecar, and the new engine running with its attestation sidecar. The command does not contact the source engine.

## Measure running engines

### Profile every engine

This command sweeps every engine of the fleet file:

```bash
narwhal-profile --fleet fleet.json
```

For each engine, the command checks the health route, reads the live context limit and drops the sweep points that do not fit it. It then measures the prefill time at each input length, the token interval at each decode input length and concurrency, and the prefill time of each cached prefix and uncached suffix length, and fits one profile.

The command writes the profiles to `profiles.path` of the fleet file, `runs/profiles.json` when the file sets none, and the raw samples to a sidecar at the same path with the suffix `.samples.json`. It stops with an error when either file exists. Pass `--out` with a new path to write elsewhere, or `--overwrite` to replace both files.

The command prints the fitted TTFT and TPOT coefficients and the decode fit error of each engine, and `wrote <count> profile(s) to <path>` at the end. It exits with status 1 when an engine fails its health check or when a fit is rejected. A decode fit is rejected when its error exceeds `profiles.max_decode_fit_mape` or `profiles.max_decode_cv_mape` of the fleet file. When a fit error is at most twice its limit, the command measures the engine again, up to twice, before it fails. A profile that passed this way is the first of up to three measurements under the limits, so its fit error is lower than the engine's typical one, and `rejected_measurements` in the sidecar lists the rejections before it. A larger error, or a sweep that spans a single request count or KV token count, fails at once. The sidecar records the error of the failed engine beside its samples. After a rejected fit in a deployment, run `narwhal deploy run` again, which resumes at the `profile` stage; with `narwhal-profile`, pass `--overwrite`. A NarwhalFleet file sets neither limit.

### Change the sweep

These options set the sweep points. Each takes a comma-separated list:

| Option | Sets |
| --- | --- |
| `--prefill-lens` | The input token counts of the prefill sweep |
| `--decode-input-lens` | The input token counts of the decode sweep |
| `--decode-concurrency` | The counts of simultaneous decode streams |

After the command drops the points above an engine's live context limit, the sweep needs at least three prefill lengths and two decode input lengths. For a model with a short context, pass shorter lengths:

```bash
narwhal-profile --fleet fleet.json --prefill-lens 256,512,1024,2048 --decode-input-lens 512,1024
```

`--limits` is a profiling limits file with the `max_num_seqs` of every engine. The sweep then drops the decode concurrency points above the limit of an engine and adds the limit itself as a point. For the file, see [Profile and calibration files](../reference/files/profiles.md).

### Profile one engine again

`--only` selects the engines to sweep. Repeat it for more engines. The store at `profiles.path` already exists, so write the new profile to a path of its own:

```bash
narwhal-profile --fleet fleet.json --only n3 --out profiles-n3.json
```

With `--only` and `--overwrite`, the new store has the profiles of the selected engines only, so keep the full store and [merge](#merge-profile-stores) the new one into it.

With a connector that runs the prefill and decode legs at the same time, as the SGLang backend does, the sweep pairs each engine with a peer engine and switches the roles of both. It restores the roles when it ends. A sweep with `--only` on such a fleet needs one of these options:

- **`--router-url URL`**: The command reads `/narwhal/engines` and `/narwhal/lifecycle` from the active router, with the control token from `NARWHAL_ROUTER_TOKEN`, and fails unless the router shows the selected engines and their peers as drained or outside the fleet. Drain them first, as in [Draining and readmitting engines](../operate/drain.md).
- **`--no-router`**: Declares that no router serves the engines of the fleet.

This command sweeps one drained engine of a serving fleet:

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

`--refit-samples` fits the prefill curves again from a saved sample sidecar and keeps the decode fits. It sends no requests to the engines. The sidecar must cover every engine of the fleet file, and `--out` must be a new store:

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

## Check the profiles

Run preflight on the fleet file. Its `profile` gate checks that each engine has a valid profile that was measured on the engine process that runs now. See [Running preflight and calibration](preflight.md).
