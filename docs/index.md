---
description: What Narwhal is, the parts of a fleet and where each section of the documentation starts.
type: guide
hide:
  - toc
---

# Narwhal

<div class="narwhal-hero">
  <img src="assets/social-card.png#only-light" alt="The dithered Narwhal logo beside the name Narwhal and the line &quot;Adaptive disaggregated inference on a role-free fleet&quot;">
  <img src="assets/social-card-dark.png#only-dark" alt="The dithered Narwhal logo beside the name Narwhal and the line &quot;Adaptive disaggregated inference on a role-free fleet&quot;">
</div>

Narwhal serves large language model (LLM) requests with separate prefill and decode engines. The router sends each request to a prefill engine, which processes the prompt, and then to a decode engine, which takes the prompt's KV cache from the prefill engine and generates the reply. As traffic changes, an engine can change roles while its model weights stay loaded.

| Component | Description |
| --- | --- |
| Router | One router, or a pair for failover. Serves `/v1/completions` and `/v1/chat/completions`. |
| Engines | vLLM, SGLang, TensorRT-LLM or llama.cpp servers. |

## Role changes without a reload

A fixed split of prefill and decode engines fits one traffic mix. When prompts get longer or replies get longer, the controller measures the workload and moves an engine to the other role. The engine keeps its weights in memory, so the change takes effect without a restart. In the diagram, one decode engine becomes a prefill engine and the split moves from 2:2 to 3:1.

<div class="narwhal-figure">
  <img src="assets/architectures/hotswap.svg" alt="A controller reads load telemetry and relabels one engine from decode to prefill while its weights stay loaded, which changes the split from 2:2 to 3:1.">
</div>

[Architecture](concepts/architecture.md) compares this with aggregated serving, a fixed split and a split that changes by restarting engines. [Role control](concepts/role-control.md) explains how the controller decides.

## One command to a running fleet

`narwhal deploy run` deploys a fleet to SSH hosts from a management workstation. It inspects the hosts, starts the engines, measures them, starts the router and reports the addresses of the router, Prometheus and Grafana. The recording ends with `narwhal fleet watch` showing engines change roles under load.

<div class="narwhal-figure narwhal-figure--banner">
  <img src="assets/demo/narwhal-deploy.gif" alt="A terminal session in fast forward. pip installs Narwhal, then narwhal deploy run takes a fleet of eight engines on one SSH host through every stage from Discover to Serve and measure, and its summary shows the router, Prometheus and Grafana addresses. narwhal fleet watch then shows the controller switching three engines from prefill to decode under load.">
</div>

To run it on your own hosts, see the [SSH quick start](get-started/ssh-quick-start.md). On Kubernetes, the chart's controller deploys the fleet from one NarwhalFleet resource: see the [Kubernetes quick start](get-started/kubernetes-quick-start.md).

## Try it on one machine

With Narwhal [installed](get-started/index.md) on a Linux, WSL2, or Apple silicon macOS machine, this command starts four llama.cpp engines and a router, then changes the load so that the engines change roles:

```bash
narwhal dev demo
```

It runs on an NVIDIA GPU, an Apple silicon GPU, or the CPU alone. The [local quick start](get-started/local-quick-start.md) covers the rest.

## Documentation

<div class="grid cards" markdown>

-   [Get started](get-started/index.md)

    ---

    Install Narwhal and start a first fleet on one workstation, on SSH hosts or on Kubernetes.

-   [Deploy](deploy/index.md)

    ---

    Take each target from nothing to a running fleet, rerun a deployment and verify a release.

-   [Integrations](integrations/index.md)

    ---

    Configure vLLM, SGLang, TensorRT-LLM, llama.cpp, KV transports, OpenAI clients, gateways, monitoring, and model storage.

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

-   [Contribute](contribute/style-guide.md)

    ---

    Write and review a documentation page.

</div>
