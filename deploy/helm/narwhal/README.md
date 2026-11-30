# Narwhal Helm chart

The chart runs the fleet controller for one namespace, and what the controller does not own:

- the `NarwhalFleet` CRD, in the chart's `crds/` directory
- the controller Deployment, its ServiceAccount, Role and RoleBinding, and a ClusterRole that reads nodes and the `NarwhalFleet` CRD
- the namespace's admission policy, which bounds what a fleet can run
- the engines' ServiceAccount and a fleet-editor Role
- the state PersistentVolumeClaim, which `helm uninstall` keeps
- a NetworkPolicy in front of the controller's routers
- Prometheus and Grafana, unless `monitoring.enabled` is off, or the monitors, alert rules and dashboard for [the cluster's own](#the-clusters-prometheus-and-grafana)
- an `HTTPRoute`, and for an `InferencePool` the endpoint picker, when [`gateway.mode`](#gateway) is set
- or [direct engines](#direct-engines) that run on CPUs without attestation

[Deploying on Kubernetes](https://athrael-soju.github.io/Narwhal/deploy/Kubernetes/) takes a fleet through the controller from install to recovery. [Getting started on Kubernetes](https://athrael-soju.github.io/Narwhal/deploy/getting-started/Kubernetes/) starts a first fleet from the reference layout. The controller builds the engines, the gate Jobs, the router pair and HAProxy from the namespace's `NarwhalFleet` and owns them through owner references, so the chart renders none of them. The cluster needs Kubernetes 1.35 or later, the GPU and RDMA device plugins the fleet names, and a default StorageClass that offers ReadWriteMany for the state claim, or `state.storageClassName` naming one that does. Install each release in a namespace of its own, which runs nothing else: see [Who may write the fleet](#who-may-write-the-fleet).

Each release publishes the chart to `oci://ghcr.io/athrael-soju/charts/narwhal` at the release's version, the Narwhal and narwhal-host images to `ghcr.io/athrael-soju/narwhal` and `ghcr.io/athrael-soju/narwhal-host`, and a [release manifest](https://athrael-soju.github.io/Narwhal/deploy/Kubernetes/#the-release-manifest) that names every image by digest. The published chart's image defaults are the manifest's images, so it installs without one in the values. The release workflow signs the images, the chart and the manifest keylessly, and [Verifying a release](https://athrael-soju.github.io/Narwhal/deploy/Kubernetes/#verifying-a-release) shows how to verify them. In the repository's `deploy/helm/narwhal`, `images.narwhal` and `images.host` are empty: the chart refuses to render until you set `images.narwhal`, and the fabric Jobs need `images.host` or the fleet's `spec.images.host`, as for images you [build yourself](https://athrael-soju.github.io/Narwhal/deploy/Kubernetes/#building-the-image-yourself).

## Installing and upgrading

The released chart installs with no values file:

```bash
helm install narwhal oci://ghcr.io/athrael-soju/charts/narwhal --version <version> \
  --namespace narwhal --create-namespace
```

With its defaults, the state claim takes 200Gi from the cluster's default StorageClass, Prometheus and Grafana run from the images the release pins, and the controller creates Grafana's admin login in the Secret `grafana-admin`, which `kubectl get secret grafana-admin --namespace narwhal -o jsonpath='{.data.password}' | base64 -d` reads. Grafana serves the dashboard the chart holds, rendered when the chart was packaged. A site sets only what differs, such as `runtimeClassNames` or a model volume allow-list, with `--set` or a values file.

Helm installs the CRD from `crds/` before the chart's templates, but never upgrades or deletes it. Apply the new release's CRD server-side before each upgrade:

```bash
helm show crds oci://ghcr.io/athrael-soju/charts/narwhal --version <version> \
  | kubectl apply --server-side --force-conflicts -f -
helm upgrade narwhal oci://ghcr.io/athrael-soju/charts/narwhal --version <version> \
  --namespace narwhal --reset-then-reuse-values
```

`--reset-then-reuse-values` keeps the values you set and takes the new chart's image digests, which `--reuse-values` would leave at the old release's. `--force-conflicts` takes the CRD's fields from Helm, which applied them at install. Until the CRD matches the controller's schema, the fleet is `Stalled` with reason `SchemaStale` and the controller starts nothing. The CRD is cluster-wide, so every namespace's controller needs the release whose CRD is installed. `helm uninstall` leaves the CRD and every fleet in place; `kubectl delete crd narwhalfleets.narwhal.example.com` deletes the CRD and every fleet of every namespace.

## Controller

The controller runs as one pod with `strategy: Recreate`, as the non-root user `controller.runAsUser` (10001 by default) with a read-only root filesystem, no capabilities and the `RuntimeDefault` seccomp profile. The pod mounts no ServiceAccount token; the controller container alone mounts a projected token that lasts an hour, with the cluster's CA, at the usual ServiceAccount path. It mounts the state claim at `/narwhal-state` and reads the chart's settings from `/etc/narwhal/controller.json`: the state claim's name, the engines' ServiceAccount `<release>-engine`, the model volume and RuntimeClass allow-lists below, and the admission policy's name.

Its Role in the namespace grants:

| Resources | Verbs |
| --- | --- |
| `narwhalfleets`; `narwhalfleets/status` | get, list, watch; patch |
| `jobs` | get, list, watch, create, delete |
| `pods`; `pods/log` | get, list, watch, patch, delete; get |
| `configmaps`, `services`, `statefulsets`, `deployments` | get, list, watch, create, patch, delete |
| `leases` | create; get and update on `controller.narwhal.example.com` only; get on the routers' `narwhal-router` only |
| `secrets` | create; get on `narwhal-router-token` and `narwhal-engine-key` only |

The ClusterRole `<namespace>-<release>-narwhal-nodes` grants get and list on nodes, and get by name on the CRD `narwhalfleets.narwhal.example.com` and on the namespace's admission policy and its binding. The controller has no verb on RBAC objects or `pods/exec`. It copies the fleet's `apiKeySecret` and `controlTokenSecret` references into the pods that need the key or the routers' control token, and never reads a Secret the fleet names. It generates two kinds of Secret. For a fleet that names neither reference, it creates `narwhal-router-token` and `narwhal-engine-key`, owned by the fleet. Without `monitoring.grafana.admin`, it creates `grafana-admin` once, before its first pass, with the user `admin` under the key `user` and a random password under `password`, owned by the Deployment `grafana` so that it goes with Grafana; a Secret of that name that exists stays as it is. The Role `<release>-controller-secrets` grants create on Secrets and get on the two fleet names only, and the admission policy `<namespace>-narwhal-secrets` lets the controller create only these Secrets, each Opaque and immutable, a fleet Secret owned by a `NarwhalFleet` and `grafana-admin` by the Deployment `grafana`, so it cannot create a ServiceAccount token Secret. The ClusterRole `<namespace>-<release>-narwhal-secret-policy` lets it read that policy and its binding by name, and it generates no fleet Secret while either is missing.

The engines' ServiceAccount `<release>-engine` may get the namespace's pods and nothing else. The attestation sidecars and the sidecar-verify Jobs run as it.

## Who may write the fleet

Writing the `NarwhalFleet` chooses the engine image, and that image receives the engine API key. It also lets the controller start hostNetwork engine and fabric pods on the nodes the fleet names and give the engines and routers the Secrets that `apiKeySecret` and `controlTokenSecret` name, so it amounts to read access to every Secret in the namespace. It does not choose the code that writes the state volume: the routers, gate Jobs, export Jobs and attestation sidecars run `images.narwhal`, the controller's own image, the narwhal-host image mounts only its own directory of the volume, and the engine image none of it. Grant it with the Role `<release>-fleet-editor`, which the chart creates without binding it. Kubernetes' `edit` and `admin` roles do not include it.

The admission policy `<namespace>-narwhal` and its binding apply to every pod, Job, StatefulSet, Deployment and ReplicaSet the namespace creates or changes, and to ephemeral containers. They hold the rules of the Pod Security baseline level:

- Only the controller's engine StatefulSet and its fabric and `transfer-measure` gate Jobs, and their pods, use the host network or add `IPC_LOCK`. In those engine pods, the init container named `checkpoint` may add `CHOWN` and `FOWNER`, which it needs to hand the pod's evidence directory to the attestation sidecar's user, `sidecarUser`. No other container adds a capability.
- An engine pod's attestation sidecar runs as `sidecarUser` in `controller.runAsGroup`, and every other container of the pod as user and group 0, whatever its image sets. The pod sets no supplementary group and no `fsGroup`. An engine image that ran as the sidecar's user would otherwise reach the sidecar's token and evidence through the pod's shared process namespace.
- No pod is privileged, shares the host's process or IPC namespace, binds a host port, unmasks `/proc`, runs a Windows host process, or sets an SELinux user, role or a type outside the container types, an unconfined AppArmor profile, a sysctl outside the baseline's safe list, or a RuntimeClass outside `runtimeClassNames`.
- Every pod but an engine pod that requests an `amd.com` GPU resource runs the `RuntimeDefault` or a `Localhost` seccomp profile. That engine pod may run unconfined, as the ROCm launch does. The controller decides it from the fleet's `engines.resources.gpu`, and refuses an engine image whose probe reports ROCm on another resource, or CUDA on an AMD one.
- Every image is named by registry digest.
- Only the controller's Deployment `<release>-controller`, the ReplicaSets the Deployment controller makes for it and their pods run as the controller's ServiceAccount, so no other pod gets its token. The policy takes a Deployment of that name as the controller's only from someone who may update the policy, as the installer may, so a user with `edit` can neither change the controller's pod template nor make a Deployment of its name after `helm uninstall`.
- Only the router StatefulSet the controller applies, and the pods the StatefulSet controller makes for it, run as the routers' ServiceAccount `narwhal-router`, so no other pod gets the token that renews the router Lease.
- Only the controller's workloads, its Deployment, and the pods and ReplicaSets the Kubernetes controllers make for them mount the state claim, which holds the run directories, the salts that key their records and the key check's HMACs. A user who may create Jobs or pods in the namespace can mount neither the state claim nor the controller's token.
- Of those, only the controller's own pods mount the state claim's root. Every other container mounts it by subPath: a directory under `deploy/`, or, read-only, a run record or a stage's attempts under `runs/`. No gate, engine, router or export pod sees a run directory's salt or the key check's HMACs.
- No one adds an ephemeral container to the controller's pod or to a pod the controller made: one with the engine, router, gate or HAProxy label, one that runs as the controller's, the routers' or the engines' ServiceAccount, one on the host network, or one that mounts the state claim. A pod's ServiceAccount, host network and volumes never change, and no one removes or changes the component label of a pod that carries one of those four, so a relabel does not open the pod either.
- Only the Job controller makes a pod that names a Job as its controller or carries the `job-name` or `batch.kubernetes.io/job-name` label, and no update gives a pod either. The workstation imports an export only from the pod the controller read, by the log's SHA-256, so a pod someone else makes cannot pass for an export Job's pod.
- The volume named `model` follows the allow-lists below, as the controller's own check does, and every container mounts it read-only. Every other volume is a ConfigMap, Secret, emptyDir, projected, downward API or PersistentVolumeClaim volume, so no other pod mounts a host path.

The policy trusts the engine, router, gate and HAProxy labels only on an object whose sender it trusts: a workload the controller's ServiceAccount sends, a ReplicaSet the Deployment controller makes, and a pod the Job, StatefulSet or ReplicaSet controller makes for its owner. Anyone else who sends a pod or workload with those labels is refused, and nobody can add them to an existing pod or take them off one. A pod's spec cannot change after it is created, so an update to a pod is checked only for its images and ephemeral containers. Helm applies the chart's own workloads as the installing user, so none of them carries one of those labels: the direct engines are `direct-engine` pods, which the policy grants nothing.

Admission cannot stop a user who can act as the controller. Kubernetes' `edit` and `admin` roles may impersonate the namespace's ServiceAccounts, request their tokens and exec into pods, so anyone with `edit`, `admin`, `impersonate` or `pods/exec` in the fleet's namespace has the controller's power, including reading the state claim and starting host-network engine pods with `IPC_LOCK`. Those are what the policy leaves open, beside one more: anyone who may create pods or Jobs in the namespace can mount its Secrets as volumes, which the policy allows. Run each fleet in a namespace of its own, give the people who run fleets only the `<release>-fleet-editor` Role there, and keep `edit`, `admin` and exec in that namespace to the people who install the chart.

The routers' NetworkPolicy also admits pods labelled as Prometheus. The chart runs Prometheus, so the policy cannot tie that label to one sender, and anyone who can create pods in the namespace can give a pod it. With `monitoring.enabled` off or `monitoring.serviceMonitors.enabled` set, the NetworkPolicy leaves that label out; scrape with a cluster Prometheus through `networkPolicy.monitoring` instead to close it.

The namespace runs with the Pod Security `privileged` level: the `baseline` level refuses the engine pods' host network and `IPC_LOCK`, and Pod Security cannot exempt single pods. If the cluster enforces `baseline` by default, label the namespace `pod-security.kubernetes.io/enforce=privileged`. The admission policy then enforces the baseline's rules on every other pod.

Helm creates the policy after the controller, and `helm uninstall` keeps the policy and its binding, so they outlive the controller and the workloads a fleet leaves behind. The controller may get both by name, to wait for them before it creates anything. Delete them by hand once the namespace no longer runs a fleet, after the namespace itself: `kubectl delete validatingadmissionpolicybinding <namespace>-narwhal` and `kubectl delete validatingadmissionpolicy <namespace>-narwhal`. `helm uninstall` also keeps the state claim: if the fleet is gone for good, delete the claim, or the namespace, since its run directories hold the salts and the key check's HMACs. Helm applies the policy after the chart's workloads, and the API server takes a few seconds to use a changed policy, so a direct engine that needs a source an install or upgrade adds to the allow-lists is refused until you upgrade again.

`modelVolumeSources` allows only `persistentVolumeClaim` by default. A hostPath also needs a directory in `modelHostPathPrefixes`, an NFS export a server in `modelNfsServers` and a directory in `modelNfsPathPrefixes`, and a CSI volume a driver in `modelCsiDrivers`. Each list is empty by default, which keeps that source off.

The state claim holds every run's salt and the key check's HMACs, so no model volume may reach its storage. The admission policy cannot see where the claim lives, so list no NFS directory that is, holds or lies in the state claim's export, such as the root an NFS subdir provisioner makes claims under, and no CSI driver that can reach it. The controller also reads the NFS export behind its own mount of the state claim, and refuses a fleet whose NFS model volume, or NFS CSI `server` and `share` attributes, is, holds or lies in it. It cannot check a CSI driver's other attributes, or a state claim on storage other than NFS.

## Direct engines

`directEngines` runs engines that start straight from their image, as `narwhal dev` starts them on a host, in place of a fleet's attested engines. They run on CPUs and take no launch plan, no attestation and no gate Jobs, so the fleet that routes over them has no `engine_contract`. The router admits them as it admits the engines of `narwhal dev`. Use them to test the chart or a cluster without GPUs. A production fleet needs the attested engines of a `NarwhalFleet`.

The chart applies them itself, because a `NarwhalFleet` has no direct engines and the controller builds only attested ones. Their pods carry the component label `direct-engine`, use neither the host network nor a capability, and run the `RuntimeDefault` seccomp profile, so the admission policy admits them by its general rules and trusts nothing about them.

`narwhal.deployment.direct_engine_set.direct_values` derives the values from a backend's direct start, which only the llama.cpp backend has. Each pod runs the command that start renders, listening on port 8080 at its pod address, with the model volume read-only at `/model` and the claim `narwhal-engine-shared` at `/narwhal-shared`. Every engine shares that ReadWriteMany claim for the slot files of its KV handoff. The engine's thread count follows its whole-CPU limit. The fleet file's engines, with their URLs `http://engine-<n>.<service>.<namespace>.svc.<cluster domain>:8080`, come from `direct_engine_set.fleet_engines`, and its profiles are nominal, measured as `narwhal deploy run --target local` measures them for llama.cpp engines.

## Values

The released chart needs none of these. Keep any values file you write in the ignored `config/helm/` directory. `values.schema.json` refuses a value of the wrong form.

| Value | Meaning |
| --- | --- |
| `images.narwhal` | The Narwhal image by registry digest, `<repository>@sha256:<hex>`. The controller runs it, and so do the routers, gate Jobs, export Jobs and attestation sidecars it makes |
| `images.host` | The narwhal-host image by registry digest, which the fabric Jobs run `ib_write_bw`, `iperf3` and `ip` from. A fleet's `spec.images.host` replaces it |
| `images.haproxy` | The HAProxy image of the router pair by registry digest, the release's `haproxy:3.4-alpine` by default. A fleet's `spec.images.haproxy` replaces it |
| `images.engines` | Each backend's tested engine image by registry digest, under `vllm`, `sglang` and `trtllm`, as the release manifest's `engines` names them. A fleet's `spec.engines.image` replaces the one of its backend |
| `releaseManifest` | The release manifest a fleet's `spec.release` pins, set with `--set-file releaseManifest=narwhal-release-manifest.json`. The controller refuses such a fleet until this manifest's SHA-256 is the pin, then runs its HAProxy, narwhal-host and engine images wherever the fleet names none. A value that is not a release manifest refuses those fleets alone: the controller logs it at its start and reconciles every other fleet. Empty by default |
| `controller.runAsUser`, `controller.runAsGroup` | The controller's non-root user and group, default 10001. The group owns the run directories on the state volume |
| `controller.keyCheckPeriodSeconds` | Seconds between the controller's checks of the engine API key, default 900. Each check runs a Job; an edit of the fleet or a new `requested-at` annotation also checks it |
| `controller.resources`, `controller.nodeSelector`, `controller.tolerations` | The controller pod's resources and placement |
| `directEngines` | Engines that start directly, from `direct_values` |
| `state.claimName`, `state.storageClassName`, `state.size` | The state claim, default `narwhal-state`, its storage class, which must offer ReadWriteMany, and its size, default `200Gi`. Without a class, the cluster's default StorageClass provisions the claim |
| `haproxy.clusterDomain` | The cluster's DNS domain in the addresses Prometheus scrapes, default `cluster.local` |
| `haproxy.disruptionBudget.enabled` | The PodDisruptionBudget `<release>-haproxy`, which lets a drain or other eviction take one HAProxy pod at a time, default `true` |
| `modelVolumeSources`, `modelHostPathPrefixes`, `modelNfsServers`, `modelNfsPathPrefixes`, `modelCsiDrivers` | The model volume allow-lists, under [Who may write the fleet](#who-may-write-the-fleet) |
| `sidecarUser` | The non-root user each engine pod's attestation sidecar runs as, 10002 by default. It must differ from `controller.runAsUser` and from 10001, the Narwhal image's own user. The sidecar's primary group is `controller.runAsGroup`, which the controller, the routers and every gate Job in the Narwhal image run with, and it shares its published attestation with that group. The controller passes both to the engine pods |
| `runtimeClassNames` | The RuntimeClasses a pod in the namespace may name, such as `["nvidia"]`. Empty by default, which allows only the default runtime |
| `networkPolicy.enabled` | Admit connections to the routers only from HAProxy, the gate Jobs, the other router and Prometheus, default `true` |
| `networkPolicy.monitoring` | More NetworkPolicy peers that may reach the routers, such as a cluster Prometheus's namespace |
| `monitoring` | Prometheus and Grafana, under [Monitoring](#monitoring) |
| `gateway` | A Gateway API `HTTPRoute` or `InferencePool`, under [Gateway](#gateway) |

## Volumes

| Workload | State volume | Other volumes |
| --- | --- | --- |
| Controller | The whole volume, writable, at `/narwhal-state` | Its settings at `/etc/narwhal` |
| Engine pod, from the controller | None. Its records and the sidecar's evidence stay in an emptyDir at `/narwhal-state`, which the sidecar serves to the gate Jobs | The model volume, read-only; the launch files of the sidecar, from a ConfigMap, read-only |
| Gate Job, from the controller | The directories it uses, each by its own subPath; a fabric Job mounts only its own output directory | A discovery Job mounts the model volume read-only at `/model` |
| Direct engine pod | None | The model volume, read-only, and `narwhal-engine-shared` |

## Routers

The controller runs the router pair, `router-0` and `router-1` in the headless Service `routers`, from the fleet's `routers` settings, as it runs the engines.

The routers elect the primary through the Lease `narwhal-router`, as [Electing the primary on Kubernetes](../../../docs/operate/01-Start-Routers.md#electing-the-primary-on-kubernetes) describes. The chart makes the Lease and their ServiceAccount, Role and RoleBinding `narwhal-router`, because the controller holds no RBAC verbs. The Role grants only `get` and `update` on that Lease. RBAC cannot limit a create to one name, so a router that could create its Lease could create any, such as the controller's Lease while it is missing; the chart makes the Lease instead. A deleted router Lease stays gone, and neither router can hold it, until the next `helm upgrade`. Only the router container mounts the ServiceAccount's token. Each router runs as UID 10001 on a read-only root filesystem and writes only its own volume at `/narwhal-router`, an emptyDir unless the fleet's `routers.storageClassName` names a class for a claim, and a `/tmp` scratch directory. It reads its fleet file, profiles and calibration from a ConfigMap the controller writes, and mounts no part of the state claim. [Storage on a lost node](../../../docs/deploy/Kubernetes.md#storage-on-a-lost-node) says why, and which pods keep a ReadWriteMany claim that should be mounted `soft`.

The controller runs HAProxy in front of the routers, one pod for each node the engines run on, up to two, unless the fleet's `haproxy.replicas` sets a count. The pods spread over nodes, and the chart's PodDisruptionBudget keeps a drain from taking both at once. HAProxy forwards only `POST /v1/completions`, `POST /v1/chat/completions`, `GET /v1/models`, `GET /health`, `GET /ready` and `GET /narwhal/targets`, and answers 404 to every other route. The NetworkPolicy `<release>-routers` admits connections to the routers' port 8000 only from HAProxy, the gate Jobs, the other router, the chart's Prometheus and the peers in `networkPolicy.monitoring`, and with `gateway.mode: inferencePool` from `gateway.peers`, so the control routes are reachable only from those. A NetworkPolicy matches pods by label and cannot check who made a pod; [Who may write the fleet](#who-may-write-the-fleet) states which labels the admission policy reserves. A NetworkPolicy needs a network plugin that enforces it.

## Gateway

`gateway.mode` serves the fleet through a Gateway API Gateway the cluster already runs. Both modes render the `HTTPRoute` `<release>`, attached to the Gateways in `gateway.parentRefs`, whose matches are the routes HAProxy forwards, by method and exact path. The chart reads them from `files/serving-routes.json`, a link to `src/narwhal/deployment/serving-routes.json`, from which `narwhal.deployment.balancer` renders HAProxy's route filter. Every other path, `/narwhal/*` among them, gets 404 at the Gateway.

- `httpRoute`: the route's backend is the Service `haproxy`.
- `inferencePool`: the route's backend is the `InferencePool` `<release>` (`inference.networking.k8s.io/v1`), which selects the router pods on port 8000. Its endpoint picker, the Deployment and Service `<release>-endpoint-picker`, sends each request to the router that holds the Lease `narwhal-router`, while that router's pod is Ready. While none is, it holds the request for up to `gateway.endpointPicker.holdSeconds`, then answers 503. The pool's `failureMode` is `FailClose`. The picker runs `python -m narwhal.gateway.cli` from `images.narwhal` as UID 10001 on a read-only root filesystem, with no capabilities and no Secret. Its Role grants get and watch on the Lease and on the pods `router-0` and `router-1`, by name. Its NetworkPolicy admits `gateway.peers` to its gRPC port, 9002, and monitoring to its metrics port, 9090, and the routers' NetworkPolicy admits `gateway.peers` to port 8000. With `monitoring.serviceMonitors.enabled`, the PodMonitor `<release>-endpoint-picker` scrapes it.

Tested with Istio 1.32.0 on the Gateway API v1.7.0 standard-channel CRDs and the Inference Extension v1.6.2 `InferencePool` CRD. [Serving through a Gateway](https://athrael-soju.github.io/Narwhal/deploy/Kubernetes/#serving-through-a-gateway) gives the setup of each mode and routing by model name.

| Value | Meaning |
| --- | --- |
| `gateway.mode` | `""` (default), `httpRoute` or `inferencePool` |
| `gateway.parentRefs` | The route's `parentRefs`, such as `[{"name": "inference", "namespace": "gateway"}]`. Required with a mode |
| `gateway.hostnames` | The route's hostnames. Empty matches every hostname of the listener |
| `gateway.headers` | Header matches every route also needs, such as `[{"name": "X-Gateway-Model-Name", "value": "<model>"}]` |
| `gateway.peers` | NetworkPolicy peers that select the Gateway's pods. Required with `inferencePool` while `networkPolicy.enabled` is set |
| `gateway.endpointPicker.replicas` | The picker's pods, default 2 |
| `gateway.endpointPicker.leaseSafetyMargin` | Default 1. The picker stops picking a holder whose Lease it has not seen renewed for the Lease's duration less this margin and half a second, the time it allows for a renewal to reach it. The controller refuses a fleet whose routers' `--lease-safety-margin` (1 unless `spec.routers.args` sets it) is larger, since the picker would then keep sending requests to a holder that has fenced itself |
| `gateway.endpointPicker.holdSeconds` | Seconds the picker holds a request while no ready router holds the Lease before it answers 503, default 10, the window HAProxy holds a request for |
| `gateway.endpointPicker.resources`, `nodeSelector`, `tolerations` | The picker pods' resources and placement |

## Monitoring

By default, the chart runs Prometheus and Grafana from the files `make observe` stages: [`prometheus.yml`](../../../src/narwhal/observability/stack/prometheus.yml), [`prometheus-alerts.yml`](../../../src/narwhal/observability/stack/prometheus-alerts.yml) and the Grafana provisioning under [`src/narwhal/observability/stack/grafana`](../../../src/narwhal/observability/stack/grafana). The chart links them from `files/observability/`, so there is one copy, and a chart test fails when the mounted files differ from what `make observe` stages for the same routers.

Prometheus scrapes `router-0` and `router-1` by their pod DNS names and reads the engine targets from `/narwhal/targets` through the Service `haproxy`, which reaches the active router. Each engine is scraped once, as `make observe` does for a router pair, and the alert rules and dashboard read the pair as they do there. Prometheus also scrapes each engine pod's attestation sidecar at `engine-<n>.engines.<namespace>.svc:<attestation port>`, for the kubelet restart counts of the pod's containers and the `NarwhalHostDown` alert. The controller lists the sidecars from the engines `discover` derived, in the ConfigMap `sidecar-targets` that Prometheus mounts as its `sidecars.json`, so a sidecar whose node is down stays a target. Until `discover` has passed, the ConfigMap does not exist and Prometheus scrapes no sidecar. Every series gets the `fleet` label. The Services `prometheus` (port 9090) and `grafana` (port 3000) serve them in the namespace. Grafana asks everyone to sign in unless `monitoring.grafana.anonymous` is set, which lets anyone who reaches it view the dashboards, as under `make observe`. It runs without the image renderer.

The chart holds the dashboard rendered, at `files/observability/grafana-narwhal.json`: the one `make observe` stages, with the queries of every engine backend. `tools/maintenance/crd_schema.py` writes it, and a unit test fails while it differs from what `make observe` renders.

| Value | Meaning |
| --- | --- |
| `monitoring.enabled` | Run Prometheus and Grafana, default `true` |
| `monitoring.fleet` | The `fleet` label of every series, so one Prometheus and one dashboard can hold several fleets. Default: the release name |
| `monitoring.alertmanagerUrl` | The Alertmanager that the chart's Prometheus sends alerts to, `http(s)://HOST:PORT` with an optional path. Without one, alerts show only on the Prometheus alerts page. Refused with `monitoring.serviceMonitors.enabled`, where the cluster's Prometheus sends the alerts to the Alertmanager its own configuration names |
| `monitoring.prometheus.image`, `monitoring.grafana.image` | The images by registry digest, the release's Prometheus v3.16.0 and Grafana 13.3.2 by default |
| `monitoring.grafana.admin` | `{"secretName", "userKey", "passwordKey"}`: a Secret you made that holds the Grafana admin login, and its keys for the user name and the password, all three. Without it, the controller creates `grafana-admin`, as under [Controller](#controller) |
| `monitoring.grafana.anonymous` | Let anyone who reaches Grafana view the dashboards without signing in, default `false` |
| `monitoring.prometheus.storage`, `monitoring.grafana.storage` | `{"storageClassName", "size"}` for a ReadWriteOnce data claim. Without one, the data lasts only as long as the pod |
| `monitoring.prometheus.resources`, `monitoring.grafana.resources` | Container `requests` and `limits` |
| `monitoring.prometheus.nodeSelector`, `monitoring.prometheus.tolerations`, `monitoring.prometheus.affinity` | Where the Prometheus pod runs. Without an `affinity`, it avoids the routers' nodes where another node can take it, so losing the active router's node does not also stop the alerts about it. An `affinity` replaces that default |
| `monitoring.serviceMonitors.enabled` | Leave Prometheus to the cluster's Prometheus Operator, default `false` |
| `monitoring.serviceMonitors.labels` | Labels for the monitors and the `PrometheusRule`, which the cluster's Prometheus selects them by |
| `monitoring.dashboardConfigMap.enabled` | Leave Grafana to the cluster, default `false` |
| `monitoring.dashboardConfigMap.label`, `monitoring.dashboardConfigMap.labelValue` | The label the Grafana dashboard sidecar watches, default `grafana_dashboard: "1"` |

Prometheus keeps 30 days of samples, as under `make observe`. A changed configuration or dashboard restarts the pod that reads it.

### The cluster's Prometheus and Grafana

On a cluster that already runs the Prometheus Operator and Grafana, such as kube-prometheus-stack, the chart can leave both to them. The chart is tested with kube-prometheus-stack 94.2.2 (Prometheus Operator v0.95.2, Prometheus v3.16.0, Grafana 13.3.2), installed as the release `kps`:

```bash
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm install kps prometheus-community/kube-prometheus-stack --version 94.2.2 \
  --namespace monitoring --create-namespace
```

Its defaults select monitors labelled `release: kps` in every namespace, and its dashboard sidecar searches every namespace. Install the narwhal chart with labels that match, and admit the `monitoring` namespace to the routers in `networkPolicy.monitoring`:

```bash
helm upgrade --install narwhal oci://ghcr.io/athrael-soju/charts/narwhal --version <version> \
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
| `PodMonitor` `<release>-sidecars` | The container `attestation` of each engine pod, at `engine-<n>.engines.<namespace>.svc:<attestation port>`. The controller sets the port in the pod's `narwhal.example.com/attestation-port` annotation as it pins the pod to its node, and a pod without it gives no target. The admission policy lets only the controller set the annotation |
| `ScrapeConfig` `<release>-engines` | The engines that `/narwhal/targets` lists, read through the Service `haproxy` on port 8000 |
| `PrometheusRule` `<release>-alerts` | The rules of `prometheus-alerts.yml`, unchanged |

The `ServiceMonitor` selects the routers the controller builds by the labels `app.kubernetes.io/name: narwhal` and `app.kubernetes.io/component: router`, and by the Service and port names above. The `PodMonitor` selects the engine pods by `app.kubernetes.io/component: engine` and their container `attestation`. `src/narwhal/deployment/kubernetes_objects.py` gives the objects those labels and names, and a chart test fails when the two drift apart. HAProxy serves no metrics of its own, so Prometheus reads only the engine targets through it.

Each target gets the job name, address and `fleet` label the bundled Prometheus gives it, and the 5-second scrape interval of `prometheus.yml`, which the router rules need: they count only samples of the last 30 seconds. The alert rules and the dashboard therefore read the same series as under the bundled stack. The Prometheus Operator also adds a `namespace` label to the router and sidecar series; the engine series from the `ScrapeConfig` carry none.

The cluster's Prometheus picks up the objects whose labels match its `serviceMonitorSelector`, `podMonitorSelector` (for the endpoint picker), `scrapeConfigSelector` and `ruleSelector`, so put those labels in `monitoring.serviceMonitors.labels`. `ScrapeConfig` is a `v1alpha1` kind, and a Prometheus without a `scrapeConfigSelector` scrapes no engine. The routers' NetworkPolicy admits the cluster's Prometheus only through `networkPolicy.monitoring`.

Several fleets can share one Prometheus: each series carries its fleet's `fleet` label, and every rule matches and aggregates within one fleet. Each release's `PrometheusRule` holds the same rules, so each raises the same alerts for every fleet, and Alertmanager merges the identical ones.

With `monitoring.dashboardConfigMap.enabled`, the chart runs no Grafana. It renders the chart's dashboard as the ConfigMap `<release>-dashboard`, labelled for the Grafana dashboard sidecar. The dashboard is in Grafana's v2 dashboard format, which the cluster's Grafana must read, as the Grafana 13 of `make observe` does. Pick the cluster's Prometheus in the dashboard's data source variable.

## Checking the chart

`make chart-check` installs the pinned helm and kubeconform into `local/bin`, renders the chart with no values but the release's image stamps, as the released chart installs, for a release with every optional value set, for the same release with the cluster's Prometheus and Grafana, behind a Gateway in each mode, and for one with direct engines. It validates the manifests against the Kubernetes API schemas and the Prometheus Operator v0.95.2 CRDs that `tools/maintenance/operator_schemas.py` pins, and runs `tests/deployment/test_helm_chart.py`.

`python -m tests.deployment.chart_live --kubeconfig <file> --namespace <ns> --release <name>` checks an installed release against an API server: what the controller's Role and ClusterRole grant and refuse, the objects the controller builds and the pods the admission policy must refuse, and its model volume rules against the controller's. With `--lifecycle <chart> <values> --upgrade-set <key>=<value>`, it first uninstalls the release, then installs, upgrades, uninstalls and installs it again with the admission policy in place, and checks each time that every workload the chart applies makes its pods.

`make chart-e2e` installs the pinned kind and kubectl as well, and runs the chart and the fleet controller on a kind cluster with a control plane and two workers. It builds the Narwhal image from the repository's `Dockerfile` and downloads the default `narwhal dev` template's model into `local/cache/chart-e2e/`. The workers advertise fake GPU and RDMA resources, and the test applies a `NarwhalFleet` with `kubectl apply --server-side` and nothing else. Without real GPUs the controller cannot pass `discover`, so the test checks the stages it reaches: the fleet becomes Ready up to `access`, neither the fleet nor the chart drifts, an edit reruns only the stages its input affects, a restarted controller adopts the running discovery Jobs without duplicating them, `spec.stopped` deletes the workloads and keeps the volumes, the admission policy refuses a namespace editor's forged engine pod, and deleting the fleet leaves its objects to garbage collection. It also checks that the API server stores the Prometheus Operator objects.

The serving checks run on two llama.cpp direct engines. The router pair and HAProxy come from the controller's own builders, sent as its ServiceAccount, because the controller builds them only at `router-start`. The routers must run on separate workers, mount no ReadWriteMany claim, and answer 401 to `POST /narwhal/engines` without the control token. Under a steady stream of completions through the Service `haproxy`, the test deletes the router pod that holds the Lease. It fails unless the other router takes the Lease, every request succeeds and no request waits longer than the 10 seconds HAProxy holds one. It then pauses the worker the controller does not run on, as a node that stops answering, and fails unless the Service `haproxy` drops that worker's HAProxy pod once the node is NotReady, every request through HAProxy succeeds, a new HAProxy pod starts on the other worker and the fleet's `EngineNodesReady` condition names the paused node. Each check prints one JSON line. The test needs Docker and about 3 GB of free memory, since its three kind nodes peak at about 2.6 GiB, takes about six minutes, and deletes its cluster and image at the end.
