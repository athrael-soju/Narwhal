# Releasing

## PyPI publishing

Configure a GitHub trusted publisher on PyPI:

| Setting      | Value                  |
| ------------ | ---------------------- |
| PyPI project | `narwhal-inference`    |
| Repository   | `athrael-soju/Narwhal` |
| Workflow     | `release.yml`          |
| Environment  | `pypi`                 |

To prepare a release, check the latest PyPI version and compare the target version with the conventional commit bump. If they differ, put one `Release-As` footer in the preceding squash commit.

Check the release PR's versions:

```bash
python3 tools/maintenance/release.py check --release
```

The check fails unless the package, citation, manifest and changelog versions agree.

Release Please bumps the versions in the release PR but leaves `CHANGELOG.md` alone. After each update of the release PR, the release workflow's `release-pr` job runs `python3 tools/maintenance/release.py changelog` on the release branch and commits the result. The command moves the Unreleased changes into `## [X.Y.Z] - YYYY-MM-DD`, dated today, and updates the compare links at the end of the file. The release workflow publishes that section as the GitHub release notes. Before you merge the release PR, check that its `ci` run, which `release-pr-ci` dispatches, passed `Validate the release PR metadata`. A release commit without the section publishes nothing: the `inspect` job refuses it.

After the release PR merges, the release workflow builds, signs and checks the images, the chart and the release manifest. Then it publishes the reviewed wheel and source archive to GitHub and PyPI, so a failed image build leaves no published version. It publishes only from a public repository whose `NARWHAL_RELEASES_ENABLED` variable is `true`. The `pypi` job runs last, after `attach`, and the `pypi` environment requires a maintainer's approval. Approve it once the images, chart and manifest are public, since the CLI that PyPI ships pulls them. `pypi` uploads the files that `sign` attested, and trusted publishing adds PyPI's own attestation for each.

## Image and chart publishing

Before the `publish` job creates the GitHub release, the same workflow publishes the narwhal and narwhal-host images and the narwhal Helm chart to GitHub's container registry. After it, the workflow attaches the signed release manifest to the GitHub release. Its `image`, `charts`, `manifest`, `sign` and `attach` jobs run only when `inspect` finds a merged release commit:

- `image` builds the `Dockerfile`'s default target and its `host` target at the release commit, and pushes `ghcr.io/athrael-soju/narwhal:<version>` and `ghcr.io/athrael-soju/narwhal-host:<version>`. When GHCR already has an image at the version, the job keeps it and does not build it again. That image must carry the release commit in its `org.opencontainers.image.revision` label, so a retry with `release_sha` never moves a tag.
- `charts` writes the release manifest's images with `tools/maintenance/release_artifacts.py`. The images are both narwhal images and the upstream images that `src/narwhal/deployment/spec/release_manifest.py` pins. Each has its digest and, for each platform, its manifest and config digests from the registry. The job packages the narwhal chart at the release version and appVersion, with its CRD and dashboard. It sets every image default to the manifest's image, checks the package and pushes it to `oci://ghcr.io/athrael-soju/charts`. When GHCR already has a chart at the version, the job pulls it, checks it against the same images and keeps it.
- `manifest` writes `narwhal-release-manifest.json` with the images' and the chart's digests.
- `sign` runs these steps:
    1. It checks each artifact against this run's build with `release_artifacts.py check-pushed`. GHCR's tag at the version must name the digest that `image` or `charts` passed on, and the manifest must name the same digests. When the GitHub release already contains a manifest, its bytes must equal this run's. `release.py check-distributions` rejects a wheel or source archive whose bytes differ from the copy on PyPI or the GitHub release. A retry can find an image, chart, manifest or distribution that an earlier attempt published. When one differs, the job stops before it signs and names what differs.
    2. It signs both images and the chart keylessly with cosign, as the workflow's GitHub OIDC identity.
    3. It attaches each image's SPDX SBOM from syft as a signed attestation.
    4. It attests each image's SLSA build provenance.
    5. It installs the wheel with the `constraints-dev.txt` pins into an empty environment and writes that environment's SPDX SBOM with syft. It attests the wheel's and the source archive's SLSA build provenance and that SBOM with `actions/attest`.
    6. It signs the manifest into `narwhal-release-manifest.json.sigstore.json` with `cosign sign-blob`.
    7. It runs the `cosign verify`, `cosign verify-blob` and `gh attestation verify` checks of [Verifying a release](../docs/deploy/release.md).

  Apart from `pypi`, `sign` is the only job that can request an OIDC token.
- `attach` uploads the manifest and its bundle to the GitHub release. It skips an asset that is already there. It fails if the release has a manifest with other bytes, because a fleet pins its SHA-256.

The jobs use no secret. Each job declares its own permissions, limited to what its steps use, and no checkout keeps the token. `release-pr-ci` is the only job that can start a workflow: it dispatches `ci.yml`, `pr-title.yml` and `pr-description.yml` on the release PR, since a PR created with `GITHUB_TOKEN` triggers no workflows. GHCR makes a new package private. On the first publish, while `pypi` waits for approval, set `narwhal`, `narwhal-host` and `charts/narwhal` to public in the package settings. Connect each to this repository if GHCR has not.

Every Monday, `.github/workflows/digests.yml` runs `tools/maintenance/refresh_digests.py`. The script updates each image that a tracked file pins by tag and digest to the tag's current digest, in every file that contains the old digest, and keeps the tag. The workflow then runs `make generate`. When a digest changes, the workflow force-pushes the update to `automation/image-digests`, opens or updates the pull request against `main` and runs CI. If the update changes `tools/maintenance/chart_e2e.py`, the workflow also runs `chart-e2e`. An image pinned by digest alone has no tag to follow: it is updated only when its digest equals the old digest of a tag pin, as `HAPROXY_IMAGE` in `tools/maintenance/chart_e2e.py` equals that of `haproxy:3.4-alpine`. Dependabot proposes the action pins and the Python pins weekly, except `pymdown-extensions`, which has one pin per Python version range: update both manually and regenerate their hashes with `python tools/maintenance/hash_constraints.py`.

`.github/workflows/scorecard.yml` runs [OpenSSF Scorecard](https://github.com/ossf/scorecard) on each push to `main`, on each change to a branch protection rule and every Monday. It publishes the score that the README badge shows and uploads the findings to code scanning. api.scorecard.dev accepts the score only from a workflow that meets the [action's workflow restrictions](https://github.com/ossf/scorecard-action#workflow-restrictions), which `tests/tools/test_workflows.py` checks, so give that workflow no other step, job or permission.

To bump an upstream image to a new tag, change its pin in `release_manifest.py`, and the narwhal chart's default in `values.yaml`. For the monitoring images, change the pin in `src/narwhal/observability/stack/start/services.py` and `compose.yml`. The unit suite fails while they differ.

Before a release that changes the publishing, rehearse it:

```bash
make release-dry-run
```

The rehearsal does the following:

1. It installs the pinned helm, cosign and syft into `local/bin` (`RELEASE_TOOLS` overrides the directory).
2. It builds both images from the working tree, writes the manifest and packages the chart with `tools/maintenance/release_artifacts.py`, as the workflow does.
3. It pushes the images and the chart to a `registry:3` container on a loopback port. It checks each tag and the manifest with `check-pushed`, as the `sign` job does, and checks that `check-pushed` refuses an image digest the run did not build.
4. It signs them, attaches the SBOMs and signs the manifest with a cosign key pair that it generates into a temporary directory.
5. It checks that cosign accepts each signature with that key and refuses it with another key. It checks that cosign refuses the manifest's bundle for changed bytes.
6. It pulls the narwhal chart back and runs three checks. Every image default names the manifest's image. The chart renders with no values file, with its CRD first. Each built image's ID is one the manifest accepts.

Nothing reaches a public registry, Fulcio or Rekor. Docker still reads from Docker Hub: the base image and `registry:3` when they are not cached, and the upstream images' manifests. The run needs Docker with buildx.

To check the images on another host, run `python3 tools/maintenance/release_dry_run.py --tools local/bin --registry localhost:<port> --keep <directory>`. It pushes to a registry that a forward exposes on a loopback port, and keeps the manifest, its bundle and the public key in `<directory>`. That bundle carries the throwaway key's signature, not the release workflow's, so give `narwhal deploy init`, `plan` and `run` the manifest with `--release-manifest <directory>/narwhal-release-manifest.json --skip-signature-check`.

## Documentation publishing

Edit the Markdown under `docs/` through a pull request, following the [Documentation style guide](../docs/contribute/style-guide.md). Add each public page to `nav` in `mkdocs.yml`. When you move or remove a page, add its old path and the page that replaces it to `redirect_maps` in `mkdocs.yml`, so that its URL keeps working.

Some chart files and layouts come from source files. After you change a source, run `make generate`, which regenerates all of them:

- The chart's CRD, templates and dashboard come from `SCHEMA` in `src/narwhal/deployment/spec/fleet_resource/schema.py`, through `tools/maintenance/crd_schema.py`.
- The reference layouts in `deploy/layouts` are the fleet that `narwhal deploy init` writes for the faked hosts of the SSH quick start. For the Kubernetes quick start, they contain the inputs the controller cannot default, with example values. `tools/maintenance/reference_layouts.py` defines and writes them.

The unit suite fails while a page, chart or layout differs from its source.
