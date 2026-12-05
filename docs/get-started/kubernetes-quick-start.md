---
description: Install the narwhal chart, deploy a first fleet from one NarwhalFleet resource and send a request.
type: guide
---

# Kubernetes quick start

Install the `narwhal` chart, stage a checkpoint, deploy a fleet from one NarwhalFleet resource and send a request through it. For secrets, a checkpoint source that the fleet fetches and the router settings, see [Deploying to Kubernetes](../deploy/kubernetes.md).

## What you supply

| Input | Used for |
| --- | --- |
| A checkpoint directory with `config.json` at its root | The model that every engine loads |
| Storage for a PersistentVolumeClaim that every engine node can mount | The model volume. The fleet file references the claim, and the engines read `config.json` at the root of its volume. |
| A served model name | `spec.engines.model.name` in the fleet file, and the `model` field of each request |

## Prerequisites

- Complete [Get started](index.md) on the workstation.
- Install `kubectl` and `helm` on the workstation, and select the cluster's kubectl context. The `narwhal deploy` commands call `kubectl`.
- Check the cluster against the requirements in [Helm chart installation](../deploy/helm-chart.md).

## Install the chart

Replace `<version>` with the Narwhal release that `narwhal --version` prints. This command installs the chart as the release `narwhal` in a new namespace `narwhal`:

```bash
helm install narwhal oci://ghcr.io/athrael-soju/charts/narwhal --version <version> \
  --namespace narwhal --create-namespace
```

## Stage the checkpoint

Create a PersistentVolumeClaim named `models` in the `narwhal` namespace, which the chart installation created, and copy the checkpoint into its volume with `config.json` at the root. By default, the chart allows only a PersistentVolumeClaim as the model volume.

The checkpoint must be in the volume before `narwhal deploy run`, because the `discover` stage reads it on every engine node. To have the fleet fetch the checkpoint instead, see [Stage the checkpoint](../deploy/kubernetes.md#stage-the-checkpoint).

## Write the fleet file

Save this resource as `narwhal-fleet.yaml`. Set `spec.engines.model.name` to the model name the fleet serves, and `claimName` to the claim with the checkpoint:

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

The API server applies the defaults of the NarwhalFleet schema, and the controller derives the other inputs. It places the engines on every Ready, schedulable node that offers the GPU resource, pins the tree digest of the checkpoint, derives the SLO targets and generates Secrets for the router token and the engine key. For every field, see [NarwhalFleet](../reference/configuration/narwhalfleet.md).

## Deploy the fleet

```bash
narwhal deploy run --target kubernetes
```

`run` applies `narwhal-fleet.yaml` with server-side apply and follows the controller until the fleet is ready. It keeps a copy of the run record in `.narwhal/runs/narwhal`. For a ready fleet, the last line is `The fleet is ready: every stage up to <stage> passed, engines <count>.`

When you interrupt `run`, the controller keeps running the fleet. Run the command again to follow it. When a stage fails, `run` prints the stage, a recovery link and the directory of its evidence. For the causes, see [Kubernetes fleets](../troubleshooting/kubernetes.md).

## Check the fleet

```bash
narwhal deploy status --target kubernetes --run .narwhal/runs/narwhal
```

`status` prints the state and evidence of each stage from the run record and checks whether each process that the run started still runs.

## Send a request

The Service `haproxy` forwards the completion routes to the router that controls the fleet. Forward port 18000 of the workstation to it in a second terminal:

```bash
kubectl port-forward --address 127.0.0.1 --namespace narwhal svc/haproxy 18000:8000
```

Ask the serving router whether it is ready:

```bash
curl -fsS http://127.0.0.1:18000/ready
```

The response of a ready fleet has `status` set to `ready`. Until the fleet is ready, `curl` exits with an error.

Send a chat completion with the model name from the fleet file:

```bash
curl http://127.0.0.1:18000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model": "served-model", "messages": [{"role": "user", "content": "What is the capital of France?"}], "max_tokens": 64}'
```

The router returns the completion as one JSON object. For the request and response fields, see [Completion routes](../reference/http-api/completions.md).

## Stop the fleet

```bash
narwhal deploy down --target kubernetes --run .narwhal/runs/narwhal
```

`down` stops the fleet through the controller and keeps its volumes. A later `narwhal deploy run --target kubernetes` starts the fleet again. To delete the NarwhalFleet after it stops, add `--delete`.
