# Development

## Commands

| Command | Use it to |
| --- | --- |
| `make check` | Run every check before you open a pull request |
| `make test TEST_ARGS='-k failover'` | Run selected tests |
| `make fix` | Fix lint and formatting |
| `make generate` | Update generated files |
| `make chart-e2e` | Test the Helm chart on a local Kubernetes cluster |
| `make local-e2e` | Test a local fleet on CPUs |
| `make fleet-qualify` | Test a fleet on Secure Shell (SSH) hosts |

Stage new files with `git add` before you run `make check`.

Continuous integration (CI) runs on pull requests to `main` and `integration` that are ready for review. On a draft, only the `gates` job runs. The job fails, which blocks the merge. If a pull request from a fork changes its base branch, close and reopen it to run CI. To run CI on another branch:

```bash
gh workflow run ci.yml --ref <branch>
```

## Dependencies

Edit `constraints-dev.txt`, then run:

```bash
python tools/maintenance/hash_constraints.py
make sync
make docs-setup
```

## Tests

- Put tests for `src/narwhal/<package>/` in `tests/<package>/`.
- Test the public interface with real objects and files.
- Put shared setup in `conftest.py` fixtures.
- Use `pytest.mark.parametrize` for similar cases.
- Use `monkeypatch` instead of `unittest.mock`.
- Keep each test under 5 seconds. For up to 30 seconds, mark it `slow`.

## Live tests

Live tests run on GPUs. Each `test:` label sets the minimum setup and the pass criterion. Requirements in the issue take precedence.

| Label | Changed paths | Minimum setup | Pass criterion |
| --- | --- | --- | --- |
| No label | Only Markdown files or files in `docs/` | No GPU | `make check` passes |
| `test: CPU only` | `serving/`, `observability/` and paths outside `src/`, `deploy/` and `Dockerfile` | No GPU | `make check` passes |
| `test: local fleet on 1 GPU` | `dev/` | One GPU | A local fleet completes a request |
| `test: role switch under load` | `scheduling/` and `runtime/` | Three engines | Engines switch roles under load with no failed requests |
| `test: deploy and split requests` | `deploy/`, `Dockerfile` and other paths in `src/` | Two engines for each backend, on SSH hosts or Kubernetes | A new deployment passes its checks and returns correct output for split requests |
| `test: benchmark before and after` | Any, set by a maintainer | Fleet and load from the issue | Results from the same fleet before and after the change |

These changes have additional requirements:

- **KV transfer between hosts**: Use two engine hosts.
- **Engine recovery**: Stop an engine under load. The engine restarts and rejoins placement.

### Engine labels

Engine labels specify the backends to test. If there is no engine label, test one backend of your choice.

| Label | Changed paths | Backends to test |
| --- | --- | --- |
| `vLLM` | `backends/vllm/` | vLLM |
| `SGLang` | `backends/sglang/` | SGLang |
| `TensorRT-LLM` | `backends/trtllm/` | TensorRT-LLM |
| `llama.cpp` | `backends/llamacpp/` | llama.cpp |
| `all engines` | `backends/vllm/`, `backends/sglang/` and `backends/trtllm/` | vLLM, SGLang and TensorRT-LLM |

### Accept live test results

If a pull request requires a live test, the `Check PR description` check passes only when:

- The description lists the results and the commit SHA.
- A maintainer adds `test: GPU results accepted` after the last push.

After a new push, a maintainer removes the label and adds it again to accept the new commits.

To skip all live tests, a maintainer adds `test: GPU test waived`. `live-labels.yml` then leaves the labels of that pull request unchanged.

### Automatic labels

| Workflow | Labels | Source |
| --- | --- | --- |
| `live-labels.yml` | Test and engine labels on a pull request | Changed paths |
| `issue-labels.yml` | Test and engine labels on a new issue | `Package:` or `Packages:` line |
| `issue-labels.yml` | `triage` on an issue | Missing type label or `test:` label |

If the "GPU fleet time" section of an issue does not start with "None", `issue-labels.yml` does not add `test: CPU only`. Issues with the `documentation` label do not need a `test:` label.

## Docstrings and comments

Write a one-line docstring for each module and each public class, function and method. Leave test functions without one.

| Kind | Form | Example |
| --- | --- | --- |
| Module, class or record | Noun phrase | `"""Decode drift tracker with a health verdict for each engine."""` |
| Function that acts | Starts with its verb | `"""Remove an engine from placement until it is readmitted."""` |
| Function that returns a value | Names the value | `"""Engines on probation."""` |
| Predicate | Starts with "Whether" | `"""Whether the placement price fits the budget of its phase."""` |
| Test module | "Tests for" and the behavior | `"""Tests for decode drift windows and health verdicts."""` |
| Fixture | Names what it provides | `"""Fake clock at t=1000 s."""` |

Use comments for information the code cannot show, such as a limit set by another system.

## Command help

- Start a command description with a verb.
- Describe an option with a lowercase noun phrase, such as `number of engines, from 2 to 8`.
- Start the help for a flag with a verb.

## Settings

Add operator settings to `FleetConfig` and `config/fleet.example.json`. Read secrets from environment variables.

## Documentation preview

```bash
make docs-serve
```

Open `http://127.0.0.1:8000/Narwhal/`. To use another port, add `DOCS_PORT=8001`.

## Update images and packages

Dependabot and a weekly job open pull requests for most updates. Make these changes by hand:

| Update | Files to change |
| --- | --- |
| Engine or HAProxy image tag | `src/narwhal/deployment/spec/release_manifest.py` and `deploy/helm/narwhal/values.yaml` |
| Monitoring image tag | `start/services.py` and `compose.yml` in `src/narwhal/observability/stack/` |
| `pymdown-extensions` | Both versions in `constraints-dev.txt`. Then run `python tools/maintenance/hash_constraints.py`. |

## Generated files

Run `make generate` after you change one of these files, and commit the result:

| File | What it updates |
| --- | --- |
| `src/narwhal/deployment/spec/fleet_resource/schema.py` | The chart's custom resource definition and templates |
| `grafana-narwhal.json` | The chart's dashboard |
| `tools/maintenance/reference_layouts.py` | The example fleets in `deploy/layouts` |

## Private files

Git ignores these locations:

| Data | Location |
| --- | --- |
| Profiles, journals and test results | `runs/` |
| Deployment runs | `.narwhal/runs/` |
| Fleet files | `narwhal-fleet.yaml`, `config/fleet.json` and `config/fleet.*.yaml` |
| Secrets | `narwhal-fleet-secrets.yaml` and `config/*-secrets.*` |
| Helm values | `config/helm/` |

## Milestone delivery

1. Create a milestone and a tracking issue with a numbered task list.
2. Create an issue for each [milestone task](#milestone-tasks) and add it to the list.
3. Update `integration` from `main`.
4. Branch each task from `integration` and open its pull request against `integration`.
5. When a task meets its definition of done, close its issue and check it off in the tracking issue.
6. Run the [milestone tests](#milestone-tests).
7. Open a pull request from `integration` to `main`.
8. Close the tracking issue and the milestone.

Leave hardware and model names out of public issues and pull requests.

## Milestone tasks

Use the [milestone task template](.github/ISSUE_TEMPLATE/milestone-task.md). Start the issue with its task number, the tracking issue and any issue it requires. Then fill in each section:

| Section | What to write |
| --- | --- |
| Description | The change and the packages it affects |
| Triage | The value of the task, the evidence for it and any main risk |
| Definition of done | Results that a reviewer can check, including documentation and `CHANGELOG.md` |
| Testing | Numbered steps that prove each result, including a test that fails without the change |
| Regression tests | Existing behavior that must still work, and the command that checks it |
| GPU fleet time | The deployments to reserve, or "None" and the reason |
| Branch | `issue/<issue>-<name>` and its target, `integration` |

Report a suspected vulnerability as described in the [security policy](SECURITY.md), and leave its details out of the task.

## Milestone tests

Test the Helm chart:

```bash
gh workflow run chart-e2e.yml --ref integration
```

Compare router performance with `main` on an idle host:

```bash
.venv/bin/python -m tools.measurement.router_benchmark.cli compare --base-src <main>/src --branch-src src \
  --cpus <list> --rates <rates> --min-ratio <threshold> --out runs/router-benchmark/<name>
```

Replace `<main>` with the path to a checkout of `main`. For the other values, see `compare --help`.

Test a fleet for each engine backend:

```bash
make fleet-qualify FLEET=path/to/narwhal-fleet.yaml TRIAL=path/to/trial.json
```
