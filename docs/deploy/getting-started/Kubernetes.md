---
description: Deploy a Narwhal fleet on the GPU nodes of a Kubernetes cluster from the reference layout, with the narwhal chart and one NarwhalFleet.
---

# Kubernetes

This page deploys engine pods on every Ready, schedulable GPU node of a cluster, with a router pair behind HAProxy. The steps are the same for one node or several. [Deploying on Kubernetes](../Kubernetes.md) covers each stage, and the [NarwhalFleet reference](../NarwhalFleet.md) lists every field.

The cluster admin provides these:

- a GPU device plugin on the nodes
- a default StorageClass that offers ReadWriteMany
- a PersistentVolumeClaim for the checkpoint
- a network plugin that enforces NetworkPolicy
- the images, each pinned by digest

To send KV between nodes over RDMA, each node also needs an RDMA device plugin, as [Sending KV over RDMA](#sending-kv-over-rdma) describes. [Cluster requirements](../Kubernetes.md#cluster-requirements) gives the details. The workstation needs `kubectl`, `helm`, cosign v3 and the `narwhal-inference` package:

```bash
python3 -m venv .venv && . .venv/bin/activate
python -m pip install 'narwhal-inference==<version>'
```

## Writing the fleet

A Kubernetes fleet needs no `init`. Start from the reference layout [`deploy/layouts/kubernetes`](https://github.com/athrael-soju/Narwhal/tree/main/deploy/layouts/kubernetes): its `fleet.yaml` holds only the inputs the controller cannot default or derive. Each has an example value under a `Set:` comment. Copy the file to `narwhal-fleet.yaml`, which `narwhal deploy plan` reads by default:

```bash
curl -fsSL -o narwhal-fleet.yaml \
  https://raw.githubusercontent.com/athrael-soju/Narwhal/main/deploy/layouts/kubernetes/fleet.yaml
```

Set each value under a `Set:` comment to your cluster's:

- `metadata.namespace`: the namespace the fleet runs in, `narwhal` below.
- `engines.model.name`: the served model name.
- `engines.modelVolume.persistentVolumeClaim.claimName`: the claim that serves the checkpoint. To serve it from a directory on the node, replace `persistentVolumeClaim` with `hostPath`. Then set the narwhal chart's `modelVolumeSources: [hostPath]`, and set `modelHostPathPrefixes` to a list with the directory that holds the checkpoint, such as `[/models]`. An `nfs` volume takes `modelNfsServers` and `modelNfsPathPrefixes` in the same way. A `csi` volume takes `modelCsiDrivers`. The [chart's README](https://github.com/athrael-soju/Narwhal/tree/main/deploy/helm/narwhal) describes them.

To have the `model` stage fetch the checkpoint into the claim, add `engines.model.fetch`. Set its `source` to `hf://<owner>/<name>` or `s3://<bucket>/<prefix>`. For a `hf://` source, set `revision` to the full commit hash. A fetched model also needs `engines.model.treeSha256`. The `model` stage checks the fetched tree against it.

A private or gated source needs `engines.model.fetch.tokenSecret`, a Secret that holds its token. [Fetching the checkpoint into the model volume](../Kubernetes.md#fetching-the-checkpoint-into-the-model-volume) describes it. The controller's user, `controller.runAsUser`, must be able to write to the claim.

On nodes whose default container runtime exposes no GPUs, also set `engines.resources.runtimeClassName` to the GPU RuntimeClass.

The controller works out the rest:

- `access` takes the GPU resource the nodes' device plugin offers, such as `nvidia.com/gpu`. On nodes that offer more than one, set `engines.resources.gpu` to the one the engines request.
- `discover` derives the engines from every Ready, schedulable node that offers the GPU resource, as [Engine topology](../../configuration/04-Deployment-Inputs.md#engine-topology) describes. Each node runs the fewest engines that keep two engines after the loss of any one node, with one GPU for each engine. Two nodes with two GPUs each run four engines, two on each node. One node with two GPUs runs two engines, one GPU each. Engine pods use the node's host network, so each engine on a node takes its own default ports. To use fewer nodes, set `engines.nodeCount`, which takes the first nodes by name, or `engines.nodeSelector`, which takes only the nodes that carry its labels. A cordoned node counts as not schedulable. So does a node with a taint that the engine pods do not tolerate. [Choosing the engine nodes](../Kubernetes.md#choosing-the-engine-nodes) describes this.
- The engines send KV over `ucx_tcp`, unless the fleet names an RDMA resource (see below).
- The first `discover` reads the checkpoint's tree digest on every node. It refuses nodes that hold different trees and, once it passes, pins the tree they share. `status.model.treeSha256` reports it. Every later `discover` of the fleet refuses another tree. To choose the tree before the first `discover`, set `engines.model.treeSha256`, computed as [Staging and identifying the checkpoint](../01-Discover.md#staging-and-identifying-the-checkpoint) shows for a host.
- The controller generates the routers' control token and the engine API key, each 32 random bytes in hex. It stores them in the Secrets `narwhal-router-token` and `narwhal-engine-key`. The fleet owns both Secrets. Deleting the fleet deletes them. To rotate either, create a Secret of your own and name it in `controlTokenSecret` or `engines.apiKeySecret`.
- The engines run the release's tested engine image for the backend. HAProxy and the fabric Jobs run the images that the released chart names. `engines.image`, `images.haproxy` and `images.host` override these images.
- `fleet-limits` derives the SLO targets from the measured fleet, as [Deriving the targets](../06-Profile-and-Preflight.md#deriving-the-targets) describes. Set `slo.ttftS` and `slo.tpotS` before a load test or production traffic, as [Setting production SLOs](../../measure/02-Targets-and-Freeze.md#setting-production-slos) describes.

### Sending KV over RDMA

Set `engines.resources.rdma` to the RDMA resource that every engine node offers. On each node, the resource must hold only the HCA that the engines send KV through. The engine pods and the fabric Jobs must be able to hold it at the same time. [An RDMA resource from the generic device plugin](../Kubernetes.md#an-rdma-resource-from-the-generic-device-plugin) gives a plugin configuration that does this.

`discover` derives `ucx_rdma` when every node has an ACTIVE HCA port whose verbs device the resource gives. It reads the interface probes, which hold the resource as the engine pods do. For each engine it derives the HCA port, verbs device, GID index, RoCE mode and fabric interface. To override a wrong value, set `engines.nodes[].fabricInterface` and `rdma`, or the `NARWHAL_NODE_<n>_TRANSFER_NET_DEVICES` and `NARWHAL_NODE_<n>_TRANSFER_DEVICES` entries of `engines.launch`. [Fabric qualification inputs](../../configuration/04-Deployment-Inputs.md#fabric-qualification-inputs) shows how to read the values from sysfs on the node.

Two engines on one node reach each other only through the HCA. Preflight reads the HCA port counter to check that their KV crossed it. On the node, `cat /sys/class/infiniband/<hca>/ports/<port>/counters/port_xmit_data` must print a number.

A node that runs as a container on a shared kernel lists its HCAs without counters. `discover` refuses such a fleet and names the port. On those nodes, delete `engines.resources.rdma` to send KV over `ucx_tcp`, or place one engine on each node (see below).

### Placing the engines yourself

`spec.engines.nodes`, with one entry that names each node, overrides the derived layout. Each engine takes `spec.engines.gpusPerEngine` GPUs, or without that field an equal share of its node's GPUs. A `NARWHAL_NODE_<n>_GPU_IDS` entry in `spec.engines.launch` sets fewer. `plan` notes each node whose loss would leave fewer than two engines.

### Long prompts over TCP

Over `ucx_tcp` the first token of a long prompt waits for its KV to cross TCP. For a small model with one GPU for each engine and a 2 s TTFT target, `plan --model` estimates 1.442 s at 8,190 tokens. At 16,382 tokens it warns:

```text
narwhal: deploy plan: warning: the first-token budget may not fit slo.ttft_s 2.000s: the estimate first-token deadline 1.564s + prefill of 16382 tokens 0.392s + router overhead 0.050s = 2.006s is within its 25% margin of it. The longest calibration length the estimate fits is 16310; end spec.calibration.inputTokens there, or raise spec.slo.ttftS
```

With two GPUs for each engine the same model fits: `plan` estimated 1.810 s and preflight measured 1.554 s. To serve a longer context over TCP, set the `spec.engines.launch` entry `NARWHAL_CONTEXT_LENGTH` and the longest of `spec.calibration.inputTokens` together, and run `plan --model` before you apply the fleet.

## Installing the chart

The released chart installs with no values file. It names every image by digest, from its [release manifest](../Kubernetes.md#the-release-manifest). These are the Narwhal image, the narwhal-host image, HAProxy, Prometheus and Grafana. The controller, the routers, the gate Jobs and the sidecars run the Narwhal image. It takes the state volume from the cluster's default StorageClass and runs Prometheus and Grafana. The controller generates Grafana's admin login.

Check the signatures of the images and the chart first, as [Verifying a release](../Kubernetes.md#verifying-a-release) shows. A cluster that cannot reach `ghcr.io` runs [images you build yourself](../Kubernetes.md#building-the-image-yourself). Create the namespace, then install the chart:

```bash
kubectl create namespace narwhal
kubectl label namespace narwhal pod-security.kubernetes.io/enforce=privileged
helm install narwhal oci://ghcr.io/athrael-soju/charts/narwhal --version <version> \
  --namespace narwhal
```

Add the namespace label only where the cluster enforces the Pod Security `baseline` level by default. Helm installs the `NarwhalFleet` CRD with the chart. If a release in another namespace installed the CRD, Helm leaves it unchanged. [Upgrading the chart and its CRD](../Kubernetes.md#upgrading-the-chart-and-its-crd) applies a newer CRD.

Add a setting only where the site differs from the defaults:

- Where the nodes' default container runtime exposes no GPUs: `--set 'runtimeClassNames={<GPU RuntimeClass>}'`.
- Where the default StorageClass offers no ReadWriteMany, or the cluster has none: `--set state.storageClassName=<ReadWriteMany storage class>`.
- For a checkpoint in a directory on the node: `--set 'modelVolumeSources={persistentVolumeClaim,hostPath}' --set 'modelHostPathPrefixes={<directory>}'`.

## Checking the fleet with plan

```bash
narwhal deploy plan --target kubernetes --model models/<model>
```

`plan` reads `narwhal-fleet.yaml` and keeps its run in `.narwhal/runs/narwhal`, named after the fleet's namespace. It names each field the controller would refuse and exits 2.

Give `--model` a local copy of the model's `config.json`, or a directory that holds it. `plan` then estimates from the model's configuration whether the first-token budget can fit `slo.ttftS`. If it cannot, `plan` exits 1 and names the longest calibration length that fits. [Estimating the budget before the run](../06-Profile-and-Preflight.md#estimating-the-budget-before-the-run) describes the estimate.

Otherwise `plan` dry-runs the apply on the API server and prints each stage and why it would run. It needs a kubeconfig that may apply the fleet, such as the workstation identity of [`narwhal deploy`](../../cli/Deploy.md#on-a-kubernetes-cluster).

## Applying and following the fleet

```bash
kubectl apply --server-side --namespace narwhal -f narwhal-fleet.yaml
kubectl wait --namespace narwhal --for=condition=Ready narwhalfleet/fleet --timeout=4h
```

`kubectl wait` returns when the fleet is `Ready` for the spec you applied, which is when `router-start` passes. The first pass takes as long as hashing the checkpoint, starting the engines, profiling and calibrating. With RDMA, `fabric-edge` also measures each direction between the nodes. On a cluster with more than one node, a topology spread constraint keeps the two router pods on different nodes.

While the fleet starts, `kubectl get narwhalfleet --namespace narwhal` shows the running stage in `STAGE`. `kubectl describe narwhalfleet fleet --namespace narwhal` shows whether the fleet is `Stalled`, with the stage and its failure. [Recovery](../Kubernetes.md#recovery) says what clears a stall. If the `slo` gate fails, [When the first-token budget fails](../06-Profile-and-Preflight.md#when-the-first-token-budget-fails) says what to change. To clear a stall, edit the file and apply it again. A changed context reruns the fleet from `discover`.

To reach Grafana, Prometheus and the fleet from the workstation, use a kubeconfig that may read services and create `pods/portforward` in the namespace. Run each command in its own terminal:

```bash
kubectl port-forward --address 127.0.0.1 --namespace narwhal svc/grafana 13000:3000
kubectl port-forward --address 127.0.0.1 --namespace narwhal svc/prometheus 19090:9090
kubectl port-forward --address 127.0.0.1 --namespace narwhal svc/haproxy 18000:8000
```

Without `--address 127.0.0.1`, a forward may bind only `[::1]` when another process holds its local port. Then `http://127.0.0.1:<port>` reaches another service. Open `http://127.0.0.1:13000/d/narwhal-router/narwhal-orchestrator`, sign in as `admin` with the password that the controller generated. This command prints the password: `kubectl get secret grafana-admin --namespace narwhal -o jsonpath='{.data.password}' | base64 -d`. Send completions to `http://127.0.0.1:18000/v1/completions`.

## Stopping and deleting the fleet

To stop the fleet and keep its volumes, set `spec.stopped: true` in the file and apply it again. Set it back to `false` to start the fleet.

`kubectl delete narwhalfleet fleet --namespace narwhal` deletes the fleet. The garbage collector then deletes the engines, the routers, HAProxy and the Jobs. A fleet that you apply again under the same name starts a new run directory. To copy the old fleet's profiles and calibration into it, set `spec.reuseFrom` to the old fleet's UID from `status.previousRuns`, as [Reusing an earlier fleet's evidence](../Kubernetes.md#reusing-an-earlier-fleets-evidence) describes.

When the namespace runs no fleet, delete the namespace, then the admission policy and its binding:

```bash
helm uninstall narwhal --namespace narwhal
kubectl delete namespace narwhal
kubectl delete validatingadmissionpolicybinding narwhal-narwhal
kubectl delete validatingadmissionpolicy narwhal-narwhal
```
