---
description: Change an input of a deployed fleet, preview and rerun the stages it affects, stop at a stage and reuse the profiles of an earlier run.
type: guide
---

# Rerunning a deployment

Edit the fleet file and run the deployment again. Narwhal checks which stages the change affects and reuses eligible results from the previous run.

For how a stage decides to run again, see [Deployment stages and reuse](../concepts/deployment-stages.md). For the inputs that rerun each stage, see [Deployment stages](../reference/stages.md).

## Prerequisites

- A run directory from an earlier `narwhal deploy run`, as in [Deploying to SSH hosts](ssh.md), [Deploying to Kubernetes](kubernetes.md) or [Running a local fleet](local.md).
- The fleet file from that run. Pass the same `--target`, `--fleet`, and `--run` values to every command on this page, except when [reusing profiles from an earlier run](#reuse-the-profiles-of-an-earlier-run), which requires a new `--run` directory.

`--until` and `--reuse-from` apply on SSH hosts and with `--target kubernetes`. With `--target local`, `narwhal deploy` refuses both.

## Rerun after a change

The steps below follow one edit to the fleet file of an SSH fleet: a new time-to-first-token target. `spec.slo.ttftS` belongs to the `slo` input, which reruns `fleet-limits`, `preflight`, `router-start` and, with `--trial`, `trial`. The `profile` and `calibrate` stages do not depend on it, so the runner keeps their recorded results and does not measure the engines again.

### Change the input

Edit the fleet file, or repair the host, image or checkpoint that a stage reported. The example changes `ttftS` in a fleet file that already sets both targets:

```yaml
spec:
  slo:
    ttftS: "2.5"
    tpotS: "0.05"
```

To keep the run record, leave the name of the fleet and `--run` as they are: the default run directory is `.narwhal/runs/NAME`, where `NAME` is `spec.ssh.monitoring.fleetName` on SSH hosts and `metadata.namespace` with `--target kubernetes`.

### Preview the stages

`plan` compares the run record with the current inputs and prints each stage, whether `run` would run it, and why. It starts nothing.

```bash
narwhal deploy plan
```

On SSH hosts, each stage runs, keeps its recorded result or reuses the evidence of an earlier run. A stage that runs carries one or more of these reasons:

| Reason | Cause |
| --- | --- |
| `no attempt yet` | The stage has not run in this run directory. |
| `attempt <n> <status>` | The last attempt did not pass. |
| `the last run did not include this instance` | An engine, host, or network path was removed before the stage finished, then added back. |
| `resumes interrupted attempt <n>` | An interrupt stopped the last attempt. |
| `output <path> changed` | An evidence file of the stage changed after the stage finished. |
| `output of <stage> changed` | An evidence file from an earlier stage changed after that stage finished. |
| `the stage definition changed` | The definition of the stage differs from the recorded one. |
| `<fact> changed` | An input, or a value that an earlier stage produced, differs from the recorded one. |
| `<fact> is gone` | A process or object that the stage started has stopped or been removed. |

For the `ttftS` edit, `plan` in a terminal shows `profile` and `calibrate` as `holds` and `fleet-limits` as `runs: slo changed`.

With `--target kubernetes`, `plan` compares the fleet file with the NarwhalFleet in the cluster and with the run record that `narwhal deploy status` last copied to the workstation. Run `narwhal deploy status --target kubernetes --fleet narwhal-fleet.yaml` first to refresh that copy.

### Run again

```bash
narwhal deploy run
```

`run` skips each stage whose recorded result holds and stops at the first stage that fails. In the example, it skips `profile` and `calibrate` and starts a new attempt of `fleet-limits`, which writes the fleet file that the routers load with the new target, and of each later stage that `plan` listed.

After a failure, repair the cause and run the same command again. `run` starts a new attempt of the failed stage and keeps the evidence of each attempt in its own `attempt-<n>` directory under `stages` in the run directory.

With `--target kubernetes`, `run` applies the edited NarwhalFleet, and the controller reruns the stages on its next pass.

### Check the result

```bash
narwhal deploy status
```

On a terminal, `status` prints one row for each gate whose stages all passed, as `passed: <n> stages`, with `up to attempt <n>` after a rerun. For a gate with a stopped stage, it lists the stages, and it prints the failure and the evidence directory of each stopped stage. When its output is not a terminal, it prints one line for each stage, as `<stage>: <status>, attempt <n>, <evidence directory>`.

`run.json` in the run directory records why each attempt ran. After the example, the two stages differ in these fields of their entries:

| Field | `profile` | `fleet-limits` |
| --- | --- | --- |
| `attempt` | The number of the earlier run | One higher than in the earlier run |
| `directory` | The attempt directory of the earlier run | A new `stages/fleet-limits/attempt-<n>` |
| `reasons` | The reasons of the earlier run | `slo changed` |

For the fields, see [Run record and deployment status](../reference/files/run-record.md). For a stage that keeps failing, see [Deployment stages](../troubleshooting/deploy.md).

## Stop at a stage

`--until` sets the last stage that `run` runs. Without it, the last stage is `monitoring` on SSH hosts, `trial` with `--trial`, and `router-start` with `--target kubernetes`. For the stage names of each target, see [Deployment stages](../reference/stages.md).

This command runs an SSH deployment up to the stage that profiles the engines and starts no router:

```bash
narwhal deploy run --until profile
```

The example stops after `profile` and reports `<fleet name> reached profile`. Run `narwhal deploy run` again to finish the deployment. To stop at `trial`, pass `--trial` with the [trial file](../measure/capacity-trial.md#write-the-trial-file).

With `--target kubernetes`, `--until` writes `spec.until` of the NarwhalFleet that `run` applies, and the controller stops its pass at that stage.

## Reuse the profiles of an earlier run

The `profile` and `calibrate` stages can copy their evidence from an earlier run of the same target instead of measuring again. A stage reuses the evidence only while every input that it depends on matches the earlier run, the hosts report the same hardware, drivers and interfaces, and each copied file still matches the digest in the earlier run record.

### Reuse on SSH hosts

Pass the earlier run's directory to `--reuse-from`. That directory must differ from `--run`, belong to your user, and deny access to other users. If you omit `--reuse-from`, `plan` and `run` look in the parent directory of `--run` for the most recent run on the same engine hosts.

Stop the earlier fleet first, since both runs use the same ports:

!!! warning

    This command stops the routers and engines, so the fleet stops serving requests.

```bash
narwhal deploy down --run .narwhal/runs/first-fleet
```

Preview the reuse with `plan`:

```bash
narwhal deploy plan --run .narwhal/runs/second --reuse-from .narwhal/runs/first-fleet
```

`plan` prints one of these phrases for `profile` and `calibrate`:

| Phrase | Meaning |
| --- | --- |
| `reuses run <id>'s evidence` | `run` copies the evidence. |
| `reuses run <id>'s evidence if <facts> match` | The decision waits for a stage that has not run yet. |
| `reuse of run <id> blocked: <mismatches>` | `run` measures again. The mismatches name each input or host fact that differs. |

Run with the same options:

```bash
narwhal deploy run --run .narwhal/runs/second --reuse-from .narwhal/runs/first-fleet
```

`run` prints the same phrase for each stage after the run. Pass the new `--run` directory to every later command. `narwhal deploy status --run .narwhal/runs/second` shows the stage as `passed, reused from run <id>`.

### Reuse on Kubernetes

The controller keeps the run directory of each fleet on the state volume under the UID of the NarwhalFleet. A NarwhalFleet that is deleted and created again has a new UID and a new run directory. `status.previousRuns` lists the UIDs of the earlier run directories the controller still keeps.

Read the UIDs from the live fleet:

```bash
kubectl get narwhalfleets fleet --namespace <namespace> -o jsonpath='{.status.previousRuns}'
```

Each run directory on the workstation tracks one NarwhalFleet. If you deleted the previous fleet, pick a new directory name for `<new-name>` and use it with `--run` in this command and all later commands. Replace `<uid>` with one of the listed UIDs so `narwhal deploy run` writes that UID to `spec.reuseFrom`:

```bash
narwhal deploy run --target kubernetes --run .narwhal/runs/<new-name> --reuse-from <uid>
```

`narwhal deploy run` fails if `--reuse-from` doesn't match `spec.reuseFrom` in the fleet file. After the run, it prints `<stage>: reuses run <id>'s evidence` for each stage that reused existing evidence.

The controller keeps `spec.retainRuns` run directories for a namespace, the current one included, and deletes the oldest beyond that count. It never deletes the `spec.reuseFrom` directory. When that directory is already gone, the controller logs a warning and measures again. For both fields, see [NarwhalFleet](../reference/configuration/narwhalfleet.md).
