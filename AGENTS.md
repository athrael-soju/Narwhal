# Agent instructions

## Before you start

- Read [CONTRIBUTING.md](CONTRIBUTING.md) before you change code.
- Read the [documentation style guide](docs/contribute/style-guide.md) before you write documentation, comments, commit messages, issues or pull requests.
- Search open issues and pull requests for the same work. If you find it, stop and tell the user.
- For a feature or a milestone task, check that a maintainer approved it on the issue.
- Check which [live tests](DEVELOPMENT.md#live-tests) the work needs. If it needs any, ask the user whether they have the hardware before you start.
- Combine small fixes, such as typos, into one pull request.

The person who submits the pull request must review every line, run the tests and be able to explain the change.

## Make the change

- Use the [source layout](src/README.md) to find the right package.
- Follow the test, docstring and comment rules in [DEVELOPMENT.md](DEVELOPMENT.md).
- Change only the code and text that the task requires.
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

Replace `<package>` with the package you changed. Back claims about GPU fleets with a live test. In the pull request, list the checks you ran and their results. Keep it in draft while any check is pending.
