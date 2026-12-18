---
description: Check the signatures and attestations of a release's manifest, images, chart and distributions, pin the manifest in a fleet, and deploy custom images.
type: guide
---

# Verifying a release

Before a deployment, verify the release manifest against its signature bundle, then verify the images and the chart by their digests in the manifest. The SHA-256 of the verified manifest is the value that the fleet file pins. To deploy images that you build yourself, see [Deploy custom images](#deploy-custom-images).

For the fields of the manifest, see [Release manifest](../reference/files/release-manifest.md). For the options named here, see [`narwhal deploy`](../reference/cli/deploy.md). To move a running fleet to a new release, see [Upgrading a fleet](../operate/upgrade.md).

## Prerequisites

- Complete [Get started](../get-started/index.md) on the workstation, with the Narwhal version of the release that you deploy.
- Install cosign v3 on the workstation. On SSH hosts, `narwhal deploy` calls `cosign verify-blob` and stops when `cosign` is not on `PATH`.
- Install the GitHub CLI `gh` to download the release files and to check build provenance.

## Release artifacts

Each GitHub release includes the Python wheel, the source distribution, the release manifest `narwhal-release-manifest.json`, the manifest signature bundle `narwhal-release-manifest.json.sigstore.json` and the build provenance file `narwhal-inference.intoto.jsonl`. The manifest lists every image of the release by digest:

| Entry | Image |
| --- | --- |
| `images.narwhal` | The Narwhal image, `ghcr.io/narwhal-inference/narwhal` |
| `images.narwhal-host` | The host image, `ghcr.io/narwhal-inference/narwhal-host` |
| `images.haproxy`, `images.prometheus`, `images.grafana`, `images.grafana-image-renderer` | The upstream images the release runs |
| `engines.<backend>` | The tested engine image of each backend that has one |
| `charts.narwhal` | The Helm chart, `oci://ghcr.io/narwhal-inference/charts/narwhal` at the release's version |

The release workflow signs the two Narwhal images, the chart and the manifest with keyless `cosign`, and attaches an SPDX SBOM and a build provenance attestation to each Narwhal image. It also publishes build provenance and SPDX SBOM attestations for both Python distributions, which it uploads to the GitHub release and to PyPI.

## Verify the release manually

### Download the manifest and its bundle

Download both files into one directory, with the release's version in place of `<version>`:

```bash
gh release download v<version> --repo narwhal-inference/Narwhal --pattern 'narwhal-release-manifest.json*'
```

### Verify the manifest

`cosign verify-blob` checks the manifest against its bundle and against the identity of the release workflow:

```bash
cosign verify-blob narwhal-release-manifest.json \
  --bundle narwhal-release-manifest.json.sigstore.json \
  --certificate-identity-regexp '^https://github\.com/(?:athrael-soju|narwhal-inference)/Narwhal/\.github/workflows/release\.yml@refs/heads/main$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

`narwhal deploy` runs this same check on SSH hosts. `cosign` reads the trusted root of Sigstore over HTTPS.

After the verification succeeds, print the SHA-256 of the manifest:

```bash
sha256sum narwhal-release-manifest.json
```

Set `spec.release.version` and `spec.release.manifestSha256` to the verified release version and manifest digest. The deployment commands and the Kubernetes controller validate both values against the release manifest:

```yaml
spec:
  release:
    version: <version>
    manifestSha256: <sha256 of the manifest>
```

On SSH hosts, `narwhal deploy init` writes both fields from the manifest. See [Pin the release in a fleet](#pin-the-release-in-a-fleet).

### Verify the images and the chart

Read the digest of an image or of the chart from the verified manifest, then check its signature with the same two identity options. This command verifies the Narwhal image:

```bash
cosign verify ghcr.io/narwhal-inference/narwhal@sha256:<digest> \
  --certificate-identity-regexp '^https://github\.com/(?:athrael-soju|narwhal-inference)/Narwhal/\.github/workflows/release\.yml@refs/heads/main$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

Repeat the command for `ghcr.io/narwhal-inference/narwhal-host@sha256:<digest>` and for `ghcr.io/narwhal-inference/charts/narwhal@sha256:<digest>`.

`cosign verify-attestation` checks the SBOM of a Narwhal image, with the same identity options:

```bash
cosign verify-attestation --type spdxjson ghcr.io/narwhal-inference/narwhal@sha256:<digest> \
  --certificate-identity-regexp '^https://github\.com/(?:athrael-soju|narwhal-inference)/Narwhal/\.github/workflows/release\.yml@refs/heads/main$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

`gh attestation verify` checks the build provenance of a Narwhal image against the identity of the release workflow:

```bash
gh attestation verify oci://ghcr.io/narwhal-inference/narwhal@sha256:<digest> --repo narwhal-inference/Narwhal \
  --cert-identity-regex '^https://github\.com/(?:athrael-soju|narwhal-inference)/Narwhal/\.github/workflows/release\.yml@refs/heads/main$'
```

### Verify the wheel and the source archive

The wheel and the source archive each carry SLSA build provenance and an SPDX SBOM. The SBOM lists the packages that the wheel installs with the `constraints-dev.txt` pins on CPython 3.12, so a fresh `pip install` can resolve other versions. Download both files from the GitHub release:

```bash
gh release download v<version> --repo narwhal-inference/Narwhal --pattern 'narwhal_inference-*'
```

Check the build provenance and the SBOM of the wheel:

```bash
gh attestation verify narwhal_inference-<version>-py3-none-any.whl --repo narwhal-inference/Narwhal \
  --cert-identity-regex '^https://github\.com/(?:athrael-soju|narwhal-inference)/Narwhal/\.github/workflows/release\.yml@refs/heads/main$'
gh attestation verify narwhal_inference-<version>-py3-none-any.whl --repo narwhal-inference/Narwhal \
  --cert-identity-regex '^https://github\.com/(?:athrael-soju|narwhal-inference)/Narwhal/\.github/workflows/release\.yml@refs/heads/main$' \
  --predicate-type https://spdx.dev/Document/v2.3
```

Repeat both commands for `narwhal_inference-<version>.tar.gz`. PyPI publishes its own publish attestation for each file at `https://pypi.org/integrity/narwhal-inference/<version>/<file>/provenance`.

### Verify the distributions against the provenance file

`narwhal-inference.intoto.jsonl` contains the signed build provenance for the wheel and source archive as a single Sigstore bundle. With `--bundle`, `gh attestation verify` reads the provenance from this file instead of from GitHub's attestation store. Download the file into the directory that holds the distributions:

```bash
gh release download v<version> --repo narwhal-inference/Narwhal --pattern narwhal-inference.intoto.jsonl
```

Check the wheel against the file:

```bash
gh attestation verify narwhal_inference-<version>-py3-none-any.whl --repo narwhal-inference/Narwhal \
  --cert-identity-regex '^https://github\.com/(?:athrael-soju|narwhal-inference)/Narwhal/\.github/workflows/release\.yml@refs/heads/main$' \
  --bundle narwhal-inference.intoto.jsonl
```

Repeat the command for `narwhal_inference-<version>.tar.gz`. The command fails if the file's SHA-256 is missing from the provenance bundle.

## Pin the release in a fleet

A fleet pins a release in `spec.release`, with the release's `version` and, in `manifestSha256`, the SHA-256 that you printed after [verifying the manifest](#verify-the-manifest). For the two fields, see [NarwhalFleet](../reference/configuration/narwhalfleet.md).

### On SSH hosts

`narwhal deploy init` reads the manifest and checks its signature. With no release option, it downloads the manifest and the bundle of the installed Narwhal version from the GitHub release. The manifest's version must equal the installed version.

Give `init` the copy that you verified with `--release-manifest`:

```bash
narwhal deploy init --hosts deploy@host-a,deploy@host-b --known-hosts ssh.known_hosts --model /srv/models/checkpoint --release-manifest narwhal-release-manifest.json
```

`init` reads the bundle from `narwhal-release-manifest.json.sigstore.json` beside the manifest and stops when the file is absent. For the other options of this command, see [Deploying to SSH hosts](ssh.md).

`plan` and `run` read the manifest again. Each stops when the manifest's SHA-256 differs from `spec.release.manifestSha256`, when its version differs from `spec.release.version`, or when `cosign` refuses its signature. Pass the same `--release-manifest` to both commands to keep them from downloading the manifest:

```bash
narwhal deploy plan --release-manifest narwhal-release-manifest.json
```

On each host, the deployment pulls each release image that the roles of the host need, by the reference in the manifest. It compares the image ID Docker reports with the manifest's IDs for the host's platform. A host with another image under that reference fails the check. Remove that image from the host and run again.

When `spec.images.haproxy` is an image other than the manifest's HAProxy image, `plan` and `run` report the difference and stop.

### On Kubernetes

The controller reads the manifest from the chart value `releaseManifest`. Add this option to the `helm install` or `helm upgrade` command of [Helm chart installation](helm-chart.md):

```bash
--set-file releaseManifest=narwhal-release-manifest.json
```

The controller refuses a fleet that sets `spec.release` until the SHA-256 of `releaseManifest` equals `spec.release.manifestSha256`. It also refuses the fleet when the chart's Narwhal, Prometheus or Grafana image has a digest other than the one in the manifest. Where the fleet sets no image, the controller runs the HAProxy, host and engine images of the manifest.

`plan` and `run` check no manifest signature on this target, so verify the manifest manually before you install it.

## Deploy custom images

A manifest that you write has no signature of the release workflow. `--skip-signature-check` deploys such a manifest on SSH hosts. It needs `--release-manifest`, and the SHA-256 and version checks still apply.

!!! warning

    `--skip-signature-check` turns off the only check that ties the manifest to the release workflow. Use it only with a manifest you wrote from images you built.

### Build and push the images

Build both images from a checkout of the repository at the workstation's version. The default target of the `Dockerfile` is the Narwhal image, and the `host` target is the host image:

```bash
docker build --target narwhal --tag <registry>/narwhal:<version> .
docker build --target host --tag <registry>/narwhal-host:<version> .
docker push <registry>/narwhal:<version>
docker push <registry>/narwhal-host:<version>
```

Every engine host and every cluster node must have network access to `<registry>`.

### Write the manifest

Start from the published manifest of the workstation's version, downloaded as in [Download the manifest and its bundle](#download-the-manifest-and-its-bundle). It keeps the upstream images, the tested engine images and the chart of that release. Replace its `images.narwhal` and `images.narwhal-host` entries with your two images. For the fields of an entry, see [Release manifest](../reference/files/release-manifest.md).

Print the registry manifest of a pushed image, with the digest that `docker push` printed:

```bash
docker buildx imagetools inspect <registry>/narwhal@sha256:<digest> --raw
```

When the output is an image index, each entry of `manifests` has a platform and the digest of its manifest. Run the command again with that digest, and the `config.digest` of the output is the image ID of the platform. When the output is a single manifest, the pushed digest is the manifest of its one platform, `<os>/<architecture>` of the image, and its `config.digest` is the image ID.

Print the SHA-256 of the edited manifest, which is the value of `spec.release.manifestSha256`:

```bash
sha256sum narwhal-release-manifest.json
```

### Deploy with the manifest

Pass the manifest and `--skip-signature-check` to `init`, `plan` and `run`:

```bash
narwhal deploy run --release-manifest narwhal-release-manifest.json --skip-signature-check
```

Each command prints a note that the manifest deploys without a check of its signature. When `init` wrote the fleet file from such a manifest, the header of the fleet file shows the `plan` command with both options.

On Kubernetes, set the chart's `images.narwhal` and `images.host` to your images by registry digest, and install the manifest with `--set-file releaseManifest=`. For these values, see [Helm chart values](../reference/configuration/helm-values.md).

### Build an engine image for GGUF models

`deploy/vllm-gguf` builds a vLLM 0.30.0 engine image with the vLLM GGUF plugin. Build it on a Linux x86-64 host with Docker and network access:

```bash
docker build --progress=plain -t narwhal-vllm-gguf:0.30.0 deploy/vllm-gguf
```

The build fails unless the installed packages and the plugin sources match the pins in the `Dockerfile`.

Copy the image to each engine host and print its ID there. Run both commands once per host, replacing `<engine-host>` with its SSH destination:

```bash
docker save narwhal-vllm-gguf:0.30.0 | ssh <engine-host> docker load
ssh <engine-host> "docker image inspect --format '{{.Id}}' narwhal-vllm-gguf:0.30.0"
```

Every engine host must print the same image ID. On SSH hosts, name the image by that ID in `spec.engines.image`. See [Engines and model](../reference/configuration/engines.md).
