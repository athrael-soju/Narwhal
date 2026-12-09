---
description: The stage graph of narwhal deploy, the facts each stage records, the conditions that rerun a stage and the evidence a new run reuses.
type: concept
---

# Deployment stages and reuse

For each stage, `narwhal deploy run` records the values the stage depended on and the files it wrote. A later run in the same run directory runs a stage again only when one of those values or files changed, and keeps the recorded result otherwise. For the stages of each target and the facts that rerun them, see [Deployment stages](../reference/stages.md). For the steps of a rerun, see [Rerunning a deployment](../deploy/rerun.md).

## One stage and its facts

A fact is a named value; when it changes, `narwhal deploy run` reruns any stages that depend on it. The `profile` stage of an SSH fleet shows how this works. It runs once per deployment, after `finalize-fleet`, and depends on eight facts (all listed in [Deployment stages](../reference/stages.md)). Three of them show the pattern:

| Fact | Kind | Value |
| --- | --- | --- |
| `profiling` | Input | The profiling sweep and warmup of the fleet file. |
| `binding` | Product | The attested binding digest of each engine, which an earlier stage returns. |
| `engine_contract` | Product | The contract fields of each engine's attestation. |

When `profile` passes, its entry in `run.json` stores one digest per fleet-wide fact and one digest per engine for per-engine facts. This excerpt shows the three facts for a fleet with engines `n1` and `n2`, with the digests truncated:

```json
"profile": {
  "stage": "profile",
  "status": "passed",
  "attempt": 1,
  "input_digests": {
    "profiling": "hmac-sha256:...",
    "binding[n1]": "sha256:...",
    "binding[n2]": "sha256:...",
    "engine_contract[n1]": "sha256:...",
    "engine_contract[n2]": "sha256:..."
  }
}
```

On the next run, the runner computes the same digests from the current fleet file and from the products of the earlier stages, and compares them with the entry:

- Every digest matches and the output files are intact. `profile` keeps its result and does not run.
- The fleet file has a new sweep. The digest of `profiling` differs, and `profile` runs again with the reason `profiling changed`.
- Engine `n1` was launched again with other settings. Its binding digest differs, and `profile` runs again with the reason `binding[n1] changed`.

The rest of this page covers the general rules.

## The stage graph

Each target has a stage graph: one for SSH hosts, one for Kubernetes and two for local fleets. A graph has four kinds of object:

- **Scope**: The kind of instance a stage runs once for, such as the workstation, a host, an engine, a cache-equivalence group, a directed edge between engine hosts or a router host.
- **Stage**: One step of a run. A stage declares its scope, the stages it runs after and the facts it produces.
- **Fact**: A value whose change reruns stages. See [Facts](#facts) for the three kinds.
- **Relation**: A link from the instances of one scope to the instances of another. A fact of one engine uses a relation to rerun a stage for that engine's cache group only.

A stage with a capability runs only for the instances that have it. The `model` stage, for example, runs only when the fleet file specifies a model source.

`run` walks the stages in graph order. For each stage it takes every instance of the stage's scope and decides on each instance separately, so one changed engine reruns its own stage instances and leaves the other engines' results in place. `--until` ends the run after the named stage.

On SSH hosts, the instances of a stage that the graph marks concurrent run at once, up to `--concurrency`. Every other stage runs one instance at a time.

## Facts

A fact is one of three kinds:

- **Input**: A value from the fleet file, the secrets file or the command line, such as the release, the SLO targets or the profiling sweep. The runner records a digest of each input.
- **Product**: A value a stage returns, such as the topology from `discover` or the engine contract from `attest-capture`. The runner records the value with the stage that produced it.
- **Live**: A product that can change outside a run, such as the identity of an engine process or the fabric route of an edge. The runner records the value and checks it again on every run.

Each fact lists the stages it reruns. A fact can rerun a stage for one instance, for the instances a relation reaches, or for every instance. On SSH hosts, a new release reruns `images` and the stages after it, with exceptions for `profile` and `calibrate`. A change to `profile_method` reruns `profile`. A change to `calibration_method` reruns `calibrate`. Changes to measurement inputs, such as the engine image, launch settings, model or hosts, can also require new measurements.

## The run record

The runner writes `run.json` in the run directory before and after each attempt. A stage instance's entry records the attempt number, the status, the digest of every fact that reruns the stage, the products, the processes the stage started, and the path, size, mode and digest of every output file. Each attempt writes its files to its own directory, `stages/<stage>/<instance>/attempt-<n>`, or `stages/<stage>/attempt-<n>` for a stage that runs once per run.

The run directory has a secret salt in `run.salt`. The record stores the digests of inputs and output files keyed with it. For every field, see [Run record and deployment status](../reference/files/run-record.md). For the layout, see [Run directory](../reference/files/run-directory.md).

One runner works in a run directory at a time. The runner takes an exclusive lock on `run.lock` and records its process as the lock owner. A second `run` on the same directory stops with an error while the first still runs. When the owner ended without releasing the run, the next run moves the lock to `stale_locks` in the record and continues.

## When a stage instance runs again

A stage instance keeps its recorded result only when its last attempt passed and nothing it depends on changed. The runner runs the instance again when any of these is true:

- The record has no attempt for it.
- The last attempt ended as `failed`, `timeout`, `cancelled` or `interrupted`.
- A later stage or a changed output file invalidated the result. The reason is the recorded invalidation.
- An output file of the last attempt is missing or differs from its recorded size, mode or digest. The runner then also invalidates the passed results of the later stages that depend on it.
- The definition of the stage in the graph changed, for example after an upgrade of Narwhal.
- A live fact that the stage produced is gone.
- The digest of a fact that reruns the stage differs from the recorded digest.

`narwhal deploy plan` makes these decisions without running a stage and prints each reason, such as `discovery changed` or `attempt 2 failed`. It does not run the check of a restarted process, and it lists the live facts that only a run can observe. If an earlier stage is due to rerun, `plan` cannot yet tell whether its output will change. It lists that output with the live facts. During deployment, the dependent stage reuses its result if the output stays the same.

### Live facts

A probe reads each live fact from the fleet at the start of the stage that produced it. The probe returns the current value, and the runner compares its digest with the record. The probe of a supervised process compares the recorded identity with the process that now runs, and reports a restart when the start time of its container differs from the record. The probe returns one of these results:

- **Unchanged**: The live value matches the recorded value, so the result remains valid.
- **Changed**: The live value differs from the recorded value. The runner reruns stages that depend on this fact.
- **Gone**: The process or object is missing, so the runner reruns its stage.
- **Restarted and checked**: A supervised process restarted and passed its check. The runner records the new identity and keeps the stage passed. Later stages that depend on that identity rerun.
- **Restarted, not checked**: `plan` reports the restart and defers the check to `run`. `status` does the same while another runner owns the run. `run` checks the process and reruns the stage if it fails.
- **Not observed**: The probe requires a stage that has not passed yet. `plan`, or `status` while another runner owns the run, keeps the recorded value.
- **Held**: On Kubernetes, the runner keeps a fabric route when one of its nodes is lost. It probes the route again after the node returns.

`narwhal deploy status` runs the same probes and reports the state of each live fact. For the values, see [Checking fleet state](../operate/state.md).

On Kubernetes, the controller accepts the recorded fabric route of an edge for 1800 s without a new probe. See [Kubernetes controller](kubernetes-controller.md).

### Stages that rerun an earlier stage

Sometimes a stage cannot use a fact produced earlier in the run. The runner invalidates the stage that produced it and evaluates the stages again from the beginning. A fact can trigger one restart per run. If that fact triggers a second restart, the run fails.

## Interrupted and timed-out attempts

`Ctrl+C` or `SIGTERM` ends the running attempts as `cancelled`. An attempt whose command exceeds the stage timeout ends as `timeout`. For the timeout of each stage, see `spec.timeouts` in [NarwhalFleet](../reference/configuration/narwhalfleet.md).

When the runner itself dies, the entry stays `running`. The next run cleans up the helper processes that the attempt left, marks the attempt `interrupted` and runs the stage again. On Kubernetes, the runner resumes the same attempt instead when the Jobs that it recorded still exist and the stage definition and its fact digests are unchanged. When a helper process survives the cleanup, the run stops and lists the processes to stop by hand.

For the failures of each stage, see [Deployment stages](../troubleshooting/deploy.md) in Troubleshooting.

## Reuse from an earlier run

A new run directory starts with no results, so every stage runs. `--reuse-from` points to an earlier run of the same target. Without `--reuse-from`, Narwhal looks among sibling run directories for the most recent recorded run on the same SSH engine hosts. `narwhal deploy plan` identifies the candidate or explains why reuse is unavailable. For eligible stages, the runner copies the earlier outputs into a new attempt and records the stage as passed. On SSH hosts, the reusable stages are `profile` and `calibrate`. For the other targets, see [Deployment stages](../reference/stages.md).

The runner reuses a stage instance when all of these are true:

- The stage passed in the earlier run, with the same stage definition, the same products and no processes.
- Every fact that reruns the stage has the same digest in both runs. A fact that identifies the run itself is excluded from the comparison.
- The host fingerprints of both runs match: the hardware, driver and interface facts that the earlier outputs were measured on.
- Every earlier output file still matches the size, mode and digest in the earlier record.

When a check fails, the stage runs, and its reasons include `reuse of run <id> blocked:` with each mismatch. A reused stage's entry has `reused`, with the source run, its attempt and the time of the original measurement. A stage that reuses a result which the source run itself reused keeps the time of the first measurement.

Reuse applies only to a stage that is due to run. A stage whose own recorded result holds is left as it is.
