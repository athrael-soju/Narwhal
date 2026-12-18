---
description: Connect Narwhal to an existing Prometheus Operator and Grafana stack, route alerts to Alertmanager, and scrape NVIDIA DCGM GPU metrics.
type: guide
---

# Prometheus Operator and DCGM

Connect a Narwhal fleet to an existing Prometheus Operator stack (`kube-prometheus-stack`), send alerts to Alertmanager, and scrape GPU utilization, memory, and power from the NVIDIA Data Center GPU Manager (DCGM) exporter.

For Narwhal's bundled Prometheus and Grafana stack, see [Setting up monitoring](../observe/monitoring.md). For dashboard panels, see [Reading the dashboard](../observe/dashboard.md). For alert expressions, see [Alert rules](../reference/telemetry/alerts.md).

## Prerequisites

- **Prometheus Operator**: A Kubernetes cluster running the Prometheus Operator and Grafana dashboard sidecar, plus `helm` and `kubectl` access to the fleet namespace.
- **Alertmanager**: A reachable Alertmanager instance on your network.
- **DCGM exporter**: Docker on each SSH engine host, or the NVIDIA GPU Operator running DCGM exporter pods on Kubernetes.

## Use the cluster's Prometheus and Grafana

On a cluster that runs the Prometheus Operator and Grafana, the chart can leave both to them. With `monitoring.serviceMonitors.enabled`, the chart runs no Prometheus and renders `ServiceMonitor`, `PodMonitor`, `ScrapeConfig` and `PrometheusRule` objects. With `monitoring.dashboardConfigMap.enabled`, it runs no Grafana and renders the dashboard as a ConfigMap for the Grafana dashboard sidecar. `monitoring.serviceMonitors` needs `monitoring.dashboardConfigMap`, because the chart's Grafana reads only the chart's Prometheus.

The tested setup is kube-prometheus-stack 94.2.2 with Prometheus v3.16.0 and Grafana 13.3.2. Its Prometheus selects monitors by the label `release: <helm release name>` in every namespace, and its dashboard sidecar searches every namespace.

This command upgrades a narwhal release for a kube-prometheus-stack release named `kps` in the namespace `monitoring`:

```bash
helm upgrade --install narwhal oci://ghcr.io/narwhal-inference/charts/narwhal --version <version> \
  --namespace <namespace> --reset-then-reuse-values \
  --set monitoring.serviceMonitors.enabled=true \
  --set monitoring.serviceMonitors.labels.release=kps \
  --set monitoring.dashboardConfigMap.enabled=true \
  --set-json 'networkPolicy.monitoring=[{"namespaceSelector":{"matchLabels":{"kubernetes.io/metadata.name":"monitoring"}}}]'
```

`networkPolicy.monitoring` admits the cluster's Prometheus to the routers. The `ServiceMonitor` and the `ScrapeConfig` send the control token from the Secret in `monitoring.controlTokenSecret`, which the Prometheus Operator reads in the fleet's namespace. In Grafana, choose the cluster's Prometheus in the **Data source** variable of the dashboard.

While no router is serving, the cluster's Prometheus reports the warning `PrometheusSDRefreshFailure` with `no such host` for the engines' `ScrapeConfig`. The warning clears about 10 minutes after HAProxy responds.

The fleet's Prometheus scrapes only the fleet and, with `monitoring.gpuMetrics.enabled`, its [engine GPUs](#scrape-the-engine-gpus). Node GPU health, volume usage and Job outcomes come from the cluster's own monitoring, such as a GPU exporter, the kubelet volume statistics and kube-state-metrics.

For the complete monitoring value reference and the objects that each value renders, see [Helm chart values](../reference/configuration/helm-values.md).

## Send alerts to Alertmanager

Without an Alertmanager, firing alerts show only on the `/alerts` page of Prometheus and in the dashboard. Narwhal does not deploy Alertmanager or configure alert notifications.

### On SSH hosts

Set `spec.ssh.monitoring.alertmanagerUrl` to the URL of your Alertmanager, as `http(s)://HOST:PORT` with an optional path:

```yaml
spec:
  ssh:
    monitoring:
      alertmanagerUrl: http://alertmanager.example.com:9093
```

Run `narwhal deploy run` again. The changed setting reruns the stages that depend on it, and Prometheus restarts with the new configuration.

### On Kubernetes

Set the chart value `monitoring.alertmanagerUrl`. The chart refuses the value together with `monitoring.serviceMonitors.enabled`, because the cluster's Prometheus then sends the alerts to the Alertmanager of its own configuration.

### Configure the watchdog route

In your Alertmanager, route `NarwhalWatchdog` to a dead man's switch. The rule always fires, so the switch notifies you when the alert stops arriving, for example because Prometheus or its host is down. See [Alert rules](../reference/telemetry/alerts.md).

## Scrape the engine GPUs

Prometheus can scrape the utilization, memory and power of each engine's GPUs from the NVIDIA Data Center GPU Manager (DCGM) exporter. The dashboard shows all three in the **GPUs** row, and utilization and power in the **Engines** row, under the current or earlier exporter metric names.

The exporter collects every 30 seconds by default. Set its collect interval to 1 second, with `-c 1000` or the `DCGM_EXPORTER_INTERVAL` variable, so the panels follow changes in load.

### On SSH hosts

Start the exporter on each engine host. Pin its image by digest, and publish its port only on the host address in each engine's URL, which the primary router host reaches:

```bash
docker run -d --name dcgm-exporter --restart unless-stopped --gpus all \
  -p <engine address>:9400:9400 \
  nvcr.io/nvidia/k8s/dcgm-exporter@sha256:<digest> -c 1000
```

Set the port in the fleet file and run `narwhal deploy run` again:

```yaml
spec:
  ssh:
    monitoring:
      gpuExporterPort: 9400
```

The `monitoring` stage gives the `gpus` scrape job one target for each GPU of each engine, from the GPU UUIDs that `discover` recorded, and Prometheus keeps only the series of each target's GPU. The stage fails for an engine without an NVIDIA GPU UUID, and prints a warning for a GPU whose target is down or whose exporter omits its utilization.

### On Kubernetes

With the chart's Prometheus, on a cluster where the NVIDIA GPU Operator runs the DCGM exporter, the Helm user needs to read pods and create a Role and RoleBinding in the exporter's namespace.

!!! warning

    With `monitoring.gpuMetrics.enabled` and the chart's Prometheus, anyone who can create a pod or a workload such as a Deployment in the fleet's namespace, or open a shell in the Prometheus pod, can read the pods in the exporter's namespace.

Set `monitoring.gpuMetrics.enabled` to `true`. Prometheus then keeps the exporter's series for the fleet's engine pods. The defaults match the GPU Operator: namespace `gpu-operator`, pod label `app: nvidia-dcgm-exporter`, and port name `metrics`. To select exporter pods by other labels, set `monitoring.gpuMetrics.podLabels`. To set the collect interval, add `DCGM_EXPORTER_INTERVAL` set to `1000` under `spec.dcgmExporter.env` in the GPU Operator's ClusterPolicy.

With `monitoring.serviceMonitors.enabled`, the chart renders a `PodMonitor` for the exporter pods in place of the scrape job and Role, and the cluster's Prometheus needs to read those pods.

### On a manually started fleet

Pass `--engine-gpu` or set `NARWHAL_ENGINE_GPUS` as `IID=UUID@ORIGIN` (comma-separated) when starting the stack with `narwhal.observability.stack.start.cli`. See [Monitor a manually started fleet](../observe/monitoring.md#monitor-a-manually-started-fleet).
