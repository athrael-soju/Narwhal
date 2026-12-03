---
description: Install the narwhal chart, deploy a first fleet from one NarwhalFleet resource and send a request.
---

# Kubernetes quick start

This page installs the `narwhal` chart in a namespace, deploys a first fleet from one NarwhalFleet resource with `narwhal deploy run --target kubernetes` and sends one request through the fleet. For secrets, the checkpoint source and the router settings, see [Deploying to Kubernetes](../deploy/kubernetes.md).

## Prerequisites

- Complete [Installation](installation.md) on the workstation.
- Install `kubectl` and `helm` on the workstation, and select the context of the cluster. The `narwhal deploy` commands call `kubectl`.
- Check the cluster against the requirements in [Helm chart installation](../deploy/helm-chart.md). The chart needs Kubernetes 1.35 or later.

## Install the chart

Replace `<version>` with the Narwhal release that `narwhal --version` prints. This command installs the chart as the release `narwhal` in a new namespace `narwhal`:

```bash
helm install narwhal oci://ghcr.io/athrael-soju/charts/narwhal --version <version> \
  --namespace narwhal --create-namespace
```

The chart installs the NarwhalFleet CRD, the fleet controller, the state claim, and Prometheus and Grafana. With the default values, the state claim takes 200Gi from the default StorageClass of the cluster.

## Stage the checkpoint

Create a PersistentVolumeClaim in the `narwhal` namespace and copy the checkpoint to it. The fleet file in the next step names the claim `models`. For the layout of the model volume, see [Deploying to Kubernetes](../deploy/kubernetes.md).

## Write the fleet file

Save this resource as `narwhal-fleet.yaml`. Set `spec.engines.model.name` to the model name that the fleet serves, and `claimName` to the claim that holds the checkpoint:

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

The controller derives the rest. It places the engines on every Ready, schedulable node that offers the GPU resource, pins the tree digest of the checkpoint, derives the SLO targets and generates the Secrets of the router token and the engine key. For every field, see [NarwhalFleet](../reference/configuration/narwhalfleet.md).

## Deploy the fleet

```bash
narwhal deploy run --target kubernetes
```

`run` applies `narwhal-fleet.yaml` with a server-side apply and follows the controller until the fleet is ready. It keeps a copy of the run record in `.narwhal/runs/narwhal`. For a ready fleet, the last line is `The fleet is ready: every stage up to <stage> passed, engines <count>.`

When you interrupt `run`, the controller keeps running the fleet. Run the command again to follow it. When a stage fails, `run` prints the stage, a recovery link and the directory of its evidence. For the causes, see [Kubernetes fleets](../troubleshooting/kubernetes.md).

## Check the fleet

```bash
narwhal deploy status --target kubernetes
```

`status` prints the state and evidence of each stage from the run record and whether each process that the run started still runs.

## Send a request

The Service `haproxy` forwards the completion routes to the router that serves. Forward port 18000 of the workstation to it in a second terminal:

```bash
kubectl port-forward --address 127.0.0.1 --namespace narwhal svc/haproxy 18000:8000
```

Send a chat completion with the model name from the fleet file:

```bash
curl http://127.0.0.1:18000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model": "served-model", "messages": [{"role": "user", "content": "What is the capital of France?"}], "max_tokens": 64}'
```

The router returns the completion as one JSON object. For the request and response fields, see [Completion routes](../reference/http-api/completions.md).

## Stop the fleet

```bash
narwhal deploy down --target kubernetes
```

`down` stops the fleet through the controller and keeps its volumes. A later `narwhal deploy run --target kubernetes` starts the fleet again. To delete the NarwhalFleet after it stops, add `--delete`.
