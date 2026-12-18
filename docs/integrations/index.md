---
description: Inference engines, KV transfer transports, OpenAI clients, gateways, monitoring stacks, and model storage supported by Narwhal.
type: guide
hide:
  - toc
---

# Integrations

Connect Narwhal to your inference engine, KV transfer transport, client SDK, Kubernetes gateway, monitoring stack, and model storage.

## Inference engines

Narwhal routes prefill and decode traffic across four model servers. Every engine in a fleet uses the same backend and KV connector. For tested container digests, capability flags, and request limits, see [Engine backends](../reference/backends.md).

| Engine | Default connector | Role switching | Cache events | Targets |
| --- | --- | --- | :---: | --- |
| [vLLM](vllm.md) | `nixl` | Router-assigned | Yes | SSH, Kubernetes, local |
| [SGLang](sglang.md) | `mooncake` | Engine-held (idle only) | Yes | SSH, Kubernetes, local |
| [TensorRT-LLM](trtllm.md) | `ucx` (`nixl` optional) | Router-assigned | No | SSH, Kubernetes, local |
| [llama.cpp](llamacpp.md) | `slot-file` | Router-assigned | No | Local, Kubernetes `directEngines`, manual |

<div class="grid cards" markdown>

-   [vLLM](vllm.md)

    ---

    Default GPU backend with NIXL transfers, prefix residency events, image inputs, GGUF support, and CUDA or ROCm hosts.

-   [SGLang](sglang.md)

    ---

    Mooncake concurrent KV transfers, prefix residency events, intra-node NVLink pooling, and admin-key role switches.

-   [TensorRT-LLM](trtllm.md)

    ---

    UCX or NIXL transfers, `xgrammar` guided decoding, and single-leg handling for one-token replies.

-   [llama.cpp](llamacpp.md)

    ---

    File-backed KV handoffs for CPU, Apple silicon Metal, and local CUDA fleets, plus Kubernetes `directEngines`.

</div>

## KV transfer and fabrics

<div class="grid cards" markdown>

-   [KV transfer and fabrics](kv-transfer.md)

    ---

    Configure NIXL, Mooncake, UCX over TCP or RDMA, NVLink peers, and `slot-file` handoffs between engines.

</div>

## Clients, gateways, monitoring, and storage

<div class="grid cards" markdown>

-   [OpenAI-compatible clients](clients.md)

    ---

    Connect OpenAI SDKs and HTTP clients, handle mid-stream errors and retries, and stay within backend request rules.

-   [Gateway API and Istio](gateway.md)

    ---

    Expose a Kubernetes fleet with an `HTTPRoute` to HAProxy or an Inference Extension `InferencePool` and endpoint picker.

-   [Prometheus Operator and DCGM](monitoring.md)

    ---

    Integrate with `kube-prometheus-stack`, route alerts to Alertmanager, and scrape NVIDIA DCGM GPU telemetry.

-   [Model storage](model-storage.md)

    ---

    Fetch checkpoints from Hugging Face Hub or S3-compatible buckets, verify digests, and configure Kubernetes model volumes.

</div>
