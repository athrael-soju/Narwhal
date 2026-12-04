---
description: Run transfer-measure, cache-groups and fabric alone against the run directory of an SSH fleet and read their verdicts.
type: guide
---

# Qualifying the transfer fabric

After a network change, qualify the KV transfers between the engine hosts of an SSH fleet again, without a new deployment. Each direction is qualified separately: a passing transfer from host A to host B establishes only that direction, and the transfer from B to A needs its own sample. One direction between two hosts is a directed edge.

`narwhal deploy run` runs the same checks as its `transfer-measure`, `cache-groups`, `fabric-budget` and `fabric-edge` stages. For how the groups and budgets are derived, see [Fabric qualification](../concepts/fabric-qualification.md). For the complete option reference, see [`narwhal deploy`](../reference/cli/deploy.md).

## Prerequisites

- A run directory of an SSH fleet whose `roles` stage passed on every host, as in [Deploying to SSH hosts](ssh.md), with its engines still running.
- The fleet file and the secrets file of that run. Run every command on this page from the directory that contains them, or pass `--fleet`.
- The fabric test port, `spec.fabric.testPort`, open between the fabric addresses of the engine hosts. See [SSH host preparation](ssh-hosts.md).

Run the three commands in this order. Each writes only to the `--out` directory and leaves the run record as it is:

| Command | Measures or derives | Writes in `--out` |
| --- | --- | --- |
| [`transfer-measure`](#measure-the-kv-handoffs) | The size of a KV handoff of each engine, for backends whose handoffs are measured | `transfer-measure.json` and `<role>/transfer.json` for each engine |
| [`cache-groups`](#derive-the-cache-groups) | The engines that share a cache geometry | `cache-groups.json` |
| [`fabric`](#qualify-the-edges) | The budget of each group and the rate of each directed edge | `fabric.json`, `fabric-budget/<group>/budget.json` and one directory for each edge under `fabric-edge` |

## Find the files of the run

### Find the generated configuration

The `discover` stage writes the host inventory and the launch records to the `config` directory of its attempt. `status` prints the attempt directory of each stage:

```bash
narwhal deploy status
```

Read the directory on the `discover` line, which has the form `<run directory>/stages/discover/attempt-<n>`. Pass its `config` directory as `--config` to each command on this page. Without `--config`, the commands read the directory `config` under the working directory.

### Choose the source of the cache geometry

Each engine backend reports the size of a KV handoff in one of two ways. For the method of each backend, see [Engine backends](../reference/backends.md).

- **Captured cache layout**: The `cache-capture` stage writes `cache-layout.json` for each engine. The file of `engine-1` is `stages/cache-capture/engine-1/attempt-<n>/cache-layout.json` in the run directory. Skip the next step.
- **Measured handoff**: `transfer-measure` writes `transfer.json` for each engine. Run the next step.

## Measure the KV handoffs

`transfer-measure` sends handoffs from each engine to the next idle engine with the same launch inputs and records the payload size. Each engine needs one other engine with the same image, model configuration, accelerator, tensor parallel size, GPU visibility, runtime and transport.

`--out` must be a directory that does not exist yet:

```bash
narwhal deploy transfer-measure --config <config directory> --out runs/handoffs
```

For each engine, `transfer-measure` prints `transfer-measure <role>: <bytes> bytes per handoff to <peer>` and writes `<role>/transfer.json` with the two metric snapshots used to compute it. It writes the summary to `transfer-measure.json`.

When no engine of the fleet measures its handoffs, the command stops with an error that points to `narwhal-engine capture-cache`. Use the captured cache layouts.

## Derive the cache groups

`cache-groups` reads the launch records and the geometry evidence of every engine and writes `cache-groups.json`. Give `--cache-layout` once for each engine that captures its layout, or `--transfer-record` once for each engine whose handoffs are measured. The command refuses an engine that has the wrong kind of evidence or none. `cache-groups` requires `--run`, the run directory where the `roles` stage wrote the launch records.

This command groups two engines from their captured layouts:

```bash
narwhal deploy cache-groups --config <config directory> --run .narwhal/runs/first-fleet --out runs/groups \
  --cache-layout engine-1=<run directory>/stages/cache-capture/engine-1/attempt-1/cache-layout.json \
  --cache-layout engine-2=<run directory>/stages/cache-capture/engine-2/attempt-1/cache-layout.json
```

This command groups the same engines from their measured handoffs:

```bash
narwhal deploy cache-groups --config <config directory> --run .narwhal/runs/first-fleet --out runs/groups \
  --transfer-record engine-1=runs/handoffs/engine-1/transfer.json \
  --transfer-record engine-2=runs/handoffs/engine-2/transfer.json
```

`cache-groups` prints one line for each group in the form `<group>: representative=<role>; roles=<roles>`.

## Qualify the edges

`fabric` sizes the KV budget of each cache group from `spec.fabric.workload`, then measures every directed edge between two engine hosts and compares the rate with the budget of each source engine. Two engine hosts A and B have two edges, A to B and B to A, and each passes or fails on its own. It measures with `iperf3` over `ucx_tcp` and with `ib_write_bw` over `ucx_rdma`. For the workload fields, see [Profiling, calibration and fabric](../reference/configuration/measurement.md).

`--out` must be a directory that does not exist yet:

```bash
narwhal deploy fabric --config <config directory> --groups runs/groups/cache-groups.json --out runs/fabric
```

`fabric` prints these lines:

| Line | Meaning |
| --- | --- |
| `fabric-budget <group> (<roles>): <rate> Gbit/s per directed host edge` | The rate that each edge must carry for the engines of the group. |
| `fabric-edge <edge> <sample>: measured <rate> Gbit/s; <role> needs <rate>; passed` | A sample met the budget of every source engine. |
| `Qualified <n> directed samples; evidence in <out>` | Every edge passed. |
| `No directed host edges: every engine runs on one host. Preflight checks transfers between engines of one host.` | The fleet has one engine host, so `fabric` measures nothing. |

When a sample is below a budget, `fabric` stops at that edge, prints `measured <rate> Gbit/s, below the <rate> Gbit/s budget of <role>` and exits with status 1. In both cases it writes the summary to `fabric.json` in `--out`, with the budget of each group in `fabric-budget/<group>/budget.json` and the samples of each edge under `fabric-edge/<edge>`. For the files, see [Attestation and fabric evidence](../reference/files/evidence.md). For the causes of a slow edge, see [Deployment stages](../troubleshooting/deploy.md).

## Reuse earlier samples

`--retained` is the `--out` directory of an earlier `fabric` run. `fabric` reuses a sample from it while the link record of the sample is unchanged and the sample meets the current budgets, and measures the other samples again.

```bash
narwhal deploy fabric --config <config directory> --groups runs/groups/cache-groups.json --out runs/fabric-2 --retained runs/fabric
```

The line of a reused sample reads `retained sample` in place of `measured`. `fabric` refuses a `--retained` directory without a `fabric.json`.
