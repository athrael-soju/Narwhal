---
description: Cluster requirements, the install and upgrade commands, the model volume policy and the objects the narwhal chart installs.
type: guide
---

# Helm chart installation

Install the `narwhal` Helm chart in the namespace where you will create the NarwhalFleet resource. The chart runs the fleet controller there, and the controller builds the fleet in the same namespace. Each namespace has one release and one fleet, and runs nothing else.

To deploy a fleet after the installation, see [Deploying to Kubernetes](kubernetes.md). For every chart value, see [Helm chart values](../reference/configuration/helm-values.md).

## Requirements

| Requirement | Supported |
| --- | --- |
| Kubernetes | 1.35 or later |
| Workstation tools | `helm` and `kubectl`, with permission to create a CustomResourceDefinition, a ClusterRole and a ValidatingAdmissionPolicy |
| Namespace | One namespace for each release. The namespace runs nothing else. |
| Storage | A StorageClass that offers ReadWriteMany for the state claim. The claim requests 200Gi by default. |
| Shared storage ownership | The storage preserves the numeric user and group IDs that each client sets on a file. |
| GPU device plugin | On every engine node |
| Remote direct memory access (RDMA) device plugin | On every engine node, for a fleet whose engines use `ucx_rdma` |
| Network plugin | One that enforces NetworkPolicy |
| Pod Security | The `privileged` level in the namespace |

The engine pods run on the host network and add the `IPC_LOCK` capability, which the Pod Security `baseline` level refuses. The chart's admission policy enforces the `baseline` rules on every other pod of the namespace.

## Install the chart

### Verify the release

Each release publishes the chart to `oci://ghcr.io/narwhal-inference/charts/narwhal` at the version of the release. The image defaults of the published chart are the images of the release manifest, so the chart installs with no images in the values. To check the signatures of the chart and the images first, see [Verifying a release](release.md).

### Label the namespace

Skip this step unless the cluster enforces the Pod Security `baseline` level by default.

Create the namespace and set its Pod Security level to `privileged`:

```bash
kubectl create namespace narwhal
kubectl label namespace narwhal pod-security.kubernetes.io/enforce=privileged
```

### Choose the state storage

The controller keeps every run directory on the state claim. With no `state.storageClassName`, the default StorageClass of the cluster provisions the claim, and that class must offer ReadWriteMany. Otherwise, name a class that does with `--set state.storageClassName=<class>` in the install command.

The controller and the gate Jobs write to the root of the state volume as different users. The controller runs as `controller.runAsUser`, `10001` by default, and creates its run directories there. The kubelet creates the directory of each gate Job as `root` with the mode of the volume root, and several gates then write to it as user `10001`. The volume root must therefore be writable by every user, as the directories of a dynamic NFS provisioner are.

!!! warning

    Mode `0777` lets any user with directory access read and modify the run directories, which store each run's salt. Use a directory or NFS export dedicated to the state claim, isolated from other workloads, node users, and NFS clients.

For a `hostPath` volume or an NFS export that you create by hand, run `chmod 0777` on its root.

With a stricter mode, passes fail with `PermissionError: [Errno 13] Permission denied: '/narwhal-state/runs'`, or a gate Job fails with `cannot create /narwhal-keep/status: Permission denied`.

### Allow the model volume source

Skip this step when the engines read the checkpoint from a PersistentVolumeClaim, which is the only source that `modelVolumeSources` allows by default.

Each other source of `spec.engines.modelVolume` needs its name in `modelVolumeSources` and an entry in its allow-list. An empty allow-list disables the source.

| Source | Values to set |
| --- | --- |
| `hostPath` | A directory under a path in `modelHostPathPrefixes` |
| `nfs` | The server in `modelNfsServers` and a directory under a path in `modelNfsPathPrefixes` |
| `csi` | The driver in `modelCsiDrivers` |

The controller rejects a `hostPath` in a system, kubelet or container runtime directory of the node, regardless of the configured prefixes: `/proc`, `/sys`, `/dev`, `/run`, `/var/run`, `/etc`, `/boot`, `/root`, `/home`, `/host`, `/var/log`, `/var/snap`, `/opt/cni`, the `kubelet`, `etcd`, `containerd`, `docker`, `containers`, `cri-o`, `crio`, `rancher`, `k0s` and `cni` directories of `/var/lib`, and `/var`, `/var/lib` and `/opt` themselves. Keep the checkpoint in a directory such as `/srv/models`.

!!! warning

    The state claim stores the salt of every run. Do not list an NFS directory that is the export behind the state claim, contains it or lies within it, or a CSI driver that can reach its storage.

### Allow the GPU RuntimeClass

Skip this step when the default container runtime of the engine nodes exposes the GPUs.

A pod in the namespace may use only a RuntimeClass that `runtimeClassNames` lists. Add `--set-json 'runtimeClassNames=["<class>"]'` to the install command, with the class the fleet sets in `spec.engines.resources.runtimeClassName`.

### Run the installation

This command installs the release `narwhal` in the namespace `narwhal` with the default values:

```bash
helm install narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace narwhal --create-namespace
```

Helm installs the CustomResourceDefinition before the chart's templates.

### Verify the installation

Wait for the controller to become available:

```bash
kubectl rollout status deployment/narwhal-controller --namespace narwhal
```

The controller then waits for a NarwhalFleet named `fleet` in the namespace.

## What the chart installs

After the installation, the namespace and the cluster have these objects. The controller later builds the engines, the gate Jobs, the router pair and HAProxy from the NarwhalFleet and owns them.

- The NarwhalFleet CustomResourceDefinition, `narwhalfleets.narwhal-inference.com`.
- The controller Deployment `<release>-controller` with its ServiceAccount, ConfigMap, Role and RoleBinding, the Role and RoleBinding `<release>-controller-secrets`, and the ClusterRoles `<namespace>-<release>-narwhal-nodes` and `<namespace>-<release>-narwhal-secret-policy` with their bindings. The ClusterRoles read nodes, the CustomResourceDefinition and the admission policies of the namespace.
- The admission policies `<namespace>-narwhal` and `<namespace>-narwhal-secrets` with their bindings.
- The engines' ServiceAccount, Role and RoleBinding, all named `<release>-engine`, and the routers' ServiceAccount, Role, RoleBinding and Lease, all named `narwhal-router`.
- The Role `<release>-fleet-editor`, which the chart leaves unbound.
- The state PersistentVolumeClaim `narwhal-state`, named by `state.claimName`.
- The NetworkPolicy `<release>-routers`, unless `networkPolicy.enabled` is `false`.
- The PodDisruptionBudget `<release>-haproxy`, unless `haproxy.disruptionBudget.enabled` is `false`.
- The PodDisruptionBudget `<release>-routers`, unless `routers.disruptionBudget.enabled` is `false`. The budget limits voluntary evictions to one router pod at a time.
- Prometheus and Grafana, unless `monitoring.enabled` is `false`. With `monitoring.gpuMetrics.enabled` and the chart's Prometheus, the chart also installs the ServiceAccount `prometheus` for Prometheus, and the Role and RoleBinding `<namespace>-<release>-prometheus` in the exporter's namespace. See [Setting up monitoring](../observe/monitoring.md).
- The `HTTPRoute` `<release>` and, in the `inferencePool` mode, the `InferencePool` and the endpoint picker, when `gateway.mode` is set. See [Gateway API and Istio](../integrations/gateway.md).

For what the controller does with these objects, see [Kubernetes controller](../concepts/kubernetes-controller.md). For the access rules, see [Security model](../concepts/security.md).

## Grant write access to the fleet

Writing the NarwhalFleet chooses the engine image, and that image receives the engine API key. Write access therefore amounts to read access to every Secret in the namespace. The Kubernetes `edit` and `admin` roles do not include the NarwhalFleet resource.

Bind the Role `<release>-fleet-editor` to each identity that deploys the fleet:

```bash
kubectl create rolebinding fleet-editors --namespace narwhal \
  --role narwhal-fleet-editor --group <group>
```

## Upgrade the chart

Helm never upgrades a CustomResourceDefinition. Apply the CustomResourceDefinition of the new release first, then upgrade the release:

```bash
helm show crds oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  | kubectl apply --server-side --force-conflicts -f -
helm upgrade narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace narwhal --reset-then-reuse-values
```

Until the CustomResourceDefinition matches the schema of the controller, the fleet is `Stalled` with the reason `SchemaStale`. For the upgrade of a running fleet and the meaning of the flags, see [Upgrading a fleet](../operate/upgrade.md).

## Uninstall the chart

1. Delete the fleet:

    !!! warning

        This command stops the fleet, then deletes the NarwhalFleet and its generated Secrets.

    ```bash
    narwhal deploy down --target kubernetes --fleet narwhal-fleet.yaml --delete
    ```

    If you manage the fleet with `kubectl apply` or a GitOps tool, delete the NarwhalFleet there instead.

2. Uninstall the release:

    ```bash
    helm uninstall narwhal --namespace narwhal
    ```

    `helm uninstall` keeps the state claim, the router Lease `narwhal-router`, the controller's Lease `controller.narwhal-inference.com`, and the admission policy `<namespace>-narwhal` with its binding.

3. If you don't plan to deploy the fleet again, delete the state claim, because its run directories contain the salt for every run. You can delete the namespace instead, but that also deletes any model claim in it.

    !!! warning

        This command deletes the evidence from every run, so new fleets can't reuse those profiles.

    ```bash
    kubectl delete pvc narwhal-state --namespace narwhal
    ```

    If the volume's reclaim policy is `Retain`, as it is by default for volumes you create by hand, also delete the PersistentVolume and the files in its directory.

4. Once the fleet's pods are gone, delete the admission policy and its binding. If you kept the state claim, keep the policy too, because it stops other pods from mounting the claim:

    ```bash
    kubectl delete validatingadmissionpolicybinding narwhal-narwhal
    kubectl delete validatingadmissionpolicy narwhal-narwhal
    ```

5. If Narwhal isn't used in any other namespace, delete the CustomResourceDefinition:

    !!! warning

        This command deletes the fleets in every namespace of the cluster.

    ```bash
    kubectl delete crd narwhalfleets.narwhal-inference.com
    ```
