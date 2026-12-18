<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/narwhal-inference/Narwhal/main/docs/assets/social-card-dark.png">
    <img src="https://raw.githubusercontent.com/narwhal-inference/Narwhal/main/docs/assets/social-card.png" alt="The dithered Narwhal logo beside the name Narwhal and the line &quot;Adaptive disaggregated inference on a role-free fleet&quot;" width="100%">
  </picture>
</p>

<p align="center">
  <a href="https://pypi.org/project/narwhal-inference/"><img src="https://img.shields.io/pypi/v/narwhal-inference" alt="Latest PyPI version"></a>
  <img src="https://img.shields.io/badge/license-Apache--2.0-blue" alt="Apache-2.0 license">
  <a href="https://scorecard.dev/viewer/?uri=github.com/narwhal-inference/Narwhal"><img src="https://api.scorecard.dev/projects/github.com/narwhal-inference/Narwhal/badge" alt="OpenSSF Scorecard"></a>
  <a href="https://docs.narwhal-inference.com/"><img src="https://img.shields.io/badge/Documentation-0f766e" alt="Documentation"></a>
</p>

## What is Narwhal?

Narwhal is a disaggregated inference framework. It hot-swaps prefill and decode roles as demand changes, without reloading model weights. It runs on a [single GPU](https://docs.narwhal-inference.com/deploy/local/) or across [multi-node deployments](https://docs.narwhal-inference.com/deploy/).

<p align="center">
  <img src="https://raw.githubusercontent.com/narwhal-inference/Narwhal/main/docs/assets/demo/narwhal-dev-roles.gif" alt="The live view of narwhal dev demo on four llama.cpp engines, two prefill and two decode. Under long replies one engine moves from prefill to decode. When long prompts arrive, two engines move to prefill, which leaves three prefill engines and one decode engine after five role switches" width="100%">
</p>

## Try it out

On Linux, WSL2 or an Apple silicon Mac, with Python 3.11 or newer, no GPU needed:

```bash
python -m pip install narwhal-inference
narwhal dev demo
```

`demo` downloads the engine and a model under one billion parameters (0.3 GB on the CPU, 1.0 GB with CUDA 12) and starts four llama.cpp engines and a router. It sends long replies for 30 seconds, then long prompts for 30 seconds, and its live view shows engines changing roles as the workload shifts.

<p align="center">
  <a href="https://codespaces.new/narwhal-inference/Narwhal?quickstart=1"><img src="https://github.com/codespaces/badge.svg" alt="Open in GitHub Codespaces"></a>
</p>

Or skip the install: the button opens a codespace with Narwhal installed, where the same command runs on the CPU.

Then ask the fleet something, and shut it down when you're done. `--delete` removes `runs/dev`, including its logs:

```bash
narwhal dev ask "What is the capital of France?"
narwhal deploy down --target local --delete
```

To run vLLM, SGLang or TensorRT-LLM engines on one NVIDIA GPU instead, see [Installed templates](https://docs.narwhal-inference.com/reference/configuration/local/#installed-templates).

If you found Narwhal useful, [drop a star](https://github.com/narwhal-inference/Narwhal)!

## How it compares

The [evaluation](https://athrael.net/posts/evaluating-narwhal/) ran Narwhal v0.1.0, Dynamo Planner and Ray Serve LLM on identical six-engine hardware, under rapidly changing workloads.

<table width="100%">
  <thead>
    <tr>
      <th align="left" width="40%">Workload</th>
      <th align="left" width="20%">Narwhal</th>
      <th align="left" width="20%">Dynamo Planner</th>
      <th align="left" width="20%">Ray Serve LLM</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td>Chat and documents</td>
      <td><b>76.2%</b></td>
      <td>56.8%</td>
      <td>51.7%</td>
    </tr>
    <tr>
      <td>Mixed</td>
      <td><b>45.6%</b></td>
      <td>21.7%</td>
      <td>37.1%</td>
    </tr>
  </tbody>
  <tfoot>
    <tr>
      <td colspan="4">Share of offered requests that met the SLO, with prefix caching on: a first token within 2.1 s and at most 45 ms per output token.</td>
    </tr>
  </tfoot>
</table>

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

![Role controller changing engine roles with weights resident.](https://raw.githubusercontent.com/narwhal-inference/Narwhal/main/docs/assets/architectures/hotswap.svg)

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
  <img src="https://raw.githubusercontent.com/narwhal-inference/Narwhal/main/docs/assets/demo/narwhal-deploy.gif" alt="A terminal session in fast forward. python -m pip install narwhal-inference installs Narwhal 0.50.0. On a cleared screen, narwhal deploy run takes a fleet of eight engines on one SSH host, node-1, through every stage from Discover to Serve and measure. Its live view is replayed with the stage timings of a real run, which took 8 minutes 31 seconds. The view keeps one height and heads it with the host checks. The summary says first-fleet is serving and gives the router, Prometheus and Grafana addresses and the derived SLO targets, with the note that the fleet runs one router under it. The last part is a live recording of narwhal fleet watch on a fleet of eight engines from the start of a load run, with four prefill and four decode engines at first, played at about three times its speed. Within the first 40 seconds the controller switches three engines from prefill to decode, which the role column, the role history and the role switches line show. It ends with one prefill and seven decode engines, requests in flight on each decode engine and about 14 requests per second" width="100%">
</p>

## Contributing

<p align="center">
  <a href="https://github.com/narwhal-inference/Narwhal/blob/main/CONTRIBUTING.md"><img src="https://img.shields.io/badge/community-Contributing-0f766e" alt="Contributing"></a>
  <a href="https://github.com/narwhal-inference/Narwhal/blob/main/CODE_OF_CONDUCT.md"><img src="https://img.shields.io/badge/community-Code%20of%20conduct-0f766e" alt="Code of conduct"></a>
  <a href="https://github.com/narwhal-inference/Narwhal/blob/main/SECURITY.md"><img src="https://img.shields.io/badge/community-Security%20policy-0f766e" alt="Security policy"></a>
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
  <a href="https://github.com/narwhal-inference/Narwhal/blob/main/CITATION.cff"><img src="https://img.shields.io/badge/cite-CITATION.cff-0f766e" alt="Citation metadata for Arrow and Narwhal"></a>
  <a href="https://github.com/narwhal-inference/Narwhal/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-0f766e" alt="Apache-2.0 license"></a>
</p>
