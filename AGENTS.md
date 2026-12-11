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

- Run `make check` once before the pull request is marked ready for review. After that, CI checks each push, so run only the tests for the package you changed. Run `make check` again after you change generated files, documentation, or tooling.
- When a command runs in the background, wait for its completion notice. Do not poll its output with `sleep`.
- When you review a pull request, do not run `make check` again on a commit that already lists its result.

## Opening a pull request

- Open pull requests as drafts using the [pull request template](.github/PULL_REQUEST_TEMPLATE.md).
- List each check and its result under `Checks`, and back up any claims about GPU fleets with a live test.
- Leave the confirmation box unticked so the human reviewer can review the diff, tick it, and mark the pull request ready for review.
- If the issue does not have a `test:` label yet, add the one that the [live tests](DEVELOPMENT.md#live-tests) table gives for the changed paths.
- When the PR description lists passing results of the required live tests and the tested commit SHA, add the `test: GPU results accepted` label after your latest push. Never add `test: GPU test waived`.
- If a review asks for more than a small fix, convert the pull request to a draft with `gh pr ready --undo`. Make the changes, run `make check`, and ask the reviewer to mark it ready again.
