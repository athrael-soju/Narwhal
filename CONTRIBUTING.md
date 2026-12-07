# Contributing

## Before you start

Use the [issue chooser](https://github.com/athrael-soju/Narwhal/issues/new/choose) to report a failure, request a feature or suggest a documentation correction. Search the open issues and pull requests first. For a feature or a milestone task, wait for a maintainer's approval on the issue.

Some changes must be tested on GPUs. The test can be as small as one local fleet on a single GPU, or as large as a fleet of several engines that switch roles under load. The `live:` label on an issue tells you which [live test](DEVELOPMENT.md#live-tests) the change needs. Before you start, wait for this label and check that you have the hardware for the test. Many issues do not need a GPU. If you are not sure what a change needs, ask on the issue.

Report vulnerabilities as described in the [security policy](SECURITY.md).

## Set up

Fork [Narwhal](https://github.com/athrael-soju/Narwhal), clone your fork and run:

```bash
make setup
make docs-setup
.venv/bin/pre-commit install
make check
```

## Guides

| Guide | Use it to |
| --- | --- |
| [Development](DEVELOPMENT.md) | Run checks, write tests and deliver milestones |
| [Source layout](src/README.md) | Find your way around the code |
| [Documentation style guide](docs/contribute/style-guide.md) | Write documentation, pull requests and release notes |

## Pull requests

A milestone task targets `integration`. Any other change targets `main`.

Keep each branch to one change, and open a draft while work or testing continues. When `make check` and the tests listed in the issue pass, add the results to the description and mark the pull request ready for review.

Use a Conventional Commit prefix in the title, such as `fix: preserve queued requests`.

In the description:

- Fill in the **Change** and **Checks** sections of the template. For a `fix`, also fill in **Review context**. If the change needs a live test, fill in **Live test results**.
- Tick the box to confirm that you read and followed this guide and the documentation style guide.
- Use up to 400 words, plus any fenced code.
- For a `feat`, `fix`, `perf` or breaking change, link to a Narwhal issue.

Add each change that users of Narwhal can notice to `## [Unreleased]` in `CHANGELOG.md`. Write one line per change, and start a breaking change with **Breaking:**.

Remove credentials, addresses, private paths and hardware or model names from logs and configuration.

If you use an AI agent, review every line yourself and be ready to explain it. Agents follow [AGENTS.md](AGENTS.md).

A maintainer squash-merges the pull request after its checks pass. If a pull request breaks this guide, a maintainer returns it to draft and closes it after 14 days.
