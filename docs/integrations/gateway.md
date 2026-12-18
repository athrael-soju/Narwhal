---
description: Serve a Kubernetes fleet through a Gateway API Gateway, as an HTTPRoute to HAProxy or as an Inference Extension pool with the endpoint picker.
type: guide
---

# Gateway API and Istio

Use the Helm chart's `gateway` values to expose an existing Kubernetes fleet through a Gateway API Gateway that the cluster already runs. No deployment stage is required.

For the fleet itself, see [Deploying to Kubernetes](../deploy/kubernetes.md). For the complete `gateway` value reference, see [Helm chart values](../reference/configuration/helm-values.md).

## Prerequisites

- Deploy a fleet that is ready to serve inference requests, as in [Deploying to Kubernetes](../deploy/kubernetes.md).
- Run a Gateway API implementation in the cluster. The chart is tested with Istio 1.32.0, the Gateway API v1.7.0 standard-channel custom resource definitions (CRDs) and the Inference Extension v1.6.2 `InferencePool` CRD.
- Use a workstation with `helm`, `kubectl` and, for Istio, `istioctl`.

## Choose a mode

`gateway.mode` accepts one of two values. In both modes you supply the Gateway and specify it in `gateway.parentRefs`, and the chart renders the `HTTPRoute` `<release>`:

| Mode | You supply | The chart creates | Path of a request |
| --- | --- | --- | --- |
| `httpRoute` | A Gateway that accepts routes from the namespace of the fleet | The `HTTPRoute` with the Service `haproxy` on port 8000 as its backend | Gateway, HAProxy, primary |
| `inferencePool` | A Gateway whose implementation supports the Gateway API Inference Extension, the `InferencePool` CRD and, with `networkPolicy.enabled`, the Gateway's pods in `gateway.peers` | The `HTTPRoute` with the `InferencePool` `<release>` as its backend, the pool itself, which selects the two router pods, and the Deployment, Service, ServiceAccount, Role and RoleBinding `<release>-endpoint-picker`, with a NetworkPolicy under `networkPolicy.enabled` and a PodMonitor under `monitoring.serviceMonitors.enabled` | The Gateway forwards requests directly to the router selected by the endpoint picker, bypassing HAProxy |

The `HTTPRoute` matches the following HTTP methods and exact paths. The Gateway returns HTTP 404 for every other path, `/narwhal/*` included:

| Method | Path |
| --- | --- |
| `POST` | `/v1/completions` |
| `POST` | `/v1/chat/completions` |
| `GET` | `/v1/models` |
| `GET` | `/health` |
| `GET` | `/ready` |

## Prepare the Gateway

Skip this section when the cluster already runs a Gateway that accepts routes from the namespace of the fleet.

### Install the Gateway API and Istio

Install the Gateway API CRDs and Istio with the minimal profile:

```bash
kubectl apply --server-side -f https://github.com/kubernetes-sigs/gateway-api/releases/download/v1.7.0/standard-install.yaml
istioctl install -y --set profile=minimal
```

For the `inferencePool` mode, also install the `InferencePool` CRD, and install Istio with the Inference Extension turned on and its default retries turned off:

```bash
kubectl apply --server-side -f https://github.com/kubernetes-sigs/gateway-api-inference-extension/releases/download/v1.6.2/v1-manifests.yaml
istioctl install -y --set profile=minimal \
  --set values.pilot.env.ENABLE_GATEWAY_API_INFERENCE_EXTENSION=true \
  --set meshConfig.defaultHttpRetryPolicy.attempts=0
```

`meshConfig.defaultHttpRetryPolicy.attempts=0` disables Istio's default HTTP retries, which would send a retried request to a router other than the one selected by the endpoint picker.

### Create the Gateway

Create a namespace, a TLS Secret containing the certificate and private key for the serving hostname, and a Gateway using the `istio` GatewayClass. The Gateway has an HTTPS listener on port 443 that terminates TLS with the Secret and an HTTP listener on port 80. Both accept routes from all namespaces:

```bash
kubectl create namespace gateway
kubectl create secret tls inference-tls --namespace gateway \
  --cert inference.crt --key inference.key
kubectl apply -f - <<'EOF'
apiVersion: gateway.networking.k8s.io/v1
kind: Gateway
metadata:
  name: inference
  namespace: gateway
spec:
  gatewayClassName: istio
  listeners:
    - name: https
      port: 443
      protocol: HTTPS
      tls:
        mode: Terminate
        certificateRefs:
          - name: inference-tls
      allowedRoutes:
        namespaces:
          from: All
    - name: http
      port: 80
      protocol: HTTP
      allowedRoutes:
        namespaces:
          from: All
EOF
```

To serve only over TLS, omit the `http` listener, or attach the route to the `https` listener alone with `"sectionName":"https"` in `gateway.parentRefs`.

Istio creates a Service of type `LoadBalancer` for the Gateway. On a cluster without a load balancer, the Gateway reports `Programmed=False` with the reason `AddressNotAssigned`, and the cluster IP of the Service still serves the routes. To get a `ClusterIP` Service, annotate the Gateway with `networking.istio.io/service-type: ClusterIP`.

## Attach the fleet

### Route to HAProxy

`gateway.parentRefs` lists the Gateways, or their listeners, that the route attaches to. This command upgrades the release `narwhal` with the `httpRoute` mode and keeps its other values:

```bash
helm upgrade narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace narwhal --reset-then-reuse-values \
  --set gateway.mode=httpRoute \
  --set-json 'gateway.parentRefs=[{"name":"inference","namespace":"gateway"}]'
```

Use the chart version that the release already runs. To limit the route to some hostnames of the listener, set `gateway.hostnames`.

### Route to the router pool

With `networkPolicy.enabled`, which is the default, the `inferencePool` mode also needs `gateway.peers`. The NetworkPolicies of the routers and of the endpoint picker admit the Gateway's pods only from those peers, and the chart refuses to render without them.

This command upgrades the release with the `inferencePool` mode and admits the pods of the Gateway `inference`:

```bash
helm upgrade narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace narwhal --reset-then-reuse-values \
  --set gateway.mode=inferencePool \
  --set-json 'gateway.parentRefs=[{"name":"inference","namespace":"gateway"}]' \
  --set-json 'gateway.peers=[{"namespaceSelector":{"matchLabels":{"kubernetes.io/metadata.name":"gateway"}},"podSelector":{"matchLabels":{"gateway.networking.k8s.io/gateway-name":"inference"}}}]'
```

The chart renders the `InferencePool` `<release>`, which selects the router pods on port 8000, and the Deployment and Service `<release>-endpoint-picker`. The picker runs `python -m narwhal.gateway.cli` from the Narwhal image and serves an Envoy `ext_proc` gRPC service on port 9002 and its metrics on port 9090. See [Module commands](../reference/cli/modules.md) for its options.

## How the endpoint picker chooses a router

The picker watches the Lease `narwhal-router` and the pods `router-0` and `router-1`. It sends each request to the router that holds the Lease while that router's pod is Ready.

While no ready router holds the Lease, the picker waits with the request for up to `gateway.endpointPicker.holdSeconds`, 10 by default, and then returns HTTP 503. The pool's `failureMode` is `FailClose`, so the Gateway refuses requests while the picker is unreachable.

The picker stops picking a holder once it has seen no renewal of the Lease for the Lease's duration less `gateway.endpointPicker.leaseSafetyMargin` and half a second. The controller refuses a fleet whose routers run with a larger `--lease-safety-margin` than that value. Both default to 1 second, so change `gateway.endpointPicker.leaseSafetyMargin` together with a `--lease-safety-margin` in `spec.routers.args`.

For the lease, see [Router lease and failover](../concepts/router-failover.md). For the picker's metrics, see [Deployment and process metrics](../reference/telemetry/process-metrics.md).

## Check the route

Read the route's status:

```bash
kubectl get httproute narwhal --namespace narwhal
```

Read the address of the Gateway's Service:

```bash
kubectl get service --namespace gateway
```

From a host that can reach that address, check through the Gateway that the fleet is ready:

```bash
curl -fsS http://<gateway address>/ready
```

## Route by model name

`gateway.headers` adds header matches that every rule of the route also needs, such as `[{"name": "X-Gateway-Model-Name", "value": "<served model>"}]`. Use it on a Gateway that serves several fleets, each with its own route.

The model name of a request is in its JSON body, which an `HTTPRoute` match cannot read. The Gateway therefore needs a body-based router that copies the model name into the header. Routing by model name across several pools is not part of the tested setup.
