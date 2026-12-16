---
description: Run Prometheus and Grafana for a fleet on SSH hosts, on Kubernetes or beside a manually started fleet, send alerts to Alertmanager and scrape the measurement tools and engine GPUs.
type: guide
---

# Setting up monitoring

Narwhal provides a monitoring stack consisting of Prometheus, Grafana, scrape configuration, alert rules and dashboards. The installation procedure depends on the deployment target:

| Fleet | Prometheus and Grafana are started by | Manual configuration |
| --- | --- | --- |
| [On SSH hosts](#monitor-a-fleet-on-ssh-hosts) | The `monitoring` stage of `narwhal deploy run` | Reaching the stack and naming an Alertmanager |
| [On Kubernetes](#monitor-a-fleet-on-kubernetes) | The Helm chart, or the cluster's own Prometheus Operator and Grafana | Reaching the stack, naming an Alertmanager and choosing between the two |
| [Local, or manually started](#monitor-a-manually-started-fleet) | You, with `make observe` | Starting the stack and naming its targets |

For the panels, see [Reading the dashboard](dashboard.md). For the alerts, see [Alert rules](../reference/telemetry/alerts.md).

## Prerequisites

- SSH hosts: a deployed fleet and its run directory.
- Kubernetes: `kubectl` and `helm` access to the fleet namespace.

## Monitor a fleet on SSH hosts

The `monitoring` stage of `narwhal deploy run` starts Prometheus, Grafana and the Grafana image renderer using Docker Compose on the primary router host. Prometheus scrapes both routers of a pair, the engines that the router lists at `/narwhal/targets`, each attestation sidecar and the lease witness of a router pair. Prometheus retains metrics for 30 days.

Prometheus sends the control token with each router scrape and each read of `/narwhal/targets`, and sends no token to the engines, the sidecars or the witness. The stage writes the token to `runs/observability/mounts/prometheus/router-token` in the run's directory on the host, where `mounts` has mode 0700.

### Open Grafana

By default, Prometheus listens on `127.0.0.1:9090` and Grafana on `127.0.0.1:3000` of the router host. This command forwards both ports to the workstation until you interrupt it:

```bash
narwhal deploy tunnel --forward 3000:3000 --forward 9090:9090
```

Open `http://127.0.0.1:3000/d/narwhal-router/narwhal-orchestrator` for the dashboard. Anonymous dashboard access is enabled when Grafana is bound to a loopback address.

!!! warning

    Binding Prometheus to a non-loopback address exposes fleet metrics and scrape targets to any host that can reach the port. Keep the default loopback address with `narwhal deploy tunnel`, or restrict the port with a firewall.

To listen on other addresses, set `spec.ssh.monitoring.grafanaBindAddress` and `spec.ssh.monitoring.prometheusListenAddress` in the fleet file and run `narwhal deploy run` again. Grafana always listens on port 3000. On a non-loopback address, Grafana requires sign-in as `admin`, with the password in `~/Narwhal-deploy/<run_id>/runs/observability/grafana-admin-password` on the primary router host, where `<run_id>` is the run that started the stack. See [SSH target](../reference/configuration/ssh.md).

### Check the scrape

With the tunnel open, list the scrape targets of Prometheus:

```bash
curl -fsS http://127.0.0.1:9090/api/v1/targets
```

Each entry of `activeTargets` gives its scrape job in `scrapePool` and its scrape status in `health`. The jobs are `narwhal-router`, `engines` and `sidecars`, with `narwhal-witness` for a router pair and `gpus` for [engine GPUs](#scrape-the-engine-gpus). `health` is `up` after a successful scrape, and a failed scrape records its error in `lastError`.

### Send alerts to an Alertmanager

Without an Alertmanager, firing alerts show only on the `/alerts` page of Prometheus and in the dashboard. Narwhal does not deploy Alertmanager or configure alert notifications.

Set `spec.ssh.monitoring.alertmanagerUrl` to the URL of your Alertmanager, as `http(s)://HOST:PORT` with an optional path:

```yaml
spec:
  ssh:
    monitoring:
      alertmanagerUrl: http://alertmanager.example:9093
```

Run `narwhal deploy run` again. The changed setting reruns the stages that depend on it, and Prometheus restarts with the new configuration.

In your Alertmanager, route `NarwhalWatchdog` to a dead man's switch. The rule always fires, so the switch notifies you when the alert stops arriving, for example because Prometheus or its host is down. See [Alert rules](../reference/telemetry/alerts.md).

### Render the dashboard as an image

Grafana renders a dashboard or a panel to an image through the renderer, at the path `/render/d/narwhal-router/narwhal-orchestrator`. The renderer's default maximum image height, set by `BROWSER_MAX_HEIGHT`, is 3,000 pixels. At a width of 1,600 pixels, the complete dashboard is about 3,800 pixels high and exceeds that limit, so a render of the whole dashboard stops in the **Deployment** row. Render the lower rows as single panels.

## Monitor a fleet on Kubernetes

With its default values, the Helm chart starts Prometheus and Grafana in the namespace of the fleet, as the Services `prometheus` on port 9090 and `grafana` on port 3000. The Helm chart deploys Grafana without the image renderer. To leave both to the cluster's own monitoring instead, see [Use the cluster's Prometheus and Grafana](#use-the-clusters-prometheus-and-grafana).

### Open Grafana

Forward the Grafana Service to the workstation:

```bash
kubectl port-forward --address 127.0.0.1 --namespace <namespace> svc/grafana 13000:3000
```

Grafana requires authentication unless `monitoring.grafana.anonymous` is enabled. If `monitoring.grafana.admin` is not configured, the controller creates the `grafana-admin` Secret with the username `admin`. This command prints its password:

```bash
kubectl get secret grafana-admin --namespace <namespace> -o jsonpath='{.data.password}' | base64 -d
```

### Check the scrape

Forward the Prometheus port to the workstation:

```bash
kubectl port-forward --address 127.0.0.1 --namespace <namespace> svc/prometheus 19090:9090
```

In a second terminal, list the targets:

```bash
curl -fsS http://127.0.0.1:19090/api/v1/targets
```

After a successful scrape, each entry in `activeTargets` has `health: "up"` and names its scrape job in `scrapePool`.

### Give Prometheus the control token

The routers' `/metrics` and `/narwhal/targets` need the control token. The chart's Prometheus mounts it from the Secret in `monitoring.controlTokenSecret`, by default `narwhal-router-token`, key `token`, which the controller generates for a fleet without `spec.controlTokenSecret`. When the fleet specifies its own Secret in `spec.controlTokenSecret`, set `monitoring.controlTokenSecret` to the same name and key. Until Prometheus can read that Secret, it sends no request to the routers: the router targets report `unable to read authorization credentials` in `lastError`, and Prometheus has no engine targets.

### Send alerts to an Alertmanager

Set the chart value `monitoring.alertmanagerUrl`. The chart refuses the value together with `monitoring.serviceMonitors.enabled`, because the cluster's Prometheus then sends the alerts to the Alertmanager of its own configuration. Route `NarwhalWatchdog` to a dead man's switch, as on [SSH hosts](#send-alerts-to-an-alertmanager).

### Use the cluster's Prometheus and Grafana

On a cluster that runs the Prometheus Operator and Grafana, the chart can leave both to them. With `monitoring.serviceMonitors.enabled`, the chart runs no Prometheus and renders `ServiceMonitor`, `PodMonitor`, `ScrapeConfig` and `PrometheusRule` objects. With `monitoring.dashboardConfigMap.enabled`, it runs no Grafana and renders the dashboard as a ConfigMap for the Grafana dashboard sidecar. `monitoring.serviceMonitors` needs `monitoring.dashboardConfigMap`, because the chart's Grafana reads only the chart's Prometheus.

The tested setup is kube-prometheus-stack 94.2.2 with Prometheus v3.16.0 and Grafana 13.3.2. Its Prometheus selects monitors by the label `release: <helm release name>` in every namespace, and its dashboard sidecar searches every namespace.

This command upgrades a narwhal release for a kube-prometheus-stack release named `kps` in the namespace `monitoring`:

```bash
helm upgrade --install narwhal oci://ghcr.io/athrael-soju/charts/narwhal --version <version> \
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

## Monitor a manually started fleet

For a manually started router or a local fleet, start the stack yourself. `make observe` starts the same stack as a deployment, on the machine where you run it.

### Check the host

| Requirement | Value |
| --- | --- |
| OS | Linux |
| Docker | Docker Engine with the Compose v2 plugin. `docker compose version` prints its version |
| Ports | 9090 for Prometheus, 3000 for Grafana and 8081 for the renderer, free on `127.0.0.1` |
| Source | A checkout of the repository for `make observe`, or the installed package for the module |

### Start the stack

`make observe` reads the router from `NARWHAL_ROUTER_URL` and the control token from `NARWHAL_ROUTER_TOKEN`. Prometheus sends the token to the routers' `/metrics` and `/narwhal/targets`, which need it. A local fleet started without `NARWHAL_ROUTER_TOKEN` keeps its token in `router-token` in its run directory. This command starts the stack for the router of a local fleet on its default port:

```bash
NARWHAL_ROUTER_TOKEN=$(cat runs/dev/router-token) \
  NARWHAL_ROUTER_URL=http://127.0.0.1:18000 make observe
```

Without a checkout, run the module that `make observe` runs, with `NARWHAL_ROUTER_TOKEN` set:

```bash
python -m narwhal.observability.stack.start.cli --router-url http://127.0.0.1:18000
```

The command writes the Prometheus and Grafana files and the token to `runs/observability/mounts` under the current directory, starts the containers and waits up to 60 seconds for the services and then for Prometheus to scrape the targets. It prints `<service> ready at <URL>` with the container ID and the image for Prometheus and for Grafana. It fails with `observability startup failed:` and the cause when `NARWHAL_ROUTER_TOKEN` is unset, when another process uses a listener port, when the router target is down or when an engine target is not up.

### Check the stack

The start command already waited for a scrape of the router and of every engine. List the targets that Prometheus scrapes now:

```bash
curl -fsS http://127.0.0.1:9090/api/v1/targets
```

The `/targets` page of Prometheus shows the same discovery state and the scrape error of each target. After a failed read of `/narwhal/targets`, Prometheus keeps the engine targets of the last successful read. When no read has succeeded yet, it has no engine targets.

Query the loaded alert rules from the host:

```bash
curl -fsS http://127.0.0.1:9090/api/v1/rules
```

Check Grafana:

```bash
curl -fsS http://127.0.0.1:3000/api/health
```

### Name a router pair and set the other options

For a router pair, name both routers, the load balancer that forwards to the primary and the witness. The ports in this command are examples:

```bash
python -m narwhal.observability.stack.start.cli \
  --router-url http://127.0.0.1:8000 --router-url http://127.0.0.1:8001 \
  --targets-url http://127.0.0.1:8080 \
  --witness-url http://127.0.0.1:8470
```

These variables set the rest:

| Variable | Option | Sets |
| --- | --- | --- |
| `NARWHAL_SIDECAR_URLS` | `--sidecar-url` | The attestation sidecar origins that Prometheus scrapes, with commas between them |
| `NARWHAL_FLEET_NAME` | `--fleet-name` | The `fleet` label of every series, `default` when unset |
| `NARWHAL_ALERTMANAGER_URL` | `--alertmanager-url` | The Alertmanager that Prometheus sends alerts to |
| `NARWHAL_ENGINE_GPUS` | `--engine-gpu` | The [engine GPUs](#scrape-the-engine-gpus) that Prometheus scrapes, as `IID=UUID@ORIGIN` with commas between them |
| `NARWHAL_PROMETHEUS_LISTEN_ADDRESS` | | The address and port of Prometheus, `127.0.0.1:9090` when unset |
| `NARWHAL_GRAFANA_BIND_ADDRESS` | | The address of Grafana, `127.0.0.1` when unset |

!!! warning

    Binding Prometheus to a non-loopback address exposes fleet metrics and scrape targets to any host that can reach the port. Keep the default loopback address with `narwhal deploy tunnel`, or restrict the port with a firewall.

With a non-loopback Grafana address, Grafana requires sign-in as `admin`, with the password in `runs/observability/grafana-admin-password` under the directory where the stack started.

The fleet name can contain lower-case letters, digits, `.`, `_` and `-`. Starting the stack from the same directory with another fleet name removes the containers of the earlier fleet and keeps their volumes.

For the options, see [Module commands](../reference/cli/modules.md). For the variables, see [Environment variables](../reference/configuration/environment.md).

## Scrape the measurement tools

`narwhal-check` and `narwhal-profile` serve their progress as metrics while a preflight, a first-token calibration or a live sweep runs. The dashboard uses them to show an engine as Preflight, Calibrating or Profiling.

Set `NARWHAL_TOOL_METRICS_URL` to an `http://host:port` address when you start the stack. The `narwhal-tools` scrape job then scrapes that address:

```bash
NARWHAL_ROUTER_TOKEN=<control token> NARWHAL_ROUTER_URL=http://127.0.0.1:8000 \
  NARWHAL_TOOL_METRICS_URL=http://127.0.0.1:9108 make observe
```

Run the tool with the same address in `--metrics-url` or in the same variable:

```bash
narwhal-check --fleet fleet.json --metrics-url http://127.0.0.1:9108
```

The tool listens only while its operation runs, so the target is down between operations. The shipped target-down alerts leave this job out. For the metrics, see [Deployment and process metrics](../reference/telemetry/process-metrics.md).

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

Set `monitoring.gpuMetrics.enabled`. Prometheus then keeps the exporter's series of the fleet's engine pods. The defaults match the GPU Operator: the namespace `gpu-operator`, the pod label `app: nvidia-dcgm-exporter` and the port name `metrics`. To select the exporter pods by other labels, set them in `monitoring.gpuMetrics.podLabels`. To set the collect interval, add `DCGM_EXPORTER_INTERVAL` with the value `1000` to `spec.dcgmExporter.env` in the GPU Operator's ClusterPolicy.

With `monitoring.serviceMonitors.enabled`, the chart renders a `PodMonitor` for the exporter pods in place of the scrape job and Role, and the cluster's Prometheus needs to read those pods.
