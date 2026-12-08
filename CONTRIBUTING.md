# Contributing

## Before you start

Use the [issue chooser](https://github.com/athrael-soju/Narwhal/issues/new/choose) to report a failure, request a feature or suggest a documentation correction. Search the open issues and pull requests first. For a feature or a milestone task, wait for a maintainer's approval on the issue.

Changes to local GPU fleets, engine launch, KV transfer, placement and role switching require a [live test](DEVELOPMENT.md#live-tests). On each issue, the `test:` labels specify the minimum setup and the engine labels specify the backends. Choose an issue only if you can run its tests.

If an issue has no `test:` label, wait for a maintainer to add one. Documentation issues do not need this label.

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

Keep each branch to one change, and open a draft while work continues. Before you mark it ready for review, run `make check` and the tests listed in the issue.

Use a Conventional Commit prefix in the title, such as `fix: preserve queued requests`.

In the description:

- Fill in the **Change** and **Checks** sections of the template. For a `fix`, also fill in **Review context**. If the change requires a live test, also fill in **Live test results**.
- Tick the box to confirm that you read and followed this guide and the documentation style guide.
- Use up to 400 words, plus any fenced code.
- For a `feat`, `fix`, `perf` or breaking change, link to a Narwhal issue.

Add each change that users of Narwhal can notice to `## [Unreleased]` in `CHANGELOG.md`. Write one line per change, and start a breaking change with **Breaking:**.

Remove credentials, addresses, private paths and hardware or model names from logs and configuration.

If you use an AI agent, review every line yourself and be ready to explain it. Agents follow [AGENTS.md](AGENTS.md).

A maintainer squash-merges the pull request after its checks pass. If a pull request breaks this guide, a maintainer returns it to draft and closes it after 14 days.
