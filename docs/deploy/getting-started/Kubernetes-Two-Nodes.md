---
description: Deploy a first Narwhal fleet on two or more Kubernetes GPU nodes that send KV over RDMA, from the reference layout.
---

# Two or more Kubernetes nodes

This page deploys engine pods on two or more GPU nodes, sending KV between nodes over RDMA, and a router pair on two different nodes behind HAProxy. [Deploying on Kubernetes](../Kubernetes.md) covers each stage, and the [NarwhalFleet reference](../NarwhalFleet.md) lists every field.

The cluster admin provides the nodes, with a GPU device plugin and an RDMA device plugin on each, a default StorageClass that offers ReadWriteMany, a PersistentVolumeClaim for the checkpoint, a network plugin that enforces NetworkPolicy and the images, each pinned by digest. On each node the RDMA resource must hold only the HCA the engines send KV through, and the engine pods and the fabric Jobs must be able to hold it at once: [An RDMA resource from the generic device plugin](../Kubernetes.md#an-rdma-resource-from-the-generic-device-plugin) gives a plugin configuration that does this, and [Cluster requirements](../Kubernetes.md#cluster-requirements) the rest.

With two engines on a node, as `discover` derives for nodes with two GPUs or more, each node also needs readable HCA port counters: `cat /sys/class/infiniband/<hca>/ports/<port>/counters/port_xmit_data` must print a number on the node. Those engines reach each other only through the HCA, and preflight reads the counter to check that their KV crossed it. A node that runs as a container on a shared kernel lists its HCAs without counters. `discover` refuses such a fleet and names the port, so on those nodes [send KV over `ucx_tcp`](#sending-kv-over-ucx_tcp), or [run one engine on each node](#running-one-engine-on-each-node). The workstation needs `kubectl`, `helm`, cosign v3 and the `narwhal-inference` package:

```bash
python3 -m venv .venv && . .venv/bin/activate
python -m pip install 'narwhal-inference==<version>'
```

## Writing the fleet

This page assumes a fresh namespace: after [One Kubernetes node](Kubernetes-One-Node.md), delete that fleet and its namespace first, as [Stopping and deleting the fleet](Kubernetes-One-Node.md#stopping-and-deleting-the-fleet) shows, and give the later commands another `--run`, such as `runs/deploy/two-nodes`, since the run directory holds the first fleet's record.

A Kubernetes fleet needs no `init`. Start from the reference layout [`deploy/layouts/kubernetes-two-nodes`](https://github.com/athrael-soju/Narwhal/tree/main/deploy/layouts/kubernetes-two-nodes): its `fleet.yaml` holds only the inputs the controller cannot default or derive, each `CHANGE-ME` under a `Set:` comment. Copy the fleet to `config/helm/fleet.yaml`:

```bash
mkdir -p config/helm
curl -fsSL -o config/helm/fleet.yaml \
  https://raw.githubusercontent.com/athrael-soju/Narwhal/main/deploy/layouts/kubernetes-two-nodes/fleet.yaml
```

`discover` derives the engines from every Ready, schedulable node that offers the GPU resource, as [Engine topology](../../configuration/04-Deployment-Inputs.md#engine-topology) describes. `engines.nodeCount` takes the first nodes by name instead, and `engines.nodeSelector` only the nodes that carry its labels. Each node runs the fewest engines that keep two through the loss of any one node, where every node has a GPU for each: on two nodes with two GPUs each, four engines, two on each node. The routers need one prefill and one decode engine, so the fleet serves while two engines remain, as [Node loss](../Kubernetes.md#node-loss) describes. `discover` derives `ucx_rdma` from the interface probes when every node has an ACTIVE HCA port, with each engine's HCA port, verbs device, GID index, RoCE mode and fabric interface.

The first `discover` reads the checkpoint's tree digest on every node, refuses nodes that hold different trees, and pins the one they share: `status.model.treeSha256` reports it, and every later `discover` of the fleet refuses another tree. The controller generates the routers' control token and the engine API key in the Secrets `narwhal-router-token` and `narwhal-engine-key`, which the fleet owns, as on [one node](Kubernetes-One-Node.md#writing-the-fleet).

### Sending KV over ucx_tcp

To send KV over TCP instead, add the `spec.engines.launch` entry `NARWHAL_TRANSFER_TRANSPORT` with the value `ucx_tcp`, and delete `engines.resources.rdma`. Over TCP the first token of a long prompt waits for its KV, so run `plan --model` before you apply the fleet and follow its calibration advice. With a small model, two GPUs for each engine, a 2 s TTFT target, the `NARWHAL_CONTEXT_LENGTH` entry at 16,384 tokens and calibration lengths `[256, 8192, 16382]`, `plan` printed:

```text
Note: the first-token budget estimate first-token deadline 1.564s + prefill of 16382 tokens 0.196s + router overhead 0.050s = 1.810s fits slo.ttft_s 2.000s
```

Preflight measured 1.682 s on that fleet. With the context at 8,192 tokens and calibration lengths `[256, 4096, 8190]`, `plan` estimated 1.377 s.

### Running one engine on each node

Place the engines yourself with `spec.engines.nodes`, one entry naming each node, which overrides the derived layout. Each engine then takes an equal share of its node's GPUs, all of them here; a `NARWHAL_NODE_<n>_GPU_IDS` entry in `spec.engines.launch` sets fewer. The fleet then stops serving when either node is lost, and `plan` notes it.

## Setting the placeholders

Each value the controller cannot default holds `CHANGE-ME`, with a `Set:` comment above it. The fabric interface, HCA port, GID index and RoCE mode are no placeholders: `discover` derives them, and a wrong one is overridden with `engines.nodes[].fabricInterface` and `rdma`, or the `NARWHAL_NODE_<n>_TRANSFER_NET_DEVICES` and `NARWHAL_NODE_<n>_TRANSFER_DEVICES` entries of `engines.launch`, as [Fabric qualification inputs](../../configuration/04-Deployment-Inputs.md#fabric-qualification-inputs) shows how to read from sysfs on the node:

- `metadata.namespace`: the namespace the fleet runs in, `narwhal` below.
- `engines.image`: the engine image by registry digest. HAProxy and the fabric Jobs run the images the released chart names, unless `images.haproxy` or `images.host` names another.
- `engines.model.name`: the served model name.
- `engines.resources.gpu`: the extended resource the nodes' GPU device plugin offers, such as `nvidia.com/gpu`.
- To have the `model` stage fetch the checkpoint, add `engines.model.fetch` and `engines.model.treeSha256`, as [One Kubernetes node](Kubernetes-One-Node.md#setting-the-placeholders) describes. A private or gated source also needs `engines.model.fetch.tokenSecret`, a Secret that holds its token, as [Fetching the checkpoint into the model volume](../Kubernetes.md#fetching-the-checkpoint-into-the-model-volume) describes, and the claim must be writable by the controller's user, `controller.runAsUser`.
- `engines.modelVolume.persistentVolumeClaim.claimName`: the claim that serves the checkpoint.
- `engines.resources.rdma`: the RDMA resource every node offers, which must hold only the HCA the engines send KV through.
- `slo.ttftS` and `slo.tpotS`: the SLO targets, as [Setting production SLOs](../../measure/02-Targets-and-Freeze.md#setting-production-slos) describes.

On nodes whose default container runtime exposes no GPUs, also set `engines.resources.runtimeClassName` to the GPU RuntimeClass.

## Installing the chart

The released chart installs with no values file. It names every image by digest from its [release manifest](../Kubernetes.md#the-release-manifest): the Narwhal image, which the controller, the routers, the gate Jobs and the sidecars run, the narwhal-host image, HAProxy, Prometheus and Grafana. It takes the state volume from the cluster's default StorageClass, runs Prometheus and Grafana, and has the controller generate Grafana's admin login. Check the images' and the chart's signatures first, as [Verifying a release](../Kubernetes.md#verifying-a-release) shows. A cluster that cannot reach `ghcr.io` runs [images you build yourself](../Kubernetes.md#building-the-image-yourself). Create the namespace, then install the chart:

```bash
kubectl create namespace narwhal
kubectl label namespace narwhal pod-security.kubernetes.io/enforce=privileged
helm install narwhal oci://ghcr.io/athrael-soju/charts/narwhal --version <version> \
  --namespace narwhal
```

The namespace label is needed only where the cluster enforces the Pod Security `baseline` level by default. Helm installs the `NarwhalFleet` CRD with the chart, or leaves it as it is when another namespace's release installed it; [Upgrading the chart and its CRD](../Kubernetes.md#upgrading-the-chart-and-its-crd) applies a newer one.

Add a setting only where the site differs from the defaults:

- where the nodes' default container runtime exposes no GPUs, `--set 'runtimeClassNames={<GPU RuntimeClass>}'`;
- where the default StorageClass offers no ReadWriteMany, or the cluster has none, `--set state.storageClassName=<ReadWriteMany storage class>`;
- for a checkpoint in a directory on the node, `--set 'modelVolumeSources={persistentVolumeClaim,hostPath}' --set 'modelHostPathPrefixes={<directory>}'`.

## Checking the fleet with plan

```bash
narwhal deploy plan --target kubernetes --run runs/deploy/first-deploy --fleet config/helm/fleet.yaml \
  --model models/<model>
```

`plan` names each field that still holds `CHANGE-ME`, then each field the controller would refuse, and exits 2. It then estimates from the model's configuration whether the first-token budget can fit `slo.ttftS`, and exits 1 when it cannot, as [Estimating the budget before the run](../06-Profile-and-Preflight.md#estimating-the-budget-before-the-run) describes. Otherwise it dry-runs the apply on the API server, prints each stage and why it would run, and prints a note for each node whose loss would leave fewer than two engines.

## Applying and following the fleet

```bash
kubectl apply --server-side --namespace narwhal -f config/helm/fleet.yaml
kubectl wait --namespace narwhal --for=condition=Ready narwhalfleet/fleet --timeout=4h
```

`kubectl wait` returns once the fleet is `Ready` for the spec you applied, which is when `router-start` passes. `fabric-edge` measures each direction between the nodes over the RDMA resource. A topology spread constraint keeps the two router pods on different nodes. `kubectl describe narwhalfleet fleet --namespace narwhal` shows a stall, with the stage and its failure, and [Recovery](../Kubernetes.md#recovery) says what clears it.

Reach Grafana, Prometheus and the fleet with the forwards and the dashboard link of [One Kubernetes node](Kubernetes-One-Node.md#applying-and-following-the-fleet), and stop or delete the fleet as [that page](Kubernetes-One-Node.md#stopping-and-deleting-the-fleet) shows.
