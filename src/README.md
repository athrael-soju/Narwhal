# Source layout

Use this page to find the package that owns a change.

| Path           | Contents                                         |
| -------------- | ------------------------------------------------ |
| `src/narwhal/` | Python package and scheduling implementation     |
| `tools/`       | Operator commands and support scripts            |
| `config/`      | Shipped configuration examples                   |
| `docs/`        | Repository documentation and GitHub Pages source |
| `deploy/`      | Optional deployment infrastructure               |
| `tests/`       | Unit tests and shared fixtures                   |
| `overrides/`   | Theme template of the documentation site         |

## Source responsibilities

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

Paths are relative to `src/narwhal/`. Put each change in the package that implements the operation or stores the state.

`serving/lifecycle.py` manages individual requests. `runtime/lifecycle/` handles engine drains and replacement.

`deployment/` splits by concern. `pipeline/` runs stages and records runs, `spec/` reads the fleet inputs and resources, `capacity/` budgets the fabric and estimates fit, and `provision/` builds launch records, discovers hosts and starts engines. Each deploy target has its own package, `ssh/` and `kubernetes/`. A module that an image, the chart or a deploy stage starts with `python -m` stays directly under `deployment/`, since released images name its path.

`make boundary` checks these import rules with `tools/maintenance/check_boundary.py`:

- Outside `backends/`, code loads a backend with `narwhal.backends.load` and names no engine-specific term.
- `profiling/` and `diagnostics/` import from `runtime/` only `runtime/control_token.py`, in `profiling/probe/drain.py` and `diagnostics/bundle.py`.
- `runtime/` imports `serving/` at run time only for `Membership`, in `runtime/state.py`. Its other imports from `serving/` are type-only, under `TYPE_CHECKING`.
- Config models import scheduling definitions from `scheduling/control.py` and serving policy from `serving/policy.py`. Loading either module loads no router construction in `serving/router/` or `serving/app.py`.
- Loading the stage runner in `deployment/pipeline/runner/`, `deployment/spec/inputs.py`, `deployment/pipeline/commands.py`, the CRD schema in `deployment/spec/fleet_resource/` or the fleet environment in `deployment/spec/fleet_env.py` loads neither the SSH client in `deployment/spec/hosts.py` nor the SSH target in `deployment/ssh/target/`.
- Loading the router (`cli.py` and `serving/`) loads no module of `profiling/probe/`.
- A standalone module runs where Narwhal is not installed, so it imports only the standard library, also inside its functions. `STANDALONE` in the tool lists them.
- A name imported from a subpackage module, such as `profiling/probe/engine.py`, comes from the module that defines it.

`observability/metrics/render.py` yields the metric families in a fixed order. `prometheus-client` writes and parses the exposition formats: no module writes or parses metrics text itself. Metric names, types, labels, help texts, histogram buckets and conditional emission are part of the metrics contract, and `tests/data/metric_series.json` lists the families each process exports.

Type injected HTTP transports as `httpx.AsyncBaseTransport`. Each wire contract has a document schema identifier, such as `narwhal.state`.

The chart contains a rendered copy of the dashboard at `deploy/helm/narwhal/files/observability/grafana-narwhal.json`. After you change `grafana-narwhal.json` or a backend's queries, run `.venv/bin/python tools/maintenance/crd_schema.py`. If the copy is out of date, the unit tests fail.
