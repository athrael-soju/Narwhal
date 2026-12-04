---
description: Run Prometheus and Grafana for a fleet on SSH hosts, on Kubernetes or beside a fleet run by hand, send alerts to Alertmanager and scrape the measurement tools.
---

# Setting up monitoring

The monitoring stack is Prometheus and Grafana with the scrape configuration, the alert rules and the dashboard that Narwhal ships. Who starts it depends on the target:

| Fleet | Prometheus and Grafana are started by | Left to you |
| --- | --- | --- |
| [On SSH hosts](#monitor-a-fleet-on-ssh-hosts) | The `monitoring` stage of `narwhal deploy run` | Reaching the stack and naming an Alertmanager |
| [On Kubernetes](#monitor-a-fleet-on-kubernetes) | The Helm chart, or the cluster's own Prometheus Operator and Grafana | Reaching the stack, naming an Alertmanager and choosing between the two |
| [Local, or run by hand](#monitor-a-fleet-that-you-run-by-hand) | You, with `make observe` | Starting the stack and naming its targets |

For the panels, see [Reading the dashboard](dashboard.md). For the alerts, see [Alert rules](../reference/telemetry/alerts.md).

## Monitor a fleet on SSH hosts

`narwhal deploy run` starts the stack. Its `monitoring` stage starts three containers with Docker Compose on the host of the primary router: Prometheus, Grafana and the Grafana image renderer. Prometheus scrapes both routers of a pair, the engines that the router lists at `/narwhal/targets`, each attestation sidecar and the lease witness of a router pair. It keeps 30 days of samples.

The routers' `/metrics` and `/narwhal/targets` need the control token. The stage writes the token to `runs/observability/mounts/prometheus/router-token` in the run's directory on the host, where `mounts` has mode 0700. Prometheus sends it with each router scrape and each read of `/narwhal/targets`. Prometheus sends no token to the engines, the sidecars or the witness.

### Open Grafana

By default, Prometheus listens on `127.0.0.1:9090` and Grafana on `127.0.0.1:3000` of the router host. This command forwards both ports to the workstation until you interrupt it:

```bash
narwhal deploy tunnel --forward 3000:3000 --forward 9090:9090
```

Open `http://127.0.0.1:3000/d/narwhal-router/narwhal-orchestrator` for the dashboard. While Grafana listens on a loopback address, it lets every visitor view the dashboards without a login.

To listen on other addresses, set `spec.ssh.monitoring.grafanaBindAddress` and `spec.ssh.monitoring.prometheusListenAddress` in the fleet file and run `narwhal deploy run` again. Grafana always listens on port 3000. With a bind address that is not loopback, Grafana asks for a login as `admin`. The password is in `~/Narwhal-deploy/<run_id>/runs/observability/grafana-admin-password` on the primary router host, where `<run_id>` is the run that started the stack. See [SSH target](../reference/configuration/ssh.md).

### Check the scrape

With the tunnel open, list the scrape targets of Prometheus:

```bash
curl -fsS http://127.0.0.1:9090/api/v1/targets
```

Each entry of `activeTargets` has its scrape job in `scrapePool` and its state in `health`. The jobs are `narwhal-router`, `engines` and `sidecars`, with `narwhal-witness` for a router pair. A target reads `up` after a scrape succeeds, and a failed scrape reports its error in `lastError`.

### Send alerts to an Alertmanager

Without an Alertmanager, firing alerts show only on the `/alerts` page of Prometheus and in the dashboard. Narwhal does not run an Alertmanager or route pages.

Set `spec.ssh.monitoring.alertmanagerUrl` to the URL of your Alertmanager, as `http(s)://HOST:PORT` with an optional path:

```yaml
spec:
  ssh:
    monitoring:
      alertmanagerUrl: http://alertmanager.example:9093
```

Run `narwhal deploy run` again. The changed setting reruns the stages that depend on it, and Prometheus restarts with the new configuration.

### Render the dashboard as an image

Grafana renders a dashboard or a panel to an image through the renderer, at the path `/render/d/narwhal-router/narwhal-orchestrator`. The renderer caps the height of an image at 3,000 px by default, in its `BROWSER_MAX_HEIGHT` setting. At a width of 1,600 px the dashboard is about 3,800 px high, so a render of the whole dashboard stops in the **Deployment** row. Render the lower rows as single panels.

## Monitor a fleet on Kubernetes

With its default values, the Helm chart starts Prometheus and Grafana in the namespace of the fleet, as the Services `prometheus` on port 9090 and `grafana` on port 3000. The chart's Grafana runs without the image renderer. To leave both to the cluster's own monitoring instead, see [Use the cluster's Prometheus and Grafana](#use-the-clusters-prometheus-and-grafana).

### Open Grafana

Forward the Grafana Service to the workstation:

```bash
kubectl port-forward --address 127.0.0.1 --namespace <namespace> svc/grafana 13000:3000
```

Grafana asks for a login unless `monitoring.grafana.anonymous` is set. Without `monitoring.grafana.admin`, the controller creates the Secret `grafana-admin` with the user `admin`. This command prints its password:

```bash
kubectl get secret grafana-admin --namespace <namespace> -o jsonpath='{.data.password}' | base64 -d
```

### Check the scrape

Forward the chart's Prometheus to the workstation and list its scrape targets:

```bash
kubectl port-forward --address 127.0.0.1 --namespace <namespace> svc/prometheus 19090:9090
curl -fsS http://127.0.0.1:19090/api/v1/targets
```

Run `curl` in a second terminal. Each entry of `activeTargets` has its scrape job in `scrapePool` and reads `up` in `health` after a scrape succeeds.

### Give Prometheus the control token

The routers' `/metrics` and `/narwhal/targets` need the control token. The chart's Prometheus mounts it from the Secret in `monitoring.controlTokenSecret`, by default `narwhal-router-token`, key `token`, which the controller generates for a fleet without `spec.controlTokenSecret`. When the fleet names its own Secret in `spec.controlTokenSecret`, set `monitoring.controlTokenSecret` to the same name and key. Until the Secret exists, the router and engine targets report HTTP 401.

### Send alerts to an Alertmanager

Set the chart value `monitoring.alertmanagerUrl`. The chart refuses the value together with `monitoring.serviceMonitors.enabled`, because the cluster's Prometheus then sends the alerts to the Alertmanager of its own configuration.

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

While no router serves, the cluster's Prometheus reports the warning `PrometheusSDRefreshFailure` with `no such host` for the engines' `ScrapeConfig`. The warning clears about 10 minutes after HAProxy responds.

The fleet's Prometheus scrapes only the fleet. Node GPU health, volume usage and Job outcomes come from the cluster's own monitoring, such as a GPU exporter, the kubelet volume statistics and kube-state-metrics.

For every monitoring value and the objects that it renders, see [Helm chart values](../reference/configuration/helm-values.md).

## Monitor a fleet that you run by hand

For a router that you started yourself or for a local fleet, you start the stack. `make observe` starts the same stack as a deployment, on the machine where you run it.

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

For a router pair, name both routers, the load balancer that reaches the active router and the witness. The ports in this command are examples:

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
| `NARWHAL_PROMETHEUS_LISTEN_ADDRESS` | | The address and port of Prometheus, `127.0.0.1:9090` when unset |
| `NARWHAL_GRAFANA_BIND_ADDRESS` | | The address of Grafana, `127.0.0.1` when unset |

With a Grafana address that is not loopback, Grafana asks for a login. The user is `admin`, and the password is in `runs/observability/grafana-admin-password` under the directory where the stack started.

The fleet name can contain lower-case letters, digits, `.`, `_` and `-`. Starting the stack from the same directory with another fleet name removes the containers of the earlier fleet and keeps their volumes.

For the options, see [Module commands](../reference/cli/modules.md). For the variables, see [Environment variables](../reference/configuration/environment.md).

## Scrape the measurement tools

`narwhal-check` and `narwhal-profile` serve their progress as metrics while a preflight, a first-token calibration or a live sweep runs. The dashboard uses them to show an engine as Preflight, Calibrating or Profiling.

Set `NARWHAL_TOOL_METRICS_URL` to an `http://host:port` address when you start the stack. The `narwhal-tools` scrape job then scrapes that address:

```bash
NARWHAL_ROUTER_URL=http://127.0.0.1:8000 NARWHAL_TOOL_METRICS_URL=http://127.0.0.1:9108 make observe
```

Run the tool with the same address in `--metrics-url` or in the same variable:

```bash
narwhal-check --fleet fleet.json --metrics-url http://127.0.0.1:9108
```

The tool listens only while its operation runs, so the target is down between operations. The shipped target-down alerts leave this job out. For the metrics, see [Deployment and process metrics](../reference/telemetry/process-metrics.md).
