---
description: The measurements of a deployment, the stage that runs each and the guide for running one alone.
---

# Measure

## Measurements and their stages

On SSH hosts and on Kubernetes, `narwhal deploy run` takes these measurements in this order, each in a stage of its own. The third column names the command that repeats a measurement outside a deployment:

| Stage | Measurement | Standalone command | Guide |
| --- | --- | --- | --- |
| `cache-capture` | The live cache layout of each engine, for backends that capture it | `narwhal-engine capture-cache` | [Qualifying the transfer fabric](../deploy/fabric.md) |
| `transfer-measure` | The size of a KV handoff of each engine, for backends whose handoffs are measured | `narwhal deploy transfer-measure`, on SSH hosts | [Qualifying the transfer fabric](../deploy/fabric.md) |
| `cache-groups` | The cache-equivalence groups | `narwhal deploy cache-groups`, on SSH hosts | [Qualifying the transfer fabric](../deploy/fabric.md) |
| `fabric-budget`, `fabric-edge` | The bandwidth that each group's handoffs need and a sample of each directed edge between engine hosts | `narwhal deploy fabric`, on SSH hosts | [Qualifying the transfer fabric](../deploy/fabric.md) |
| `profile` | The prefill and decode curves of each idle engine | `narwhal-profile` | [Profiling engines](profiling.md) |
| `calibrate` | The first-token time of every directed engine pair | `narwhal-check --calibrate-first-token` | [Running preflight and calibration](preflight.md) |
| `fleet-limits` | No measurement. The stage sets the first-token deadline from the calibrated candidate and writes the fleet file that the routers load | None. Set the deadline in the router fleet file by hand | [Running preflight and calibration](preflight.md#set-the-deadline) |
| `preflight` | The preflight gates, with a KV handoff across every directed engine pair | `narwhal-check` | [Running preflight and calibration](preflight.md) |
| `trial` | The share of requests within the latency limits at each offered rate. The stage runs on SSH hosts, and only with `--trial` | `python -m narwhal.deployment.load_trial`, for the load client alone | [Running a capacity trial](capacity-trial.md) |

The stage graph of a local fleet has the `profile` stage and none of the other stages in the table. For the stage order and the facts that rerun a stage, see [Deployment stages](../reference/stages.md).

`--until` stops a run after the stage that it names. This command runs an SSH deployment up to the profiles and leaves calibration and preflight for a later run:

```bash
narwhal deploy run --until profile
```

A later run repeats a measurement only when a fact that it depends on changed. See [Rerunning a deployment](../deploy/rerun.md).

## Guides

<div class="grid cards" markdown>

-   [Profiling engines](profiling.md)

    ---

    Measure, refit, merge and copy engine profiles with `narwhal-profile`.

-   [Running preflight and calibration](preflight.md)

    ---

    Run the preflight gates, save and verify directed KV evidence, and calibrate the first-token deadline with `narwhal-check`.

-   [Running a capacity trial](capacity-trial.md)

    ---

    Offer a synthetic workload at fixed rates and check each rate against latency thresholds.

</div>
