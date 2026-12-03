---
description: What Narwhal is, the parts of a fleet and where each section of the documentation starts.
hide:
  - toc
---

# Narwhal

<div class="narwhal-hero">
  <img src="assets/social-preview.png" alt="The Narwhal logo, a black narwhal with a teal spiral tusk above the wordmark">
</div>

Narwhal is a disaggregated inference framework. It hot-swaps prefill and decode roles as demand changes, without having to reload model weights.

A fleet is a router, or a router pair, in front of a set of engines. Prefill engines process the prompts, and decode engines generate the output tokens. The router serves `/v1/completions` and `/v1/chat/completions`, places each request on a prefill engine and a decode engine, and moves one engine at a time between the roles. The engines are vLLM, SGLang, TensorRT-LLM or llama.cpp servers.

![One engine changing role while its weights stay resident.](assets/architectures/hotswap.svg)

To install Narwhal and start a first fleet, see [Get started](get-started/index.md). For the processes of a fleet and the path of one request, see [Architecture](concepts/architecture.md).

<div class="grid cards" markdown>

-   [Get started](get-started/index.md)

    ---

    Install Narwhal and start a first fleet on one workstation, on SSH hosts or on Kubernetes.

-   [Deploy](deploy/index.md)

    ---

    Take each target from nothing to a serving fleet, rerun a deployment and verify a release.

-   [Measure](measure/index.md)

    ---

    Profile engines, run preflight and calibration, and run a capacity trial.

-   [Observe](observe/index.md)

    ---

    Set up Prometheus and Grafana, and read the live view and the dashboard.

-   [Operate](operate/index.md)

    ---

    Check fleet state, drain and restart engines, recover a router and upgrade a fleet.

-   [Troubleshooting](troubleshooting/index.md)

    ---

    Find the cause of a failed deployment stage, an ejected engine, a router that is not ready or a refused request.

-   [Concepts](concepts/index.md)

    ---

    Read how role control, placement, admission, KV handoff and router failover work.

-   [Reference](reference/index.md)

    ---

    Look up a command, a configuration field, an HTTP route, a metric or a written file.

</div>
