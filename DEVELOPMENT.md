# Development

Use this guide to run the checks, write tests and deliver milestones. To set up the checkout, follow the [contributing guide](CONTRIBUTING.md#set-up).

## Checks

Run all `make` commands from the repository root. `make help` lists them.

`make setup` creates `.venv` if missing and installs the package with its development dependencies, pinned by `constraints-dev.txt`. Each pin includes the SHA-256 hash of every distribution PyPI publishes for it. `tools/maintenance/install_pinned.py` installs only the resolved pins in pip's hash-checking mode, then installs the package without resolving its dependencies.

To add or change a pin, write it as a bare `name==version` line, with an environment marker (`; marker`) if it needs one, and regenerate the hashes with `python tools/maintenance/hash_constraints.py`. An install fails when it needs a package that the file does not pin, or a package with no wheel for the interpreter. After any change to `pyproject.toml` or `constraints-dev.txt`, reinstall against the pins with:

```bash
make sync
make docs-setup
```

To use an existing virtual environment, set `VENV_PYTHON`. It applies to `make sync`, tests, linting, formatting and documentation:

```bash
make sync VENV_PYTHON=/path/to/venv/bin/python
```

A venv created with `uv venv` has no pip. In it, `install_pinned.py` runs the same steps with `uv pip`, which needs `uv` on `PATH`.

These targets run the checks:

| Command                    | Action                                                                                                                                         |
| -------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| `make check`               | Runs the `checks` job of continuous integration (CI): publication, version metadata and boundary checks, Ruff lint and formatting, mypy, `make chart-check`, unit tests, the documentation link checker, `make docs-lint` and `make docs-build` |
| `make lint`, `make format` | Runs Ruff in check mode and reports lint and formatting errors                                                                                 |
| `make types`               | Runs mypy on the `narwhal` package in `src/` and on `tools/`, with the settings in `pyproject.toml`, and fails on untyped function definitions |
| `make publication`         | Scans the Git index for private files, files that `.gitignore` ignores, and private key material                                               |
| `make versions`            | Checks that the `pyproject.toml` version has the form `MAJOR.MINOR.PATCH` and equals the `CITATION.cff` version                                |
| `make boundary`            | Fails when a module in `src/narwhal/` outside `backends/` imports a backend package or uses an engine-specific term, or an import breaks a rule of [Source responsibilities](src/README.md#source-responsibilities) |
| `make links`               | Checks links and HTML targets in unfenced Markdown, heading anchors and canonical Narwhal URLs                                                |
| `make docs-lint`           | Checks the type, word count and wording of each page under `docs/` and the wording of the contributor guides, as the [Documentation style guide](docs/contribute/style-guide.md#checks) describes |
| `make docs-build`          | Builds the public site in strict mode and reports navigation, asset and rendering errors                                                      |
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

`make fix` formats `src/`, `tools/` and `tests/`. It stops before formatting if any lint errors remain.

Pass pytest options through `TEST_ARGS`:

```bash
make test TEST_ARGS='-k failover -v'
```

`make unit` and `make check` always run the full unit suite and ignore `TEST_ARGS`, including one set in the environment.

The remote CI runs when a pull request to `main` is ready for review. It runs again on each push. You can also start it from GitHub Actions or with `gh workflow run ci.yml --ref <branch>`.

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
- Ruff rejects `time.sleep`, `asyncio.sleep`, `unittest.mock` and `unittest.TestCase` in tests. Use `monkeypatch` for environment variables and the working directory.
- A test has 5 s to run, or 30 s when marked `slow`.
- `make unit` enforces `fail_under` in `[tool.coverage.report]`.

### Writing docstrings, comments and help text

Each module and each public class, function and method has a docstring of one sentence on one line. Ruff requires one on each public name in `src`, `tools` and `overrides`, and on each module and class in `tests`. Leave it out of test functions, because the name states the behavior.

Say what the thing is for, and leave the arguments and the steps to the code.

| Kind | Form | Example |
| --- | --- | --- |
| Module, class or record | Noun phrase | `"""Decode drift tracker with a health verdict for each engine."""` |
| Function that acts | Starts with its verb | `"""Remove an engine from placement until it is readmitted."""` |
| Function that returns a value | Names the value | `"""Engines on probation."""` |
| Predicate | Starts with "Whether" | `"""Whether the placement price fits the budget of its phase."""` |
| Test module | "Tests for" and the behavior | `"""Tests for decode drift windows and health verdicts."""` |
| Fixture | Names what it provides | `"""Fake clock at t=1000 s."""` |

Write a comment only for what the code cannot say: a constraint from outside Narwhal, a reason the code does not show or the meaning of a fixture value. When a better name can replace the comment, change the name.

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
- the chart's controller, role-based access control (RBAC), admission policy or direct engines
- the router or HAProxy objects
- the router lease

To run `make chart-e2e` locally, you need Docker and about 3 GB of memory. The `chart-e2e` workflow runs nightly on `main` and on pull requests that change the workflow or `tools/maintenance/chart_e2e.py`. Before merging a milestone pull request, run the workflow on its integration branch.

```bash
gh workflow run chart-e2e.yml --ref integration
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
| Unit and contracts | On each pull request to `main` that is ready for review | `make check` | Every check and test passes and coverage meets the required minimum |
| Local end to end | On pull requests that can affect a local fleet | `make local-e2e` | The local fleet deploys, answers a request and stops |
| Kubernetes end to end | Nightly on `main`, on pull requests that change the workflow or `tools/maintenance/chart_e2e.py`, and before a milestone pull request merges | `make chart-e2e` | All [chart checks on kind](deploy/helm/narwhal/README.md#checking-the-chart) pass |
| Router performance | Before a milestone pull request (PR) merges | `.venv/bin/python -m tools.measurement.router_benchmark.cli compare` with `--min-ratio` | The branch's median relayed frames per router CPU-second, divided by the corresponding median on `main`, meets or exceeds the threshold for this host and these options. |
| Fleet | Before a milestone PR merges, once per engine backend | `make fleet-qualify` | `plan`, `run` and `down` succeed, and every check in the fleet table below passes |

Each qualification command returns a nonzero exit status if its tier fails.

`make local-e2e` runs `narwhal deploy --target local` on CPUs: `init` with the default llama.cpp template, `plan`, `run` and `status`, one request through the router, and `down --delete`. It downloads the llama.cpp build and a small model, and fails when a command fails, a live check fails or the request returns no token. CI runs it on a pull request that changes `src/narwhal/` outside `gateway/` and the SGLang and TensorRT-LLM backends, `pyproject.toml`, `constraints-dev.txt`, the `Makefile`, `.github/workflows/ci.yml`, `tools/maintenance/install_pinned.py` or the check itself.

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
| `status` | Every stage passed, every live check passes and no container is unrecorded |
| `fleet` | Every deployed engine is active and accepts new requests. Every router responds and at least one router reports ready. |
| `monitoring` | **Prometheus:** Every deployed engine, sidecar, router and witness has a scrape target that reports up. All rules evaluate successfully. Since the trial began, `NarwhalWatchdog` must have fired and no other alert may have fired. **Grafana:** Queries on the **Narwhal Orchestrator** dashboard must return data. The queries listed in `MAY_BE_EMPTY` may return no data, as may the **Lease witness** panel when the fleet has no witness. |
| `trial` | The capacity trial met the thresholds of the trial file |
| `baseline` | With `--baseline`, compare runs with the same backend, engine count, GPUs, model and trial file. At each request rate, compare median TTFT and median TPOT separately. Each must be at most its baseline median multiplied by `--max-ratio` (default 1.1). |

Find `result.json`, the `run/` directory and each command's output in the qualification output directory. By default, the command creates that directory under `runs/qualification/`. Use `--out` to choose its path. The result document has type `narwhal.fleet-qualification`. Keep the results with the private records. `--release-manifest` and `--skip-signature-check` are passed to `narwhal deploy`. CI does not run this tier: the repository is public, and a self-hosted runner would have SSH access to the GPU hosts.

To inspect a running fleet in Grafana, deploy it as described in [Deploying to SSH hosts](docs/deploy/ssh.md) and run `narwhal deploy tunnel`. Open the **Narwhal Orchestrator** dashboard and save screenshots of the relevant panels with the private records. The qualification command tears down its fleet after the checks.

### Documentation preview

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

Add focused tests for serving and recovery changes, and validate process replacement and router failover on a deployed fleet as in [Verify router failover](docs/operate/routers.md#verify-router-failover).

Put operator settings in `FleetConfig` and document them in `config/fleet.example.json`, keeping secret values in environment variables. `NARWHAL_FLEET` selects the fleet configuration.

Keep the engine contract portable, leaving hardware, model, image and launch details to the deployment automation. The fleet configuration records the compatibility fields that Narwhal verifies.

Update the docs whenever a config field, route, journal field, metric, CLI flag or operator procedure changes.

## Contributing a GPU recipe

To contribute a Narwhal dev template for a new small CUDA GPU, follow the checks on this page and the [contributing guide](CONTRIBUTING.md). Submit the working template with qualification evidence. The evidence records the GPU, driver, model and runtime versions, the free-memory reserve and peak startup memory, both directed KV transfers and the routed completion. A contribution for a GPU from another vendor includes a measured template. It may also include discovery, memory accounting, engine launch and a compatible transfer runtime.

## Update images and packages

Dependabot and a weekly job open PRs for most updates. Make these by hand:

| Update | Files to change |
| --- | --- |
| Engine or HAProxy image tag | `src/narwhal/deployment/spec/release_manifest.py` and `deploy/helm/narwhal/values.yaml` |
| Monitoring image tag | `start/services.py` and `compose.yml` in `src/narwhal/observability/stack/` |
| `pymdown-extensions` | Both versions in `constraints-dev.txt`. Then run `python tools/maintenance/hash_constraints.py`. |

## Generated files

Run `make generate` after you change one of these files, and commit the result:

| File | What it updates |
| --- | --- |
| `src/narwhal/deployment/spec/fleet_resource/schema.py` | The chart's custom resource definition, templates and dashboard |
| `tools/maintenance/reference_layouts.py` | The example fleets in `deploy/layouts` |

## Working files and deployment artifacts

Keep evaluation builders, deployment-specific datasets, experiment configurations, generated results and paper working files outside the tracked source tree.

| Data                                      | Location                                                                                         |
| ----------------------------------------- | ------------------------------------------------------------------------------------------------ |
| Local profiles, journals and run outputs | `runs/`                                                                                          |
| Working fleet configurations              | `config/fleet.json` or the ignored `config/fleet.*.json` pattern                                 |
| `narwhal deploy` fleet files and secrets  | The ignored `narwhal-fleet.yaml`, `narwhal-fleet-secrets.yaml` and `ssh.known_hosts` that `init` writes, or the ignored `config/fleet.yaml`, `config/fleet.*.yaml` and `config/*-secrets.*` patterns |
| `narwhal deploy` run directories          | The ignored `.narwhal/runs/`                                                                     |
| Live engine addresses and site paths      | Those ignored files, or node URLs from the ignored fleet file through the documented endpoint syntax |
| `narwhal fleet` action logs               | `fleet/actions.jsonl` in the run directory under `runs/`                                         |
| Helm values files of a deployment         | The ignored `config/helm/` directory                                                             |

A benchmark point's `summary.shareable.json` is the one evidence file meant for publication. It keeps `narwhal_revision`, `model_id`, `benchmark_client_version`, `engine_version`, `checkpoint_revision` and `gpu_shape` exactly as the plan supplies them, so review those labels for sensitive data before you publish the file.

Site automation provides the hosts, their credentials and packages, the network configuration and the staged checkpoint and engine image. The transfer fabric that it configures must pass the checks in [Qualifying the transfer fabric](docs/deploy/fabric.md).

## Issue labels

New issues receive a label from their source:

| Label           | Use for                                      | Set by                        |
| --------------- | -------------------------------------------- | ----------------------------- |
| `bug`           | A confirmed failure or regression            | Bug report form               |
| `enhancement`   | A new capability or behavior change         | Feature request form          |
| `documentation` | A change to operator or contributor guidance | Documentation correction form |
| `triage`        | An issue awaiting its label                  | Blank issue                   |

Maintainers replace `triage` with the applicable label. When the issue contributes to a planned deliverable, set a milestone.

## Milestone delivery

For each newly scoped milestone:

1. Create one issue in the milestone.
2. Update the `integration` branch from `main`.
3. List the milestone's tasks as a numbered task list in the issue.
4. Branch `issue/<number>-<task>-<slug>` from the integration branch after the task's prerequisites merge, using the issue number and task number.
5. Open the task PR against the integration branch.
6. Update dependent work from the integration branch before review.
7. Check off each task after its PR merges and its criteria pass.
8. Open the milestone PR from the integration branch to `main`.
9. Merge the milestone PR after you check off every task and the milestone criteria pass.
10. Close the issue and the milestone.

The issue records the outcome, scope, exclusions, dependencies, tasks, acceptance criteria, integration branch and starting commit. Each task records its prerequisites and acceptance criteria as nested checkboxes, plus its package and required checks when they differ from the issue's defaults. In the issue's **How it is tested** section, link to [Qualification](#qualification) and list any additional checks the milestone requires.

Link cross-milestone prerequisites explicitly. Deliver shared contracts through the defining milestone's merge to `main`, then update dependent integration branches from `main` after it lands.

## Hardware and model selection

Keep Narwhal's scope and shared contracts hardware and GPU agnostic. Select hardware and model inputs when the work starts, and keep those selections, pinned execution inputs and raw evidence in the private locations under [Working files and deployment artifacts](#working-files-and-deployment-artifacts).

Keep hardware and model identities out of public milestone and issue text, comments and attachments, including copied configuration and logs.

## Pull request checks

The `Check PR description` check skips pull requests that a bot opens or that have the `guide-exempt` label. To run it yourself, use `python3 tools/maintenance/check_pull_request.py <number>` with the pull request number.

The PR title check tests the Conventional Commit prefix before squash merge. The prefix sets the release impact. Use `docs:` only for documentation changes. Release Please proposes a patch release when a release contains only documentation changes.

`CHANGELOG.md` uses the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) format. Use the subsections Added, Changed, Deprecated, Removed, Fixed and Security, in that order, and leave out empty ones. Tests, CI and refactoring need no entry.

Before merge:

- Bring the branch up to date with its PR target and run `make check`.
- For a milestone PR, update the integration branch from `main`, repeat the required checks and run every [Qualification](#qualification) tier.
- For documentation changes, follow the [Documentation style guide](docs/contribute/style-guide.md) and run the strict build in [Documentation preview](#documentation-preview).

The `main` ruleset requires a PR and the `Validate PR title`, `Check PR description` and `gates` checks, and blocks force pushes.
