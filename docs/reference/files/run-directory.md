---
description: Layout of a run directory on SSH hosts, Kubernetes and the local target, and the evidence files of each stage.
type: reference
---

# Run directory

A run directory contains one fleet's run record and each deployment stage's evidence. Find the directory of your target under [Location](#location), then follow the record to the files of a stage as in [Locate the files of a failed stage](#locate-the-files-of-a-failed-stage). The rest of the page lists the layout on each target and the files of each stage. For the fields of the record, see [Run record and deployment status](run-record.md). For the stages, see [Deployment stages](../stages.md).

## Location

`--run` sets the run directory. `narwhal deploy run` creates it with mode `0700`.

| Target | Default |
| --- | --- |
| SSH hosts | `.narwhal/runs/<name>`, where `<name>` is `spec.ssh.monitoring.fleetName` |
| Kubernetes | `.narwhal/runs/<namespace>`, where `<namespace>` is `metadata.namespace` |
| Local | `runs/dev` |

When the fleet file sets no valid fleet name or namespace, the default on SSH hosts and Kubernetes is `.narwhal/runs/first-fleet`.

A run directory serves one target. The runner rejects a directory that contains files but no run record, and a directory whose record is of another target.

## Locate the files of a failed stage

`narwhal deploy status` reports each stage entry of `run.json`: its key, its status, the number of its latest attempt and its attempt directory. A failed entry adds its failure message and a recovery page. On an interactive terminal, the SSH target shows them as a table. Otherwise, the command prints one line for each entry. From a fleet whose `slo.tpotS` was below the decode speed of its engines, so that `preflight` failed on the router host `node-1`:

```text
preflight[node-1]: failed, attempt 8, <run directory>/stages/preflight/node-1/attempt-8
  node-1: run preflight exited 1: 8 gate(s) failed, 0 skipped; inspect <run directory>/stages/preflight/node-1/attempt-8/logs/node-1.log
  Recovery: https://athrael-soju.github.io/Narwhal/measure/preflight/#run-preflight
```

The line comes from this entry of `stages` in `run.json`, shown here with only the fields that the line uses:

```json
"preflight[node-1]": {
  "status": "failed",
  "attempt": 8,
  "directory": "stages/preflight/node-1/attempt-8",
  "failure": {
    "message": "node-1: run preflight exited 1: 8 gate(s) failed, 0 skipped; inspect <run directory>/stages/preflight/node-1/attempt-8/logs/node-1.log",
    "recovery": "measure/preflight.md#run-preflight",
    "context": {
      "host": "node-1",
      "exit_status": 1,
      "log": "<run directory>/stages/preflight/node-1/attempt-8/logs/node-1.log"
    }
  }
}
```

When a step in the host image failed, `context` contains `host`, `exit_status` and `log`, the path of the log. A failed SSH command has `host`, `operation` and `log`, and one that timed out also has its time limit in `budget_seconds`. `directory` is relative to the run directory. Open it and look for the `preflight` files listed in your target's stage table: `host/preflight-evidence.json`, and on SSH hosts `logs/<host>.log` with the output of every command of the attempt. The `outputs` list of a failed entry is empty, so list the directory to see what the attempt wrote. The evidence file is there when `narwhal-check` ran to the end and reported failed gates, with `status` `failed`. Attempt 7 keeps its files in `stages/preflight/node-1/attempt-7`.

## Common layout

These entries are the same on every target. On the local target they are under `run-<id>/launch/`.

| Entry | Content |
| --- | --- |
| `run.json` | The run record. |
| `run.lock` | Lock file the runner locks while it runs. |
| `run.salt` | Secret salt that keys the digests of the record. |
| `stages/<stage>/attempt-<n>/` | Attempt directory of a stage that runs once. |
| `stages/<stage>/<instance>/attempt-<n>/` | Attempt directory of a stage that runs once for each host, engine, cache group, edge or router host. |

Each attempt has its own directory, created with mode `0700`, and an earlier attempt keeps its files. The run record lists every file of the latest attempt with its keyed digest, size and mode.

An attempt directory can contain these files beside the evidence of its stage:

| File | Content |
| --- | --- |
| `command.log` | Output of a stage that runs one local command. |
| `<log>.<token>.stage.json` | Record of a supervised helper process: its command, time budget, process IDs, state and cleanup. |
| `<log>.<token>.stdout`, `<log>.<token>.stderr`, `<log>.<token>.result.json` | Output streams and result of that helper. |

## SSH hosts

The run directory is on the workstation.

| Entry | Content |
| --- | --- |
| `deployment-status.json` | The deployment status document. |
| `fleet/actions.jsonl` | Log of the `drain`, `readmit` and `reset` actions of `narwhal fleet` that used this run directory. See [Fleet action log](command-results.md#fleet-action-log). |
| `live/<instance>/<host>.log` | SSH log of the live probes that `plan`, `status` and `run` make outside a stage. |
| `logs/<host>.log` | SSH log of `narwhal deploy shell --run`. |
| `stages/.../attempt-<n>/logs/<host>.log` | SSH log of every command that the attempt ran on a host. |

Each host keeps the files of the run under `Narwhal-deploy/<run id>/` in the home directory of the SSH user:

| Entry on the host | Content |
| --- | --- |
| `runs/deployment/env/.env.<role>` | Environment file for one role on this host. Router, witness and sidecar containers cannot read it. |
| `runs/deployment/credentials/<process>/` | One file per credential variable for this process. Each container mounts its own credential directory read-only at `/narwhal-credentials`. |
| `runs/deployment/fleet.json` | Router fleet file that the `roles` stage copied, on a router host. |
| `runs/deployment/attestation.key` | Attestation key of the fleet, derived from `routerToken`, on an engine or router host. |
| `runs/deployment/profiling-limits.json` | Profiling limits, on a router host. See [Profile and calibration files](profiles.md). |
| `runs/deployment/deployment-status.json` | Deployment status, on a router host. |
| `runs/deployment-tools/` | Helper scripts of the engine backend, on an engine host. |
| `config/engine-launch.<role>.json` | Launch settings of each engine role of the host. |
| `runs/deploy/<run id>/stages/...` | Attempt directories of the stages that run on the host, at the same relative paths as on the workstation. |
| `witness/lease.json` | State file of the lease witness, on the witness host. See [Router state files](router-state.md#witness-state-file). |

The launch directory of an engine is `runs/deploy/<run id>/stages/engine-prepare/<role>/attempt-<n>/launch` on its host. Its `credentials/` directory contains the engine API key, which the engine container mounts read-only. Router and witness containers cannot access engine launch directories through their mounts. Each sidecar mounts the launch directory for its own engine. The engine commands of later stages write their records there, and each stage copies the files in the table below back to its attempt directory on the workstation.

### Files of each stage

`<role>` is an engine role such as `engine-1`. Every attempt directory also contains `logs/`.

| Stage | Instance | Files in the attempt directory |
| --- | --- | --- |
| `access` | Host | `hostname.txt` |
| `images` | Host | `images.json`: the release, the platform, and the reference and ID of each pulled image |
| `model` | | `staged.json`: the checkpoint tree digest and the status digest of each model directory on each host |
| `discover` | | `config/hosts.local.json`, `config/fleet.json`, `config/engine-launch.local.json`, `config/engine-launch.sources.json`, `config/deployment.env`; `discovery/topology.json`, `discovery/manifest.json`, `discovery/hosts.json`, `discovery/engine-launch.json`, and for each role `discovery/<role>.json`, `discovery/<role>-checkpoint.json` and `discovery/<role>-inputs.json` |
| `roles` | Host | `roles/<host>/` for every host, with the files that the host receives: `.env.<role>`, `engine-launch.<role>.json`, the helper scripts, `fleet.local.json` and `profiling-limits.json` |
| `engine-inspect` | Engine | `inspection/`, with `host-inspection.json` and `inspection.log` |
| `engine-prepare` | Engine | `launch.json`, the launch plan |
| `engine-check` | Engine | `checked.json`, `image-check.log` |
| `engine-start` | Engine | `container.id`, `container-start.json`, and `engine.log` when the start failed |
| `engine-probe` | Engine | `probe/`, with `probe.json`, `health.txt`, `version.json`, `models.json` and, for some backends, `metrics.txt` and `completion.json` |
| `cache-capture` | Engine | `cache-layout.json` |
| `transfer-measure` | Engine | `transfer/before.prom`, `transfer/after.prom`, `transfer/transfer.json` |
| `cache-groups` | | `cache-groups.json` |
| `fabric-budget` | Cache group | `budget/budget.json` with copies of its inputs |
| `fabric-edge` | Edge | `edge-results.json`, `edge/<sample>/` |
| `fleet-inventory` | Router host | `inventory.json`: the engines, model and roles of the installed fleet file and its SHA-256 |
| `attest-capture` | Engine | `published-attestation.json`, `attestation/` with `engine-attestation.json` and the captures behind it |
| `sidecar-start` | Engine | Only `logs/`. The sidecar writes `sidecar-<number>.log` and `sidecar-<number>.env` in the attempt directory on the host. |
| `sidecar-verify` | Engine | `check/`, the sidecar's verification evidence |
| `finalize-fleet` | Router host | `host/fleet.json`, the fleet file with the engine contract |
| `profile` | | `fleet.json`, the fleet file that the sweep used; `host/` with `fleet.json`, `profiles.json` and `profiles.samples.json` |
| `calibrate` | | `host/` with `fleet.json`, `first-token-calibration.json` and, when an earlier calibration was reused, `calibration-base.json` |
| `fleet-limits` | | `fleet.json`, the fleet file that the routers load, with `profiles.json`, `profiles.samples.json` and `first-token-calibration.json` |
| `preflight` | Router host | `host/preflight-evidence.json` |
| `witness-start` | | `witness.json` |
| `router-start` | Router host | `router.json`, `overhead.json`, and router responses under `router/`. On the router host, the attempt directory also holds `journal.jsonl`, rotated `journal.jsonl.1`, `router.log`, and `router.env`. |
| `load-balancer` | | `haproxy.cfg`, and `haproxy.log` on the host when the start failed |
| `trial` | | See [Capacity trial files](capacity-trial.md) |

For the fields of the attestation, cache, fabric and transfer files, see [Attestation and fabric evidence](evidence.md). For the profile and calibration files, see [Profile and calibration files](profiles.md). For `journal.jsonl`, see [Request journal](journal.md).

## Kubernetes

The controller keeps the run directory of a fleet on the state volume, at `runs/<namespace>/<fleet UID>/`. It deletes the directories of earlier fleets of the namespace beyond `spec.retainRuns`. See [Kubernetes controller](../../concepts/kubernetes-controller.md).

The run directory on the workstation follows one fleet. The `narwhal deploy` commands of the Kubernetes target copy `run.json` and the attempt directories from the state volume into it through an export Job. An export never replaces a file other than `run.json`.

| Entry on the workstation | Content |
| --- | --- |
| `kubernetes-fleet.json` | Fleet that the directory follows: `namespace`, `name`, `uid` and `context`. A fleet with another UID needs a new run directory. |
| `kubernetes-export.json` | Attempt numbers already copied, by stage directory. |
| `fleet/actions.jsonl` | Log of the `drain`, `readmit` and `reset` actions of `narwhal fleet` that used this run directory. See [Fleet action log](command-results.md#fleet-action-log). |
| `kubectl/<time>-<pid>/` | Logs of the `kubectl` calls of one command. |
| `live/` | Logs of live probes. |
| `run.json`, `stages/` | Copied from the state volume. |

`run.lock`, `run.salt`, `credential.json` and `controller-key-check.json` never leave the state volume.

The run directory on the state volume also contains `deployment-status.json`, `model-tree.json` with the checkpoint tree digest the first `discover` pinned, and `stale-inventory.json`.

### Files of each stage

| Stage | Files in the attempt directory |
| --- | --- |
| `access` | `access.json` |
| `discover` | `inspection/` with `topology.json`, and for each role `<role>.json`, `<role>-checkpoint.json` and `<role>/` with the files of its inspection Job; `config/` with `fleet.json`, `engine-launch.json`, `engine-launch.sources.json`, `deployment.env` and `topology.env`; `package/` with `fleet.json`, `profiling-limits.json` and, for each node, `<node>/` with `.env.<role>`, `engine-launch.<role>.json` and the helper scripts |
| `engine-prepare` | `launch/` with `launch.json` and `kubernetes.json` |
| `install` | `objects.json`, the applied objects with their credentials redacted; `statefulset.json` |
| `engine-start` | `pod.json` |
| `engine-check` | `checked.json` |
| `cache-capture` | `published/cache-layout.json`, `cache-layout.json` |
| `transfer-measure` | `transfer/` |
| `cache-groups` | `cache-groups.json` |
| `fabric-budget` | `budget/` |
| `fabric-edge` | `edge-results.json`, `edge/` |
| `attest-capture` | `attestation/` with `engine-attestation.json` and the captures behind it |
| `sidecar-verify` | `verify/`, the sidecar's verification evidence |
| `finalize-fleet` | `host/fleet.json` |
| `profile`, `calibrate` | `host/` |
| `fleet-limits` | `fleet.json` with the profile and calibration files |
| `preflight` | `host/preflight-evidence.json` |
| `router-start` | `objects.json`, `router.json`, `router/` with the router's responses, and `readmit/` when the routers readmit restarted engines |

A stage that runs a gate Job keeps the Job's log in `logs/<job>.log`.

## Local target

`--run` sets the fleet's directory, `runs/dev` by default. Each start of the fleet from a stopped state creates a new `run-<id>` directory in it, where `<id>` is 12 hexadecimal digits. For the commands, see [Running a local fleet](../../deploy/local.md).

| Entry | Written by | Content |
| --- | --- | --- |
| `fleet.yaml` | `deploy init` | The NarwhalFleet of the local fleet. |
| `assets/` | `deploy init`, `deploy run` | Downloaded engine build and model. |
| `lifecycle.lock` | | Lock of the fleet's lifecycle commands. |
| `instance.json`, `template.json`, `fleet.json`, `engine-launch.json` | `deploy run` | Resolved settings of the instance, the dev template, the router fleet file and the engine launch file. |
| `lifecycle.json` | `deploy run`, `deploy down` | State of the fleet: `schema_version`, the current `run` directory, `phase` and the started `processes`. |
| `router-token` | `deploy run` | Router control token, written when `NARWHAL_ROUTER_TOKEN` is unset. |
| `attestation-key` | `deploy run` | Attestation key that the sidecars sign with and the router verifies with. |
| `run-<id>/` | `deploy run` | Files of one start. |

A `run-<id>` directory contains these entries:

| Entry | Content |
| --- | --- |
| `launch/` | Run record and attempt directories, in the common layout. |
| `fleet.json` | Fleet file that the router loads. |
| `journal.jsonl`, `journal.jsonl.1` | Router request journal and rotated archive. |
| `router-state.json` | State handoff of the router. |
| `teardown.json` | Written by `deploy down`: the time, the processes stopped and the errors. |
| `up-memory.jsonl` | GPU memory samples taken during a start of launched engines. |

A fleet of llama.cpp engines deletes its earlier `run-<id>` directories when it starts a new one.

| Stage | Files in the attempt directory |
| --- | --- |
| `package` | `fleet.json`, and `<engine>.selected.json` for each launched engine |
| `engine-prepare` | `<engine>/`, the launch directory with `launch.json` |
| `engine-check` | `<engine>.log`, `<engine>.command.json` |
| `engine-start` | `native-start.log` or `native-start-shared.log`, with its `.command.json`. For llama.cpp engines, `<engine>.log` and `<engine>.command.json` of each engine and `slot-files/` |
| `attest-capture` | `attest-<number>.log` and `attest-<number>.command.json` when the stage captured the attestation. The attestation is in the launch directory of the engine |
| `sidecar-start` | `sidecar-<number>.log`, `sidecar-<number>.command.json` |
| `finalize-fleet` | `fleet.json` |
| `profile` | `fleet.json`, `profiles.json`. For launched engines, also `profile-<p>p<d>d.fleet.json` and `profiles-<p>p<d>d.json` for each measured split of prefill and decode engines, with the log and command record of each run |
| `router-start` | `router.log`, `router.command.json` |
| `verify` | `routed.json` for llama.cpp engines. Otherwise `kv.json`, `preflight.log`, `preflight.command.json`, `completion.json` and `<name>-metrics.txt` |

`narwhal deploy down --target local --delete` deletes the whole directory.
