---
description: Upgrade a fleet on SSH hosts or Kubernetes, the Helm chart and its CRD, and manually started routers.
type: guide
---

# Upgrading a fleet

Use this guide to move a fleet to a new Narwhal release. Choose the procedure for your deployment:

- [SSH hosts](#upgrade-a-fleet-on-ssh-hosts): install the new CLI, pin the release and run the deployment.
- [Kubernetes](#upgrade-a-fleet-on-kubernetes): apply the new CRD, upgrade the Helm chart and update the fleet.
- [Manually started routers](#upgrade-manually-started-routers): upgrade a router pair one router at a time, or both together.

## Prerequisites

- Read the [changelog](https://github.com/athrael-soju/Narwhal/blob/main/CHANGELOG.md) for breaking changes.
- [Verify the new release](../deploy/release.md), and note its version and the SHA-256 of its release manifest.
- Schedule a maintenance window. The fleet is unavailable while its engines and routers restart.

## Upgrade a fleet on SSH hosts

### Install the release on the workstation

Install the new release in the Python environment that runs `narwhal deploy`:

```bash
python -m pip install narwhal-inference==<version>
```

!!! note

    Upgrading only the CLI can also restart containers. If the new version uses different container mounts, the next `narwhal deploy run` restarts the router, witness and sidecar containers. Router pairs fail over to the standby and back. Single-router fleets are unavailable during the restart.

### Pin the release

Set the version and manifest digest of the new release in the fleet file:

```yaml
spec:
  release:
    version: "<version>"
    manifestSha256: "<sha256 of narwhal-release-manifest.json>"
```

### Preview deployment changes

```bash
narwhal deploy plan
```

The plan lists each stage, whether it will run and why. A new release reruns `images` and all later stages except `profile` and `calibrate`, which take the most time. These two stages rerun only in the following cases:

- The release changes the measurement method of the stage.
- The engine image, launch settings, model or hosts change.

### Run the deployment

```bash
narwhal deploy run
```

`run` downloads the release manifest from GitHub and verifies its digest and signature. It then pulls the new images and restarts the engines and routers.

If the workstation cannot access GitHub, download the release manifest and its signature bundle into one directory and pass the manifest with `--release-manifest FILE`. See [Verifying a release](../deploy/release.md).

### Check the fleet

```bash
narwhal deploy status
narwhal fleet status
```

The upgrade is complete when every stage shows `passed` and `narwhal fleet status` prints `Every engine matches the fleet file.`

## Upgrade a fleet on Kubernetes

Complete these steps in order. Helm does not upgrade existing CRDs, so apply the new CRD before you upgrade the chart. If the CRD does not match the new controller, the fleet reports `Stalled` with the reason `SchemaStale`.

### Apply the CRD of the new release

```bash
helm show crds oci://ghcr.io/athrael-soju/charts/narwhal --version <version> \
  | kubectl apply --server-side --force-conflicts -f -
```

!!! warning

    Do not delete the CRD to replace it. Deleting the CRD deletes every NarwhalFleet in every namespace.

### Upgrade the chart

```bash
helm upgrade narwhal oci://ghcr.io/athrael-soju/charts/narwhal --version <version> \
  --namespace <namespace> --reset-then-reuse-values
```

`--reset-then-reuse-values` uses the image digests of the new chart and keeps your custom values. Do not use `--reuse-values`, which keeps the old image digests. Without either flag, Helm discards your custom values.

If the fleet sets `spec.release`, also pass the new release manifest with `--set-file releaseManifest=narwhal-release-manifest.json`.

### Pin the release in the NarwhalFleet

If the fleet file sets `spec.release`, update `version` and `manifestSha256` as shown in [Pin the release](#pin-the-release). Preview the change:

```bash
narwhal deploy plan --target kubernetes
```

The plan lists every stage after `access` with `runs: release changed`. Without `spec.release`, the plan cannot detect a chart upgrade and reports the stages as held.

Apply the fleet and wait until it is ready:

```bash
narwhal deploy run --target kubernetes
```

If the pinned release and the chart use different images, the controller rejects the fleet. The `Stalled` condition names the image and the chart value to correct.

### Check the fleet

```bash
narwhal deploy status --target kubernetes
```

The upgrade is complete when `Ready` is `True` and no `Stalled:` line follows.

For the chart values, see [Helm chart installation](../deploy/helm-chart.md).

## Upgrade across the control token on read routes

Releases that require the control token for `GET /narwhal/targets` also change the HAProxy health check from `/narwhal/targets` to `/ready`. When you upgrade from a release without this requirement, HAProxy cannot health-check a router of the other release, and requests wait until both are upgraded. `narwhal deploy` upgrades HAProxy and the routers in the same run.

## Give an SSH fleet its own attestation key

Secrets files from earlier releases have no `attestationKey`, and the fleet derives the key from `routerToken`. To use a separate key:

1. Generate a key:

    ```bash
    python -c 'import secrets; print(secrets.token_hex(32))'
    ```

2. Add the key to the secrets file as `attestationKey`.
3. Run `narwhal deploy run`. The deployment reruns from `discover` and restarts the engines.

## Upgrade manually started routers

You can upgrade a router pair without stopping both routers if the two releases share a state handoff version. This release writes version 3 and also reads version 2, which the previous release uses.

### Upgrade one router at a time

1. Stop the standby with its supervisor, install the new release and start it again as the standby. Its `/ready` response reports `shadowing`, and its log warns that the primary runs an earlier release.
2. Stop the primary with its supervisor. The upgraded standby takes over, as described in [Verify router failover](routers.md#verify-router-failover).
3. Install the new release on the former primary and start it as the standby. Its `/ready` response reports `shadowing`.

Two protections are limited until the upgrade is complete:

- Between steps 1 and 2, the handoff has no nonce. See [Handoff compatibility between releases](../concepts/router-failover.md#handoff-compatibility-between-releases).
- SGLang role changes are not protected by the sidecar lease fence until the routers and sidecars all run this release. With an older sidecar, the router logs `the sidecar <url> has no lease fence`. See [Engine-side fence](../concepts/router-failover.md#engine-side-fence).

### Upgrade both routers together

If the releases share no handoff version, the standby cannot take over and reports `no fresh handoff: incompatible handoff version` on `/ready`. Upgrade both routers together:

1. Stop the ingress of the fleet.
2. Stop both routers with their supervisor. If a router was stopped with `SIGKILL`, wait `--lease-ttl` seconds for its lease to expire.
3. Install the same release on both router hosts.
4. Start the first router, then the second.
5. Restore the ingress.

To verify the pair, see [Checking fleet state](state.md#read-the-state-of-a-router).

### Attestation sidecars

Routers of this release accept only signed attestations, and routers of the previous release reject them. If your fleet has an `engine_contract` and manually started sidecars, upgrade the sidecars while the routers are stopped. The engines keep running.

1. Stop the routers.
2. Create an attestation key file and set `engine.attestation_key_path` in the fleet file, as described in [Set the credentials](../deploy/manual.md#set-the-credentials).
3. Restart each sidecar on the new release with `--key-file` and `--attestation-url`.
4. Start the routers on the new release.

On SSH hosts and Kubernetes, `narwhal deploy` handles the key and the sidecars.
