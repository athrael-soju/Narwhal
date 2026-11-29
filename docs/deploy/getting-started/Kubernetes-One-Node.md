---
description: Deploy a first Narwhal fleet on one Kubernetes GPU node, starting from narwhal deploy init.
---

# One Kubernetes node

This page deploys two engine pods on one GPU node, each with its own GPUs and ports, sending KV to each other over TCP, and a router pair on the same node behind HAProxy. [Deploying on Kubernetes](../Kubernetes.md) covers each stage, and the [NarwhalFleet reference](../NarwhalFleet.md) lists every field.

The cluster admin provides the node, with a GPU device plugin that offers at least two GPUs, a ReadWriteMany storage class, a PersistentVolumeClaim for the checkpoint, a network plugin that enforces NetworkPolicy and the images, each pinned by digest. [Cluster requirements](../Kubernetes.md#cluster-requirements) gives the details. One node needs no RDMA device plugin. The workstation needs `kubectl`, `helm`, cosign v3 and the `narwhal-inference` package:

```bash
python3 -m venv .venv && . .venv/bin/activate
python -m pip install 'narwhal-inference==<version>'
```

## Writing the fleet with init

Copy the model's `config.json` to the workstation, or point `--model` at a directory that holds it, then run `init`. To have the `model` stage fetch the checkpoint into the claim instead of staging it by hand, give `--model` its source, `hf://<owner>/<name>` or `s3://<bucket>/<prefix>`; `init` then writes `spec.engines.model.fetch` and reads no configuration, so give `plan` a local copy of `config.json`.

```bash
mkdir -p config/helm
narwhal deploy init --target kubernetes --model models/<model> --engine-key \
  --namespace narwhal --out config/helm/fleet.yaml
```

On a cluster with other GPU nodes, add `--hosts <node>`, which `init` writes as `engines.nodes`. Without it, `discover` derives the engines from every Ready, schedulable GPU node, as in the [two-node layout](Kubernetes-Two-Nodes.md).

`init` reads the cluster's Node objects with `kubectl get nodes`, and changes nothing in the cluster. It writes no engine topology: `discover` derives it on every run, as [Engine topology](../../configuration/04-Deployment-Inputs.md#engine-topology) describes. On a node with two GPUs that gives two engines on the node, one GPU each, each with its own default ports, since engine pods run on the node's host network, and `ucx_tcp` between them. `init` prints that topology, sets the context to the model's or 8,192 tokens, whichever is shorter, and the calibration lengths to fit it, `[256, 4096, 8190]` at 8,192. It prints each value with its source, and each placeholder it left.

The context stops at 8,192 because over `ucx_tcp` the first token of a long prompt waits for its KV to cross TCP. For a small model with one GPU for each engine and a 2 s TTFT target, `plan --model` estimates 1.442 s at 8,190 tokens. At 16,382 tokens it warns:

```text
narwhal: deploy plan: warning: the first-token budget may not fit slo.ttft_s 2.000s: the estimate first-token deadline 1.564s + prefill of 16382 tokens 0.392s + router overhead 0.050s = 2.006s is within its 25% margin of it. The longest calibration length the estimate fits is 16310; end spec.calibration.inputTokens there, or raise spec.slo.ttftS
```

With two GPUs for each engine, on a node with four, the same model fits: `plan` estimated 1.810 s and preflight measured 1.554 s. To serve a longer context over TCP, raise the `spec.engines.launch` entry `NARWHAL_CONTEXT_LENGTH` and the longest of `spec.calibration.inputTokens` together and run `plan --model` before you apply the fleet.

`init` also writes `config/helm/fleet-secrets.yaml` at mode 0600: a Secret `router-token-v1` with a new control token and, with `--engine-key`, a Secret `engine-key-v1` with a new engine API key, which the fleet names. It prints neither. Without `--engine-key` the engines run without an API key.

To read the whole file before you run `init`, or to write it by hand, start from the reference layout [`deploy/layouts/kubernetes-one-node`](https://github.com/athrael-soju/Narwhal/tree/main/deploy/layouts/kubernetes-one-node). Its `fleet.yaml` is the file `init --engine-key` writes for a node with two GPUs, with each value that names your site, such as the node's name, its GPU resource and the namespace, left as `CHANGE-ME`, and its `values.yaml` holds the chart values of [Installing the charts](#installing-the-charts). Copy the fleet to `config/helm/fleet.yaml`, and create the Secrets it names yourself: `router-token-v1` with key `token` and `engine-key-v1` with key `key`, each holding 32 random bytes in hex.

## Setting the placeholders

Each value `init` could not derive holds `CHANGE-ME`, with a `Set:` comment above it. On one node they are:

- `images.haproxy`, `images.fabric` and `engines.image`: the HAProxy image, an image with perftest's `ib_write_bw` and iproute2's `ip`, and the engine image, each by registry digest. The fabric probe Jobs of `discover` run `ip` from the fabric image. The router pair is tested with HAProxy 3.4.
- `engines.model.treeSha256`: the checkpoint's digest, which the `model` stage also checks a fetched tree against, computed on a node that sees it, as [Staging and identifying the checkpoint](../01-Discover.md#staging-and-identifying-the-checkpoint) shows for a host.
- With a fetched model, `engines.model.fetch.revision`, the full commit hash of a `hf://` source. A private or gated source also needs `engines.model.fetch.tokenSecret`, a Secret that holds its token, as [Fetching the checkpoint into the model volume](../Kubernetes.md#fetching-the-checkpoint-into-the-model-volume) describes, and the claim must be writable by the controller's user, `controller.runAsUser`.
- `engines.modelVolume.persistentVolumeClaim.claimName`: the claim that serves the checkpoint. To serve it from a directory on the node instead, replace `persistentVolumeClaim` with `hostPath`, and set the narwhal chart's `modelVolumeSources: [hostPath]` and `modelHostPathPrefixes` to a list with a directory that holds it, such as `[/models]`. An `nfs` volume takes `modelNfsServers` and `modelNfsPathPrefixes`, and a `csi` volume `modelCsiDrivers`, the same way, as the [chart's README](https://github.com/athrael-soju/Narwhal/tree/main/deploy/helm/narwhal) describes.
- `slo.ttftS` and `slo.tpotS`: the SLO targets, as [Setting production SLOs](../../measure/02-Targets-and-Freeze.md#setting-production-slos) describes.

On a node whose default container runtime exposes no GPUs, also set `engines.resources.runtimeClassName` to the GPU RuntimeClass.

## Installing the charts

Write the narwhal chart's values to `config/helm/controller.yaml`, without a `fleet`, so the controller waits for the fleet you apply:

```yaml
runtimeClassNames: ["<GPU RuntimeClass>"]
state:
  storageClassName: <ReadWriteMany storage class>
  size: 200Gi
monitoring:
  enabled: true
  prometheus:
    image: <registry>/prometheus@sha256:<digest>
  grafana:
    image: <registry>/grafana@sha256:<digest>
    admin:
      secretName: grafana-admin
      userKey: user
      passwordKey: password
```

The released chart sets `images.narwhal` to the release's Narwhal image by digest; the controller, the routers, the gate Jobs and the sidecars run it. Check the image's and both charts' signatures first, as [Verifying a release](../Kubernetes.md#verifying-a-release) shows. A cluster that cannot reach `ghcr.io` runs [an image you build yourself](../Kubernetes.md#building-the-image-yourself). Leave out `runtimeClassNames` where the default runtime exposes the GPUs. Then create the namespace, the Secrets and the dashboard, and install both charts:

```bash
kubectl create namespace narwhal
kubectl label namespace narwhal pod-security.kubernetes.io/enforce=privileged
kubectl apply --namespace narwhal -f config/helm/fleet-secrets.yaml
kubectl create secret generic grafana-admin --namespace narwhal --from-literal=user=admin \
  --from-literal=password="$(python -c 'import secrets; print(secrets.token_urlsafe(24))')"
python -m narwhal.observability.stack.chart_dashboard config/helm/dashboard.json
helm install narwhal-crds oci://ghcr.io/athrael-soju/charts/narwhal-crds --version <version> \
  --namespace narwhal-system --create-namespace
helm install narwhal oci://ghcr.io/athrael-soju/charts/narwhal --version <version> \
  --namespace narwhal --values config/helm/controller.yaml \
  --set-file monitoring.grafana.dashboard=config/helm/dashboard.json
```

The namespace label is needed only where the cluster enforces the Pod Security `baseline` level by default. The CRD chart's release record goes in a namespace of its own, `narwhal-system` here, so it outlives the fleet's.

## Checking the fleet with plan

```bash
narwhal deploy plan --target kubernetes --run runs/deploy/first-deploy --fleet config/helm/fleet.yaml \
  --model models/<model>
```

`plan` names each field that still holds `CHANGE-ME`, then each field the controller would refuse, and exits 2. It then estimates from the model's configuration whether the first-token budget can fit `slo.ttftS`, and exits 1 naming the longest calibration length that would when it cannot, as [Estimating the budget before the run](../06-Profile-and-Preflight.md#estimating-the-budget-before-the-run) describes. Otherwise it dry-runs the apply on the API server and prints each stage and why it would run. It needs a kubeconfig that may apply the fleet, such as the workstation identity of [`narwhal deploy`](../../cli/Deploy.md#on-a-kubernetes-cluster).

## Applying and following the fleet

```bash
kubectl apply --server-side --namespace narwhal -f config/helm/fleet.yaml
kubectl get narwhalfleet --namespace narwhal --watch
```

`STAGE` names the stage that runs, and `READY` turns `True` and `SERVING` `true` once `router-start` passes. The first pass takes as long as hashing the checkpoint, starting the engines, profiling and calibrating. `kubectl describe narwhalfleet fleet --namespace narwhal` shows whether the fleet is `Stalled`, with the stage and its failure, and [Recovery](../Kubernetes.md#recovery) says what clears a stall. If the `slo` gate fails, [When the first-token budget fails](../06-Profile-and-Preflight.md#when-the-first-token-budget-fails) says what to change. Editing the file and applying it again clears the stall, and a changed context reruns the fleet from `discover`.

Reach Grafana, Prometheus and the fleet from the workstation, each in its own terminal, with a kubeconfig that may get services and create `pods/portforward` in the namespace:

```bash
kubectl port-forward --address 127.0.0.1 --namespace narwhal svc/grafana 13000:3000
kubectl port-forward --address 127.0.0.1 --namespace narwhal svc/prometheus 19090:9090
kubectl port-forward --address 127.0.0.1 --namespace narwhal svc/haproxy 18000:8000
```

Without `--address 127.0.0.1`, a forward whose local port is taken may bind only `[::1]`, and `http://127.0.0.1:<port>` then reaches another service. Open `http://127.0.0.1:13000/d/narwhal-router/narwhal-orchestrator`, sign in with the login in `grafana-admin`, and send completions to `http://127.0.0.1:18000/v1/completions`. With the fleet applied outside the chart, Prometheus scrapes no attestation sidecar, so the **Supervisor restarts** panel stays empty.

## Stopping and deleting the fleet

Set `spec.stopped: true` in the file and apply it again to stop the fleet and keep its volumes; set it back to `false` to start it. `kubectl delete narwhalfleet fleet --namespace narwhal` deletes the fleet, and the garbage collector deletes the engines, the routers, HAProxy and the Jobs. A fleet you apply again under the name starts a new run directory. To copy the old fleet's profiles and calibration into it, set `spec.reuseFrom` to the old fleet's UID from `status.previousRuns`, as [Reusing an earlier fleet's evidence](../Kubernetes.md#reusing-an-earlier-fleets-evidence) describes. Once the namespace runs no fleet, delete the namespace, then the admission policy and its binding:

```bash
helm uninstall narwhal --namespace narwhal
kubectl delete namespace narwhal
kubectl delete validatingadmissionpolicybinding narwhal-narwhal
kubectl delete validatingadmissionpolicy narwhal-narwhal
```
