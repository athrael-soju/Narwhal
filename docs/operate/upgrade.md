---
description: Move a fleet on SSH hosts or on Kubernetes to a new release, upgrade the Helm chart and its CRD, and upgrade manually started routers.
type: guide
---

# Upgrading a fleet

On SSH hosts, pin the new release in the fleet file and run the deployment again. On Kubernetes, apply the custom resource definition (CRD) of the new release, then upgrade the chart, then update the fleet.

For how to verify a release and read its manifest digest, see [Verifying a release](../deploy/release.md). For the chart values, see [Helm chart installation](../deploy/helm-chart.md).

## Prerequisites

- Verify the new release as [Verifying a release](../deploy/release.md) describes, and note its version and the SHA-256 of its release manifest.
- For SSH hosts, install cosign v3 on the workstation.
- For Kubernetes, use an account with permission to update the CRD and the Helm release.
- Schedule a maintenance window. The fleet cannot serve requests while engines and routers are restarted with the new release.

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

### Preview deployment changes

`narwhal deploy plan` identifies the deployment stages that must run again. On SSH hosts, a release change reruns `images` and the stages that follow, with two exceptions. `profile` and `calibrate` can reuse their results. A change to the profiling method invalidates `profile`. A change to the first-token calibration method invalidates `calibrate`. Changes to the engine image or launch settings can invalidate the measurements too. The first deployment after 0.54.0 runs `profile` and `calibrate` again, and later upgrades can reuse their results. A fleet file that sets `spec.calibration.samples` keeps its value, so set it to 10 to shorten calibration.

```bash
narwhal deploy plan
```

### Run the deployment

!!! warning

    The fleet does not serve while the routers and engines restart.

```bash
narwhal deploy run
```

`run` retrieves the pinned release manifest from GitHub, checks its digest against `spec.release.manifestSha256` and verifies its signature with `cosign`. The `images` stage pulls the release images on each host. Later stages use those images to start the engines and routers.

If the workstation cannot access GitHub, download the release manifest and signature bundle into one directory and specify the manifest using `--release-manifest FILE`. See [Verifying a release](../deploy/release.md).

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

Helm installs CRDs but does not upgrade existing CRDs. Apply the new CRD before upgrading the chart. Until the installed CRD matches the schema of the new controller, the fleet is `Stalled` with the reason `SchemaStale`.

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

`--reuse-values` keeps the image digests of the current installation. An upgrade with neither flag drops the settings of the installation.

Update the chart's `releaseManifest` value when upgrading a fleet that pins `spec.release`: add `--set-file releaseManifest=narwhal-release-manifest.json` with the manifest of the new release.

### Pin the release in the NarwhalFleet

When the fleet file sets `spec.release`, set its `version` and `manifestSha256` to the new release as in [Pin the release](#pin-the-release). Then apply the fleet and follow it until it is ready:

```bash
narwhal deploy run --target kubernetes
```

When `spec.release.version` differs from the release that ran the fleet's last pass, `narwhal deploy plan --target kubernetes` lists every stage after `access` with `runs: release changed`. Without `spec.release`, `plan` cannot see a chart upgrade, and reports the stages as held.

The controller refuses a fleet whose pinned release lists other images than the chart runs. The `Stalled` condition then reports the image and the chart value.

### Check the fleet

```bash
narwhal deploy status --target kubernetes
```

`status` prints the conditions of the NarwhalFleet. The fleet is upgraded when `Ready` is `True` and no `Stalled:` line follows.

## Upgrade across the control token on read routes

These steps apply when you upgrade from a release before 0.52.0. For the other breaking changes of each release, see the [changelog](https://github.com/athrael-soju/Narwhal/blob/main/CHANGELOG.md).

A router of 0.52.0 and later requires the control token for `GET /narwhal/targets`, and HAProxy of 0.52.0 and later checks a router through `/ready`, which reports `controls_fleet`. HAProxy of a release before 0.52.0 checks `/narwhal/targets` without a token, and a router of a release before 0.52.0 reports no `controls_fleet`. While HAProxy and the router that controls the fleet run different releases, HAProxy takes that router out of rotation and requests wait. `narwhal deploy` upgrades both in one run; expect requests to wait until the run has replaced both.

## Give an SSH fleet its own attestation key

A secrets file written by an earlier release has no `attestationKey`, and the fleet's attestation key derives from `routerToken`. Add `attestationKey`, 64 hex digits from `python -c 'import secrets; print(secrets.token_hex(32))'`, and run `narwhal deploy run`. The run starts again from `discover` and restarts the engines.

## Upgrade manually started routers

A router of this release writes handoff version 3 and also reads version 2, the handoff version of the previous release, so it exchanges handoffs with a router of the previous release. To upgrade the two routers of a pair one at a time, upgrade the standby first:

1. Stop the standby through its supervisor, install the new release on its host and start it again as the standby. Its `/ready` reports `shadowing`. While the primary writes version 2, the standby's log warns that the primary runs an earlier release.
2. Stop the primary through its supervisor. The upgraded standby takes over as in [Verify router failover](routers.md#verify-router-failover).
3. Install the new release on the host of the former primary and start it as the standby of the new lease holder. Its `/ready` reports `shadowing`.

Between steps 1 and 2, the routers exchange handoff version 2, which carries no nonce. For the replay protection of each combination, see [Handoff compatibility between releases](../concepts/router-failover.md#handoff-compatibility-between-releases).

Routers of this release send the role changes of SGLang engines through the engine sidecars, which refuse a stale lease epoch. A sidecar of the previous release has no lease fence, so the router sends those changes to the engine and logs `the sidecar <url> has no lease fence`. A router of the previous release sends its role changes to the engine. The sidecars fence the role changes once the routers and the sidecars run this release. See [Engine-side fence](../concepts/router-failover.md#engine-side-fence).

A standby that cannot read the handoff version of the lease holder refuses the handoff and reports `no fresh handoff: incompatible handoff version` on `/ready`, so it cannot take over. This happens when the two releases share no handoff version. Upgrade such a pair together:

1. Stop the ingress of the fleet.
2. Stop both routers through their supervisor. After a `SIGKILL`, wait `--lease-ttl` seconds for the lease to expire.
3. Install the same release on both router hosts.
4. Start the first router, then the second.
5. Restore the ingress.

For the state of each router after the start, see [Checking fleet state](state.md#read-the-state-of-a-router).

### Attestation sidecars

A router refuses an attestation that is not signed with its attestation key, and a router of the previous release refuses a signed attestation. For a fleet with `engine_contract` with manually started sidecars:

1. Stop the routers.
2. Make sure an attestation key file exists and `engine.attestation_key_path` in the fleet file specifies it, as in [Set the credentials](../deploy/manual.md#set-the-credentials).
3. Restart each sidecar on the new release with `--key-file` and `--attestation-url`. The sidecar loads attestation documents of schema version 1 and 2, so the engines keep running.
4. Start the routers of the new release.

`narwhal deploy` does both on SSH hosts and on Kubernetes.
