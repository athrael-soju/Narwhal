---
description: Run Narwhal's bundled Prometheus and Grafana stack on SSH hosts, on Kubernetes, or beside a manually started fleet, and scrape the measurement tools.
type: guide
---

# Setting up monitoring

Narwhal provides a monitoring stack consisting of Prometheus, Grafana, scrape configuration, alert rules and dashboards. The installation procedure depends on the deployment target:

| Fleet | Prometheus and Grafana are started by | Manual configuration |
| --- | --- | --- |
| [On SSH hosts](#monitor-a-fleet-on-ssh-hosts) | The `monitoring` stage of `narwhal deploy run` | Reaching the stack and naming an Alertmanager |
| [On Kubernetes](#monitor-a-fleet-on-kubernetes) | The Helm chart, or the cluster's own Prometheus Operator and Grafana | Reaching the stack, naming an Alertmanager and choosing between the two |
| [Local, or manually started](#monitor-a-manually-started-fleet) | You, with `make observe` | Starting the stack and naming its targets |

For the panels, see [Reading the dashboard](dashboard.md). For the alerts, see [Alert rules](../reference/telemetry/alerts.md). To use a cluster Prometheus Operator, Alertmanager, or NVIDIA Data Center GPU Manager (DCGM) GPU metrics, see [Prometheus Operator and DCGM](../integrations/monitoring.md).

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

Each entry of `activeTargets` gives its scrape job in `scrapePool` and its scrape status in `health`. The jobs are `narwhal-router`, `engines` and `sidecars`, with `narwhal-witness` for a router pair and `gpus` when scraping [engine GPUs](../integrations/monitoring.md#scrape-the-engine-gpus). `health` is `up` after a successful scrape, and a failed scrape records its error in `lastError`.

### Send alerts to an Alertmanager

To route alerts from the SSH Prometheus instance to an Alertmanager, see [Send alerts to Alertmanager](../integrations/monitoring.md#send-alerts-to-alertmanager).

### Render the dashboard as an image

Grafana renders a dashboard or a panel to an image through the renderer, at the path `/render/d/narwhal-router/narwhal-orchestrator`. The renderer's default maximum image height, set by `BROWSER_MAX_HEIGHT`, is 3,000 pixels. At a width of 1,600 pixels, the complete dashboard is about 3,800 pixels high and exceeds that limit, so a render of the whole dashboard stops in the **Deployment** row. Render the lower rows as single panels.

## Monitor a fleet on Kubernetes

With its default values, the Helm chart starts Prometheus and Grafana in the namespace of the fleet, as the Services `prometheus` on port 9090 and `grafana` on port 3000. The Helm chart deploys Grafana without the image renderer. To use your cluster's Prometheus Operator and Grafana instead, see [Use the cluster's Prometheus and Grafana](../integrations/monitoring.md#use-the-clusters-prometheus-and-grafana).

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

<a id="use-the-clusters-prometheus-and-grafana"></a>
### Send alerts and connect cluster monitoring

To forward alerts to Alertmanager or hand scraping and dashboards off to `kube-prometheus-stack`, see [Prometheus Operator and DCGM](../integrations/monitoring.md). For the complete monitoring value reference, see [Helm chart values](../reference/configuration/helm-values.md).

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
| `NARWHAL_ENGINE_GPUS` | `--engine-gpu` | The [engine GPUs](../integrations/monitoring.md#scrape-the-engine-gpus) that Prometheus scrapes, as `IID=UUID@ORIGIN` with commas between them |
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

<a id="scrape-the-engine-gpus"></a>
## Scrape engine GPUs

To collect GPU utilization, memory, and power from the NVIDIA DCGM exporter on SSH hosts, Kubernetes, or a manual stack, see [Scrape the engine GPUs](../integrations/monitoring.md#scrape-the-engine-gpus).
