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

Continuous integration (CI) runs on pull requests to `main` and `integration` that are ready for review. To run it on another branch:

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

A live test runs your change on GPUs. The `live:` labels on an issue or pull request name the tests it needs and the smallest setup for each one. If the issue describes a larger setup, use that setup.

| Label | Applies to | Smallest setup | Expected result |
| --- | --- | --- | --- |
| `live: none` | Documentation, tests, tools, `serving/` and `observability/` | No GPU | `make check` passes |
| `live: single-gpu` | `dev/` | One GPU | A local fleet starts and completes a request |
| `live: role-switch` | `scheduling/` and `runtime/` | Three engines | Engines switch roles under load without failed requests |
| `live: fleet` | All other packages, `deploy/` and `Dockerfile` | Two engines on SSH hosts or Kubernetes | A new deployment passes its checks and completes split requests with correct output |
| `live: benchmark` | Default settings and performance | The fleet and load named in the issue | Results from the same fleet before and after the change |

For `live: fleet`, test each backend that your change affects. If you changed KV transfer between hosts, use two hosts.

For `live: role-switch`, check engine recovery if you changed it. Stop an engine under load, then check that it restarts and rejoins placement.

### Pull request labels

A workflow adds the labels that match the changed files. A maintainer adds `live: benchmark`.

If your pull request needs a live test:

1. Run each test.
2. Add the results and the tested commit to the **Live test results** section of the description.
3. Mark the pull request ready for review.

After CI passes, a maintainer reads the results and adds the `live: passed` label. The `Check PR description` check fails until then. A new push invalidates the label. To accept the new commits, a maintainer removes the label and adds it again.

If a change does not need the tests that its labels name, a maintainer adds the `live: waived` label. For example, a new error message in `dev/` does not need a GPU.

### Issue labels

When an issue is opened, a workflow adds the labels that match its `Package:` or `Packages:` line. It adds `live: none` only if the "GPU fleet time" section starts with "None". Maintainers can correct the labels.

An issue keeps the `triage` label until it has a `live:` label and a type label, such as `bug`.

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
