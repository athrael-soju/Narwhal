---
description: The measurements of a deployment, the stage that runs each and the guide for running one alone.
---

# Measure

!!! note

    This section covers the measurements that `narwhal deploy run` takes of a fleet and the commands that repeat one of them alone. For the stage order and the facts that rerun a stage, see [Deployment stages](../reference/stages.md).

## Measurements and their stages

On SSH hosts and on Kubernetes, `narwhal deploy run` takes these measurements in this order, each in a stage of its own:

| Stage | Measurement | Guide |
| --- | --- | --- |
| `cache-capture` | The live cache layout of each engine, for backends that capture it | [Qualifying the transfer fabric](../deploy/fabric.md) |
| `transfer-measure` | The size of a KV handoff of each engine, for backends whose handoffs are measured | [Qualifying the transfer fabric](../deploy/fabric.md) |
| `cache-groups`, `fabric-budget`, `fabric-edge` | The cache-equivalence groups, the bandwidth that each group's handoffs need and a sample of each directed edge between engine hosts | [Qualifying the transfer fabric](../deploy/fabric.md) |
| `profile` | The prefill and decode curves of each idle engine | [Profiling engines](profiling.md) |
| `calibrate` | The first-token time of every directed engine pair | [Running preflight and calibration](preflight.md) |
| `fleet-limits` | No measurement. The stage sets the first-token deadline from the calibrated candidate and writes the fleet file that the routers load | [Running preflight and calibration](preflight.md) |
| `preflight` | The preflight gates, with a KV handoff across every directed engine pair | [Running preflight and calibration](preflight.md) |
| `trial` | The share of requests within the latency limits at each offered rate. The stage runs on SSH hosts, and only with `--trial` | [Running a capacity trial](capacity-trial.md) |

The stage graph of a local fleet has the `profile` stage and none of the other stages in the table.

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
