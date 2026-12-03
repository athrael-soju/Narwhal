---
description: Cache-equivalence groups, the KV budget of each group and the directed edge samples that qualify the transfer fabric.
---

# Fabric qualification

This page explains how a deployment decides that the network between engine hosts carries the KV handoffs of the declared workload. For the steps and the verdicts, see [Qualifying the transfer fabric](../deploy/fabric.md). For the workload fields, see [Profiling, calibration and fabric](../reference/configuration/measurement.md).

A prefill engine hands the KV cache of a prompt to a decode engine. When the two engines run on different hosts, the cache crosses the fabric between them, and a fabric that is too slow delays the first token of every such request. See [KV handoff](kv-handoff.md). Fabric qualification answers one question for each ordered pair of engine hosts: does the measured bitrate from the first host to the second reach the bitrate that the workload needs?

Four stages answer it in order:

1. `cache-capture` or `transfer-measure` finds the size of one handoff for each engine.
2. `cache-groups` groups the engines whose handoffs have the same size.
3. `fabric-budget` computes the bitrate that each group needs.
4. `fabric-edge` measures each directed edge and compares the rate with the budgets.

## Handoff size

The budget starts from the bytes that one handoff moves. A backend supplies them in one of two ways. For the way that each backend uses, see [Engine backends](../reference/backends.md).

- **Cache layout**: `cache-capture` records the KV cache layout of the running engine: for each tensor-parallel rank and each layer, the page size in bytes, the tokens in a block and the extra blocks. The payload is an upper bound that counts every padded page of every rank.
- **Transfer record**: `transfer-measure` sends handoffs of `spec.fabric.workload.promptTokens` tokens from the engine to an idle peer and reads the payload of one handoff from the engine's metrics. The peer is another engine with the same image, model configuration, accelerator, tensor-parallel size, GPU visibility, runtime and transport. The stage fails for an engine that has no such peer.

With a cache layout, the payload of a handoff is the sum over every rank and layer:

```text
payload = sum((ceil(prompt_tokens / block_tokens) + extra_blocks) * page_bytes)
```

## Cache-equivalence groups

Two engines belong to one cache-equivalence group when they have the same static inputs and the same cache geometry. The static inputs are the image ID, the digest of the model configuration, the accelerator, the tensor-parallel size, the GPU visibility setting, the runtime settings and the transfer transport. The geometry is the captured layout of every rank, or the series, prompt length and payload of the transfer record.

Engines of one group move handoffs of the same size, so they share one budget. `cache-groups` writes the groups to `cache-groups.json` and names the first engine of each group as its representative. For the file, see [Attestation and fabric evidence](../reference/files/evidence.md).

## KV budget

`fabric-budget` computes one required bitrate for each group from the payload and from `spec.fabric.workload`:

```text
rate          = max(handoffsPerS, burst / transferBudgetS)
required_gbps = 8 * payload * rate * headroom / 1e9
```

`handoffsPerS` is the peak rate of remote handoffs on one directed edge for one source group. `burst / transferBudgetS` is the rate that moves a burst of handoffs within the transfer budget. The larger of the two sets the budget, and `headroom` multiplies it.

The budget applies to one directed host edge and covers every tensor-parallel rank of the source engine. It holds for the declared workload only. Set the workload to the prompt length and the handoff rate that the fleet serves.

## Directed edges and samples

An edge is an ordered pair of engine hosts. The two directions of a link are separate edges, because each direction is measured and qualified on its own. A fleet whose engines all run on one host has no edge, and `fabric-edge` measures nothing. Preflight checks the transfers between engines of one host. See [Running preflight and calibration](../measure/preflight.md).

Each edge holds one sample for every pair of a source endpoint and a destination endpoint. An endpoint is the fabric address, the interface and the transport of an engine, with the RDMA device, port and GID index for `ucx_rdma`. Engines of one host that share an endpoint share its samples. Both endpoints of a sample must use the same transport, and the TCP engines behind one endpoint must have one tensor-parallel size.

The sample tool depends on the transport:

| Transport | Tool | Sample |
| --- | --- | --- |
| `ucx_tcp` | `iperf3` | 10 s of TCP after 3 s that the tool omits, with one stream for each tensor-parallel rank of the source |
| `ucx_rdma` | `ib_write_bw` from perftest | 10 s of 1 MiB messages over a reliable connection |

The destination listens on `spec.fabric.testPort`.

Before it samples, `fabric-edge` probes both hosts and writes a link record: the two hosts, their addresses, interfaces and routes, the transport, the tool version and the test parameters. After the sample, the stage checks that the tool ran what the link record states. For `ucx_tcp`, the streams must run from the source address to the destination address and port with the expected stream count. For `ucx_rdma`, the report must name the configured device, link type and GID index. A sample that fails this check fails the stage, whatever rate it measured.

## Verdict

The stage compares the measured rate of a sample with the budget of each source engine behind it:

```text
passed = measured_gbps >= required_gbps
```

When a sample is below the budget of any source role, `fabric-edge` fails and names the edge, the sample, the measured rate, the required rate and the role. The stage writes one evidence file for each sample and source role, and the summary `fabric.json` with the budget of each group and the result of each sample.

## Retained samples

The digest of a link record is its fingerprint. A later run reuses the sample of an earlier run when the earlier sample passed and the link record has the same fingerprint, which means the same hosts, addresses, interfaces, routes, tool version and test parameters. The stage then compares the retained rate with the current budget and writes a comparison file. When the retained rate is below the current budget, the stage discards it and measures the edge again.

A change of the workload therefore recomputes the budgets and the comparisons without a new measurement on an unchanged link, and a change of a route or an interface forces a new sample. For when each stage reruns, see [Deployment stages and reuse](deployment-stages.md).
