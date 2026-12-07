# Contributing

## Setting up the checkout

Fork [Narwhal](https://github.com/athrael-soju/Narwhal) and clone your fork:

```bash
git clone git@github.com:YOUR-USERNAME/Narwhal.git
cd Narwhal
git remote add upstream https://github.com/athrael-soju/Narwhal.git
git fetch upstream
git switch -c describe-your-change upstream/main
```

Run all `make` commands from the repository root. `make help` lists them.

`make setup` creates `.venv` if missing and installs the package with its development dependencies, pinned by `constraints-dev.txt`. Each pin includes the SHA-256 hash of every distribution PyPI publishes for it. `tools/maintenance/install_pinned.py` installs only the resolved pins in pip's hash-checking mode, then installs the package without resolving its dependencies:

```bash
make setup
```

Install the pre-commit hooks:

```bash
.venv/bin/pre-commit install
```

Run the local checks. `make check` builds the documentation, so install its tools first:

```bash
make docs-setup
make check
```

To add or change a pin, write it as a bare `name==version` line, with an environment marker (`; marker`) if it needs one, and regenerate the hashes with `python tools/maintenance/hash_constraints.py`. An install fails when it needs a package that the file does not pin, or a package with no wheel for the interpreter. After any change to `pyproject.toml` or `constraints-dev.txt`, reinstall against the pins with:

```bash
make sync
make docs-setup
```

To use an existing virtual environment, set `VENV_PYTHON`. It applies to `make sync`, tests, linting, formatting, and documentation:

```bash
make sync VENV_PYTHON=/path/to/venv/bin/python
```

A venv created with `uv venv` has no pip. In it, `install_pinned.py` runs the same steps with `uv pip`, which needs `uv` on `PATH`.

These targets run the checks:

| Command                    | Action                                                                                                                                         |
| -------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| `make check`               | Runs the checks of CI's `checks` job: publication, version metadata and boundary checks, Ruff lint and formatting, mypy, `make chart-check`, unit tests, the documentation link checker, `make docs-lint` and `make docs-build` |
| `make lint`, `make format` | Runs Ruff in check mode and reports lint and formatting errors                                                                                 |
| `make types`               | Runs mypy on the `narwhal` package in `src/` and on `tools/`, with the settings in `pyproject.toml`, and fails on untyped function definitions |
| `make publication`         | Scans the Git index for private files, files that `.gitignore` ignores, and private key material                                               |
| `make versions`            | Checks that the `pyproject.toml` version has the form `MAJOR.MINOR.PATCH` and equals the `CITATION.cff` version                                |
| `make boundary`            | Fails when a module in `src/narwhal/` outside `backends/` imports a backend package or uses an engine-specific term, or an import breaks a rule of [Source responsibilities](#source-responsibilities) |
| `make links`               | Checks links and HTML targets in unfenced Markdown, heading anchors, and canonical Narwhal URLs                                                |
| `make docs-lint`           | Checks the type, word count and wording of each page under `docs/`, as [Page types and writing rules](#page-types-and-writing-rules) describes |
| `make docs-build`          | Builds the public site in strict mode and reports navigation, asset, and rendering errors                                                      |
| `make test`                | Runs the unit suite with the options in `TEST_ARGS`                                                                                            |
| `make unit`                | Runs the full unit suite on `UNIT_JOBS` workers and fails when branch coverage falls below the floor in `pyproject.toml`                      |
| `make generate`            | Regenerates the chart files, doc tables and reference layouts from their sources                                                              |
| `make chart-check`         | Installs the pinned helm and kubeconform into `local/bin`, then lints, renders and validates the chart against pinned schemas for each release in `tools/maintenance/chart_check.py`, and fails when a rendered container reads the control token or the engine key into its environment |
| `make chart-e2e`           | Installs the pinned kind and kubectl too, then runs the chart and the fleet controller on kind and fails over its router pair                   |
| `make envtest`             | Installs the pinned `kube-apiserver` and `etcd` into `local/bin`. The tests in `tests/deployment/kubernetes_control/test_apiserver.py` check the access stage and the controller's Role against that API server, without a job controller or a kubelet, and skip when either binary is missing |
| `make local-e2e`           | Runs a fleet with `narwhal deploy --target local` on CPUs, sends it a request and removes it                                                    |
| `make fleet-qualify`       | Deploys a fleet on SSH hosts, checks it with the capacity trial and the monitoring stack, and stops it                                          |

Stage new files with `git add` before running `make publication`.

To apply safe Ruff fixes and formatting, use:

```bash
make fix
```

`make fix` formats `src/`, `tools/`, and `tests/`. It stops before formatting if any lint errors remain.

Pass pytest options through `TEST_ARGS`:

```bash
make test TEST_ARGS='-k failover -v'
```

`make unit` and `make check` always run the full unit suite and ignore `TEST_ARGS`, including one set in the environment.

The remote CI runs on each push to a pull request that targets `main` and is not a draft, and when such a draft becomes ready for review. On a first contribution, it waits for a maintainer's approval. For a task PR, run `make check` locally. To run the remote CI on any branch, start it from GitHub Actions or with `gh workflow run ci.yml --ref <branch>`.

On the GitHub-hosted runners, the suite covers:

- `make check`
- the unit suite and installed-wheel checks on Python 3.11 through 3.15
- the documentation build and unit suite from an extracted source distribution on Python 3.12

### Writing tests

Each package of `src/narwhal/` has its tests in `tests/<package>/`.

- A test is a pytest function that exercises the package through its public interface, with real objects and files.
- Shared setup lives in fixtures: a package's own in `tests/<package>/conftest.py`, those several packages use in `tests/conftest.py`.
- A family of cases is one test with `pytest.mark.parametrize` and readable ids.
- An error test asserts the exception and the field, engine or limit its message names, not the whole message.
- Ruff refuses `time.sleep`, `asyncio.sleep`, `unittest.mock` and `unittest.TestCase` in tests. Use `monkeypatch` for environment variables and the working directory.
- A test has 5 s to run, or 30 s when marked `slow`.
- `make unit` enforces `fail_under` in `[tool.coverage.report]`.

### Writing docstrings, comments and help text

Each module and each public class, function and method has a docstring of one sentence on one line. Ruff refuses a public name without one in `src`, `tools` and `overrides`, and a module or class without one in `tests`. A test function has none, because its name states the behavior, and the unit suite fails on one that does.

Say what the thing is for, and leave the arguments and the steps to the code.

| Kind | Form | Example |
| --- | --- | --- |
| Module, class or record | Noun phrase | `"""Decode drift tracker with a health verdict for each engine."""` |
| Function that acts | Starts with its verb | `"""Remove an engine from placement until it is readmitted."""` |
| Function that returns a value | Names the value | `"""Engines on probation."""` |
| Predicate | Starts with "Whether" | `"""Whether the placement price fits the budget of its phase."""` |
| Test module | "Tests for" and the behavior | `"""Tests for decode drift windows and health verdicts."""` |
| Fixture | Names what it provides | `"""Fake clock at t=1000 s."""` |

Write a comment only for what the code cannot say: a constraint from outside Narwhal, a reason the code does not show, or the meaning of a fixture value. When a better name can replace the comment, change the name.

```python
# coreutils timeout exits 124 when the limit expires and 137 after its KILL.
```

`make generate` builds the CLI reference pages from the `--help` text, so the help text is documentation:

- A command description starts with a verb, and its first sentence has at most 25 words.
- An option's help is a noun phrase that names the value, in lower case with no final period. A flag's help starts with a verb.
- A condition follows the value in its own sentence.

```python
action.add_argument(
    "--engine-count",
    type=int,
    help="number of engines, from 2 to 8. Applies when demo writes the fleet file "
    "(default: the template's count, 4)",
)
```

### Chart checks

Run `make chart-check` after a change to any of these:

- the chart under `deploy/helm/narwhal`
- `deployment/spec/fleet_resource/` or `deployment/spec/fleet_env.py`
- `deploy/ha/haproxy.cfg`
- the monitoring files in `src/narwhal/observability/stack`
- the Kubernetes launch backend

Run `make chart-e2e` manually after a change to any of these:

- the fleet controller
- the chart's controller, RBAC, admission policy or direct engines
- the router or HAProxy objects
- the router lease

To run `make chart-e2e` locally, you need Docker and about 3 GB of memory. The `chart-e2e` workflow runs nightly on `main` and on pull requests that change the workflow or `tools/maintenance/chart_e2e.py`. Before merging a milestone pull request, run the workflow on its integration branch. In the command below, replace `milestone/<number>-<slug>` with the branch name.

```bash
gh workflow run chart-e2e.yml --ref milestone/<number>-<slug>
```

To measure the router's per-request bookkeeping cost, run `python tools/measurement/bookkeeping_bench.py`. It prints one JSON line per measurement with the median microseconds per call. `--calls` sets the calls per round (default 20000) and `--rounds` the rounds (default 7).

To count client errors through `deploy/ha/haproxy.cfg` across router takeovers, pull the HAProxy image that `DEFAULT_IMAGE` in `tools/measurement/takeover_check.py` pins by digest, and run `python tools/measurement/takeover_check.py --out runs/takeover/<name>`. The check starts two simulated engines, a router pair and HAProxy in Docker, offers 2 requests per second of open-loop load, stops the active router with SIGTERM twice, and restarts it as a standby as soon as it exits.

- `--signal KILL` sends SIGKILL.
- `--restart-after` restarts the stopped router that many seconds after the new holder is ready.
- `--takeover-after` sets how many probes the standby fails before it takes over (default 4, 0.25 seconds apart).
- `--both` also stops the standby with SIGTERM and restarts both routers at once, each a standby of the other.

The check writes `report.json`, the per-request rows and the HAProxy log to the `--out` directory. It exits 1 when a client request fails, apart from a request in flight on a killed router. It also exits 1 when both routers report ready at once.

### Qualification

| Tier | Runs | Command | Passes when |
| --- | --- | --- | --- |
| Unit and contracts | On each pull request to `main` that is not a draft | `make check` | Every check and test passes and coverage meets the required minimum |
| Local end to end | On pull requests that can affect a local fleet | `make local-e2e` | The local fleet deploys, answers a request and stops |
| Kubernetes end to end | Nightly on `main`, on pull requests that change the workflow or `tools/maintenance/chart_e2e.py`, and before a milestone pull request merges | `make chart-e2e` | All [chart checks on kind](deploy/helm/narwhal/README.md#checking-the-chart) pass |
| Router performance | Before a milestone PR merges | `.venv/bin/python -m tools.measurement.router_benchmark.cli compare` with `--min-ratio` | The branch's median relayed frames per router CPU-second, divided by the corresponding median on `main`, meets or exceeds the threshold for this host and these options. |
| Fleet | Before a milestone PR merges, once per engine backend | `make fleet-qualify` | `plan`, `run` and `down` succeed, and every check in the fleet table below passes |

Each qualification command returns a nonzero exit status if its tier fails.

`make local-e2e` runs `narwhal deploy --target local` on CPUs: `init` with the default llama.cpp template, `plan`, `run` and `status`, one request through the router, and `down --delete`. It downloads the llama.cpp build and a small model, and fails when a command fails, a live check does not hold or the request returns no token. CI runs it on a pull request that changes `src/narwhal/` outside `gateway/` and the SGLang and TensorRT-LLM backends, `pyproject.toml`, `constraints-dev.txt`, the `Makefile`, `.github/workflows/ci.yml`, `tools/maintenance/install_pinned.py` or the check itself.

To check the router's relay efficiency, compare `src/` of `main` and of the integration branch on one quiet host:

```bash
.venv/bin/python -m tools.measurement.router_benchmark.cli compare --base-src <main>/src --branch-src src \
  --cpus <list> --rates <rates> --min-ratio <threshold> --out runs/router-benchmark/<commit>-<n>
```

On the same quiet host, compare one commit with itself five times using the same options and omitting `--min-ratio`. Record the lowest and highest ratios. Set `threshold = lowest - (highest - lowest)`. The benchmark exits with status 3 if the branch-to-main ratio is missing or falls below `--min-ratio`. Save each comparison under `runs/router-benchmark/` with the private records. Name its directory with the branch commit and run number.

Run `make fleet-qualify` once for each backend, using its SSH fleet file and capacity trial file. To compare latency with an earlier passing run, supply its `result.json` with `--baseline`. Leave `spec.ssh.monitoring.prometheusListenAddress` and `spec.ssh.monitoring.grafanaBindAddress` unset in the fleet file.

```bash
make fleet-qualify FLEET=path/to/narwhal-fleet.yaml TRIAL=path/to/trial.json \
  QUALIFY_ARGS="--baseline runs/qualification/<earlier run>/result.json"
```

Each qualification starts a new run and repeats profiling, calibration and the trial. The command first runs `narwhal deploy plan` to check for ports held by another fleet, then runs `narwhal deploy run --trial`. After the checks, it runs `narwhal deploy down`. It also attempts cleanup if qualification fails or is interrupted. The run files remain in the run directory on each host.

| Check | Passes when |
| --- | --- |
| `status` | Every stage passed, every live check holds and no container is unrecorded |
| `fleet` | Every deployed engine is active and accepts new requests. Every router responds and at least one router reports ready. |
| `monitoring` | **Prometheus:** Every deployed engine, sidecar, router and witness has a scrape target that reports up. All rules evaluate successfully. Since the trial began, `NarwhalWatchdog` must have fired and no other alert may have fired. **Grafana:** Queries on the **Narwhal Orchestrator** dashboard must return data. The queries listed in `MAY_BE_EMPTY` may return no data, as may the **Lease witness** panel when the fleet has no witness. |
| `trial` | The capacity trial met the thresholds of the trial file |
| `baseline` | With `--baseline`, compare runs with the same backend, engine count, GPUs, model and trial file. At each request rate, compare median TTFT and median TPOT separately. Each must be at most its baseline median multiplied by `--max-ratio` (default 1.1). |

Find `result.json`, the `run/` directory and each command's output in the qualification output directory. By default, the command creates that directory under `runs/qualification/`. Use `--out` to choose its path. The result document has type `narwhal.fleet-qualification`. Keep the results with the private records. `--release-manifest` and `--skip-signature-check` are passed to `narwhal deploy`. CI does not run this tier: the repository is public, and a self-hosted runner would hold SSH access to the GPU hosts.

To inspect a running fleet in Grafana, deploy it as described in [Deploying to SSH hosts](docs/deploy/ssh.md) and run `narwhal deploy tunnel`. Open the **Narwhal Orchestrator** dashboard and save screenshots of the relevant panels with the private records. The qualification command tears down its fleet after the checks.

### Documentation preview

Install the documentation tools:

```bash
make docs-setup
```

Start the local preview:

```bash
make docs-serve
```

Open `http://127.0.0.1:8000/Narwhal/` in a browser.

If port 8000 is in use, run `make docs-serve DOCS_PORT=8001` and open `http://127.0.0.1:8001/Narwhal/`.

Run the strict build before submitting documentation changes:

```bash
make docs-build
```

Any documentation warning fails the build.

## Behavior changes

Add focused tests for serving and recovery changes, and validate process replacement and router failover on a deployed fleet with the release drills.

Put operator settings in `FleetConfig` and document them in `config/fleet.example.json`, keeping secret values in environment variables. `NARWHAL_FLEET` selects the fleet configuration.

Keep the engine contract portable, leaving hardware, model, image, and launch details to the deployment automation. The fleet configuration records the compatibility fields that Narwhal verifies.

Update the docs whenever a config field, route, journal field, metric, CLI flag, or operator procedure changes.

## Contributing a GPU recipe

To contribute a Narwhal dev template for a new small CUDA GPU, follow the checks and pull request workflow above. Submit the working template with qualification evidence. The evidence records the GPU, driver, model and runtime versions, the free-memory reserve and peak startup memory, both directed KV transfers, and the routed completion. A contribution for a GPU from another vendor includes a measured template. It may also include discovery, memory accounting, engine launch and a compatible transfer runtime.

## Repository layout

| Path           | Contents                                         |
| -------------- | ------------------------------------------------ |
| `src/narwhal/` | Python package and scheduling implementation     |
| `tools/`       | Operator commands and support scripts            |
| `config/`      | Shipped configuration examples                   |
| `docs/`        | Repository documentation and GitHub Pages source |
| `deploy/`      | Optional deployment infrastructure               |
| `tests/`       | Unit tests and shared fixtures                   |
| `overrides/`   | Theme template of the documentation site         |

### Source responsibilities

| Area                                                                                | Package                                               |
| ----------------------------------------------------------------------------------- | ----------------------------------------------------- |
| HTTP routes, router construction, admission, request execution, and responses       | `serving/`                                            |
| Placement, role control, demand, cost scoring, and engine availability              | `scheduling/`                                         |
| Engine HTTP client, API dialects, KV connectors, role switching, fabric lifecycle, and attestation | `engines/`                               |
| Engine lifecycle, engine monitoring, persisted state, the control token, leases, and failover | `runtime/`                                 |
| Calibration probes, cost-model fitting, and profile storage                         | `profiling/`                                          |
| Fleet preflight and KV transfer checks                                              | `diagnostics/`                                        |
| Prometheus metrics and request journals                                             | `observability/`                                      |
| Config models, JSON loading, validation, and serialization                          | `config/`                                             |
| Dev templates, the `narwhal deploy --target local` fleet, and `narwhal dev ask`, `watch` and `demo` | `dev/` |
| Engine launch plans and checks, stage runs, process supervision, attestation capture, and `narwhal deploy` | `deployment/` |
| `narwhal fleet`: the router pair client, the fleet actions and their action log    | `fleet/`                                              |
| Engine backend registry and backend implementations                                 | `backends/`, `backends/<name>/`                       |
| The Gateway API Inference Extension endpoint picker                                 | `gateway/`                                            |
| The `narwhal` root command, command results, and shared command options and failure messages | `command.py`, `command_results.py`, `cli_support.py` |
| Credential redaction for command results, diagnostic bundles and deploy messages  | `redaction.py`                                        |
| Process identity from `/proc`, owner-only file writes, and file digests            | `processes.py`, `files.py`                            |
| Serving entry point, versioned document contracts, the Kubernetes API group, the installed version and build identity, and shared types | `cli.py`, `contracts.py`, `provenance.py`, `types.py` |

Paths are relative to `src/narwhal/`. Put each change in the package that implements the operation or holds the state.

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

`observability/metrics/render.py` yields the metric families in a fixed order. `prometheus-client` writes and parses the exposition formats: no module writes or parses metrics text itself. Metric names, types, labels, help texts, histogram buckets, and conditional emission are part of the metrics contract, and `tests/data/metric_series.json` lists the families each process exports.

Type injected HTTP transports as `httpx.AsyncBaseTransport`. Each wire contract carries a document schema identifier, such as `narwhal.state`.

### Modules

Each module under `src/narwhal/` has a row here or in a table below, at a path relative to `src/narwhal/`. A package's `__init__.py` has a row when it holds code.

| Module | Contents |
| --- | --- |
| `__init__.py` | `__version__` |
| `command.py` | `narwhal`: the root parser, which hands each subcommand to its package |
| `cli.py` | `narwhal-serve`, run with `python -m narwhal.cli` in the router pods |
| `cli_support.py` | `--version`, `--metrics-url`, the seconds option type and failure messages that every command shares |
| `command_results.py` | Command results: the JSON document and exit status of each command |
| `contracts.py` | Versioned document contracts and the Kubernetes API group |
| `provenance.py` | The installed distribution's version, the source digest and the build stamp of journals and benchmark files |
| `redaction.py` | Credential redaction for command results, diagnostic bundles and deploy messages |
| `types.py` | Roles, request phases, failure classes, and the request and engine records that packages share |
| `logo.py` | The Narwhal logo as terminal art |
| `config/__init__.py` | The configuration models that other packages import |
| `config/model.py` | `FleetConfig`, `EngineSpec`, `EngineContract`, `HardwareSpec` and `ProfileValidationPolicy` |
| `config/loading.py` | Fleet file loading, with each omitted field's default from its dataclass |
| `config/validation.py` | Cross-field checks of a loaded `FleetConfig` |
| `config/serialization.py` | The fleet document of a `FleetConfig` |
| `config/environment.py` | Environment references in endpoint fields |
| `config/inspection.py` | Checks of fleet settings that read files and the environment |
| `config/cli.py` | `narwhal config` |
| `scheduling/control.py` | `SLO`, `Thresholds`, role flips and the prefill floor |
| `scheduling/prefill.py` | The prefill estimate that every scheduler consumer prices with |
| `scheduling/costs.py` | Prefill and decode cost, load and SLO checks |
| `scheduling/demand.py` | Arrivals and the demand model |
| `scheduling/window.py` | Rate-independent demand history |
| `scheduling/monitor.py` | Per-engine load from scheduler events |
| `scheduling/availability.py` | Engine ejection, readmission timing and holds |
| `scheduling/health.py` | Sustained per-engine decode latency drift |
| `scheduling/outcomes.py` | Time buckets of request SLO outcomes |
| `scheduling/scoring.py` | Split scores and projections of a role split |
| `scheduling/consolidation.py` | Demand evidence that makes a decode-to-prefill consolidation safe |
| `scheduling/reactive.py` | `ReactivePolicy`: the role control step |
| `scheduling/controller.py` | Reactive role control with adjacent-split scoring and floor recovery |
| `scheduling/scheduler/placement.py` | `GlobalScheduler` placement, pricing, availability and engine health |
| `scheduling/scheduler/occupancy.py` | Decode occupancy projection and decode admission |
| `scheduling/scheduler/roles.py` | `RoleChanges` role changes and controller decisions |
| `serving/app.py` | `create_app`: the router's FastAPI app and its routes |
| `serving/policy.py` | `ServingPolicy`: queue capacity and retry settings |
| `serving/retry.py` | Transient failure classes, jitter and the router-wide retry quota |
| `serving/admission.py` | Bounded FIFO admission |
| `serving/ingress.py` | Request size bounds and cancellation on disconnect |
| `serving/dispatch.py` | Engine selection by role and resident requests |
| `serving/execution.py` | One request's attempts: preparation, pricing, prefill and decode |
| `serving/completion.py` | Output caps and completion bodies |
| `serving/lifecycle.py` | `RequestLifecycle`: one request's state |
| `serving/handoff.py` | KV lease bounds of the handoffs to each engine |
| `serving/records.py` | Engine request headers, overload rejections and refusals |
| `serving/response.py` | Streaming responses that close their ownership |
| `serving/outcomes.py` | Outcome reasons, client error types and error responses |
| `serving/saturation.py` | Event loop lag and request sizing time |
| `serving/seats.py` | Per-engine prefill and decode seats |
| `serving/schemas.py` | Pydantic models of the public HTTP responses |
| `serving/engines_api.py` | The engine membership routes |
| `serving/lifecycle_api.py` | The engine drain and readmission routes |
| `serving/startup.py` | Start checks: the saved handoff, first-token calibration and the engine set |
| `serving/router/routing.py` | `NarwhalRouter` construction, request admission and live state |
| `serving/router/membership.py` | `Membership` engine membership snapshot and its generation |
| `serving/router/sizing.py` | `RequestSizer` input counts and prefix-cache evidence |
| `serving/router/verification.py` | `SuspectVerifier` leg failure classes and suspect verification |
| `engines/client.py` | `EngineClient`: engine HTTP requests, tokenization and probes |
| `engines/wire.py` | The HTTP/1.1 client of engine connections |
| `engines/stream.py` | Server-sent event parsing and token counts |
| `engines/dialect.py` | `EngineDialect`: the interface of an engine API dialect |
| `engines/connector.py` | `KvHandoff` and the KV connector interfaces |
| `engines/handoff.py` | One request's prefill and decode legs |
| `engines/metrics.py` | `EngineMetrics`: an engine's metrics, read through the `Series` each backend names |
| `engines/kv_events.py` | KV cache events and their decoders |
| `engines/residency.py` | `ResidencyIndex`: an engine's resident prefix blocks |
| `engines/residency_feed.py` | The KV event subscription that feeds a `ResidencyIndex` |
| `engines/prefix.py` | Prefix-block identity of prompt tokens |
| `engines/validation.py` | KV transfers that role pins permit |
| `engines/role_switch.py` | `RoleSwitcher`: role changes held by the router or by the engine |
| `engines/fabric.py` | `FabricLifecycle`: an engine backend's fabric release timing and bind check |
| `engines/trust.py` | The engine endpoints that may receive the engine credential |
| `engines/engine_key.py` | The engine key of one tool run and the process check of its connections |
| `engines/host_process.py` | Start times of an engine container or process on its host |
| `engines/pod_identity.py` | The live identity of an engine container in a Kubernetes pod |
| `engines/attestation.py` | Engine identity and attestation documents, their checks and their reads from a sidecar, and the identity read of an engine that publishes no process start |
| `engines/attestation_server.py` | `narwhal-attest`: the attestation sidecar of one engine |
| `engines/fence.py` | The lease fence of a sidecar, and the router writes signed with a lease epoch that pass it |
| `runtime/state.py` | Router state snapshots and signed handoffs |
| `runtime/control_token.py` | The router's control token and its signatures, with the standard library only |
| `runtime/lease.py` | Router failover leases, and the file lease of SSH hosts |
| `runtime/standby.py` | Lease renewal, the standby loop and the router fenced by a sidecar's refusal |
| `runtime/fencing.py` | The router's lease epoch at the engine sidecars: the fence it raises and its signed role writes |
| `runtime/control.py` | The lease a router starts with, and its claim or standby at start |
| `runtime/monitoring.py` | The monitoring, liveness, readmission and control loops |
| `runtime/release.py` | Peer KV release rounds after an engine drains |
| `runtime/transfer_refresh.py` | Refresh of consumers whose transfer state is stale |
| `runtime/residency.py` | The router's view of each sidecar's resident prefix blocks |
| `runtime/listeners.py` | Bind checks of the router and engine ports |
| `runtime/kubernetes_api.py` | The in-cluster Kubernetes API client, informer and workqueue |
| `runtime/kubernetes_lease.py` | The router and controller election on a `coordination.k8s.io` Lease |
| `runtime/witness.py` | `narwhal-witness`: the lease a router pair on SSH hosts elects through |
| `runtime/witness_lease.py` | The router's lease held at `narwhal-witness` |
| `runtime/lifecycle/records.py` | Lifecycle errors, drain records and readmission outcomes |
| `runtime/lifecycle/manager.py` | `LifecycleManager` drain and hold state, and the engine sets a drain or readmission may name |
| `runtime/lifecycle/identity.py` | Process identity binding, capture and profile recovery checks |
| `runtime/lifecycle/readmission.py` | Readmission validation |
| `runtime/lifecycle/join.py` | Join validation and the generation that adds an engine |
| `runtime/lifecycle/leave.py` | Leave drains and the generation that removes an engine |
| `profiling/model.py` | Profile coefficients, measured domains and capacity |
| `profiling/fitting.py` | Cost curve fitting and cross-validation |
| `profiling/store.py` | `ProfileStore`: validated per-engine cost models |
| `profiling/generation.py` | Process generations, and the profiles and calibration they bind |
| `profiling/membership.py` | Profile and calibration checks of an engine set |
| `profiling/calibration.py` | The first-token calibration document check that the router runs |
| `profiling/tasks.py` | Task cancellation of profiling runs |
| `profiling/probe/engine.py` | Engine metric scrapes, tokenization, prompt sizing and completion bodies |
| `profiling/probe/sweep.py` | Sweep grids and their bounds from live engine limits |
| `profiling/probe/prefill.py`, `decode.py`, `warm.py` | Cold prefill, decode token-gap and warm prefill probes |
| `profiling/probe/prime.py` | Discarded requests that serve an engine before its sweep |
| `profiling/probe/pairing.py` | Paired transports that send a handoff's legs to two engines |
| `profiling/probe/instance.py` | One engine's profile from its sweeps |
| `profiling/probe/neighbours.py` | Paced load on engines that share a GPU group |
| `profiling/probe/fleet.py` | Fleet profiling run |
| `profiling/probe/drain.py` | Router drain check of the engines a role-switching sweep uses |
| `profiling/probe/offline.py` | TTFT refit and profile merge |
| `profiling/probe/calibrate.py` | The first-token calibration run of `narwhal-check --calibrate-first-token` |
| `profiling/probe/cli.py` | `narwhal-profile` |
| `diagnostics/bundle.py` | `narwhal diagnostics`: bounded router snapshots and artifacts |
| `diagnostics/check/report.py` | Gate outcomes |
| `diagnostics/check/engines.py` | Reach, calibration, contract, model, pace and tokenize gates |
| `diagnostics/check/profiles.py` | Profile, profile generation and SLO gates |
| `diagnostics/check/transfer.py` | KV handoff production and directed transfer gates |
| `diagnostics/check/evidence.py` | Directed KV evidence snapshots, writing and verification |
| `diagnostics/check/preflight.py` | Gate order for one preflight run |
| `diagnostics/check/cli.py` | `narwhal-check` |
| `observability/journal.py` | The JSONL request journal |
| `observability/restarts.py` | Restart counts of supervised processes and pod containers |
| `observability/targets.py` | Prometheus HTTP discovery groups of the engines |
| `observability/tools.py` | Metrics a tool serves while it sends requests to engines |
| `observability/metrics/families.py` | `prometheus-client` families: the gauges, counters and SLO-scaled histograms Narwhal builds, the `/metrics` route and registry that serve them, and the samples it reads |
| `observability/metrics/traffic.py`, `runtime.py`, `engines.py`, `control.py` | The router's metric families, by section |
| `observability/metrics/deployment.py` | The deployment status families |
| `observability/metrics/render.py` | Order of the router's metric families |
| `observability/stack/artifacts.py` | Monitoring mounts staged in a private deployment directory |
| `observability/stack/chart_dashboard.py` | The Helm chart's Grafana dashboard |
| `deployment/remote.py` | Host steps that run in the release's `narwhal-host` image |
| `deployment/credential_files.py` | Credential files that a container's command loads into its environment, and their Kubernetes volumes |
| `deployment/host_image.py` | The `narwhal-host` image's entry point, run with `python -m` |
| `deployment/host_http.py` | The HTTP checks a deploy makes from a host, run with `python -m` |
| `deployment/balancer.py` | The SSH router pair's load balancer |
| `deployment/model_fetch.py` | The `model` stage's checkpoint fetch, run with `python -m` |
| `deployment/model_host.py` | Checkpoint staging in a model directory, run on hosts before Narwhal is installed |
| `deployment/cli.py` | `narwhal deploy` |
| `deployment/load_trial.py` | Synthetic load client of the capacity trial and the measurement tools, run with `python -m` |
| `deployment/kubernetes_gate.py` | What a gate Job runs around its command, and the files its log returns |
| `deployment/kubernetes_controller.py` | The fleet controller's process, run with `python -m` |
| `deployment/kubernetes/controller/controller.py` | The fleet controller, which runs the Kubernetes stage graph for the namespace's `NarwhalFleet` |
| `deployment/kubernetes/controller/reconcile.py` | One reconcile pass: nodes, policy, secrets, the stage run and the stop |
| `deployment/kubernetes/controller/publish.py` | The fleet status the controller publishes: conditions, stages, engines and routers |
| `deployment/kubernetes/controller/exports.py` | Export requests: the Jobs that copy a fleet's evidence out, and their answers |
| `deployment/kubernetes/controller/fleet_requests.py` | Fleet requests: the `fleet-request` annotation, the routers' replies and the answers |
| `deployment/kubernetes/controller/grafana.py` | The Grafana admin Secret the controller makes for the monitoring stack |
| `deployment/kubernetes/controller/settings.py` | The controller's settings file, checked against the namespace's state volume |
| `deployment/kubernetes/controller/fencing.py` | The controller Lease and the transport that refuses writes once it is lost |
| `deployment/kubernetes/controller/runs.py` | The run directories the controller keeps in its state volume |
| `deployment/kubernetes/controller/passes.py` | One reconcile pass of a fleet: its record, outcome and the notes it logs |
| `deployment/kubernetes/controller/fleets.py` | The fields of a NarwhalFleet object that the controller reads |
| `deployment/kubernetes/controller/router_storage.py` | Router storage requests, compared by quantity |
| `deployment/kubernetes/controller/log.py` | The logger every controller module writes to; operators filter on its name |
| `deployment/pipeline/graph.py` | Stage graphs: stages, facts and rerun rules |
| `deployment/pipeline/deploy_graph.py` | The fleet deployment stage graph |
| `deployment/pipeline/run_record.py` | Run record contract and the run directory lock |
| `deployment/pipeline/runner/runner.py` | Run a stage graph in a run directory, skipping each stage whose recorded result holds |
| `deployment/pipeline/runner/contract.py` | The runner's contract types: inputs, outcomes, stops, observers, topologies and results |
| `deployment/pipeline/runner/context.py` | What a stage's action receives: its instance, inputs, records and the run's controls |
| `deployment/pipeline/runner/run.py` | One execution of a stage graph: planning, dispatch, settling and the run record |
| `deployment/pipeline/runner/scheduling.py` | Which stage instances run next, together or alone, and how their ends settle the run |
| `deployment/pipeline/runner/freshness.py` | Whether a passed stage instance is still fresh, and what an input change invalidates |
| `deployment/pipeline/runner/records.py` | The run record's stage entries: attempts, ends, passes and the Jobs each attempt made |
| `deployment/pipeline/runner/reusing.py` | Reuse of an earlier run's passed stages, checked against host fingerprints and evidence |
| `deployment/pipeline/commands.py` | Time limits, interruption and failures of a stage's commands, on any target |
| `deployment/pipeline/stages.py` | Bounded helper processes and their output |
| `deployment/pipeline/stage_worker.py` | The subreaper that holds one helper tree until release |
| `deployment/pipeline/progress.py` | What `narwhal deploy` shows: plain lines or a live terminal view |
| `deployment/pipeline/deployment_status.py` | The deployment status document each router exports |
| `deployment/pipeline/target_stages.py` | Stage computations that the deploy targets share: the profile, calibrate and fleet-limits files, the attestation outcome and the engines a router readmits |
| `deployment/pipeline/action_env.py` | The variables each deploy action reads from the workstation and the fleet file |
| `deployment/pipeline/command_rows.py` | The result rows and refusals that every target's deploy commands report |
| `deployment/pipeline/supervision.py` | Long-lived processes a deployment leaves running |
| `deployment/spec/inputs.py` | `InputError`, the input variables, settings and SLO limits that every target reads |
| `deployment/spec/release_manifest.py` | The release manifest: every image and chart of a release, by digest |
| `deployment/spec/fleet_spec.py` | The fleet file, on SSH hosts and on Kubernetes |
| `deployment/spec/router_settings.py` | The router sections of a `NarwhalFleet` |
| `deployment/spec/deploy_init.py` | `narwhal deploy init` for SSH hosts |
| `deployment/spec/hosts.py` | Host inventory and SSH commands against pinned host keys |
| `deployment/spec/topology.py` | Machines, their engines and their fabric values |
| `deployment/spec/role_env.py` | Role environments and the helper snapshots of each backend |
| `deployment/spec/fleet_resource/identity.py` | The `NarwhalFleet` names: API group and kind, keys, conditions, environment names and limits |
| `deployment/spec/fleet_resource/patterns.py` | The regular expressions and lengths the schema's fields share |
| `deployment/spec/fleet_resource/rules.py` | Builders for the schema's typed fields and the CEL rules its sections share |
| `deployment/spec/fleet_resource/engines.py` | The schema's engine section: launch, model volume, ports, fetch, nodes and tolerations |
| `deployment/spec/fleet_resource/serving.py` | The schema's images, release, SLO, profiling, calibration, fabric, router and timeout fields |
| `deployment/spec/fleet_resource/targets.py` | The schema's SSH and local target sections |
| `deployment/spec/fleet_resource/schema.py` | The complete fleet spec and status schema and its printer columns |
| `deployment/spec/fleet_resource/crd.py` | The CustomResourceDefinition built from the schema, its digest and the spec defaults |
| `deployment/spec/fleet_env.py` | Conversion between a `NarwhalFleet` spec and the deploy variables, with the checks it needs |
| `deployment/capacity/estimate.py` | The first-token estimate that `plan` prints, from the model's `config.json` |
| `deployment/capacity/cache_groups.py` | Cache-equivalence groups of the engine roles |
| `deployment/capacity/fabric_budget.py` | Fabric workload variables and budgets, link records and edge evidence |
| `deployment/capacity/fabric.py` | Fabric qualification: transfer measurement, budgets and directed edges |
| `deployment/capacity/feasibility.py` | The estimate of whether the first-token budget fits `slo.ttft_s` |
| `deployment/provision/reuse.py` | Evidence of an earlier run directory that a new run reuses |
| `deployment/provision/discovery.py` | Host discovery and the generated deployment configuration |
| `deployment/provision/inspection_probe.py` | The probe source that SSH discovery and the Kubernetes discovery pod share |
| `deployment/provision/images.py` | The `images` stage: release images and role files on SSH hosts |
| `deployment/provision/engine_launch.py` | Launch selection, GPU exposure and profiling limits of the engines |
| `deployment/provision/native_engine.py` | Native engine processes: identity, start and stop |
| `deployment/provision/direct_start.py` | A backend's engines started as plain processes |
| `deployment/provision/direct_engine_set.py` | The Helm chart's direct engine values, from a backend's direct start |
| `deployment/ssh/target/deployment.py` | The SSH target's core: hosts, containers, the stage table and what `narwhal deploy` calls |
| `deployment/ssh/target/preparation.py` | Host preparation stages: access, model, discovery and images |
| `deployment/ssh/target/engines.py` | Engine and attestation sidecar stages on SSH hosts: prepare, start, check and live checks |
| `deployment/ssh/target/measurement.py` | Measurement stages on SSH hosts: cache, fabric, inventory, attestation, profile, limits |
| `deployment/ssh/target/routers.py` | Router and witness stages on SSH hosts: preflight, start, readmission and live checks |
| `deployment/ssh/target/supervised.py` | Supervised router and witness processes: their supervisor, homes and replacement |
| `deployment/ssh/target/frontends.py` | The load balancer and monitoring stages and their live checks |
| `deployment/ssh/target/status.py` | The deployment status a run publishes |
| `deployment/ssh/target/teardown.py` | `down` and the removal of unrecorded and stray resources |
| `deployment/ssh/target/trial_run.py` | The capacity trial on SSH hosts: offered rates, reconciled with the routers' journals |
| `deployment/ssh/commands.py` | The `narwhal deploy --target ssh` commands: init, plan, run, status, down and the host tools |
| `deployment/ssh/inputs.py` | The SSH target's inputs, the router pair they describe, and their checks |
| `deployment/ssh/listen_ports.py` | The ports a fleet listens on by host, and `plan`'s check of what holds them |
| `deployment/ssh/trial.py` | The capacity trial's definition, prerequisites and Prometheus series checks |
| `deployment/ssh/reconcile.py` | Join of client offers to router journals and counters |
| `deployment/kubernetes/graph.py` | The Kubernetes stage graph |
| `deployment/kubernetes/target/deployment.py` | The Kubernetes target's core: the cluster, fleet objects, the stage table and stop |
| `deployment/kubernetes/target/credentials.py` | The engine key and router token: their HMACs, the key check and the recorded credential |
| `deployment/kubernetes/target/gate_runs.py` | Gate Jobs of a stage attempt: create, adopt, wait, read and clean up |
| `deployment/kubernetes/target/access.py` | The access and model stages: cluster permissions, image pulls and the model volume |
| `deployment/kubernetes/target/nodes.py` | The discover stage: engine nodes, their inventory, pinned trees, free ports and host records |
| `deployment/kubernetes/target/engines.py` | Engine and attestation sidecar stages: prepare, install, start, pin and check |
| `deployment/kubernetes/target/measurement.py` | Measurement stages: cache, transfer, fabric, attestation, profile, calibration and limits |
| `deployment/kubernetes/target/routers.py` | Router stages and checks: preflight, router start, readmission, status and fleet requests |
| `deployment/kubernetes/target/job_shell.py` | The SSH runner's `run` over gate Jobs, for the fabric stages' host scripts |
| `deployment/kubernetes/target/contexts.py` | The parts of a stage context that Jobs outside a stage attempt use |
| `deployment/kubernetes/jobs.py` | Gate Jobs: their commands, spec digest, results, pod failure causes and limits |
| `deployment/kubernetes/placement.py` | Engine nodes: where each role runs, the risk of losing a node, and node inspection scripts |
| `deployment/kubernetes/rollout.py` | Release images, chart values and the rollout state of the fleet's workloads |
| `deployment/kubernetes/cluster.py` | The cluster client: the API client in the controller, kubectl on a workstation |
| `deployment/kubernetes/inputs.py` | The Kubernetes target's inputs and their checks |
| `deployment/kubernetes/objects.py` | The engine, gate Job, router and HAProxy objects the controller derives, and their pruning |
| `deployment/kubernetes/export.py` | Export Jobs that copy a fleet's evidence out of the state volume |
| `deployment/kubernetes/fleet.py` | Fleet requests: the `fleet-request` annotation and the controller's answers |
| `deployment/kubernetes/cli.py` | The workstation side of `narwhal deploy --target kubernetes` |
| `deployment/kubernetes/commands.py` | The `narwhal deploy --target kubernetes` commands: plan, run, status and down |
| `deployment/launch_engine/runtime.py` | The run salt, keyed digests and launcher code digests |
| `deployment/launch_engine/checkpoint.py` | Checkpoint file digests and status, also run by discovery on engine hosts |
| `deployment/launch_engine/accelerators.py` | GPU inventory, also run by discovery on engine hosts |
| `deployment/launch_engine/plan.py` | Launch plan building and loading |
| `deployment/launch_engine/settings.py` | Runtime fields that become engine launch flags |
| `deployment/launch_engine/docker.py` | Docker commands, interrupted-command reconciliation and the running serving container |
| `deployment/launch_engine/check.py` | Runtime check, the launch wrapper's probe and the check that a cache layout matches its plan |
| `deployment/launch_engine/verdict.py` | Verdict on runtime probe output, also run in a Kubernetes engine pod |
| `deployment/launch_engine/inspection.py` | Engine host inspection before launch |
| `deployment/launch_engine/probe.py` | Live HTTP probe of a started engine |
| `deployment/launch_engine/evidence.py` | Evidence and failed checks of `inspect-host` and `probe` |
| `deployment/launch_engine/validation.py` | `narwhal-engine inspect-host` and `probe` |
| `deployment/launch_engine/backend.py` | Launcher, live probe, cache capture, transfer measurement and model dimension interfaces for backends |
| `deployment/launch_engine/start.py` | Container start and shared-GPU start |
| `deployment/launch_engine/kubernetes.py` | Kubernetes engine pod manifests and the check of the pod's records |
| `deployment/launch_engine/pod.py` | Engine pod steps, run with the engine image's Python |
| `deployment/launch_engine/engine_set.py` | The engine StatefulSet's values, from every engine's Kubernetes launch plan |
| `deployment/launch_engine/cli.py` | `narwhal-engine` |
| `deployment/attestation_contract/evidence.py` | Matches the live engine to its checked plan, captures and reads its server fields, and reads model dimensions |
| `deployment/attestation_contract/document.py` | Engine attestation document assembly |
| `deployment/attestation_contract/capture.py` | One engine's attestation captures, in attempts, and the published one |
| `deployment/attestation_contract/sidecar.py` | Attestation sidecar serving and verification |
| `deployment/attestation_contract/pod_engine.py` | The engine container of a pod, as its attestation sidecar sees it |
| `deployment/attestation_contract/pod_evidence.py` | The evidence a Kubernetes engine pod keeps, served and fetched |
| `deployment/attestation_contract/fleet.py` | Router engine contract finalization |
| `deployment/attestation_contract/cli.py` | Contract tool command, run with `python -m` |
| `dev/deploy_commands.py` | The `narwhal deploy --target local` commands: init, plan, run, status and down |
| `dev/cli.py` | `narwhal dev` |
| `dev/target.py` | The `narwhal deploy --target local` fleet on one workstation |
| `dev/launch.py` | The local target's stages |
| `dev/graph.py` | The `narwhal deploy --target local` stage graphs |
| `dev/template.py` | Dev templates, their model files, GPUs and ports |
| `dev/downloads.py` | Template downloads, checked against their SHA-256 |
| `dev/direct.py` | A dev fleet whose engines start as plain processes |
| `dev/lifecycle.py` | The local fleet's lifecycle document, lock, start, status and stop |
| `dev/ask.py` | `narwhal dev ask` |
| `dev/watch.py` | `narwhal dev watch` |
| `dev/demo.py` | `narwhal dev demo` |
| `fleet/watch.py` | What `narwhal fleet watch` reads from the router that controls a fleet |
| `gateway/picker.py` | The router the picker sends to: the holder of the router Lease |
| `gateway/watch.py` | The picker's view of the router Lease and the router pods |
| `gateway/ext_proc.py` | The Envoy external processing service |
| `gateway/metrics.py` | The picker's metrics and their listener |
| `gateway/cli.py` | The picker, run with `python -m narwhal.gateway.cli` |
| `backends/__init__.py` | `EngineBackend`, the backend registry and `load` |
| `backends/vllm/__init__.py`, `backends/sglang/__init__.py`, `backends/trtllm/__init__.py`, `backends/llamacpp/__init__.py` | Each backend's `EngineBackend` |
| `backends/vllm/dialect.py`, `backends/sglang/dialect.py`, `backends/trtllm/dialect.py`, `backends/llamacpp/dialect.py` | The engine API dialect |
| `backends/vllm/connector.py`, `backends/sglang/connector.py`, `backends/trtllm/connector.py`, `backends/llamacpp/connector.py` | KV connectors |
| `backends/vllm/identity.py`, `backends/sglang/identity.py`, `backends/trtllm/identity.py`, `backends/llamacpp/identity.py` | Engine identity reads |
| `backends/vllm/kv_events.py`, `backends/sglang/kv_events.py`, `backends/trtllm/kv_events.py`, `backends/llamacpp/kv_events.py` | KV cache event decoding |
| `backends/vllm/metrics.py`, `backends/sglang/metrics.py`, `backends/trtllm/metrics.py`, `backends/llamacpp/metrics.py` | Engine metric names |
| `backends/vllm/dev.py`, `backends/sglang/dev.py`, `backends/trtllm/dev.py`, `backends/llamacpp/dev.py` | The backend's runtime checks and direct start on a workstation |
| `backends/sglang/role_switch.py` | Engine-held role switching |
| `backends/vllm/launch.py`, `backends/sglang/launch.py`, `backends/trtllm/launch.py` | The backend's `EngineLauncher` |
| `backends/vllm/plan.py`, `backends/sglang/plan.py`, `backends/trtllm/plan.py` | Runtime validation and the engine's serve arguments |
| `backends/vllm/runtime.py`, `backends/sglang/runtime.py`, `backends/trtllm/runtime.py` | The launcher that each launch copies, run with the engine image's Python |
| `backends/vllm/check.py` | vLLM's runtime check probe. SGLang and TensorRT-LLM run `launch_engine/check.launcher_probe` |
| `backends/vllm/probe_reader.py`, `backends/sglang/probe_reader.py`, `backends/trtllm/probe_reader.py` | The runtime probe's output reader, run with the engine image's Python |
| `backends/vllm/discovery.py`, `backends/sglang/discovery.py`, `backends/trtllm/discovery.py` | The discovered runtime and sequence limit |
| `backends/vllm/attestation.py`, `backends/sglang/attestation.py`, `backends/trtllm/attestation.py` | Attestation captures and evidence |
| `backends/vllm/captures.py`, `backends/trtllm/captures.py` | Cache layout captures and measurement |
| `backends/vllm/cache_capture_hook.py`, `backends/trtllm/cache_capture_hook.py` | The hook that captures the cache layout inside the engine |
| `backends/vllm/inspections.py` | Attestation inspections, run with the engine image's Python |
| `backends/sglang/transfer_measure.py` | KV handoff payload measurement, run on engine hosts |

`make observe` runs `src/narwhal/observability/stack/start/cli.py`:

| Module                                      | Contents                                         |
| ------------------------------------------- | ------------------------------------------------ |
| `src/narwhal/observability/stack/make_targets.py`       | Router origin validation and the Prometheus router targets |
| `src/narwhal/observability/stack/start/services.py`     | Listener and service contracts                   |
| `src/narwhal/observability/stack/start/stack.py`        | Docker Compose control                           |
| `src/narwhal/observability/stack/start/listeners.py`    | Listener occupancy and owner diagnostics         |
| `src/narwhal/observability/stack/start/readiness.py`    | Service, dashboard and target readiness          |
| `src/narwhal/observability/stack/start/cli.py`          | Startup sequence and command                     |

The router benchmark runs `tools/measurement/router_benchmark/cli.py`:

| Module                                             | Contents                                                      |
| -------------------------------------------------- | ------------------------------------------------------------- |
| `tools/measurement/router_benchmark/cpus.py`       | CPU lists, SMT siblings, CPU allocation, pinning and CPU time |
| `tools/measurement/router_benchmark/fleet.py`      | Simulated fleet, engine roles and profiles                    |
| `tools/measurement/router_benchmark/processes.py`  | Child environment, readiness, process records and shutdown    |
| `tools/measurement/router_benchmark/files.py`      | Private output files                                          |
| `tools/measurement/router_benchmark/client.py`     | Load client process                                           |
| `tools/measurement/router_benchmark/sampling.py`   | Router, client, engine and core samples                       |
| `tools/measurement/router_benchmark/report.py`     | Rate rows, stop conditions and the benchmark point            |
| `tools/measurement/router_benchmark/comparison.py` | Alternating runs and the comparison document                  |
| `tools/measurement/router_benchmark/render.py`     | Report and comparison text                                    |
| `tools/measurement/router_benchmark/run.py`        | One run: engines, router, rate sweep and report               |
| `tools/measurement/router_benchmark/cli.py`        | Options and command                                           |

`narwhal fleet` runs `src/narwhal/fleet/cli.py`:

| Module                          | Contents                                                                 |
| ------------------------------- | ------------------------------------------------------------------------ |
| `src/narwhal/fleet/routers.py`  | The router pair client: reads from either router, acts at the lease holder only |
| `src/narwhal/fleet/actions.py`  | `status`, `drain`, `readmit` and `reset`, and their result documents     |
| `src/narwhal/fleet/record.py`   | The action log, `<run>/fleet/actions.jsonl`                              |
| `src/narwhal/fleet/cli.py`      | Options, the SSH and Kubernetes paths, and the command                  |

The chart holds a rendered copy of the dashboard at `deploy/helm/narwhal/files/observability/grafana-narwhal.json`. After you change `grafana-narwhal.json` or a backend's queries, run `.venv/bin/python tools/maintenance/crd_schema.py`. The unit suite fails while the copy differs.

### Working files and deployment artifacts

Keep evaluation builders, deployment-specific datasets, experiment configurations, generated results, and paper working files outside the tracked source tree.

| Data                                      | Location                                                                                         |
| ----------------------------------------- | ------------------------------------------------------------------------------------------------ |
| Local profiles, journals, and run outputs | `runs/`                                                                                          |
| Working fleet configurations              | `config/fleet.json` or the ignored `config/fleet.*.json` pattern                                 |
| `narwhal deploy` fleet files and secrets  | The ignored `narwhal-fleet.yaml`, `narwhal-fleet-secrets.yaml` and `ssh.known_hosts` that `init` writes, or the ignored `config/fleet.yaml`, `config/fleet.*.yaml` and `config/*-secrets.*` patterns |
| `narwhal deploy` run directories          | The ignored `.narwhal/runs/`                                                                     |
| Live engine addresses and site paths      | Those ignored files, or node URLs from the ignored fleet file through the documented endpoint syntax |
| `narwhal fleet` action logs               | `fleet/actions.jsonl` in the run directory under `runs/`                                         |
| Helm values files of a deployment         | The ignored `config/helm/` directory                                                             |

A benchmark point's `summary.shareable.json` is the one evidence file meant for publication. Benchmark evidence lists its contents. It keeps `narwhal_revision`, `model_id`, `benchmark_client_version`, `engine_version`, `checkpoint_revision` and `gpu_shape` exactly as the plan supplies them, so review those labels for sensitive data before you publish the file.

Site automation provides the hosts, their credentials and packages, the network configuration, and the staged checkpoint and engine image, as the production boundary lists. The transfer fabric that it configures must pass Qualify the transfer fabric.

## Issues

Use the [issue chooser](https://github.com/athrael-soju/Narwhal/issues/new/choose) to report a failure, request a feature, or suggest a documentation correction. New issues receive a label from their source:

| Label           | Use for                                      | Set by                        |
| --------------- | -------------------------------------------- | ----------------------------- |
| `bug`           | A confirmed failure or regression            | Bug report form               |
| `enhancement`   | A new capability or behavior change         | Feature request form          |
| `documentation` | A change to operator or contributor guidance | Documentation correction form |
| `triage`        | An issue awaiting its label                  | Blank issue                   |

Maintainers replace `triage` with the applicable label. When the issue contributes to a planned deliverable, set a milestone.

### Milestone delivery

For each newly scoped milestone:

1. Create one issue in the milestone.
2. Create the integration branch `milestone/<number>-<slug>` from current `main`, using the milestone number.
3. List the milestone's tasks as a numbered task list in the issue.
4. Branch `issue/<number>-<task>-<slug>` from the integration branch after the task's prerequisites merge, using the issue number and task number.
5. Open the task PR against the integration branch.
6. Update dependent work from the integration branch before review.
7. Check off each task after its PR merges and its criteria pass.
8. Open the milestone PR from the integration branch to `main` as a draft, and mark it ready for review after you check off every task.
9. Merge the milestone PR after you check off every task and the milestone criteria pass.
10. Close the issue and the milestone.

The issue records the outcome, scope, exclusions, dependencies, tasks, acceptance criteria, integration branch, and starting commit. Each task records its prerequisites and acceptance criteria as nested checkboxes, plus its package and required checks when they differ from the issue's defaults. In the issue's **How it is tested** section, link to [Qualification](#qualification) and list any additional checks the milestone requires.

Link cross-milestone prerequisites explicitly. Deliver shared contracts through the defining milestone's merge to `main`, then update dependent integration branches from `main` after it lands.

### Hardware and model selection

Keep Narwhal's scope and shared contracts hardware and GPU agnostic. Select hardware and model inputs when the work starts, and keep those selections, pinned execution inputs, and raw evidence in the private locations under [Working files and deployment artifacts](#working-files-and-deployment-artifacts).

Keep hardware and model identities out of public milestone and issue text, comments, and attachments, including copied configuration and logs.

## Pull requests

Push your branch to your fork, or to `athrael-soju/Narwhal` as a maintainer, and open a pull request in `athrael-soju/Narwhal`.

A task PR targets its [milestone integration branch](#milestone-delivery). A milestone PR or a standalone change targets `main`.

Keep each branch to one change, and open a draft while work continues.

The PR description covers the problem, the resulting behavior, and how you checked it. It names the relevant issue and, for a task, its task number. For a bug fix, include reproduction steps. Note any checks that require hardware. Sanitize logs and configuration before attaching them.

The `Check PR description` check runs `tools/maintenance/check_pull_request.py` from `main` on each pull request that is not a draft. It fails unless the description meets these rules:

- The **Change** and **Checks** sections of the template are filled in, and **Reproduction** too for a `fix`.
- The box that says you read and followed both guides is ticked.
- It has at most 400 words outside fenced code.
- It has none of the filler or generic headings that [Page types and writing rules](#page-types-and-writing-rules) lists.
- For a `feat`, a `fix`, a `perf` or a breaking change, it links a Narwhal issue. If the change touches `src/`, the pull request also edits `CHANGELOG.md`.

The check skips pull requests that a bot opens and those that a maintainer labels `guide-exempt`, such as a milestone PR that needs a longer description. To run it yourself, use `python3 tools/maintenance/check_pull_request.py <number>` with an authenticated `gh`.

A maintainer converts a pull request that does not follow this guide to a draft, and closes it after 14 days without an update.

Use a Conventional Commit prefix in the PR title, such as `fix: preserve queued requests` or `feat: add an engine dialect`. The required PR title check tests the prefix before squash merge. The prefix sets the release impact. Use `docs:` only for documentation changes.

Release Please proposes a patch release when a release contains only documentation changes.

Add each change that users of Narwhal can notice to `## [Unreleased]` in `CHANGELOG.md`, in the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) format. Use the subsections Added, Changed, Deprecated, Removed, Fixed and Security, in that order, and leave out empty ones. Write one line per change for the people who run Narwhal, and start a breaking change with **Breaking:**. Tests, CI and refactoring need no entry.

Before merge:

- Bring the branch up to date with its PR target and run `make check`.
- For a milestone PR, update the integration branch from `main`, repeat the required checks and run every [Qualification](#qualification) tier.
- For documentation changes, follow the [Documentation style guide](docs/contribute/style-guide.md) and run the strict build in [Documentation preview](#documentation-preview).

A maintainer squash-merges the PR with its title. The `main` ruleset requires a PR and the `Validate PR title`, `Check PR description` and `gates` checks, and blocks force pushes. `gates` passes when every CI job passes.

## PyPI publishing

Configure a GitHub trusted publisher on PyPI:

| Setting      | Value                  |
| ------------ | ---------------------- |
| PyPI project | `narwhal-inference`    |
| Repository   | `athrael-soju/Narwhal` |
| Workflow     | `release.yml`          |
| Environment  | `pypi`                 |

To prepare a release, check the latest PyPI version and compare the target version with the conventional commit bump. If they differ, put one `Release-As` footer in the preceding squash commit.

Check the release PR's versions:

```bash
python3 tools/maintenance/release.py check --release
```

The check fails unless the package, citation, manifest and changelog versions agree.

Release Please bumps the versions in the release PR but leaves `CHANGELOG.md` alone. After each update of the release PR, the release workflow's `release-pr` job runs `python3 tools/maintenance/release.py changelog` on the release branch and commits the result. The command moves the Unreleased changes into `## [X.Y.Z] - YYYY-MM-DD`, dated today, and updates the compare links at the end of the file. The release workflow publishes that section as the GitHub release notes. Before you merge the release PR, check that its `ci` run, which `release-pr-ci` dispatches and which reports only the `gates` status on the PR, passed `Validate the release PR metadata`. A release commit without the section publishes nothing: the `inspect` job refuses it.

After the release PR merges, the release workflow builds, signs and checks the images, the chart and the release manifest. Then it publishes the reviewed wheel and source archive to GitHub and PyPI, so a failed image build leaves no published version. It publishes only from a public repository whose `NARWHAL_RELEASES_ENABLED` variable is `true`. The `pypi` job runs last, after `attach`, and the `pypi` environment requires a maintainer's approval. Approve it once the images, chart and manifest are public, since the CLI that PyPI ships pulls them. `pypi` uploads the files that `sign` attested, and trusted publishing adds PyPI's own attestation for each.

## Image and chart publishing

Before the `publish` job creates the GitHub release, the same workflow publishes the narwhal and narwhal-host images and the narwhal Helm chart to GitHub's container registry. After it, the workflow attaches the signed release manifest to the GitHub release. Its `image`, `charts`, `manifest`, `sign` and `attach` jobs run only when `inspect` finds a merged release commit:

- `image` builds the `Dockerfile`'s default target and its `host` target at the release commit, and pushes `ghcr.io/athrael-soju/narwhal:<version>` and `ghcr.io/athrael-soju/narwhal-host:<version>`. When GHCR already has an image at the version, the job keeps it and does not build it again. That image must carry the release commit in its `org.opencontainers.image.revision` label, so a retry with `release_sha` never moves a tag.
- `charts` writes the release manifest's images with `tools/maintenance/release_artifacts.py`. The images are both narwhal images and the upstream images that `src/narwhal/deployment/spec/release_manifest.py` pins. Each has its digest and, for each platform, its manifest and config digests from the registry. The job packages the narwhal chart at the release version and appVersion, with its CRD and dashboard. It sets every image default to the manifest's image, checks the package, and pushes it to `oci://ghcr.io/athrael-soju/charts`. When GHCR already has a chart at the version, the job pulls it, checks it against the same images and keeps it.
- `manifest` writes `narwhal-release-manifest.json` with the images' and the chart's digests.
- `sign` runs these steps:
    1. It checks each artifact against this run's build with `release_artifacts.py check-pushed`. GHCR's tag at the version must name the digest that `image` or `charts` passed on, and the manifest must name the same digests. When the GitHub release already contains a manifest, its bytes must equal this run's. `release.py check-distributions` rejects a wheel or source archive whose bytes differ from the copy on PyPI or the GitHub release. A retry can find an image, chart, manifest or distribution that an earlier attempt published. When one differs, the job stops before it signs and names what differs.
    2. It signs both images and the chart keylessly with cosign, as the workflow's GitHub OIDC identity.
    3. It attaches each image's SPDX SBOM from syft as a signed attestation.
    4. It attests each image's SLSA build provenance.
    5. It installs the wheel with the `constraints-dev.txt` pins into an empty environment and writes that environment's SPDX SBOM with syft. It attests the wheel's and the source archive's SLSA build provenance and that SBOM with `actions/attest`.
    6. It signs the manifest into `narwhal-release-manifest.json.sigstore.json` with `cosign sign-blob`.
    7. It runs the `cosign verify`, `cosign verify-blob` and `gh attestation verify` checks of [Verifying a release](docs/deploy/release.md).

  Apart from `pypi`, `sign` is the only job that can request an OIDC token.
- `attach` uploads the manifest and its bundle to the GitHub release. It skips an asset that is already there. It fails if the release has a manifest with other bytes, because a fleet pins its SHA-256.

The jobs use no secret. Each job declares its own permissions, limited to what its steps use, and no checkout keeps the token. `release-pr-ci` is the only job that can start a workflow: it dispatches `ci.yml`, `pr-title.yml` and `pr-description.yml` on the release PR, since a PR created with `GITHUB_TOKEN` triggers no workflows. GHCR makes a new package private. On the first publish, while `pypi` waits for approval, set `narwhal`, `narwhal-host` and `charts/narwhal` to public in the package settings. Connect each to this repository if GHCR has not.

Every Monday, `.github/workflows/digests.yml` runs `tools/maintenance/refresh_digests.py`. The script updates each image that a tracked file pins by tag and digest to the tag's current digest, in every file that contains the old digest, and keeps the tag. When a digest changes, the workflow force-pushes the update to `automation/image-digests`, opens or updates the pull request against `main` and runs CI. If the update changes `tools/maintenance/chart_e2e.py`, the workflow also runs `chart-e2e`. An image pinned by digest alone has no tag to follow: it is updated only when its digest equals the old digest of a tag pin, as `HAPROXY_IMAGE` in `tools/maintenance/chart_e2e.py` equals that of `haproxy:3.4-alpine`. Dependabot proposes the action pins and the Python pins weekly, except `pymdown-extensions`, which has one pin per Python version range: update both manually and regenerate their hashes with `python tools/maintenance/hash_constraints.py`.

`.github/workflows/scorecard.yml` runs [OpenSSF Scorecard](https://github.com/ossf/scorecard) on each push to `main`, on each change to a branch protection rule and every Monday. It publishes the score that the README badge shows and uploads the findings to code scanning. api.scorecard.dev accepts the score only from a workflow that meets the [action's workflow restrictions](https://github.com/ossf/scorecard-action#workflow-restrictions), which `tests/tools/test_workflows.py` checks, so give that workflow no other step, job or permission.

To bump an upstream image to a new tag, change its pin in `release_manifest.py`, and the narwhal chart's default in `values.yaml`. For the monitoring images, change the pin in `src/narwhal/observability/stack/start/services.py` and `compose.yml`. The unit suite fails while they differ.

Before a release that changes the publishing, rehearse it:

```bash
make release-dry-run
```

The rehearsal does the following:

1. It installs the pinned helm, cosign and syft into `local/bin` (`RELEASE_TOOLS` overrides the directory).
2. It builds both images from the working tree, writes the manifest, and packages the chart with `tools/maintenance/release_artifacts.py`, as the workflow does.
3. It pushes the images and the chart to a `registry:3` container on a loopback port. It checks each tag and the manifest with `check-pushed`, as the `sign` job does, and checks that `check-pushed` refuses an image digest the run did not build.
4. It signs them, attaches the SBOMs, and signs the manifest with a cosign key pair that it generates into a temporary directory.
5. It checks that cosign accepts each signature with that key and refuses it with another key. It checks that cosign refuses the manifest's bundle for changed bytes.
6. It pulls the narwhal chart back and runs three checks. Every image default names the manifest's image. The chart renders with no values file, with its CRD first. Each built image's ID is one the manifest accepts.

Nothing reaches a public registry, Fulcio or Rekor. Docker still reads from Docker Hub: the base image and `registry:3` when they are not cached, and the upstream images' manifests. The run needs Docker with buildx.

To check the images on another host, run `python3 tools/maintenance/release_dry_run.py --tools local/bin --registry localhost:<port> --keep <directory>`. It pushes to a registry that a forward exposes on a loopback port, and keeps the manifest, its bundle and the public key in `<directory>`. That bundle carries the throwaway key's signature, not the release workflow's, so give `narwhal deploy init`, `plan` and `run` the manifest with `--release-manifest <directory>/narwhal-release-manifest.json --skip-signature-check`.

## Documentation publishing

Edit the Markdown under `docs/` through a pull request, following the [Documentation style guide](docs/contribute/style-guide.md). Add each public page to `nav` in `mkdocs.yml`. When you move or remove a page, add its old path and the page that replaces it to `redirect_maps` in `mkdocs.yml`, so that its URL keeps working.

Some chart files and layouts come from source files. After you change a source, run `make generate`, which regenerates all of them:

- The chart's CRD, templates and dashboard come from `SCHEMA` in `src/narwhal/deployment/spec/fleet_resource/schema.py`, through `tools/maintenance/crd_schema.py`.
- The reference layouts in `deploy/layouts` are the fleet that `narwhal deploy init` writes for the faked hosts of the SSH quick start. For the Kubernetes quick start, they contain the inputs the controller cannot default, with example values. `tools/maintenance/reference_layouts.py` defines and writes them.

The unit suite fails while a page, chart or layout differs from its source.

### Page types and writing rules

Each hand-written page under `docs/` declares its type with a `type:` key in its front matter. `make docs-lint` fails when a page has no type or more words than its type allows. It counts the words outside the front matter and fenced code.

| Type | Pages | Word limit |
| --- | --- | --- |
| `guide` | `index.md`, `get-started/`, `deploy/`, `measure/`, `observe/`, `operate/` and `contribute/` | 2,100 |
| `concept` | `concepts/` | 3,000 |
| `troubleshooting` | `troubleshooting/` | 2,800 |
| `reference` | The pages under `reference/` that no tool generates | 2,400 |

A page that `make generate` writes has a `# Generated by` comment in its front matter and no type. The check validates the declared type and its limit, not whether the type matches the page's directory. It reads the pages that Git tracks, so stage a new page with `git add` first.

Split a page that outgrows its limit rather than raise the limit. Do not drop a condition or compress a sentence to fit.

Write for engineers who know the codebase: direct, precise and concise, in American English and the present tense. Name the component that performs an operation, state the conditions that change the result, and use the established term for a thing every time. Each statement belongs on the page that owns its subject. Other pages link to it. `make docs-lint` also fails on:

- A sentence of 12 or more words that two hand-written pages share, outside fenced code, headings and `warning` or `danger` admonitions. A sentence that only points to another page, such as "For the fields, see Run record and deployment status.", may repeat. State a warning that a procedure needs for safety in an admonition on each page that needs it. Do not reword a sentence with synonyms to avoid a match. Link to the page that owns the statement.
- Historical wording: "previously", "formerly", "no longer", "used to" in its past-habit sense, and issue or pull request numbers. Describe the current behavior instead: "the process has exited", "the record is not current". On a compatibility or upgrade page, name the release: "a primary of an earlier release".
- Filler: "it is important to note", "this ensures that", "in order to" and "as part of this effort".
- Generic headings: "Outcome", "What changes", "Outstanding work" and "Key takeaways".
- Contractions and the British spellings that `BRITISH` in `tools/maintenance/check_docs.py` lists.

The wording rules also apply to generated pages. Fix a violation there in the generator's source. A page that passes the check can still be inaccurate or unclear, and review decides that.
