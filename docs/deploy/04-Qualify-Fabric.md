---
description: Measure SGLang handoffs, then each directed host edge of a Narwhal fleet against its KV cache budget, with narwhal deploy.
---

# Qualify the transfer fabric

The fourth gate measures every directed edge between engine hosts against the KV each edge must carry, while the engines run idle. It runs three stages from the workstation, with no shell on a host:

| Stage | Runs | Evidence in its attempt |
| --- | --- | --- |
| `transfer-measure` | Once for each SGLang engine, after `engine-probe` | `transfer/`: `before.prom`, `after.prom` and `transfer.json` |
| `fabric-budget` | Once for each cache-equivalence group, after `cache-groups`, as the instance of its representative role | `budget/`: `budget.json` and the sources it was sized from |
| `fabric-edge` | Once for each directed edge between engine hosts, as `<source-host>-to-<destination-host>` | `edge/`: the route, GID, link, sample and evidence files of each sample. `edge-results.json` is beside it |

Their inputs are the [fabric qualification inputs](../configuration/04-Deployment-Inputs.md#fabric-qualification-inputs): the budget workload, the test port and, for `ucx_rdma`, each engine's GID index and RoCE mode. A changed workload repeats the budgets and the edges. A changed test setting repeats the edges. The [rerun table](../Deploy.md#rerunning-after-a-change) lists both. In a run, `fabric-edge` reuses the previous attempt's sample while its link record holds, as [Reusing a retained sample](#reusing-a-retained-sample) describes.

`narwhal deploy transfer-measure` and `narwhal deploy fabric` run the same stages alone, against a run directory whose `roles` stage passed. Both run their host commands in the host image. The fabric server runs in a container of its own on the destination host, and the sample removes the container when it ends.

## Measuring KV handoffs

An SGLang engine reports no cache layout, so its budget comes from the KV it moves in real handoffs. `transfer-measure` runs once for each SGLang engine after its probe, and before `cache-groups`, because engines of one group must match in their measured handoffs. Its input is `spec.fabric.workload.promptTokens`. To run it for every engine alone:

```bash
narwhal deploy transfer-measure \
  --out runs/transfer-measure/first-deploy
```

Each engine measures eight handoffs of `spec.fabric.workload.promptTokens` tokens as the prefill engine. Its decode peer is the next engine role, in role order and wrapping around to the first. The peer has the same image, model configuration, accelerator, TP size, GPU visibility variable, runtime settings and transport. With `engine-1` to `engine-3` alike, `engine-1` sends to `engine-2`, `engine-2` to `engine-3` and `engine-3` to `engine-1`.

The peer accepts the handoffs and resizes for decode as the engine itself would. The tool switches the peer to the decode role and back to the role it found, so every engine must be running and idle. If the peer refuses the switch back, the tool stops with an error that names the peer and the role it was found in. The tool refuses the measurement when the prefill engine records a different number of transfers than the handoffs it sent. Other traffic would otherwise change the average payload.

An engine with no such peer would be alone in its cache group, and nothing could decode its handoffs. The stage stops before it reaches a host and names that engine. Add an engine with the same launch inputs, or change the engine's inputs to match another. The runtime settings include the engine arguments, so a per-engine SGLang `--disaggregation-ib-device` leaves each engine without a peer, as [SGLang runtime fields](../configuration/05-Engine-Launch.md#sglang-runtime-fields) describes.

Run alone, the command writes `before.prom`, `after.prom` and `transfer.json` for each engine to `<out>/<role>/`. It also writes `transfer-measure.json` with each engine's peer, record SHA-256 and payload per handoff. [Deriving the groups](03-Validate-Engines.md#deriving-cache-equivalence-groups) reads each engine's `transfer.json` as its measured handoffs. A changed `spec.fabric.workload.promptTokens` repeats the measurement, because the budget refuses a record of another prompt length.

## Running the qualification

Before the first run:

- Set the [fabric qualification inputs](../configuration/04-Deployment-Inputs.md#fabric-qualification-inputs) in the fleet file, or keep their defaults.
- Open `spec.fabric.testPort`, 5201 by default, between the fabric addresses. Opening a firewall needs root, so Narwhal never does it.

`fabric-budget` and `fabric-edge` run after `cache-groups`, with the engines from [Validate the engines](03-Validate-Engines.md) running and idle. To run both alone, pass the `cache-groups.json` that [Deriving cache-equivalence groups](03-Validate-Engines.md#deriving-cache-equivalence-groups) wrote from the same run directory. Leave the cache layouts or transfer records it read where they are:

```bash
narwhal deploy fabric \
  --groups runs/cache-groups/first-deploy/cache-groups.json --out runs/fabric/first-deploy
```

The command takes each group and its representative from the file. It sizes each group's budget as the groups recorded it. On vLLM and TensorRT-LLM it uses the representative's cache layout. On SGLang it uses the representative's transfer record. It refuses groups derived from another run's launch records. It also refuses a layout or record that changed after the groups were derived.

The command runs `fabric-budget` for each group, then `fabric-edge` for every directed host edge, one at a time. It stops at the first failure and names the edge or role and the cause.

`n` engine hosts have `n * (n - 1)` directed edges. A fleet on one host has none, and [preflight](06-Profile-and-Preflight.md#running-preflight) qualifies its transfers. [`narwhal deploy`](../cli/Deploy.md#fabric-qualification) lists the options, outputs and exit codes. [Fabric workload qualification](../configuration/06-Fabric-and-Operations.md#fabric-workload-qualification) lists the evidence files.

## Building the source budget

The required link rate, in decimal Gbit/s, is:

```text
8 * payload_bytes *
max(handoffs_per_second, burst_handoffs / transfer_budget_seconds) *
headroom / 1e9
```

The defaults suit a first qualification:

| Field                                  | Default |
| -------------------------------------- | :-----: |
| `spec.fabric.workload.handoffsPerS`    | 1       |
| `spec.fabric.workload.promptTokens`    | 1024    |
| `spec.fabric.workload.burst`           | 1       |
| `spec.fabric.workload.transferBudgetS` | 1       |
| `spec.fabric.workload.headroom`        | 1.25    |

`payload_bytes` comes from the representative. On vLLM and TensorRT-LLM, it is the padded cache pages of a prompt in the captured `cache-layout.json`, summed over every TP rank. On SGLang, it is the mean of the representative's [measured handoffs](#measuring-kv-handoffs). Every directed edge leaving a group's hosts carries the full handoff rate.

## Binding each sample to a directed route

Engine roles that share a host, a fabric address and, on `ucx_rdma`, an HCA port send KV through one endpoint. They share one sample per directed host pair. Engines with their own HCAs on one host get one sample for each pair of HCA ports. Each sample is recorded against the budget of every source role behind it. On `ucx_tcp`, the roles behind one endpoint need one TP size, because the sample runs one stream per TP rank. The command refuses a host whose engines differ in TP size before it reaches any host.

For each sample, the command checks both hosts before it measures:

- `ip`, `ss`, and `iperf3` or `ib_write_bw`, are in the host image the sample runs from. A missing tool names the package.
- The route to the other host, from `ip -json route get`, leaves through the engine's fabric interface from its fabric address. That address belongs to the interface.
- On `ucx_tcp`, the engine's `transfer.net_devices` is its fabric interface.
- On `ucx_rdma`, the HCA port from `transfer.net_devices` is active and its GID table entry at the configured index matches the RoCE mode. On an Ethernet link layer, the entry is `RoCE v2` or `IB/RoCE v1`, bound to the engine's fabric interface and address. On an InfiniBand link layer, it is a set `IB/RoCE v1` GID.
- Both ends of the sample use one transport.
- No process listens on the test port on either host.

The destination then runs the server, bound to its fabric address. `iperf3` serves one test and exits. The source runs the client from its fabric address. It uses one TCP stream per TP rank for 10 seconds after 3 seconds of warm-up, or `ib_write_bw` RDMA writes of 1 MiB for 10 seconds.

The server runs in a container of the host image on the destination host. It stops on its own, or the command stops and removes its container, also when the server failed to start listening. A sample stops the stage when its `iperf3` streams ran between other addresses, or when its report names another protocol, HCA, link type or GID index. No sample falls back to another transport.

## Reusing a retained sample

A retained sample stays valid while its link record is unchanged. The link record holds both hosts, addresses and interfaces, both routes, the transport, both tool versions and the test parameters. A run reuses the previous attempt of each `fabric-edge` instance. Run alone, pass the output of an earlier `fabric` with `--retained`.

Take a sample that met its budget and whose link record and retained sample match the retained evidence. For that sample, the command compares the retained rate with the current budgets instead of measuring again. Any change measures that edge again, including a retained sample whose SHA-256 differs from its evidence. The command also measures again a retained sample that is below its budget, or below a current budget. Fixes such as MTU, flow control or cabling do not change the link record.

When the workload or the cache layout changes, the command recalculates the budgets. Unchanged links keep their samples.

## Transfers between engines of one host

With `ucx_tcp`, engines on one host do not send KV over the fabric. The launcher starts them in the host IPC namespace, so UCX moves KV through shared memory or CUDA IPC. With `ucx_rdma`, the launcher sets `UCX_SHM_DEVICES=none` and uses the GPU copy transport, `cuda_copy` or `rocm_copy`, without GPU IPC. Engines on one host then send KV to each other over their HCAs. Give each of those engines its own HCA in `transfer.net_devices`. A Kubernetes engine pod sends through the one HCA that the RDMA device plugin allocated to it.

[Preflight](06-Profile-and-Preflight.md#running-preflight) then checks each such transfer through the transmitting HCA's counters.

## Troubleshooting an edge below its budget

An edge below a role's budget fails `fabric-edge` with the edge, the role and both rates, such as `node-1-to-node-2 engine-1-to-engine-2: measured 0.950 Gbit/s, below the 1.600 Gbit/s budget of engine-1`. Check link speed, MTU, retransmissions or RDMA counters, CPU load, and other traffic, and fix the cause. Then run `narwhal deploy run` again. A run never reuses a sample below its budget, so it measures the edge again.

A missing tool, an occupied test port, a route on the wrong interface, or a transport other than the configured one also stops the stage. The error names the edge and the cause. Install the tool, free the port or fix the route, and run again.

[Attest live engines](05-Attest.md)
