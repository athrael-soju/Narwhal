# Agent instructions

## Before you start

- Read [CONTRIBUTING.md](CONTRIBUTING.md) before changing code.
- Read the [documentation style guide](docs/contribute/style-guide.md) before writing documentation, comments, commit messages, issues, or pull requests.
- Search open issues and pull requests for duplicate work. If you find an existing issue or PR covering the same task, stop and tell the user.
- For a feature or milestone task, make sure a maintainer has approved it on the issue.
- If the task requires a [live test](DEVELOPMENT.md#live-tests), confirm that the user has the minimum setup.
- Group small fixes, such as typos, into a single pull request.

Whoever submits the pull request is responsible for reviewing every line, running the tests, and explaining the change.

## Making changes

- Use the [source layout](src/README.md) to find the right package.
- Follow the test, docstring, and comment guidelines in [DEVELOPMENT.md](DEVELOPMENT.md).
- Keep your diff focused on the code and text the task requires.
- When updating a generated file, edit its source and run `make generate`.
- Update the docs whenever a command, setting, route, metric, or journal field changes.
- Never put credentials, network addresses, private paths, or raw run outputs in commits, issues, or pull requests. You may share GPU and hardware details (such as GPU model, count, and driver) and public model names in issues and pull requests.

## Verifying changes

```bash
make setup
make docs-setup
make test TEST_ARGS='tests/<package>'
make check
```

Replace `<package>` with the package you changed.

## Opening a pull request

- Open pull requests as drafts using the [pull request template](.github/PULL_REQUEST_TEMPLATE.md).
- List each check and its result under `Checks`, and back up any claims about GPU fleets with a live test.
- Leave the confirmation box unticked so the human reviewer can review the diff, tick it, and mark the pull request ready for review.
