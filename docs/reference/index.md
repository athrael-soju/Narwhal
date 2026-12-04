---
description: The installed commands, the configuration files and every reference page for the CLI, the configuration, the HTTP API, the telemetry and the files.
type: reference
---

# Reference

Look up an exact name, default or error here. For tasks, see [Deploy](../deploy/index.md) and [Operate](../operate/index.md).

| To look up | Go to |
| --- | --- |
| A command option | The page of the command under [Installed commands](#installed-commands). Each page lists the type, the default and the rules of every option. |
| A fleet setting | [NarwhalFleet](configuration/narwhalfleet.md) for the file `narwhal deploy` reads, or [Router fleet file](configuration/router-fleet-file.md) for the file `narwhal-serve --fleet` reads. |
| An HTTP response | [Completion routes](http-api/completions.md) for the status codes and error types of a client request, or [Control routes](http-api/control.md) for the lifecycle, engine, target and handoff routes. |

Metrics, alert rules and written files are under [Telemetry](#telemetry) and [Files](#files).

## Installed commands

The `narwhal-inference` package installs seven commands:

| Command | Purpose | `--format` |
| --- | --- | --- |
| [`narwhal`](cli/narwhal.md) | Deploy and act on a fleet, send requests to a local fleet and watch it, validate router fleet files and collect diagnostics. | Yes |
| [`narwhal-serve`](cli/narwhal-serve.md) | Run a router. | No |
| [`narwhal-engine`](cli/narwhal-engine.md) | Prepare and launch checked engine processes. | Yes |
| [`narwhal-check`](cli/narwhal-check.md) | Run the deployment preflight gates. | Yes |
| [`narwhal-profile`](cli/narwhal-profile.md) | Measure engine service curves and write router profiles. | Yes |
| [`narwhal-attest`](cli/narwhal-attest.md) | Serve the identity and attestation of one engine. | No |
| [`narwhal-witness`](cli/narwhal-witness.md) | Hold the lease through which a router pair on SSH hosts elects its primary. | No |

Every command accepts `--version`, which prints `narwhal-inference` and the version of the installed distribution.

`--format` accepts `text` or `json`, and the default is `text`. With `json`, the command prints one command result document on stdout and all other output on stderr. For the document, see [Command results and contract versions](files/command-results.md).

The `narwhal` command has five subcommands: `config`, `diagnostics`, [`deploy`](cli/deploy.md), [`fleet`](cli/fleet.md) and [`dev`](cli/dev.md). The commands that run as `python -m` are in [Module commands](cli/modules.md).

## Configuration files

| File | Sets | Reference |
| --- | --- | --- |
| NarwhalFleet | The whole fleet for `narwhal deploy`: the engines and the model, the target, the SLO, role control, serving, recovery and the measurements. `narwhal deploy init` writes it as `narwhal-fleet.yaml`. | [NarwhalFleet](configuration/narwhalfleet.md) |
| Secrets file | The control token, the engine API key, the SSH passwords and the model token of a fleet on SSH hosts. `spec.ssh.secretsFile` sets its path. | [SSH target](configuration/ssh.md) |
| Dev template | The model, the engine build, the ports and the role control settings of a local fleet. `spec.local.template` selects it. | [Local target and dev templates](configuration/local.md) |
| Router fleet file | The engines and the settings of one router. `narwhal-serve --fleet` reads it. | [Router fleet file](configuration/router-fleet-file.md) |
| Engine launch document | The GPUs, the transfer devices and the runtime settings of each engine. | [Engine launch settings](configuration/engine-launch.md) |
| Environment | The control token and the few other settings a command reads from its environment. | [Environment variables](configuration/environment.md) |
| Helm values | The values of the Narwhal Helm chart. | [Helm chart values](configuration/helm-values.md) |

## CLI

<div class="grid cards" markdown>

-   [`narwhal`](cli/narwhal.md)

    ---

    The root options, `narwhal config validate` and `inspect`, and `narwhal diagnostics collect`.

-   [`narwhal deploy`](cli/deploy.md)

    ---

    Every subcommand and option of `narwhal deploy`, by target.

-   [`narwhal fleet`](cli/fleet.md)

    ---

    `status`, `drain`, `readmit`, `reset` and `watch`, with every option.

-   [`narwhal dev`](cli/dev.md)

    ---

    `ask`, `watch` and `demo`, with every option.

-   [`narwhal-serve`](cli/narwhal-serve.md)

    ---

    Every router option: the listener, the journal, the standby, the lease and the resume.

-   [`narwhal-engine`](cli/narwhal-engine.md)

    ---

    Every subcommand and option of the engine launcher.

-   [`narwhal-check`](cli/narwhal-check.md)

    ---

    Every preflight option and every gate name.

-   [`narwhal-profile`](cli/narwhal-profile.md)

    ---

    Every profiling option and the options that exclude each other.

-   [`narwhal-attest`](cli/narwhal-attest.md)

    ---

    Every option of the attestation sidecar.

-   [`narwhal-witness`](cli/narwhal-witness.md)

    ---

    Every option of the lease witness.

-   [Module commands](cli/modules.md)

    ---

    The commands that run as `python -m`, such as the capacity trial and the monitoring stack.

</div>

## Configuration

<div class="grid cards" markdown>

-   [NarwhalFleet](configuration/narwhalfleet.md)

    ---

    The top-level fields, the map of `spec` sections, the cross-field rules and the small sections.

-   [Engines and model](configuration/engines.md)

    ---

    Every field of `spec.engines`.

-   [SSH target](configuration/ssh.md)

    ---

    Every field of `spec.ssh` and of the secrets file.

-   [Local target and dev templates](configuration/local.md)

    ---

    `spec.local`, every field of a dev template and the installed templates.

-   [SLO and role control](configuration/role-control.md)

    ---

    `spec.slo` and `spec.controller`, with the NarwhalFleet field names and the router fleet file key names.

-   [Serving](configuration/serving.md)

    ---

    `spec.serving`: admission, limits, the queue, retries and timeouts.

-   [Engine recovery](configuration/recovery.md)

    ---

    `spec.recovery` and `spec.recovery.health`.

-   [Profiling, calibration and fabric](configuration/measurement.md)

    ---

    `spec.profiling`, `spec.calibration`, `spec.fabric` and `spec.firstTokenMarginS`.

-   [NarwhalFleet status](configuration/status.md)

    ---

    Every `status` field, condition type, reason and printer column.

-   [Router fleet file](configuration/router-fleet-file.md)

    ---

    The `narwhal.fleet` document and the effective configuration that `narwhal config inspect` prints.

-   [Engine launch settings](configuration/engine-launch.md)

    ---

    The `spec.engines.launch` inputs and the `narwhal.engine-launch` document, by backend.

-   [Environment variables](configuration/environment.md)

    ---

    Every environment variable that a command or process reads.

-   [Helm chart values](configuration/helm-values.md)

    ---

    Every chart value and the objects that each renders.

</div>

## HTTP API

<div class="grid cards" markdown>

-   [Completion routes](http-api/completions.md)

    ---

    `POST /v1/completions` and `POST /v1/chat/completions`, with status codes and error types.

-   [Inspection routes](http-api/inspection.md)

    ---

    `GET /v1/models`, `/health`, `/ready` and `/metrics`.

-   [State route](http-api/state.md)

    ---

    Every field of `GET /narwhal/state`.

-   [Control routes](http-api/control.md)

    ---

    The lifecycle, engine, target and handoff routes and their authentication.

-   [Attestation sidecar routes](http-api/sidecar.md)

    ---

    The routes of `narwhal-attest`.

-   [Witness routes](http-api/witness.md)

    ---

    The lease routes of `narwhal-witness` and their signed headers.

</div>

## Telemetry

<div class="grid cards" markdown>

-   [Traffic metrics](telemetry/traffic-metrics.md)

    ---

    Request totals, admission, refusals, outcomes, latency histograms and SLO budget metrics.

-   [Role control metrics](telemetry/control-metrics.md)

    ---

    Role change, controller decision, demand evidence and decode floor metrics.

-   [Engine and runtime metrics](telemetry/engine-metrics.md)

    ---

    Engine role, pool, health, availability, readiness, lifecycle and membership metrics.

-   [Deployment and process metrics](telemetry/process-metrics.md)

    ---

    Deployment status, restart counts, witness, endpoint picker and tool metrics.

-   [Alert rules](telemetry/alerts.md)

    ---

    Every shipped alert with its expression, duration, severity and meaning.

</div>

## Files

<div class="grid cards" markdown>

-   [Run directory](files/run-directory.md)

    ---

    The layout of a run directory on each target and the evidence each stage writes.

-   [Run record and deployment status](files/run-record.md)

    ---

    The `narwhal.deployment-run` and `narwhal.deployment-status` documents.

-   [Request journal](files/journal.md)

    ---

    Every field of a `narwhal.journal` row.

-   [Profile and calibration files](files/profiles.md)

    ---

    The profile store, its samples file, the first-token calibration and the profiling limits.

-   [Router state files](files/router-state.md)

    ---

    The state handoff, the lease file, the witness state file and the lifecycle and membership documents.

-   [Command results and contract versions](files/command-results.md)

    ---

    The `narwhal.command-result` document and every versioned schema.

-   [Diagnostic bundle](files/diagnostic-bundle.md)

    ---

    The files and the manifest of a diagnostic bundle, and what redaction removes.

-   [Attestation and fabric evidence](files/evidence.md)

    ---

    The attestation document, the engine contract and the fabric evidence files.

-   [Release manifest](files/release-manifest.md)

    ---

    Every field of the release manifest and how its signature is checked.

-   [Capacity trial files](files/capacity-trial.md)

    ---

    The workload file of a capacity trial, its thresholds and the result files.

</div>

## Stages and backends

<div class="grid cards" markdown>

-   [Deployment stages](stages.md)

    ---

    Every stage of each target, with its scope, order and timeout key.

-   [Engine backends](backends.md)

    ---

    What each of `vllm`, `sglang`, `trtllm` and `llamacpp` supports.

</div>
