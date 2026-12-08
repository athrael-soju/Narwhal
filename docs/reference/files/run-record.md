---
description: Every field of the narwhal.deployment-run record in run.json and of the narwhal.deployment-status document.
type: reference
---

# Run record and deployment status

`narwhal deploy run` records the latest attempt of every stage in `run.json` of the run directory. On SSH hosts and on Kubernetes it also summarizes the run in `deployment-status.json`. For the other files of a run, see [Run directory](run-directory.md). For when a stage runs again, see [Deployment stages and reuse](../../concepts/deployment-stages.md).

| Question | File | Fields |
| --- | --- | --- |
| When did each stage run, why, and how did it end? | `run.json` | `started_at`, `ended_at`, `attempt`, `reasons` and `failure` of each stage entry |
| Is the fleet deployed, and when was it last qualified, profiled and calibrated? | `deployment-status.json` | `stages[].state`, `last_passed_at`, `qualified_at`, `profiled_at`, `calibrated_at` |

## One stage in both documents

The values below come from a router pair on SSH hosts, with the times rounded to milliseconds. The two `preflight` entries of `run.json` passed, on the fourth and third attempts of their stage instances, with the fields that the status document uses:

```json
"preflight[node-1]": {
  "stage": "preflight",
  "instance": "node-1",
  "status": "passed",
  "attempt": 4,
  "started_at": 1796432851.876,
  "ended_at": 1796432902.542,
  "reused": null
},
"preflight[nw-b]": {
  "stage": "preflight",
  "instance": "nw-b",
  "status": "passed",
  "attempt": 3,
  "started_at": 1796432902.559,
  "ended_at": 1796432958.378,
  "reused": null
}
```

`deployment-status.json` copies one row of `stages` from each entry, with `status` renamed to `state`, and the time of the latest passed `preflight` as `qualified_at`:

```json
{
  "qualified_at": 1796432958.378,
  "stages": [
    {"stage": "preflight", "instance": "node-1", "state": "passed"},
    {"stage": "preflight", "instance": "nw-b", "state": "passed"}
  ]
}
```

The row drops the attempt number, the times and the failure. Read those in `run.json`.

## Run record

| | |
| --- | --- |
| Schema | `narwhal.deployment-run`, version 7 |
| Path | `run.json` in the run directory, or `launch/run.json` for the local target |
| Written by | The stage runner of `narwhal deploy run`, the Kubernetes controller for a cluster fleet, and `narwhal deploy status` on SSH hosts |

The runner acquires an exclusive `flock` on `run.lock` while it runs, and a second runner on the same directory stops. The runner rewrites `run.json` when it opens the run, when a stage attempt starts or ends, when an attempt records a Kubernetes Job, and when it releases the run. `narwhal deploy status` on SSH hosts takes the same lock and rewrites the file when it finds a restarted process. The file has mode `0600`.

This build reads version 7 only. For a record of an earlier version, start a new run directory, which runs every stage again.

### Top-level fields

A record has exactly these fields beside `schema` and `schema_version`:

| Field | Type | Meaning |
| --- | --- | --- |
| `run_id` | string | ID of the run, 32 hexadecimal digits, set when the record is created. |
| `target` | string | `dev`, `ssh` or `kubernetes`. A run directory serves one target. |
| `narwhal_version` | string | Narwhal version of the latest runner. |
| `revision` | string | `sha256:` digest of the Narwhal source of the latest runner. |
| `graph_sha256` | string | `sha256:` digest of the stage graph. |
| `created_at`, `updated_at` | float | Creation time and the time of the latest update, in seconds since the epoch. A runner sets `updated_at` when it opens and when it releases the run. A status read sets it when it records the new identity of a restarted process. |
| `lock` | object or null | Runner that owns the run: `owner` and `acquired_at`. Null once the runner releases the run. |
| `stale_locks` | list | Locks of runners that stopped without releasing the run. Each has `owner`, `acquired_at` and `found_at`. |
| `inputs` | object | Input facts of the run, by name. Each has a keyed `digest` and its `source`. |
| `until` | string or null | Last stage of the latest run. On SSH hosts it is always set: `--until`, `trial` with `--trial`, or `monitoring`. Null on the local target, and on Kubernetes when `spec.until` is unset. |
| `stages` | object | One entry for each stage instance. |

`owner` has `pid`, `boot_id`, `start_ticks`, `hostname`, `user` and `argv` of the runner process.

### Digests

The run directory has a secret salt in `run.salt`, with mode `0600`. The record stores the digest of each input fact, in `inputs` and in `input_digests`, and the digest of each output file in keyed form: `hmac-sha256:` followed by the HMAC-SHA256 of the `sha256:` digest under the salt. The digest of a fact that a stage produced stays a `sha256:` digest. A keyed digest compares only with other digests of the same run directory.

### Stage entries

The key of an entry is the stage name, or `<stage>[<instance>]` for a stage that runs once for each host, engine, cache group, edge or router host. Each entry has exactly these fields:

| Field | Type | Meaning |
| --- | --- | --- |
| `stage` | string | Stage name. |
| `scope` | string | Scope of the stage. See [Deployment stages](../stages.md). |
| `instance` | string | Instance name. Empty for a stage that runs once. |
| `status` | string | State of the latest attempt. See [Status values](#status-values). |
| `attempt` | integer | Number of the latest attempt, from 1. |
| `directory` | string | Attempt directory, relative to the run directory: `stages/<stage>/attempt-<n>`, or `stages/<stage>/<instance>/attempt-<n>` for a stage with instances. |
| `definition` | string | `sha256:` digest of the stage's definition in the graph. |
| `input_digests` | object | Digest of each fact that the stage depends on, at the time of the attempt. |
| `outputs` | list | Every file of the attempt directory outside the live outputs: `path` relative to the run directory, keyed `hmac_sha256`, `size` in bytes and `mode` as four octal digits. |
| `live_outputs` | list of strings | Paths that a running process keeps writing, which the record does not digest. |
| `products` | object | Facts that the stage produced, by name. |
| `processes` | list | Identity of each process that the stage started. |
| `command` | object or null | For a stage that runs one local command: `argv`, `cwd`, `exit_code` and `log`. `exit_code` is null while the command runs. |
| `started_at` | float | Start of the attempt. |
| `ended_at` | float or null | End of the attempt. Null while it runs. |
| `failure` | object or null | Failure of the attempt: `message`, `recovery` and `context`. |
| `invalidation` | string or null | Why the attempt is not current. |
| `jobs` | list of strings | Kubernetes Jobs that the attempt created. |
| `job_uids` | object | UID of each of those Jobs. |
| `stale_jobs` | list of strings | Jobs of earlier attempts that are not deleted yet. |
| `reasons` | list of strings | Why the attempt ran. |
| `observed_at` | object | For each live product, the time the runner last observed it. |
| `reused` | object or null | Source of an attempt that was taken from another run. |

`failure.recovery` links to the documentation page of the stage. `failure.context` has what the failed action recorded, such as the lock owner and the helper processes of an interrupted attempt.

`reused` has `run_id` and `run` of the source run, the `attempt` of its entry, the time `measured_at` of the original measurement and the `digests` that matched. See [Rerunning a deployment](../../deploy/rerun.md).

### Status values

| `status` | Meaning | `ended_at` | `failure` |
| --- | --- | --- | --- |
| `running` | The attempt runs, or its runner died without recording an end. | null | null |
| `passed` | The attempt passed. | set | null |
| `failed` | The action raised an error. | set | set |
| `timeout` | The stage passed its time limit. | set | set |
| `cancelled` | An interrupt or a stop request ended the attempt. | set | set |
| `interrupted` | A later runner found the attempt still `running` after its runner ended, or the action stopped part-way. | set | set |
| `invalidated` | A passed or interrupted attempt is not current: the output of an earlier stage changed, a product of another instance of the stage changed, or a fact the attempt produced was spent. | set | null |

If an engine, host or network path leaves the fleet, its attempts that did not pass also become `invalidated`. `Ready` and `narwhal deploy status` ignore these attempts.

Only an `invalidated` entry has `invalidation`. Only a `passed` or `invalidated` entry can have `reused`.

## Deployment status

| | |
| --- | --- |
| Schema | `narwhal.deployment-status`, version 1 |
| Path in the run directory | `deployment-status.json` |
| Read by | The router, through `narwhal-serve --deployment-status`, on every scrape of `/metrics` |

`narwhal deploy run` on SSH hosts builds the document from the run record when the run ends, whether it passed, failed or was cancelled. It uploads the file to `~/Narwhal-deploy/<run_id>/runs/deployment/deployment-status.json` on each router host once the `roles` stage passed on every host. On Kubernetes the controller builds the document before and after each run and also writes it to the `deployment-status` ConfigMap under the key `deployment-status.json`.

For the metrics that the router derives from it, see [Deployment and process metrics](../telemetry/process-metrics.md).

| Field | Type | Meaning |
| --- | --- | --- |
| `fleet` | string | Fleet name. |
| `target` | string | `ssh` or `kubernetes`. |
| `run_id` | string | ID of the run. |
| `updated_at` | float | Latest end or start time of the covered stage entries. |
| `last_passed_at` | float or null | Latest end time of the stages, taken when the last stage ran and every covered entry in `stages` passed. Otherwise the value of the previous document. |
| `qualified_at` | float or null | Time of the latest passed `preflight`. |
| `profiled_at` | float or null | Time of the latest passed `profile`. |
| `calibrated_at` | float or null | Time of the latest passed `calibrate`. |
| `stages` | list | One row for each covered stage entry, in stage order. The list omits each entry whose `invalidation` is `the last run did not include this instance`. |
| `fabric` | list | One row for each passed `fabric-edge` entry whose attempt directory contains `edge-results.json`, sorted by edge. |
| `engines` | list | One row for each passed `attest-capture` entry, sorted by engine ID. |
| `engine_nodes` | list | Kubernetes only: `iid`, `node` and `ready` of each engine, sorted by engine ID. |

The covered stages are those up to the last stage of the run: `monitoring` on SSH hosts, or `trial` for a run with `--until trial`. On Kubernetes they are the stages up to `until` of the record, or up to `router-start` when `until` is null.

For a reused stage, `qualified_at`, `profiled_at` and `calibrated_at` are set to `measured_at` of the source, so they give the time of the measurement.

| Field of `stages[]` | Type | Meaning |
| --- | --- | --- |
| `stage` | string | Stage name. |
| `instance` | string | Instance name. |
| `state` | string | `status` of the entry in the run record. |
| `reused_from` | string | Run ID of the source run. Written for a reused entry. |

| Field of `fabric[]` | Type | Meaning |
| --- | --- | --- |
| `edge` | string | Edge name. |
| `measured_gbps` | float | Lowest measured bitrate of the samples of the edge. |
| `budget_gbps` | float | Highest required bitrate among the roles of those samples. |

| Field of `engines[]` | Type | Meaning |
| --- | --- | --- |
| `iid` | string | Engine ID, `n<number>`. |
| `generation` | string | Binding of the attested engine, the `binding` product of `attest-capture`. |
| `attested_at` | float or null | End time of the `attest-capture` attempt. |
