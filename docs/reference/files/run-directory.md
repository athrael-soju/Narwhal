---
description: Layout of a run directory on SSH hosts, Kubernetes and the local target, and the evidence files of each stage.
type: reference
---

# Run directory

`narwhal deploy` stores the state, logs and output files of a deployment in a run directory. Use this page to find the logs of a failed stage or a file that a stage produced. For the fields of `run.json`, see [Run record and deployment status](run-record.md). For a description of each stage, see [Deployment stages](../stages.md).

## Location

Use `--run` to specify the run directory. `narwhal deploy run` creates it with mode `0700`.

| Target | Default |
| --- | --- |
| SSH hosts | `.narwhal/runs/<name>`, where `<name>` is `spec.ssh.monitoring.fleetName` |
| Kubernetes | `.narwhal/runs/<namespace>`, where `<namespace>` is `metadata.namespace` |
| Local | `runs/dev` |

On SSH hosts and Kubernetes, the default is `.narwhal/runs/first-fleet` if the fleet file does not set a valid fleet name or namespace.

A run directory can be used with only one target. Narwhal rejects a directory that was created for another target, and a directory that contains files but no run record.

## Locate the files of a failed stage

Run `narwhal deploy status` to find the attempt directory and log of a failed stage. For each stage, the command prints the status, the latest attempt and its directory. Failed stages also include the error message and a link to the recovery steps. SSH deployments show a table on an interactive terminal.

In the following example, `preflight` failed on the router host `node-1` because the engines could not meet `slo.tpotS`:

```text
preflight[node-1]: failed, attempt 8, <run directory>/stages/preflight/node-1/attempt-8
  node-1: run preflight exited 1: 8 gate(s) failed, 0 skipped; inspect <run directory>/stages/preflight/node-1/attempt-8/logs/node-1.log
  Recovery: https://athrael-soju.github.io/Narwhal/measure/preflight/#run-preflight
```

The command reads this information from `stages` in `run.json`. The following excerpt shows the relevant fields:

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

`directory` is relative to the run directory. The fields in `context` depend on what failed:

| Failure | Fields |
| --- | --- |
| Step in the host image | `host`, `exit_status`, `log` |
| SSH command | `host`, `operation`, `log` |
| SSH command that timed out | `host`, `operation`, `log`, `budget_seconds` |

To investigate the failure:

1. On SSH hosts, open `logs/<host>.log` in the attempt directory. It contains the output of every command of the attempt.
2. Check the output files of the stage, listed below for each target. For `preflight`, `host/preflight-evidence.json` contains the failed gates if `narwhal-check` ran to completion.

The `outputs` list in `run.json` is empty for failed stages, so list the directory to see which files exist. Earlier attempts keep their own directories, such as `stages/preflight/node-1/attempt-7`.

## Common layout

All targets use the following layout. On the local target, it is located in `run-<id>/launch/`.

| Entry | Content |
| --- | --- |
| `run.json` | The run record. |
| `run.lock` | Lock that prevents concurrent runs. |
| `run.salt` | Secret salt for the digests in the run record. |
| `stages/<stage>/attempt-<n>/` | Attempt directory of a stage that runs once. |
| `stages/<stage>/<instance>/attempt-<n>/` | Attempt directory of a stage that runs once for each host, engine, cache group, edge or router host. |

Attempt directories have mode `0700` and are kept when a stage runs again. For the latest attempt, the run record lists the keyed digest, size and mode of each file.

In addition to the output files of the stage, an attempt directory can contain:

| File | Content |
| --- | --- |
| `command.log` | Output of a stage that runs one local command. |
| `<log>.<token>.stage.json` | Record of a supervised helper process: its command, time budget, process IDs, state and cleanup. |
| `<log>.<token>.stdout`, `<log>.<token>.stderr`, `<log>.<token>.result.json` | Output streams and result of that helper. |

## SSH hosts

The run directory is on the workstation and contains the following additional entries:

| Entry | Content |
| --- | --- |
| `deployment-status.json` | The deployment status document. |
| `live/<instance>/<host>.log` | SSH log of the live probes that `plan`, `status` and `run` make outside a stage. |
| `logs/<host>.log` | SSH log of `narwhal deploy shell --run`. |
| `stages/.../attempt-<n>/logs/<host>.log` | SSH log of every command that the attempt ran on a host. |

Each host stores its files in `Narwhal-deploy/<run id>/` in the home directory of the SSH user:

| Entry on the host | Content |
| --- | --- |
| `runs/deployment/env/.env.<role>` | Environment variables of each role on the host. Hidden from router, witness and sidecar containers. |
| `runs/deployment/credentials/<process>/` | Credentials of the router, witness or attestation sidecar container, one file for each variable. Each container mounts only its own directory, read-only, at `/narwhal-credentials`. |
| `runs/deployment/fleet.json` | Router fleet file that the `roles` stage copied, on a router host. |
| `runs/deployment/attestation.key` | Attestation key of the fleet, on an engine or router host. Contains `attestationKey` from the secrets file, or a key derived from `routerToken` if it is not set. |
| `runs/deployment/profiling-limits.json` | Profiling limits, on a router host. See [Profile and calibration files](profiles.md). |
| `runs/deployment/deployment-status.json` | Deployment status, on a router host. |
| `runs/deployment-tools/` | Helper scripts of the engine backend, on an engine host. |
| `config/engine-launch.<role>.json` | Launch settings of each engine role of the host. |
| `runs/deploy/<run id>/stages/...` | Attempt directories of the stages that run on the host, at the same relative paths as on the workstation. |
| `witness/lease.json` | State file of the lease witness, on the witness host. See [Router state files](router-state.md#witness-state-file). |

### Engine launch directory

The launch directory of an engine is located on its host at `runs/deploy/<run id>/stages/engine-prepare/<role>/attempt-<n>/launch`. Later engine stages also write their files there. Each stage then copies the files listed below to its attempt directory on the workstation.

The `credentials/` subdirectory contains the engine key, which the engine container mounts read-only. Launch directories are hidden from router and witness containers. A sidecar can access only the launch directory of its engine.

### Files of each stage

`<role>` is an engine role such as `engine-1`. Every attempt directory also contains `logs/`.

| Stage | Instance | Files in the attempt directory |
| --- | --- | --- |
| `access` | Host | `hostname.txt` |
| `images` | Host | `images.json`: the release, the platform, and the reference and ID of each pulled image |
| `model` | | `staged.json`: the checkpoint tree digest and the status digest of each model directory on each host |
| `discover` | | `config/hosts.local.json`, `config/fleet.json`, `config/engine-launch.local.json`, `config/engine-launch.sources.json`, `config/deployment.env`; `discovery/topology.json`, `discovery/manifest.json`, `discovery/hosts.json`, `discovery/engine-launch.json`, and for each role `discovery/<role>.json`, `discovery/<role>-checkpoint.json` and `discovery/<role>-inputs.json` |
| `roles` | Host | `roles/<host>/` for every host, with the files that the host receives: `.env.<role>`, `engine-launch.<role>.json`, the helper scripts, `fleet.local.json`, `profiling-limits.json` and `attestation.key` |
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
| `router-start` | Router host | `router.json`, `overhead.json`, `router/` with the router's responses. The router writes `journal.jsonl`, `router.log` and `router.env` in the attempt directory on the host. |
| `load-balancer` | | `haproxy.cfg`, and `haproxy.log` on the host when the start failed |
| `trial` | | See [Capacity trial files](capacity-trial.md) |

For the fields of the attestation, cache, fabric and transfer files, see [Attestation and fabric evidence](evidence.md). For the profile and calibration files, see [Profile and calibration files](profiles.md). For `journal.jsonl`, see [Request journal](journal.md).

## Kubernetes

The controller stores the run directory on the state volume, at `runs/<namespace>/<fleet UID>/`. `spec.retainRuns` sets how many directories of earlier fleets in the namespace it keeps. See [Kubernetes controller](../../concepts/kubernetes-controller.md).

`narwhal deploy` uses an export Job to copy `run.json` and the attempt directories to a run directory on the workstation. Exports update `run.json` but do not overwrite other files. Each workstation directory can be used with only one fleet.

| Entry on the workstation | Content |
| --- | --- |
| `kubernetes-fleet.json` | Fleet that the directory follows: `namespace`, `name`, `uid` and `context`. A fleet with another UID needs a new run directory. |
| `kubernetes-export.json` | Attempt numbers already copied, by stage directory. |
| `kubectl/<time>-<pid>/` | Logs of the `kubectl` calls of one command. |
| `live/` | Logs of live probes. |
| `run.json`, `stages/` | Copied from the state volume. |

The following files exist only on the state volume:

- `run.lock`, `run.salt`, `credential.json` and `controller-key-check.json`, which are never exported.
- `deployment-status.json`.
- `model-tree.json`, with the checkpoint tree digest recorded by the first `discover` stage.
- `stale-inventory.json`.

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

Stages that run a gate Job store its log in `logs/<job>.log`.

## Local target

The run directory of a local fleet is `runs/dev` by default. Each time you start a stopped fleet, Narwhal creates a `run-<id>` subdirectory, where `<id>` is 12 hexadecimal digits. For the commands, see [Running a local fleet](../../deploy/local.md).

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
| `journal.jsonl` | Request journal of the router. |
| `router-state.json` | State handoff of the router. |
| `teardown.json` | Written by `deploy down`: the time, the processes stopped and the errors. |
| `up-memory.jsonl` | GPU memory samples taken during a start of launched engines. |

For llama.cpp engines, each start deletes the earlier `run-<id>` directories.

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

To delete the entire run directory, run `narwhal deploy down --target local --delete`.
