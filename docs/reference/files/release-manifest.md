---
description: Every field of the narwhal.release-manifest file, its validation rules and the check of its signature.
---

# Release manifest

A release manifest pins the container images and the Helm chart of one Narwhal release by digest. `narwhal deploy` reads it to pull and check the images of a fleet. This page lists its fields and the checks that a reader applies. For the steps, see [Verifying a release](../../deploy/release.md).

| | |
| --- | --- |
| Schema | `narwhal.release-manifest`, version 1 |
| File name | `narwhal-release-manifest.json` |
| Signature bundle | `narwhal-release-manifest.json.sigstore.json` |
| Published at | `https://github.com/athrael-soju/Narwhal/releases/download/v<version>/` |
| Size limit | 1 MiB for the manifest and for the bundle |

`narwhal deploy plan` and `narwhal deploy run` read the manifest from the GitHub release of `spec.release.version` over HTTPS, or from the file that `--release-manifest` names. The download refuses a redirect to a URL that is not HTTPS. On Kubernetes, the controller reads the manifest from the chart value `releaseManifest`.

## From a digest to its checks

Trust in an image starts at the manifest file and ends at the image on a host. The entry of the Narwhal image has this form, with placeholders for the digests and one platform as an example:

```json
"narwhal": {
  "reference": "ghcr.io/athrael-soju/narwhal@sha256:<digest>",
  "digest": "sha256:<digest>",
  "platforms": {
    "linux/amd64": {
      "manifest": "sha256:<platform manifest>",
      "image_id": "sha256:<image ID>"
    }
  }
}
```

| Value | Checked against | By |
| --- | --- | --- |
| SHA-256 of the manifest file | `spec.release.manifestSha256` of the fleet | `plan`, `run` and the controller. See [Checks](#checks). |
| The manifest file | Its Sigstore bundle | `cosign verify-blob`. See [Signature](#signature). |
| `reference` | The signature of the image in the registry | `cosign verify`, by hand. See [Verify the images and the chart](../../deploy/release.md#verify-the-images-and-the-chart). |
| `digest`, or `image_id` of the host's platform | ID of the pulled image on each host, from `docker image inspect` | The `images` stage on SSH hosts. |

The first two rows establish that the manifest is the one the release published. The last two tie one image to that manifest.

## Fields

| Field | Required | Type | Meaning |
| --- | --- | --- | --- |
| `schema` | yes | string | `narwhal.release-manifest`. |
| `schema_version` | yes | integer | `1`. |
| `version` | yes | string | Release version, `MAJOR.MINOR.PATCH`. |
| `images` | yes | object | The six images of the release, by name. |
| `engines` | no | object | Tested engine image of each backend, by backend name. |
| `charts` | yes | object | Charts of the release, by name. It holds the one name `narwhal`. |

A reader rejects any other top-level field.

`images` holds exactly these names:

| Name | Image |
| --- | --- |
| `narwhal` | Narwhal image that the Helm chart runs. |
| `narwhal-host` | Host image that runs the stage commands on SSH hosts. |
| `haproxy` | HAProxy load balancer. |
| `prometheus` | Prometheus. |
| `grafana` | Grafana. |
| `grafana-image-renderer` | Grafana image renderer. |

Each entry of `images` and `engines` holds these fields and no other:

| Field | Type | Meaning |
| --- | --- | --- |
| `reference` | string | `<repository>@sha256:<64 hex digits>`. Its digest equals `digest`. |
| `digest` | string | `sha256:` digest of the image index or manifest. |
| `platforms` | object | At least one platform, by `<os>/<arch>` or `<os>/<arch>/<variant>`. |
| `platforms.<platform>.manifest` | string | `sha256:` digest of the image manifest of that platform. |
| `platforms.<platform>.image_id` | string | `sha256:` image ID of that platform. |

A host holds a pinned image when the ID of its local image equals `digest` or the `image_id` of the host's platform.

A key of `engines` is a backend name: a lower case letter followed by up to 62 lower case letters, digits or hyphens.

Each entry of `charts` holds these fields and no other:

| Field | Type | Meaning |
| --- | --- | --- |
| `reference` | string | `oci://<registry>/<name>:<tag>`. The name equals the key and the tag equals `version`. |
| `digest` | string | `sha256:` digest of the chart. |

## Checks

A NarwhalFleet pins a manifest in `spec.release`. See [NarwhalFleet](../configuration/narwhalfleet.md). `narwhal deploy plan` and `narwhal deploy run` apply these checks in order and stop at the first that fails:

1. `--release`, when given, equals `spec.release.version`.
2. The SHA-256 of the manifest bytes equals `spec.release.manifestSha256`.
3. The manifest parses and passes the field rules above.
4. `version` equals `spec.release.version`.
5. The signature verifies. `plan` and `run` check the signature for the SSH target only.

When `spec.release` is unset and the command line names a manifest, the command stops and prints the `version` and `manifestSha256` to set.

`narwhal deploy init` for the SSH target reads the manifest of `--release`, or of the installed Narwhal version, and stops when the `version` of the manifest differs from the installed version. It checks the signature and writes `spec.release` to the fleet file.

The controller applies checks 2 to 4 to the `releaseManifest` value. For the image checks of the controller, see [Verifying a release](../../deploy/release.md).

## Signature

The signature bundle is a Sigstore bundle. With `--release-manifest FILE`, the command reads the bundle from `FILE.sigstore.json` beside the file. Otherwise it downloads the bundle from the same GitHub release.

The command runs `cosign` from `PATH` on a private copy of the two files, with a limit of 120 seconds:

```bash
cosign verify-blob narwhal-release-manifest.json \
  --bundle narwhal-release-manifest.json.sigstore.json \
  --certificate-identity-regexp '^https://github\.com/athrael-soju/Narwhal/\.github/workflows/release\.yml@refs/heads/main$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

The check passes when `cosign` exits with status 0. The signing certificate must name the `release.yml` workflow of the Narwhal repository on `main`, issued by the GitHub Actions OIDC issuer.

`--skip-signature-check` applies to the SSH target only and needs `--release-manifest`. `init`, `plan` and `run` then read that file without this check and print a note. The digest check against `spec.release.manifestSha256` still applies.
