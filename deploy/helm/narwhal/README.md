# Narwhal Helm chart

The chart installs the fleet controller for one namespace and the resources the controller does not create:

- the `NarwhalFleet` CRD, in the chart's `crds/` directory
- the controller Deployment, its ServiceAccount, Role and RoleBinding, and a ClusterRole that reads nodes and the `NarwhalFleet` CRD
- the namespace's admission policy, which bounds what a fleet can run
- the engines' ServiceAccount and a fleet-editor Role
- the state PersistentVolumeClaim, which `helm uninstall` keeps
- a NetworkPolicy in front of the controller's routers
- Prometheus and Grafana, unless `monitoring.enabled` is off, or the monitors, alert rules and dashboard for [the cluster's own](#the-clusters-prometheus-and-grafana)
- an `HTTPRoute`, and for an `InferencePool` the endpoint picker, when you set [`gateway.mode`](#gateway)
- or [direct engines](#direct-engines) that run on CPUs without attestation

[Deploying to Kubernetes](https://docs.narwhal-inference.com/deploy/kubernetes/) takes a fleet through the controller from install to recovery. [Kubernetes quick start](https://docs.narwhal-inference.com/get-started/kubernetes-quick-start/) starts a first fleet from the reference layout. The controller creates the engines, the gate Jobs, the router pair and HAProxy from the namespace's `NarwhalFleet` and owns them through owner references. The chart renders none of them. The cluster needs Kubernetes 1.35 or later and the GPU and RDMA device plugins the fleet names. It also needs a default StorageClass that offers ReadWriteMany for the state claim, or `state.storageClassName` naming one that does. Install each release in a namespace of its own, which runs nothing else. See [Who may write the fleet](#who-may-write-the-fleet).

Each release publishes the chart to `oci://ghcr.io/narwhal-inference/charts/narwhal` at the release's version. It publishes the Narwhal and narwhal-host images to `ghcr.io/narwhal-inference/narwhal` and `ghcr.io/narwhal-inference/narwhal-host`. It also publishes a [release manifest](https://docs.narwhal-inference.com/reference/files/release-manifest/) that names every image by digest. The published chart's image defaults are the manifest's images, so it installs with no images in the values. The release workflow signs the images, the chart and the manifest keylessly, and [Verifying a release](https://docs.narwhal-inference.com/deploy/release/#verify-the-images-and-the-chart) shows how to verify them. In the repository's `deploy/helm/narwhal`, `images.narwhal` and `images.host` are empty. The chart refuses to render until you set `images.narwhal`. The fabric Jobs need `images.host` or the fleet's `spec.images.host`, as for images you [build yourself](https://docs.narwhal-inference.com/deploy/release/#deploy-custom-images).

## Installing and upgrading

The released chart installs with no values file:

```bash
helm install narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace narwhal --create-namespace
```

By default, the state claim requests 200Gi from the cluster's default StorageClass, and Prometheus and Grafana run from the images the release pins. The controller creates Grafana's admin login in the Secret `grafana-admin`. Read the password with `kubectl get secret grafana-admin --namespace narwhal -o jsonpath='{.data.password}' | base64 -d`. Set only what differs for your site, such as `runtimeClassNames` or a model volume allow-list.

Helm installs the CRD from `crds/` before the chart's templates, but never upgrades or deletes it. Apply the new release's CRD server-side before each upgrade:

```bash
helm show crds oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  | kubectl apply --server-side --force-conflicts -f -
helm upgrade narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace narwhal --reset-then-reuse-values
```

[Upgrading a fleet](https://docs.narwhal-inference.com/operate/upgrade/#upgrade-the-chart) explains the flags. Until the CRD matches the controller's schema, the fleet is `Stalled` with reason `SchemaStale`. `kubectl delete crd narwhalfleets.narwhal-inference.com` deletes the CRD and every fleet of every namespace.

## Controller

The controller runs as one pod with `strategy: Recreate`, as the non-root user `controller.runAsUser` (10001 by default), with a read-only root filesystem, no capabilities and the `RuntimeDefault` seccomp profile. Only the controller container mounts a projected ServiceAccount token, which lasts an hour. It mounts the state claim at `/narwhal-state` and reads the chart's settings from `/etc/narwhal/controller.json`.

Its Role in the namespace grants:

| Resources | Verbs |
| --- | --- |
| `narwhalfleets` | get, list, watch |
| `narwhalfleets/status` | patch |
| `jobs` | get, list, watch, create, delete |
| `pods` | get, list, watch, patch, delete |
| `pods/log` | get |
| `configmaps`, `services`, `statefulsets`, `deployments` | get, list, watch, create, patch, delete |
| `leases` | create |
| `leases` named `controller.narwhal-inference.com` only | get, update |
| `leases` named `narwhal-router` only, the routers' | get |
| `secrets` | create |
| `secrets` named `narwhal-router-token`, `narwhal-engine-key` and `narwhal-attestation-key` only | get |

The other Roles are in [What the chart installs](https://docs.narwhal-inference.com/deploy/helm-chart/#what-the-chart-installs).
The controller has no verb on RBAC objects or `pods/exec`. It copies the fleet's `apiKeySecret` and `controlTokenSecret` references into the pods that need them and never reads a Secret the fleet names.

The controller generates up to four Secrets:

- `narwhal-router-token` when you omit `controlTokenSecret`.
- `narwhal-engine-key` when you omit `engines.apiKeySecret`.
- `narwhal-attestation-key` for every fleet. Attestation sidecars sign engine attestations with this key, and routers verify those signatures.
- `grafana-admin` when you omit `monitoring.grafana.admin`. This Secret stores `admin` under `user` and a random password under `password`. The controller creates it after claiming the controller Lease, keeps any existing `grafana-admin` Secret, and recreates a deleted one within a minute.

Deleting the `NarwhalFleet` deletes the first three Secrets. Deleting the `grafana` Deployment deletes `grafana-admin`.

The admission policy `<namespace>-narwhal-secrets` lets the controller create only these Secrets, each Opaque and immutable, so it cannot create a ServiceAccount token Secret. It generates no fleet Secret while that policy or its binding is missing.

## Who may write the fleet

Writing the `NarwhalFleet` chooses the engine image, and that image receives the engine API key. It also lets the controller start hostNetwork engine and fabric pods on the nodes the fleet names, and gives the engines and routers the Secrets that `apiKeySecret` and `controlTokenSecret` name. So write access amounts to read access to every Secret in the namespace. Grant it with the Role `<release>-fleet-editor`, which the chart creates without binding it. Kubernetes' `edit` and `admin` roles do not include it.

The admission policy `<namespace>-narwhal` and its binding apply to every pod, Job, StatefulSet, Deployment and ReplicaSet the namespace creates or changes, and to ephemeral containers. They hold the rules of the Pod Security baseline level:

- Only the controller's engine StatefulSet and its fabric and `transfer-measure` gate Jobs, and their pods, use the host network or add `IPC_LOCK`. In those engine pods, the init container named `checkpoint` may add `CHOWN` and `FOWNER`. No other container adds a capability.
- An engine pod's attestation sidecar runs as `sidecarUser` in `controller.runAsGroup`. Every other container of the pod runs as user and group 0, whatever its image sets. The pod sets no supplementary group and no `fsGroup`.
- A pod may not be privileged, or share the host's process or IPC namespace. It may not bind a host port, unmask `/proc` or run a Windows host process. It may not set an unconfined AppArmor profile, or use a RuntimeClass outside `runtimeClassNames`. It may not set a sysctl outside the baseline's safe list. It may not set an SELinux user or role, or an SELinux type outside the container types.
- Every pod but an engine pod that requests an `amd.com` GPU resource runs the `RuntimeDefault` or a `Localhost` seccomp profile. That engine pod may run unconfined, as the ROCm launch does. The controller refuses an engine image whose probe reports ROCm on another resource, or CUDA on an AMD one.
- Every pod names each image by registry digest. Only the controller and someone who may update the policy, as the installer may, change an image of the controller's pod or of a pod the controller made. The controller replaces a pod by deleting it.
- Only the controller's Deployment `<release>-controller`, the ReplicaSets it makes and their pods run as the controller's ServiceAccount. The policy takes a Deployment of that name as the controller's only from someone who may update the policy.
- Only the router StatefulSet the controller applies, and its pods, run as the routers' ServiceAccount `narwhal-router`.
- Only the controller's workloads, its Deployment, and the pods and ReplicaSets the Kubernetes controllers make for them mount the state claim. A user who may create Jobs or pods in the namespace can mount neither the state claim nor the controller's token. An update that leaves a workload's pod template as it was passes this rule.
- Of those, only the controller's own pods mount the state claim's root. Every other container mounts it by subPath, a directory under `deploy/`.
- No one adds an ephemeral container to the controller's pod, or to a pod that the controller made when that pod has the engine, router, gate or HAProxy label, runs as the controller's, the routers' or the engines' ServiceAccount, is on the host network, or mounts the state claim. A pod's ServiceAccount, host network and volumes never change. No one deletes or changes the component label of a pod that carries one of those four.
- Only the Job controller makes a pod that names a Job as its controller, or with the `job-name` or `batch.kubernetes.io/job-name` label. No update gives a pod either.
- The volume named `model` follows the allow-lists below, as the controller's own check does, and every container mounts it read-only. Every other volume is a ConfigMap, Secret, emptyDir, projected, downward API or PersistentVolumeClaim volume.

The policy trusts the engine, router, gate and HAProxy labels only on an object whose sender it trusts: the controller's ServiceAccount for a workload, the Deployment controller for a ReplicaSet, and the Job, StatefulSet or ReplicaSet controller for a pod. It refuses anyone else who sends a pod or workload with those labels. Nobody can add the labels to an existing pod or take them off one. The policy checks an update to a pod only for its images and ephemeral containers. The direct engines are `direct-engine` pods, and the policy grants them nothing.

Admission cannot stop a user who can act as the controller, and the routers' NetworkPolicy admits any pod labeled as Prometheus. With `monitoring.enabled` off or `monitoring.serviceMonitors.enabled` set, the NetworkPolicy leaves that label out; scrape with a cluster Prometheus through `networkPolicy.monitoring`.
The namespace runs with the Pod Security `privileged` level, because `baseline` refuses the engine pods' host network and `IPC_LOCK`. If the cluster enforces `baseline` by default, label the namespace `pod-security.kubernetes.io/enforce=privileged`. The admission policy then enforces the baseline's rules on every other pod.

`helm uninstall` keeps the admission policy and its binding, the state claim, the `narwhal-router` Lease, and the `controller.narwhal-inference.com` Lease. After deleting every fleet in the namespace, delete the admission policy and binding manually:

```bash
kubectl delete validatingadmissionpolicybinding <namespace>-narwhal
kubectl delete validatingadmissionpolicy <namespace>-narwhal
```

If you do not plan to redeploy the fleet, also delete the state claim or namespace because its run directories store run salts and key-check HMACs. After updating the model volume allow-lists, wait a few seconds for the Kubernetes API server to apply the policy.

`modelVolumeSources` allows only `persistentVolumeClaim` by default. A hostPath also needs a directory in `modelHostPathPrefixes`. An NFS export needs a server in `modelNfsServers` and a directory in `modelNfsPathPrefixes`. A CSI volume needs a driver in `modelCsiDrivers`. Each list is empty by default, which keeps that source off.

The state claim holds every run's salt and the key check's HMACs, so no model volume may reach its storage. List no NFS directory that is, holds or lies in the state claim's export, such as the root an NFS subdir provisioner makes claims under, and no CSI driver that can reach the claim. The controller refuses a fleet whose NFS model volume, or NFS CSI `server` and `share` attributes, is, holds or lies in the state claim's export. It cannot check a CSI driver's other attributes, or a state claim on storage other than NFS.

## Direct engines

`directEngines` runs engines that start straight from their image, as `narwhal dev` starts them on a host, in place of a fleet's attested engines. They run on CPUs and take no launch plan, no attestation and no gate Jobs, so the fleet that routes over them has no `engine_contract`. Use them to test the chart or a cluster without GPUs. A production fleet needs the attested engines of a `NarwhalFleet`.

The chart applies them itself. Their pods carry the component label `direct-engine`, use neither the host network nor a capability, and run the `RuntimeDefault` seccomp profile.

`narwhal.deployment.provision.direct_engine_set.direct_values` derives the values from a backend's direct start, which only the llama.cpp backend has. Each pod listens on port 8080 at its pod address, with the model volume read-only at `/model` and the ReadWriteMany claim `narwhal-engine-shared` at `/narwhal-shared` for the slot files of its KV handoff. The engine's thread count follows its whole-CPU limit. The fleet file's engines come from `direct_engine_set.fleet_engines`, with their URLs `http://engine-<n>.<service>.<namespace>.svc.<cluster domain>:8080`. Its profiles are nominal.

## Values

The released chart needs none of these. Keep any values file you write in the ignored `config/helm/` directory.

| Value | Meaning |
| --- | --- |
| `images.narwhal` | The Narwhal image by registry digest, `<repository>@sha256:<hex>`. The controller runs it, and so do the routers, gate Jobs, export Jobs and attestation sidecars it makes |
| `images.host` | The narwhal-host image by registry digest, which the fabric Jobs run `ib_write_bw`, `iperf3` and `ip` from. A fleet's `spec.images.host` replaces it |
| `images.haproxy` | The HAProxy image of the router pair by registry digest, the release's `haproxy:3.4-alpine` by default. A fleet's `spec.images.haproxy` replaces it |
| `images.engines` | Each backend's tested engine image by registry digest, under `vllm`, `sglang` and `trtllm`, as the release manifest's `engines` names them. A fleet's `spec.engines.image` replaces the one of its backend |
| `releaseManifest` | The release manifest a fleet's `spec.release` pins, set with `--set-file releaseManifest=narwhal-release-manifest.json`. The controller refuses such a fleet until this manifest's SHA-256 is the pin. It then runs the manifest's HAProxy, narwhal-host and engine images wherever the fleet names none. A value that is not a release manifest refuses those fleets alone. The controller logs it at its start and reconciles every other fleet. Empty by default |
| `controller.runAsUser`, `controller.runAsGroup` | The controller's non-root user and group, default 10001. The group owns the run directories on the state volume |
| `controller.keyCheckPeriodSeconds` | Seconds between the controller's checks of the engine API key, default 900. Each check runs a Job. An edit of the fleet or a new `requested-at` annotation also checks it |
| `controller.resources`, `controller.nodeSelector`, `controller.tolerations` | The controller pod's resources and placement |
| `directEngines` | Engines that start directly, from `direct_values` |
| `state.claimName`, `state.storageClassName`, `state.size` | The state claim, default `narwhal-state`, its storage class, which must offer ReadWriteMany, and its size, default `200Gi`. Without a class, the cluster's default StorageClass provisions the claim |
| `haproxy.clusterDomain` | The cluster's DNS domain in the addresses Prometheus scrapes, default `cluster.local` |
| `haproxy.disruptionBudget.enabled` | Limits voluntary evictions to one HAProxy pod at a time. Default: `true`. |
| `routers.disruptionBudget.enabled` | Limits voluntary evictions to one router pod at a time. Default: `true`. |
| `modelVolumeSources`, `modelHostPathPrefixes`, `modelNfsServers`, `modelNfsPathPrefixes`, `modelCsiDrivers` | The model volume allow-lists, under [Who may write the fleet](#who-may-write-the-fleet) |
| `sidecarUser` | The non-root user each engine pod's attestation sidecar runs as, 10002 by default. It must differ from `controller.runAsUser` and from 10001, the Narwhal image's own user. The sidecar's primary group is `controller.runAsGroup`. The controller, the routers and every gate Job in the Narwhal image run with that group, and the sidecar shares its published attestation with it. The controller passes both to the engine pods |
| `runtimeClassNames` | The RuntimeClasses a pod in the namespace may name, such as `["nvidia"]`. Empty by default, which allows only the default runtime |
| `networkPolicy.enabled` | Admit connections to the routers only from HAProxy, the gate Jobs, the other router and Prometheus, default `true` |
| `networkPolicy.monitoring` | More NetworkPolicy peers that may reach the routers, such as a cluster Prometheus's namespace |
| `monitoring` | Prometheus and Grafana, under [Monitoring](#monitoring) |
| `gateway` | A Gateway API `HTTPRoute` or `InferencePool`, under [Gateway](#gateway) |

## Volumes

| Workload | State volume | Other volumes |
| --- | --- | --- |
| Controller | The whole volume, writable, at `/narwhal-state` | Its settings at `/etc/narwhal` |
| Engine pod, from the controller | None. Its records and the sidecar's evidence stay in an emptyDir at `/narwhal-state`, which the sidecar serves to the gate Jobs | The model volume, read-only. The launch files of the sidecar, from a ConfigMap, read-only |
| Gate Job, from the controller | The directories it uses, each by its own subPath. A fabric Job mounts only its own output directory | A discovery Job mounts the model volume read-only at `/model` |
| Direct engine pod | None | The model volume, read-only, and `narwhal-engine-shared` |

## Routers

The controller runs the router pair, `router-0` and `router-1` in the headless Service `routers`, from the fleet's `routers` settings.

The router holding the `narwhal-router` Lease is the primary. See [Kubernetes Lease](https://docs.narwhal-inference.com/concepts/router-failover/#kubernetes-lease). Because Kubernetes RBAC does not limit `create` to one resource name, the chart creates the Lease with the `narwhal-router` ServiceAccount, Role, and RoleBinding, granting only `get` and `update` on the Lease. If you delete the Lease, run `helm upgrade` to recreate it.

Router pods run as UID 10001 on a read-only root filesystem, and only the router container mounts the ServiceAccount token. Routers read their fleet file, profiles, and calibration from a ConfigMap instead of mounting the state claim, and write only to `/tmp` and `/narwhal-router`. Set `routers.storageClassName` to use a PersistentVolumeClaim for `/narwhal-router` instead of the default `emptyDir`.

The controller runs HAProxy in front of the routers: one pod for each node the engines run on, up to two, unless the fleet's `haproxy.replicas` sets a count. The pods spread over nodes, and the chart's PodDisruptionBudget keeps a drain from taking both at once. HAProxy forwards `POST /v1/completions`, `POST /v1/chat/completions`, `GET /v1/models`, `GET /health`, `GET /ready` and `GET /narwhal/targets`, and answers 404 to every other route. The NetworkPolicy `<release>-routers` admits connections to the routers' port 8000 only from HAProxy, the gate Jobs, the other router, the chart's Prometheus and the peers in `networkPolicy.monitoring`, plus `gateway.peers` with `gateway.mode: inferencePool`. A NetworkPolicy needs a network plugin that enforces it.

## Gateway

`gateway.mode` serves the fleet through a Gateway API Gateway the cluster already runs. Both modes render the `HTTPRoute` `<release>`, attached to the Gateways in `gateway.parentRefs`, whose matches are the routes HAProxy forwards, by method and exact path, less `GET /narwhal/targets`, which HAProxy forwards because the chart's Prometheus reads it there. The chart reads them from `files/serving-routes.json`, a link to `src/narwhal/deployment/serving-routes.json`, from which `narwhal.deployment.balancer` renders HAProxy's route filter. Every other path, `/narwhal/*` among them, gets 404 at the Gateway.

- `httpRoute`: the route's backend is the Service `haproxy`.
- `inferencePool`: the route's backend is the `InferencePool` `<release>` (`inference.networking.k8s.io/v1`), which selects the router pods on port 8000. Its endpoint picker, the Deployment and Service `<release>-endpoint-picker`, sends each request to the router that holds the Lease `narwhal-router`, while that router's pod is Ready. While none is, it holds the request for up to `gateway.endpointPicker.holdSeconds`, then answers 503. The pool's `failureMode` is `FailClose`. The picker runs `python -m narwhal.gateway.cli` from `images.narwhal`. Its NetworkPolicy admits `gateway.peers` to its gRPC port, 9002, and monitoring to its metrics port, 9090, and the routers' NetworkPolicy admits `gateway.peers` to port 8000. With `monitoring.serviceMonitors.enabled`, the PodMonitor `<release>-endpoint-picker` scrapes it.

Tested with Istio 1.32.0 on the Gateway API v1.7.0 standard-channel CRDs and the Inference Extension v1.6.2 `InferencePool` CRD. [Gateway API and Istio](https://docs.narwhal-inference.com/integrations/gateway/) gives the setup of each mode and routing by model name.

| Value | Meaning |
| --- | --- |
| `gateway.mode` | `""` (default), `httpRoute` or `inferencePool` |
| `gateway.parentRefs` | The route's `parentRefs`, such as `[{"name": "inference", "namespace": "gateway"}]`. Required with a mode |
| `gateway.hostnames` | The route's hostnames. Empty matches every hostname of the listener |
| `gateway.headers` | Header matches every route also needs, such as `[{"name": "X-Gateway-Model-Name", "value": "<model>"}]` |
| `gateway.peers` | NetworkPolicy peers that select the Gateway's pods. Required with `inferencePool` while `networkPolicy.enabled` is on |
| `gateway.endpointPicker.replicas` | The picker's pods, default 2 |
| `gateway.endpointPicker.leaseSafetyMargin` | Default 1. The picker stops picking a holder whose Lease it has not seen renewed for the Lease's duration less this margin and half a second. The controller refuses a fleet whose routers' `--lease-safety-margin` is larger (1 unless `spec.routers.args` sets it) |
| `gateway.endpointPicker.holdSeconds` | Seconds the picker holds a request while no ready router holds the Lease, before it answers 503. Default 10, the window HAProxy holds a request for |
| `gateway.endpointPicker.resources`, `nodeSelector`, `tolerations` | The picker pods' resources and placement |

## Monitoring

By default, the chart runs Prometheus and Grafana from the files `make observe` stages: [`prometheus.yml`](../../../src/narwhal/observability/stack/prometheus.yml), [`prometheus-alerts.yml`](../../../src/narwhal/observability/stack/prometheus-alerts.yml) and the Grafana provisioning under [`src/narwhal/observability/stack/grafana`](../../../src/narwhal/observability/stack/grafana). The chart links them from `files/observability/`.

Prometheus scrapes `router-0` and `router-1` by their pod DNS names. It discovers the engine targets from `/narwhal/targets` on the active router, through the Service `haproxy`, and scrapes each engine once. The routers' `/metrics` and `/narwhal/targets` require the control token, which Prometheus mounts from the Secret in `monitoring.controlTokenSecret` and sends with those requests only. It also scrapes each engine pod's attestation sidecar at `engine-<n>.engines.<namespace>.svc:<attestation port>`, which gives the kubelet restart counts of the pod's containers and the `NarwhalHostDown` alert. The controller creates the ConfigMap `sidecar-targets`, which lists the sidecars, once the `discover` stage passes. Prometheus mounts it as its `sidecars.json` and scrapes no sidecar until it exists. Every series gets the `fleet` label. The Services `prometheus` (port 9090) and `grafana` (port 3000) serve them in the namespace. Grafana requires authentication unless `monitoring.grafana.anonymous` is enabled. The chart does not deploy the Grafana image renderer.

The chart holds the dashboard rendered, at `files/observability/grafana-narwhal.json`. `tools/maintenance/crd_schema.py` writes it, and a unit test fails while it differs from what `make observe` renders.

| Value | Meaning |
| --- | --- |
| `monitoring.enabled` | Run Prometheus and Grafana, default `true` |
| `monitoring.fleet` | Value of the `fleet` label on every series, so one Prometheus and one dashboard can show several fleets. Defaults to the release name |
| `monitoring.controlTokenSecret` | `{"name", "key"}`: name and key of the Secret containing the fleet's control token. Must match `spec.controlTokenSecret` of the NarwhalFleet. The default is `narwhal-router-token`, key `token`, which the controller generates. Prometheus, or the monitors with `monitoring.serviceMonitors.enabled`, send the token to the routers |
| `monitoring.alertmanagerUrl` | The Alertmanager that the chart's Prometheus sends alerts to, `http(s)://HOST:PORT` with an optional path. Without one, alerts show only on the Prometheus alerts page. Refused with `monitoring.serviceMonitors.enabled`, where the cluster's Prometheus sends the alerts to the Alertmanager its own configuration names |
| `monitoring.prometheus.image`, `monitoring.grafana.image` | The images by registry digest, the release's Prometheus v3.16.0 and Grafana 13.3.2 by default |
| `monitoring.grafana.admin` | `{"secretName", "userKey", "passwordKey"}`: a Secret you made that holds the Grafana admin login, and its keys for the user name and the password, all three. Without it, the controller creates `grafana-admin`, as under [Controller](#controller) |
| `monitoring.grafana.anonymous` | Let anyone who reaches Grafana view the dashboards without signing in, default `false` |
| `monitoring.prometheus.storage`, `monitoring.grafana.storage` | `{"storageClassName", "size"}` for a ReadWriteOnce data claim. Without one, the data lasts only as long as the pod. With `monitoring.grafana.storage`, an init container sets Grafana's admin password from the login Secret before each start |
| `monitoring.prometheus.resources`, `monitoring.grafana.resources` | Container `requests` and `limits` |
| `monitoring.prometheus.nodeSelector`, `monitoring.prometheus.tolerations`, `monitoring.prometheus.affinity` | Where the Prometheus pod runs. Without an `affinity`, the pod avoids the routers' nodes where another node can take it. So losing the active router's node does not also stop the alerts about it. An `affinity` replaces that default |
| `monitoring.serviceMonitors.enabled` | Use the cluster's Prometheus Operator instead of the bundled Prometheus, default `false` |
| `monitoring.serviceMonitors.labels` | Labels for the monitors and the `PrometheusRule`, which the cluster's Prometheus selects them by |
| `monitoring.gpuMetrics.enabled` | Scrape the engine pods' GPUs from the NVIDIA Data Center GPU Manager (DCGM) exporter pods that the GPU Operator runs, default `false`. With the chart's Prometheus, the chart also renders the ServiceAccount `prometheus`, and a Role and RoleBinding that let Prometheus read the pods in the exporter's namespace |
| `monitoring.gpuMetrics.namespace`, `monitoring.gpuMetrics.podLabels`, `monitoring.gpuMetrics.port` | The namespace, pod labels and metrics port name of the exporter pods, default `gpu-operator`, `app: nvidia-dcgm-exporter` and `metrics` |
| `monitoring.dashboardConfigMap.enabled` | Use the cluster's Grafana instead of the bundled one, default `false` |
| `monitoring.dashboardConfigMap.label`, `monitoring.dashboardConfigMap.labelValue` | The label the Grafana dashboard sidecar watches, default `grafana_dashboard: "1"` |

Prometheus keeps 30 days of samples. A changed configuration or dashboard restarts the pod that reads it.

### The cluster's Prometheus and Grafana

On a cluster that already runs the Prometheus Operator and Grafana, such as kube-prometheus-stack, the chart can use them instead of deploying its own. The tested setup is kube-prometheus-stack 94.2.2, installed as the release `kps` as [Use the cluster's Prometheus and Grafana](https://docs.narwhal-inference.com/integrations/monitoring/#use-the-clusters-prometheus-and-grafana) shows. Install the narwhal chart with labels that match its release, and admit the `monitoring` namespace to the routers in `networkPolicy.monitoring`:

```bash
helm upgrade --install narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace <namespace> --reset-then-reuse-values \
  --set monitoring.serviceMonitors.enabled=true \
  --set monitoring.serviceMonitors.labels.release=kps \
  --set monitoring.dashboardConfigMap.enabled=true \
  --set-json 'networkPolicy.monitoring=[{"namespaceSelector":{"matchLabels":{"kubernetes.io/metadata.name":"monitoring"}}}]' 
```

The chart's Grafana reads only the chart's Prometheus, so the chart refuses `monitoring.serviceMonitors` without `monitoring.dashboardConfigMap`. `monitoring.dashboardConfigMap` alone keeps the chart's Prometheus.

With `monitoring.serviceMonitors.enabled`, the chart runs no Prometheus. It renders these objects from the same `prometheus.yml` and `prometheus-alerts.yml`:

| Object | What it scrapes or holds |
| --- | --- |
| `ServiceMonitor` `<release>-routers` | Both routers, through the Service `routers` on its port `http` |
| `PodMonitor` `<release>-sidecars` | The container `attestation` of each engine pod, at `engine-<n>.engines.<namespace>.svc:<attestation port>`. The controller sets the port in the pod's `narwhal-inference.com/attestation-port` annotation as it pins the pod to its node, and a pod without it gives no target. The admission policy lets only the controller set the annotation |
| `ScrapeConfig` `<release>-engines` | The engines that `/narwhal/targets` lists, read through the Service `haproxy` on port 8000 |
| `PodMonitor` `<release>-gpus` | With `monitoring.gpuMetrics.enabled`, the DCGM exporter pods in `monitoring.gpuMetrics.namespace`. Prometheus keeps the series of the fleet's engine pods |
| `PrometheusRule` `<release>-alerts` | The rules of `prometheus-alerts.yml`, unchanged |

The `ServiceMonitor` selects the routers by the labels `app.kubernetes.io/name: narwhal` and `app.kubernetes.io/component: router`, and by the Service `routers` and its port `http`. The `PodMonitor` `<release>-sidecars` selects the engine pods by `app.kubernetes.io/component: engine` and their container `attestation`. HAProxy doesn't serve metrics of its own.

Each target gets the job name, address and `fleet` label that the bundled Prometheus gives it, and the 5-second scrape interval of `prometheus.yml`, which the router rules need. The Prometheus Operator also adds a `namespace` label to the router and sidecar series. The engine series from the `ScrapeConfig` carry none.

The `ServiceMonitor` and the `ScrapeConfig` send the control token from the Secret in `monitoring.controlTokenSecret`, which the Prometheus Operator reads in the release's namespace.

The cluster's Prometheus picks up the objects whose labels match its `serviceMonitorSelector`, `podMonitorSelector` (for the endpoint picker), `scrapeConfigSelector` and `ruleSelector`, so put those labels in `monitoring.serviceMonitors.labels`. A Prometheus without a `scrapeConfigSelector` scrapes no engine. The routers' NetworkPolicy admits the cluster's Prometheus only through `networkPolicy.monitoring`.

Several fleets can share one Prometheus: each series carries its fleet's `fleet` label, and every rule matches and aggregates within one fleet. Each release's `PrometheusRule` holds the same rules, and Alertmanager merges the identical alerts.

With `monitoring.dashboardConfigMap.enabled`, the chart runs no Grafana. It renders the chart's dashboard as the ConfigMap `<release>-dashboard`, labeled for the Grafana dashboard sidecar. The dashboard is in Grafana's v2 dashboard format, which the cluster's Grafana must read. Pick the cluster's Prometheus in the dashboard's data source variable.

## Checking the chart

`make chart-check` installs the pinned helm and kubeconform into `local/bin`. It runs `helm lint --strict` and renders the chart for each of these releases:

- no values but the release's image stamps, as the released chart installs
- a release with the state claim and the chart's own Prometheus and Grafana
- the same release with the cluster's Prometheus and Grafana
- a release behind a Gateway, in each mode
- a release with direct engines

It verifies the manifests against the Kubernetes API schemas of the `yannh/kubernetes-json-schema` commit that `tools/maintenance/chart_check.py` pins, the Prometheus Operator v0.95.2 CRDs that `tools/maintenance/operator_schemas.py` pins and the Gateway API CRDs that `tools/maintenance/gateway_crds.py` pins. The values and manifests of each release stay under `runs/chart`.

`python -m tools.maintenance.chart_live --kubeconfig <file> --namespace <ns> --release <name>` checks an installed release against an API server: the controller's grants, the objects it builds, the pods the admission policy must refuse and its model volume rules. With `--lifecycle <chart> <values> --upgrade-set <key>=<value>`, it also uninstalls, installs, upgrades, uninstalls and installs the release again with the admission policy in place.

`make chart-e2e` installs the pinned kind and kubectl as well and runs the chart and the fleet controller on a kind cluster with a control plane and two workers, which advertise fake GPU and RDMA resources. It builds the Narwhal image from the repository's `Dockerfile` and downloads the default `narwhal dev` template's model into `local/cache/chart-e2e/`. Without real GPUs the controller cannot pass `discover`, so the test checks the stages it reaches:

- the fleet becomes Ready up to `access`
- neither the fleet nor the chart drifts
- an edit reruns only the stages its input affects
- a restarted controller adopts the running discovery Jobs without duplicating them
- `spec.stopped` deletes the workloads and keeps the volumes
- the admission policy refuses a namespace editor's forged engine pod
- deleting the fleet leaves its objects to garbage collection

It also checks that the API server stores the Prometheus Operator objects.

The test requires Docker and about 3 GB of free memory. It runs two llama.cpp direct engines and uses the controller's builders for the router pair and HAProxy. The routers must run on separate workers and mount no ReadWriteMany claim. A `POST /narwhal/engines` request without the control token must return HTTP 401.

**Router failover.** While requests pass through `haproxy`, the test deletes the router pod that holds the Lease. The other router must acquire the Lease. Every request must succeed within HAProxy's 10-second wait limit.

**Router drain.** The test drains both worker nodes at once. It passes when one router stays ready during the drain, both routers become ready afterward, and a completion request succeeds.

**Worker failure.** The test pauses the worker without the controller. When the node becomes `NotReady`, the Service must drop that worker's HAProxy pod. Once kube-proxy on the surviving worker drops the pod, every request must succeed. A replacement HAProxy pod must start on the surviving worker, and `EngineNodesReady` must name the paused node.
