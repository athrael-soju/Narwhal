---
description: Configure a NarwhalFleet, deploy it with narwhal deploy --target kubernetes, send a request and remove the fleet.
type: guide
---

# Deploying to Kubernetes

Use this guide to deploy a disaggregated serving fleet on Kubernetes GPU nodes. You describe the fleet in a NarwhalFleet resource and apply it with `narwhal deploy`. The Narwhal controller then starts and measures the engines, and starts two routers behind HAProxy.

## Prerequisites

- The Narwhal controller, installed in the fleet's namespace. See [Helm chart installation](helm-chart.md).
- The Narwhal CLI and `kubectl` on the workstation. See [Get started](../get-started/index.md). `narwhal deploy` uses the current kubeconfig context unless `NARWHAL_KUBERNETES_CONTEXT` names another one.
- The Role `<release>-fleet-editor` bound to your identity, as described in [Grant write access to the fleet](helm-chart.md#grant-write-access-to-the-fleet), and `get` permission on `pods` and `pods/log` in the namespace.
- A volume for the model checkpoint that every engine node can mount, such as a PersistentVolumeClaim in the namespace.

## Create the fleet file

Save the following manifest as `narwhal-fleet.yaml`. Replace the namespace, model name and claim name with your own:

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

Each namespace supports one NarwhalFleet, which must be named `fleet`. A commented version of the manifest is in `deploy/layouts/kubernetes/fleet.yaml`.

With this minimal configuration, Narwhal uses the following defaults:

- Engines run on every Ready, schedulable node that has GPUs.
- The TTFT and TPOT targets are derived from the measured performance of the fleet.
- The controller generates the router control token and the engine API key.

For all fields, see [NarwhalFleet](../reference/configuration/narwhalfleet.md).

## Stage the checkpoint

The engines read the checkpoint from `spec.engines.modelVolume`, which is mounted read-only at `/model`. Copy the checkpoint into the volume yourself, or let Narwhal download it.

The volume source can be `persistentVolumeClaim`, `hostPath`, `nfs` or `csi`. The chart allows only `persistentVolumeClaim` by default. To use another source, see [Allow the model volume source](helm-chart.md#allow-the-model-volume-source).

### Copy the checkpoint manually

Copy the checkpoint into the volume before you deploy the fleet, with `config.json` at the root of the volume. The [Kubernetes quick start](../get-started/kubernetes-quick-start.md) shows an example.

The first successful `discover` stage records the checkpoint digest in `status.model.treeSha256`. Later deployments of the fleet reject a checkpoint with a different digest. To pin the digest yourself, set `spec.engines.model.treeSha256`.

### Download the checkpoint during deployment

Set `spec.engines.model.fetch` to download the checkpoint in the `model` stage:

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

| Field | Description |
| --- | --- |
| `treeSha256` | Expected digest of the checkpoint. Required with `fetch`. |
| `fetch.source` | `hf://<owner>/<name>` for a Hugging Face Hub repository, or `s3://<bucket>/<prefix>` for an S3-compatible bucket. |
| `fetch.revision` | Full 40-character commit hash of the Hugging Face Hub repository. |

The download runs in a Job that mounts the volume as writable. For a `hostPath` volume, one Job runs on each engine node. The stage skips the download if the volume already contains the expected checkpoint.

For a private source, create a Secret with the access token:

```bash
kubectl create secret generic model-token --namespace narwhal \
  --from-literal=token=<token>
```

Reference the Secret in the fleet file:

```yaml
spec:
  engines:
    model:
      fetch:
        tokenSecret:
          name: model-token
          key: token
```

For S3, the token format is `<access key ID>:<secret access key>`. Append `:<session token>` for temporary credentials. Only the download Job can read the Secret.

## Customize the fleet

These settings are optional. To use the defaults, continue with [Deploy the fleet](#deploy-the-fleet).

### Choose the engine nodes

Set these fields under `spec.engines`:

| Field | Description |
| --- | --- |
| `nodeSelector` | Uses only nodes with matching labels. |
| `nodeCount` | Number of eligible nodes to use, selected in name order. |
| `tolerations` | Tolerations for the engine pods and the Jobs that check the nodes. |
| `gpusPerEngine` | GPUs per engine. Each node runs as many engines as its GPUs allow. |
| `nodes` | Explicit node for each engine, instead of automatic discovery. |
| `resources.gpu` | GPU resource name. Required when the nodes offer more than one `<domain>/gpu` resource. |
| `resources.rdma` | RDMA device plugin resource. Required for `ucx_rdma` engines. |
| `resources.runtimeClassName` | RuntimeClass to use when the default container runtime does not expose GPUs. |

For types and validation rules, see [Engines and model](../reference/configuration/engines.md).

### Configure the routers and HAProxy

| Field | Default | Description |
| --- | --- | --- |
| `spec.routers.storageClassName` | None | Storage class for a PersistentVolumeClaim that keeps each router's journal and saved state. Requires `spec.routers.size`. Without it, the routers use an emptyDir. |
| `spec.routers.size` | `1Gi` | Size of the claim, or the size limit of the emptyDir. |
| `spec.routers.args` | None | Additional `narwhal-serve` options, such as `--lease-ttl 6`. |
| `spec.haproxy.replicas` | One per engine node, up to 2 | Number of HAProxy pods. |
| `spec.haproxy.clusterDomain` | `cluster.local` | DNS domain of the cluster. |

For failover between the two routers, see [Router lease and failover](../concepts/router-failover.md).

### Supply your own secrets

By default, the controller generates the control token in the Secret `narwhal-router-token` and the engine key in the Secret `narwhal-engine-key`. This includes the engine key that SGLang requires. To use your own values, generate two different keys:

```bash
python -c 'import secrets; print(secrets.token_hex(32))'
```

Store each key in a Secret and reference both in the fleet file. The two references must not point to the same Secret key.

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

Each value must contain at least 32 random bytes. The control token must have at least 64 hex digits or 43 base64url characters. To rotate a key, create a new Secret and update the reference.

The controller always generates the attestation key, in the Secret `narwhal-attestation-key`. For the purpose of each credential and the pods that can read it, see [Security model](../concepts/security.md#credentials-in-containers).

### Pin the release

Set `spec.release.version` and `spec.release.manifestSha256` to pin the fleet to a Narwhal release. The controller rejects the fleet unless the chart's `releaseManifest` value contains the manifest with that digest. See [Verifying a release](release.md).

## Deploy the fleet

### Preview the run

```bash
narwhal deploy plan --target kubernetes
```

`plan` validates the fleet file, performs a server-side dry run and lists each stage, whether it will run and why. It does not change the cluster.

To check whether the model can meet the TTFT target, add `--model` with the path of the model directory or its `config.json` on the workstation.

The `narwhal deploy` commands read `narwhal-fleet.yaml` from the current directory. Use `--fleet` to select another file.

### Run the fleet

```bash
narwhal deploy run --target kubernetes
```

`run` applies the NarwhalFleet and reports progress until the fleet is ready or a stage fails. The deployment is complete when the last line reports that every stage up to `router-start` passed, with the number of checked engines.

The controller runs the stages in this order:

| Stages | Purpose |
| --- | --- |
| `access`, `model`, `discover` | Check cluster access, download the checkpoint and select the engine nodes. |
| `engine-prepare`, `install`, `engine-start`, `engine-check` | Start and check the engine pods. |
| `cache-capture`, `transfer-measure`, `cache-groups`, `fabric-budget`, `fabric-edge` | Measure KV transfer between the nodes. |
| `attest-capture`, `sidecar-start`, `sidecar-verify`, `finalize-fleet` | Verify the identity of each engine. |
| `profile`, `calibrate`, `fleet-limits`, `preflight` | Measure engine performance, set the SLO targets and test the KV handoff. |
| `router-start` | Start the routers and HAProxy. |

`model` runs only when `fetch` is set. `cache-capture` and `transfer-measure` run only on backends that support them. For details, see [Deployment stages](../reference/stages.md).

You can interrupt `run` without stopping the deployment, because the controller continues in the cluster. `run` stops waiting after 24 hours unless you set `--timeout`. It saves the run record and the output of each stage in `.narwhal/runs/<namespace>`.

If a stage fails, the fleet reports `Stalled`, and `run` prints the failed stage, the cause and the location of its output. Fix the cause and run the command again to resume from that stage. See [Kubernetes fleets](../troubleshooting/kubernetes.md) for common failures and [Rerunning a deployment](rerun.md) for the effect of configuration changes.

!!! note

    If another tool manages fields in the fleet's `spec`, such as `kubectl apply` or a GitOps controller, `run` does not apply the fleet file and only reports progress. Make changes with that tool.

### Check the fleet

```bash
narwhal deploy status --target kubernetes --fleet narwhal-fleet.yaml
```

For a running fleet, the first line ends in `serving`. The output also lists the state of each stage and whether each pod is still running.

You can also check the resource with `kubectl`:

```bash
kubectl get narwhalfleet fleet --namespace narwhal
```

For the columns and conditions, see [NarwhalFleet status](../reference/configuration/status.md).

### Send a request

Clients connect to the Service `haproxy` on port 8000. Forward a local port to it:

```bash
kubectl port-forward --address 127.0.0.1 --namespace narwhal svc/haproxy 18000:8000
```

In a second terminal, check that the fleet is ready:

```bash
curl -fsS http://127.0.0.1:18000/ready
```

Send a chat completion with the value of `spec.engines.model.name` as the model:

```bash
curl http://127.0.0.1:18000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model": "served-model", "messages": [{"role": "user", "content": "Hello"}]}'
```

HAProxy accepts HTTP/1.0 and HTTP/1.1 only. Connections that start with the HTTP/2 preface receive `HTTP/1.1 405 Method Not Allowed`.

HAProxy forwards `POST /v1/completions`, `POST /v1/chat/completions`, `GET /v1/models`, `GET /health`, `GET /ready` and `GET /narwhal/targets`, which requires the control token. Other requests receive HTTP 404. For the request format, see [Completion routes](../reference/http-api/completions.md).

To expose the fleet outside the cluster, see [Serving through a gateway](gateway.md).

## Remove the fleet

### Stop the fleet

```bash
narwhal deploy down --target kubernetes --fleet narwhal-fleet.yaml
```

`down` stops the routers, HAProxy, the engines and all Jobs, and keeps the volumes. It waits up to 900 seconds for the fleet to stop. To start the fleet again, run `narwhal deploy run --target kubernetes`.

### Delete the fleet

!!! warning

    `down --delete` deletes the NarwhalFleet after it stops. Kubernetes then deletes every object that the fleet owns, including the generated Secrets.

```bash
narwhal deploy down --target kubernetes --fleet narwhal-fleet.yaml --delete
```

The controller's state claim and the model volume are kept. To remove the controller, see [Uninstall the chart](helm-chart.md#uninstall-the-chart).
