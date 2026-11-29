---
description: Deploy a first Narwhal fleet on two or more Kubernetes GPU nodes that send KV over RDMA, starting from narwhal deploy init.
---

# Two or more Kubernetes nodes

This page deploys engine pods on two or more GPU nodes, sending KV between nodes over RDMA, and a router pair on two different nodes behind HAProxy. [Deploying on Kubernetes](../Kubernetes.md) covers each stage, and the [NarwhalFleet reference](../NarwhalFleet.md) lists every field.

The cluster admin provides the nodes, with a GPU device plugin and an RDMA device plugin on each, a ReadWriteMany storage class, a PersistentVolumeClaim for the checkpoint, a network plugin that enforces NetworkPolicy and the images, each pinned by digest. On each node the RDMA resource must hold only the HCA the engines send KV through, and the engine pods and the fabric Jobs must be able to hold it at once: [An RDMA resource from the generic device plugin](../Kubernetes.md#an-rdma-resource-from-the-generic-device-plugin) gives a plugin configuration that does this, and [Cluster requirements](../Kubernetes.md#cluster-requirements) the rest.

With two engines on a node, as `init` writes for nodes with two GPUs or more, each node also needs readable HCA port counters: `cat /sys/class/infiniband/<hca>/ports/<port>/counters/port_xmit_data` must print a number on the node. Those engines reach each other only through the HCA, and preflight reads the counter to check that their KV crossed it. A node that runs as a container on a shared kernel lists its HCAs without counters. `discover` refuses such a fleet and names the port, so on those nodes [send KV over `ucx_tcp`](#sending-kv-over-ucx_tcp), or [run one engine on each node](#running-one-engine-on-each-node). The workstation needs `kubectl`, `helm`, cosign v3 and the `narwhal-inference` package:

```bash
python3 -m venv .venv && . .venv/bin/activate
python -m pip install 'narwhal-inference==<version>'
```

## Writing the fleet with init

This page assumes a fresh checkout: after [One Kubernetes node](Kubernetes-One-Node.md), delete that fleet and its namespace first, as [Stopping and deleting the fleet](Kubernetes-One-Node.md#stopping-and-deleting-the-fleet) shows, then give `init` another `--out`, such as `config/helm/fleet-two-nodes.yaml`, and the later commands that file and its `-secrets` file and another `--run`, such as `runs/deploy/two-nodes`, since `init` never overwrites a file and the run directory holds the first fleet's record.

Copy the model's `config.json` to the workstation, or point `--model` at a directory that holds it, then run `init`. To have the `model` stage fetch the checkpoint into the claim instead of staging it by hand, give `--model` its source, `hf://<owner>/<name>` or `s3://<bucket>/<prefix>`; `init` then writes `spec.engines.model.fetch` and reads no configuration, so give `plan` a local copy of `config.json`.

```bash
mkdir -p config/helm
narwhal deploy init --target kubernetes --model models/<model> --engine-key \
  --namespace narwhal --out config/helm/fleet.yaml
```

`init` reads the cluster's Node objects with `kubectl get nodes`, and changes nothing in the cluster. It takes every Ready, schedulable node that offers a GPU resource, or the nodes `--hosts` names, and chooses the layout from them:

| Nodes | Engines | Through the loss of one node |
| --- | --- | --- |
| Two, each with two GPUs or more | Four, two on each node, each with half its node's GPUs and the second on its own ports | Serves |
| Two, either with one GPU | Two, one on each node | Stops serving; `init` and `plan` say so |
| Three or more | One on each node | Serves |

The routers need one prefill and one decode engine, so the fleet serves while two engines remain, as [Node loss](../Kubernetes.md#node-loss) describes. `init` sets `NARWHAL_TRANSFER_TRANSPORT` to `ucx_rdma`, `engines.resources.rdma` to the RDMA resource every node offers, the context to the model's or 16,384 tokens, whichever is shorter, and the calibration lengths to fit it, `[256, 8192, 16382]` at 16,384. It prints each value with its source, and each placeholder it left.

`init` also writes `config/helm/fleet-secrets.yaml` at mode 0600: a Secret `router-token-v1` with a new control token and, with `--engine-key`, a Secret `engine-key-v1` with a new engine API key, which the fleet names. It prints neither. Without `--engine-key` the engines run without an API key.

To read the whole file before you run `init`, or to write it by hand, start from the reference layout [`deploy/layouts/kubernetes-two-nodes`](https://github.com/athrael-soju/Narwhal/tree/main/deploy/layouts/kubernetes-two-nodes). Its `fleet.yaml` is the file `init --engine-key` writes for two nodes with two GPUs and an RDMA resource each: four engines, two on each node, so the fleet serves through the loss of either. Each value that names your site, such as the nodes' names, their GPU and RDMA resources and the namespace, is left as `CHANGE-ME`, and its `values.yaml` holds the chart values of [Installing the charts](#installing-the-charts). Copy the fleet to `config/helm/fleet.yaml`, and create the Secrets it names yourself: `router-token-v1` with key `token` and `engine-key-v1` with key `key`, each holding 32 random bytes in hex.

### Sending KV over ucx_tcp

Add `--transport ucx_tcp` to send KV over TCP instead. `init` then writes no RDMA resource, `rdma` blocks or transfer device entries, and caps the context at 8,192 tokens with calibration lengths `[256, 4096, 8190]`, as on [one node](Kubernetes-One-Node.md). To change a file `init` already wrote for RDMA, set `NARWHAL_TRANSFER_TRANSPORT` to `ucx_tcp` and delete `engines.resources.rdma`, each node's `rdma` block and the `NARWHAL_TRANSFER_NET_DEVICES` and `NARWHAL_TRANSFER_DEVICES` entries; then run `plan --model` and follow its calibration advice.

That file keeps the context at 16,384 tokens and the calibration lengths at `[256, 8192, 16382]`. Over TCP the first token of a long prompt waits for its KV, so run `plan --model` before you apply it. With a small model, two GPUs for each engine and a 2 s TTFT target, `plan` printed:

```text
Note: the first-token budget estimate first-token deadline 1.564s + prefill of 16382 tokens 0.196s + router overhead 0.050s = 1.810s fits slo.ttft_s 2.000s
```

Preflight measured 1.682 s on that fleet. At the 8,190 tokens `--transport ucx_tcp` writes, `plan` estimated 1.377 s.

### Running one engine on each node

`init` has no option for it, so edit the file it wrote for two nodes with two GPUs or more. Delete the third and fourth entries of `spec.engines.nodes`, which are the second engine on each node, and the `spec.engines.launch` entries `NARWHAL_NODE_3_GPU_IDS`, `NARWHAL_NODE_4_GPU_IDS` and any other `NARWHAL_NODE_3_` or `NARWHAL_NODE_4_` entry. Each remaining engine takes as many GPUs as its `NARWHAL_NODE_<n>_GPU_IDS` entry lists, so to give engines 1 and 2 every GPU of a node with two, set both entries to `0,1`. The fleet then stops serving when either node is lost, and `plan` notes it.

## Setting the placeholders

Each value `init` could not derive holds `CHANGE-ME`, with a `Set:` comment above it:

- `images.haproxy`, `images.fabric` and `engines.image`: the HAProxy image, an image with perftest's `ib_write_bw` and iproute2's `ip`, and the engine image, each by registry digest. The router pair is tested with HAProxy 3.0.
- `engines.model.treeSha256`: the checkpoint's digest, which the `model` stage also checks a fetched tree against, computed on a node that sees it, as [Staging and identifying the checkpoint](../01-Discover.md#staging-and-identifying-the-checkpoint) shows for a host.
- With a fetched model, `engines.model.fetch.revision`, the full commit hash of a `hf://` source. A private or gated source also needs `engines.model.fetch.tokenSecret`, a Secret that holds its token, as [Fetching the checkpoint into the model volume](../Kubernetes.md#fetching-the-checkpoint-into-the-model-volume) describes, and the claim must be writable by the controller's user, `controller.runAsUser`.
- `engines.modelVolume.persistentVolumeClaim.claimName`: the claim that serves the checkpoint.
- `engines.resources.rdma`, when the nodes offer no RDMA resource, or different ones.
- For each engine, `engines.nodes[].fabricInterface`, the node's interface that carries KV, and `engines.nodes[].rdma.gidIndex` and `rdma.roceMode`. [Fabric qualification inputs](../../configuration/04-Deployment-Inputs.md#fabric-qualification-inputs) shows how to read each from sysfs on the node.
- The `engines.launch` entries `NARWHAL_TRANSFER_NET_DEVICES` and `NARWHAL_TRANSFER_DEVICES`: the HCA and port the RDMA resource holds, such as `mlx5_0:1`, and its verbs device, such as `["/dev/infiniband/uverbs0"]`. Give an engine whose node names its HCA differently its own `NARWHAL_NODE_<n>_TRANSFER_NET_DEVICES` and `NARWHAL_NODE_<n>_TRANSFER_DEVICES` entries, such as `mlx5_4:1` and `["/dev/infiniband/uverbs4"]`.
- `slo.ttftS` and `slo.tpotS`: the SLO targets, as [Setting production SLOs](../../measure/02-Targets-and-Freeze.md#setting-production-slos) describes.

On nodes whose default container runtime exposes no GPUs, also set `engines.resources.runtimeClassName` to the GPU RuntimeClass.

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

The released chart sets `images.narwhal` to the release's Narwhal image by digest. Check the image's and both charts' signatures first, as [Verifying a release](../Kubernetes.md#verifying-a-release) shows. A cluster that cannot reach `ghcr.io` runs [an image you build yourself](../Kubernetes.md#building-the-image-yourself). Leave out `runtimeClassNames` where the default runtime exposes the GPUs. Then create the namespace, the Secrets and the dashboard, and install both charts:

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

Skip the `narwhal-crds` install when the CRD chart is already installed, as it is after [One Kubernetes node](Kubernetes-One-Node.md): deleting that fleet's namespace leaves its release in `narwhal-system`, and `helm install` refuses a release that exists. `helm list --namespace narwhal-system` shows it.

## Checking the fleet with plan

```bash
narwhal deploy plan --target kubernetes --run runs/deploy/first-deploy --fleet config/helm/fleet.yaml \
  --model models/<model>
```

`plan` names each field that still holds `CHANGE-ME`, then each field the controller would refuse, and exits 2. It then estimates from the model's configuration whether the first-token budget can fit `slo.ttftS`, and exits 1 when it cannot, as [Estimating the budget before the run](../06-Profile-and-Preflight.md#estimating-the-budget-before-the-run) describes. Otherwise it dry-runs the apply on the API server, prints each stage and why it would run, and prints a note for each node whose loss would leave fewer than two engines.

## Applying and following the fleet

```bash
kubectl apply --server-side --namespace narwhal -f config/helm/fleet.yaml
kubectl get narwhalfleet --namespace narwhal --watch
```

`READY` turns `True` and `SERVING` `true` once `router-start` passes. `fabric-edge` measures each direction between the nodes over the RDMA resource. A topology spread constraint keeps the two router pods on different nodes. `kubectl describe narwhalfleet fleet --namespace narwhal` shows a stall, with the stage and its failure, and [Recovery](../Kubernetes.md#recovery) says what clears it.

Reach Grafana, Prometheus and the fleet with the forwards and the dashboard link of [One Kubernetes node](Kubernetes-One-Node.md#applying-and-following-the-fleet), and stop or delete the fleet as [that page](Kubernetes-One-Node.md#stopping-and-deleting-the-fleet) shows.
