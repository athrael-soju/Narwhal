---
description: How narwhal deploy reruns only the stages affected by a change and reuses profiling and calibration results from earlier runs.
type: concept
---

# Deployment stages and reuse

`narwhal deploy run` deploys a fleet in stages and records the result of each one. When you run it again, only the stages affected by a change rerun. For example, a new TTFT target restarts the routers but does not profile the engines again.

On SSH hosts, a new run directory also reuses profiling and calibration results from an earlier run on the same engine hosts. This is enabled by default.

## Preview a deployment

Use `narwhal deploy plan` to see which stages will run and why:

```bash
narwhal deploy plan
```

The command starts nothing. Each stage that will run has a reason, such as `slo changed` or `attempt 2 failed`.

Some stages depend on the output of an earlier stage that will rerun. The plan shows such a stage as keeping its result and lists the output it depends on. The stage reruns only if that output changes during the run.

For the steps and all reasons, see [Rerunning a deployment](../deploy/rerun.md).

## What reruns a stage

Narwhal tracks the inputs and outputs of each stage as facts. A stage reruns when one of its facts changes. The following table lists common changes on SSH hosts:

| Change | Fact | Stages that rerun |
| --- | --- | --- |
| SLO targets or router settings | `slo` | `fleet-limits`, `preflight`, `router-start` |
| Profiling sweep or fit limits | `profiling` | `profile`, `fleet-limits`, `preflight`, `router-start` |
| Calibration settings | `calibration` | `calibrate`, `fleet-limits`, `preflight`, `router-start` |
| Engine image, model or launch settings | `discovery` | `discover` and all later stages |
| Narwhal release | `release` | `images` and all later stages except `profile` and `calibrate` |
| Profiling method in a new release | `profile_method` | `profile`, `fleet-limits`, `preflight`, `router-start` |
| Calibration method in a new release | `calibration_method` | `calibrate`, `fleet-limits`, `preflight`, `router-start` |
| Container mounts in a new Narwhal CLI version | `container_mounts` | `witness-start`, `sidecar-start`, `router-start` |
| Missing role file on a host | `role_files` | `roles` on that host |

`trial` also reruns after the SLO, profiling and calibration changes when `--trial` is set. For every fact and target, see [Deployment stages](../reference/stages.md).

A stage also reruns if:

- It has not run yet, or its last attempt did not pass.
- One of its output files is missing or was modified. Later stages that depend on the file also rerun.
- A Narwhal upgrade changed the stage definition.
- A process or object that it started is missing.

Stages that run once per host or engine are evaluated separately for each one. A change to one engine does not rerun these stages for the others.

## Upgrade without new measurements

A new Narwhal release does not invalidate `profile` and `calibrate` results. Each stage reruns only if the release changes its measurement method version. Both stages rerun if you also change the engine image, launch settings, model or hosts.

## Reuse results from an earlier run

When a stage has no valid result in the current run directory, Narwhal can copy the result from another run. On SSH hosts, `profile` and `calibrate` support reuse.

By default, `narwhal deploy run` and `narwhal deploy plan` on SSH hosts select the most recent run on the same engine hosts from the sibling run directories. To select a different run, use `--reuse-from`:

```bash
narwhal deploy run --reuse-from .narwhal/runs/<fleet>
```

On Kubernetes, set `spec.reuseFrom`. Local fleets do not support reuse.

A result is reused only if:

- The stage passed in the earlier run and its definition has not changed.
- All facts that the stage depends on match, except those that identify the run.
- The host hardware, drivers and network interfaces match.
- The output files have not been modified.

If a check fails, the stage runs and reports `reuse of run <id> blocked:` with each mismatch. Narwhal does not try an older run. A reused result keeps the time of the original measurement.

## Live checks

Some facts can change outside a deployment, such as a running process or a network route. `narwhal deploy run` and `narwhal deploy status` check them against the live fleet:

| Result | Description |
| --- | --- |
| Unchanged | The recorded value is still valid. |
| Changed | Stages that depend on the fact rerun. |
| Gone | The process or object is missing, so the stage that created it reruns. |
| Restarted and checked | The process restarted and passed its check. The stage keeps its result, and later stages that depend on the process identity rerun. |
| Restarted, not checked | The process restarted. `run` checks it and reruns the stage if the check fails. |
| Not observed | The fact cannot be checked until another stage passes. |
| Held | Kubernetes only. A node is unavailable, so its network route is checked after the node returns. |

On Kubernetes, the controller accepts a recorded network route for 1800 seconds before it checks the route again. See [Kubernetes controller](kubernetes-controller.md) and [Checking fleet state](../operate/state.md).

If a stage cannot use an earlier result, the run returns to the stage that produced it. Each fact can trigger this once per run. A second time fails the run.

## Interrupted runs

Run `narwhal deploy run` again to resume after an interruption or failure. Completed stages keep their results.

| Event | Attempt status | Next run |
| --- | --- | --- |
| `Ctrl+C` or `SIGTERM` | `cancelled` | Reruns the stage. |
| Stage exceeds its [time limit](../reference/configuration/narwhalfleet.md) | `timeout` | Reruns the stage. |
| `narwhal deploy` exits unexpectedly | `interrupted` | Stops leftover helper processes and reruns the stage. If a process cannot be stopped, the run fails and lists it. |

On Kubernetes, the controller resumes an interrupted attempt if its Jobs still exist and its inputs have not changed.

Only one `narwhal deploy run` can use a run directory at a time. A second one fails while the first is running. A lock left by a process that has exited is released automatically.

## Run records

`run.json` in the run directory records the status, reasons, facts and output files of each stage. Each attempt writes its output to `stages/<stage>/<instance>/attempt-<n>`, or `stages/<stage>/attempt-<n>` for stages that run once. Digests of inputs and output files are keyed with the secret in `run.salt`.

For all fields, see [Run record and deployment status](../reference/files/run-record.md). For the directory layout, see [Run directory](../reference/files/run-directory.md). To resolve a failed stage, see [Deployment stages](../troubleshooting/deploy.md) in Troubleshooting.
