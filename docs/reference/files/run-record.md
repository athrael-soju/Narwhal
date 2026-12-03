---
description: Every field of the narwhal.deployment-run record in run.json and of the narwhal.deployment-status document.
---

# Run record and deployment status

`narwhal deploy run` records every stage attempt in `run.json` of the run directory and summarises the run in `deployment-status.json`. This page lists the fields of both documents. For the other files of a run, see [Run directory](run-directory.md). For when a stage runs again, see [Deployment stages and reuse](../../concepts/deployment-stages.md).

## Run record

| | |
| --- | --- |
| Schema | `narwhal.deployment-run`, version 7 |
| Path | `run.json` in the run directory |
| Written by | The stage runner of `narwhal deploy run`, and the Kubernetes controller for a cluster fleet |

The runner holds an exclusive `flock` on `run.lock` while it runs. It rewrites `run.json` when the run opens, when a stage attempt starts and when it ends. The file has mode `0600`.

This build reads version 7 only. For a record of an earlier version, start a new run directory, which runs every stage again.

### Top-level fields

A record holds exactly these fields beside `schema` and `schema_version`:

| Field | Type | Meaning |
| --- | --- | --- |
| `run_id` | string | ID of the run, 32 hexadecimal digits, set when the record is created. |
| `target` | string | `dev`, `ssh` or `kubernetes`. A run directory serves one target. |
| `narwhal_version` | string | Narwhal version of the latest runner. |
| `revision` | string | `sha256:` digest of the Narwhal source of the latest runner. |
| `graph_sha256` | string | `sha256:` digest of the stage graph. |
| `created_at`, `updated_at` | float | Creation time and the time the latest runner opened or released the run, in seconds since the epoch. |
| `lock` | object or null | Runner that holds the run: `owner` and `acquired_at`. Null once the runner releases the run. |
| `stale_locks` | list | Locks of runners that stopped without releasing the run. Each holds `owner`, `acquired_at` and `found_at`. |
| `inputs` | object | Input facts of the run, by name. Each holds a keyed `digest` and its `source`. |
| `until` | string or null | Stage that the latest run was told to stop after. Null for a run of every stage. |
| `stages` | object | One entry for each stage instance. |

`owner` holds `pid`, `boot_id`, `start_ticks`, `hostname`, `user` and `argv` of the runner process.

### Digests

The run directory holds a secret salt in `run.salt`. The record stores each input digest and each output digest keyed with the salt, so that the file does not reveal the digest of a secret input. A keyed digest compares only with other digests of the same run directory.

### Stage entries

The key of an entry is the stage name, or `<stage>[<instance>]` for a stage that runs once for each host, engine, cache group, edge or router host. Each entry holds exactly these fields:

| Field | Type | Meaning |
| --- | --- | --- |
| `stage` | string | Stage name. |
| `scope` | string | Scope of the stage. See [Deployment stages](../stages.md). |
| `instance` | string | Instance name. Empty for a stage that runs once. |
| `status` | string | State of the latest attempt. See [Status values](#status-values). |
| `attempt` | integer | Number of the latest attempt, from 1. |
| `directory` | string | Attempt directory, relative to the run directory: `stages/<stage>/<instance>/attempt-<n>`. |
| `definition` | string | `sha256:` digest of the stage's definition in the graph. |
| `input_digests` | object | Digest of each fact that the stage depends on, at the time of the attempt. |
| `outputs` | list | Every file of the attempt directory outside the live outputs: `path`, `hmac_sha256`, `size` and `mode`. |
| `live_outputs` | list of strings | Paths that a running process keeps writing, which the record does not digest. |
| `products` | object | Facts that the stage produced, by name. |
| `processes` | list | Identity of each process that the stage started. |
| `command` | object or null | For a stage that runs one local command: `argv`, `cwd`, `exit_code` and `log`. |
| `started_at` | float | Start of the attempt. |
| `ended_at` | float or null | End of the attempt. Null while it runs. |
| `failure` | object or null | Failure of the attempt: `message`, `recovery` and `context`. |
| `invalidation` | string or null | Why a passed attempt no longer holds. |
| `jobs` | list of strings | Kubernetes Jobs that the attempt created. |
| `job_uids` | object | UID of each of those Jobs. |
| `stale_jobs` | list of strings | Jobs of earlier attempts that are not deleted yet. |
| `reasons` | list of strings | Why the attempt ran. |
| `observed_at` | object | For each live product, the time the runner last observed it. |
| `reused` | object or null | Source of an attempt that was taken from another run. |

`failure.recovery` names the documentation section of the stage. `failure.context` holds what the failed action recorded, such as the lock owner and the helper processes of an interrupted attempt.

`reused` holds `run_id` and `run` of the source run, the `attempt` of its entry, the time `measured_at` of the original measurement and the `digests` that matched. See [Rerunning a deployment](../../deploy/rerun.md).

### Status values

| `status` | Meaning | `ended_at` | `failure` |
| --- | --- | --- | --- |
| `running` | The attempt runs, or its runner died without recording an end. | null | null |
| `passed` | The attempt passed. | set | null |
| `failed` | The action raised an error. | set | set |
| `timeout` | The stage passed its time limit. | set | set |
| `cancelled` | An interrupt or a stop request ended the attempt. | set | set |
| `interrupted` | A later runner found the attempt still `running` after its runner ended. | set | set |
| `invalidated` | A passed attempt no longer holds, because a fact that it produced changed or was spent. | set | null |

Only an `invalidated` entry holds `invalidation`. Only a `passed` or `invalidated` entry can hold `reused`.

## Deployment status

| | |
| --- | --- |
| Schema | `narwhal.deployment-status`, version 1 |
| Path in the run directory | `deployment-status.json` |
| Read by | The router, through `narwhal-serve --deployment-status`, on every scrape of `/metrics` |

The deployment builds the document from the run record. On SSH hosts it also uploads the file to `runs/deployment/deployment-status.json` on each router host, once the `roles` stage passed on every host. On Kubernetes it also writes the document to the `deployment-status` ConfigMap under the key `deployment-status.json`.

For the metrics that the router derives from it, see [Deployment and process metrics](../telemetry/process-metrics.md).

| Field | Type | Meaning |
| --- | --- | --- |
| `fleet` | string | Fleet name. |
| `target` | string | `ssh` or `kubernetes`. |
| `run_id` | string | ID of the run. |
| `updated_at` | float | Latest end or start time of the covered stage entries. |
| `last_passed_at` | float or null | Latest end time of the stages, taken when the last stage ran and every covered entry passed. Otherwise the value of the previous document. |
| `qualified_at` | float or null | Time of the latest passed `preflight`. |
| `profiled_at` | float or null | Time of the latest passed `profile`. |
| `calibrated_at` | float or null | Time of the latest passed `calibrate`. |
| `stages` | list | One row for each covered stage entry, in stage order. |
| `fabric` | list | One row for each passed `fabric-edge` entry, sorted by edge. |
| `engines` | list | One row for each passed `attest-capture` entry, sorted by engine ID. |
| `engine_nodes` | list | Kubernetes only: `iid`, `node` and `ready` of each engine, sorted by engine ID. |

The covered stages are those up to the last stage of the run: `monitoring` on SSH hosts, or `trial` for a run with `--until trial`. On Kubernetes it is the stage in `until` of the record, or the last stage of the graph.

For a reused stage, `qualified_at`, `profiled_at` and `calibrated_at` take `measured_at` of the source, so they give the time of the measurement.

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
