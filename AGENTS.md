# Agent instructions

Follow these instructions when you change this repository.

## Before you start

- Read [CONTRIBUTING.md](CONTRIBUTING.md) before you change code.
- Read the [documentation style guide](docs/contribute/style-guide.md) before you write documentation, comments, commit messages, issues or pull requests.
- Search open issues and pull requests for the same work. If you find it, stop and tell the user.
- For a feature or a milestone task, check that a maintainer approved it on the issue.
- Combine small fixes, such as typos, into one pull request.

The person who submits the pull request must review every line, run the tests and be able to explain the change. If a rule here fails, stop and tell them what is missing.

## Make the change

- Find the package that owns the change in the [source layout](src/README.md).
- Follow the test, docstring and comment rules in [DEVELOPMENT.md](DEVELOPMENT.md).
- Change only what the task needs. Keep existing text unless the change makes it wrong.
- Edit the source of a generated file, then run `make generate`.
- Update the documentation when a command, setting, route, metric or journal field changes.
- Keep credentials, addresses, hardware details and run outputs out of commits, issues and pull requests.

## Check the change

```bash
make setup
make docs-setup
make test TEST_ARGS='tests/<package>'
make check
```

Replace `<package>` with the package you changed. Back claims about GPU fleets with a live test. In the pull request, list the checks you ran and the checks that are pending.
