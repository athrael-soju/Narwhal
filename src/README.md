# Source layout

| Path           | Contents                                         |
| -------------- | ------------------------------------------------ |
| `src/narwhal/` | Python package and scheduling implementation     |
| `tools/`       | Operator commands and support scripts            |
| `config/`      | Shipped configuration examples                   |
| `docs/`        | Repository documentation and GitHub Pages source |
| `deploy/`      | Optional deployment infrastructure               |
| `tests/`       | Unit tests and shared fixtures                   |
| `overrides/`   | Theme template of the documentation site         |

## Packages

| Area                                                                                | Package                                               |
| ----------------------------------------------------------------------------------- | ----------------------------------------------------- |
| HTTP routes, router construction, admission, request execution and responses       | `serving/`                                            |
| Placement, role control, demand, cost scoring and engine availability              | `scheduling/`                                         |
| Engine HTTP client, API dialects, KV connectors, role switching, fabric lifecycle and attestation | `engines/`                               |
| Engine lifecycle, engine monitoring, persisted state, the control token, leases and failover | `runtime/`                                 |
| Calibration probes, cost-model fitting and profile storage                         | `profiling/`                                          |
| Fleet preflight and KV transfer checks                                              | `diagnostics/`                                        |
| Prometheus metrics and request journals                                             | `observability/`                                      |
| Config models, JSON loading, validation and serialization                          | `config/`                                             |
| Dev templates, the `narwhal deploy --target local` fleet, and `narwhal dev ask`, `watch` and `demo` | `dev/` |
| Engine launch plans and checks, stage runs, process supervision, attestation capture and `narwhal deploy` | `deployment/` |
| `narwhal fleet`: the router pair client, the fleet actions and their action log    | `fleet/`                                              |
| Engine backend registry and backend implementations                                 | `backends/`, `backends/<name>/`                       |
| The Gateway API Inference Extension endpoint picker                                 | `gateway/`                                            |
| The `narwhal` root command, command results, and shared command options and failure messages | `command.py`, `command_results.py`, `cli_support.py` |
| Credential redaction for command results, diagnostic bundles and deploy messages  | `redaction.py`                                        |
| Process identity from `/proc`, owner-only file writes and file digests            | `processes.py`, `files.py`                            |
| Serving entry point, versioned document contracts, the Kubernetes API group, the installed version and build identity, and shared types | `cli.py`, `contracts.py`, `provenance.py`, `types.py` |

Paths are relative to `src/narwhal/`.

## Import rules

- Keep engine-specific code in `backends/`.
- Load a backend with `narwhal.backends.load`.
- Import a name from the module that defines it.
- Use only the standard library in the modules listed under `STANDALONE` in `tools/maintenance/check_boundary.py`.
- Don't move or rename modules that container images, Helm charts, or deploy stages run with `python -m`. Released images and charts depend on those module paths, and `make boundary` does not catch these renames, so reviewers check them manually.

`make boundary` also enforces the package rules listed under `RULES` in `tools/maintenance/check_boundary.py`, printing the broken rule name for each violation.

## Metrics

When you add or remove a metric, update `tests/data/metric_series.json`.
