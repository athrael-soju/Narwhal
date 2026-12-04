---
description: Move a fleet on SSH hosts or on Kubernetes to a new release, upgrade the Helm chart and its CRD, and upgrade routers that run by hand.
---

# Upgrading a fleet

On SSH hosts, pin the new release in the fleet file and run the deployment again. On Kubernetes, apply the CRD of the new release, then upgrade the chart, then update the fleet.

For how to verify a release and read its manifest digest, see [Verifying a release](../deploy/release.md). For the chart values, see [Helm chart installation](../deploy/helm-chart.md).

## Prerequisites

- Verify the new release as [Verifying a release](../deploy/release.md) describes, and note its version and the SHA-256 of its release manifest.
- Plan for an interruption. The fleet does not serve while its engines and routers start again on the new release.

## Upgrade a fleet on SSH hosts

### Install the release on the workstation

Install the package of the new release in the Python environment that runs `narwhal deploy`:

```bash
python -m pip install narwhal-inference==<version>
```

### Pin the release

Set `spec.release` in the fleet file to the version and the manifest digest of the new release:

```yaml
spec:
  release:
    version: "<version>"
    manifestSha256: "<sha256 of narwhal-release-manifest.json>"
```

For the fields, see [NarwhalFleet](../reference/configuration/narwhalfleet.md).

### Preview the run

`plan` prints each stage with whether `run` would run it. A changed release reruns the `images` stage and every stage after it.

```bash
narwhal deploy plan
```

### Run the deployment

```bash
narwhal deploy run
```

`run` reads the manifest of the pinned release from its GitHub release, checks it against `spec.release.manifestSha256` and checks its signature with `cosign`. The `images` stage pulls the images of the release on each host, and the later stages start the engines and the routers from them and measure the fleet again.

For a workstation without access to GitHub, download the manifest and its signature bundle into one directory and name the manifest with `--release-manifest FILE`. See [Verifying a release](../deploy/release.md).

### Check the fleet

```bash
narwhal deploy status
narwhal fleet status
```

Every stage shows `passed`, and `narwhal fleet status` prints `Every engine matches the fleet file.`

## Upgrade a fleet on Kubernetes

Upgrade in this order:

1. [Apply the CRD of the new release](#apply-the-crd-of-the-new-release).
2. [Upgrade the chart](#upgrade-the-chart).
3. [Pin the release in the NarwhalFleet](#pin-the-release-in-the-narwhalfleet) and apply the fleet.

Helm installs the CRD of the chart once and never upgrades it, so the chart upgrade does not replace the first step. Until the installed CRD matches the schema of the new controller, the fleet is `Stalled` with the reason `SchemaStale`.

### Apply the CRD of the new release

```bash
helm show crds oci://ghcr.io/athrael-soju/charts/narwhal --version <version> \
  | kubectl apply --server-side --force-conflicts -f -
```

!!! warning

    Do not delete the CRD to replace it. Deleting the CRD deletes every NarwhalFleet in every namespace.

### Upgrade the chart

`--reset-then-reuse-values` takes the defaults of the new chart, which include the image digests of the new release, and then applies the values the release was installed with:

```bash
helm upgrade narwhal oci://ghcr.io/athrael-soju/charts/narwhal --version <version> \
  --namespace <namespace> --reset-then-reuse-values
```

`--reuse-values` keeps the image digests of the old release. An upgrade with neither flag drops the settings of the installation.

A fleet that pins `spec.release` needs the release manifest in the chart. Add `--set-file releaseManifest=narwhal-release-manifest.json` with the manifest of the new release.

### Pin the release in the NarwhalFleet

When the fleet file sets `spec.release`, set its `version` and `manifestSha256` to the new release as in [Pin the release](#pin-the-release). Then apply the fleet and follow it until it is ready:

```bash
narwhal deploy run --target kubernetes
```

The controller refuses a fleet whose pinned release lists other images than the chart runs. The `Stalled` condition then reports the image and the chart value.

### Check the fleet

```bash
narwhal deploy status --target kubernetes
```

`status` prints the conditions of the NarwhalFleet. The fleet is upgraded when `Ready` is `True` and no `Stalled:` line follows.

## Upgrade routers that run by hand

Both routers of a pair must run the same release. A standby that cannot read the handoff version of the lease holder refuses the handoff and reports `no fresh handoff: incompatible handoff version` on `/ready`, so it cannot take over.

For routers that run under a site supervisor, upgrade both together:

1. Stop the ingress of the fleet.
2. Stop both routers through their supervisor. After a `SIGKILL`, wait `--lease-ttl` seconds for the lease to expire.
3. Install the same release on both router hosts.
4. Start the first router, then the second.
5. Restore the ingress.

For the state of each router after the start, see [Checking fleet state](state.md#read-the-state-of-a-router).

### Attestation sidecars

A router refuses an unsigned attestation, so the sidecars and the routers of a fleet with `engine_contract` move to a release that signs attestations together. Before you start the routers of that release:

1. Write an attestation key file and set `engine.attestation_key_path` in the fleet file, as in [Set the credentials](../deploy/manual.md#set-the-credentials).
2. Restart each sidecar on the new release with `--key-file` and `--attestation-url`. The sidecar loads the attestation document of the earlier release, so the engines keep running.

`narwhal deploy` does both on SSH hosts and on Kubernetes when it runs the new release.
