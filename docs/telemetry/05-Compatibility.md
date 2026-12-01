---
description: Check the schema versions of Narwhal interfaces and documents before a deployment.
---

# Interface versions and compatibility

## Checking interface compatibility before deployment

Validation fails when a document's schema name differs from the one its Narwhal reader supports, or its version is not one the reader accepts.

Print the installed contract manifest:

```bash
narwhal-check --print-contract-versions
```

The `contracts` object of the `narwhal.contract-manifest` document maps each manifest key to these fields:

| Field | Meaning |
| --- | --- |
| `schema` | Interface schema name. |
| `write` | Version the release writes. |
| `read` | Versions the release accepts. |

Interface versions in this release:

| Interface | Schema | Version | Manifest key |
| --- | --- | :--: | --- |
| Narwhal fleet configuration | `narwhal.fleet` | 2 | `fleet` |
| Effective fleet configuration | `narwhal.effective-config` | 2 | `effective_config` |
| Engine profile store | `narwhal.profiles` | 1 | `profiles` |
| Engine attestation | `narwhal.attestation` | 1 | `attestation` |
| Router state handoff | `narwhal.handoff` | 2 | `handoff` |
| Router lease | `narwhal.router-lease` | 1 | `lease` |
| Witness lease state | `narwhal.witness-lease` | 1 | `witness` |
| Engine lifecycle | `narwhal.lifecycle` | 1 | `lifecycle` |
| Engine membership | `narwhal.membership` | 1 | `membership` |
| Request journal | `narwhal.journal` | 1 | `journal` |
| Live state | `narwhal.state` | 1 | `state` |
| Prometheus metrics | `narwhal.metrics` | 4 | `metrics` |
| Command result | `narwhal.command-result` | 1 | `command_result` |
| Contract manifest | `narwhal.contract-manifest` | 1 | `cli` |
| Diagnostic bundle | `narwhal.diagnostic-bundle` | 1 | `diagnostic_bundle` |
| Deployment run record | `narwhal.deployment-run` | 7 | `deployment_run` |
| Deployment status | `narwhal.deployment-status` | 1 | `deployment_status` |
| Capacity trial definition | `narwhal.capacity-trial` | 1 | `trial` |
| Release manifest | `narwhal.release-manifest` | 1 | `release_manifest` |

To compare manifests:

1. Save the manifest from each environment:

    ```bash
    # installed environment
    narwhal-check --print-contract-versions > installed-contracts.json

    # candidate environment
    narwhal-check --print-contract-versions > candidate-contracts.json
    ```

2. Compare the two files:

    ```bash
    diff installed-contracts.json candidate-contracts.json
    ```

3. Keep the previous release's code, configuration, profiles, and state together as a [rollback set](../operate/04-Upgrade-and-Validate.md#rolling-back).

When the manifests are identical, installed-release documents pass validation on the candidate. When `schema` changes for an interface, or the candidate's `read` leaves out the installed release's `write`, that interface's installed-release documents fail validation on the candidate.

## Schema version changes

The schema version of an interface, including the [command result](../Command-Results.md) envelope, changes when a field is renamed, removed or retyped. The metrics version also changes when an existing series gains a label or counts something different. The handoff version also changes when a standby requires something new of the handoff, as version `2` requires its signature.

Router state handoff version `2` is a handoff that the primary signs under the router control token. Its fields are the fields of version `1`, which release 0.13.0 writes unsigned. A version `2` standby refuses the handoff of a version `1` primary as `incompatible handoff version` and never takes over from it. A router started with `--resume` refuses a version `1` handoff at its state path. Upgrade both routers of a pair together, as [Upgrading from 0.13.0](../operate/04-Upgrade-and-Validate.md#upgrading-from-0130) describes.

Deployment run record version `7` changes three things for the SSH target:

- The `images` stage pulls the release's images, and the `roles` stage copies the role files. They take the place of the `package` and `install` stages.
- The record lists each sidecar, router and witness as a supervised container, kind `container`, not as a systemd unit.
- Every host step runs from the release's `narwhal-host` image.

A version `7` runner reads no earlier record. It refuses one with `<path> is a version <n> run record, which this build no longer reads: its stages predate the images stage of version 7; start a new run directory, which runs every stage again`. Start a new run directory. Keep the old one to roll back with the release that wrote it. A release that writes an earlier version refuses a version `7` record as newer than its build. See [Deployment run record](06-Deployment-Runs.md).

Metrics version `4` adds the `origin` label to `narwhal_slo_seconds`: `configured` for a target the fleet sets, `derived` for one that `fleet-limits` derives from the profiles and calibration. See [Prometheus metrics](03-Metrics-and-Control.md#prometheus-metrics).

Metrics version `3` leaves the request totals that a router adopts from a state handoff out of its counters. Each counter counts the requests of one router process. Version `3` also adds the `narwhal_router_role` gauge and `narwhal_standby_refusals_total`. A standby that shadows a live primary counts the requests it refuses in `narwhal_standby_refusals_total`, not in `narwhal_offered_total` and `narwhal_rejected_total`. See [Prometheus metrics](03-Metrics-and-Control.md#prometheus-metrics).

From version `3`, a single router restarted with `--resume` starts its counters at `0`. Read deployment totals from [`GET /narwhal/state`](../http-api/05-Live-State.md), or take `sum(increase())` of each counter over the routers. In a rolling upgrade from version `2`, a version `2` router that takes over raises its counters to the adopted totals. `rate()` and `increase()` show a spike across that takeover.

Metrics version `2` adds the `reason` label to `narwhal_failed_total`, `narwhal_rejected_total`, and `narwhal_expired_total`, the `cause` label to `narwhal_refused_total`, and the `stage` label to `narwhal_queue_wait_seconds`. It also adds the `narwhal_admission_inflight`, `narwhal_admission_inflight_limit`, `narwhal_router_loop_lag_seconds`, `narwhal_request_sizing_delay_seconds`, and `narwhal_saturation_threshold_seconds` gauges.

Fleet configuration version `2` and effective fleet configuration version `2` remove `serving.prefill_concurrency`, `serving.decode_concurrency` and `serving.handoff_timeout_s`. The router takes [engine seats](../configuration/02-Serving-and-Role-Control.md#engine-seats) and each producer's [KV handoff bound](../configuration/02-Serving-and-Role-Control.md#kv-handoff-bound) from engine attestation. To upgrade a version `1` fleet file, delete the three keys and set `schema_version` to `2`.
