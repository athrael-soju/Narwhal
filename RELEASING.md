# Releasing

## Set up publishing

1. On PyPI, add a trusted publisher for `narwhal-inference` with the repository `athrael-soju/Narwhal`, the workflow `release.yml` and the environment `pypi`.
2. On GitHub, create the `pypi` environment and require a maintainer's approval.
3. On GitHub, set the `NARWHAL_RELEASES_ENABLED` variable to `true`.
4. GitHub creates each new package as private. During the first release, while the `pypi` job waits for approval, make the `narwhal`, `narwhal-host` and `charts/narwhal` packages public.

## Publish a release

1. Check the version in the release pull request (PR). To change it, add a `Release-As: <version>` footer to the next squash commit on `main`.
2. Review the compiled release notes in the PR description and `CHANGELOG.md`. To adjust wording before releasing, edit the fragments under `changelog.d/` on `main` so Release Please preserves them on rebuilds. If the PR has no release notes, merge a pull request into `main` that adds a fragment, then wait for the release PR to update.
3. Merge the PR when its checks pass.
4. Check that the images, chart and release manifest are public on GitHub. For the first release, follow step 4 of [Set up publishing](#set-up-publishing).
5. Approve the `pypi` job.

## Retry a release

Rerun the failed jobs:

```bash
gh run rerun <run-id> --failed
```

Or start a new run from the release commit:

```bash
gh workflow run release.yml -f release_sha=<commit>
```

Replace `<commit>` with the full 40-character SHA of the release commit.

## Test the release workflow

You need Docker with buildx.

```bash
make release-dry-run
```
