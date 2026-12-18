---
description: Configure NIXL, Mooncake, UCX over TCP or RDMA, NVLink peers, and file-backed KV transfers across Narwhal fleets.
type: guide
---

# KV transfer and fabrics

Prefill engines transfer prompt KV caches directly to decode engines without passing cache data through the router. Each fleet combines a **KV connector** (the protocol between engines) with a **transfer transport** (the underlying network or GPU interconnect).

For how each handoff phase and timeout works, see [KV handoff](../concepts/kv-handoff.md). For re-qualifying a multi-host fabric after network changes, see [Qualifying the transfer fabric](../deploy/fabric.md).

## Choose a KV connector

Every engine in a fleet runs the same backend and connector. Set `NARWHAL_ENGINE_CONNECTOR` in `spec.engines.launch` (or `engine.connector` in a router fleet file) only when overriding the backend's default:

| Connector | Backends | Transfer pattern | Lease default | Notes |
| --- | --- | --- | --- | --- |
| `nixl` | [vLLM](vllm.md) (default), [TensorRT-LLM](trtllm.md) | Sequential | 30 s on vLLM, 60 s on TensorRT-LLM | Decode pulls KV blocks using metadata returned by prefill. Needs `nixl` or `nixl-rocm` in the vLLM image. |
| `mooncake` | [SGLang](sglang.md) (default) | Concurrent | None | Prefill and decode start together using a bootstrap address and room ID. Needs `mooncake-transfer-engine`. |
| `ucx` | [TensorRT-LLM](trtllm.md) (default) | Sequential | 60 s | Native Unified Communication X (UCX) transfer between context and generation calls. |
| `slot-file` | [llama.cpp](llamacpp.md) (default) | Sequential, staged | None | Saves and restores engine slots through a shared filesystem directory. |

For example, to switch a TensorRT-LLM fleet from `ucx` to `nixl`:

```yaml
spec:
  engines:
    launch:
      - name: NARWHAL_ENGINE_BACKEND
        value: trtllm
      - name: NARWHAL_ENGINE_CONNECTOR
        value: nixl
```

## Choose a transfer transport

For vLLM, SGLang, and TensorRT-LLM fleets, `discover` selects the UCX transport automatically:

- **`ucx_rdma`**: Selected automatically when engines span multiple machines and every engine machine has an active remote direct memory access (RDMA) host channel adapter (HCA) port.
- **`ucx_tcp`**: Selected automatically on single-host fleets or when any engine machine lacks an active HCA port.

Override the automatic selection with `--transport ucx_tcp` or `--transport ucx_rdma` during `narwhal deploy init`, or set `NARWHAL_TRANSFER_TRANSPORT` in `spec.engines.launch`.

## Configure UCX over TCP (`ucx_tcp`)

`ucx_tcp` sets `UCX_TLS` to `tcp,sm,self,<gpu_tls>` and carries KV blocks over standard Ethernet interfaces.

### Select the fabric interface

Set `spec.engines.fabricInterface` (or `spec.engines.nodes[].fabricInterface` per engine) to a dedicated high-bandwidth interface if the default route uses a slower management network. Do not pick a bridge interface such as `docker0`, because UCX excludes bridge devices.

### Reserve ports and open firewalls

Each engine needs a KV side-channel port (`5600 + n` by default) and a 100-port UCX TCP listener range (`20000 + 100*(n - 1)` by default).

1. On SSH engine hosts, check whether the UCX TCP range overlaps `net.ipv4.ip_local_port_range`. If it overlaps, reserve the UCX ports with `net.ipv4.ip_local_reserved_ports` so outbound sockets do not occupy them. See [Keep the UCX ports out of the ephemeral range](../deploy/ssh-hosts.md#keep-the-ucx-ports-out-of-the-ephemeral-range).
2. Allow TCP traffic between engine hosts on the side-channel ports, the UCX TCP ranges, and the fabric test port (`spec.fabric.testPort`, 5201 by default).
3. On multi-host fleets, `fabric-edge` qualifies every directed host pair using `iperf3` with one stream per tensor-parallel rank.

## Configure UCX over RDMA (`ucx_rdma`)

`ucx_rdma` sets `UCX_TLS` to `rc,sm,self,<gpu_tls>` and runs over InfiniBand or RDMA over Converged Ethernet (RoCE) v1/v2.

### Host and Kubernetes requirements

- **SSH hosts**: Each engine host needs an HCA port in the `ACTIVE` state with a verbs device under `/dev/infiniband`. The engine user must have read/write permission on those device nodes without POSIX access control lists.
- **Kubernetes**: Install an RDMA device plugin on every engine node and name its extended resource in `spec.engines.resources.rdma`. The namespace must permit the `privileged` Pod Security level because engine pods and fabric Jobs run on the host network with `IPC_LOCK`.

### Override HCA devices, RoCE mode, or GID index

Discovery selects an active HCA, verbs device, and matching global identifier (GID) index automatically. Override them when a host exposes multiple HCAs or custom RoCE settings:

```yaml
spec:
  engines:
    resources:
      rdma: rdma/rdma_shared_device_a
    fabricInterface: eth1
    rdma:
      roceMode: v2
      gidIndex: 3
    launch:
      - name: NARWHAL_TRANSFER_NET_DEVICES
        value: mlx5_0:1
      - name: NARWHAL_TRANSFER_DEVICES
        value: '["/dev/infiniband/uverbs0"]'
```

Use `spec.engines.nodes[]` to set per-engine `fabricInterface` or `rdma` values when hosts differ. On multi-host fleets, `fabric-edge` qualifies every directed host edge with `ib_write_bw` (1 MiB messages over a reliable connection) and verifies the device, link layer, and GID index against the link probe. See [Directed edges and samples](../concepts/fabric-qualification.md#directed-edges-and-samples).

## Intra-node interconnects and GPU transports

When prefill and decode engines share a host, transfers stay inside the machine:

- **UCX GPU transport (`gpu_tls`)**: For CUDA engines, `ucx_tcp` allows `cuda` (default) or `cuda_copy`, while `ucx_rdma` and all Kubernetes engine pods use `cuda_copy`. For AMD ROCm engines, `ucx_tcp` uses `rocm`, while `ucx_rdma` and Kubernetes pods use `rocm_copy`.
- **Single-host NVLink peer visibility**: On SSH hosts with `gpu_tls: cuda` and no `shared_device`, each CUDA engine receives peer GPU IDs in `CUDA_VISIBLE_DEVICES` after its own GPUs.
- **SGLang intra-node NVLink pooling**: When all SGLang engines on an SSH fleet run on one host over `ucx_tcp` with `cuda` transport, no `shared_device`, and detected NVLink peers, Narwhal automatically enables `MOONCAKE_PROTOCOL=nvlink_intra`, `SGLANG_MOONCAKE_CUSTOM_MEM_POOL=INTRA_NODE_NVLINK`, and `MC_INTRANODE_NVLINK=1`.
- **vLLM and NVIDIA IMEX**: When an NVIDIA Internode Memory Exchange (IMEX) channel is available to vLLM 0.34.0+, vLLM uses an extensible KV cache unless you add `--no-enable-extensible-kv-cache` to `NARWHAL_ENGINE_ARGS`.

For all launch-document transfer fields, see [Transfer settings](../reference/configuration/engine-launch.md#transfer).
