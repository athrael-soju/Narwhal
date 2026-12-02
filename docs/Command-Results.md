---
description: Machine-readable JSON results and exit codes for automating Narwhal commands.
---

# Command results for automation

`narwhal-check`, `narwhal-profile`, `narwhal-engine`, `narwhal config`, `narwhal diagnostics`, `narwhal dev`, and `narwhal deploy plan`, `run`, `status`, `down`, `discover`, `access`, `transfer-measure`, `cache-groups` and `fabric` accept `--format json` before or after operation arguments. `narwhal-serve`, `narwhal-attest`, and `narwhal deploy shell` and `tunnel` do not.

With `--format json`, stdout carries one `narwhal.command-result` version 1 object for every outcome. stderr carries live progress, diagnostics, subprocess output replayed at completion, and the help text for `--format json --help`.

Examples:

```bash
narwhal-check --fleet runs/fleet.json --format json >check-result.json
narwhal-profile --fleet runs/fleet.json --format json >profile-result.json
narwhal-engine check --run runs/engine-1 --format json >engine-result.json
narwhal deploy status --target local --run runs/dev --format json >status-result.json
```

## Status and exit codes

Text mode uses the [text-mode exit codes](CLI-Reference.md#text-mode-exit-codes).

| Status | Exit code | Operation state | Error codes |
| --- | :--: | --- | --- |
| `success` | 0 | The requested operation completed | |
| `failed_gate` | 1 | A gate rejected the operation: preflight, evidence, health, host inspection, engine probe or deployment stage. Other causes: `narwhal deploy status` found the last run stopped at a failed stage, or a router refused a `narwhal fleet` action | `gate_failed`, `evidence_gate_failed`, `engine_unhealthy`, `failed_gate`, `router_refused` |
| `invalid_input` | 2 | Arguments, configuration, or required inputs failed validation | `invalid_arguments`, `invalid_input`, `input_missing`, `output_exists`, `engine_selection_empty`, `runtime_package_missing` |
| `degraded` | 3 | The command completed with one of these results. It skipped preflight gates. The local fleet runs degraded. A recorded process or route of a deployment fails its check. The fleet differs from its fleet file. The diagnostic bundle is partial | `gates_skipped`, `collection_partial`, `fleet_differs` |
| `error` | 4 | An operational failure or a stage deadline stopped the command. Alternatively, no router controls the fleet | `permission_denied`, `engine_http_error`, `operation_failed`, `stage_timeout`, `apply_conflict`, `follow_timeout`, `no_controller` |
| `interrupted` | 130 | The command received cancellation | `stage_cancelled`, `interrupted` |

## Result fields

| Field | Contract |
| --- | --- |
| `schema`, `schema_version` | `narwhal.command-result`, `1` |
| `command`, `operation` | Installed command and selected operation, such as `narwhal` and `deploy status` |
| `status`, `exit_code` | Status and matching exit code from the status table |
| `data` | Output of the selected operation |
| `artifacts` | References with `kind`, absolute `path`, and a `state` of `created`, `updated`, `existing`, or `missing` |
| `errors` | Entries with `code`, `message`, `command`, and optional `stage`, `engine`, `field`, and `context` |

`data` holds, for each operation:

| Operation | `data` |
| --- | --- |
| `narwhal dev` subcommands | `run`, the run directory, and the result `ask`, `watch` or `demo` prints |
| `narwhal deploy plan` | `run`, the run directory, and `stages`. Each stage holds its `stage` instance, whether it `runs` and its `reasons`. For a skipped stage, `unobserved` holds the live facts that `plan` could not observe without changing the target. `hosts` holds the problems of each host that has any, by host name. `notes` holds what the plan assumed, such as a restarted container whose check only `run` performs |
| `narwhal deploy run` | `run` and `run_id`. `ran` holds the stage instances that ran. On failure, `failed_stage` or `cancelled_stage` replaces it, with `also_failed` when other instances of a concurrent stage failed. The failure's error `context` holds `recovery`, the URL of its gate section. With `--trial`, `trial` holds the [trial result](deploy/07-Serve-and-Measure.md#running-the-initial-capacity-trial) of the last trial attempt: `passed`, `rates`, `series`, `ring`, and the `failure` of a failed trial. Each entry of `rates` holds its `rate_rps`, `offered`, `within_candidate_limits`, `attainment`, `required_attainment`, `client_schedule_valid`, `ttft_s` and `tpot_s` percentiles, `passed`, `reconciled` and `control`. `control` holds the `router`, `epoch` and `holder` that held control `before` and `after` the rate. Each entry of `series` holds its `series` and `passed` |
| `narwhal deploy status` | `run`, `run_id`, `locked`, `stages` and `live`. `locked` is true when another runner held the run. Then the command recorded nothing. Each stage holds its `stage`, `status`, `attempt` and `evidence` directory, and a failed stage's `failure` and `recovery`. Each `live` entry is a recorded process or route with its `key`, `stage`, `state` and `detail`. On SSH hosts, `unrecorded` lists each container of the run that the record does not name, with its `host`, `name`, `container` and whether it is `running`. It is null when a host did not answer the search |
| `narwhal deploy down` | `run`, and `processes`. Each process holds its `name`, `host` and whether it was `stopped`. An entry adds `removed_exited`, the IDs of its exited containers that `down` removed. When there were any, it also adds `removed_unrecorded`, the IDs of running containers whose start the run never recorded. The `monitoring` entry adds `removed`, the services whose recorded containers `down` removed. An entry has `host_left` true when the fleet file no longer names its recorded host and no host of the fleet holds it |
| `narwhal deploy plan`, `run`, `status`, `down` with `--target kubernetes` | The fields above, and `fleet`. `fleet` holds these fields of the `NarwhalFleet`: `namespace`, `name`, `uid` and `generation`. It also holds `observed_generation`, `stage`, `engines` and `serving`. It also holds the `Ready`, `Reconciling`, `Stalled` and `Stopped` `conditions`. `plan` and `run` add `managers`, the field managers other than `narwhal-cli` that own the fleet's spec. `run` adds `applied`. `run`, `status` and `down` add `evidence`. It holds what the export Jobs copied: `files`, `jobs`, `too_large`, `unnamed` and `complete`. If the Jobs stopped, it holds the `error` that stopped them. `status` with a `--run` directory that does not exist reads only the fleet. Then `run`, `run_id` and `evidence` are null and `live` is empty. Each of `stages` holds its `stage`, its `status`, the `passed` and `total` instances from the fleet's stage condition and counts, the condition's `message`, and a failed stage's `failure` and `recovery`. `run` holds no `ran`, and on a stall it holds `failed_stage`. `down` adds `stopped` and `deleted`. `--delete` deletes only a fleet that stopped within `--timeout`. An `apply_conflict` error's `context.fields` lists each `field` and `manager`. `follow_timeout` means the fleet was neither ready nor stalled, or not stopped, within `--timeout` |
| `narwhal deploy init`, `plan`, `run`, `status`, `down` with `--target local` | `run`, the run directory, or for a `run` that ends `ready` its `run-*` directory. `init` adds `fleet`, `template`, `template_sha256` and `downloaded`. `plan` adds `fleet`, `instance`, `stages` and `notes`. `instance` shows whether `run` rewrites the instance or reuses it. `run` adds `fleet`, `router`, `instance` and `downloaded`, or on failure `failed_stage`. `status` adds `state`, `generation`, `run_id`, `stages`, `live` and the fleet's `problems`, and the `run-*` directory of the fleet it reports. `down` adds `stopped`, the processes it stopped |
| `narwhal deploy discover` | `out`, the discovery directory, and `deployment_env`, the derived variables file |
| `narwhal deploy access` | `logs`, the log directory, and `hosts`, each with its `id` and `roles` |
| `narwhal deploy transfer-measure` | `out`, the measurement directory, and the contents of its `transfer-measure.json`: `prompt_tokens` and `engines` |
| `narwhal deploy cache-groups` | `out`, the evidence directory, and `groups`, each with its `id`, `representative` and `roles` |
| `narwhal deploy fabric` | `out`, the evidence directory, and on success the contents of its `fabric.json`: `inputs`, `budgets` and `edges` |
| `narwhal fleet status` | `action`, `target`, `run`, `at`, `finished_at`, `outcome`, `routers`, `router`, `lease`, `membership` and `differences`. Each entry of `routers` holds its `url`, whether it `answered`, `ready`, `control_ready` and `reason`. `router` is the lease holder that answered. `lease` holds its `epoch` and `holder`. `membership` holds its `generation` and `engines`. Each engine holds its `engine`, `role`, `state`, `accepts_new`, `ejected`, `draining`, `quarantined` and `leaving`. Each entry of `differences` holds its `engine` and `difference`. `differences` is null without a run directory. On Kubernetes the result adds `nonce` and `namespace` |
| `narwhal fleet watch` | `target`, `run`, `router` and the frame of [`narwhal dev watch`](dev/Live-View.md): `status`, `engines`, `ttft_s`, `tpot_s`, `requests_per_second`, `output_tokens_per_second`, `served`, `failed`, `unserved`, `role_switches`, `recent_switches`, `controller` and `window_s`. `router` is the lease holder that answered the last reading. `window_s` is null when a takeover came between the two readings |
| `narwhal fleet drain`, `readmit`, `reset` | `action`, `target`, `run`, `at`, `finished_at`, `outcome`, `router`, `changes` and `differences`. Each change holds its `engine`, `action`, `outcome`, `router`, `error` and the engine's state `after`. `differences` holds what still differs from the fleet file. On Kubernetes the result adds `nonce` and `namespace` |
| `narwhal config` actions | The `narwhal.effective-config` document |
| `narwhal diagnostics collect` | `bundle`, `manifest`, `collection_status`, and the `sources` count |
| `narwhal-engine` actions | `runs`, the launch directories |
| `narwhal-engine inspect-host` | `out`, the evidence directory, and on success `role` and `passed` |
| `narwhal-engine probe` | `out`, the evidence directory, `runs`, the launch directory, and on success `role` and `passed` |
| `narwhal-profile` | `engines`, the selected engine IDs |
| `narwhal-check` preflight | `failed`, `skipped`, `warnings`, [`hca_unchecked`](cli/Check.md#same-host-hca-path), `pairs`, and [`first_token_calibration`](cli/Check.md#the-calibration-gate) |
| `narwhal-check --verify-evidence` | `failed` |
| `narwhal-check --print-example-config` | The packaged example fleet configuration |
| `narwhal-check --print-contract-versions` | The versioned interface registry |

## Redaction

JSON results and diagnostics redact:

- the values of environment variables whose names hold `KEY`, `TOKEN`, `PASSWORD`, `PASSWD`, `SECRET`, `CREDENTIAL` or `AUTHORIZATION`, matching a value shorter than four characters only as a whole word
- credential fields in snake case or camel case, such as `engine_key` and `engineKey`, unless they hold a number with a fraction, a boolean or null
- the value of the variable that a credential `*_env` field names, such as `api_key_env`
- the argument after a credential option, such as `--api-key`
- HTTP URL credentials
- bearer values, and basic values after an `Authorization` label or a capitalised `Basic`
- credential query parameters
- the value assigned to a name that ends in `key`, `token`, `password`, `passwd`, `secret`, `credential` or `authorization` in any case, such as `PGPASSWORD=<value>`, `accessToken=<value>` or `--api-key=<value>`, unless the value is a number with a fraction

A [diagnostic bundle](Diagnostic-Bundles.md#content-policy) also redacts credential fields of any type, the variable that any `*_env` field names and every basic value, and it ends free text at a labelled credential.

## Validating a result

```python
import json
from narwhal.contracts import COMMAND_RESULT, validate_document

with open("check-result.json") as source:
    result = json.load(source)
validate_document(result, COMMAND_RESULT)
```

## Schema versions

`narwhal-check --print-contract-versions` lists the result schema with the persisted interfaces, as [Interface versions and compatibility](telemetry/05-Compatibility.md) describes. A new `data` field or error code keeps the current schema version. An incompatible envelope change gets a new version.
