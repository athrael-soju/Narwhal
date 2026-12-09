---
description: Write a NarwhalFleet, stage the checkpoint, deploy the fleet with narwhal deploy --target kubernetes, check it and stop it.
type: guide
---

# Deploying to Kubernetes

Write a NarwhalFleet for a cluster of GPU nodes, deploy it with `narwhal deploy run --target kubernetes`, send a request through HAProxy, then stop the fleet. The namespace's fleet controller executes the deployment stages, while the CLI applies the resource and monitors its status.

For every field of the resource, see [NarwhalFleet](../reference/configuration/narwhalfleet.md). For the complete option reference, see [`narwhal deploy`](../reference/cli/deploy.md).

## Prerequisites

- Complete [Helm chart installation](helm-chart.md) in the namespace of the fleet.
- Complete [Get started](../get-started/index.md) on the workstation.
- Install `kubectl` on the workstation. `narwhal deploy` runs `kubectl` in the current kubeconfig context, or in the context that `NARWHAL_KUBERNETES_CONTEXT` names.
- Bind the Role `<release>-fleet-editor` to the workstation's identity, as in [Grant write access to the fleet](helm-chart.md#grant-write-access-to-the-fleet). The identity also needs `get` on `pods` and `pods/log` in the namespace, because `narwhal deploy` reads the evidence of a run from the log of an export Job's pod.
- To send the test request through a port-forward, also grant `get` on `services`, `get` and `list` on `pods`, and `create` on `pods/portforward`.
- Create a volume that every engine node can mount for the checkpoint, such as a PersistentVolumeClaim in the namespace.

## Write the fleet file

### Minimal fleet configuration

A namespace has one NarwhalFleet, and its name is `fleet`. The resource needs the served model name and the model volume.

The model volume must exist before `run`. Populate it using one of the following methods:

- **Manual copy**: Copy the checkpoint into the volume before `run`. The fleet file needs only the name of the volume, so you can write the file before or after the copy. The [Kubernetes quick start](../get-started/kubernetes-quick-start.md) copies first.
- **Fetch during deployment**: Configure `spec.engines.model.fetch` to download the checkpoint into the volume during the `model` stage.

[Stage the checkpoint](#stage-the-checkpoint) covers both. Save this manifest as `narwhal-fleet.yaml` and set the three values:

```yaml
apiVersion: narwhal-inference.com/v1alpha1
kind: NarwhalFleet
metadata:
  name: fleet
  namespace: narwhal
spec:
  engines:
    model:
      name: served-model
    modelVolume:
      persistentVolumeClaim:
        claimName: models
```

The repository has the same manifest with comments in `deploy/layouts/kubernetes/fleet.yaml`.

With these fields alone, `discover` runs the engines on every Ready, schedulable node that offers the GPU resource. The `fleet-limits` stage derives the SLO targets from the profiles and the calibration. The controller generates the router control token and the engine API key.

### Choose the engine nodes

Skip this step when the engines run on every GPU node.

Configure the following fields in `spec.engines` to control engine placement:

| Field | Effect |
| --- | --- |
| `nodeSelector` | Restricts engine placement to nodes with matching labels. |
| `nodeCount` | Selects the specified number of eligible nodes, in name order. |
| `tolerations` | Allows the engine pods and gate Jobs to be scheduled on nodes with matching taints; other scheduling constraints still apply. |
| `gpusPerEngine` | Sets the GPU request of each engine pod. Each node runs as many engines as its GPUs allow. |
| `nodes` | Specifies the node of each engine, in place of the engines that `discover` derives. |
| `resources.gpu` | Specifies the extended resource of the GPU device plugin when the nodes offer more than one `<domain>/gpu` resource. |
| `resources.rdma` | Specifies the extended resource of the remote direct memory access (RDMA) device plugin, which `ucx_rdma` engines need. |
| `resources.runtimeClassName` | Specifies the RuntimeClass to use when the default container runtime does not expose GPUs. |

For the types and rules, see [Engines and model](../reference/configuration/engines.md).

### Pin the release

Skip this step to run the chart's images.

`spec.release` pins the fleet to one Narwhal release with `version` and `manifestSha256`. The controller refuses the fleet until the chart's `releaseManifest` value is a manifest with that SHA-256. See [Verifying a release](release.md).

## Stage the checkpoint

`spec.engines.modelVolume` is the volume that serves the checkpoint to every engine pod at `/model`, read-only. Set exactly one source: `persistentVolumeClaim`, `hostPath`, `nfs` or `csi`. The chart allows only `persistentVolumeClaim` until the cluster administrator allows another source, as in [Allow the model volume source](helm-chart.md#allow-the-model-volume-source).

Populate the volume using one of the following methods.

### Stage the checkpoint manually

Copy the checkpoint into the volume before the first run, with `config.json` at the root of the volume, and omit `spec.engines.model.fetch`. Without `spec.engines.model.treeSha256`, the first successful `discover` pins the tree on every engine node and reports its digest in `status.model.treeSha256`. Every later `discover` of the fleet refuses another tree.

### Configure the checkpoint source

With `spec.engines.model.fetch`, the `model` stage fetches the checkpoint into the volume before `discover`. A model-fetch Job mounts the volume writable. For a `hostPath` volume, one Job runs on each engine node. Set `source` to one of these:

| Source | Fetches |
| --- | --- |
| `hf://<owner>/<name>` | A Hugging Face Hub model repository at the `revision` commit |
| `s3://<bucket>/<prefix>` | Every object under the prefix of an S3-compatible bucket |

To use `fetch`, set `spec.engines.model.treeSha256`; the `model` stage verifies the downloaded files against it. Set `revision` to the full 40-character commit hash. If the volume already contains the expected model, the stage skips the download.

This example fetches a Hub repository:

```yaml
spec:
  engines:
    model:
      name: served-model
      treeSha256: <model_tree_sha256>
      fetch:
        source: hf://<owner>/<name>
        revision: <commit>
```

For a private source, create a Secret with the access token and set it in `fetch.tokenSecret`. The token is a Hub token, or `<access key ID>:<secret access key>` for object storage, with `:<session token>` after them for temporary credentials. Only the model-fetch Job reads the Secret.

```bash
kubectl create secret generic model-token --namespace narwhal \
  --from-literal=token=<token>
```

```yaml
      fetch:
        tokenSecret:
          name: model-token
          key: token
```

## Supply your own secrets

Skip this step to let the controller generate both secrets. It then creates the Secrets `narwhal-router-token`, key `token`, and `narwhal-engine-key`, key `key`, which the fleet owns. The controller always generates the attestation key in the Secret `narwhal-attestation-key`, key `key`. See [Signed attestations](../concepts/attestation.md#signed-attestations).

Each value is at least 32 random bytes. The control token is at least 64 hex digits or 43 base64url characters. Generate a value with Python:

```bash
python -c 'import secrets; print(secrets.token_hex(32))'
```

Create one Secret for each value and specify them in the fleet. `controlTokenSecret` and `engines.apiKeySecret` must specify two different Secret keys.

```yaml
spec:
  controlTokenSecret:
    name: <secret>
    key: <key>
  engines:
    apiKeySecret:
      name: <secret>
      key: <key>
```

If you set `spec.controlTokenSecret`, point `monitoring.controlTokenSecret` in the chart at the same Secret and key so Prometheus can scrape the routers. Replace `<version>` with the installed chart version:

```bash
helm upgrade narwhal oci://ghcr.io/athrael-soju/charts/narwhal --version <version> \
  --namespace narwhal --reset-then-reuse-values \
  --set monitoring.controlTokenSecret.name=<secret> \
  --set monitoring.controlTokenSecret.key=<key>
```

To rotate a credential, specify a new Secret. If you rotate the control token, update `monitoring.controlTokenSecret` as well. Pods read each credential from a mounted Secret file rather than an environment variable. For what each credential protects and which pods receive it, see [Security model](../concepts/security.md#credentials-in-containers).

## Set the routers and HAProxy

Skip this step to keep the defaults.

The controller runs two routers, `router-0` and `router-1`, and HAProxy in front of them. Clients reach the fleet through the `haproxy` Service on port 8000. HAProxy accepts HTTP/1.0 and HTTP/1.1. If a client opens with the HTTP/2 preface, HAProxy returns `HTTP/1.1 405 Method Not Allowed`.

| Field | Default | Effect |
| --- | --- | --- |
| `spec.routers.storageClassName` | None | Gives each router a PersistentVolumeClaim of this class for its journal and handoff state. Without it, each router keeps them in an emptyDir on its node. Needs `spec.routers.size`. |
| `spec.routers.size` | `1Gi` | Sets the request of the claim, or the size limit of the emptyDir. |
| `spec.routers.args` | None | Adds `narwhal-serve` options, such as `--lease-ttl 6`. |
| `spec.routers.requests` | `cpu: 500m`, `memory: 512Mi` | Sets the CPU and memory requests for each router container. |
| `spec.haproxy.replicas` | One for each engine node, at most 2 | Sets the number of HAProxy pods. |
| `spec.haproxy.clusterDomain` | `cluster.local` | Specifies the DNS domain of the cluster. |
| `spec.haproxy.requests` | `cpu: 100m`, `memory: 256Mi` | Sets the CPU and memory requests for each HAProxy container. |

For how the pair elects the primary, see [Router lease and failover](../concepts/router-failover.md).

## Deploy the fleet

### Preview the run

`plan` checks the fleet file, sends the resource to the API server as a dry run, and prints each stage, whether `run` would run it, and why. It changes nothing in the cluster.

```bash
narwhal deploy plan --target kubernetes
```

`plan`, `run`, `status` and `down` read `narwhal-fleet.yaml` in the current directory unless `--fleet` points to another file or `--run` names the run directory. To also estimate whether the first-token budget fits the TTFT target, add `--model` with the model directory or its `config.json` on the workstation.

### Run the fleet

```bash
narwhal deploy run --target kubernetes
```

`run` applies the NarwhalFleet with server-side apply, then follows the controller until the fleet is ready or stalled. It prints one line for each change of a stage, with the state of the stage and the count of passed stages. For a ready fleet, its last line says that every stage up to `router-start` passed and reports the count of checked engines.

`run` creates the run directory `.narwhal/runs/<namespace>` and copies the run record and the evidence of each finished attempt into it. Pass `--run` to specify another directory.

The stages run in this order: `access`, `model`, `discover`, `engine-prepare`, `install`, `engine-start`, `engine-check`, `cache-capture`, `transfer-measure`, `cache-groups`, `fabric-budget`, `fabric-edge`, `attest-capture`, `sidecar-start`, `sidecar-verify`, `finalize-fleet`, `profile`, `calibrate`, `fleet-limits`, `preflight` and `router-start`. The controller skips `model` without `spec.engines.model.fetch`, and `cache-capture` or `transfer-measure` when the engine backend lacks the capability. For each stage, see [Deployment stages](../reference/stages.md).

`run` follows the fleet for 86400 seconds unless `--timeout` sets another limit. Interrupting `run` stops the following only, and the controller keeps running the fleet.

When a stage fails, the controller marks the fleet `Stalled`, and `run` prints the stage, its failure and the directory of its evidence. Repair the cause and run the command again. `run` then asks the controller for a new pass, which resumes at that stage. For the causes, see [Kubernetes fleets](../troubleshooting/kubernetes.md). For what a changed input reruns, see [Rerunning a deployment](rerun.md).

!!! note

    When another field manager owns fields of the fleet's `spec`, such as `kubectl apply` or a GitOps tool, `run` applies nothing and only follows the fleet. Change the fleet through that manager.

### Check the fleet

```bash
narwhal deploy status --target kubernetes --fleet narwhal-fleet.yaml
```

`status` copies the evidence again and prints the conditions of the fleet, then each stage's state from the run record and whether each pod that the run started still runs. For a running fleet, the first line shows the fleet, its conditions, its current stage and its checked engines, and ends in `serving`.

The resource reports the same state to `kubectl`:

```bash
kubectl get narwhalfleet fleet --namespace narwhal
```

For the columns and conditions, see [NarwhalFleet status](../reference/configuration/status.md).

### Send a request

Forward a workstation port to HAProxy in one terminal:

```bash
kubectl port-forward --address 127.0.0.1 --namespace narwhal svc/haproxy 18000:8000
```

In a second terminal, check that the fleet is ready through HAProxy:

```bash
curl -fsS http://127.0.0.1:18000/ready
```

HAProxy forwards `POST /v1/completions`, `POST /v1/chat/completions`, `GET /v1/models`, `GET /health`, `GET /ready` and `GET /narwhal/targets` to the primary, and returns HTTP 404 for every other request. `GET /narwhal/targets` needs the control token, which the fleet's Prometheus sends. For the request bodies, see [Completion routes](../reference/http-api/completions.md).

## Remove the fleet

### Stop the fleet

```bash
narwhal deploy down --target kubernetes --fleet narwhal-fleet.yaml
```

`down` sets `spec.stopped` and waits up to 900 seconds for the controller to report the fleet stopped. The controller stops the routers, HAProxy, the engines and the Jobs and keeps the volumes. `down` prints each recorded pod as stopped or not running, and a later `narwhal deploy run --target kubernetes` starts the fleet again.

### Delete the fleet

!!! warning

    `down --delete` deletes the NarwhalFleet after it stops. The garbage collector then removes every object that the fleet owned, including the Secrets that the controller generated.

```bash
narwhal deploy down --target kubernetes --fleet narwhal-fleet.yaml --delete
```

The state claim and the model volume remain, and the workstation's run directory stays tied to the deleted fleet. When you deploy another fleet, pass a new directory with `--run` and use that directory in every later command. To remove the controller as well, see [Uninstall the chart](helm-chart.md#uninstall-the-chart).
