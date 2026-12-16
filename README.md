<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/athrael-soju/Narwhal/main/docs/assets/social-card-dark.png">
    <img src="https://raw.githubusercontent.com/athrael-soju/Narwhal/main/docs/assets/social-card.png" alt="The dithered Narwhal logo beside the name Narwhal and the line &quot;Adaptive disaggregated inference on a role-free fleet&quot;" width="100%">
  </picture>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/license-Apache--2.0-blue" alt="Apache-2.0 license">
  <img src="https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13%20%7C%203.14%20%7C%203.15-blue" alt="Python 3.11 through 3.15">
  <img src="https://img.shields.io/badge/style-ruff-261230" alt="Lint and format by ruff">
  <img src="https://img.shields.io/badge/types-mypy-blue" alt="Types checked with mypy">
  <a href="https://pypi.org/project/narwhal-inference/"><img src="https://img.shields.io/pypi/v/narwhal-inference" alt="Latest PyPI version"></a>
  <a href="https://scorecard.dev/viewer/?uri=github.com/athrael-soju/Narwhal"><img src="https://api.scorecard.dev/projects/github.com/athrael-soju/Narwhal/badge" alt="OpenSSF Scorecard"></a>
  <a href="https://www.bestpractices.dev/projects/17698"><img src="https://www.bestpractices.dev/projects/17698/badge" alt="OpenSSF Best Practices"></a>
</p>

<p align="center">
  <a href="https://narwhal-inference.com"><img src="https://img.shields.io/badge/Website-0f766e" alt="Website"></a>
  <a href="https://docs.narwhal-inference.com/"><img src="https://img.shields.io/badge/Documentation-0f766e" alt="Documentation"></a>
  <a href="https://docs.narwhal-inference.com/deploy/"><img src="https://img.shields.io/badge/Deployment-0f766e" alt="Deployment"></a>
  <a href="https://docs.narwhal-inference.com/reference/#http-api"><img src="https://img.shields.io/badge/API%20reference-0f766e" alt="API reference"></a>
  <a href="https://github.com/athrael-soju/Narwhal/issues"><img src="https://img.shields.io/badge/Issues-0f766e" alt="Issues"></a>
  <a href="https://github.com/athrael-soju/Narwhal/blob/main/CONTRIBUTING.md"><img src="https://img.shields.io/badge/Contributing-0f766e" alt="Contributing"></a>
</p>

## What is Narwhal?

Narwhal is a disaggregated inference framework. It hot-swaps prefill and decode roles as demand changes, without reloading model weights. It runs on a [single GPU](https://docs.narwhal-inference.com/deploy/local/) or across [multi-node deployments](https://docs.narwhal-inference.com/deploy/).

<p align="center">
  <img src="https://raw.githubusercontent.com/athrael-soju/Narwhal/main/docs/assets/demo/narwhal-dev.gif" alt="A terminal session. narwhal deploy init --target local downloads the engine and a model, and narwhal deploy run --target local starts four engines and a router. narwhal dev ask answers that the capital of France is Paris and names the engines that served prefill and decode. narwhal dev demo sends long replies, then long prompts. Its live view shows one engine moving from prefill to decode under long replies, then two engines moving to prefill under long prompts, which leaves three prefill engines and one decode engine. narwhal deploy down --target local --delete stops the fleet and deletes its run directory" width="100%">
</p>

## Try it out

<p align="center">
  <a href="https://codespaces.new/athrael-soju/Narwhal?quickstart=1"><img src="https://github.com/codespaces/badge.svg" alt="Open in GitHub Codespaces"></a>
</p>

The button opens a codespace with Narwhal installed. Run the commands below in its terminal; the fleet runs on the CPU. On your own machine, [install Narwhal](#installing) first.

A development fleet consists of two to eight llama.cpp engines and a router on a single Linux, WSL2 or Apple silicon macOS host. It uses an NVIDIA GPU, the GPU of the Mac through Metal, or the CPU alone. This command sets up the fleet, starts it and sends it a demonstration workload:

```bash
narwhal dev demo
```

`demo` writes the fleet file `runs/dev/fleet.yaml` and downloads the engine and a model under one billion parameters (0.3 GB with the CPU build of the engine, 1.0 GB with the CUDA 12 build). It starts four engines, or the number that `--engine-count` sets, then sends long replies for 30 seconds and long prompts for 30 seconds. The live view shows engines changing roles as the workload moves from long replies to long prompts.

Manage the fleet with the deployed-fleet commands and `--target local`:

```bash
narwhal dev ask "What is the capital of France?"
narwhal deploy status --target local
```

`ask` prints a reply and the engines that served its prefill and decode. To drive the fleet yourself, run `narwhal dev watch` in one terminal and `narwhal dev ask --repeat 200 --concurrency 8` in another.

Copy any logs you want to keep first. This command shuts down the fleet and deletes `runs/dev`, including the fleet file, downloads, and logs:

```bash
narwhal deploy down --target local --delete
```

To run two vLLM engines on one NVIDIA GPU instead, install the packages listed under `runtime.expected_packages` in [`small-cuda-v1.json`](https://github.com/athrael-soju/Narwhal/blob/main/src/narwhal/dev/small-cuda-v1.json). Then run `narwhal deploy init --target local --template small-cuda-v1.json`, followed by `narwhal deploy run --target local`. For SGLang or TensorRT-LLM, use `small-cuda-sglang-v1.json` or `small-cuda-trtllm-v1.json` and install the packages listed there. See [Installed templates](https://docs.narwhal-inference.com/reference/configuration/local/#installed-templates).

If Narwhal is useful to you, [star it on GitHub](https://github.com/athrael-soju/Narwhal). Stars help other people find the project.

<p align="center">
  <a href="https://docs.narwhal-inference.com/get-started/local-quick-start/"><img src="https://img.shields.io/badge/docs-Quick%20start-0f766e" alt="Quick start documentation"></a>
  <a href="https://docs.narwhal-inference.com/reference/cli/dev/"><img src="https://img.shields.io/badge/docs-narwhal%20dev%20commands-0f766e" alt="narwhal dev and local fleet command reference"></a>
  <a href="https://docs.narwhal-inference.com/reference/backends/"><img src="https://img.shields.io/badge/docs-vLLM%2C%20SGLang%20and%20TensorRT--LLM%20engines-0f766e" alt="vLLM, SGLang and TensorRT-LLM engine documentation"></a>
</p>

## What it does

<table width="100%" align="center">
  <thead>
    <tr>
      <th align="left" width="18%">Capability</th>
      <th align="left" width="52%">Behavior</th>
      <th align="left" width="30%">Guide</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td>Role hot-swap</td>
      <td>Reassigns prefill and decode roles across a GPU fleet, with NIXL key-value (KV) transfer between them</td>
      <td><a href="https://docs.narwhal-inference.com/concepts/"><img src="https://img.shields.io/badge/docs-Core%20concepts-0f766e" alt="Core concepts documentation"></a></td>
    </tr>
    <tr>
      <td>Serving</td>
      <td>Serves completion and chat requests, streamed or buffered, with latency-aware admission</td>
      <td><a href="https://docs.narwhal-inference.com/reference/#http-api"><img src="https://img.shields.io/badge/docs-HTTP%20API%20reference-0f766e" alt="HTTP API reference documentation"></a></td>
    </tr>
    <tr>
      <td>Fault tolerance</td>
      <td>Fails over to a warm-standby router, readmits engines against their live process generation, and joins or removes engines without a restart</td>
      <td><a href="https://docs.narwhal-inference.com/operate/"><img src="https://img.shields.io/badge/docs-Operating%20Narwhal-0f766e" alt="Operating Narwhal documentation"></a></td>
    </tr>
    <tr>
      <td>Measurement</td>
      <td>Profiles engines, runs ordered benchmark points, and keeps the evidence from each point</td>
      <td><a href="https://docs.narwhal-inference.com/measure/"><img src="https://img.shields.io/badge/docs-Measuring%20a%20fleet-0f766e" alt="Measuring a fleet documentation"></a></td>
    </tr>
    <tr>
      <td>Observability</td>
      <td>Exports router and engine metrics to Prometheus and a provisioned Grafana dashboard</td>
      <td><a href="https://docs.narwhal-inference.com/observe/monitoring/"><img src="https://img.shields.io/badge/docs-Setting%20up%20monitoring-0f766e" alt="Setting up monitoring documentation"></a></td>
    </tr>
    <tr>
      <td>Operator tooling</td>
      <td>Checks fleet files offline and collects private diagnostic bundles</td>
      <td><a href="https://docs.narwhal-inference.com/reference/#cli"><img src="https://img.shields.io/badge/docs-CLI%20reference-0f766e" alt="CLI reference documentation"></a></td>
    </tr>
    <tr>
      <td>Development mode</td>
      <td>Runs two to eight engines on one workstation under Linux, WSL2 or Apple silicon macOS, on a GPU or the CPU</td>
      <td><a href="https://docs.narwhal-inference.com/get-started/local-quick-start/"><img src="https://img.shields.io/badge/docs-Narwhal%20dev-0f766e" alt="Narwhal dev documentation"></a></td>
    </tr>
  </tbody>
</table>

## How engines change roles

The role controller scores the current role split and each split that differs from it by one engine. It uses measured engine profiles, offered demand, and resident work. It moves one engine only when the worst projected SLO ratio improves and every role, lifecycle, and resident-work guard passes. New requests follow the revised split. Resident requests finish on their assigned engines.

<p align="center">
  <a href="https://docs.narwhal-inference.com/concepts/role-control/"><img src="https://img.shields.io/badge/docs-Role%20control%20and%20capacity%20floors-0f766e" alt="Role control and capacity floors documentation"></a>
</p>

![Role controller changing engine roles with weights resident.](https://raw.githubusercontent.com/athrael-soju/Narwhal/main/docs/assets/architectures/hotswap.svg)

## Evaluation

The [evaluation](https://athrael.net/posts/evaluating-narwhal/) ran Narwhal v0.1.0, Dynamo Planner and Ray Serve LLM on identical six-engine hardware. It used two request schedules whose mix changes quickly. The table shows the share of offered requests that met the SLO, with prefix caching on. A request meets the SLO when it finishes normally, with a first token within 2.1 s and at most 45 ms per output token.

| Workload<img width="162" height="1" alt=""> | Narwhal<img width="101" height="1" alt=""> | Dynamo Planner<img width="47" height="1" alt=""> | Ray Serve LLM<img width="59" height="1" alt=""> |
| --- | --- | --- | --- |
| Chat and documents | **76.2%** | 56.8% | 51.7% |
| Mixed | **45.6%** | 21.7% | 37.1% |

Each configuration ran once. On mixed traffic, Narwhal's 95th-percentile time to first token was 11.3 s against 1.2 s for Ray Serve LLM.

## Installing

Install on Linux or WSL2, or on an Apple silicon Mac for the local target, with Python 3.11 or newer:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install narwhal-inference
narwhal-serve --version
narwhal --help
```

The wheel installs `narwhal`, `narwhal-engine`, `narwhal-serve`, `narwhal-attest`, `narwhal-profile`, `narwhal-check`, and `narwhal-witness`. See [Get started](https://docs.narwhal-inference.com/get-started/#install-the-package) and the [CLI reference](https://docs.narwhal-inference.com/reference/#cli).

## Bringing up a fleet

On SSH hosts, `narwhal deploy init` writes a NarwhalFleet file from the hosts and the model. From a management workstation, `narwhal deploy run` deploys a fleet to those hosts. On Kubernetes, the narwhal chart's controller runs the stages that apply to a cluster from one NarwhalFleet resource. [Get started](https://docs.narwhal-inference.com/get-started/) walks through both, and the [documentation site](https://docs.narwhal-inference.com/) has the rest.

<p align="center">
  <img src="https://raw.githubusercontent.com/athrael-soju/Narwhal/main/docs/assets/demo/narwhal-deploy.gif" alt="A terminal session in fast forward. python -m pip install narwhal-inference installs Narwhal 0.50.0. On a cleared screen, narwhal deploy run takes a fleet of eight engines on one SSH host, node-1, through every stage from Discover to Serve and measure. Its live view is replayed with the stage timings of a real run, which took 8 minutes 31 seconds. The view keeps one height and heads it with the host checks. The summary says first-fleet is serving and gives the router, Prometheus and Grafana addresses and the derived SLO targets, with the note that the fleet runs one router under it. The last part is a live recording of narwhal fleet watch on a fleet of eight engines from the start of a load run, with four prefill and four decode engines at first, played at about three times its speed. Within the first 40 seconds the controller switches three engines from prefill to decode, which the role column, the role history and the role switches line show. It ends with one prefill and seven decode engines, requests in flight on each decode engine and about 14 requests per second" width="100%">
</p>

## Contributing

<p align="center">
  <a href="https://github.com/athrael-soju/Narwhal/blob/main/CONTRIBUTING.md"><img src="https://img.shields.io/badge/community-Contributing-0f766e" alt="Contributing"></a>
  <a href="https://github.com/athrael-soju/Narwhal/blob/main/CODE_OF_CONDUCT.md"><img src="https://img.shields.io/badge/community-Code%20of%20conduct-0f766e" alt="Code of conduct"></a>
  <a href="https://github.com/athrael-soju/Narwhal/blob/main/SECURITY.md"><img src="https://img.shields.io/badge/community-Security%20policy-0f766e" alt="Security policy"></a>
</p>

## Sponsors

Sponsor Narwhal on [GitHub Sponsors](https://github.com/sponsors/athrael-soju) to fund GPU hours for fleet tests, backend compatibility testing across new engine releases, and reproducible multi-node evaluations. Organizations that sponsor at $100 a month or more get their logo in this section and on [narwhal-inference.com](https://narwhal-inference.com).

<p align="center">
  <a href="https://github.com/sponsors/athrael-soju"><img src="https://img.shields.io/badge/sponsor-GitHub%20Sponsors-0f766e" alt="Sponsor Narwhal on GitHub Sponsors"></a>
</p>

## Inspired by Arrow

Narwhal's scheduling algorithms are inspired by Arrow: Adaptive Scheduling Mechanisms for Disaggregated LLM Inference Architecture by Wu et al. (2025).

<p align="center">
  <a href="https://arxiv.org/abs/2505.11916"><img src="https://img.shields.io/badge/paper-Arrow%20%C2%B7%20arXiv%202505.11916-0f766e" alt="Arrow paper on arXiv"></a>
  <a href="https://github.com/athrael-soju/Narwhal/blob/main/CITATION.cff"><img src="https://img.shields.io/badge/cite-CITATION.cff-0f766e" alt="Citation metadata for Arrow and Narwhal"></a>
  <a href="https://github.com/athrael-soju/Narwhal/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-0f766e" alt="Apache-2.0 license"></a>
</p>
